"""Read macOS network state and test a single explicitly selected SSH endpoint."""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import subprocess
import tempfile
import time

from ssh_config import ValidationError, _host


def run(argv, timeout=3):
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, errors="replace", timeout=timeout,
                                env={**os.environ, "LC_ALL": "C"})
        return result.returncode, result.stdout + result.stderr
    except subprocess.TimeoutExpired as exc:
        output = b"".join(part for part in (exc.stdout, exc.stderr) if part)
        return None, output.decode(errors="replace")
    except OSError:
        return None, ""


def field(output, name):
    match = re.search(rf"^[ \t]*{re.escape(name)}:[ \t]*([^\r\n]+)", output, re.M)
    return match[1].strip() if match else ""


def route_to(address, family=socket.AF_INET):
    flag = "-inet6" if family == socket.AF_INET6 else "-inet"
    code, output = run(["/sbin/route", "-n", "get", flag, address])
    return {
        "interface": field(output, "interface") if code == 0 else "",
        "gateway": field(output, "gateway") if code == 0 else "",
    }


def network_snapshot():
    code, hardware = run(["/usr/sbin/networksetup", "-listallhardwareports"])
    service_code, services = run(["/usr/sbin/networksetup", "-listnetworkserviceorder"])
    service_names = dict((interface, name.strip()) for name, interface in re.findall(
        r"^\([\d*]+\) (.+)\n\(Hardware Port: .+, Device: ([^)]+)\)", services, re.M
    )) if service_code == 0 else {}
    interfaces = []
    for name, interface in re.findall(r"^Hardware Port: ([^\n]+)\nDevice: ([\w.]+)", hardware, re.M):
        if re.search(r"\b(?:ethernet|lan|gbe|rj[- ]?45)\b", name, re.I) and not interface.startswith("bridge"):
            kind = "wired"
        elif name.casefold() in {"wi-fi", "airport"}:
            kind = "wifi"
        else:
            continue
        _, info = run(["/sbin/ifconfig", interface])
        addresses = re.findall(r"^\s+inet (\S+) netmask (\S+)", info, re.M)
        ipv4 = [f"{address}/{bin(int(mask, 16)).count('1')}"
                for address, mask in addresses if re.fullmatch(r"0x[0-9a-fA-F]{8}", mask)]
        interfaces.append({
            "name": service_names.get(interface, name), "interface": interface, "kind": kind,
            "status": field(info, "status") or "unknown", "media": field(info, "media"),
            "ipv4": ipv4,
            "ipv6": re.findall(r"^\s+inet6 (\S+) prefixlen (\d+)", info, re.M),
        })
    return {"available": code == 0, "interfaces": interfaces, "default_route": route_to("default")}


def validate_address(value):
    host = _host(value)
    if "%" in host and not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", host.partition("%")[2]):
        raise ValidationError("IPv6 接口标识无效。")
    return host


def ping(address, family):
    command = ["/sbin/ping6", "-n", "-c", "2"] if family == socket.AF_INET6 else [
        "/sbin/ping", "-n", "-c", "2", "-W", "900", "-t", "3"]
    code, output = run([*command, address], timeout=4)
    loss = re.search(r"(\d+(?:\.\d+)?)% packet loss", output)
    latency = re.search(r"\btime[=<]([\d.]+)\s*ms", output)
    if latency or code == 0:
        return {"status": "ok", "loss": float(loss[1]) if loss else None,
                "latency_ms": float(latency[1]) if latency else None}
    if "operation not permitted" in output.lower():
        return {"status": "unavailable", "message": "当前环境无法发送 ICMP。"}
    return {"status": "failed" if code is not None else "timeout", "message": "未收到 ICMP 回包。"}


def tcp(family, destination):
    start = time.monotonic()
    try:
        with socket.socket(family, socket.SOCK_STREAM) as connection:
            connection.settimeout(2)
            connection.connect(destination)
            local_address = connection.getsockname()[0]
        return {"status": "ok", "latency_ms": round((time.monotonic() - start) * 1000, 1),
                "local_address": local_address}
    except TimeoutError:
        return {"status": "timeout", "message": "连接超时。"}
    except OSError as exc:
        return {"status": "failed", "message": exc.strerror or str(exc)}


