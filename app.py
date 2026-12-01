#!/usr/bin/env python3
"""Loopback-only SSH address editor. Python 3.9+, no third-party packages."""
from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import secrets
import shlex
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from ssh_config import SSHConfigManager, ValidationError, RevisionConflict, WriteRestrictedError, _alias
from browser_session import BrowserActivity, active_url, launch_record, serve_until_closed
from inventory import Inventory, endpoints, entry
import network_diagnostics
import terminal_setup

BASE = Path(__file__).resolve().parent
KINDS = ("direct", "wired", "wifi", "tailscale")
SUFFIXES = {"direct": "-direct", "wired": "-cable", "wifi": "-wifi", "tailscale": "-ts"}
MAX_BODY = 512 * 1024
ASSETS = {
    "/": ("inventory.html", "text/html; charset=utf-8"),
    "/settings": ("index.html", "text/html; charset=utf-8"),
    "/inventory.css": ("inventory.css", "text/css; charset=utf-8"),
    "/inventory.js": ("inventory.js", "application/javascript; charset=utf-8"),
    "/favicon.png": ("favicon.png", "image/png"),
    "/i18n.js": ("i18n.js", "application/javascript; charset=utf-8"),
    "/browser-session.js": ("browser-session.js", "application/javascript; charset=utf-8"),
}


class APIError(Exception):
    def __init__(self, message, status=400):
        self.message = message
        self.status = status
        super().__init__(message)


def install_command():
    return "/bin/zsh " + shlex.quote(str(BASE / "launch.command")) + " --repair"


def terminal_report(home):
    try:
        result = terminal_setup.plan(home).to_dict()
        changes = result.get("files", [])
        pending = bool(result.get("changed")) or any(
            item.get("changed", False) for item in changes if isinstance(item, dict)
        )
        failed = not result.get("can_apply", True)
        return {
            **result,
            "status": "error" if failed else "pending" if pending else "ok",
            "summary": "终端配置有新改动，需要检查" if failed else "有终端配置需要整理" if pending else "终端配置检查通过",
            "install_command": install_command(),
        }
    except Exception as exc:
        return {"status": "error", "summary": str(exc), "install_command": install_command()}


def device_target(device, kind):
    if kind not in KINDS:
        raise APIError("请选择现有地址、有线、Wi-Fi 或 Tailscale。")
    host = device.get("endpoints", {}).get(kind, "")
    if not host:
        raise APIError("这个连接方式还没有保存地址。")
    aliases = device.get("endpoint_aliases", {})
    alias = aliases.get(kind)
    if not alias:
        alias = device["alias"] if kind == device.get("active") else device["alias"] + SUFFIXES[kind]
    return host, int(device.get("port", 22)), alias


def ssh_command(device, kind, route_options=()):
    _host, _port, alias = device_target(device, kind)
    return shlex.join(["ssh", *route_options, alias])


def terminal_launch(device, kind, terminal, route_options=()):
    """Launch only a saved, validated alias. Never interpolate values into scripts."""
    command = ssh_command(device, kind, route_options)
    _host, _port, alias = device_target(device, kind)
    if sys.platform != "darwin":
        raise APIError("自动打开终端只支持 macOS；请复制连接命令。")
    if terminal == "iterm2":
        # Script source is constant; the SSH command is passed as an argv value.
        script = '''on run argv
set sessionCommand to item 1 of argv
tell application id "com.googlecode.iterm2"
activate
create window with default profile command sessionCommand
end tell
end run'''
        process = subprocess.run(
            ["/usr/bin/osascript", "-e", script, command],
            capture_output=True, text=True, timeout=20,
        )
    elif terminal == "terminal":
        script = '''on run argv
tell application id "com.apple.Terminal"
activate
do script (item 1 of argv)
end tell
end run'''
        process = subprocess.run(
            ["/usr/bin/osascript", "-e", script, command],
            capture_output=True, text=True, timeout=20,
        )
    elif terminal == "ghostty":
        # A command-line override applies to this new window, not global config.
        # xterm-256color also works on remote hosts without Ghostty terminfo.
        process = subprocess.run(
            ["/usr/bin/open", "-na", "Ghostty", "--args", "--term=xterm-256color", "-e", "/usr/bin/ssh",
             *route_options, alias],
            capture_output=True, text=True, timeout=20,
        )
    else:
        raise APIError("请选择 iTerm2、Ghostty 或系统终端。")
    if process.returncode:
        detail = (process.stderr or process.stdout).strip()[-1200:]
        raise APIError("终端未能打开；可以复制连接命令。" + (" " + detail if detail else ""), 503)
    return {"ok": True, "command": command, "message": "已请求打开终端；登录或主机密钥提示在终端中处理。"}


