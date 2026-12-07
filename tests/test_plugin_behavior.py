import asyncio
import importlib
import io
import json
import sys
import tempfile
import threading
import types
import unittest
import zipfile
from collections import OrderedDict, UserDict
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch


def load_plugin():
    package_name = "word_filter_behavior_test_package"
    package = types.ModuleType(package_name)
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    api = types.ModuleType("astrbot.api")
    api.AstrBotConfig = object
    api.logger = Mock()
    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = object
    event.filter = types.SimpleNamespace(
        llm_tool=lambda **kwargs: lambda function: function,
        event_message_type=lambda *args, **kwargs: lambda function: function,
        EventMessageType=types.SimpleNamespace(ALL=object()),
    )
    star = types.ModuleType("astrbot.api.star")
    star.Context = star.Star = object
    util = types.ModuleType("astrbot.api.util")
    util.get_astrbot_plugin_data_path = lambda: None
    web = types.ModuleType("astrbot.api.web")
    web.error_response = web.file_response = web.json_response = web.stream_response = Mock()
    web.request = Mock()
    modules = {
        package_name: package,
        "astrbot": types.ModuleType("astrbot"),
        "astrbot.api": api,
        "astrbot.api.event": event,
        "astrbot.api.star": star,
        "astrbot.api.util": util,
        "astrbot.api.web": web,
    }
    with patch.dict(sys.modules, modules):
        return importlib.import_module(f"{package_name}.main")


class FakeEvent:
    def __init__(self, role=None, admin=False, group="group"):
        self.message_obj = types.SimpleNamespace(
            self_id="bot", raw_message={"sender": {"role": role}}
        )
        self.admin = admin
        self.group = group
        self.message_str = ""
        self.stop_event = Mock()

    def is_admin(self):
        return self.admin

    def get_group_id(self):
        return self.group

    def get_platform_name(self):
        return "aiocqhttp"


class PluginBehaviorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = load_plugin()
        self.plugin = self.module.WordFilterPlugin.__new__(self.module.WordFilterPlugin)
        self.plugin.settings = self.module.normalize_settings({"behavior": {"mode": "kick"}})
        self.plugin._settings_lock = asyncio.Lock()
        self.plugin._matcher_cache = OrderedDict()
        self.plugin._timed_out_patterns = set()
        self.plugin._write_settings = Mock()
        self.session = self.module.make_group_session_key("aiocqhttp", "bot", "group")

    async def test_session_command_permissions_and_default_behavior(self):
        for role, admin in [("owner", False), ("admin", False), ("member", True)]:
            with self.subTest(role=role, admin=admin):
                event = FakeEvent(role, admin)
                word = f"{role}-{admin}"
                result = await self.plugin._process_group_command(
                    event, f"/屏蔽词 添加 {word} --行为 禁言 --秒 60", self.session
                )
                self.assertIn("已添加", result)
                rule = self.plugin.settings["session_rules"][self.session][-1]
                self.assertEqual(rule["behavior"], {"mode": "mute", "mute_duration": 60})
        result = await self.plugin._process_group_command(
            FakeEvent("owner"), "/屏蔽词 添加 default", self.session
        )
        self.assertIn("已添加", result)
        self.assertEqual(self.plugin.settings["session_rules"][self.session][-1]["behavior"], {"mode": "silent"})
        for action in ("添加 blocked", "删除 default"):
            result = await self.plugin._process_group_command(
                FakeEvent("member"), f"/屏蔽词 {action}", self.session
            )
            self.assertIn("权限不足", result)
        self.assertEqual(len(self.plugin.settings["session_rules"][self.session]), 4)

    async def test_tool_checks_session_permissions(self):
        self.assertIn("权限不足", await self.plugin.llm_add_session_word(FakeEvent("member"), "word"))
        self.assertIn("已添加", await self.plugin.llm_add_session_word(FakeEvent("admin"), "word"))
        self.assertEqual(self.plugin.settings["session_rules"][self.session][0]["behavior"], {"mode": "silent"})
        self.assertIn("不是群聊", await self.plugin.llm_add_session_word(FakeEvent("owner", group=""), "word"))
        self.assertIn("权限不足", await self.plugin.llm_add_global_word(FakeEvent("owner"), "global"))

    async def test_raw_sender_object_and_missing_role(self):
        event = FakeEvent()
        event.message_obj.raw_message = types.SimpleNamespace(sender={"role": "owner"})
        self.assertIn("已添加", await self.plugin.llm_add_session_word(event, "word"))
        event.message_obj.raw_message = None
        self.assertIn("权限不足", await self.plugin.llm_add_session_word(event, "other"))

    async def test_sender_objects_and_mappings_check_both_management_paths(self):
        cases = [
            (types.SimpleNamespace(sender=types.SimpleNamespace(role="owner")), True),
            ({"sender": types.SimpleNamespace(role="admin")}, True),
            (UserDict({"sender": UserDict({"role": "owner"})}), True),
            (types.SimpleNamespace(sender=types.SimpleNamespace(role="member")), False),
            ({"sender": types.SimpleNamespace(role=[])}, False),
            (types.SimpleNamespace(sender=types.SimpleNamespace()), False),
            ({"sender": None}, False),
        ]
        for index, (raw_message, allowed) in enumerate(cases):
            with self.subTest(raw_message=raw_message):
                event = FakeEvent()
                event.message_obj.raw_message = raw_message
                command = await self.plugin._process_group_command(
                    event, f"/屏蔽词 添加 command-{index}", self.session
                )
                tool = await self.plugin.llm_add_session_word(event, f"tool-{index}")
                expected = "已添加" if allowed else "权限不足"
                self.assertIn(expected, command)
                self.assertIn(expected, tool)
        self.assertEqual(len(self.plugin.settings["session_rules"][self.session]), 6)

    async def test_astrbot_admin_remains_allowed_without_sender_role(self):
        event = FakeEvent(admin=True)
        event.message_obj.raw_message = None
        self.assertIn("已添加", await self.plugin.llm_add_session_word(event, "admin-word"))

    async def test_default_silent_and_explicit_behavior_are_executed(self):
        event = FakeEvent("owner")
        await self.plugin._process_group_command(event, "/屏蔽词 添加 silent", self.session)
        await self.plugin._process_group_command(event, "/屏蔽词 添加 punishment --行为 禁言 --秒 60", self.session)
        self.plugin._execute_behavior_actions = AsyncMock()
        self.module.logger.info = Mock()
        event.message_str = "silent"
        self.assertEqual([result async for result in self.plugin.filter_blocked_words(event)], [])
        event.stop_event.assert_called_once()
        self.plugin._execute_behavior_actions.assert_not_awaited()
        event.message_str = "punishment"
        self.assertEqual([result async for result in self.plugin.filter_blocked_words(event)], [])
        self.plugin._execute_behavior_actions.assert_awaited_once_with(event, "mute", 60)

    async def test_session_changes_only_invalidate_that_group(self):
        first = self.plugin._get_matcher(self.session)
        other = self.plugin._get_matcher("other")
        await self.plugin._process_group_command(FakeEvent("owner"), "/屏蔽词 添加 test", self.session)
        self.assertIs(self.plugin._get_matcher("other"), other)
        self.assertIsNot(self.plugin._get_matcher(self.session), first)
        self.assertIsNotNone(self.plugin._get_matcher(self.session).find_match("test").matched_rule)
        self.assertIsNone(self.plugin._get_matcher("other").find_match("test").matched_rule)
        await self.plugin._process_group_command(FakeEvent("owner"), "/屏蔽词 删除 test", self.session)
        self.assertIs(self.plugin._get_matcher("other"), other)
        self.assertIsNone(self.plugin._get_matcher(self.session).find_match("test").matched_rule)

    async def test_global_and_matching_changes_invalidate_all_groups(self):
        for key, value in [("case_sensitive", True), ("use_ac_automaton", False), ("regex_timeout_ms", 100)]:
            with self.subTest(key=key):
                self.plugin._get_matcher(self.session)
                self.plugin._get_matcher("other")
                settings = self.module.normalize_settings({**self.plugin.settings, key: value})
                self.plugin._save_settings(settings)
                self.assertEqual(len(self.plugin._matcher_cache), 0)
        self.plugin._get_matcher(self.session)
        self.plugin._get_matcher("other")
        await self.plugin.llm_add_global_word(FakeEvent(admin=True), "global")
        self.assertEqual(len(self.plugin._matcher_cache), 0)
        self.assertIsNotNone(self.plugin._get_matcher("other").find_match("global").matched_rule)

    async def test_global_command_merges_rules_persistently_and_invalidates_cache(self):
        self.plugin.settings = self.module.normalize_settings({"session_rules": {
            self.session: [{"type": "simple", "pattern": "广告", "behavior": {"mode": "kick"}}],
            "other": [
                {"type": "simple", "pattern": "广告", "behavior": {"mode": "mute"}},
                {"type": "simple", "pattern": "keep"},
            ],
        }})
        self.plugin._get_matcher(self.session)
        self.plugin._get_matcher("other")
        with tempfile.TemporaryDirectory() as directory:
            self.plugin.rules_path = Path(directory) / "rules.json"
            self.plugin._write_settings = self.module.WordFilterPlugin._write_settings.__get__(self.plugin)
            result = await self.plugin._process_group_command(
                FakeEvent(admin=True), "/全局屏蔽词 添加 广告 --行为 静默", self.session
            )
            self.assertIn("已合并 2 条", result)
            self.assertEqual(len(self.plugin._matcher_cache), 0)
            saved = json.loads(self.plugin.rules_path.read_text(encoding="utf-8"))
            self.assertEqual(saved, self.plugin.settings)
            self.assertNotIn(self.session, saved["session_rules"])
            self.assertEqual(saved["session_rules"]["other"][0]["pattern"], "keep")
            for session in (self.session, "other"):
                self.assertEqual(self.plugin._get_matcher(session).find_match("广告").matched_rule["behavior"]["mode"], "silent")

    async def test_global_tool_reports_merge_and_failed_write_does_not_change_rules(self):
        self.plugin.settings = self.module.add_session_word(self.plugin.settings, self.session, "word")
        before = self.plugin.settings
        self.plugin._write_settings.side_effect = OSError("write failed")
        with self.assertRaises(OSError):
            await self.plugin.llm_add_global_word(FakeEvent(admin=True), "word")
        self.assertIs(self.plugin.settings, before)
        self.assertIn(self.session, self.plugin.settings["session_rules"])
        self.plugin._write_settings.side_effect = None
        result = await self.plugin.llm_add_global_word(FakeEvent(admin=True), "word")
        self.assertIn("已合并 1 条", result)
        self.assertNotIn(self.session, self.plugin.settings["session_rules"])

    async def test_behavior_only_change_keeps_matchers_and_legacy_inheritance(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"type": "simple", "pattern": "legacy"}],
            "behavior": {"mode": "kick"},
        })
        matcher = self.plugin._get_matcher(self.session)
        self.assertNotIn("behavior", matcher.find_match("legacy").matched_rule)
        self.plugin._save_settings(self.module.normalize_settings({
            **self.plugin.settings, "behavior": {"mode": "silent"},
        }))
        self.assertIs(self.plugin._get_matcher(self.session), matcher)
        self.assertEqual(self.plugin.settings["behavior"]["mode"], "silent")

    async def test_failed_write_preserves_settings_and_cache(self):
        matcher = self.plugin._get_matcher(self.session)
        settings = self.module.add_session_word(self.plugin.settings, self.session, "word")
        self.plugin._write_settings.side_effect = OSError("write failed")
        with self.assertRaises(OSError):
            self.plugin._save_settings(settings)
        self.assertIs(self.plugin._get_matcher(self.session), matcher)
        self.assertNotIn(self.session, self.plugin.settings["session_rules"])

    async def test_regex_json_preserves_whitespace_for_add_and_delete(self):
        event = FakeEvent(admin=True)
        add = '/全局正则 添加 --json " foo " --行为 禁言 --秒 60'
        self.assertIn("已添加", await self.plugin._process_group_command(event, add, self.session))
        rule = self.plugin.settings["global_rules"][0]
        self.assertEqual(rule["pattern"], " foo ")
        self.assertEqual(rule["behavior"], {"mode": "mute", "mute_duration": 60})
        delete = '/全局正则 删除 --json " foo "'
        self.assertIn("已删除", await self.plugin._process_group_command(event, delete, self.session))
        self.assertEqual(self.plugin.settings["global_rules"], [])
        self.assertIn("JSON", await self.plugin._process_group_command(
            event, '/全局正则 添加 --json "bad', self.session
        ))
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"type": "regex", "pattern": " foo "}],
        })
        self.assertIn("已删除", await self.plugin._process_group_command(event, delete, self.session))

    async def test_custom_wake_prefix_command_and_legacy_slash(self):
        event = FakeEvent("owner")
        event.is_at_or_wake_command = True
        self.assertIn("已添加", await self.plugin._process_group_command(
            event, "屏蔽词 添加 word", self.session
        ))
        self.assertIn("已删除", await self.plugin._process_group_command(
            event, "/屏蔽词 删除 word", self.session
        ))
        event.is_at_or_wake_command = False
        self.assertIsNone(await self.plugin._process_group_command(
            event, "屏蔽词 添加 word", self.session
        ))
        event.is_at_or_wake_command = True
        event.message_str = "屏蔽词 添加 word"
        event.plain_result = lambda text: text
        results = [result async for result in self.plugin.filter_blocked_words(event)]
        self.assertIn("已添加", results[0])
        event.stop_event.assert_called_once()

    async def test_settings_conflicts_are_reported_without_saving(self):
        self.plugin.settings = self.module.normalize_settings({
            "case_sensitive": True,
            "global_rules": [
                {"type": "simple", "pattern": "abc"},
                {"type": "simple", "pattern": "ABC"},
            ],
        })
        self.module.request.json = AsyncMock(return_value={"case_sensitive": False})
        self.module.error_response = Mock()
        await self.plugin.save_rules()
        self.assertIn("全局规则", self.module.error_response.call_args.args[0])
        self.plugin._write_settings.assert_not_called()
        self.assertTrue(self.plugin.settings["case_sensitive"])

    async def test_source_downloads_are_independent_zip_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "main.py").write_text("hello", encoding="utf-8")
            (root / ".vs").mkdir()
            (root / ".vs" / "ignored").write_text("ignored", encoding="utf-8")
            archive = await asyncio.to_thread(self.plugin._build_source_archive, root)
            with zipfile.ZipFile(io.BytesIO(archive)) as zipped:
                self.assertEqual(zipped.namelist(), [f"{self.module.PLUGIN_NAME}/main.py"])
                self.assertEqual(zipped.read(zipped.namelist()[0]), b"hello")
        self.plugin._build_source_archive = Mock(side_effect=[b"one", b"two"])
        self.module.stream_response = Mock(side_effect=lambda content, **kwargs: (list(content), kwargs))
        results = await asyncio.gather(self.plugin.download_source(), self.plugin.download_source())
        self.assertCountEqual([result[0][0] for result in results], [b"one", b"two"])
        self.assertTrue(all(result[1]["content_type"] == "application/zip" for result in results))

    async def test_source_archive_build_does_not_block_event_loop(self):
        started = threading.Event()
        release = threading.Event()

        def build_archive(_root):
            started.set()
            if not release.wait(5):
                raise TimeoutError("archive worker was not released")
            return b"zip"

        self.plugin._build_source_archive = build_archive
        self.module.stream_response = Mock()
        task = asyncio.create_task(self.plugin.download_source())
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            self.assertFalse(task.done())
        finally:
            release.set()
            await task


if __name__ == "__main__":
    unittest.main()