def handshake_result(code, output):
    key = re.search(r"Server host key: (\S+ SHA256:[A-Za-z0-9+/=]+)", output)
    report = {"fingerprint": key[1] if key else ""}
    if "REMOTE HOST IDENTIFICATION HAS CHANGED" in output or "REVOKED HOST KEY" in output:
        return {**report, "status": "changed", "message": "主机密钥与本机信任记录冲突，请核对设备。"}
    if "SSH2_MSG_NEWKEYS received" in output:
        return {**report, "status": "ok", "message": "SSH 密钥交换完成，主机密钥已通过本机校验。"}
    if key and "Host key verification failed" in output:
        return {**report, "status": "unverified", "message": "已收到主机公钥，等待核对指纹。"}
    if "Unable to negotiate" in output or "no matching" in output:
        return {**report, "status": "failed", "message": "SSH 算法协商失败。"}
    return {**report, "status": "timeout" if code is None else "failed",
            "message": "未完成 SSH 握手。"}


def quoted_options(values):
    return " ".join('"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"' for value in values)


def ssh_options(host, port, ssh_dir, settings, authenticate=False):
    key_alias = host if port == 22 else f"[{host}]:{port}"
    known_hosts = [str(ssh_dir / name) for name in ("known_hosts", "known_hosts2")]
    options = {
        "BatchMode": "yes", "ConnectTimeout": "4" if authenticate else "3", "StrictHostKeyChecking": "yes",
        "UpdateHostKeys": "no", "CheckHostIP": "no", "PasswordAuthentication": "no",
        "KbdInteractiveAuthentication": "no", "HostKeyAlias": key_alias,
        "UserKnownHostsFile": quoted_options(known_hosts),
        "PreferredAuthentications": "publickey" if authenticate else "none",
    }
    if not authenticate:
        options.update({"IdentityFile": "none", "IdentityAgent": "none", "ClearAllForwardings": "yes"})
    else:
        for key in ("identitiesonly", "identityagent"):
            if key in settings:
                options[key] = quoted_options(settings[key][0])
    for key in ("hostkeyalias", "hostkeyalgorithms", "userknownhostsfile", "globalknownhostsfile", "revokedhostkeys"):
        if key in settings:
            options[key] = quoted_options(settings[key][0])
    arguments = []
    for key, value in options.items():
        arguments.extend(["-o", f"{key}={value}"])
    if authenticate:
        for key in ("identityfile", "certificatefile"):
            for values in settings.get(key, []):
                arguments.extend(["-o", f"{key}={quoted_options(values)}"])
    return arguments


def ssh_handshake(address, host, port, user, ssh_dir):
    command = ["/usr/bin/ssh", "-v", "-F", "/dev/null", "-nNT", "-p", str(port), "-l", user]
    code, output = run([*command, *ssh_options(host, port, ssh_dir, {}), "--", address], timeout=5)
    return handshake_result(code, output)


def routed_exchange(host, port, user, hop, ssh_dir, settings):
    with tempfile.TemporaryDirectory(prefix="ssh-manager-") as temporary:
        log = Path(temporary) / "jump.log"
        hop_command = ["/usr/bin/ssh", "-vv", "-E", str(log), "-F", "/dev/null", "-T",
                       "-p", str(hop["port"]), "-l", hop["user"],
                       *ssh_options(hop["host"], hop["port"], ssh_dir, settings[hop["alias"]], authenticate=True),
                       "-W", f"[{host}]:{port}", "--", hop["address"]]
        # OpenSSH expands percent tokens before invoking the proxy shell.
        proxy = "ProxyCommand=" + shlex.join(hop_command).replace("%", "%%")
        command = ["/usr/bin/ssh", "-v", "-F", "/dev/null", "-nNT", "-p", str(port), "-l", user,
                   *ssh_options(host, port, ssh_dir, settings[hop["target_alias"]]), "-o", proxy, "--", host]
        code = None
        output = ""
        try:
            with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True,
                                  env={**os.environ, "LC_ALL": "C"}) as process:
                try:
                    _, output = process.communicate(timeout=10)
                    code = process.returncode
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    _, output = process.communicate()
        except OSError:
            pass
        try:
            hop_log = log.read_text(errors="replace")
        except OSError:
            hop_log = ""
        return code, hop_log, output


