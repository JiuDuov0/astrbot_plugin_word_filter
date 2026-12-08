import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .word_filter import normalize_settings


class SettingsStore:
    def __init__(self, path: Path):
        self.path = path

    @staticmethod
    def _create_tables(connection: sqlite3.Connection) -> None:
        connection.execute("CREATE TABLE IF NOT EXISTS settings_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS rules ("
            "id TEXT PRIMARY KEY, session TEXT, position INTEGER NOT NULL, "
            "type TEXT NOT NULL, pattern TEXT NOT NULL, behavior TEXT)"
        )

    @staticmethod
    def _write(connection: sqlite3.Connection, settings: dict) -> None:
        connection.execute("DELETE FROM settings")
        connection.execute("DELETE FROM rules")
        connection.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            [(key, json.dumps(value, ensure_ascii=False)) for key, value in settings.items()
             if key not in {"global_rules", "session_rules"}],
        )
        groups = [(None, settings["global_rules"]), *settings["session_rules"].items()]
        for session, rules in groups:
            connection.executemany(
                "INSERT INTO rules (id, session, position, type, pattern, behavior) VALUES (?, ?, ?, ?, ?, ?)",
                [(rule["id"], session, position, rule["type"], rule["pattern"],
                  json.dumps(rule["behavior"], ensure_ascii=False) if "behavior" in rule else None)
                 for position, rule in enumerate(rules)],
            )
        connection.execute(
            "INSERT INTO settings_metadata (key, value) VALUES ('schema_version', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )

    @staticmethod
    def _read(connection: sqlite3.Connection) -> dict:
        version = connection.execute(
            "SELECT value FROM settings_metadata WHERE key = 'schema_version'"
        ).fetchone()
        if version is None or version[0] != "1":
            raise ValueError("规则数据库未初始化或版本不受支持")
        values = {key: json.loads(value) for key, value in connection.execute("SELECT key, value FROM settings")}
        expected = set(normalize_settings({})) - {"global_rules", "session_rules"}
        if set(values) != expected:
            raise ValueError("规则数据库设置字段缺失或不受支持")
        values["global_rules"] = []
        values["session_rules"] = {}
        for rule_id, session, position, rule_type, pattern, behavior in connection.execute(
            "SELECT id, session, position, type, pattern, behavior FROM rules ORDER BY session, position"
        ):
            rule = {"id": rule_id, "type": rule_type, "pattern": pattern}
            if behavior is not None:
                rule["behavior"] = json.loads(behavior)
            if session is None:
                values["global_rules"].append(rule)
            else:
                values["session_rules"].setdefault(session, []).append(rule)
        return normalize_settings(values)

    def initialize(self, legacy_path: Path) -> tuple[dict, bool]:
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                self._create_tables(connection)
                initialized = connection.execute(
                    "SELECT value FROM settings_metadata WHERE key = 'schema_version'"
                ).fetchone()
                if initialized is not None:
                    return self._read(connection), False
                if connection.execute("SELECT 1 FROM settings LIMIT 1").fetchone() or connection.execute(
                    "SELECT 1 FROM rules LIMIT 1"
                ).fetchone():
                    raise ValueError("规则数据库缺少初始化标记，请检查数据库")
                imported = legacy_path.exists()
                if imported:
                    with legacy_path.open("r", encoding="utf-8") as source:
                        settings = normalize_settings(json.load(source))
                else:
                    settings = normalize_settings({})
                self._write(connection, settings)
                return settings, imported

    def load(self) -> dict:
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("BEGIN")
            with connection:
                return self._read(connection)

    def save(self, settings: dict) -> None:
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                self._read(connection)
                self._write(connection, settings)
