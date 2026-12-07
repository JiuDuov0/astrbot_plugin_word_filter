import asyncio
import importlib
import sys
import types
import unittest
from collections import OrderedDict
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
    web.error_response = web.file_response = web.json_response = Mock()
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


if __name__ == "__main__":
    unittest.main()