def find_jump(devices, alias):
    alias = _alias(alias)
    matches = [(device, kind) for device in devices for kind, saved in device["endpoint_aliases"].items()
               if saved.lower() == alias.lower() and device["endpoints"][kind]]
    if len(matches) != 1:
        raise APIError("请选择管理器中已保存的跳板别名。")
    return matches[0]


def route_selection(body, device):
    mode = body.get("mode", "auto")
    if mode not in ("auto", "direct", "jump"):
        raise APIError("请选择自动、直连或跳板路径。")
    override = body.get("jump_alias", "")
    if override:
        if mode == "direct":
            raise APIError("直连测试不能指定跳板。")
        override = _alias(override)
    spec = "" if mode == "direct" else override or device["proxy_jump"]
    if mode == "jump" and not spec:
        raise APIError("请先选择或保存跳板别名。")
    return spec, override


def diagnostic_jump(devices, device, kind, spec):
    if "," in spec:
        raise APIError("多跳路径请在终端测试。管理页逐段检测支持一个已保存的跳板。")
    user, _, hop_name = spec.rpartition("@")
    alias, _, port = hop_name.partition(":")
    if alias.startswith("["):
        raise APIError("请保存这个跳板并为它设置别名，再检测逐段连通性。")
    jump, jump_kind = find_jump(devices, alias)
    if jump["proxy_jump"]:
        raise APIError("该跳板还配置了上游跳板，请在终端测试这条多跳路径。")
    host, jump_port, jump_alias = device_target(jump, jump_kind)
    target_host, target_port, target_alias = device_target(device, kind)
    jump_port = int(port) if port else jump_port
    if jump_alias.lower() == target_alias.lower() or (host.lower(), jump_port) == (target_host.lower(), target_port):
        raise APIError("跳板不能与目标是同一个 SSH 地址。")
    return {"alias": jump_alias, "spec": spec, "host": host, "port": jump_port,
            "user": user or jump["user"], "kind": jump_kind, "target_alias": target_alias}


def tcp_probe(device, kind):
    host, port, _alias = device_target(device, kind)
    start = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=3):
            pass
        return {
            "ok": True, "host": host, "port": port,
            "latency_ms": round((time.monotonic() - start) * 1000, 1),
            "message": "SSH TCP 端口可达；尚未验证登录或设备身份。",
            "via_jump": False,
        }
    except (OSError, TimeoutError) as exc:
        message = "本机直连端口失败。"
        if device.get("proxy_jump"):
            message += "此入口配置了跳板；这个测试不经过跳板，请在终端验证 SSH。"
        return {"ok": False, "host": host, "port": port, "message": message + " " + str(exc), "via_jump": False}


class ManagerServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, home, read_only=False):
        self.home = Path(home).expanduser().resolve()
        self.read_only = read_only
        reason = "当前为预览模式；请运行一键启动入口应用配置。" if read_only else None
        self.manager = SSHConfigManager(self.home / ".ssh", read_only_reason=reason)
        self.token = secrets.token_urlsafe(32)
        self.mutation_lock = threading.Lock()
        self.browser_activity = None
        super().__init__(address, Handler)

    @property
    def origin(self):
        return "http://127.0.0.1:" + str(self.server_address[1])

    @property
    def url(self):
        return self.origin + "/#token=" + self.token

    def state(self):
        state = self.manager.discover()
        state["paths"]["lookup"] = str(BASE / "ssh_lookup.py")
        return {
            **state,
            "read_only": self.read_only or state.get("read_only", False),
            "installed": not self.read_only,
            "install_command": install_command(),
            "paths": {**state.get("paths", {}), "ssh_config": str(self.home / ".ssh/config"), "project": str(BASE)},
            "terminal_report": terminal_report(self.home),
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "RobotSSH/1.0"

    def log_message(self, fmt, *args):
        # Do not log request bodies, browser tokens, addresses or SSH commands.
        pass

    def _headers(self, status, content_type, length):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def _check(self, api=False):
        expected_host = "127.0.0.1:" + str(self.server.server_address[1])
        if self.headers.get("Host") != expected_host:
            raise APIError("不接受这个访问地址，请使用启动时显示的本机链接。", 403)
        origin = self.headers.get("Origin")
        if origin and origin != self.server.origin:
            raise APIError("不接受来自其它页面的请求。", 403)
        if api and not secrets.compare_digest(self.headers.get("X-SSH-Manager-Token", ""), self.server.token):
            raise APIError("页面会话已失效，请使用启动时显示的完整链接重新打开。", 403)

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise APIError("请求长度无效。")
        if length < 1 or length > MAX_BODY:
            raise APIError("请求为空或超过大小限制。", 413)
        if self.headers.get("Content-Type", "").split(";", 1)[0] != "application/json":
            raise APIError("请求必须使用 JSON。", 415)
        try:
            value = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeError):
            raise APIError("JSON 内容无效。")
        if not isinstance(value, dict):
            raise APIError("请求格式无效。")
        return value

    def _device(self, body, state=None):
        if state is None:
            state = self.server.manager.discover()
        revision = body.get("revision")
        if revision and revision != state["revision"]:
            raise RevisionConflict("配置已被其它程序修改，请刷新后重新操作。")
        for device in state["devices"]:
            if device["id"] == body.get("device_id"):
                return device
        raise APIError("设备入口不存在，请先保存或刷新。", 404)

    def _exception(self, exc):
        if isinstance(exc, APIError):
            self._json({"error": exc.message, "message": exc.message}, exc.status)
        elif isinstance(exc, RevisionConflict):
            self._json({"error": str(exc), "message": str(exc)}, 409)
        elif isinstance(exc, (PermissionError, WriteRestrictedError)):
            self._json({"error": "当前进程无法写入用户配置。请运行一键启动入口。", "message": str(exc), "install_command": install_command()}, 403)
        elif isinstance(exc, (ValidationError, ValueError, TypeError)):
            self._json({"error": str(exc), "message": str(exc)}, 400)
        else:
            self._json({"error": "操作未完成：" + str(exc), "message": str(exc)}, 500)

    def _inventory_state(self):
        with self.server.mutation_lock:
            state = self.server.state()
            state["entries"] = (
                [entry(row) for row in endpoints(state["devices"])] if self.server.read_only or state["read_only"]
                else Inventory(self.server.home).read(state)
            )
            group_ids = {device["id"]: device["group_id"] for device in state["devices"]}
            group_names = {}
            for item in state["entries"]:
                item["group_id"] = group_ids[item["device_id"]]
                item["group"] = group_names.setdefault(item["group_id"], item["group"])
        return state

    def _save_devices(self, body, *, import_config=False):
        current = self.server.manager.discover()
        if body["revision"] != current["revision"]:
            raise RevisionConflict("配置已被其它程序修改，请刷新后重新操作。")
        if import_config:
            result = self.server.manager.save_import(body["content"], body["revision"], body.get("aliases"))
        else:
            result = self.server.manager.save(body["devices"], body["revision"])
        inventory = Inventory(self.server.home)
        inventory_error = False
        try:
            inventory.sync(current)
        except (OSError, sqlite3.Error):
            inventory_error = True
        try:
            inventory.sync(self.server.manager.discover())
        except (OSError, sqlite3.Error):
            inventory_error = True
        result["message"] = "SSH 配置已导入。" if import_config else "SSH 地址已保存。"
        if inventory_error:
            result["inventory_warning"] = "SSH 已保存，SQLite 台账同步遇到问题。"
        return result

    def _diagnose(self, body):
        state = self.server.manager.discover()
        device = self._device(body, state)
        kind = body.get("kind")
        if kind not in KINDS:
            raise APIError("请选择要测试的连接方式。")
        host = body.get("host", device["endpoints"][kind])
        if not host:
            raise APIError("请先填写测试地址。")
        spec, _override = route_selection(body, device)
        ssh_dir = self.server.home / ".ssh"
        if spec:
            if host != device["endpoints"][kind]:
                raise APIError("通过跳板测试前，请先保存目标地址。")
            hop = diagnostic_jump(state["devices"], device, kind, spec)
            settings = self.server.manager.diagnostic_trust((hop["target_alias"], hop["alias"]), state["revision"])
            report = network_diagnostics.diagnose_jump(host, device["port"], device["user"], hop, ssh_dir, settings)
        else:
            report = network_diagnostics.diagnose(host, device["port"], device["user"], kind, ssh_dir)
            report.update({"via_jump": False, "path": "direct"})
            if device["proxy_jump"]:
                report["notice"] = "此入口配置了跳板机。本次结果为 Mac 直连诊断。"
        if not self.server.read_only:
            try:
                Inventory(self.server.home).record(device["id"], kind, report)
            except (OSError, sqlite3.Error):
                report["history_warning"] = "诊断已完成，SQLite 未能记录本次结果。"
        return report

    def _connect(self, body):
        state = self.server.manager.discover()
        device = self._device(body, state)
        kind = body.get("kind")
        terminal = body.get("terminal", "iterm2")
        _spec, override = route_selection(body, device)
        if override:
            jump, jump_kind = find_jump(state["devices"], override)
            jump_host, jump_port, jump_alias = device_target(jump, jump_kind)
            host, port, _alias = device_target(device, kind)
            if (jump_host.lower(), jump_port) == (host.lower(), port):
                raise APIError("跳板不能与目标是同一个 SSH 地址。")
            return terminal_launch(device, kind, terminal, route_options=("-J", jump_alias))
        if body.get("mode") == "direct" and device["proxy_jump"]:
            return terminal_launch(device, kind, terminal, route_options=("-o", "ProxyJump=none", "-o", "ProxyCommand=none"))
        return terminal_launch(device, kind, terminal)

    def do_GET(self):
        try:
            path = urlsplit(self.path).path
            self._check(api=path.startswith("/api/"))
            if path == "/api/state":
                self._json(self.server.state())
            elif path == "/api/inventory":
                self._json(self._inventory_state())
            elif path == "/api/network":
                self._json(network_diagnostics.network_snapshot())
            elif path == "/api/config/export":
                with self.server.mutation_lock:
                    result = self.server.manager.export_config()
                self._json(result)
            elif path in ASSETS:
                filename, content_type = ASSETS[path]
                body = (BASE / "ui" / filename).read_bytes()
                self._headers(200, content_type, len(body))
                self.wfile.write(body)
            elif path == "/favicon.ico":
                self._headers(204, "image/x-icon", 0)
            else:
                raise APIError("页面不存在。", 404)
        except Exception as exc:
            self._exception(exc)

    def do_POST(self):
        try:
            self._check(api=True)
            body = self._body()
            path = urlsplit(self.path).path
            if path in ("/api/preview", "/api/save"):
                if not isinstance(body.get("devices"), list) or not isinstance(body.get("revision"), str):
                    raise APIError("缺少设备列表或配置版本。")
                with self.server.mutation_lock:
                    if path == "/api/save":
                        if self.server.read_only:
                            raise WriteRestrictedError("预览模式不会修改用户配置。")
                        result = self._save_devices(body)
                    else:
                        result = self.server.manager.preview(body["devices"], body["revision"])
                self._json(result)
            elif path in ("/api/config/import/inspect", "/api/config/import/preview", "/api/config/import/apply"):
                if not isinstance(body.get("revision"), str) or not isinstance(body.get("content"), str):
                    raise APIError("请提供 OpenSSH 配置文本和当前配置版本。")
                with self.server.mutation_lock:
                    if path.endswith("/apply"):
                        if self.server.read_only:
                            raise WriteRestrictedError("预览模式不会修改用户配置。")
                        result = self._save_devices(body, import_config=True)
                    elif path.endswith("/preview"):
                        result = self.server.manager.preview_import(body["content"], body["revision"], body.get("aliases"))
                    else:
                        result = self.server.manager.inspect_import(body["content"], body["revision"])
                self._json(result)
            elif path == "/api/probe":
                self._json(tcp_probe(self._device(body), body.get("kind")))
            elif path == "/api/inventory/diagnose":
                self._json(self._diagnose(body))
            elif path == "/api/browser-session":
                activity = self.server.browser_activity
                if activity:
                    activity.update(body.get("page"), body.get("sequence"), body.get("active"))
                self._json({"managed": activity is not None})
            elif path == "/api/connect":
                if self.server.read_only:
                    raise APIError("预览模式请复制命令；运行启动入口后可直接打开终端。", 403)
                self._json(self._connect(body))
            elif path == "/api/terminal/repair":
                if self.server.read_only:
                    raise WriteRestrictedError("预览模式不会修改终端配置。")
                with self.server.mutation_lock:
                    result = terminal_setup.apply(terminal_setup.plan(self.server.home))
                self._json({"ok": True, "result": result, "terminal_report": terminal_report(self.server.home)})
            else:
                raise APIError("接口不存在。", 404)
        except Exception as exc:
            self._exception(exc)


