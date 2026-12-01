"""Small, loss-conscious OpenSSH config editor; no third-party dependencies.

Only single, literal Host blocks in the main config are candidates for migration.
Include/Match/pattern blocks and unknown options are retained byte-for-byte. The
caller must submit the revision returned by discover() to preview() and save().
"""
from __future__ import annotations

import difflib
from copy import deepcopy
import fcntl
import fnmatch
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import tempfile
from datetime import datetime, timezone
from typing import Any


ENDPOINTS = ("direct", "wired", "wifi", "tailscale")
SUFFIXES = {"direct": "-direct", "wired": "-cable", "wifi": "-wifi", "tailscale": "-ts"}
INCLUDE_LINE = "Include config.d/robot-manager.conf\n"
HEADER = "# Managed by Terminal SSH Manager. Edit through the manager or review changes carefully.\n"
SCOPE_RESET = "\n# Reset the scope before the rest of the main config.\nHost *\n"
CONNECTION_NOTE_PREFIX = "  # 连接台备注: "
TRANSFER_METADATA_PREFIX = "  # ssh-manager device: "
TRANSFER_FIELDS = {"hostname": "HostName", "user": "User", "port": "Port", "proxyjump": "ProxyJump"}
TRANSFER_FLAGS = {
    "identitiesonly": ("IdentitiesOnly", {"yes", "no"}),
    "stricthostkeychecking": ("StrictHostKeyChecking", {"yes"}),
    "requesttty": ("RequestTTY", {"auto", "force", "no", "yes"}),
    "addressfamily": ("AddressFamily", {"any", "inet", "inet6"}),
    "compression": ("Compression", {"no", "yes"}),
    "tcpkeepalive": ("TCPKeepAlive", {"no", "yes"}),
}
TRANSFER_COUNTS = {key.lower(): key for key in (
    "ConnectTimeout", "ConnectionAttempts", "ServerAliveCountMax", "ServerAliveInterval",
)}
TRANSFER_PATHS = {"identityfile": "IdentityFile", "certificatefile": "CertificateFile"}
MAX_TRANSFER_BYTES = 256 * 1024


class ValidationError(ValueError):
    pass


class RevisionConflict(RuntimeError):
    pass


class WriteRestrictedError(PermissionError):
    pass


def _words(line: str) -> list[str]:
    try:
        return shlex.split(line, comments=True)
    except ValueError:
        return []


def _directive(line: str) -> tuple[str, list[str]]:
    # OpenSSH accepts both "Key value" and "Key=value".
    line = re.sub(r"^(\s*[A-Za-z][A-Za-z0-9]*)\s*=\s*", r"\1 ", line)
    parts = _words(line)
    return (parts[0].lower(), parts[1:]) if parts else ("", [])


