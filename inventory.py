"""SQLite device inventory and history synchronized from the OpenSSH editor."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS endpoints (
    device_id TEXT NOT NULL, kind TEXT NOT NULL, group_name TEXT NOT NULL,
    alias TEXT NOT NULL, host TEXT NOT NULL, port INTEGER NOT NULL,
    PRIMARY KEY (device_id, kind)
);
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS address_changes (
    id INTEGER PRIMARY KEY, device_id TEXT NOT NULL, kind TEXT NOT NULL,
    previous_host TEXT NOT NULL, previous_port INTEGER NOT NULL,
    host TEXT NOT NULL, port INTEGER NOT NULL, changed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS address_history ON address_changes (device_id, kind, id);
CREATE TABLE IF NOT EXISTS diagnostics (
    id INTEGER PRIMARY KEY, device_id TEXT NOT NULL, kind TEXT NOT NULL,
    host TEXT NOT NULL, port INTEGER NOT NULL, ssh_ok INTEGER NOT NULL, result TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT 'direct'
);
CREATE INDEX IF NOT EXISTS diagnostic_history ON diagnostics (device_id, kind, host, port, id);
CREATE INDEX IF NOT EXISTS verified_history ON diagnostics (device_id, kind, ssh_ok, id);
"""


def endpoints(devices):
    for device in devices:
        for kind, host in device["endpoints"].items():
            if host:
                yield (
                    device["id"], kind, device["group"] or device["name"] or device["alias"],
                    device["endpoint_aliases"][kind], host, device["port"],
                )


def entry(row):
    device_id, kind, group_name, alias, host, port = row
    return {"device_id": device_id, "kind": kind, "group": group_name,
            "alias": alias, "host": host, "port": port}


class Inventory:
    def __init__(self, home):
        self.path = home / "Library/Application Support/Terminal SSH Manager/inventory.sqlite3"

    @contextmanager
    def database(self):
        self.path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.row_factory = sqlite3.Row
            connection.executescript(SCHEMA)
            with connection:
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(diagnostics)")}
                if "path" not in columns:
                    connection.execute("BEGIN IMMEDIATE")
                    columns = {row["name"] for row in connection.execute("PRAGMA table_info(diagnostics)")}
                    if "path" not in columns:
                        connection.execute("ALTER TABLE diagnostics ADD COLUMN path TEXT NOT NULL DEFAULT 'direct'")
                    connection.commit()
                yield connection
        finally:
            connection.close()

    @staticmethod
    def _sync(db, state):
        db.execute("BEGIN IMMEDIATE")
        previous_revision = db.execute("SELECT value FROM settings WHERE name = 'revision'").fetchone()
        if previous_revision and previous_revision["value"] == state["revision"]:
            return
        current = {(row[0], row[1]): row for row in endpoints(state["devices"])}
        if previous_revision:
            previous = {(row["device_id"], row["kind"]): (row["host"], row["port"])
                        for row in db.execute("SELECT device_id, kind, host, port FROM endpoints")}
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            changes = []
            for key in current.keys() | previous.keys():
                old = previous.get(key, ("", 0))
                new = current[key][4:] if key in current else ("", 0)
                if old != new:
                    changes.append((*key, *old, *new, now))
            db.executemany(
                """INSERT INTO address_changes
                   (device_id, kind, previous_host, previous_port, host, port, changed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""", changes,
            )
        db.execute("DELETE FROM endpoints")
        db.executemany("INSERT INTO endpoints VALUES (?, ?, ?, ?, ?, ?)", current.values())
        db.execute("INSERT OR REPLACE INTO settings VALUES ('revision', ?)", (state["revision"],))

    def sync(self, state):
        with self.database() as db:
            self._sync(db, state)

    def read(self, state):
        with self.database() as db:
            self._sync(db, state)
            result = []
            for row in db.execute("SELECT * FROM endpoints ORDER BY rowid"):
                item = entry(row)
                key = (item["device_id"], item["kind"])
                target = (*key, item["host"], item["port"])
                latest = db.execute(
                    """SELECT path, result FROM diagnostics WHERE id IN (
                       SELECT MAX(id) FROM diagnostics WHERE device_id = ? AND kind = ?
                       AND host = ? AND port = ? GROUP BY path) ORDER BY id DESC""", target,
                )
                success = db.execute(
                    """SELECT path, result FROM diagnostics WHERE id IN (
                       SELECT MAX(id) FROM diagnostics WHERE device_id = ? AND kind = ?
                       AND host = ? AND port = ? AND ssh_ok = 1 GROUP BY path) ORDER BY id DESC""", target,
                )
                verified = db.execute(
                    """SELECT path, result FROM diagnostics WHERE id IN (
                       SELECT MAX(id) FROM diagnostics WHERE device_id = ? AND kind = ?
                       AND ssh_ok = 1 GROUP BY path) ORDER BY id DESC""", key,
                )
                item["latest_by_route"] = {row["path"]: json.loads(row["result"]) for row in latest}
                item["last_success_by_route"] = {row["path"]: json.loads(row["result"])["checked_at"] for row in success}
                item["last_verified_by_route"] = {
                    row["path"]: {field: report[field] for field in ("host", "port", "checked_at")}
                    for row in verified for report in (json.loads(row["result"]),)
                }
                item["latest"] = next(iter(item["latest_by_route"].values()), None)
                item["last_success"] = next(iter(item["last_success_by_route"].values()), None)
                if item["last_verified_by_route"]:
                    item["last_verified"] = next(iter(item["last_verified_by_route"].values()))
                item["history"] = [dict(record) for record in db.execute(
                    """SELECT previous_host, previous_port, host, port, changed_at
                       FROM address_changes WHERE device_id = ? AND kind = ? ORDER BY id DESC LIMIT 10""", key,
                )]
                result.append(item)
        return result

    def record(self, device_id, kind, report):
        with self.database() as db:
            db.execute(
                """INSERT INTO diagnostics (device_id, kind, host, port, ssh_ok, result, path)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (device_id, kind, report["host"], report["port"], report["ssh"]["status"] == "ok",
                 json.dumps(report, ensure_ascii=False), report.get("path", "direct")),
            )
