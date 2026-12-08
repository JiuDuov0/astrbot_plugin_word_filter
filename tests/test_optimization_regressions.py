import asyncio
import threading
import unittest
from collections import OrderedDict
from unittest.mock import AsyncMock, Mock, call, patch
from test_plugin_behavior import PluginBehaviorTests, FakeEvent
from test_mute_policy import MutePolicyTests


class SplitRegressionTests(PluginBehaviorTests):
    def setUp(self):
        super().setUp()
        self.plugin._mute_history = None
        self.plugin._split_buffers = OrderedDict()

    # Do not rerun the inherited test suite in this regression class.
    async def send_text(self, text):
        event = FakeEvent()
        event.get_sender_id = lambda: "user"
        event.message_str = text
        event.message_obj.message_id = "message"
        event.plain_result = lambda text: text
        _ = [item async for item in self.plugin.filter_blocked_words(event)]
        return event.stop_event.called

    async def test_long_messages_preserve_new_boundary(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True,
            "global_rules": [{"type": "simple", "pattern": "bad"}],
        })
        self.assertFalse(await self.send_text("x" * 5000 + "b"))
        self.assertTrue(await self.send_text("ad" + "x" * 5000))

    async def test_three_fragments_and_casefold_expansion(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True,
            "global_rules": [{"type": "simple", "pattern": "ß" * 600}],
        })
        self.assertFalse(await self.send_text("s" * 400))
        self.assertFalse(await self.send_text("s" * 400))
        self.assertTrue(await self.send_text("s" * 400))

    async def test_normalization_change_drops_old_buffer(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True, "strip_spaces": True,
            "global_rules": [{"type": "simple", "pattern": "ab"}],
        })
        self.assertFalse(await self.send_text("a "))
        updated = self.module.normalize_settings(self.plugin.settings)
        updated["strip_spaces"] = False
        self.plugin._save_settings(updated)
        self.assertFalse(await self.send_text("b"))

    async def test_strip_symbols_split_guard_and_cache_invalidation(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True,
            "global_rules": [{"type": "simple", "pattern": "色图"}],
        })
        self.assertFalse(await self.send_text("色.？"))
        old_matcher = self.plugin._get_matcher(self.session)
        updated = self.module.normalize_settings({**self.plugin.settings, "strip_symbols": True})
        self.plugin._save_settings(updated)
        self.assertIsNot(self.plugin._get_matcher(self.session), old_matcher)
        self.assertFalse(await self.send_text("图"))
        self.assertFalse(await self.send_text("色.？"))
        self.assertTrue(await self.send_text("¥）图"))
        self.assertTrue(await self.send_text("色.？”¥）图"))

    async def test_split_recall_only_matching_messages(self):
        bot = Mock(call_action=AsyncMock(return_value={"status": "ok"}))
        for pattern, messages, expected, options in (
            ("foobar", [("unrelated", "无关消息"), ("one", "foo"), ("two", "bar")], ["one", "two"], {}),
            ("strassex", [("unrelated", "无关"), ("one", "xxＳＴＲＡ"), ("empty", "。"), ("two", "ß"), ("three", "Ｅx!")], ["one", "two", "three"], {"strip_symbols": True}),
            ("se", [("unrelated", "无关"), ("one", "ß"), ("two", "e")], ["one", "two"], {}),
        ):
            with self.subTest(pattern=pattern):
                self.plugin.settings = self.module.normalize_settings({
                    "split_guard_enabled": True, **options,
                    "global_rules": [{"type": "simple", "pattern": pattern, "behavior": {"mode": "recall"}}],
                })
                self.plugin._global_matcher = None
                self.plugin._matcher_cache.clear()
                self.plugin._split_buffers.clear()
                bot.call_action.reset_mock()
                for message_id, text in messages:
                    event = FakeEvent()
                    event.get_sender_id = lambda: "user"
                    event.message_str = text
                    event.message_obj.message_id = message_id
                    event.bot = bot
                    _ = [item async for item in self.plugin.filter_blocked_words(event)]
                self.assertEqual(bot.call_action.await_args_list, [call("delete_msg", message_id=item) for item in expected])

    async def test_split_window_uses_ingress_time_not_processing_time(self):
        for first_at, second_at, release_at, expected in ((1.0, 4.0, 5.0, False), (1.0, 2.0, 10.0, True)):
            with self.subTest(expected=expected):
                self.plugin.settings = self.module.normalize_settings({
                    "split_guard_enabled": True, "split_window_seconds": 2,
                    "global_rules": [{"type": "simple", "pattern": "foobar"}, {"type": "regex", "pattern": "never"}],
                })
                self.plugin._global_matcher = None
                self.plugin._matcher_cache.clear()
                self.plugin._split_buffers.clear()
                self.plugin._last_prune_ts = None
                started, release = asyncio.Event(), asyncio.Event()
                original = self.plugin._match_message
                async def delayed(matcher, text, normalized):
                    if text == "foo":
                        started.set()
                        await release.wait()
                    return await original(matcher, text, normalized)
                clock = [first_at]
                with patch.object(self.module, "monotonic", side_effect=lambda: clock[0]), patch.object(self.plugin, "_match_message", side_effect=delayed):
                    first = asyncio.create_task(self.send_text("foo"))
                    await started.wait()
                    clock[0] = second_at
                    second = asyncio.create_task(self.send_text("bar"))
                    await asyncio.sleep(0)
                    clock[0] = release_at
                    release.set()
                    self.assertFalse(await first)
                    self.assertEqual(await second, expected)

    async def test_pruning_does_not_remove_pending_sender_buffer(self):
        self.plugin.settings = self.module.normalize_settings({
            "split_guard_enabled": True, "split_window_seconds": 2,
            "global_rules": [{"type": "simple", "pattern": "foobar"}],
        })
        started, release = asyncio.Event(), asyncio.Event()
        original = self.plugin._match_message
        async def delayed(matcher, text, normalized):
            if text == "bar":
                started.set()
                await release.wait()
            return await original(matcher, text, normalized)
        clock = [1.0]
        with patch.object(self.module, "monotonic", side_effect=lambda: clock[0]), patch.object(self.plugin, "_match_message", side_effect=delayed):
            self.assertFalse(await self.send_text("foo"))
            clock[0] = 2.0
            pending = asyncio.create_task(self.send_text("bar"))
            await started.wait()
            clock[0] = 10.0
            other = FakeEvent()
            other.get_sender_id = lambda: "other"
            other.message_str = "unrelated"
            _ = [item async for item in self.plugin.filter_blocked_words(other)]
            release.set()
            self.assertTrue(await pending)

    async def test_regex_worker_does_not_block_loop_and_is_bounded(self):
        release = threading.Event()
        started = threading.Event()
        guard = threading.Lock()
        active = 0
        peak = 0
        matcher = self.plugin._get_matcher(self.session)
        matcher._regex_rules = [object()]
        def slow(*args, **kwargs):
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
                started.set()
            release.wait(3)
            with guard:
                active -= 1
            return self.module.RuleMatcher(self.module.normalize_settings({})).find_match("")
        matcher.find_regex_match = slow
        jobs = [asyncio.create_task(self.plugin._match_message(matcher, "text", None)) for _ in range(5)]
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            await asyncio.sleep(0.02)
            self.assertLessEqual(peak, 2)
            self.assertFalse(any(job.done() for job in jobs))
        finally:
            release.set()
            await asyncio.gather(*jobs)
            await self.plugin.terminate()

    async def test_database_work_and_cancelled_save_publish_consistently(self):
        started = threading.Event()
        release = threading.Event()
        main_thread = threading.get_ident()
        worker_threads = []
        def write(settings):
            worker_threads.append(threading.get_ident())
            started.set()
            release.wait(3)
        self.plugin._write_settings = write
        updated = self.module.normalize_settings(self.plugin.settings)
        updated["strip_spaces"] = True
        task = asyncio.create_task(self.plugin._save_settings_async(updated))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        finally:
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await self.plugin.terminate()
        self.assertNotEqual(main_thread, worker_threads[0])
        self.assertTrue(self.plugin.settings["strip_spaces"])