def _alias(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
        raise ValidationError("Alias must start with a letter or number and contain only letters, digits, _, . or - (maximum 64 characters).")
    return value


def _host(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ValidationError("Endpoint must be a hostname or IP address.")
    try:
        address, _, zone = value.partition("%")
        parsed = ipaddress.ip_address(address)
        if "%" in value and (parsed.version != 6 or not re.fullmatch(r"[A-Za-z0-9_.-]+", zone)):
            raise ValueError()
        return value
    except ValueError:
        pass
    # Numeric-looking invalid IPv4 is not a DNS name.
    if re.fullmatch(r"[0-9.]+", value):
        raise ValidationError("Invalid IP address.")
    candidate = value[:-1] if value.endswith(".") else value
    if not candidate or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", x) for x in candidate.split(".")):
        raise ValidationError("Endpoint contains invalid hostname characters.")
    return value


def _port(value: Any) -> int:
    if isinstance(value, bool) or not (isinstance(value, int) or isinstance(value, str) and value.isdecimal()):
        raise ValidationError("Port must be an integer from 1 to 65535.")
    number = int(value)
    if not 1 <= number <= 65535:
        raise ValidationError("Port must be from 1 to 65535.")
    return number


def _user(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", value):
        raise ValidationError("User must contain only letters, digits, _, . or -.")
    return value


def validate_proxy_jump(value: Any) -> str:
    if value in (None, "", "none"):
        return ""
    if not isinstance(value, str) or len(value) > 1024:
        raise ValidationError("Invalid ProxyJump.")
    for hop in value.split(","):
        if not hop:
            raise ValidationError("ProxyJump contains an empty hop.")
        if "@" in hop:
            user, hop = hop.split("@", 1)
            _user(user)
        if hop.startswith("["):
            match = re.fullmatch(r"\[([^\]]+)\](?::([0-9]+))?", hop)
            if not match:
                raise ValidationError("Invalid IPv6 ProxyJump.")
            try:
                address = _host(match[1])
                ipaddress.IPv6Address(address)
            except ValueError as exc:
                raise ValidationError("Invalid IPv6 ProxyJump.") from exc
            if match[2]:
                _port(match[2])
        else:
            parts = hop.split(":")
            if len(parts) > 2:
                raise ValidationError("IPv6 ProxyJump addresses must use brackets.")
            _host(parts[0])
            if len(parts) == 2:
                _port(parts[1])
    return value


def _text(value: Any, field: str, maximum: int) -> str:
    if not isinstance(value, str) or len(value) > maximum or any(ord(c) < 32 and c not in "\n\t" for c in value):
        raise ValidationError(f"Invalid {field}.")
    return value


def _normalize_device(device: Any) -> dict[str, Any]:
    if not isinstance(device, dict):
        raise ValidationError("Each device must be an object.")
    alias = _alias(device.get("alias"))
    device_id = _alias(device.get("id", alias))
    name = _text(device.get("name", alias), "name", 120)
    group = _text(device.get("group", ""), "group", 120)
    # Older files grouped records by their visible label. Keep that grouping
    # on import, then persist a stable ID when the manager saves the record.
    old_label = group or name or alias
    group_id = device.get("group_id", "legacy-" + hashlib.sha256(old_label.encode()).hexdigest()[:40])
    endpoints = device.get("endpoints")
    if not isinstance(endpoints, dict) or set(endpoints) - set(ENDPOINTS):
        raise ValidationError("Endpoints must use direct, wired, wifi or tailscale.")
    clean_endpoints = {kind: _host(endpoints[kind]) if endpoints.get(kind) else "" for kind in ENDPOINTS}
    active = device.get("active")
    if active not in ENDPOINTS or not clean_endpoints[active]:
        raise ValidationError("The selected active endpoint must have an address.")
    result = {
        "id": device_id,
        "name": name,
        "alias": alias,
        "group": group,
        "group_id": _alias(group_id),
        "user": _user(device.get("user")),
        "port": _port(device.get("port", 22)),
        "endpoints": clean_endpoints,
        "active": active,
        "proxy_jump": validate_proxy_jump(device.get("proxy_jump", "")),
        "note": _text(device.get("note", ""), "note", 2000),
    }
    raw_notes = device.get("connection_notes", {})
    if not isinstance(raw_notes, dict) or set(raw_notes) - set(ENDPOINTS):
        raise ValidationError("Connection notes must use direct, wired, wifi or tailscale.")
    notes = {}
    for kind in ENDPOINTS:
        value = _text(raw_notes.get(kind, ""), "connection note", 2000)
        if value.strip():
            notes[kind] = value
    if notes:
        result["connection_notes"] = notes
    populated = [kind for kind, value in clean_endpoints.items() if value]
    result["endpoint_aliases"] = {kind: alias if len(populated) == 1 else _alias(alias + SUFFIXES[kind]) for kind in populated}
    return result


def _blocks(text: str) -> list[dict[str, Any]]:
    lines = text.splitlines(keepends=True)
    starts = [(i, *_directive(line)) for i, line in enumerate(lines) if _directive(line)[0] in {"host", "match"}]
    blocks = []
    for index, (start, kind, args) in enumerate(starts):
        next_start = starts[index + 1][0] if index + 1 < len(starts) else len(lines)
        # Leave trailing comments and whitespace in their original file. They
        # frequently describe the next Host, rather than the preceding one.
        end = next_start
        while (end > start + 1 and not _directive(lines[end - 1])[0]
               and not lines[end - 1].startswith(CONNECTION_NOTE_PREFIX)):
            end -= 1
        options: dict[str, str] = {}
        for line in lines[start + 1:end]:
            key, values = _directive(line)
            if values:
                options.setdefault(key, " ".join(values))
        exact = False
        if kind == "host" and len(args) == 1:
            try:
                _alias(args[0])
                exact = True
            except ValidationError:
                pass
        blocks.append({"start": start, "end": end, "scope_end": next_start, "kind": kind, "args": args, "alias": args[0] if exact else None, "options": options, "raw": "".join(lines[start:end])})
    return blocks


def _classify(alias: str, hostname: str) -> str:
    if alias.endswith("-cable"):
        return "wired"
    if alias.endswith("-wifi"):
        return "wifi"
    if alias.endswith("-ts"):
        return "tailscale"
    try:
        if ipaddress.ip_address(hostname) in ipaddress.ip_network("100.64.0.0/10"):
            return "tailscale"
    except (ValueError, TypeError):
        pass
    return "direct"


def _group(alias: str) -> str:
    return re.sub(r"-(?:cable|wifi|ts)$", "", alias)


def _device_from_block(block: dict[str, Any]) -> dict[str, Any]:
    alias, options = block["alias"], block["options"]
    hostname = options.get("hostname", alias)
    kind = _classify(alias, hostname)
    note = "Existing exact SSH alias; existing options are preserved."
    return _normalize_device({"id": alias, "alias": alias, "name": alias, "group": _group(alias), "user": options.get("user", getpass.getuser()), "port": options.get("port", 22), "endpoints": {kind: hostname}, "active": kind, "proxy_jump": options.get("proxyjump", ""), "note": note})


def _render_block(source: dict[str, Any] | None, old: dict[str, Any] | None,
                  new: dict[str, Any], alias: str, kind: str, *, explicit_direct=False) -> str:
    lines = source["raw"].splitlines(keepends=True) if source else [f"Host {alias}\n"]
    newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    lines[0] = f"Host {alias}{newline}"
    lines[1:] = [line for line in lines[1:] if not line.startswith(CONNECTION_NOTE_PREFIX)]
    values = {"hostname": new["endpoints"][kind], "user": new["user"], "port": str(new["port"]), "proxyjump": new["proxy_jump"]}
    old_values = {"hostname": old["endpoints"][old["active"]], "user": old["user"], "port": str(old["port"]), "proxyjump": old["proxy_jump"]} if old else {}
    labels = {"hostname": "HostName", "user": "User", "port": "Port", "proxyjump": "ProxyJump"}
    for key, value in values.items():
        # Preserve original spelling, comments and duplicate directives unless
        # that field actually changes. Unknown directives are never interpreted.
        force_direct = explicit_direct and key == "proxyjump"
        if source and value == old_values.get(key) and not force_direct:
            continue
        locations = [i for i, line in enumerate(lines[1:], 1) if _directive(line)[0] == key]
        value = "none" if force_direct else value
        replacement = f"  {labels[key]} {value}{newline}" if value else ""
        if locations:
            first = locations[0]
            lines = [replacement if i == first else line for i, line in enumerate(lines) if i == first or i not in locations]
        elif value:
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += newline
            lines.append(replacement)
    note = new.get("connection_notes", {}).get(kind, "")
    lines[1:1] = [f"{CONNECTION_NOTE_PREFIX}{part}{newline}" for part in note.splitlines()]
    output = "".join(lines)
    return output if output.endswith("\n") else output + newline


def _transfer_option(key, values):
    """Return a syntax-checked portable directive without interpreting local paths."""
    if len(values) != 1:
        return None
    value = values[0]
    if key in TRANSFER_FLAGS:
        label, choices = TRANSFER_FLAGS[key]
        if value.lower() in choices:
            return f"{label} {value.lower()}"
    elif key in TRANSFER_COUNTS and re.fullmatch(r"[0-9]{1,10}", value):
        count = int(value)
        if (1 if key == "connectionattempts" else 0) <= count <= 2147483647:
            return f"{TRANSFER_COUNTS[key]} {count}"
    elif key in TRANSFER_PATHS and (value == "none" or re.fullmatch(r"(?:~/|/)[A-Za-z0-9_./@+=: -]+", value)):
        path = f'"{value}"' if " " in value else value
        return f"{TRANSFER_PATHS[key]} {path}"
    elif key == "hostkeyalias" and re.fullmatch(r"[A-Za-z0-9_:.\[\]-]+", value):
        return f"HostKeyAlias {value}"
    return None


def _private_key_marker(text):
    return bool(re.search(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", text, flags=re.IGNORECASE))


def _transfer_metadata(value):
    metadata = json.loads(value)
    if not isinstance(metadata, dict):
        raise ValidationError("Invalid device metadata.")
    fields = {key: _text(metadata[key], key, limit) for key, limit in {"name": 120, "group": 120, "note": 2000}.items()
              if key in metadata}
    if "group_id" in metadata:
        fields["group_id"] = _alias(metadata["group_id"])
    if _private_key_marker(fields.get("note", "")):
        raise ValidationError("Invalid device note.")
    return fields


def _transfer_blocks(content):
    if not isinstance(content, str):
        raise ValidationError("Provide OpenSSH configuration text.")
    try:
        if len(content.encode("utf-8")) > MAX_TRANSFER_BYTES:
            raise ValidationError("SSH import text must be 256 KiB or smaller.")
    except UnicodeEncodeError as exc:
        raise ValidationError("SSH import text must use valid UTF-8.") from exc
    if _private_key_marker(content):
        raise ValidationError("This text contains a private key. Import an OpenSSH config file instead.")
    content = content.removeprefix("\ufeff").replace("\r\n", "\n")
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]", content):
        raise ValidationError("SSH import text contains unsupported control characters.")
    candidates, warnings, current = {}, [], None
    metadata_prefix = TRANSFER_METADATA_PREFIX.lstrip()
    for number, line in enumerate(content.split("\n"), 1):
        stripped = line.lstrip()
        if stripped.startswith(metadata_prefix) and current is not None:
            try:
                current["metadata"] = _transfer_metadata(stripped[len(metadata_prefix):])
            except ValueError:
                warnings.append(f"Skipped invalid device metadata at line {number}.")
            continue
        if stripped.startswith(CONNECTION_NOTE_PREFIX.strip()):
            if current is not None:
                current["notes"].append(stripped[len(CONNECTION_NOTE_PREFIX.strip()):].removeprefix(" "))
            continue
        if not stripped or stripped.startswith("#"):
            continue
        key, values = _directive(line)
        if not re.fullmatch(r"[a-z][a-z0-9]*", key):
            raise ValidationError(f"Invalid OpenSSH directive at line {number}.")
        if key == "host":
            current = None
            alias = values[0] if len(values) == 1 else None
            try:
                _alias(alias)
            except ValidationError:
                warnings.append(f"Skipped a pattern or multi-name Host at line {number}.")
                continue
            if alias.lower() in candidates:
                raise ValidationError(f"Duplicate import alias: {alias}.")
            current = {"alias": alias, "fields": {}, "notes": [], "options": {}, "ignored": set()}
            candidates[alias.lower()] = current
        elif key == "match":
            current = None
            warnings.append(f"Skipped a Match scope at line {number}.")
        elif key == "include":
            warnings.append(f"Skipped an Include directive at line {number}.")
        elif current is None:
            warnings.append("Options outside literal Host blocks were skipped.")
        elif key in TRANSFER_FIELDS:
            if len(values) != 1:
                current["blocked"] = f"Invalid {TRANSFER_FIELDS[key]} at line {number}."
            else:
                current["fields"].setdefault(key, values[0])
        else:
            option = _transfer_option(key, values)
            if option is None:
                current["ignored"].add(key)
            else:
                saved = current["options"].setdefault(key, [])
                if key in TRANSFER_PATHS or not saved:
                    saved.append(option)
    if len(candidates) > 200:
        raise ValidationError("An import can contain at most 200 literal Host entries.")
    for candidate in candidates.values():
        if candidate["ignored"]:
            names = ", ".join(sorted(candidate["ignored"]))
            warnings.append(f"Skipped unsupported SSH options for {candidate['alias']}: {names}.")
    return candidates, list(dict.fromkeys(warnings))


def _replace_transfer_options(block, alias, options):
    if not options:
        return block
    raw = block["raw"] if block else f"Host {alias}\n"
    lines = raw.splitlines(keepends=True)
    newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
    current = {}
    for line in lines[1:]:
        key, values = _directive(line)
        if key in options:
            current.setdefault(key, []).append(_transfer_option(key, values))
    changed = {key: entries for key, entries in options.items() if entries != current.get(key)}
    if not changed:
        return block
    kept = "".join(line for line in lines if _directive(line)[0] not in changed)
    if not kept.endswith("\n"):
        kept += newline
    return {"raw": kept + "".join(f"  {entry}{newline}" for entries in changed.values() for entry in entries)}


class SSHConfigManager:
    def __init__(self, ssh_dir: str | Path | None = None, *, read_only_reason: str | None = None):
        self.ssh_dir = Path(ssh_dir) if ssh_dir is not None else Path.home() / ".ssh"
        self.config_path = self.ssh_dir / "config"
        self.managed_path = self.ssh_dir / "config.d" / "robot-manager.conf"
        self.state_path = self.ssh_dir / "config.d" / "robot-manager.json"
        self.read_only_reason = read_only_reason

    def _snapshot(self) -> dict[str, Any]:
        paths = [self.config_path, self.managed_path, self.state_path]
        blobs: dict[Path, bytes | None] = {}
        warnings = []
        pending = list(paths[:2])
        visited: set[Path] = set()
        # Include contents contribute to the revision and collision detection.
        # They are read, never rewritten or migrated.
        while pending:
            path = pending.pop(0)
            if path in visited:
                continue
            visited.add(path)
            if len(visited) > 256:
                raise ValidationError("Too many included SSH files.")
            try:
                data = path.read_bytes() if path.exists() else None
            except OSError as exc:
                raise ValidationError(f"Cannot read SSH config {path}: {exc.strerror}") from exc
            blobs[path] = data
            if data is None:
                continue
            if len(data) > 2_000_000:
                raise ValidationError("SSH config file is too large.")
            try:
                content = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValidationError("SSH config must use UTF-8; no files were changed.") from exc
            for line in content.splitlines():
                key, args = _directive(line)
                if key == "include":
                    for pattern in args:
                        candidate = Path(os.path.expanduser(pattern))
                        if not candidate.is_absolute():
                            candidate = self.ssh_dir / candidate
                        import glob
                        pending.extend(Path(p) for p in sorted(glob.glob(str(candidate))))
                elif key == "match":
                    warnings.append("Match rules are preserved verbatim; review the preview because their effective values are not evaluated.")
        if self.state_path not in blobs:
            blobs[self.state_path] = self.state_path.read_bytes() if self.state_path.exists() else None
        hasher = hashlib.sha256()
        for path, data in sorted(blobs.items(), key=lambda item: str(item[0])):
            hasher.update(str(path).encode() + b"\0" + (data if data is not None else b"<missing>") + b"\0")
        main = (blobs.get(self.config_path) or b"").decode("utf-8")
        managed = (blobs.get(self.managed_path) or b"").decode("utf-8")
        state_data = blobs.get(self.state_path)
        try:
            state = json.loads(state_data) if state_data else {"version": 1, "devices": [], "generated_aliases": []}
            if state.get("version") != 1 or not isinstance(state.get("devices"), list):
                raise ValueError()
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError("The SSH manager state is invalid; no files were changed.") from exc
        all_blocks = [(path, block) for path, data in blobs.items() if path != self.state_path and data for block in _blocks(data.decode("utf-8"))]
        managed_blocks = {b["alias"]: b for b in _blocks(managed) if b["alias"]}
        devices = []
        sources: dict[str, tuple[Path, dict[str, Any], dict[str, Any]]] = {}
        seen_aliases: set[str] = set()
        for entry in state["devices"]:
            device = _normalize_device(entry)
            block = managed_blocks.get(device["alias"])
            if block is None:
                raise ValidationError(f"Managed alias {device['alias']} is missing from its config; review external edits first.")
            actual = _device_from_block(block)
            # The active address/user/port/proxy can be edited manually. Surface
            # that change instead of silently overwriting it from JSON state.
            device["endpoints"][device["active"]] = actual["endpoints"][actual["active"]]
            for key in ("user", "port", "proxy_jump"):
                device[key] = actual[key]
            if device["id"] in sources or device["alias"] in seen_aliases:
                raise ValidationError("Duplicate aliases or device IDs in manager state.")
            devices.append(device)
            sources[device["id"]] = (self.managed_path, block, device)
            seen_aliases.add(device["alias"])
        generated = set(state.get("generated_aliases", []))
        for path, block in all_blocks:
            if path not in (self.config_path, self.managed_path) or not block["alias"] or block["alias"] in generated:
                continue
            alias = block["alias"]
            if path == self.managed_path and alias in seen_aliases:
                continue
            if alias in seen_aliases:
                raise ValidationError(f"Duplicate exact Host alias {alias}; resolve duplicate blocks before managing it.")
            try:
                device = _device_from_block(block)
            except ValidationError:
                warnings.append(f"Alias {alias} has unsupported address/user/jump syntax and is left untouched.")
                continue
            if device["id"] in sources:
                raise ValidationError("An imported alias collides with an existing device ID.")
            devices.append(device)
            sources[device["id"]] = (path, block, device)
            seen_aliases.add(alias)
        if any(b["kind"] == "host" and not b["alias"] for _, b in all_blocks):
            warnings.append("Pattern and multi-name Host blocks are retained verbatim. Review inherited options before applying changes.")
        return {"revision": hasher.hexdigest(), "blobs": blobs, "main": main, "managed": managed, "state": state, "devices": devices, "sources": sources, "all_blocks": all_blocks, "warnings": list(dict.fromkeys(warnings))}

    def discover(self) -> dict[str, Any]:
        snapshot = self._snapshot()
        return {"revision": snapshot["revision"], "devices": snapshot["devices"], "warnings": snapshot["warnings"], "read_only": bool(self.read_only_reason), "read_only_reason": self.read_only_reason or "", "paths": {"config": str(self.config_path), "managed": str(self.managed_path), "state": str(self.state_path)}}

    def export_config(self):
        snapshot = self._snapshot()
        lines = ["# Portable OpenSSH connections from ssh-manager.\n"]
        warnings = list(snapshot["warnings"])
        managed_ids = {entry.get("id", entry["alias"]) for entry in snapshot["state"]["devices"]}
        for device in snapshot["devices"]:
            _, block, _ = snapshot["sources"][device["id"]]
            options, ignored = [], set()
            for line in block["raw"].splitlines()[1:]:
                key, values = _directive(line)
                if key and key not in TRANSFER_FIELDS:
                    option = _transfer_option(key, values)
                    if option:
                        options.append(option)
                    elif re.fullmatch(r"[a-z][a-z0-9]*", key):
                        ignored.add(key)
            if ignored:
                warnings.append(f"Excluded unsupported SSH options for {device['alias']}: {', '.join(sorted(ignored))}.")
            aliases = {device["alias"]: device["active"]}
            aliases.update({alias: kind for kind, alias in device["endpoint_aliases"].items()})
            if len(aliases) > 1:
                warnings.append("Generated endpoint aliases become separate entries when imported onto a new Mac.")
            metadata = {key: device[key] for key in ("name", "group", "group_id")}
            if device["id"] in managed_ids and not _private_key_marker(device["note"]):
                metadata["note"] = device["note"]
            encoded_metadata = json.dumps(metadata, ensure_ascii=True)
            for alias, kind in aliases.items():
                lines.append(f"\nHost {alias}\n")
                lines.append(f"{TRANSFER_METADATA_PREFIX}{encoded_metadata}\n")
                note = device.get("connection_notes", {}).get(kind, "")
                if note and not _private_key_marker(note):
                    lines.extend(f"{CONNECTION_NOTE_PREFIX}{part}\n" for part in note.splitlines())
                lines.extend(f"  {option}\n" for option in (
                    f"HostName {device['endpoints'][kind]}", f"User {device['user']}",
                    f"Port {device['port']}",
                ))
                if "proxyjump" in block["options"] or device["proxy_jump"]:
                    lines.append(f"  ProxyJump {device['proxy_jump'] or 'none'}\n")
                lines.extend(f"  {option}\n" for option in options)
        return {"filename": "ssh-manager.conf", "content": "".join(lines), "warnings": list(dict.fromkeys(warnings))}

    def _inspect_transfer(self, content, revision):
        snapshot = self._snapshot()
        if snapshot["revision"] != revision:
            raise RevisionConflict("SSH configuration changed since it was loaded. Reload before applying.")
        candidates, warnings = _transfer_blocks(content)
        devices = {d["alias"].lower(): d for d in snapshot["devices"]}
        generated = {alias.lower() for alias in snapshot["state"].get("generated_aliases", [])}
        occurrences = {}
        for _, block in snapshot["all_blocks"]:
            if block["kind"] == "host":
                for name in set(v.lower() for v in block["args"]):
                    occurrences[name] = occurrences.get(name, 0) + 1
        for folded, candidate in candidates.items():
            alias, fields = candidate["alias"], candidate["fields"]
            existing = devices.get(folded)
            if folded in generated:
                candidate["blocked"] = "Edit the primary alias to change this generated endpoint."
            elif occurrences.get(folded, 0) > (1 if existing else 0):
                candidate["blocked"] = "This alias is defined in an unmanaged or ambiguous Host block."
            note = "\n".join(candidate["notes"])
            host = fields.get("hostname", existing["endpoints"][existing["active"]] if existing else alias)
            user = fields.get("user", existing["user"] if existing else getpass.getuser())
            port = fields.get("port", existing["port"] if existing else 22)
            jump = fields.get("proxyjump", existing["proxy_jump"] if existing else "")
            explicit_direct = fields.get("proxyjump", "").lower() == "none"
            entry = {"alias": alias, "host": host, "user": user, "port": port, "proxy_jump": jump,
                     "existing": bool(existing or occurrences.get(folded)), "connection_note": note}
            try:
                host, user, port = _host(host), _user(user), _port(port)
                if "hostname" in fields and "%" in host:
                    raise ValidationError("Scoped IPv6 HostName addresses are not supported for import.")
                jump = validate_proxy_jump("" if explicit_direct else jump)
                if existing:
                    _, original, _ = snapshot["sources"][existing["id"]]
                    if "proxycommand" in original["options"] and (explicit_direct or jump != existing["proxy_jump"]):
                        raise ValidationError("This alias uses ProxyCommand. Edit its route in OpenSSH config.")
                    device = deepcopy(existing)
                    if len(device["endpoint_aliases"]) > 1:
                        entry["affected_aliases"] = [device["alias"], *device["endpoint_aliases"].values()]
                else:
                    device = {"alias": alias, "group": _group(alias), "active": _classify(alias, host), "endpoints": {}}
                metadata = candidate.get("metadata", {})
                device.update({key: value for key, value in metadata.items() if not existing or key == "note"})
                kind = device["active"]
                device["endpoints"][kind] = host
                device.update(user=user, port=port, proxy_jump=jump)
                if candidate["notes"]:
                    device.setdefault("connection_notes", {})[kind] = note
                candidate["device"] = _normalize_device(device)
                candidate["explicit_direct"] = explicit_direct
                entry.update(host=host, user=user, port=port, proxy_jump=jump)
            except ValidationError as exc:
                candidate.setdefault("blocked", str(exc))
                # A blocked row needs its alias and reason, not unsanitized input values.
                entry.update(host="", user="", port=None, proxy_jump="", connection_note="")
            if candidate.get("blocked"):
                entry["blocked"] = candidate["blocked"]
            candidate["entry"] = entry
        return snapshot, candidates, warnings

    def inspect_import(self, content, revision):
        _, candidates, warnings = self._inspect_transfer(content, revision)
        return {"revision": revision, "entries": [candidate["entry"] for candidate in candidates.values()], "warnings": warnings}

    def _import_changes(self, content, revision, aliases):
        snapshot, candidates, warnings = self._inspect_transfer(content, revision)
        if not isinstance(aliases, list) or not aliases or len(aliases) > 200:
            raise ValidationError("Select at least one connection to import.")
        selected = [_alias(alias).lower() for alias in aliases]
        if len(set(selected)) != len(selected):
            raise ValidationError("Selected aliases must be unique.")
        devices = {device["id"]: device for device in snapshot["devices"]}
        options = {}
        for alias in selected:
            candidate = candidates.get(alias)
            if not candidate or candidate.get("blocked"):
                raise ValidationError(f"Alias {alias} cannot be imported.")
            device = candidate["device"]
            device_id = device["id"]
            if device_id in devices and devices[device_id]["alias"].lower() != alias:
                raise ValidationError(f"Alias {alias} collides with an existing device ID.")
            devices[device_id] = device
            options[device_id] = (candidate["options"], candidate["explicit_direct"])
        return list(devices.values()), options, warnings

    def preview_import(self, content, revision, aliases):
        devices, options, warnings = self._import_changes(content, revision, aliases)
        result, _ = self._plan(devices, revision, import_options=options)
        result["warnings"].extend(warnings)
        return result

    def save_import(self, content, revision, aliases):
        devices, options, warnings = self._import_changes(content, revision, aliases)
        result = self.save(devices, revision, import_options=options)
        result["warnings"].extend(warnings)
        return result

    def diagnostic_trust(self, aliases, revision):
        """Project literal settings without letting ssh evaluate Match exec or ProxyCommand."""
        snapshot = self._snapshot()
        if snapshot["revision"] != revision:
            raise RevisionConflict("配置已被其它程序修改，请刷新后重新操作。")
        trust = {"hostkeyalias", "userknownhostsfile", "globalknownhostsfile", "revokedhostkeys",
                 "hostkeyalgorithms", "knownhostscommand", "verifyhostkeydns"}
        credentials = {"identityfile", "certificatefile", "identitiesonly", "identityagent"}
        routing = {"hostname", "port", "user", "proxyjump", "proxycommand"}
        requested = dict(zip(aliases, (trust | routing, trust | credentials | routing)))
        settings = {alias: {} for alias in aliases}
        exact = set()
        for _, block in snapshot["all_blocks"]:
            for alias, keys in requested.items():
                relevant = keys.intersection(block["options"])
                if block["alias"] and block["alias"].lower() == alias.lower():
                    if alias in exact:
                        raise ValidationError("此路径包含重复的 SSH 别名，请在终端测试。")
                    exact.add(alias)
                    for line in block["raw"].splitlines()[1:]:
                        key, values = _directive(line)
                        if key in relevant and values:
                            settings[alias].setdefault(key, []).append(values)
                elif relevant and block["alias"] is None and (block["kind"] == "match" or any(
                    fnmatch.fnmatchcase(alias.lower(), arg.lstrip("!").lower()) for arg in block["args"]
                )):
                    raise ValidationError("此路径依赖 Host 通配符或 Match 中的 SSH 设置，请在终端测试。")
        for path, data in snapshot["blobs"].items():
            if not data or path == self.state_path:
                continue
            for line in data.decode("utf-8").splitlines():
                key, values = _directive(line)
                if key in {"host", "match"}:
                    break
                if values and any(key in keys for keys in requested.values()):
                    raise ValidationError("此路径依赖全局 SSH 设置，请在终端测试。")
        for options in settings.values():
            if (options.get("knownhostscommand", [["none"]])[0] != ["none"]
                    or options.get("verifyhostkeydns", [["no"]])[0] != ["no"]
                    or options.get("proxycommand", [["none"]])[0] != ["none"]):
                raise ValidationError("此路径使用自定义信任或代理命令，请在终端测试。")
            for key in ("identityfile", "certificatefile", "identityagent", "userknownhostsfile",
                        "globalknownhostsfile", "revokedhostkeys"):
                for values in options.get(key, []):
                    for index, value in enumerate(values):
                        if value == "none" or (key == "identityagent" and value == "SSH_AUTH_SOCK"):
                            continue
                        if "%" in value or "$" in value or not value.startswith(("/", "~/")):
                            raise ValidationError("此路径使用动态 SSH 信任或密钥文件路径，请在终端测试。")
                        if value.startswith("~/"):
                            values[index] = str(self.ssh_dir.parent / value[2:])
        return settings

    def _check_import_include(self, snapshot):
        """Avoid duplicating an existing Include or moving it across SSH scopes."""
        included = False
        managed_path = self.managed_path.absolute()
        for path, data in snapshot["blobs"].items():
            if not data or path in (self.managed_path, self.state_path):
                continue
            first = True
            for line in data.decode("utf-8").splitlines():
                key, args = _directive(line)
                if not key:
                    continue
                if key == "include":
                    for value in args:
                        pattern = Path(os.path.expanduser(value))
                        if not pattern.is_absolute():
                            pattern = self.ssh_dir / pattern
                        if not managed_path.match(os.path.abspath(pattern)):
                            continue
                        if included or path != self.config_path or not first or args != ["config.d/robot-manager.conf"]:
                            raise ValidationError("The managed SSH file is already included in another scope. Review its Include rules before importing.")
                        included = True
                first = False
        return included

    def _plan(self, devices: Any, expected_revision: str, *, import_options=None) -> tuple[dict[str, Any], dict[Path, bytes]]:
        snapshot = self._snapshot()
        if expected_revision != snapshot["revision"]:
            raise RevisionConflict("SSH configuration changed since it was loaded. Reload before applying.")
        preserve_include = import_options is not None and self._check_import_include(snapshot)
        if not isinstance(devices, list) or len(devices) > 200:
            raise ValidationError("Devices must be a list with at most 200 entries.")
        normalized = [_normalize_device(device) for device in devices]
        ids = [d["id"] for d in normalized]
        primary_aliases = {d["alias"].lower() for d in normalized}
        if len(set(ids)) != len(ids) or len(primary_aliases) != len(normalized):
            raise ValidationError("Device IDs and aliases must be unique.")
        sources = snapshot["sources"]
        stored = normalized if import_options is None else [d for d in normalized if d["id"] in import_options
                  or d["id"] not in sources or sources[d["id"]][0] == self.managed_path]
        old_managed_aliases = {entry["alias"] for entry in snapshot["state"]["devices"]}
        old_generated = set(snapshot["state"].get("generated_aliases", []))
        migrated_blocks = {id(sources[d["id"]][1]) for d in stored if d["id"] in sources and sources[d["id"]][0] == self.config_path}
        main_blocks = [b for p, b in snapshot["all_blocks"] if p == self.config_path]
        if migrated_blocks:
            if any(b["kind"] == "match" for b in main_blocks):
                raise ValidationError("This main SSH config contains Match rules. Automatic migration is blocked because first-match behavior cannot be safely preserved.")
            lines = snapshot["main"].splitlines(keepends=True)
            first_scope = min((b["start"] for b in main_blocks), default=len(lines))
            for line in lines[:first_scope]:
                key, args = _directive(line)
                if key and not (key == "include" and args == ["config.d/robot-manager.conf"]):
                    raise ValidationError("Global options or Include directives precede the imported Host blocks. Automatic migration is blocked to preserve OpenSSH first-value behavior.")
            for block in main_blocks:
                if id(block) not in migrated_blocks:
                    continue
                for earlier in main_blocks:
                    if earlier["start"] >= block["start"]:
                        break
                    if earlier["kind"] == "host" and not earlier["alias"]:
                        raise ValidationError("A pattern or multi-name Host block precedes an imported alias. Automatic migration is blocked to preserve first-value behavior.")
                for line in lines[:block["start"]]:
                    key, args = _directive(line)
                    if key == "include" and args != ["config.d/robot-manager.conf"]:
                        raise ValidationError("An Include directive precedes an imported alias. Review its precedence before migration.")
        external_aliases = set()
        for path, block in snapshot["all_blocks"]:
            if path == self.managed_path and block["alias"] in old_managed_aliases | old_generated:
                continue
            if path == self.config_path and id(block) in migrated_blocks:
                continue
            if block["kind"] == "host":
                for name in block["args"]:
                    try:
                        external_aliases.add(_alias(name).lower())
                    except ValidationError:
                        pass
        if {device["alias"].lower() for device in stored} & external_aliases:
            raise ValidationError("An alias collides with an existing unmanaged Host block.")
        generated: list[str] = []
        chunks = [HEADER]
        raw_managed = {block["alias"]: block["raw"] for path, block in snapshot["all_blocks"]
                       if path == self.managed_path and block["alias"]}
        for device in stored:
            source_info = sources.get(device["id"])
            source, old = (source_info[1], source_info[2]) if source_info else (None, None)
            preserve = import_options is not None and device["id"] not in import_options
            explicit_direct = False
            if import_options and device["id"] in import_options:
                options, explicit_direct = import_options[device["id"]]
                source = _replace_transfer_options(source, device["alias"], options)
            original = raw_managed.get(device["alias"]) if preserve else None
            rendered = original or _render_block(source, old, device, device["alias"], device["active"],
                                                explicit_direct=explicit_direct)
            chunks.append("\n" + rendered)
            endpoints = [kind for kind, value in device["endpoints"].items() if value]
            if len(endpoints) > 1:
                for kind in endpoints:
                    endpoint_alias = _alias(device["alias"] + SUFFIXES[kind])
                    if endpoint_alias.lower() in primary_aliases | external_aliases | {alias.lower() for alias in generated}:
                        raise ValidationError(f"Generated alias {endpoint_alias} collides with an existing alias. Choose a different primary alias.")
                    generated.append(endpoint_alias)
                    original = raw_managed.get(endpoint_alias) if preserve else None
                    rendered = original or _render_block(source, old, device, endpoint_alias, kind,
                                                        explicit_direct=explicit_direct)
                    chunks.append("\n" + rendered)
        previous_managed = snapshot["managed"]
        if previous_managed:
            # Preserve annotations outside managed Host blocks, too. Refuse
            # unknown executable scopes rather than reorder their semantics.
            remainder_lines = previous_managed.splitlines(keepends=True)
            managed_remove = set()
            managed_block_list = _blocks(previous_managed)
            for block in managed_block_list:
                if block["alias"]:
                    managed_remove.update(range(block["start"], block["end"]))
                elif block["raw"] != "Host *\n" or not previous_managed.endswith(SCOPE_RESET):
                    raise ValidationError("The managed config contains an external Match or pattern block. Review the manual edit before saving.")
            remainder = "".join(line for i, line in enumerate(remainder_lines) if i not in managed_remove)
            if remainder.startswith(HEADER):
                remainder = remainder[len(HEADER):]
            if remainder.endswith(SCOPE_RESET):
                remainder = remainder[:-len(SCOPE_RESET)]
            if remainder.strip():
                if any(_directive(line)[0] for line in remainder.splitlines()):
                    raise ValidationError("The managed config contains external global directives. Review the manual edit before saving.")
                chunks.append("\n" + remainder.strip("\r\n") + "\n")
        chunks.append(SCOPE_RESET)
        managed = "".join(chunks)
        lines = snapshot["main"].splitlines(keepends=True)
        removal: set[int] = set()
        for path, block in snapshot["all_blocks"]:
            if path == self.config_path and id(block) in migrated_blocks:
                removal.update(range(block["start"], block["end"]))
        remaining = [line for i, line in enumerate(lines) if i not in removal]
        # Remove only an exact standalone Include for our own file. Other
        # includes (including globs and multiple patterns) stay as written.
        if preserve_include:
            main = "".join(remaining)
        else:
            remaining = [line for line in remaining if not (_directive(line)[0] == "include" and _directive(line)[1] == ["config.d/robot-manager.conf"])]
            main = INCLUDE_LINE + "".join(remaining)
        state = json.dumps({"version": 1, "devices": stored, "generated_aliases": generated}, ensure_ascii=False, indent=2) + "\n"
        # Install targets before enabling their Include in the main config.
        outputs = {self.managed_path: managed.encode(), self.state_path: state.encode(), self.config_path: main.encode()}
        changed = {path: content for path, content in outputs.items() if snapshot["blobs"].get(path) != content}
        diff = "".join("".join(difflib.unified_diff((snapshot["blobs"].get(path) or b"").decode().splitlines(keepends=True), content.decode().splitlines(keepends=True), fromfile=str(path) + " (current)", tofile=str(path) + " (proposed)")) for path, content in changed.items())
        result = {"revision": snapshot["revision"], "devices": normalized, "diff": diff, "changed_files": [str(p) for p in changed], "warnings": snapshot["warnings"], "read_only": bool(self.read_only_reason), "read_only_reason": self.read_only_reason or ""}
        return result, changed

    def preview(self, devices: Any, expected_revision: str) -> dict[str, Any]:
        return self._plan(devices, expected_revision)[0]

    def _check_write_paths(self) -> None:
        if self.ssh_dir.is_symlink():
            raise WriteRestrictedError("Refusing to write through a symlinked SSH directory.")
        for path in (self.config_path, self.managed_path.parent, self.managed_path, self.state_path, self.ssh_dir / ".robot-manager.lock", self.ssh_dir / "robot-manager-backups"):
            if path.is_symlink():
                raise WriteRestrictedError(f"Refusing to replace a symlink: {path}")

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        descriptor, name = tempfile.mkstemp(prefix=".robot-manager-", dir=path.parent)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def save(self, devices: Any, expected_revision: str, *, import_options=None) -> dict[str, Any]:
        result, changes = self._plan(devices, expected_revision, import_options=import_options)
        if self.read_only_reason:
            raise WriteRestrictedError(self.read_only_reason)
        if not changes:
            return {**result, "saved": False, "backup_dir": ""}
        try:
            self._check_write_paths()
            self.ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (self.ssh_dir / ".robot-manager.lock").open("a+b") as lock:
                os.fchmod(lock.fileno(), 0o600)
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RevisionConflict("Another SSH manager save is in progress. Reload and retry.") from exc
                result, changes = self._plan(devices, expected_revision, import_options=import_options)
                self._check_write_paths()
                originals = {path: path.read_bytes() if path.exists() else None for path in changes}
                backup_root = self.ssh_dir / "robot-manager-backups"
                backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
                backup = backup_root / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ-") + expected_revision[:12])
                backup.mkdir(mode=0o700)
                manifest = {}
                for path, data in originals.items():
                    relative = str(path.relative_to(self.ssh_dir))
                    manifest[relative] = {"existed": data is not None}
                    if data is not None:
                        backup_path = backup / relative
                        backup_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        self._atomic_write(backup_path, data)
                self._atomic_write(backup / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())
                written = []
                try:
                    for path, data in changes.items():
                        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        self._atomic_write(path, data)
                        written.append(path)
                except OSError:
                    for path in reversed(written):
                        original = originals[path]
                        if original is None:
                            path.unlink(missing_ok=True)
                        else:
                            self._atomic_write(path, original)
                    raise
                return {**result, "saved": True, "revision": self._snapshot()["revision"], "backup_dir": str(backup)}
        except (OSError, WriteRestrictedError) as exc:
            self.read_only_reason = f"SSH config cannot be written in this environment: {exc}"
            raise WriteRestrictedError(self.read_only_reason) from exc


def discover(ssh_dir: str | Path | None = None) -> dict[str, Any]:
    return SSHConfigManager(ssh_dir).discover()


def preview(devices: Any, expected_revision: str, ssh_dir: str | Path | None = None) -> dict[str, Any]:
    return SSHConfigManager(ssh_dir).preview(devices, expected_revision)


def save(devices: Any, expected_revision: str, ssh_dir: str | Path | None = None) -> dict[str, Any]:
    return SSHConfigManager(ssh_dir).save(devices, expected_revision)
