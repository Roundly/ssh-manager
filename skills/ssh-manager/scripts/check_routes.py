#!/usr/bin/env python3
"""Resolve a saved SSH Manager device and optionally verify its SSH paths."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import json
from pathlib import Path
import socket
import sys


def resolve(devices, connections, target, alias_only):
    key = target.casefold()
    routes = [(device, route) for device in devices for route in connections([device])]
    if alias_only:
        matches = [(device, route) for device, route in routes if route["alias"].casefold() == key]
        if len(matches) == 1:
            return matches, None
        groups = {device["group_id"] for device, _ in matches}
    else:
        groups = {device["group_id"] for device, route in routes if key in
                  (route["alias"].casefold(), route["name"].casefold(), route["device"].casefold())}
        if len(groups) == 1:
            distinct = {}
            for device, route in routes:
                if device["group_id"] not in groups:
                    continue
                connection_key = (device["id"], route["kind"])
                if connection_key not in distinct or route["alias"].casefold() == key:
                    distinct[connection_key] = device, route
            return list(distinct.values()), None
    if not groups:
        return [], {"status": "not_found", "target": target}
    choices = {}
    for device, route in routes:
        if device["group_id"] in groups:
            choice = choices.setdefault(device["group_id"], {"device": route["device"], "aliases": []})
            choice["aliases"].append(route["alias"])
    return [], {"status": "ambiguous", "target": target, "choices": list(choices.values())}


def same_subnet(address, interface):
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    networks = [*interface.get("ipv4", ()),
                *(f"{host.split('%', 1)[0]}/{prefix}" for host, prefix in interface.get("ipv6", ()))]
    return any(ip in ipaddress.ip_interface(network).network for network in networks)


def direct_check(network, route, settings, ssh_dir, interfaces):
    host = network.validate_address(route["host"])
    try:
        family, _, _, _, destination = socket.getaddrinfo(host, route["port"], type=socket.SOCK_STREAM)[0]
    except (OSError, IndexError):
        return {"target_tcp": "not_resolved", "target_ssh": "skipped"}
    address = destination[0]
    if family == socket.AF_INET6 and destination[3] and "%" not in address:
        address = f"{address}%{socket.if_indextoname(destination[3])}"
    system_route = network.route_to(address, family)
    interface = interfaces.get(system_route["interface"], {})
    tcp = network.tcp(family, destination)
    result = {"interface": system_route["interface"], "interface_kind": interface.get("kind", ""),
              "on_link": bool(interface) and same_subnet(address, interface),
              "target_tcp": tcp["status"], "target_ssh": "skipped"}
    if tcp["status"] != "ok":
        return result
    command = ["/usr/bin/ssh", "-v", "-F", "/dev/null", "-nNT", "-p", str(route["port"]), "-l", route["user"],
               *network.ssh_options(host, route["port"], ssh_dir, settings), "--", address]
    code, output = network.run(command, timeout=5)
    result["target_ssh"] = network.handshake_result(code, output)["status"]
    return result


def matches_saved_settings(settings, host, proxy_jump, user=None, port=None):
    expected = {"hostname": host.casefold(), "proxyjump": proxy_jump or "none"}
    if user is not None:
        expected.update(user=user, port=port)
    actual = {}
    for key in expected.keys() & settings.keys():
        arguments = settings[key][0]
        if len(arguments) != 1:
            return False
        actual[key] = arguments[0]
    if "hostname" in actual:
        actual["hostname"] = actual["hostname"].casefold()
    if "port" in actual and actual["port"].isascii() and actual["port"].isdecimal():
        actual["port"] = int(actual["port"])
    return all(expected[key] == value for key, value in actual.items())


def check_route(app, manager, state, device, route, interfaces):
    network = app.network_diagnostics
    alias = route["alias"]
    try:
        hop = None
        if not route["proxy_jump"]:
            aliases = (alias,)
        else:
            hop = app.diagnostic_jump(state["devices"], device, route["kind"], route["proxy_jump"])
            hop["target_alias"] = alias
            aliases = (alias, hop["alias"])
        settings = manager.diagnostic_trust(aliases, state["revision"])
        if not matches_saved_settings(settings[alias], route["host"], route["proxy_jump"], route["user"], route["port"]):
            raise app.ValidationError("The saved endpoint and its OpenSSH alias disagree. Review them before connecting.")
        if not hop:
            return direct_check(network, route, settings[alias], manager.ssh_dir, interfaces)
        if not matches_saved_settings(settings[hop["alias"]], hop["host"], ""):
            raise app.ValidationError("The saved jump endpoint and its OpenSSH alias disagree. Review them before connecting.")
        report = network.diagnose_jump(route["host"], route["port"], route["user"], hop, manager.ssh_dir, settings)
        return {"interface": report["route"].get("interface", ""), "jump_tcp": report["jump"]["tcp"]["status"],
                "jump_auth": report["jump"]["ssh"]["status"], "target_tcp": report["tcp"]["status"],
                "target_ssh": report["ssh"]["status"]}
    except (app.APIError, app.ValidationError, app.RevisionConflict, OSError) as error:
        return {"target_ssh": "not_checked", "message": str(error)}


def route_priority(route, target):
    diagnostic = route["diagnostic"]
    if route["proxy_jump"]:
        priority = 4
    elif diagnostic["on_link"]:
        priority = 0 if diagnostic["interface_kind"] == "wired" else 1
    elif route["kind"] == "tailscale" and diagnostic["interface"].startswith(("utun", "tun")):
        priority = 2
    else:
        priority = 3
    return priority, route["alias"].casefold() != target.casefold()


def report(app, manager, connections, target, alias_only, live):
    state = manager.discover()
    routes, failure = resolve(state["devices"], connections, target, alias_only)
    if failure:
        return failure
    candidates = [route for _, route in routes]
    output = {"status": "matched", "target": target, "device": candidates[0]["device"], "candidates": candidates}
    if not live:
        return output
    interfaces = {}
    if any(not route["proxy_jump"] for route in candidates):
        snapshot = app.network_diagnostics.network_snapshot()
        interfaces = {entry["interface"]: entry for entry in snapshot["interfaces"] if entry["status"] == "active"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [(route, pool.submit(check_route, app, manager, state, device, route, interfaces))
                for device, route in routes]
        for route, job in jobs:
            route["diagnostic"] = job.result()
    output["target_login_tested"] = False
    if manager.discover()["revision"] != state["revision"]:
        return {**output, "status": "error", "message": "SSH Manager configuration changed during diagnostics. Check the current settings again."}
    verified = [route for route in candidates if route["diagnostic"]["target_ssh"] == "ok"]
    if not verified:
        output["status"] = "no_verified_route"
        return output
    preferred = min(verified, key=lambda route: route_priority(route, target))
    output.update(status="verified", recommended_alias=preferred["alias"])
    return output


def emit(result):
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] in {"matched", "verified"} else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="Saved device name or SSH alias")
    parser.add_argument("--alias", action="store_true", help="Use only this exact saved alias")
    parser.add_argument("--check", action="store_true", help="Run live SSH route diagnostics")
    parser.add_argument("--app-dir", type=Path, help="Root of a trusted SSH Manager source checkout")
    args = parser.parse_args()

    bundle = Path("ssh-manager.app/Contents/Resources/Manager")
    candidates = ((args.app_dir.expanduser().resolve(),) if args.app_dir is not None else
                  (Path.home() / "Applications" / bundle, Path("/Applications") / bundle))
    source = next((path for path in candidates if (path / "app.py").is_file() and
                   (path / "ssh_lookup.py").is_file()), None)
    if source is None:
        return emit({"status": "error", "message": "Install SSH Manager or pass its source root with --app-dir."})
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(source))
    import app
    from ssh_lookup import connections

    try:
        result = report(app, app.SSHConfigManager(), connections, args.target.strip(), args.alias, args.check)
    except (app.ValidationError, app.RevisionConflict, OSError) as error:
        result = {"status": "error", "message": str(error)}
    return emit(result)


if __name__ == "__main__":
    sys.exit(main())