class MuteConcurrencyRegressionTests(MutePolicyTests):
    async def test_unrelated_members_do_not_wait_for_network(self):
        self.configure({"enabled": True})
        started = asyncio.Event()
        release = asyncio.Event()
        async def action(name, **params):
            if params.get("user_id") == "slow":
                started.set()
                await release.wait()
            return {"status": "ok"}
        self.bot.call_action.side_effect = action
        slow = asyncio.create_task(self.hit("global", user="slow"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.wait_for(self.hit("global", user="fast"), 2)
            self.assertFalse(slow.done())
        finally:
            release.set()
            await slow
        self.assertEqual(self.plugin._mute_locks, {})


class StorageRegressionTests(unittest.TestCase):
    def test_unchanged_rows_are_not_rewritten(self):
        import sqlite3
        from contextlib import closing
        import tempfile
        from pathlib import Path
        from test_plugin_behavior import load_plugin
        module = load_plugin()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rules.sqlite3"
            store = module.SettingsStore(path)
            store.initialize(Path(directory) / "absent.json")
            settings = module.normalize_settings({"global_rules": [
                {"id": "one", "type": "simple", "pattern": "first"},
                {"id": "two", "type": "simple", "pattern": "second"},
            ]})
            store.save(settings)
            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("CREATE TABLE audit (action TEXT)")
                for operation in ("INSERT", "UPDATE", "DELETE"):
                    connection.execute(f"CREATE TRIGGER audit_{operation} AFTER {operation} ON rules BEGIN INSERT INTO audit VALUES ('{operation}'); END")
            store.save(settings)
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(connection.execute("SELECT * FROM audit").fetchall(), [])
            settings["global_rules"][0]["pattern"] = "changed"
            store.save(settings)
            with closing(sqlite3.connect(path)) as connection, connection:
                self.assertEqual(connection.execute("SELECT * FROM audit").fetchall(), [("UPDATE",)])
            self.assertEqual(store.load(), settings)


# Reuse fixtures without inheriting their tests.
for cls, base in ((SplitRegressionTests, PluginBehaviorTests), (MuteConcurrencyRegressionTests, MutePolicyTests)):
    for name in dir(base):
        if name.startswith("test_") and name not in cls.__dict__:
            setattr(cls, name, None)
# Imported TestCase classes are hidden from unittest discovery in this module.
del PluginBehaviorTests, MutePolicyTests

del cls, base