def forwarded_tcp(hop_log, target_handshake):
    if re.search(r"channel \d+: open confirm\b", hop_log) or target_handshake.get("fingerprint"):
        return {"status": "ok", "message": "跳板已打开目标 SSH 端口。"}
    errors = {
        "administratively prohibited": ("failed", "跳板拒绝了 TCP 转发。"),
        "connection refused": ("failed", "目标拒绝连接，请检查 SSH 服务和端口。"),
        "no route to host": ("failed", "跳板没有通往目标的路由。"),
        "network is unreachable": ("failed", "跳板没有通往目标的路由。"),
        "name or service not known": ("failed", "跳板无法解析目标名称。"),
        "nodename nor servname provided": ("failed", "跳板无法解析目标名称。"),
        "timed out": ("timeout", "跳板到目标的 TCP 连接超时。"),
    }
    for error, (status, message) in errors.items():
        if error in hop_log.lower():
            return {"status": status, "message": message}
    return {"status": "failed", "message": "跳板未能打开目标 SSH 端口。"}


def diagnose_jump(host, port, user, hop, ssh_dir, settings):
    host = validate_address(host)
    jump = {key: hop[key] for key in ("alias", "spec", "host", "port", "kind")}
    pending = {"status": "skipped"}
    report = {"host": host, "port": port, "path": "jump:" + hop["spec"], "via_jump": True,
              "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "address": "", "route": {}, "jump": jump, "tcp": pending, "ssh": pending,
              "ping": {"status": "skipped", "message": "此路径由跳板发起 TCP 转发。"}}
    jump.update({"tcp": pending, "ssh": pending, "link": pending})
    try:
        family, _, _, _, destination = socket.getaddrinfo(validate_address(jump["host"]), jump["port"],
                                                        type=socket.SOCK_STREAM)[0]
    except (OSError, IndexError):
        jump["tcp"] = {"status": "failed", "message": "Mac 无法解析跳板地址。"}
        return report
    address = destination[0]
    if family == socket.AF_INET6 and destination[3] and "%" not in address:
        address = f"{address}%{socket.if_indextoname(destination[3])}"
    jump["address"] = address
    route = route_to(address, family)
    interface = route["interface"]
    route["tunnel"] = interface.startswith(("utun", "tun"))
    if interface and jump["kind"] == "tailscale" and not route["tunnel"]:
        route["message"] = "跳板使用 Tailscale 地址，当前路由未显示隧道接口。"
    report["route"] = route
    jump["tcp"] = tcp(family, destination)
    if jump["tcp"]["status"] != "ok":
        return report

    code, hop_log, output = routed_exchange(host, port, user, {**hop, "address": address}, ssh_dir, settings)
    jump["ssh"] = handshake_result(code, hop_log)
    if "Authenticated to " not in hop_log:
        if jump["ssh"]["status"] == "ok":
            jump["ssh"].update({"status": "auth_required", "message": "跳板主机密钥已校验，需要可用的 SSH 密钥或终端登录。"})
        return report
    jump["ssh"].update({"status": "ok", "message": "跳板主机密钥已校验，SSH 认证成功。"})
    target_handshake = handshake_result(code, output)
    report["tcp"] = jump["link"] = forwarded_tcp(hop_log, target_handshake)
    if report["tcp"]["status"] == "ok":
        report["ssh"] = target_handshake
    elif code is None and "open failed" not in hop_log:
        report["tcp"] = jump["link"] = {"status": "timeout", "message": "等待跳板转发超时。"}
    return report


def diagnose(host, port, user, kind, ssh_dir):
    host = validate_address(host)
    report = {"host": host, "port": port, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        family, _, _, _, destination = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0]
    except (OSError, IndexError):
        return {**report, "address": "", "route": {}, "ping": {"status": "skipped"},
                "tcp": {"status": "skipped"}, "ssh": {"status": "skipped"},
                "message": "地址解析失败，请核对 IP 或主机名。"}
    address = destination[0]
    if family == socket.AF_INET6 and destination[3] and "%" not in address:
        address = f"{address}%{socket.if_indextoname(destination[3])}"
    snapshot = network_snapshot()
    route = route_to(address, family)
    interface = route["interface"]
    actual_kind = next((entry["kind"] for entry in snapshot["interfaces"]
                        if entry["interface"] == interface), "")
    route.update({"kind": actual_kind,
                  "mismatch": bool(interface) and kind in ("wired", "wifi") and actual_kind != kind})
    icmp = ping(address, family)
    transport = tcp(family, destination)
    ssh = (ssh_handshake(address, host, port, user, ssh_dir) if transport["status"] == "ok"
           else {"status": "skipped", "message": "TCP 端口连通后可测试握手。"})
    return {**report, "address": address, "route": route, "ping": icmp, "tcp": transport, "ssh": ssh}
