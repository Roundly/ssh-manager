import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ssh_config import SSHConfigManager


LOOKUP = Path(__file__).resolve().parents[1] / "ssh_lookup.py"


class LookupTests(unittest.TestCase):
    def test_lookup_distinguishes_aliases_and_reads_latest_notes(self):
        with tempfile.TemporaryDirectory() as directory:
            ssh_dir = Path(directory) / ".ssh"
            manager = SSHConfigManager(ssh_dir)
            device = {
                "alias": "worker", "name": "Worker", "user": "dev", "port": 2222,
                "endpoints": {"wired": "192.0.2.10", "wifi": "192.0.2.11"},
                "active": "wifi", "proxy_jump": "gateway", "note": "Compute worker",
                "connection_notes": {"wifi": "经已配置的跳板", "wired": "插网线"},
            }
            manager.save([device], manager.discover()["revision"])

            def lookup(*args):
                return subprocess.run([sys.executable, str(LOOKUP), "--ssh-dir", str(ssh_dir), *args],
                                      capture_output=True, text=True)

            query = lookup("WORKER-CABLE")
            self.assertEqual(query.returncode, 0, query.stderr)
            connection = json.loads(query.stdout)
            self.assertEqual(connection["host"], "192.0.2.10")
            self.assertEqual(connection["connection_note"], "插网线")
            self.assertEqual(connection["proxy_jump"], "gateway")
            self.assertEqual(connection["ssh_args"], ["ssh", "worker-cable"])

            saved = manager.discover()
            saved["devices"][0]["connection_notes"]["wifi"] = "校园 Wi-Fi"
            manager.save(saved["devices"], saved["revision"])
            all_connections = json.loads(lookup().stdout)["connections"]
            by_alias = {item["alias"]: item for item in all_connections}
            self.assertEqual(set(by_alias), {"worker", "worker-cable", "worker-wifi"})
            self.assertEqual(by_alias["worker"]["host"], "192.0.2.11")
            self.assertEqual(by_alias["worker"]["connection_note"], "校园 Wi-Fi")
            self.assertEqual(lookup("missing").returncode, 2)
