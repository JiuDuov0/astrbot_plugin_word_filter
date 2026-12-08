import json
import sqlite3
import tempfile
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from test_plugin_behavior import load_plugin


class SettingsMigrationTests(unittest.TestCase):
    def setUp(self):
        self.module = load_plugin()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / self.module.PLUGIN_NAME
        self.data.mkdir()
        self.database = self.data / "mute_history.sqlite3"
        self.legacy = self.data / "rules.json"
        self.store = self.module.SettingsStore(self.database)
        self.store_globals = self.module.SettingsStore._get_schema_version.__globals__
        self.context = types.SimpleNamespace(register_web_api=Mock())

    def start_plugin(self):
        with patch.object(self.module, "get_astrbot_plugin_data_path", return_value=self.temp.name):
            return self.module.WordFilterPlugin(self.context)

    def legacy_settings(self):
        return self.module.normalize_settings({
            "global_rules": [
                {"id": "first", "type": "simple", "pattern": "广告", "behavior": {"mode": "mute", "mute_duration": 60}},
                {"id": "second", "type": "regex", "pattern": "a+"},
            ],
            "session_rules": {"group-z": [{"id": "local", "type": "simple", "pattern": "群词"}]},
            "behavior": {"mode": "silent", "mute_duration": 321},
            "mute_policy": {"enabled": True, "tiers": [{"count": 2, "duration": 100}]},
            "whitelist_users": ["user"],
        })

    def test_import_once_preserves_history_and_never_rereads_backup(self):
        settings = self.legacy_settings()
        contents = json.dumps(settings, ensure_ascii=False)
        self.legacy.write_text(contents, encoding="utf-8")
        history = self.module.MuteHistory(self.database)
        self.addCleanup(history.close)
        history.record("session", "user", 100)
        plugin = self.start_plugin()
        self.assertEqual(plugin.settings, settings)
        self.assertEqual(history.count("session", "user"), 1)
        self.assertEqual(self.legacy.read_text(encoding="utf-8"), contents)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT id FROM rules WHERE session IS NULL ORDER BY position").fetchall(), [("first",), ("second",)])
        updated = self.module.remove_rule_by_id(plugin.settings, "first")
        plugin._save_settings(updated)
        self.legacy.write_text("not valid json", encoding="utf-8")
        self.assertEqual(self.start_plugin().settings, updated)
        self.assertEqual(self.start_plugin().settings, updated)
        self.assertEqual(history.count("session", "user"), 1)

    def test_legacy_settings_with_utf8_bom_import_successfully(self):
        settings = self.legacy_settings()
        self.legacy.write_text("\ufeff" + json.dumps(settings, ensure_ascii=False), encoding="utf-8")
        imported, was_imported = self.store.initialize(self.legacy)
        self.assertTrue(was_imported)
        self.assertEqual(imported, settings)

    def test_v1_migration_keeps_legacy_policy_and_defaults_groups_to_disabled(self):
        initial, _ = self.store.initialize(self.legacy)
        initial["mute_policy"] = self.module.normalize_settings({
            "mute_policy": {"enabled": True, "kick_count": 5}
        })["mute_policy"]
        self.store.save(initial)
        history = self.module.MuteHistory(self.database)
        self.addCleanup(history.close)
        history.record("session", "user", 100)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DELETE FROM settings WHERE key = 'session_mute_policies'")
            connection.execute("UPDATE settings_metadata SET value = '1' WHERE key = 'schema_version'")
        migrated, imported = self.store.initialize(self.legacy)
        self.assertFalse(imported)
        self.assertEqual(migrated["session_mute_policies"], {})
        self.assertEqual(migrated["mute_policy"], initial["mute_policy"])
        self.assertEqual(history.count("session", "user"), 1)
        self.assertEqual(self.store.load(), migrated)

    def test_schema_migrations_run_incrementally_during_initialize(self):
        initial, _ = self.store.initialize(self.legacy)
        migrations = []

        def migrate_v2_to_v3(connection):
            migrations.append(2)

        with patch.dict(
            self.store_globals,
            {
                "CURRENT_SCHEMA_VERSION": 3,
                "MIGRATIONS": {2: migrate_v2_to_v3},
            },
        ):
            self.assertEqual(self.store.initialize(self.legacy), (initial, False))
            self.assertEqual(migrations, [2])
            self.assertEqual(self.store.load(), initial)
            with closing(sqlite3.connect(self.database)) as connection:
                self.assertEqual(
                    connection.execute(
                        "SELECT value FROM settings_metadata WHERE key = 'schema_version'"
                    ).fetchone()[0],
                    "3",
                )

    def test_failed_schema_migration_rolls_back_version_and_data(self):
        initial, _ = self.store.initialize(self.legacy)

        def fail_migration(connection):
            connection.execute(
                "UPDATE settings SET value = 'false' WHERE key = 'case_sensitive'"
            )
            raise RuntimeError("migration failed")

        with patch.dict(
            self.store_globals,
            {
                "CURRENT_SCHEMA_VERSION": 3,
                "MIGRATIONS": {2: fail_migration},
            },
        ):
            with self.assertRaisesRegex(RuntimeError, "migration failed"):
                self.store.initialize(self.legacy)

        self.assertEqual(self.store.load(), initial)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT value FROM settings_metadata WHERE key = 'schema_version'"
                ).fetchone()[0],
                "2",
            )

    def test_invalid_legacy_and_transaction_failure_can_retry_without_partial_data(self):
        self.legacy.write_text("{broken", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            self.start_plugin()
        self.assertEqual(self.legacy.read_text(encoding="utf-8"), "{broken")
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM sqlite_master WHERE name='settings_metadata'").fetchone()[0], 0)
        settings = self.legacy_settings()
        self.legacy.write_text(json.dumps(settings, ensure_ascii=False), encoding="utf-8")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            self.store._create_tables(connection)
            connection.execute("CREATE TRIGGER fail_import BEFORE INSERT ON rules BEGIN SELECT RAISE(ABORT, 'write failed'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "write failed"):
            self.start_plugin()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM settings").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM rules").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM settings_metadata").fetchone()[0], 0)
            connection.execute("DROP TRIGGER fail_import")
        self.assertEqual(self.start_plugin().settings, settings)

    def test_empty_initialized_database_does_not_import_later_json(self):
        plugin = self.start_plugin()
        self.legacy.write_text(json.dumps(self.legacy_settings()), encoding="utf-8")
        self.assertEqual(self.start_plugin().settings, plugin.settings)
        self.assertEqual(self.start_plugin().settings["global_rules"], [])

    def test_simultaneous_initialization_imports_only_once(self):
        self.legacy.write_text(json.dumps(self.legacy_settings()), encoding="utf-8")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: self.module.SettingsStore(self.database).initialize(self.legacy), range(2)))
        self.assertEqual(sorted(imported for _, imported in results), [False, True])
        self.assertEqual(results[0][0], results[1][0])

    def test_corrupt_database_does_not_fall_back_to_legacy(self):
        self.legacy.write_text(json.dumps(self.legacy_settings()), encoding="utf-8")
        self.start_plugin()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DELETE FROM settings_metadata")
        with self.assertRaisesRegex(ValueError, "初始化标记"):
            self.start_plugin()

    def test_unknown_database_version_is_not_overwritten(self):
        original, _ = self.store.initialize(self.legacy)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE settings_metadata SET value = '999' WHERE key = 'schema_version'")
        with self.assertRaisesRegex(ValueError, "版本不受支持"):
            self.store.initialize(self.legacy)
        with self.assertRaisesRegex(ValueError, "版本不受支持"):
            self.store.save(original)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT value FROM settings_metadata").fetchone()[0], "999")

    def test_read_rejects_missing_and_unknown_settings_keys(self):
        self.store.initialize(self.legacy)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "INSERT INTO settings (key, value) VALUES ('unknown_field', 'true')"
            )
        with self.assertRaisesRegex(ValueError, "字段缺失或不受支持"):
            self.store.load()

        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("DELETE FROM settings WHERE key = 'unknown_field'")
            connection.execute("DELETE FROM settings WHERE key = 'case_sensitive'")
        with self.assertRaisesRegex(ValueError, "字段缺失或不受支持"):
            self.store.load()

    def test_save_normalizes_before_writing_and_rejects_invalid_input_without_changes(self):
        original, _ = self.store.initialize(self.legacy)
        partial = {
            "global_rules": [{"id": "new-rule", "type": "simple", "pattern": "new"}]
        }
        self.store.save(partial)
        normalized = self.module.normalize_settings(partial)
        self.assertEqual(self.store.load(), normalized)

        with self.assertRaisesRegex(ValueError, "不支持的字段"):
            self.store.save({**partial, "unknown_field": True})
        self.assertEqual(self.store.load(), normalized)
        self.assertNotEqual(self.store.load(), original)

    def test_failed_update_rolls_back_previous_settings_and_rules(self):
        original = self.legacy_settings()
        self.store.initialize(self.legacy)
        self.store.save(original)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TRIGGER fail_update BEFORE INSERT ON rules BEGIN SELECT RAISE(ABORT, 'write failed'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save(self.module.normalize_settings({"global_rules": [{"type": "simple", "pattern": "new"}]}))
        self.assertEqual(self.store.load(), original)


if __name__ == "__main__":
    unittest.main()
