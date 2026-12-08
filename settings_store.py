import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from .word_filter import normalize_settings
from .scoped_settings import import_legacy

CURRENT_SCHEMA_VERSION = 4


def _migrate_v3_to_v4(connection: sqlite3.Connection) -> None:
    connection.execute("INSERT INTO settings (key, value) VALUES ('strip_symbols', 'false')")


# Development SQLite schemas before v3 intentionally unsupported; legacy JSON is imported.
MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {3: _migrate_v3_to_v4}


class SettingsStore:
    def __init__(self, path: Path):
        self.path = path

    @staticmethod
    def _get_schema_version(connection: sqlite3.Connection) -> int:
        row = connection.execute(
            "SELECT value FROM settings_metadata WHERE key = 'schema_version'"
        ).fetchone()
        if row is None:
            raise ValueError("规则数据库缺少初始化标记，请检查数据库")
        try:
            version = int(row[0])
        except (TypeError, ValueError) as error:
            raise ValueError("规则数据库版本号无效") from error
        if version <= 0:
            raise ValueError("规则数据库版本号必须为正整数")
        if version > CURRENT_SCHEMA_VERSION:
            raise ValueError("规则数据库版本不受支持，请升级插件")
        return version

    @staticmethod
    def _migrate_to_current(
        connection: sqlite3.Connection, version: int
    ) -> None:
        while version < CURRENT_SCHEMA_VERSION:
            migration = MIGRATIONS.get(version)
            if migration is None:
                raise ValueError(f"缺少规则数据库 v{version} 的升级迁移")
            migration(connection)
            version += 1
            connection.execute(
                "UPDATE settings_metadata SET value = ? WHERE key = 'schema_version'",
                (str(version),),
            )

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

        connection.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE value != excluded.value",
            [(key, json.dumps(value, ensure_ascii=False)) for key, value in settings.items()
             if key not in {"global_rules", "session_rules"}],
        )
        groups = [(None, settings["global_rules"]), *settings["session_rules"].items()]
        rule_ids = [rule["id"] for _, rules in groups for rule in rules]
        if rule_ids:
            connection.execute(
                "DELETE FROM rules WHERE id NOT IN (" + ",".join("?" for _ in rule_ids) + ")", rule_ids
            )
        else:
            connection.execute("DELETE FROM rules")
        for session, rules in groups:
            connection.executemany(
                "INSERT INTO rules (id, session, position, type, pattern, behavior) VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET session=excluded.session, position=excluded.position, "
                "type=excluded.type, pattern=excluded.pattern, behavior=excluded.behavior "
                "WHERE session IS NOT excluded.session OR position != excluded.position "
                "OR type != excluded.type OR pattern != excluded.pattern OR behavior IS NOT excluded.behavior",
                [(rule["id"], session, position, rule["type"], rule["pattern"],
                  json.dumps(rule["behavior"], ensure_ascii=False) if "behavior" in rule else None)
                 for position, rule in enumerate(rules)],
            )
        connection.execute(
            "INSERT INTO settings_metadata (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(CURRENT_SCHEMA_VERSION),),
        )

    @staticmethod
    def _read(connection: sqlite3.Connection) -> dict:
        version = SettingsStore._get_schema_version(connection)
        if version != CURRENT_SCHEMA_VERSION:
            raise ValueError("规则数据库版本需要先升级")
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
                    version = self._get_schema_version(connection)
                    self._migrate_to_current(connection, version)
                    return self._read(connection), False
                if connection.execute("SELECT 1 FROM settings LIMIT 1").fetchone() or connection.execute(
                    "SELECT 1 FROM rules LIMIT 1"
                ).fetchone():
                    raise ValueError("规则数据库缺少初始化标记，请检查数据库")
                imported = legacy_path.exists()
                if imported:
                    with legacy_path.open("r", encoding="utf-8-sig") as source:
                        settings = import_legacy(json.load(source), normalize_settings)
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
        normalized = normalize_settings(settings)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                self._read(connection)
                self._write(connection, normalized)
