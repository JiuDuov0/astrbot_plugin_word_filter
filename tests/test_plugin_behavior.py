import asyncio
import importlib
import inspect
import io
import json
import re
import sys
import tempfile
import threading
import types
import unittest
import zipfile
from collections import OrderedDict, UserDict, deque
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch


def load_plugin():
    package_name = "word_filter_behavior_test_package"
    package = types.ModuleType(package_name)
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    api = types.ModuleType("astrbot.api")
    api.logger = Mock()
    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = object
    event.filter = types.SimpleNamespace(
        llm_tool=lambda **kwargs: lambda function: function,
        event_message_type=lambda *args, **kwargs: lambda function: function,
        on_astrbot_loaded=lambda *args, **kwargs: lambda function: function,
        EventMessageType=types.SimpleNamespace(ALL=object()),
    )
    star = types.ModuleType("astrbot.api.star")
    star.Context = object

    class FakeStar:
        def __init__(self, context):
            self.context = context

    star.Star = FakeStar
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
        self.plugin._whitelist_groups = frozenset(self.plugin.settings["whitelist_groups"])
        self.plugin._whitelist_users = frozenset(self.plugin.settings["whitelist_users"])
        self.plugin._last_prune_ts = None
        self.plugin._global_matcher = None
        self.plugin._settings_lock = asyncio.Lock()
        self.plugin._matcher_cache = OrderedDict()
        self.plugin._matcher_cache_accesses = 0
        self.plugin._matcher_cache_hits = 0
        self.plugin._matcher_cache_rebuilds = 0
        self.plugin._matcher_cache_evictions = 0
        self.plugin._timed_out_patterns = set()
        self.plugin._reported_action_failures = set()
        self.plugin._reported_unsupported_actions = set()
        self.plugin._seen_platforms = {"aiocqhttp"}
        self.plugin._write_settings = Mock()
        self.session = self.module.make_group_session_key("aiocqhttp", "bot", "group")

    def use_test_database(self, directory):
        self.plugin.database_path = Path(directory) / "data.sqlite3"
        self.module.SettingsStore(self.plugin.database_path).initialize(Path(directory) / "rules.json")
        self.plugin._write_settings = self.module.WordFilterPlugin._write_settings.__get__(self.plugin)

    async def test_get_rules_detects_configured_onebot_before_first_message(self):
        self.module.json_response = lambda data: data
        instance = types.SimpleNamespace(config={"type": "aiocqhttp"})
        self.plugin.context = types.SimpleNamespace(
            platform_manager=types.SimpleNamespace(get_insts=lambda: [instance])
        )
        self.plugin._seen_platforms = set()
        result = await self.plugin.get_rules()
        self.assertTrue(result["supports_onebot_actions"])

    async def test_first_start_creates_default_settings_and_reloads_rules(self):
        context = types.SimpleNamespace(register_web_api=Mock())
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(self.module, "get_astrbot_plugin_data_path", return_value=directory):
                plugin = self.module.WordFilterPlugin(context)
                self.assertEqual(plugin.settings, self.module.normalize_settings({}))
                self.assertTrue(plugin.database_path.is_file())
                self.assertEqual(context.register_web_api.call_count, 10)
                self.assertFalse(plugin.settings["use_ac_automaton"])
                self.assertIn(f"/{self.module.PLUGIN_NAME}/rules/add", [call.args[0] for call in context.register_web_api.call_args_list])
                settings = self.module.add_global_rule(plugin.settings, "word")
                plugin._save_settings(settings)
                reloaded = self.module.WordFilterPlugin(context)
                self.assertEqual(reloaded.settings, settings)

    async def test_unsupported_settings_fail_without_rewriting_file(self):
        context = types.SimpleNamespace(register_web_api=Mock())
        with tempfile.TemporaryDirectory() as directory:
            rules_path = Path(directory) / self.module.PLUGIN_NAME / "rules.json"
            rules_path.parent.mkdir()
            contents = json.dumps({"rules": [{"type": "simple", "pattern": "word"}]})
            rules_path.write_text(contents, encoding="utf-8")
            with patch.object(self.module, "get_astrbot_plugin_data_path", return_value=directory):
                with self.assertRaisesRegex(ValueError, "不支持的字段"):
                    self.module.WordFilterPlugin(context)
            self.assertEqual(rules_path.read_text(encoding="utf-8"), contents)

    async def test_session_command_permissions_and_default_behavior(self):
        for role, admin in [("owner", False), ("admin", False), ("member", True)]:
            with self.subTest(role=role, admin=admin):
                event = FakeEvent(role, admin)
                word = f"{role}-{admin}"
                result = await self.plugin._process_group_command(
                    event, f"/屏蔽词 添加 {word} --行为 禁言 --秒 60", self.session
                )
                self.assertTrue(result.succeeded)
                self.assertIn("已添加", result.reply)
                rule = self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[-1]
                self.assertEqual(rule["behavior"], {"mode": "mute", "mute_duration": 60})
        result = await self.plugin._process_group_command(
            FakeEvent("owner"), "/屏蔽词 添加 default", self.session
        )
        self.assertTrue(result.succeeded)
        self.assertIn("已添加", result.reply)
        self.assertEqual(self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[-1]["behavior"], {"mode": "silent"})
        for action in ("添加 blocked", "删除 default"):
            result = await self.plugin._process_group_command(
                FakeEvent("member"), f"/屏蔽词 {action}", self.session
            )
            self.assertFalse(result.succeeded)
            self.assertIn("权限不足", result.reply)
        self.assertEqual(len(self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))), 4)

    async def test_tool_checks_session_permissions(self):
        self.assertIn("权限不足", await self.plugin.llm_add_session_word(FakeEvent("member"), "word"))
        self.assertIn("已添加", await self.plugin.llm_add_session_word(FakeEvent("admin"), "word"))
        self.assertEqual(self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[0]["behavior"], {"mode": "silent"})
        self.assertIn("不是群聊", await self.plugin.llm_add_session_word(FakeEvent("owner", group=""), "word"))
        self.assertIn("权限不足", await self.plugin.llm_add_global_word(FakeEvent("owner"), "global"))

    async def test_llm_tool_schema_describes_all_optional_action_parameters(self):
        for tool in (self.plugin.llm_add_session_word, self.plugin.llm_add_global_word):
            with self.subTest(tool=tool.__name__):
                params = dict(re.findall(r"^\s+(\w+)\((\w+)\):", inspect.getdoc(tool), re.MULTILINE))
                self.assertEqual(params, {"word": "string", "behavior": "string", "mute_duration": "number", "reply": "string"})
                signature = inspect.signature(tool)
                self.assertEqual(signature.parameters["behavior"].default, "silent")
                self.assertIsNone(signature.parameters["mute_duration"].default)
                self.assertIsNone(signature.parameters["reply"].default)

    async def test_llm_tools_add_each_behavior_and_show_the_saved_action(self):
        modes = [
            ("silent", "静默", {}), ("reply", "回复", {"reply": "独立提示"}),
            ("recall", "撤回", {}), ("mute", "禁言", {"mute_duration": 60}),
            ("kick", "踢出", {}), ("recall_mute_kick", "撤回禁言踢出", {"mute_duration": 120}),
        ]
        for scope in ("global", "session"):
            for mode, label, options in modes:
                with self.subTest(scope=scope, mode=mode):
                    self.plugin.settings = self.module.normalize_settings({"behavior": {"mode": "kick"}})
                    self.plugin._matcher_cache.clear()
                    self.plugin._global_matcher = None
                    tool = self.plugin.llm_add_global_word if scope == "global" else self.plugin.llm_add_session_word
                    event = FakeEvent(admin=True) if scope == "global" else FakeEvent("owner")
                    result = await tool(event, "blocked", behavior=mode, **options)
                    rule = (self.plugin.settings["global_rules"][0] if scope == "global"
                            else self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[0])
                    self.assertEqual(rule["behavior"], {"mode": mode, **options})
                    self.assertIn(f"行为：{label}", result)
                    if "mute_duration" in options:
                        self.assertIn(f"{options['mute_duration']} 秒", result)

    async def test_llm_tools_honor_defaults_chinese_actions_and_global_fallbacks(self):
        self.plugin.settings = self.module.normalize_settings({
            "behavior": {"mode": "kick", "reply": "全局提示", "mute_duration": 180},
        })
        result = await self.plugin.llm_add_session_word(FakeEvent("admin"), "default")
        self.assertIn("行为：静默", result)
        self.assertEqual(self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[-1]["behavior"], {"mode": "silent"})
        result = await self.plugin.llm_add_session_word(FakeEvent("owner"), "mute", behavior="禁言")
        self.assertIn("当前为 180 秒", result)
        self.assertEqual(self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[-1]["behavior"], {"mode": "mute"})
        result = await self.plugin.llm_add_global_word(FakeEvent(admin=True), "reply", behavior="回复")
        self.assertIn("提示内容沿用全局设置", result)
        self.assertEqual(self.plugin.settings["global_rules"][-1]["behavior"], {"mode": "reply"})
        result = await self.plugin.llm_add_global_word(FakeEvent(admin=True), "combined", behavior="撤回禁言踢出", mute_duration=1)
        self.assertIn("1 秒", result)
        self.assertEqual(self.plugin.settings["global_rules"][-1]["behavior"], {"mode": "recall_mute_kick", "mute_duration": 1})

    async def test_llm_requested_behavior_is_persisted_and_executed(self):
        other = self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other"))
        with tempfile.TemporaryDirectory() as directory:
            self.use_test_database(directory)
            result = await self.plugin.llm_add_session_word(
                FakeEvent("owner"), "blocked", behavior="mute", mute_duration=2592000,
            )
            self.assertIn("2592000 秒", result)
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)
            self.assertIs(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")), other)
            event = FakeEvent("member")
            event.message_str = "blocked"
            event.get_sender_id = lambda: "user"
            event.bot = types.SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok", "retcode": 0}))
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [])
            event.stop_event.assert_called_once()
            event.bot.call_action.assert_awaited_once_with(
                "set_group_ban", group_id="group", user_id="user", duration=2592000,
            )
            result = await self.plugin.llm_add_global_word(
                FakeEvent(admin=True), "blocked", behavior="reply", reply="专属回复",
            )
            self.assertIn("已添加全局", result)
            self.assertNotIn(self.session, self.plugin.settings["session_rules"])
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)
            event.plain_result = lambda value: value
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [])  # group override remains independent

    async def test_llm_tools_reject_invalid_behavior_without_saving(self):
        for scope in ("global", "session"):
            tool = self.plugin.llm_add_global_word if scope == "global" else self.plugin.llm_add_session_word
            event = FakeEvent(admin=True) if scope == "global" else FakeEvent("owner")
            for options, message in [
                ({"behavior": "invalid"}, "不支持的行为"),
                ({"behavior": None}, "必须是字符串"),
                ({"behavior": []}, "必须是字符串"),
                ({"behavior": "mute", "mute_duration": 0}, "禁言时长"),
                ({"behavior": "mute", "mute_duration": 2592001}, "禁言时长"),
                ({"behavior": "mute", "mute_duration": True}, "禁言时长"),
                ({"behavior": "mute", "mute_duration": 1.5}, "禁言时长"),
                ({"behavior": "mute", "mute_duration": "60"}, "禁言时长"),
                ({"behavior": "kick", "mute_duration": 60}, "只有禁言行为"),
                ({"mute_duration": 60}, "只有禁言行为"),
                ({"behavior": "kick", "reply": "文字"}, "只有回复行为"),
                ({"behavior": "reply", "reply": ""}, "单条提示内容"),
                ({"behavior": "reply"}, "请先设置全局提示"),
            ]:
                with self.subTest(scope=scope, options=options):
                    before = self.plugin.settings
                    result = await tool(event, "invalid", **options)
                    self.assertIn(message, result)
                    self.assertIs(self.plugin.settings, before)
                    self.plugin._write_settings.assert_not_called()

    async def test_non_aiocqhttp_llm_tools_cannot_add_or_change_action_behaviors(self):
        telegram_session = self.module.make_group_session_key("telegram", "bot", "group")
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"id": "global", "type": "simple", "pattern": "old-global"}],
            "session_rules": {
                telegram_session: [{"id": "local", "type": "simple", "pattern": "old-local"}],
            },
        })
        event = FakeEvent("owner")
        event.get_platform_name = lambda: "telegram"
        before = self.plugin.settings
        self.assertIn("仅支持 aiocqhttp", await self.plugin.llm_add_session_word(
            event, "local-new", behavior="mute", mute_duration=60,
        ))
        admin_event = FakeEvent(admin=True)
        admin_event.get_platform_name = lambda: "telegram"
        self.assertIn("仅支持 aiocqhttp", await self.plugin.llm_add_global_word(
            admin_event, "global-new", behavior="kick",
        ))
        self.assertIn("仅支持 aiocqhttp", await self.plugin.llm_update_session_word(
            event, "old-local", "new-local", behavior="mute", mute_duration=60,
        ))
        self.assertIn("仅支持 aiocqhttp", await self.plugin.llm_update_global_rule(
            admin_event, "old-global", "new-global", behavior="kick",
        ))
        self.assertIs(self.plugin.settings, before)
        self.plugin._write_settings.assert_not_called()

    async def test_llm_punishment_parameters_do_not_bypass_permissions(self):
        self.assertIn("权限不足", await self.plugin.llm_add_session_word(
            FakeEvent("member"), "blocked", behavior="kick", mute_duration=60,
        ))
        self.assertIn("不是群聊", await self.plugin.llm_add_session_word(
            FakeEvent("owner", group=""), "blocked", behavior="mute", mute_duration=60,
        ))
        self.assertIn("权限不足", await self.plugin.llm_add_global_word(
            FakeEvent("owner"), "blocked", behavior="mute", mute_duration=60,
        ))
        self.plugin._write_settings.assert_not_called()

    async def test_llm_rule_updates_enforce_scope_permissions_and_exact_targets(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [
                {"id": "global-regex", "type": "regex", "pattern": "old-global"},
                {"id": "global-pattern", "type": "regex", "pattern": r"old\\d+"},
            ],
            "session_rules": {
                self.session: [{"id": "session", "type": "simple", "pattern": "old-local", "behavior": {"mode": "kick"}}],
                "other-group": [{"id": "other", "type": "simple", "pattern": "old-local"}],
            },
        })
        before = self.plugin.settings
        self.assertIn("权限不足", await self.plugin.llm_update_session_word(
            FakeEvent("member"), "old-local", "new-local",
        ))
        self.assertIn("不是群聊", await self.plugin.llm_update_session_word(
            FakeEvent("owner", group=""), "old-local", "new-local",
        ))
        self.assertIn("权限不足", await self.plugin.llm_update_global_rule(
            FakeEvent("owner"), "old-global", "new-global",
        ))
        self.assertIn("未找到", await self.plugin.llm_update_session_word(
            FakeEvent("owner", group="another-group"), "old-local", "new-local",
        ))
        self.assertIs(self.plugin.settings, before)
        self.plugin._write_settings.assert_not_called()

        result = await self.plugin.llm_update_session_word(
            FakeEvent("owner"), "old-local", "new-local",
        )
        self.assertIn("已修改", result)
        self.assertEqual(next(r for r in self.plugin._effective(self.session)["global_rules"] if r["id"] == "session"), {
            "id": "session", "type": "simple", "pattern": "new-local", "behavior": {"mode": "kick"},
        })
        self.assertEqual(self.plugin.settings["session_rules"]["other-group"][0]["pattern"], "old-local")

        result = await self.plugin.llm_update_global_rule(
            FakeEvent(admin=True), r"old\\d+", r"new\\d+", rule_type="regex",
        )
        self.assertIn("已修改", result)
        self.assertEqual(self.plugin.settings["global_rules"][1]["pattern"], r"new\\d+")

    async def test_llm_global_rule_update_finds_normalized_simple_pattern(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"id": "global", "type": "simple", "pattern": "ABC"}],
        })
        result = await self.plugin.llm_update_global_rule(
            FakeEvent(admin=True), "ＡＢＣ", "changed", rule_type="simple",
        )
        self.assertIn("已修改", result)
        self.assertEqual(self.plugin.settings["global_rules"][0]["pattern"], "changed")

    async def test_llm_global_rule_update_merges_group_duplicates_and_preserves_id(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"id": "global", "type": "simple", "pattern": "old"}],
            "session_rules": {
                self.session: [{"id": "local", "type": "simple", "pattern": "new", "behavior": {"mode": "kick"}}],
                "other-group": [{"id": "other", "type": "simple", "pattern": "new"}],
            },
        })
        result = await self.plugin.llm_update_global_rule(
            FakeEvent(admin=True), "old", "new", behavior="mute", mute_duration=60,
        )
        self.assertIn("已合并 2 条", result)
        self.assertEqual(self.plugin.settings["session_rules"], {})
        self.assertEqual(self.plugin.settings["global_rules"][0], {
            "id": "global", "type": "simple", "pattern": "new",
            "behavior": {"mode": "mute", "mute_duration": 60},
        })

    async def test_llm_rule_update_rejects_bad_behavior_and_type_without_saving(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"id": "global", "type": "simple", "pattern": "old"}],
            "session_rules": {self.session: [{"id": "local", "type": "simple", "pattern": "old-session"}]},
        })
        before = self.plugin.settings
        for result, message in [
            (
                await self.plugin.llm_update_session_word(
                    FakeEvent("owner"), "old-session", "new", reply="text"
                ),
                "请指定行为",
            ),
            (
                await self.plugin.llm_update_global_rule(
                    FakeEvent(admin=True), "old", "new", rule_type="unknown"
                ),
                "类型",
            ),
            (
                await self.plugin.llm_update_global_rule(
                    FakeEvent(admin=True), "old", "new", rule_type=[]
                ),
                "类型",
            ),
            (
                await self.plugin.llm_update_global_rule(
                    FakeEvent(admin=True), "old", "new", behavior="invalid"
                ),
                "不支持的行为",
            ),
        ]:
            self.assertIn(message, result)
            self.assertIs(self.plugin.settings, before)
        self.plugin._write_settings.assert_not_called()

    async def test_non_aiocqhttp_commands_cannot_add_onebot_actions(self):
        telegram_session = self.module.make_group_session_key("telegram", "bot", "group")
        event = FakeEvent("owner", admin=True)
        event.get_platform_name = lambda: "telegram"
        before = self.plugin.settings
        session_result = await self.plugin._process_group_command(
            event, "/屏蔽词 添加 local --行为 禁言 --秒 60", telegram_session
        )
        global_result = await self.plugin._process_group_command(
            event, "/全局屏蔽词 添加 global --行为 踢出", telegram_session
        )
        self.assertFalse(session_result.succeeded)
        self.assertFalse(global_result.succeeded)
        self.assertIn("仅支持 aiocqhttp", session_result.reply)
        self.assertIn("仅支持 aiocqhttp", global_result.reply)
        self.assertIs(self.plugin.settings, before)
        self.plugin._write_settings.assert_not_called()

    async def test_non_aiocqhttp_filter_skips_onebot_actions(self):
        self.plugin.settings = self.module.normalize_settings({
            "behavior": {"mode": "kick", "mute_duration": 300},
            "global_rules": [{
                "type": "simple", "pattern": "blocked",
                "behavior": {"mode": "mute", "mute_duration": 60},
            }],
        })
        previous_settings = self.plugin.settings
        self.plugin._execute_behavior_actions = AsyncMock()
        event = FakeEvent("member")
        event.get_platform_name = lambda: "telegram"
        event.message_str = "blocked"
        self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [])
        event.stop_event.assert_called_once()
        self.plugin._execute_behavior_actions.assert_not_awaited()
        self.assertEqual(self.plugin.settings, previous_settings)
        self.assertEqual(self.plugin.settings["global_rules"][0]["behavior"], {
            "mode": "mute", "mute_duration": 60,
        })
        self.assertEqual(self.plugin.settings["behavior"]["mode"], "kick")
        self.plugin._write_settings.assert_not_called()
        self.assertEqual(self.plugin._seen_platforms, {"aiocqhttp", "telegram"})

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
                self.assertEqual(command.succeeded, allowed)
                self.assertIn(expected, command.reply)
                self.assertIn(expected, tool)
        self.assertEqual(len(self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))), 6)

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

    async def test_rejected_commands_are_filtered_before_error_reply(self):
        cases = [
            (FakeEvent("member"), "/屏蔽词 添加 广告"),
            (FakeEvent("member"), "/全局屏蔽词 添加 广告"),
            (FakeEvent("owner"), "/屏蔽词 未知 广告"),
            (FakeEvent("owner"), "/屏蔽词 添加 广告 --行为 未知"),
            (FakeEvent("owner"), "/屏蔽词 删除 广告不存在"),
            (FakeEvent("owner"), "/屏蔽词 列表 广告"),
            (FakeEvent(admin=True), "/全局正则 添加 广告("),
            (FakeEvent(admin=True), "/全局正则 列表 广告"),
        ]
        for event, text in cases:
            with self.subTest(text=text):
                self.plugin.settings = self.module.normalize_settings({
                    "global_rules": [{"type": "simple", "pattern": "广告",
                                      "behavior": {"mode": "mute", "mute_duration": 60}}],
                })
                self.plugin._matcher_cache.clear()
                self.plugin._execute_behavior_actions = AsyncMock()
                event.message_str = text
                event.plain_result = lambda value: value
                replies = [item async for item in self.plugin.filter_blocked_words(event)]
                self.assertEqual(replies, [])
                event.stop_event.assert_called_once()
                self.plugin._execute_behavior_actions.assert_awaited_once_with(event, "mute", 60)
                self.assertEqual(len(self.plugin.settings["global_rules"]), 1)
                self.assertEqual(self.plugin.settings["session_rules"], {})

    async def test_rejected_command_match_uses_configured_behavior(self):
        for mode in ("silent", "reply", "recall", "kick"):
            with self.subTest(mode=mode):
                self.plugin.settings = self.module.normalize_settings({
                    "global_rules": [{"type": "simple", "pattern": "广告", "behavior": {"mode": mode}}],
                    "behavior": {"reply": "过滤提示"},
                })
                self.plugin._matcher_cache.clear()
                self.plugin._global_matcher = None
                self.plugin._execute_behavior_actions = AsyncMock()
                event = FakeEvent("member")
                event.message_str = "/屏蔽词 添加 广告"
                event.plain_result = lambda value: value
                replies = [item async for item in self.plugin.filter_blocked_words(event)]
                self.assertEqual(replies, ["过滤提示"] if mode == "reply" else [])
                event.stop_event.assert_called_once()
                if mode in {"recall", "kick"}:
                    self.plugin._execute_behavior_actions.assert_awaited_once_with(event, mode, 600)
                else:
                    self.plugin._execute_behavior_actions.assert_not_awaited()

    async def test_rejected_command_without_match_still_reports_error(self):
        event = FakeEvent("member")
        event.message_str = "/屏蔽词 添加 safe"
        event.plain_result = lambda value: value
        replies = [item async for item in self.plugin.filter_blocked_words(event)]
        self.assertIn("权限不足", replies[0])
        event.stop_event.assert_called_once()

    async def test_rejected_command_executes_onebot_group_actions(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"type": "simple", "pattern": "广告",
                              "behavior": {"mode": "recall_mute_kick", "mute_duration": 60}}],
        })
        event = FakeEvent("member")
        event.message_str = "/屏蔽词 添加 广告"
        event.message_obj.message_id = "123"
        event.get_sender_id = lambda: "user"
        event.bot = types.SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok", "retcode": 0}))
        event.plain_result = lambda value: value
        self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [])
        self.assertEqual(event.bot.call_action.await_count, 3)
        self.assertEqual(event.bot.call_action.await_args_list, [
            unittest.mock.call("delete_msg", message_id="123"),
            unittest.mock.call("set_group_ban", group_id="group", user_id="user", duration=60),
            unittest.mock.call("set_group_kick", group_id="group", user_id="user"),
        ])

    async def test_successful_command_is_exempt_even_when_it_matches(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"type": "simple", "pattern": "广告", "behavior": {"mode": "kick"}}],
        })
        self.plugin._execute_behavior_actions = AsyncMock()
        event = FakeEvent("owner")
        event.message_str = "/屏蔽词 添加 新广告"
        event.plain_result = lambda value: value
        replies = [item async for item in self.plugin.filter_blocked_words(event)]
        self.assertIn("已添加", replies[0])
        self.assertEqual(self.plugin.settings["group_settings"][self.session]["global_rules"][-1]["pattern"], "新广告")
        event.stop_event.assert_called_once()
        self.plugin._execute_behavior_actions.assert_not_awaited()

    async def test_valid_list_command_is_exempt(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"type": "simple", "pattern": "列表", "behavior": {"mode": "kick"}}],
        })
        self.plugin._execute_behavior_actions = AsyncMock()
        for event, text in [(FakeEvent("member"), "/屏蔽词 列表"),
                            (FakeEvent(admin=True), "/全局正则 列表")]:
            with self.subTest(text=text):
                event.message_str = text
                event.plain_result = lambda value: value
                replies = [item async for item in self.plugin.filter_blocked_words(event)]
                self.assertEqual(len(replies), 1)
                self.assertIn("屏蔽", replies[0])
                event.stop_event.assert_called_once()
        self.plugin._execute_behavior_actions.assert_not_awaited()

    async def test_matcher_cache_reports_hits_rebuilds_and_evictions(self):
        session_rules = {
            key: [{"id": f"rule-{index}", "type": "simple", "pattern": f"word-{index}"}]
            for index, key in enumerate([self.session, *(f"session-{index}" for index in range(128))])
        }
        self.plugin.settings = self.module.normalize_settings({"session_rules": session_rules})
        with patch.object(self.module.logger, "debug") as debug:
            first = self.plugin._get_matcher(self.session)
            self.assertIs(self.plugin._get_matcher(self.session), first)
            self.assertEqual(self.plugin._matcher_cache_hits, 1)
            self.assertEqual(self.plugin._matcher_cache_rebuilds, 2)

            for index in range(128):
                self.plugin._get_matcher(f"session-{index}")
            self.assertEqual(self.plugin._matcher_cache_evictions, 1)
            self.assertEqual(len(self.plugin._matcher_cache), 128)

            self.plugin._matcher_cache_accesses = 999
            self.plugin._get_matcher("session-127")
            debug.assert_called_once()
            self.assertIn("命中", debug.call_args.args[0])

    async def test_empty_groups_share_global_matcher_and_session_matchers_share_regex(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [
                {"id": "global-simple", "type": "simple", "pattern": "global"},
                {"id": "global-regex", "type": "regex", "pattern": r"regex\d+"},
            ],
            "session_rules": {
                self.session: [{"id": "local", "type": "simple", "pattern": "local"}],
            },
        })
        self.plugin._global_matcher = None
        self.plugin._matcher_cache.clear()
        global_matcher = self.plugin._get_matcher("empty-group")
        self.assertIs(self.plugin._get_matcher("another-empty-group"), global_matcher)
        self.assertEqual(len(self.plugin._matcher_cache), 0)

        local_matcher = self.plugin._get_matcher(self.session)
        self.assertIs(local_matcher._regex_rules, global_matcher._regex_rules)
        self.assertEqual(local_matcher.find_match("regex123").matched_rule["id"], "global-regex")
        self.assertEqual(local_matcher.find_match("local").matched_rule["id"], "local")

    async def test_session_changes_only_invalidate_that_group(self):
        first = self.plugin._get_matcher(self.session)
        other = self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other"))
        await self.plugin._process_group_command(FakeEvent("owner"), "/屏蔽词 添加 test", self.session)
        self.assertIs(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")), other)
        self.assertIsNot(self.plugin._get_matcher(self.session), first)
        self.assertIsNotNone(self.plugin._get_matcher(self.session).find_match("test").matched_rule)
        self.assertIsNone(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")).find_match("test").matched_rule)
        await self.plugin._process_group_command(FakeEvent("owner"), "/屏蔽词 删除 test", self.session)
        self.assertIs(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")), other)
        self.assertIsNone(self.plugin._get_matcher(self.session).find_match("test").matched_rule)

    async def test_global_and_matching_changes_invalidate_all_groups(self):
        for key, value in [("case_sensitive", True), ("use_ac_automaton", True), ("regex_timeout_ms", 100)]:
            with self.subTest(key=key):
                self.plugin._get_matcher(self.session)
                self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other"))
                settings = self.module.normalize_settings({**self.plugin.settings, key: value})
                self.plugin._save_settings(settings)
                self.assertEqual(len(self.plugin._matcher_cache), 0)
        self.plugin._get_matcher(self.session)
        self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other"))
        await self.plugin.llm_add_global_word(FakeEvent(admin=True), "global")
        self.assertEqual(len(self.plugin._matcher_cache), 0)
        self.assertIsNotNone(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")).find_match("global").matched_rule)

    async def test_global_command_merges_rules_persistently_and_invalidates_cache(self):
        self.plugin.settings = self.module.normalize_settings({"session_rules": {
            self.session: [{"type": "simple", "pattern": "广告", "behavior": {"mode": "kick"}}],
            "other": [
                {"type": "simple", "pattern": "广告", "behavior": {"mode": "mute"}},
                {"type": "simple", "pattern": "keep"},
            ],
        }})
        self.plugin._get_matcher(self.session)
        self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other"))
        with tempfile.TemporaryDirectory() as directory:
            self.use_test_database(directory)
            result = await self.plugin._process_group_command(
                FakeEvent(admin=True), "/全局屏蔽词 添加 广告 --行为 静默", self.session
            )
            self.assertIn("已合并 2 条", result.reply)
            self.assertEqual(len(self.plugin._matcher_cache), 0)
            saved = self.plugin._read_settings()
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
        self.assertIn("已添加全局", result)
        self.assertNotIn(self.session, self.plugin.settings["session_rules"])

    async def test_add_rule_api_persists_session_and_global_rules(self):
        self.module.json_response = lambda data: data
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        self.module.request.json = AsyncMock(return_value={
            "scope": "session", "type": "simple", "pattern": "广告",
            "platform": " aiocqhttp ", "bot_id": " bot ", "group_id": " group ",
        })
        first = self.plugin._get_matcher(self.session)
        other = self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other"))
        with tempfile.TemporaryDirectory() as directory:
            self.use_test_database(directory)
            result = await self.plugin.add_rule()
            self.assertTrue(result["saved"])
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)
            self.assertEqual(self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[0]["behavior"], {"mode": "silent"})
            self.assertIsNot(self.plugin._get_matcher(self.session), first)
            self.assertIs(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")), other)
            self.assertIsNotNone(self.plugin._get_matcher(self.session).find_match("广告").matched_rule)
            self.assertIsNone(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")).find_match("广告").matched_rule)
            event = FakeEvent("member")
            event.message_str = "广告"
            event.plain_result = lambda value: value
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [])
            event.stop_event.assert_called_once()
            another_group = FakeEvent("member", group="other-group")
            another_group.message_str = "广告"
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(another_group)], [])
            another_group.stop_event.assert_not_called()

            self.module.request.json.return_value = {"scope": "global", "type": "simple", "pattern": "广告"}
            result = await self.plugin.add_rule()
            self.assertEqual(result["merge_info"], "")
            self.assertNotIn(self.session, result["settings"]["session_rules"])
            self.assertEqual(self.plugin._effective(self.session)['global_rules'][0]['id'],
                             result['settings']['group_settings'][self.session]['global_rules'][0]['id'])
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)

            self.module.request.json.return_value = {"scope": "global", "type": "regex", "pattern": " foo "}
            result = await self.plugin.add_rule()
            self.assertEqual(result["settings"]["global_rules"][-1]["pattern"], " foo ")
            self.assertIsNotNone(self.plugin._get_matcher(self.session).find_match("x foo y").matched_rule)
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)

    async def test_add_rule_api_rejects_bad_requests_without_changes(self):
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        before = self.plugin.settings
        for payload in (
            None, {}, {"scope": "other"},
            {"scope": "global", "type": "simple", "pattern": " "},
            {"scope": "global", "type": "regex", "pattern": "("},
            {"scope": "global", "type": [], "pattern": "word"},
            {"scope": "session", "type": "regex", "pattern": "word"},
            {"scope": "session", "type": "simple", "pattern": "word", "platform": "aiocqhttp", "bot_id": 1, "group_id": "group"},
            {"scope": "session", "type": "simple", "pattern": "word", "platform": "aiocqhttp", "bot_id": "bot", "group_id": " "},
        ):
            with self.subTest(payload=payload):
                self.module.request.json = AsyncMock(return_value=payload)
                self.assertEqual((await self.plugin.add_rule())["status"], 400)
                self.assertIs(self.plugin.settings, before)
                self.plugin._write_settings.assert_not_called()

    async def test_add_rule_api_serializes_updates_and_preserves_state_on_failure(self):
        self.module.json_response = lambda data: data
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        self.module.request.json = AsyncMock(side_effect=[
            {"scope": "global", "type": "simple", "pattern": "one"},
            {"scope": "global", "type": "simple", "pattern": "two"},
            {"scope": "global", "type": "simple", "pattern": "one"},
            {"scope": "global", "type": "simple", "pattern": "three"},
        ])
        results = await asyncio.gather(self.plugin.add_rule(), self.plugin.add_rule())
        self.assertTrue(all(result["saved"] for result in results))
        self.assertEqual([rule["pattern"] for rule in self.plugin.settings["global_rules"]], ["one", "two"])
        self.assertEqual((await self.plugin.add_rule())["status"], 400)
        before = self.plugin.settings
        matcher = self.plugin._get_matcher(self.session)
        self.plugin._write_settings.side_effect = OSError("write failed")
        with self.assertRaises(OSError):
            await self.plugin.add_rule()
        self.assertIs(self.plugin.settings, before)
        self.assertIs(self.plugin._get_matcher(self.session), matcher)

    async def test_rule_changes_are_serialized_without_losing_other_updates(self):
        self.module.json_response = lambda data: data
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"id": "one", "type": "simple", "pattern": "one"}],
            "session_rules": {self.session: [{"id": "local", "type": "simple", "pattern": "local"}]},
        })
        self.module.request.json = AsyncMock(side_effect=[
            {"id": "one", "type": "simple", "pattern": "updated", "behavior": {"mode": "kick"}},
            {"id": "local"},
            {"scope": "global", "type": "simple", "pattern": "added", "behavior": {"mode": "mute", "mute_duration": 60}},
        ])
        results = await asyncio.gather(self.plugin.update_rule(), self.plugin.delete_rule(), self.plugin.add_rule())
        self.assertTrue(all(result["saved"] for result in results))
        self.assertEqual([rule["pattern"] for rule in self.plugin.settings["global_rules"]], ["updated", "added"])
        self.assertEqual(self.plugin.settings["global_rules"][0]["behavior"], {"mode": "kick"})
        self.assertEqual(self.plugin.settings["session_rules"], {})

    async def test_update_at_rule_limit_retains_id_and_match_priority(self):
        self.module.json_response = lambda data: data
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"id": f"id-{i}", "type": "simple", "pattern": f"word-{i}"} for i in range(500)],
        })
        self.module.request.json = AsyncMock(return_value={
            "id": "id-0", "type": "simple", "pattern": "updated", "behavior": {"mode": "kick"},
        })
        result = await self.plugin.update_rule()
        self.assertTrue(result["saved"])
        rules = self.plugin.settings["global_rules"]
        self.assertEqual(len(rules), 500)
        self.assertEqual((rules[0]["id"], rules[0]["pattern"]), ("id-0", "updated"))
        match = self.plugin._get_matcher(self.session).find_match("word-1 updated").matched_rule
        self.assertEqual((match["id"], match["behavior"]["mode"]), ("id-0", "kick"))

    async def test_add_rule_api_saves_behavior_with_rule_in_one_operation(self):
        self.module.json_response = lambda data: data
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        self.module.request.json = AsyncMock(side_effect=[
            {"scope": "global", "type": "regex", "pattern": " foo ", "behavior": {"mode": "reply", "reply": "独立提示"}},
            {"scope": "session", "type": "simple", "pattern": "group", "platform": "aiocqhttp", "bot_id": "bot", "group_id": "group", "behavior": {"mode": "mute", "mute_duration": 60}},
            {"scope": "global", "type": "simple", "pattern": "inherited", "behavior": None},
            {"scope": "global", "type": "simple", "pattern": "invalid", "behavior": {"mode": "mute", "mute_duration": 0}},
        ])
        first = await self.plugin.add_rule()
        self.assertEqual(first["rule_id"], self.plugin.settings["global_rules"][0]["id"])
        self.assertEqual(self.plugin.settings["global_rules"][0]["behavior"], {"mode": "reply", "reply": "独立提示"})
        second = await self.plugin.add_rule()
        self.assertEqual(second["rule_id"], self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[0]["id"])
        self.assertEqual(self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[0]["behavior"], {"mode": "mute", "mute_duration": 60})
        await self.plugin.add_rule()
        self.assertNotIn("behavior", self.plugin.settings["global_rules"][-1])
        before = self.plugin.settings
        self.assertEqual((await self.plugin.add_rule())["status"], 400)
        self.assertIs(self.plugin.settings, before)
        self.assertEqual(self.plugin._write_settings.call_count, 3)

    async def test_update_and_delete_rule_api_preserves_order_identity_and_caches(self):
        self.module.json_response = lambda data: data
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [
                {"id": "first", "type": "simple", "pattern": "first"},
                {"id": "second", "type": "simple", "pattern": "second"},
            ],
            "session_rules": {
                self.session: [
                    {"id": "local", "type": "simple", "pattern": "local"},
                    {"id": "keep", "type": "simple", "pattern": "keep"},
                ],
                "other": [{"id": "merge", "type": "simple", "pattern": "merged"}],
            },
        })
        self.module.request.json = AsyncMock(return_value={
            "id": "local", "type": "simple", "pattern": "changed", "behavior": {"mode": "mute", "mute_duration": 45},
        })
        first_matcher = self.plugin._get_matcher(self.session)
        other_matcher = self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other"))
        with tempfile.TemporaryDirectory() as directory:
            self.use_test_database(directory)
            result = await self.plugin.update_rule()
            self.assertTrue(result["saved"])
            self.assertEqual([rule["id"] for rule in self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))], ["local", "keep"])
            self.assertIsNot(self.plugin._get_matcher(self.session), first_matcher)
            self.assertIs(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")), other_matcher)
            match = self.plugin._get_matcher(self.session).find_match("changed").matched_rule
            self.assertEqual(match["behavior"], {"mode": "mute", "mute_duration": 45})
            self.assertIsNone(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")).find_match("changed").matched_rule)
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)

            self.module.request.json.return_value = {"id": "first", "type": "regex", "pattern": "merged", "behavior": None}
            result = await self.plugin.update_rule()
            self.assertEqual(result["merge_info"], "")
            self.assertEqual(self.plugin.settings["session_rules"]["other"][0]["id"], "merge")
            self.assertEqual([rule["id"] for rule in self.plugin.settings["global_rules"]], ["first", "second"])
            self.assertEqual(self.plugin.settings["global_rules"][0]["type"], "regex")
            self.assertNotIn("behavior", self.plugin.settings["global_rules"][0])
            self.assertEqual(len(self.plugin._matcher_cache), 0)
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)

            self.module.request.json.return_value = {"id": "first", "type": "simple", "pattern": "merged", "behavior": {"mode": "mute"}}
            result = await self.plugin.update_rule()
            self.assertIn("已合并 1 条", result["merge_info"])
            self.assertNotIn("other", self.plugin.settings["session_rules"])
            self.assertEqual(self.plugin.settings["global_rules"][0], {"id": "first", "type": "simple", "pattern": "merged", "behavior": {"mode": "mute"}})
            self.assertEqual(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")).find_match("merged").matched_rule["id"], "first")
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)

            self.module.request.json.return_value = {"id": "local"}
            other_matcher = self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other"))
            await self.plugin.delete_rule()
            self.assertIs(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")), other_matcher)
            self.assertEqual([rule["id"] for rule in self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))], ["keep"])
            self.module.request.json.return_value = {"id": "first"}
            await self.plugin.delete_rule()
            self.assertEqual([rule["id"] for rule in self.plugin.settings["global_rules"]], ["second"])
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)

    async def test_global_pattern_update_merges_sessions_and_reports_count(self):
        self.module.json_response = lambda data: data
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"id": "global", "type": "simple", "pattern": "广告"}],
            "session_rules": {
                self.session: [{"id": "local", "type": "simple", "pattern": "代练", "behavior": {"mode": "kick"}}],
                "other": [{"id": "other", "type": "simple", "pattern": "代练"}],
            },
        })
        self.module.request.json = AsyncMock(return_value={
            "id": "global", "type": "simple", "pattern": "代练", "behavior": {"mode": "mute"},
        })
        with tempfile.TemporaryDirectory() as directory:
            self.use_test_database(directory)
            result = await self.plugin.update_rule()
            self.assertTrue(result["saved"])
            self.assertIn("已合并 2 条", result["merge_info"])
            self.assertEqual(result["settings"]["session_rules"], {})
            self.assertEqual(result["settings"]["global_rules"][0]["id"], "global")
            self.assertEqual(self.plugin._get_matcher(self.session).find_match("代练").matched_rule["behavior"], {"mode": "mute"})
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)

    async def test_update_delete_rule_api_rejects_bad_requests_and_failed_writes(self):
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"id": "one", "type": "simple", "pattern": "one"}, {"id": "two", "type": "simple", "pattern": "two"}],
            "session_rules": {self.session: [{"id": "local", "type": "simple", "pattern": "local"}]},
        })
        before = self.plugin.settings
        for payload in (
            None, {}, {"id": "one", "type": "simple", "pattern": "new"},
            {"id": "missing", "type": "simple", "pattern": "new", "behavior": None},
            {"id": "one", "type": "simple", "pattern": "two", "behavior": None},
            {"id": "local", "type": "regex", "pattern": "new", "behavior": None},
            {"id": "local", "type": "simple", "pattern": "two", "behavior": None},
            {"id": "one", "type": "regex", "pattern": "(", "behavior": None},
            {"id": "one", "type": "simple", "pattern": "new", "behavior": {"mode": "reply"}},
        ):
            with self.subTest(payload=payload):
                self.module.request.json = AsyncMock(return_value=payload)
                self.assertEqual((await self.plugin.update_rule())["status"], 400)
                self.assertIs(self.plugin.settings, before)
                self.plugin._write_settings.assert_not_called()
        for payload in (None, {}, {"id": "missing"}):
            self.module.request.json = AsyncMock(return_value=payload)
            self.assertEqual((await self.plugin.delete_rule())["status"], 400)
            self.assertIs(self.plugin.settings, before)
        self.module.request.json = AsyncMock(return_value={"id": "one"})
        matcher = self.plugin._get_matcher(self.session)
        self.plugin._write_settings.side_effect = OSError("write failed")
        with self.assertRaises(OSError):
            await self.plugin.delete_rule()
        self.assertIs(self.plugin.settings, before)
        self.assertIs(self.plugin._get_matcher(self.session), matcher)

    async def test_behavior_only_change_keeps_matchers_and_inheritance(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"type": "simple", "pattern": "inherited"}],
            "behavior": {"mode": "kick"},
        })
        matcher = self.plugin._get_matcher(self.session)
        self.assertNotIn("behavior", matcher.find_match("inherited").matched_rule)
        self.plugin._save_settings(self.module.normalize_settings({
            **self.plugin.settings, "behavior": {"mode": "silent"},
        }))
        self.assertIs(self.plugin._get_matcher(self.session), matcher)
        self.assertEqual(self.plugin.settings["behavior"]["mode"], "silent")

    async def test_rule_behavior_api_persists_and_updates_only_relevant_caches(self):
        self.plugin.settings = self.module.normalize_settings({
            "behavior": {"mode": "silent", "reply": "全局提示"},
            "global_rules": [
                {"id": "simple", "type": "simple", "pattern": "bad"},
                {"id": "regex", "type": "regex", "pattern": r"spam\d+"},
            ],
            "session_rules": {self.session: [{"id": "session", "type": "simple", "pattern": "local"}]},
        })
        self.module.json_response = lambda data: data
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        self.plugin._get_matcher(self.session)
        other = self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other"))
        self.module.request.json = AsyncMock(return_value={
            "id": "session", "behavior": {"mode": "reply", "reply": "群独立提示"},
        })
        with tempfile.TemporaryDirectory() as directory:
            self.use_test_database(directory)
            self.assertEqual(await self.plugin.save_rule_behavior(), {"saved": True})
            self.assertIs(self.plugin._get_matcher(self.module.make_group_session_key("aiocqhttp", "bot", "other")), other)
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)
            event = FakeEvent("member")
            event.message_str = "local"
            event.plain_result = lambda value: value
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], ["群独立提示"])

            self.module.request.json.return_value = {
                "id": "regex", "behavior": {"mode": "reply", "reply": "正则独立提示"},
            }
            self.assertEqual(await self.plugin.save_rule_behavior(), {"saved": True})
            self.assertEqual(len(self.plugin._matcher_cache), 0)
            event.message_str = "spam123"
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], ["正则独立提示"])
            self.assertNotIn("behavior", self.plugin.settings["global_rules"][0])
            self.assertEqual(self.plugin._read_settings(), self.plugin.settings)

            self.module.request.json.return_value = {"id": "regex", "behavior": None}
            self.assertEqual(await self.plugin.save_rule_behavior(), {"saved": True})
            self.assertNotIn("behavior", self.plugin.settings["global_rules"][1])
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [])

            self.module.request.json.return_value = {
                "id": "simple", "behavior": {"mode": "mute", "mute_duration": 45},
            }
            self.assertEqual(await self.plugin.save_rule_behavior(), {"saved": True})
            self.plugin._execute_behavior_actions = AsyncMock()
            event.message_str = "bad"
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [])
            self.plugin._execute_behavior_actions.assert_awaited_once_with(event, "mute", 45)
            self.assertEqual(self.plugin.settings["group_settings"].get(self.session, {}).get("global_rules", self.plugin.settings["session_rules"].get(self.session, []))[0]["behavior"]["reply"], "群独立提示")

    async def test_split_guard_retracts_buffered_messages_and_punishes_once(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True,
            "global_rules": [{
                "type": "simple", "pattern": "敏感词",
                "behavior": {"mode": "mute", "mute_duration": 45},
            }],
        })
        bot = types.SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok", "retcode": 0}))
        first = FakeEvent("member")
        first.get_sender_id = lambda: "user"
        first.message_str = "敏"
        first.message_obj.message_id = "first"
        first.bot = bot
        self.assertEqual([item async for item in self.plugin.filter_blocked_words(first)], [])
        first.stop_event.assert_not_called()

        second = FakeEvent("member")
        second.get_sender_id = lambda: "user"
        second.message_str = "感词"
        second.message_obj.message_id = "second"
        second.bot = bot
        self.assertEqual([item async for item in self.plugin.filter_blocked_words(second)], [])
        second.stop_event.assert_called_once()
        self.assertEqual(bot.call_action.await_args_list, [
            unittest.mock.call("set_group_ban", group_id="group", user_id="user", duration=45),
        ])
        self.assertEqual(len(self.plugin._split_buffers), 0)

    async def test_split_guard_silent_and_reply_do_not_recall_messages(self):
        bot = types.SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok"}))
        for mode, expected_reply in (("silent", []), ("reply", ["matched reply"])):
            with self.subTest(mode=mode):
                behavior = {"mode": mode}
                if mode == "reply":
                    behavior["reply"] = "matched reply"
                self.plugin.settings = self.module.normalize_settings({
                    "split_guard_enabled": True,
                    "global_rules": [{
                        "type": "simple", "pattern": "敏感词", "behavior": behavior,
                    }],
                })
                self.plugin._matcher_cache.clear()
                self.plugin._global_matcher = None
                self.plugin._split_buffers = OrderedDict()
                first = FakeEvent("member")
                first.get_sender_id = lambda: "user"
                first.message_str = "敏"
                first.message_obj.message_id = "first"
                first.bot = bot
                second = FakeEvent("member")
                second.get_sender_id = lambda: "user"
                second.message_str = "感词"
                second.message_obj.message_id = "second"
                second.bot = bot
                second.plain_result = lambda text: text
                self.assertEqual(
                    [item async for item in self.plugin.filter_blocked_words(first)], []
                )
                self.assertEqual(
                    [item async for item in self.plugin.filter_blocked_words(second)],
                    expected_reply,
                )
        bot.call_action.assert_not_awaited()

    async def test_split_guard_skips_missing_message_ids_but_still_punishes(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True,
            "global_rules": [{"type": "simple", "pattern": "敏感词", "behavior": {"mode": "kick"}}],
        })
        bot = types.SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok", "retcode": 0}))
        first = FakeEvent("member")
        first.get_sender_id = lambda: "user"
        first.message_str = "敏"
        first.bot = bot
        self.assertEqual([item async for item in self.plugin.filter_blocked_words(first)], [])
        second = FakeEvent("member")
        second.get_sender_id = lambda: "user"
        second.message_str = "感词"
        second.message_obj.message_id = "second"
        second.bot = bot
        self.assertEqual([item async for item in self.plugin.filter_blocked_words(second)], [])
        self.assertEqual(bot.call_action.await_args_list, [
            unittest.mock.call("set_group_kick", group_id="group", user_id="user"),
        ])

    async def test_split_guard_recall_failures_do_not_interrupt_and_are_rate_limited(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True,
            "global_rules": [{
                "type": "simple", "pattern": "敏感词",
                "behavior": {"mode": "recall"},
            }],
        })
        self.module.logger.warning = Mock()
        bot = types.SimpleNamespace(call_action=AsyncMock(side_effect=RuntimeError("retract failed")))
        for text, message_id in (("敏", "first"), ("感词", "second")):
            event = FakeEvent("member")
            event.get_sender_id = lambda: "user"
            event.message_str = text
            event.message_obj.message_id = message_id
            event.bot = bot
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [])
        self.assertEqual(bot.call_action.await_count, 2)
        self.module.logger.warning.assert_called_once()
        self.assertEqual(len(self.plugin._split_buffers), 0)

    async def test_split_buffer_pruning_is_throttled(self):
        self.plugin._split_buffers = OrderedDict({
            ("session", "sender"): deque([{"timestamp": 0}]),
        })
        self.plugin._last_prune_ts = 10.0
        self.plugin._prune_split_buffers(10.1, 2.0)
        self.assertEqual(len(self.plugin._split_buffers), 1)
        self.plugin._prune_split_buffers(11.0, 2.0)
        self.assertEqual(len(self.plugin._split_buffers), 0)

    async def test_split_guard_does_not_buffer_self_messages_and_expires_old_items(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True,
            "split_window_seconds": 1,
            "global_rules": [{"type": "simple", "pattern": "敏感词"}],
        })
        self_event = FakeEvent("member")
        self_event.get_sender_id = lambda: "bot"
        self_event.message_str = "敏"
        self.assertEqual([item async for item in self.plugin.filter_blocked_words(self_event)], [])
        self.assertFalse(getattr(self.plugin, "_split_buffers", {}))

        first = FakeEvent("member")
        first.get_sender_id = lambda: "user"
        first.message_str = "敏"
        second = FakeEvent("member")
        second.get_sender_id = lambda: "user"
        second.message_str = "感词"
        with patch.object(self.module, "monotonic", side_effect=[1.0, 3.0]):
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(first)], [])
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(second)], [])
        self.assertEqual(len(self.plugin._split_buffers[(self.session, "user")]), 1)

    async def test_split_path_normalizes_message_once_for_match_and_buffer(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True,
            "global_rules": [{"type": "simple", "pattern": "never-match"}],
        })
        self.plugin._global_matcher = None
        self.plugin._matcher_cache.clear()
        matcher = self.plugin._get_matcher(self.session)
        with patch.object(matcher, "normalize_message", wraps=matcher.normalize_message) as normalize:
            event = FakeEvent("member")
            event.get_sender_id = lambda: "user"
            event.message_str = "message"
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [])
        normalize.assert_called_once_with("message")

    async def test_bot_own_messages_are_not_filtered_or_processed_as_commands(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"type": "simple", "pattern": "blocked"}],
        })
        event = FakeEvent("member")
        event.get_sender_id = lambda: "bot"
        event.message_str = "blocked"
        result = [item async for item in self.plugin.filter_blocked_words(event)]
        self.assertEqual(result, [])
        event.stop_event.assert_not_called()
        self.assertEqual(self.plugin._matcher_cache_accesses, 0)

    async def test_group_and_user_whitelists_skip_command_and_filter_processing(self):
        self.plugin.settings = self.module.normalize_settings({
            "whitelist_groups": ["group"],
            "whitelist_users": ["trusted-user"],
            "global_rules": [{"type": "simple", "pattern": "blocked"}],
        })
        self.plugin._whitelist_groups = frozenset(self.plugin.settings["whitelist_groups"])
        self.plugin._whitelist_users = frozenset(self.plugin.settings["whitelist_users"])
        group_event = FakeEvent("member")
        group_event.message_str = "/屏蔽词 添加 should-not-run"
        group_event.get_sender_id = lambda: "ordinary-user"
        self.assertEqual([item async for item in self.plugin.filter_blocked_words(group_event)], [])
        group_event.stop_event.assert_not_called()
        self.assertEqual(len(self.plugin._matcher_cache), 0)

        user_event = FakeEvent("member", group="another-group")
        user_event.message_str = "blocked"
        user_event.get_sender_id = lambda: "trusted-user"
        self.assertEqual([item async for item in self.plugin.filter_blocked_words(user_event)], [])
        user_event.stop_event.assert_not_called()
        self.assertEqual(len(self.plugin._matcher_cache), 0)

    async def test_save_rules_persists_normalization_and_split_options(self):
        self.module.json_response = lambda data: data
        self.module.request.json = AsyncMock(return_value={
            "whitelist_groups": ["group-1", "group-2"],
            "whitelist_users": ["user-1"],
            "normalize_enabled": False,
            "strip_spaces": True,
            "split_guard_enabled": True,
            "split_window_seconds": 3.5,
            "split_max_items": 8,
        })
        result = await self.plugin.save_rules()
        self.assertTrue(result["saved"])
        self.assertEqual(self.plugin._whitelist_groups, frozenset({"group-1", "group-2"}))
        self.assertEqual(self.plugin._whitelist_users, frozenset({"user-1"}))
        self.assertEqual(
            {key: result["settings"][key] for key in (
                "normalize_enabled", "strip_spaces", "split_guard_enabled",
                "split_window_seconds", "split_max_items", "whitelist_groups",
                "whitelist_users",
            )},
            {
                "normalize_enabled": False, "strip_spaces": True,
                "split_guard_enabled": True, "split_window_seconds": 3.5,
                "split_max_items": 8, "whitelist_groups": ["group-1", "group-2"],
                "whitelist_users": ["user-1"],
            },
        )

    async def test_global_settings_update_preserves_independent_and_inherited_replies(self):
        self.plugin.settings = self.module.normalize_settings({
            "behavior": {"mode": "silent", "reply": "旧全局提示"},
            "global_rules": [
                {"id": "one", "type": "simple", "pattern": "one",
                 "behavior": {"mode": "reply", "reply": "独立提示"}},
                {"id": "two", "type": "simple", "pattern": "two",
                 "behavior": {"mode": "reply"}},
            ],
        })
        self.module.json_response = lambda data: data
        self.module.request.json = AsyncMock(return_value={
            "behavior": {"mode": "silent", "reply": "新全局提示", "mute_duration": 600},
        })
        self.assertTrue((await self.plugin.save_rules())["saved"])
        event = FakeEvent("member")
        event.plain_result = lambda value: value
        for message, expected in [("one", "独立提示"), ("two", "新全局提示")]:
            event.message_str = message
            self.assertEqual([item async for item in self.plugin.filter_blocked_words(event)], [expected])

    async def test_platform_detection_uses_configured_adapters_not_old_events(self):
        self.plugin._seen_platforms.add("aiocqhttp")
        self.plugin.context = types.SimpleNamespace(platform_manager=types.SimpleNamespace(
            get_insts=lambda: [types.SimpleNamespace(config={"type": "telegram"})],
        ))
        self.assertFalse(self.plugin._supports_onebot_actions())
        self.plugin.context.platform_manager.get_insts = lambda: [
            types.SimpleNamespace(config={"type": "telegram"}),
            types.SimpleNamespace(config={"type": "aiocqhttp"}),
        ]
        self.assertTrue(self.plugin._supports_onebot_actions())

    async def test_non_aiocqhttp_web_api_rejects_action_behavior_changes(self):
        self.plugin._seen_platforms.clear()
        self.module.json_response = lambda data: data
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        self.plugin.settings = self.module.normalize_settings({
            "behavior": {"mode": "kick"},
            "global_rules": [{"id": "global", "type": "simple", "pattern": "word", "behavior": {"mode": "silent"}}],
            "session_rules": {self.session: [{"id": "session", "type": "simple", "pattern": "local"}]},
        })
        before = self.plugin.settings
        self.module.request.json = AsyncMock(return_value={
            "scope": "global", "type": "simple", "pattern": "new", "behavior": {"mode": "mute", "mute_duration": 60},
        })
        self.assertEqual((await self.plugin.add_rule())["status"], 400)
        self.module.request.json = AsyncMock(return_value={
            "id": "global", "type": "simple", "pattern": "new", "behavior": {"mode": "kick"},
        })
        self.assertEqual((await self.plugin.update_rule())["status"], 400)
        self.module.request.json = AsyncMock(return_value={
            "id": "global", "behavior": {"mode": "mute", "mute_duration": 60},
        })
        self.assertEqual((await self.plugin.save_rule_behavior())["status"], 400)
        self.module.request.json = AsyncMock(return_value={
            "behavior": {"mode": "recall", "reply": "", "mute_duration": 600},
        })
        self.assertEqual((await self.plugin.save_rules())["status"], 400)
        self.assertIs(self.plugin.settings, before)
        self.plugin._write_settings.assert_not_called()

        self.module.request.json = AsyncMock(return_value={
            "scope": "global", "type": "simple", "pattern": "inherit", "behavior": None,
        })
        added = await self.plugin.add_rule()
        self.assertTrue(added["saved"])
        self.assertNotIn("behavior", self.plugin.settings["global_rules"][-1])
        self.assertEqual(self.plugin.settings["behavior"]["mode"], "kick")
        self.plugin._write_settings.assert_called_once()

    async def test_rule_behavior_api_rejects_bad_or_stale_requests_without_changes(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"id": "simple", "type": "simple", "pattern": "bad"}],
        })
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        before = self.plugin.settings
        for payload in (None, {}, {"id": "missing", "behavior": {"mode": "silent"}},
                        {"id": "simple", "behavior": {"mode": "mute", "mute_duration": 0}},
                        {"id": "simple", "behavior": {"mode": "reply"}}):
            with self.subTest(payload=payload):
                self.module.request.json = AsyncMock(return_value=payload)
                result = await self.plugin.save_rule_behavior()
                self.assertEqual(result["status"], 400)
                self.assertIs(self.plugin.settings, before)
                self.plugin._write_settings.assert_not_called()

    async def test_rule_behavior_updates_do_not_overwrite_concurrent_updates(self):
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [
                {"id": "one", "type": "simple", "pattern": "one"},
                {"id": "two", "type": "regex", "pattern": "two.*"},
            ],
        })
        self.module.json_response = lambda data: data
        self.module.request.json = AsyncMock(side_effect=[
            {"id": "one", "behavior": {"mode": "kick"}},
            {"id": "two", "behavior": {"mode": "mute", "mute_duration": 60}},
        ])
        results = await asyncio.gather(self.plugin.save_rule_behavior(), self.plugin.save_rule_behavior())
        self.assertEqual(results, [{"saved": True}, {"saved": True}])
        self.assertEqual(self.plugin.settings["global_rules"][0]["behavior"], {"mode": "kick"})
        self.assertEqual(self.plugin.settings["global_rules"][1]["behavior"]["mute_duration"], 60)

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
        self.assertIn("已添加", (await self.plugin._process_group_command(event, add, self.session)).reply)
        rule = self.plugin.settings["global_rules"][0]
        self.assertEqual(rule["pattern"], " foo ")
        self.assertEqual(rule["behavior"], {"mode": "mute", "mute_duration": 60})
        delete = '/全局正则 删除 --json " foo "'
        self.assertIn("已删除", (await self.plugin._process_group_command(event, delete, self.session)).reply)
        self.assertEqual(self.plugin.settings["global_rules"], [])
        self.assertIn("JSON", (await self.plugin._process_group_command(
            event, '/全局正则 添加 --json "bad', self.session
        )).reply)
        self.plugin.settings = self.module.normalize_settings({
            "global_rules": [{"type": "regex", "pattern": " foo "}],
        })
        self.assertIn("已删除", (await self.plugin._process_group_command(event, delete, self.session)).reply)

    async def test_custom_wake_prefix_command_and_slash(self):
        event = FakeEvent("owner")
        event.is_at_or_wake_command = True
        self.assertIn("已添加", (await self.plugin._process_group_command(
            event, "屏蔽词 添加 word", self.session
        )).reply)
        self.assertIn("已删除", (await self.plugin._process_group_command(
            event, "/屏蔽词 删除 word", self.session
        )).reply)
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