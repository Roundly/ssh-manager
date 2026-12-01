"""HTTP and launcher regressions without opening sockets or touching user files."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import shlex
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import app
from browser_session import BrowserActivity, HEARTBEAT_TIMEOUT, NAVIGATION_GRACE


class FakeSocket:
    def __init__(self, request):
        self.input = BytesIO(request)
        self.output = BytesIO()

    def makefile(self, mode, *args, **kwargs):
        return self.input if "r" in mode else self.output

    def sendall(self, value):
        self.output.write(value)


class BrowserActivityTests(unittest.TestCase):
    def test_navigation_and_other_tabs_keep_server_alive(self):
        clock = mock.Mock(return_value=0)
        session = BrowserActivity(clock)
        first, second = "a" * 32, "b" * 32
        session.update(first, 1, True)
        session.update(first, 2, False)
        clock.return_value = NAVIGATION_GRACE - 1
        session.update(second, 1, True)
        clock.return_value = 12
        self.assertFalse(session.expired())
        session.update(second, 2, False)
        clock.return_value = 12 + NAVIGATION_GRACE
        self.assertTrue(session.expired())

    def test_late_heartbeat_cannot_revive_a_closed_tab(self):
        clock = mock.Mock(return_value=0)
        session = BrowserActivity(clock)
        page = "a" * 32
        session.update(page, 2, False)
        session.update(page, 1, True)
        clock.return_value = NAVIGATION_GRACE
        self.assertTrue(session.expired())

    def test_disappearing_browser_times_out(self):
        clock = mock.Mock(return_value=0)
        session = BrowserActivity(clock)
        session.update("a" * 32, 1, True)
        clock.return_value = HEARTBEAT_TIMEOUT - 1
        self.assertFalse(session.expired())
        clock.return_value = HEARTBEAT_TIMEOUT
        self.assertTrue(session.expired())


class AppTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="terminal-manager-app-")
        self.home = Path(self.temporary.name) / "home"
        (self.home / ".ssh").mkdir(parents=True)
        self.config = self.home / ".ssh/config"
        self.original = b"Host workstation\n  HostName 192.0.2.42\n  User workstation\n  Port 22\n"
        self.config.write_bytes(self.original)
        self.manager = app.SSHConfigManager(self.home / ".ssh")
        self.server = SimpleNamespace(
            server_address=("127.0.0.1", 18766), origin="http://127.0.0.1:18766",
            token="unit-test-secret-token", manager=self.manager,
            home=self.home, read_only=False, mutation_lock=threading.Lock())
        self.server.state = self.manager.discover

    def tearDown(self):
        self.temporary.cleanup()

    def request(self, method, path, body=None, *, token=True, origin=None, host="127.0.0.1:18766"):
        payload = b"" if body is None else json.dumps(body).encode()
        headers = [f"{method} {path} HTTP/1.0", "Host: " + host]
        if token:
            headers.append("X-SSH-Manager-Token: " + (self.server.token if token is True else token))
        if origin is not None:
            headers.append("Origin: " + origin)
        if body is not None:
            headers.extend(["Content-Type: application/json", f"Content-Length: {len(payload)}"])
        connection = FakeSocket(("\r\n".join(headers) + "\r\n\r\n").encode() + payload)
        app.Handler(connection, ("127.0.0.1", 12345), self.server)
        response_headers, response_body = connection.output.getvalue().split(b"\r\n\r\n", 1)
        status = int(response_headers.splitlines()[0].split()[1])
        content_type = next((line for line in response_headers.splitlines()
                             if line.lower().startswith(b"content-type:")), b"")
        result = json.loads(response_body) if b"application/json" in content_type and response_body else response_body
        return status, result

    def test_api_rejects_missing_or_wrong_token_before_reading_state(self):
        with mock.patch.object(self.server, "state") as state:
            self.assertEqual(self.request("GET", "/api/state", token=False)[0], 403)
            self.assertEqual(self.request("GET", "/api/state", token="wrong-token")[0], 403)
            state.assert_not_called()

    def test_api_rejects_cross_origin_and_rebound_host_even_with_token(self):
        for options in ({"origin": "https://unrelated.example"}, {"origin": "null"},
                        {"host": "attacker.example:18766"}, {"host": "localhost:18766"}):
            with self.subTest(options=options):
                self.assertEqual(self.request("GET", "/api/state", **options)[0], 403)
        status, body = self.request("GET", "/api/state", origin=self.server.origin)
        self.assertEqual(status, 200)
        self.assertEqual(body["devices"][0]["alias"], "workstation")

    def test_save_revision_conflict_preserves_actual_file(self):
        state = self.manager.discover()
        status, result = self.request("POST", "/api/save",
                                      {"devices": state["devices"], "revision": "stale"})
        self.assertEqual(status, 409, result)
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertFalse((self.home / ".ssh/robot-manager-backups").exists())

    def test_device_row_identity_survives_same_names_and_rename(self):
        self.config.write_bytes(self.original + b"Host workstation-wifi\n  HostName 192.0.2.43\n  User workstation\n")
        _, state = self.request("GET", "/api/inventory")
        thor_group = state["entries"][0]["group_id"]
        self.assertEqual(state["entries"][1]["group_id"], thor_group)

        devices = state["devices"]
        for alias, name, host in (("workstation-b", "workstation", "192.0.2.44"),
                                  ("compute-a", "Compute Worker", "192.0.2.45"),
                                  ("compute-b", "Compute Worker", "192.0.2.46")):
            devices.append({"id": alias, "group_id": alias, "alias": alias, "name": name,
                            "user": "robot", "endpoints": {"wired": host}, "active": "wired"})
        status, response = self.request("POST", "/api/save", {"devices": devices, "revision": state["revision"]})
        self.assertEqual(status, 200, response)
        _, state = self.request("GET", "/api/inventory")
        self.assertEqual(len({item["group_id"] for item in state["entries"]}), 4)
        self.assertEqual({item["group_id"] for item in state["entries"] if item["group"] == "workstation"},
                         {thor_group, "workstation-b"})
        self.assertEqual({item["group_id"] for item in state["entries"] if item["group"] == "Compute Worker"},
                         {"compute-a", "compute-b"})

        config_before = self.config.read_bytes()
        managed_before = self.manager.managed_path.read_bytes()
        for device in state["devices"]:
            if device["group_id"] == thor_group:
                device["group"] = "实验室工作站"
        status, response = self.request("POST", "/api/save",
                                        {"devices": state["devices"], "revision": state["revision"]})
        self.assertEqual(status, 200, response)
        self.assertEqual(response["changed_files"], [str(self.manager.state_path)])
        self.assertEqual(self.config.read_bytes(), config_before)
        self.assertEqual(self.manager.managed_path.read_bytes(), managed_before)
        _, updated = self.request("GET", "/api/inventory")
        self.assertEqual({(d["alias"], d["group"]) for d in updated["entries"] if d["group_id"] == thor_group},
                         {("workstation", "实验室工作站"), ("workstation-wifi", "实验室工作站")})
        self.assertEqual(next(d["group"] for d in updated["entries"] if d["alias"] == "workstation-b"), "workstation")

    def test_candidate_diagnosis_follows_address_into_sqlite_only_after_save(self):
        status, state = self.request("GET", "/api/inventory")
        self.assertEqual(status, 200)
        report = {"host": "192.0.2.43", "port": 22, "checked_at": "2026-11-26T00:00:00+00:00",
                  "ssh": {"status": "ok"}}
        with mock.patch.object(app.network_diagnostics, "diagnose", return_value=report) as diagnose:
            status, response = self.request("POST", "/api/inventory/diagnose", {
                "device_id": "workstation", "kind": "direct", "host": report["host"], "revision": state["revision"],
            })
            self.assertEqual(status, 200, response)
            diagnose.assert_called_once_with(report["host"], 22, "workstation", "direct", self.home / ".ssh")
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertIsNone(self.request("GET", "/api/inventory")[1]["entries"][0]["latest"])

        state["devices"][0]["endpoints"]["direct"] = report["host"]
        status, response = self.request("POST", "/api/save", {
            "devices": state["devices"], "revision": state["revision"],
        })
        self.assertEqual(status, 200, response)
        entry = self.request("GET", "/api/inventory")[1]["entries"][0]
        self.assertEqual(entry["latest"]["host"], report["host"])
        self.assertEqual(entry["last_success"], report["checked_at"])
        self.assertEqual(entry["history"][0]["previous_host"], "192.0.2.42")

    def test_candidate_diagnosis_rejects_invalid_ipv6_scope_before_running_tools(self):
        state = self.manager.discover()
        with mock.patch.object(app.network_diagnostics, "run") as run:
            status, _ = self.request("POST", "/api/inventory/diagnose", {
                "device_id": "workstation", "kind": "direct", "host": "fe80::1%en0 -o Option=yes",
                "revision": state["revision"],
            })
        self.assertEqual(status, 400)
        run.assert_not_called()

    def test_routed_diagnosis_requires_saved_aliases_and_retains_direct_history(self):
        self.config.write_bytes(self.original + b"  ProxyJump gateway\n"
                                b"Host gateway\n  HostName 100.64.1.2\n  User operator\n"
                                b"  HostKeyAlias gateway-pinned\n")
        path = "/api/inventory/diagnose"
        request = {"device_id": "workstation", "kind": "direct", "revision": self.manager.discover()["revision"]}
        direct = {"host": "192.0.2.42", "port": 22, "checked_at": "2026-11-26T00:00:00+00:00",
                  "ssh": {"status": "failed"}}
        routed = {**direct, "path": "jump:gateway", "via_jump": True, "ssh": {"status": "ok"}}
        with mock.patch.object(app.network_diagnostics, "diagnose", return_value=direct) as local, \
                mock.patch.object(app.network_diagnostics, "diagnose_jump", return_value=routed) as jump:
            self.assertEqual(self.request("POST", path, {**request, "mode": "direct"})[0], 200)
            self.assertEqual(self.request("POST", path, {**request, "host": "192.0.2.43"})[0], 400)
            self.assertEqual(self.request("POST", path, {**request, "mode": "jump", "jump_alias": "unknown"})[0], 400)
            self.assertEqual(self.request("POST", path, request)[0], 200)
            local.assert_called_once()
            jump.assert_called_once()
            hop = jump.call_args.args[3]
            self.assertEqual((hop["alias"], hop["host"], hop["kind"]), ("gateway", "100.64.1.2", "tailscale"))
            self.assertEqual(jump.call_args.args[5]["gateway"]["hostkeyalias"], [["gateway-pinned"]])
        record = next(item for item in self.request("GET", "/api/inventory")[1]["entries"] if item["alias"] == "workstation")
        self.assertEqual({name: result["ssh"]["status"] for name, result in record["latest_by_route"].items()},
                         {"direct": "failed", "jump:gateway": "ok"})
        self.assertEqual(record["last_success_by_route"], {"jump:gateway": routed["checked_at"]})

    def test_read_only_mode_rejects_all_mutations_and_terminal_launch(self):
        self.server.read_only = True
        state = self.manager.discover()
        requests = [
            ("/api/save", {"devices": state["devices"], "revision": state["revision"]}),
            ("/api/terminal/repair", {}),
            ("/api/connect", {"device_id": "workstation", "kind": "direct", "terminal": "iterm2"}),
        ]
        with mock.patch.object(app, "terminal_launch") as launch, mock.patch.object(app.terminal_setup, "apply") as repair:
            for path, body in requests:
                with self.subTest(path=path):
                    self.assertEqual(self.request("POST", path, body)[0], 403)
            launch.assert_not_called()
            repair.assert_not_called()
        self.assertEqual(self.config.read_bytes(), self.original)

    def test_probe_uses_saved_endpoint_and_only_a_tcp_connection(self):
        connection = mock.MagicMock()
        with mock.patch.object(app.socket, "create_connection", return_value=connection) as tcp, \
                mock.patch.object(app.subprocess, "run") as run:
            status, result = self.request("POST", "/api/probe", {
                "device_id": "workstation", "kind": "direct", "host": "untrusted.example", "port": 2222})
        self.assertEqual(status, 200, result)
        self.assertTrue(result["ok"])
        self.assertFalse(result["via_jump"])
        self.assertIn("尚未验证登录", result["message"])
        tcp.assert_called_once_with(("192.0.2.42", 22), timeout=3)
        run.assert_not_called()

    def test_proxy_jump_probe_does_not_launch_ssh_or_claim_jump_success(self):
        device = self.manager.discover()["devices"][0]
        device["proxy_jump"] = "gateway"
        with mock.patch.object(app.socket, "create_connection", side_effect=TimeoutError("timed out")), \
                mock.patch.object(app.subprocess, "run") as run:
            result = app.tcp_probe(device, "direct")
        self.assertFalse(result["ok"])
        self.assertFalse(result["via_jump"])
        self.assertIn("不经过跳板", result["message"])
        run.assert_not_called()

    def test_terminal_dynamic_values_are_argv_not_applescript_source(self):
        # This deliberately exceeds normal alias validation to test the launcher
        # boundary itself. The real HTTP route obtains aliases from saved state.
        unusual_alias = 'host "quote"; $(echo UNEXPECTED)'
        device = {"alias": unusual_alias, "active": "direct", "port": 22,
                  "endpoints": {"direct": "192.0.2.42"}, "endpoint_aliases": {"direct": unusual_alias}}
        with mock.patch.object(app.sys, "platform", "darwin"), \
                mock.patch.object(app.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
            for terminal in ("iterm2", "terminal"):
                with self.subTest(terminal=terminal):
                    app.terminal_launch(device, "direct", terminal)
                    argv = run.call_args.args[0]
                    self.assertEqual(argv[:2], ["/usr/bin/osascript", "-e"])
                    self.assertNotIn(unusual_alias, argv[2])
                    self.assertNotIn("UNEXPECTED", argv[2])
                    self.assertIn("on run argv", argv[2])
                    self.assertEqual(shlex.split(argv[3]), ["ssh", unusual_alias])
                    self.assertNotIn("shell", run.call_args.kwargs)
            app.terminal_launch(device, "direct", "ghostty")
            self.assertEqual(run.call_args.args[0], ["/usr/bin/open", "-na", "Ghostty", "--args",
                                                   "--term=xterm-256color", "-e", "/usr/bin/ssh", unusual_alias])
            self.assertNotIn("shell", run.call_args.kwargs)

    def test_terminal_launch_only_uses_saved_alias_and_rejects_stale_revision(self):
        with mock.patch.object(app, "terminal_launch", return_value={"ok": True}) as launch:
            status, _ = self.request("POST", "/api/connect", {
                "device_id": "workstation", "kind": "direct", "terminal": "iterm2",
                "revision": self.manager.discover()["revision"], "alias": "attacker"})
            self.assertEqual(status, 200)
            self.assertEqual(launch.call_args.args[0]["alias"], "workstation")
            status, _ = self.request("POST", "/api/connect", {
                "device_id": "workstation", "kind": "direct", "revision": "stale"})
            self.assertEqual(status, 409)
            self.assertEqual(launch.call_count, 1)

    def test_plan_errors_are_reported_as_terminal_error(self):
        bad = SimpleNamespace(to_dict=lambda: {"can_apply": False, "files": [], "errors": ["missing .zshrc"]})
        with mock.patch.object(app.terminal_setup, "plan", return_value=bad):
            result = app.terminal_report(self.home)
        self.assertEqual(result["status"], "error")
        self.assertNotEqual(result["summary"], "终端配置检查通过")

    def test_apply_startup_failure_uses_temporary_home_and_does_not_start_http(self):
        stdout, stderr = StringIO(), StringIO()
        with mock.patch.object(app, "apply_setup", side_effect=PermissionError("sandbox denied user config")) as repair, \
                mock.patch.object(app, "ManagerServer") as server, \
                mock.patch.object(app.subprocess, "run") as launch, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            result = app.main(["--home", str(self.home), "--apply", "--no-browser"])
        self.assertEqual(result, 1)
        repair.assert_called_once_with(self.home.resolve())
        server.assert_not_called()
        launch.assert_not_called()
        self.assertIn("配置未能全部应用", stderr.getvalue())
        self.assertEqual(self.config.read_bytes(), self.original)

    def test_read_only_startup_never_applies_and_binds_only_loopback(self):
        server = SimpleNamespace(url="http://127.0.0.1:18766/#token=for-test",
                                 serve_forever=mock.Mock(side_effect=KeyboardInterrupt), server_close=mock.Mock())
        with mock.patch.object(app, "apply_setup") as repair, \
                mock.patch.object(app, "ManagerServer", return_value=server) as constructor, \
                mock.patch.object(app.subprocess, "run") as launch, \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            result = app.main(["--home", str(self.home), "--read-only", "--no-browser"])
        self.assertEqual(result, 0)
        repair.assert_not_called()
        constructor.assert_called_once_with(("127.0.0.1", 18766), self.home.resolve(), read_only=True)
        server.server_close.assert_called_once()
        launch.assert_not_called()

    def test_partial_startup_failure_keeps_backup_location_visible_and_exits(self):
        backup = self.home / "terminal-backups/initial"
        fake_plan = SimpleNamespace(can_apply=True)
        manager = mock.Mock()
        manager.discover.return_value = {"devices": [], "revision": "temporary-revision"}
        manager.save.side_effect = app.WriteRestrictedError("simulated SSH save denial")
        stdout, stderr = StringIO(), StringIO()
        with mock.patch.object(app.terminal_setup, "plan", return_value=fake_plan) as plan, \
                mock.patch.object(app.terminal_setup, "apply", return_value={"ok": True, "backup_dir": str(backup)}) as apply, \
                mock.patch.object(app, "SSHConfigManager", return_value=manager) as constructor, \
                mock.patch.object(app, "ManagerServer") as server, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            result = app.main(["--home", str(self.home), "--apply", "--no-browser"])
        self.assertEqual(result, 1)
        plan.assert_called_once_with(self.home.resolve())
        apply.assert_called_once_with(fake_plan)
        constructor.assert_called_once_with(self.home.resolve() / ".ssh")
        self.assertIn(str(backup), stdout.getvalue())
        self.assertIn("simulated SSH save denial", stderr.getvalue())
        server.assert_not_called()

    def test_ssh_preflight_failure_prevents_terminal_changes(self):
        fake_plan = SimpleNamespace(can_apply=True)
        manager = mock.Mock()
        manager.discover.return_value = {"devices": [], "revision": "temporary-revision"}
        manager.preview.side_effect = app.ValidationError("migration would change existing precedence")
        with mock.patch.object(app.terminal_setup, "plan", return_value=fake_plan), \
                mock.patch.object(app.terminal_setup, "apply") as apply, \
                mock.patch.object(app, "SSHConfigManager", return_value=manager) as constructor:
            with self.assertRaisesRegex(app.ValidationError, "precedence"):
                app.apply_setup(self.home)
        constructor.assert_called_once_with(self.home / ".ssh")
        apply.assert_not_called()
        manager.save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
