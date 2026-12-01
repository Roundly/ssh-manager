import copy
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location("ssh_config", Path(__file__).parents[1] / "ssh_config.py")
ssh_config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ssh_config)

SIMPLE_CONFIG = """# Synthetic SSH fixtures.
Host gateway
  HostName 100.64.1.10
  User operator
  ServerAliveInterval 30

# A tmux entry, not a separate machine.
Host console
  HostName 100.64.1.10
  User operator
  RequestTTY yes
  RemoteCommand tmux new -A -s console

# Comments do not affect alias discovery.
Host workstation
  HostName 192.0.2.24
  User workstation
  ServerAliveInterval 30

# Wired link
Host workstation-cable
  HostName 192.0.2.30
  User workstation

Host workstation-wifi
  HostName 198.51.100.7
  HostKeyAlias 192.0.2.24
  User workstation
  StrictHostKeyChecking yes
  ConnectTimeout 10

Host workstation-ts
  HostName 100.64.1.11
  HostKeyAlias 192.0.2.24
  User workstation
  StrictHostKeyChecking yes
"""


class SSHConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "ssh"
        self.root.mkdir()
        self.config = self.root / "config"
        self.config.write_text(SIMPLE_CONFIG)
        self.manager = ssh_config.SSHConfigManager(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def load(self):
        state = self.manager.discover()
        return state, copy.deepcopy(state["devices"])

    def test_discovery_classifies_only_verified_link_types(self):
        state, devices = self.load()
        by_alias = {d["alias"]: d for d in devices}
        self.assertEqual(len(devices), 6)
        self.assertEqual(by_alias["workstation"]["active"], "direct")
        self.assertEqual(by_alias["workstation-cable"]["active"], "wired")
        self.assertEqual(by_alias["workstation-wifi"]["active"], "wifi")
        self.assertEqual(by_alias["workstation-ts"]["active"], "tailscale")
        self.assertEqual(by_alias["gateway"]["active"], "tailscale")
        self.assertEqual(by_alias["workstation"]["group"], "workstation")
        self.assertNotIn("unlisted-device", by_alias)
        self.assertFalse(state["read_only"])

    def test_preview_is_read_only_and_diff_names_all_changes(self):
        state, devices = self.load()
        result = self.manager.preview(devices, state["revision"])
        self.assertEqual(self.config.read_text(), SIMPLE_CONFIG)
        self.assertFalse(self.manager.managed_path.exists())
        self.assertEqual(len(result["changed_files"]), 3)
        self.assertIn("Include config.d/robot-manager.conf", result["diff"])
        self.assertIn("HostKeyAlias 192.0.2.24", result["diff"])

    def test_migration_backup_permissions_and_idempotence(self):
        before, devices = self.load()
        result = self.manager.save(devices, before["revision"])
        self.assertTrue(result["saved"])
        self.assertEqual((Path(result["backup_dir"]) / "config").read_text(), SIMPLE_CONFIG)
        managed = self.manager.managed_path.read_text()
        self.assertIn("RemoteCommand tmux new -A -s console", managed)
        self.assertIn("RequestTTY yes", managed)
        self.assertEqual(managed.count("HostKeyAlias 192.0.2.24"), 2)
        self.assertEqual(managed.count("StrictHostKeyChecking yes"), 2)
        self.assertTrue(self.config.read_text().startswith(ssh_config.INCLUDE_LINE))
        self.assertIn("# Wired link", self.config.read_text())
        self.assertEqual(self.manager.managed_path.stat().st_mode & 0o777, 0o600)
        after, new_devices = self.load()
        self.assertEqual(self.manager.preview(new_devices, after["revision"])["diff"], "")
        self.assertFalse(self.manager.save(new_devices, after["revision"])["saved"])

    def test_known_hosts_and_unknown_options_survive_endpoint_edit(self):
        state, devices = self.load()
        wifi = next(d for d in devices if d["alias"] == "workstation-wifi")
        wifi["endpoints"]["wifi"] = "198.51.100.8"
        self.manager.save(devices, state["revision"])
        managed = self.manager.managed_path.read_text()
        self.assertIn("HostName 198.51.100.8", managed)
        self.assertIn("HostKeyAlias 192.0.2.24", managed)
        self.assertIn("StrictHostKeyChecking yes", managed)
        self.assertIn("ConnectTimeout 10", managed)

    def test_generate_endpoint_aliases_and_select_active(self):
        state, devices = self.load()
        gateway = next(d for d in devices if d["alias"] == "gateway")
        gateway["endpoints"]["wired"] = "192.0.2.31"
        gateway["active"] = "wired"
        result = self.manager.save(devices, state["revision"])
        returned = next(d for d in result["devices"] if d["alias"] == "gateway")
        self.assertEqual(returned["endpoint_aliases"], {"wired": "gateway-cable", "tailscale": "gateway-ts"})
        managed = self.manager.managed_path.read_text()
        self.assertIn("Host gateway-cable\n", managed)
        self.assertIn("Host gateway-ts\n", managed)
        after = self.manager.discover()
        self.assertEqual(len(after["devices"]), 6)
        self.assertEqual(self.manager.preview(after["devices"], after["revision"])["diff"], "")

    def test_connection_notes_follow_the_selected_transport_and_stay_comments(self):
        state, devices = self.load()
        gateway = next(device for device in devices if device["alias"] == "gateway")
        gateway["endpoints"]["wired"] = "192.0.2.20"
        gateway["active"] = "wired"
        gateway["connection_notes"] = {
            "wired": "校园网条件\nProxyCommand false\u2028Host unrelated",
            "tailscale": "经已配置的跳板连接",
        }
        self.manager.save(devices, state["revision"])
        blocks = {block["alias"]: block for block in ssh_config._blocks(self.manager.managed_path.read_text())}
        prefix = ssh_config.CONNECTION_NOTE_PREFIX
        self.assertIn(prefix + "校园网条件\n" + prefix + "ProxyCommand false\n" + prefix + "Host unrelated", blocks["gateway"]["raw"])
        self.assertIn(prefix + "校园网条件", blocks["gateway-cable"]["raw"])
        self.assertIn(prefix + "经已配置的跳板连接", blocks["gateway-ts"]["raw"])
        self.assertNotIn("经已配置的跳板连接", blocks["gateway-cable"]["raw"])
        self.assertNotIn("proxycommand", blocks["gateway"]["options"])
        self.assertNotIn("unrelated", blocks)
        state, devices = self.load()
        self.assertEqual(self.manager.preview(devices, state["revision"])["diff"], "")

        gateway = next(device for device in devices if device["alias"] == "gateway")
        gateway["connection_notes"].pop("wired")
        self.manager.save(devices, state["revision"])
        content = self.manager.managed_path.read_text()
        self.assertNotIn("校园网条件", content)
        self.assertEqual(content.count("经已配置的跳板连接"), 1)

    def test_connection_note_is_not_duplicated_for_alias_without_options(self):
        self.config.write_text("Host bare-alias\n")
        state, devices = self.load()
        devices[0]["connection_notes"] = {"direct": "只有连接备注"}
        self.manager.save(devices, state["revision"])
        state, devices = self.load()
        self.assertEqual(self.manager.preview(devices, state["revision"])["diff"], "")
        self.assertEqual(self.manager.managed_path.read_text().count("只有连接备注"), 1)

    def test_collision_with_existing_real_alias_is_rejected(self):
        state, devices = self.load()
        workstation = next(d for d in devices if d["alias"] == "workstation")
        workstation["endpoints"]["wifi"] = "198.51.100.7"
        with self.assertRaisesRegex(ssh_config.ValidationError, "collides"):
            self.manager.preview(devices, state["revision"])

    def test_revision_detects_main_and_included_file_changes(self):
        state, devices = self.load()
        self.config.write_text(SIMPLE_CONFIG + "\n# changed by another editor\n")
        with self.assertRaises(ssh_config.RevisionConflict):
            self.manager.save(devices, state["revision"])
        included = self.root / "other.conf"
        included.write_text("Host remote-only\n HostName example.org\n")
        self.config.write_text(SIMPLE_CONFIG + f"\nInclude {included}\n")
        state, devices = self.load()
        included.write_text("Host remote-only\n HostName other.example.org\n")
        with self.assertRaises(ssh_config.RevisionConflict):
            self.manager.preview(devices, state["revision"])

    def test_unsafe_input_never_enters_config(self):
        for field, value in [("alias", "-oProxyCommand=id"), ("user", "workstation\nProxyCommand id"), ("port", "22;id"), ("port", True), ("proxy_jump", "gateway;id"), ("proxy_jump", "$(id)"), ("proxy_jump", "operator@gateway:0")]:
            with self.subTest(field=field, value=value):
                state, devices = self.load()
                devices[0][field] = value
                with self.assertRaises(ssh_config.ValidationError):
                    self.manager.preview(devices, state["revision"])
        for address in ["$(id)", "host\nProxyCommand id", "999.999.1.1", "host;id", "a/../../b", "user@host"]:
            with self.subTest(address=address):
                state, devices = self.load()
                devices[0]["endpoints"]["tailscale"] = address
                with self.assertRaises(ssh_config.ValidationError):
                    self.manager.preview(devices, state["revision"])
        self.assertEqual(self.config.read_text(), SIMPLE_CONFIG)

    def test_valid_proxy_jump_chains_and_ipv6(self):
        self.assertEqual(ssh_config.validate_proxy_jump("operator@gateway:2222,workstation@[2001:db8::1]:22"), "operator@gateway:2222,workstation@[2001:db8::1]:22")
        state, devices = self.load()
        devices[0]["endpoints"]["tailscale"] = "2001:db8::1"
        self.assertIn("2001:db8::1", self.manager.preview(devices, state["revision"])["diff"])

    def test_read_only_can_preview_and_refuses_save(self):
        manager = ssh_config.SSHConfigManager(self.root, read_only_reason="Sandbox restricts home writes")
        state = manager.discover()
        self.assertTrue(state["read_only"])
        self.assertTrue(manager.preview(state["devices"], state["revision"])["read_only"])
        with self.assertRaises(ssh_config.WriteRestrictedError):
            manager.save(state["devices"], state["revision"])
        self.assertFalse(manager.managed_path.exists())

    def test_write_failure_is_reported_without_claiming_success(self):
        state, devices = self.load()
        with mock.patch.object(self.manager, "_atomic_write", side_effect=PermissionError("sandbox denied")):
            with self.assertRaises(ssh_config.WriteRestrictedError):
                self.manager.save(devices, state["revision"])
        self.assertEqual(self.config.read_text(), SIMPLE_CONFIG)
        self.assertTrue(self.manager.discover()["read_only"])

    def test_partial_install_rolls_back_and_installs_main_last(self):
        state, devices = self.load()
        writes = []
        real_write = self.manager._atomic_write

        def fail_main(path, data):
            if path in (self.config, self.manager.managed_path, self.manager.state_path):
                writes.append(path)
            if path == self.config:
                raise PermissionError("main config denied")
            return real_write(path, data)

        with mock.patch.object(self.manager, "_atomic_write", side_effect=fail_main):
            with self.assertRaises(ssh_config.WriteRestrictedError):
                self.manager.save(devices, state["revision"])
        self.assertEqual(writes[:3], [self.manager.managed_path, self.manager.state_path, self.config])
        self.assertEqual(self.config.read_text(), SIMPLE_CONFIG)
        self.assertFalse(self.manager.managed_path.exists())
        self.assertFalse(self.manager.state_path.exists())

    def test_managed_annotations_survive_and_remain_idempotent(self):
        state, devices = self.load()
        self.manager.save(devices, state["revision"])
        content = self.manager.managed_path.read_text()
        self.manager.managed_path.write_text(content.replace(ssh_config.SCOPE_RESET, "\n# My annotation\n" + ssh_config.SCOPE_RESET))
        state, devices = self.load()
        devices[0]["name"] = "New GATEWAY name"
        self.manager.save(devices, state["revision"])
        self.assertIn("# My annotation", self.manager.managed_path.read_text())
        state, devices = self.load()
        self.assertEqual(self.manager.preview(devices, state["revision"])["diff"], "")

    def test_symlinks_are_not_overwritten(self):
        original = self.root / "original"
        self.config.rename(original)
        self.config.symlink_to(original)
        state, devices = self.load()
        with self.assertRaises(ssh_config.WriteRestrictedError):
            self.manager.save(devices, state["revision"])
        self.assertTrue(self.config.is_symlink())
        self.assertEqual(original.read_text(), SIMPLE_CONFIG)

    def test_complex_precedence_is_blocked_rather_than_changed(self):
        for prefix in ["User override\n", "Host *\n User override\n", "Include other.conf\n", "Match host gateway\n User override\n"]:
            with self.subTest(prefix=prefix):
                self.config.write_text(prefix + SIMPLE_CONFIG)
                state, devices = self.load()
                with self.assertRaises(ssh_config.ValidationError):
                    self.manager.preview(devices, state["revision"])
                self.assertEqual(self.config.read_text(), prefix + SIMPLE_CONFIG)

    def test_unmanaged_trailing_patterns_includes_match_and_comments_preserved(self):
        tail = "\n# Other services\nHost service-* service-backup\n  IdentityFile ~/.ssh/private_test_only\n\nMatch host service-special\n  Compression yes\nInclude optional/*.conf\n# End comment\n"
        # First migrate safe exact aliases, then append unrelated complex scopes.
        state, devices = self.load()
        self.manager.save(devices, state["revision"])
        self.config.write_text(self.config.read_text() + tail)
        state, devices = self.load()
        devices[0]["name"] = "GATEWAY display name"
        self.manager.save(devices, state["revision"])
        self.assertTrue(self.config.read_text().endswith(tail))

    def test_import_only_moves_the_selected_literal_alias(self):
        before, _ = self.load()
        source = """Include ~/foreign-config
Host WORKSTATION
  HostName 192.0.2.24
  IdentityFile "~/.ssh/my key"
  ProxyCommand unwanted
Host gateway
  HostName 192.0.2.30
Match exec unwanted
  Port 2233
"""
        inspection = self.manager.inspect_import(source, before["revision"])
        self.assertTrue(inspection["entries"][0]["existing"])
        self.assertEqual(inspection["entries"][0]["user"], "workstation")
        preview = self.manager.preview_import(source, before["revision"], ["WORKSTATION"])
        self.assertIn('IdentityFile "~/.ssh/my key"', preview["diff"])
        self.assertEqual(self.config.read_text(), SIMPLE_CONFIG)

        result = self.manager.save_import(source, before["revision"], ["WORKSTATION"])
        managed = self.manager.managed_path.read_text()
        self.assertIn("Host workstation\n  HostName 192.0.2.24", managed)
        self.assertNotIn("unwanted", managed)
        self.assertNotIn("Host gateway\n", managed)
        self.assertIn("Host gateway\n  HostName 100.64.1.10", self.config.read_text())
        self.assertEqual((Path(result["backup_dir"]) / "config").read_text(), SIMPLE_CONFIG)
        with self.assertRaises(ssh_config.RevisionConflict):
            self.manager.save_import(source, before["revision"], ["WORKSTATION"])

    def test_transfer_round_trip_preserves_aliases_groups_and_notes(self):
        state, devices = self.load()
        gateway = next(d for d in devices if d["alias"] == "gateway")
        gateway["endpoints"]["wired"] = "192.0.2.27"
        gateway["connection_notes"] = {"wired": "Use the cable"}
        gateway["note"] = "Device details\n校园网"
        self.manager.save(devices, state["revision"])
        exported = self.manager.export_config()
        self.assertNotIn("RemoteCommand", exported["content"])
        self.assertIn("Host gateway-cable\n", exported["content"])
        current = self.manager.discover()
        same = self.manager.inspect_import(exported["content"], current["revision"])
        self.assertTrue(next(d for d in same["entries"] if d["alias"] == "gateway-cable")["blocked"])

        destination = ssh_config.SSHConfigManager(self.root / "other")
        revision = destination.discover()["revision"]
        entries = destination.inspect_import(exported["content"], revision)["entries"]
        aliases = [entry["alias"] for entry in entries]
        destination.save_import(exported["content"], revision, aliases)
        imported = {d["alias"]: d for d in destination.discover()["devices"]}
        self.assertEqual(imported["gateway"]["note"], "Device details\n校园网")
        self.assertEqual(imported["gateway-cable"]["connection_notes"], {"wired": "Use the cable"})
        self.assertEqual(imported["gateway-cable"]["group_id"], imported["gateway"]["group_id"])

    def test_import_avoids_duplicate_includes_and_unsafe_source_values(self):
        self.config.write_text("Include config.d/*.conf\n" + SIMPLE_CONFIG)
        revision = self.manager.discover()["revision"]
        unsafe = "Host scoped\n  HostName \"fe80::1%en0 -o ProxyCommand=unsafe\"\n"
        inspection = self.manager.inspect_import(unsafe, revision)
        self.assertTrue(inspection["entries"][0]["blocked"])
        with self.assertRaises(ssh_config.ValidationError):
            self.manager.preview_import("Host fixture\n HostName 192.0.2.18\n", revision, ["fixture"])
        with self.assertRaisesRegex(ssh_config.ValidationError, "private key"):
            self.manager.inspect_import("-----BEGIN OPENSSH PRIVATE KEY-----", revision)
        self.assertFalse(self.manager.managed_path.exists())


if __name__ == "__main__":
    unittest.main()