def apply_setup(home):
    """Called only by the user-run launcher, not by the preview server."""
    plan = terminal_setup.plan(home)
    if not plan.can_apply:
        raise terminal_setup.TerminalSetupError("；".join(plan.errors))
    manager = SSHConfigManager(Path(home) / ".ssh")
    state = manager.discover()
    # Validate both independent changes before writing either configuration.
    manager.preview(state["devices"], state["revision"])
    terminal_result = terminal_setup.apply(plan)
    print("终端配置：已整理" if terminal_result.get("changed") else "终端配置：无需重复修改", flush=True)
    if terminal_result.get("backup_dir"):
        print("终端备份：", terminal_result["backup_dir"], flush=True)
    result = manager.save(state["devices"], state["revision"])
    print("SSH 配置已整理；现有地址和登录选项保持原值。", flush=True)
    backups = result.get("backup_path") or result.get("backup_dir") or result.get("backup_paths")
    if backups:
        print("SSH 备份：", backups, flush=True)


def run_manager(args, home, record=None):
    if args.apply:
        try:
            apply_setup(home)
        except Exception as exc:
            print("配置未能全部应用：" + str(exc), file=sys.stderr, flush=True)
            print("请保留此窗口中的备份信息；不会使用 sudo 或关闭安全校验。", file=sys.stderr)
            return 1
    try:
        server = ManagerServer(("127.0.0.1", args.port), home, read_only=args.read_only)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE and record is not None:
            print(f"端口 {args.port} 已被占用，连接台未启动。", file=sys.stderr)
            return 1
        if exc.errno == errno.EADDRINUSE:
            try:
                server = ManagerServer(("127.0.0.1", 0), home, read_only=args.read_only)
            except OSError as fallback:
                print("管理器无法启动：" + str(fallback), file=sys.stderr)
                return 1
        else:
            print("管理器无法启动：" + str(exc), file=sys.stderr)
            return 1
    try:
        if record is not None:
            server.browser_activity = BrowserActivity()
            record.write(server.url + "\n")
            record.flush()
        print("\nSSH 设备管理器 · 仅本机访问", flush=True)
        print(server.url, flush=True)
        if record is not None:
            print("关闭最后一个连接台标签页、关闭此终端窗口或按 Control+C 即可结束服务。", flush=True)
        else:
            print("按 Control+C 关闭。", flush=True)
        if not args.no_browser:
            subprocess.run(["/usr/bin/open", server.url], check=False)
        if record is not None:
            serve_until_closed(server, server.browser_activity)
        else:
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if record is not None:
            with server.mutation_lock:
                server.server_close()
        else:
            server.server_close()
    print("\n已关闭 SSH 管理器。", flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="本机 SSH 地址管理器")
    parser.add_argument("--home", default=str(Path.home()), help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=18766)
    parser.add_argument("--apply", action="store_true", help="备份并应用终端修复、整理 SSH 配置后启动")
    parser.add_argument("--read-only", action="store_true", help="只预览，不写用户配置")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--browser-session", action="store_true", help="关闭最后一个浏览器标签页时结束服务")
    args = parser.parse_args(argv)
    if args.apply and args.read_only:
        parser.error("--apply 和 --read-only 不能同时使用")
    if not 0 <= args.port <= 65535:
        parser.error("--port 必须介于 0 和 65535 之间")
    home = Path(args.home).expanduser().resolve()
    if not args.browser_session:
        return run_manager(args, home)
    try:
        with launch_record(home, args.port) as (record, owner):
            if owner:
                return run_manager(args, home, record)
            url = active_url(record, args.port)
            if not url:
                print("连接台正在启动或退出，请稍后再试。", file=sys.stderr)
                return 1
            print("连接台已在运行，使用当前会话。", flush=True)
            if not args.no_browser:
                subprocess.run(["/usr/bin/open", url], check=False)
            return 0
    except OSError as exc:
        print("无法启动连接台：" + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
