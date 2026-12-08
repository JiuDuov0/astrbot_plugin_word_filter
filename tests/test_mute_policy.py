import asyncio
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch, call

from test_plugin_behavior import FakeEvent, load_plugin


class MutePolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = load_plugin()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        context = types.SimpleNamespace(register_web_api=Mock())
        with patch.object(self.module, "get_astrbot_plugin_data_path", return_value=self.temp.name):
            self.plugin = self.module.WordFilterPlugin(context)
        self.addAsyncCleanup(self.plugin.terminate)
        self.session = self.module.make_group_session_key("aiocqhttp", "bot", "group")
        self.bot = types.SimpleNamespace(call_action=AsyncMock(return_value={"status": "ok"}))

    def configure(self, policy, **options):
        self.plugin.settings = self.module.normalize_settings({
            "session_mute_policies": {self.session: policy},
            "global_rules": [{"type": "simple", "pattern": "global", "behavior": {"mode": "mute", "mute_duration": 10}}],
            "session_rules": {self.session: [{"type": "simple", "pattern": "local", "behavior": {"mode": "mute", "mute_duration": 20}}]},
            **options,
        })
        self.plugin._matcher_cache.clear()

    def event(self, text, group="group", user="user", bot_id="bot"):
        event = FakeEvent("member", group=group)
        event.message_str = text
        event.message_obj.self_id = bot_id
        event.message_obj.message_id = text
        event.get_sender_id = lambda: user
        event.bot = self.bot
        return event

    async def hit(self, text, **kwargs):
        event = self.event(text, **kwargs)
        return [item async for item in self.plugin.filter_blocked_words(event)]

    async def test_shared_counts_isolation_and_restart(self):
        self.configure({"enabled": True, "tiers": [{"count": 2, "duration": 99}], "kick_count": 3})
        await self.hit("global")
        history = self.plugin._mute_history
        connection = history._connection
        await self.hit("local")
        await self.hit("global", group="other")
        await self.hit("global", user="other")
        await self.hit("global", bot_id="other")
        self.assertIs(self.plugin._mute_history._connection, connection)
        history.close()
        self.plugin._mute_history = None
        await self.hit("global")
        self.assertIsNot(self.plugin._mute_history._connection, connection)
        self.assertEqual(self.bot.call_action.await_args_list, [
            call("set_group_ban", group_id="group", user_id="user", duration=10),
            call("set_group_ban", group_id="group", user_id="user", duration=99),
            call("set_group_ban", group_id="other", user_id="user", duration=10),
            call("set_group_ban", group_id="group", user_id="other", duration=10),
            call("set_group_ban", group_id="group", user_id="user", duration=10),
            call("set_group_ban", group_id="group", user_id="user", duration=99),
            call("set_group_kick", group_id="group", user_id="user"),
        ])
        self.assertTrue((Path(self.temp.name) / self.module.PLUGIN_NAME / "scoped_word_filter.sqlite3").is_file())

    async def test_window_counts_boundary_and_failed_ban(self):
        self.configure({"enabled": True, "kick_count": 2, "kick_days": 1})
        with patch.object(self.module, "time", side_effect=[100000, 186400, 272801, 272802]):
            await self.hit("global")
            await self.hit("global")
            await self.hit("global")
            await self.hit("global")
        actions = [item.args[0] for item in self.bot.call_action.await_args_list]
        self.assertEqual(actions, ["set_group_ban", "set_group_ban", "set_group_kick", "set_group_ban", "set_group_ban", "set_group_kick"])
        self.bot.call_action.reset_mock()
        self.bot.call_action.side_effect = [{"status": "failed"}, {"status": "ok"}]
        await self.hit("global", user="failed")
        await self.hit("global", user="failed")
        self.assertEqual(self.plugin._mute_history.count(self.session, "failed"), 1)
        self.assertEqual(self.bot.call_action.await_count, 2)

    async def test_concurrent_hits_are_serialized(self):
        self.configure({"enabled": True, "tiers": [{"count": 2, "duration": 99}], "kick_count": 2})
        async def action(*args, **kwargs):
            await asyncio.sleep(0.01)
            return {"status": "ok"}
        self.bot.call_action.side_effect = action
        await asyncio.gather(self.hit("global"), self.hit("local"))
        self.assertEqual(self.bot.call_action.await_args_list, [
            call("set_group_ban", group_id="group", user_id="user", duration=10),
            call("set_group_ban", group_id="group", user_id="user", duration=99),
            call("set_group_kick", group_id="group", user_id="user"),
        ])

    async def test_split_combined_action_kicks_once_and_counts_once(self):
        self.configure({"enabled": True, "kick_count": 1}, split_guard_enabled=True,
                       global_rules=[{"type": "simple", "pattern": "foobar", "behavior": {"mode": "recall_mute_kick"}}])
        await self.hit("foo")
        await self.hit("bar")
        self.assertEqual([item.args[0] for item in self.bot.call_action.await_args_list],
                         ["delete_msg", "delete_msg", "set_group_ban", "set_group_kick"])
        self.assertEqual(self.plugin._mute_history.count(self.session, "user"), 0)

    async def test_split_combined_action_preserves_count_when_kick_fails(self):
        self.configure({"enabled": True}, split_guard_enabled=True,
                       global_rules=[{"type": "simple", "pattern": "foobar", "behavior": {"mode": "recall_mute_kick"}}])
        self.bot.call_action.side_effect = [
            {"status": "ok"}, {"status": "ok"}, {"status": "ok"}, {"status": "failed"}
        ]
        await self.hit("foo")
        await self.hit("bar")
        self.assertEqual(self.plugin._mute_history.count(self.session, "user"), 1)

    async def test_terminate_closes_reused_mute_history_connection(self):
        self.configure({"enabled": True})
        await self.hit("global")
        connection = self.plugin._mute_history._connection
        await self.plugin.terminate()
        self.assertIsNone(self.plugin._mute_history)
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    async def test_disabled_policy_preserves_behavior_and_does_not_create_history(self):
        self.configure({"enabled": False, "tiers": [{"count": 1, "duration": 99}], "kick_count": 1})
        await self.hit("global")
        self.bot.call_action.assert_awaited_once_with("set_group_ban", group_id="group", user_id="user", duration=10)
        self.assertIsNone(self.plugin._mute_history)

    async def test_default_mute_behavior_and_disabled_interval(self):
        self.configure({"enabled": True, "tiers": [{"count": 2, "duration": 99}]},
                       behavior={"mode": "mute", "mute_duration": 15},
                       global_rules=[{"type": "simple", "pattern": "global"}])
        await self.hit("global")
        self.plugin._effective(self.session)["mute_policy"]["enabled"] = False
        await self.hit("global")
        self.plugin._effective(self.session)["mute_policy"]["enabled"] = True
        await self.hit("global")
        self.assertEqual([item.kwargs["duration"] for item in self.bot.call_action.await_args_list], [15, 15, 99])
        self.assertEqual(self.plugin._mute_history.count(self.session, "user"), 2)

    async def test_disable_while_waiting_does_not_count(self):
        self.configure({"enabled": True, "tiers": [{"count": 1, "duration": 99}]})
        async with self.plugin._member_mute_lock((self.session, "user")):
            task = asyncio.create_task(self.hit("global"))
            await asyncio.sleep(0)
            self.plugin._effective(self.session)["mute_policy"]["enabled"] = False
        await task
        self.bot.call_action.assert_awaited_once_with("set_group_ban", group_id="group", user_id="user", duration=10)
        self.assertIsNone(self.plugin._mute_history)

    async def test_storage_failure_is_reported_without_untracked_ban(self):
        self.configure({"enabled": True})
        with patch.object(self.module, "MuteHistory", side_effect=OSError("disk error")), patch.object(self.module.logger, "warning") as warning:
            await self.hit("global")
        self.bot.call_action.assert_not_awaited()
        self.assertIn("disk error", warning.call_args.args[0])

    async def test_record_failure_reports_that_mute_succeeded(self):
        self.configure({"enabled": True})
        self.plugin._mute_history = Mock()
        self.plugin._mute_history.count.return_value = 0
        self.plugin._mute_history.record.side_effect = OSError("disk error")
        with patch.object(self.module.logger, "warning") as warning:
            await self.hit("global")
        self.bot.call_action.assert_awaited_once()
        self.assertIn("禁言已成功，但计数保存失败", warning.call_args.args[0])

    async def test_leave_event_schedules_persistent_scoped_cleanup(self):
        self.configure({"enabled": True, "leave_cleanup_enabled": True, "leave_cleanup_hours": 2})
        other_session = self.module.make_group_session_key("aiocqhttp", "bot", "other")
        history = self.plugin._mute_history
        self.assertIsNone(history)
        await self.plugin._run_db(self.plugin._ensure_mute_history)
        history = self.plugin._mute_history
        history.record(self.session, "user", 100)
        history.record(self.session, "other-user", 100)
        history.record(other_session, "user", 100)

        event = self.event("")
        event.message_obj.raw_message = {
            "post_type": "notice", "notice_type": "group_decrease",
            "sub_type": "leave", "group_id": "group", "user_id": "user",
        }
        await self.plugin.handle_onebot_group_member_decrease(event)
        pending = await self.plugin._run_db(history.pending_leave_cleanups)
        self.assertEqual(len(pending), 1)
        session, user_id, delete_after = pending[0]
        self.assertEqual((session, user_id), (self.session, "user"))
        self.assertGreaterEqual(delete_after, self.module.time() + 2 * 3600 - 1)
        self.assertEqual(history.count(self.session, "user"), 1)
        self.assertEqual(history.count(self.session, "other-user"), 1)
        self.assertEqual(history.count(other_session, "user"), 1)

    async def test_leave_cleanup_runs_when_due_and_survives_restart(self):
        self.configure({"enabled": True, "leave_cleanup_enabled": True})
        event = self.event("")
        event.bot = types.SimpleNamespace(call_action=AsyncMock(return_value=[]))
        self.plugin._notice_events = {self.session: event}
        history = self.plugin._mute_history
        await self.plugin._run_db(self.plugin._ensure_mute_history)
        history = self.plugin._mute_history
        other_session = self.module.make_group_session_key("aiocqhttp", "bot", "other")
        history.record(self.session, "user", 100)
        history.record(self.session, "other-user", 100)
        history.record(other_session, "user", 100)
        await self.plugin._run_db(
            history.schedule_leave_cleanup, self.session, "user", self.module.time() - 1
        )

        await self.plugin.restore_leave_cleanup_tasks()
        task = self.plugin._leave_cleanup_tasks[(self.session, "user")]
        await task
        self.assertEqual(history.count(self.session, "user"), 0)
        self.assertEqual(history.count(self.session, "other-user"), 1)
        self.assertEqual(history.count(other_session, "user"), 1)
        self.assertEqual(await self.plugin._run_db(history.pending_leave_cleanups), [])

    async def test_leave_cleanup_event_is_ignored_on_non_onebot_platform(self):
        self.configure({"enabled": True, "leave_cleanup_enabled": True})
        event = self.event("")
        event.get_platform_name = lambda: "discord"
        event.message_obj.raw_message = {
            "post_type": "notice", "notice_type": "group_decrease",
            "group_id": "group", "user_id": "user",
        }
        await self.plugin.handle_onebot_group_member_decrease(event)
        self.assertIsNone(self.plugin._mute_history)
        self.assertEqual(self.plugin._leave_cleanup_tasks, {})

    async def test_policy_api_persists_and_rejects_invalid_updates(self):
        self.module.json_response = lambda data: data
        self.module.error_response = lambda message, status_code: {"error": message, "status": status_code}
        policy = {
            "enabled": True, "tiers": [{"count": 2, "duration": 99}],
            "kick_count": 3, "kick_days": 7,
            "leave_cleanup_enabled": False, "leave_cleanup_hours": 24,
        }
        self.plugin._seen_platforms.add("aiocqhttp")
        payload = {"platform": "aiocqhttp", "bot_id": "bot", "group_id": "group", "policy": policy}
        self.module.request.json = AsyncMock(return_value=payload)
        result = await self.plugin.save_session_mute_policy()
        self.assertEqual(self.module.effective(result["settings"], session=self.session)["mute_policy"], policy)
        self.assertEqual(self.module.effective(self.plugin._read_settings(), session=self.session)["mute_policy"], policy)
        self.module.request.json.return_value = {**payload, "policy": {"kick_count": -1}}
        self.assertEqual((await self.plugin.save_session_mute_policy())["status"], 400)
        self.assertEqual(self.module.effective(self.plugin._read_settings(), session=self.session)["mute_policy"], policy)
        self.module.request.json.return_value = {**payload, "platform": "discord"}
        self.assertEqual((await self.plugin.save_session_mute_policy())["status"], 400)
        self.assertEqual(self.module.effective(self.plugin._read_settings(), session=self.session)["mute_policy"], policy)
        self.plugin._seen_platforms.clear()
        self.module.request.json.return_value = payload
        self.assertEqual((await self.plugin.save_session_mute_policy())["status"], 400)
        self.assertEqual(self.module.effective(self.plugin._read_settings(), session=self.session)["mute_policy"], policy)

    async def test_group_policy_isolation_and_default_disabled(self):
        self.configure({"enabled": True, "tiers": [{"count": 1, "duration": 99}]})
        await self.hit("global")
        await self.hit("global", group="other")
        self.assertEqual(self.bot.call_action.await_args_list, [
            call("set_group_ban", group_id="group", user_id="user", duration=99),
            call("set_group_ban", group_id="other", user_id="user", duration=10),
        ])
        other = self.module.make_group_session_key("aiocqhttp", "bot", "other")
        self.assertNotIn(other, self.plugin.settings["session_mute_policies"])
        self.assertEqual(self.plugin._mute_history.count(other, "user"), 0)

    async def test_group_command_is_processed_by_message_handler(self):
        event = self.event("/禁言阶梯 开启")
        event.message_obj.raw_message = {"sender": {"role": "admin"}}
        event.plain_result = lambda text: text
        result = [item async for item in self.plugin.filter_blocked_words(event)]
        self.assertEqual(len(result), 1)
        self.assertIn("已保存本群禁言阶梯", result[0])
        event.stop_event.assert_called_once()
        self.assertTrue(self.module.effective(self.plugin._read_settings(), session=self.session)["mute_policy"]["enabled"])

    async def test_group_command_enables_defaults_updates_and_disables(self):
        owner = FakeEvent("owner")
        member = FakeEvent("member")
        denied = await self.plugin._process_group_command(member, "/禁言阶梯 开启", self.session)
        self.assertFalse(denied.succeeded)
        self.assertEqual(self.plugin.settings["session_mute_policies"], {})
        opened = await self.plugin._process_group_command(owner, "/禁言阶梯 开启", self.session)
        self.assertTrue(opened.succeeded)
        policy = self.plugin._effective(self.session)["mute_policy"]
        self.assertTrue(policy["enabled"])
        self.assertEqual(policy["tiers"], [])  # inherits global tiers rather than injecting defaults
        changed = await self.plugin._process_group_command(
            owner, '/禁言阶梯 修改 {"kick_count": 4, "leave_cleanup_enabled": true}', self.session
        )
        self.assertTrue(changed.succeeded)
        policy = self.plugin._effective(self.session)["mute_policy"]
        self.assertEqual(policy["kick_count"], 4)
        self.assertTrue(policy["leave_cleanup_enabled"])
        invalid = await self.plugin._process_group_command(owner, '/禁言阶梯 修改 {"kick_count": -1}', self.session)
        self.assertFalse(invalid.succeeded)
        self.assertEqual(self.plugin._effective(self.session)["mute_policy"], policy)
        closed = await self.plugin._process_group_command(owner, "/禁言阶梯 关闭", self.session)
        self.assertTrue(closed.succeeded)
        self.assertFalse(self.module.effective(self.plugin._read_settings(), session=self.session)["mute_policy"]["enabled"])
        self.assertEqual(self.module.effective(self.plugin._read_settings(), session=self.session)["mute_policy"]["kick_count"], 4)

    async def test_llm_policy_permissions_updates_and_platform(self):
        member = FakeEvent("member")
        admin = FakeEvent("admin")
        astr_admin = FakeEvent("member", admin=True)
        self.assertIn("权限不足", await self.plugin.llm_configure_group_mute_policy(member, "enable"))
        self.assertIn("已保存", await self.plugin.llm_configure_group_mute_policy(admin, "enable"))
        self.assertIn("已保存", await self.plugin.llm_configure_group_mute_policy(
            astr_admin, "update", '{"kick_days": 3}'
        ))
        self.assertEqual(self.plugin._effective(self.session)["mute_policy"]["kick_days"], 3)
        self.assertIn("本群禁言阶梯", await self.plugin.llm_configure_group_mute_policy(admin, "view"))
        self.assertIn("已保存", await self.plugin.llm_configure_group_mute_policy(admin, "disable"))
        self.assertFalse(self.plugin._effective(self.session)["mute_policy"]["enabled"])
        admin.get_platform_name = lambda: "discord"
        self.assertIn("仅支持 aiocqhttp", await self.plugin.llm_configure_group_mute_policy(admin, "enable"))
        admin.group = ""
        self.assertIn("不是群聊", await self.plugin.llm_configure_group_mute_policy(admin, "enable"))

    async def test_kick_success_clears_and_failure_keeps_group_history(self):
        self.configure({"enabled": True, "kick_count": 1})
        self.bot.call_action.side_effect = [{"status": "ok"}, {"status": "failed"},
                                            {"status": "ok"}, {"status": "ok"}]
        await self.hit("global")
        self.assertEqual(self.plugin._mute_history.count(self.session, "user"), 1)
        await self.hit("global")
        self.assertEqual(self.plugin._mute_history.count(self.session, "user"), 0)

    def test_validate_policy(self):
        invalid = [
            {"enabled": 1}, {"unknown": 1}, {"tiers": "1:20"},
            {"tiers": [{"count": 2, "duration": 10}, {"count": 2, "duration": 20}]},
            {"tiers": [{"count": True, "duration": 10}]},
            {"tiers": [{"count": 1, "duration": 2592001}]},
            {"kick_count": -1}, {"kick_days": 1.5},
            {"leave_cleanup_enabled": 1}, {"leave_cleanup_hours": 0},
            {"leave_cleanup_hours": 87601},
        ]
        for policy in invalid:
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                self.module.normalize_settings({"session_mute_policies": {self.session: policy}})
        for session in ("invalid", '["discord","bot","group"]', '["aiocqhttp", "bot", "group"]'):
            with self.subTest(session=session), self.assertRaises(ValueError):
                self.module.normalize_settings({"session_mute_policies": {session: {}}})


if __name__ == "__main__":
    unittest.main()
