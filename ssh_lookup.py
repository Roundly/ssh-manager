#!/usr/bin/env python3
"""Read SSH Manager's saved connection parameters as JSON."""

import argparse
import json
from pathlib import Path
import sys


def connections(devices):
    for device in devices:
        targets = {alias: kind for kind, alias in device["endpoint_aliases"].items()}
        targets.setdefault(device["alias"], device["active"])
        for alias, kind in targets.items():
            yield {
                "alias": alias,
                "device": device["group"] or device["name"] or device["alias"],
                "name": device["name"],
                "kind": kind,
                "host": device["endpoints"][kind],
                "user": device["user"],
                "port": device["port"],
                "proxy_jump": device["proxy_jump"],
                "note": device["note"],
                "connection_note": device.get("connection_notes", {}).get(kind, ""),
                "ssh_args": ["ssh", alias],
            }


def main(argv=None):
    # This entry point also runs from the signed application bundle.
    sys.dont_write_bytecode = True
    from ssh_config import SSHConfigManager, ValidationError

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("alias", nargs="?", help="SSH alias. Omit to list all saved connections.")
    parser.add_argument("--ssh-dir", type=Path, default=Path.home() / ".ssh", help="SSH configuration directory")
    options = parser.parse_args(argv)

    try:
        state = SSHConfigManager(options.ssh_dir.expanduser()).discover()
    except (OSError, ValidationError) as exc:
        parser.exit(1, f"ssh_lookup: {exc}\n")

    entries = list(connections(state["devices"]))
    if options.alias is None:
        result = {"connections": entries}
    else:
        matches = [item for item in entries if item["alias"].casefold() == options.alias.casefold()]
        if len(matches) != 1:
            reason = "matches multiple saved connections" if matches else "is not a saved SSH alias"
            parser.error(f"{options.alias!r} {reason}")
        result = matches[0]

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
