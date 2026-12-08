import asyncio
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, AsyncMock, patch
from test_plugin_behavior import load_plugin, FakeEvent


class ScopedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.m = load_plugin()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        with patch.object(self.m, 'get_astrbot_plugin_data_path', return_value=self.temp.name):
            self.p = self.m.WordFilterPlugin(types.SimpleNamespace(register_web_api=Mock()))
        self.addAsyncCleanup(self.p.terminate)
        self.a = self.m.scope_key('aiocqhttp', 'A')
        self.b = self.m.scope_key('aiocqhttp', 'B')
        self.g = self.m.scope_key('aiocqhttp', 'A', 'G')
        self.m.json_response = lambda data: data
        self.m.error_response = lambda message, status_code: {'error': message, 'status': status_code}

    async def save(self, payload):
        self.m.request.json = AsyncMock(return_value=payload)
        return await self.p.scoped_config()

    def event(self, bot='A', group='G', text='', role='member'):
        e = FakeEvent(role, group=group)
        e.message_obj.self_id = bot
        e.message_obj.message_id = '1'
        e.get_sender_id = lambda: 'user'
        e.message_str = text
        e.plain_result = lambda value: value
        e.bot = types.SimpleNamespace(call_action=AsyncMock(return_value={'status':'ok'}))
        return e

    async def test_three_level_fields_and_explicit_empty(self):
        self.p._save_settings(self.m.normalize_settings({'strip_spaces':True, 'whitelist_users':['x'], 'behavior':{'mute_duration':30},
            'bot_settings':{self.a:{'behavior':{'mute_duration':60},'strip_spaces':False}},
            'group_settings':{self.g:{'whitelist_users':[], 'behavior':{'mode':'mute'}}}}))
        value = self.p._effective(self.g)
        self.assertEqual(value['behavior'], {'mode':'mute','reply':'','mute_duration':60})
        self.assertFalse(value['strip_spaces'])
        self.assertEqual(value['whitelist_users'], [])
        self.assertTrue(self.p._effective(self.m.scope_key('aiocqhttp','B','G'))['strip_spaces'])

    async def test_two_bots_same_group_and_empty_rule_override(self):
        self.p._save_settings(self.m.normalize_settings({'global_rules':[{'type':'simple','pattern':'global'}],
            'bot_settings':{self.a:{'global_rules':[{'type':'simple','pattern':'onlyA'}]}},
            'group_settings':{self.g:{'global_rules':[]}}}))
        for bot, group, text, expected in [('A','G','onlyA',False),('A','other','onlyA',True),('B','G','onlyA',False),('B','G','global',True)]:
            e=self.event(bot,group,text)
            _=[x async for x in self.p.filter_blocked_words(e)]
            self.assertEqual(e.stop_event.called,expected)

    async def test_group_admin_copy_on_edit_preserves_regex_and_parent(self):
        self.p._save_settings(self.m.normalize_settings({'global_rules':[{'type':'regex','pattern':'r+'},{'type':'simple','pattern':'old'}]}))
        before=json.dumps(self.p.settings['global_rules'])
        e=self.event(role='admin')
        result=await self.p.llm_add_session_word(e,'new')
        self.assertIn('已添加', result)
        group=self.m.scope_key('aiocqhttp','A','G')
        self.assertEqual([r['pattern'] for r in self.p._effective(group)['global_rules']],['r+','old','new'])
        self.assertEqual(json.dumps(self.p.settings['global_rules']),before)
        self.assertIn('权限不足',await self.p.llm_add_global_word(e,'forbidden'))
        self.assertIn('权限不足',await self.p.llm_add_session_word(self.event(),'forbidden'))
        response=await self.p.llm_configure_group_mute_policy(e,'update','{"regex_timeout_ms":999}')
        self.assertNotIn('已保存', response)

    async def test_policy_change_does_not_reset_count(self):
        await self.p._run_db(self.p._ensure_mute_history)
        await self.p._run_db(self.p._mute_history.record,self.g,'user',123)
        await self.p._update_session_mute_policy(self.g,{'enabled':True,'tiers':[{'count':2,'duration':99}]})
        self.assertEqual(await self.p._run_db(self.p._mute_history.count,self.g,'user'),1)

    async def test_scope_save_reset_and_persistence(self):
        target={'scope':'bot','platform':'aiocqhttp','bot_id':'A'}
        response=await self.save({**target,'action':'save','patch':{'strip_spaces':True}})
        self.assertTrue(response['settings']['strip_spaces'])
        self.assertEqual(response['sources']['strip_spaces'],'机器人')
        self.assertEqual(self.p._read_settings(),self.p.settings)
        response=await self.save({**target,'action':'save','patch':{}})
        self.assertFalse(response['settings']['strip_spaces'])
        self.assertEqual(response['overrides'],{})

    async def test_invalid_scopes_and_values_rejected(self):
        for payload in [ {'scope':'wat'}, {'scope':'bot','platform':'','bot_id':'A'},
            {'scope':'group','platform':'aiocqhttp','bot_id':'A','group_id':'G','action':'save','patch':{'regex_timeout_ms':0}},
            {'scope':'bot','platform':'aiocqhttp','bot_id':'A','action':'save','patch':{'behavior':{'mode':'reply'}}} ]:
            self.assertEqual((await self.save(payload))['status'],400)

    async def test_global_change_validates_descendant_reply(self):
        self.p._save_settings(self.m.normalize_settings({'behavior':{'reply':'hello'},'bot_settings':{self.a:{'behavior':{'mode':'reply'}}}}))
        result=await self.save({'scope':'global','action':'save','patch':{'behavior':{'reply':''}}})
        self.assertEqual(result['status'],400)
        self.assertEqual(self.p.settings['behavior']['reply'],'hello')

    async def test_legacy_master_json_import_preserves_matching(self):
        legacy={'global_rules':[{'type':'simple','pattern':'global'}], 'session_rules':{self.g:[{'type':'simple','pattern':'local'}]},
                'case_sensitive':False,'use_ac_automaton':False,'regex_timeout_ms':50,'behavior':{'mode':'silent','reply':'','mute_duration':600}}
        migrated=self.m.import_legacy(legacy,self.m.normalize_settings)
        self.assertEqual([r['pattern'] for r in self.m.effective(migrated,session=self.g)['global_rules']],['global','local'])
        self.assertEqual(migrated['session_rules'],{})

    async def test_old_development_database_is_not_used(self):
        self.assertEqual(self.p.database_path.name,'scoped_word_filter.sqlite3')

    async def test_rejoin_cancels_cleanup_without_resetting_counts(self):
        await self.p._run_db(self.p._ensure_mute_history)
        await self.p._run_db(self.p._mute_history.record,self.g,'user',123)
        await self.p._run_db(self.p._mute_history.schedule_leave_cleanup,self.g,'user',9999999999)
        e=self.event();e.message_obj.raw_message={'post_type':'notice','notice_type':'group_increase','group_id':'G','user_id':'user'}
        await self.p.handle_onebot_group_member_decrease(e)
        self.assertEqual(await self.p._run_db(self.p._mute_history.pending_leave_cleanups),[])
        self.assertEqual(await self.p._run_db(self.p._mute_history.count,self.g,'user'),1)

    async def test_group_admin_cannot_change_regex_rule(self):
        self.p._save_settings(self.m.normalize_settings({'global_rules':[{'type':'regex','pattern':'blocked'}]}))
        result=await self.p.llm_update_session_word(self.event(role='owner'),'blocked','changed')
        self.assertIn('未找到',result)
        self.assertEqual(self.p.settings['group_settings'],{})

    async def test_non_onebot_scope_rejects_punishment(self):
        result=await self.save({'scope':'bot','platform':'discord','bot_id':'A','action':'save','patch':{'global_rules':[{'type':'simple','pattern':'x','behavior':{'mode':'kick'}}]}})
        self.assertEqual(result['status'],400)

    async def test_fivefix_split_windows_are_independent(self):
        from collections import OrderedDict, deque
        short = self.m.scope_key('aiocqhttp', 'B', 'G')
        self.p._split_buffers = OrderedDict({
            (self.g, 'user'): deque([{'timestamp': 0, 'expires_at': 10, 'text': 'a'}]),
            (short, 'user'): deque([{'timestamp': 0, 'expires_at': .5, 'text': 'b'}]),
        })
        self.p._last_prune_ts = None
        self.p._prune_split_buffers(2, .5)
        self.assertIn((self.g, 'user'), self.p._split_buffers)
        self.assertNotIn((short, 'user'), self.p._split_buffers)

    async def test_fivefix_inherited_normalized_edit(self):
        self.p._save_settings(self.m.normalize_settings({
            'global_rules': [{'type': 'simple', 'pattern': 'a b'}],
            'group_settings': {self.g: {'strip_spaces': True}}}))
        self.assertIsNotNone(self.p._get_matcher(self.g).find_match('ab').matched_rule)
        result = await self.p.llm_update_session_word(self.event(role='admin'), 'a b', 'changed')
        self.assertIn('已修改', result)
        self.assertEqual(self.p.settings['global_rules'][0]['pattern'], 'a b')
        self.assertEqual(self.p._effective(self.g)['global_rules'][0]['pattern'], 'changed')

    async def test_fivefix_hot_matcher_does_not_resolve_or_copy(self):
        self.p._save_settings(self.m.normalize_settings({'bot_settings': {self.a: {'strip_spaces': True}}}))
        matcher = self.p._get_matcher(self.g)
        with patch.object(self.m, 'effective', side_effect=AssertionError('hot path copied settings')):
            for _ in range(10):
                self.assertIs(self.p._get_matcher(self.g), matcher)

    async def test_fivefix_punishment_change_reuses_matcher_and_buffer(self):
        from collections import OrderedDict, deque
        self.p._save_settings(self.m.normalize_settings({'bot_settings': {self.a: {'strip_spaces': True}}}))
        matcher = self.p._get_matcher(self.g)
        self.p._split_buffers = OrderedDict({(self.g, 'user'): deque([{'timestamp': 0, 'expires_at':10, 'text':'a'}])})
        candidate = self.m.normalize_settings({**self.p.settings, 'group_settings': {self.g: {'behavior': {'mute_duration': 99}}}})
        await self.p._save_settings_async(candidate)
        self.assertIs(self.p._get_matcher(self.g), matcher)
        self.assertIn((self.g,'user'), self.p._split_buffers)
        self.assertEqual(self.p._effective(self.g)['behavior']['mute_duration'], 99)

    async def test_fivefix_whitelist_sets_are_cached_and_invalidated(self):
        pair = self.p._whitelists(self.g, self.p._effective(self.g))
        self.assertIsInstance(pair[0], frozenset)
        self.assertIs(pair, self.p._whitelists(self.g, self.p._effective(self.g)))
        self.p._save_settings(self.m.normalize_settings({'group_settings': {self.g: {'whitelist_users': ['user']}}}))
        self.assertIn('user', self.p._whitelists(self.g, self.p._effective(self.g))[1])

    async def test_fivefix_cleanup_queries_coalesce_and_cancel_isolated(self):
        event = self.event()
        started, release = asyncio.Event(), asyncio.Event()
        async def action(*args, **kwargs):
            started.set()
            await release.wait()
            return []
        event.bot.call_action.side_effect = action
        self.p._notice_events = {self.g: event}
        jobs = [asyncio.create_task(self.p._cleanup_members(self.g)) for _ in range(20)]
        await asyncio.wait_for(started.wait(), 2)
        jobs[0].cancel()
        release.set()
        result = await asyncio.gather(*jobs, return_exceptions=True)
        self.assertIsInstance(result[0], asyncio.CancelledError)
        self.assertTrue(all(value == [] for value in result[1:]))
        self.assertEqual(event.bot.call_action.await_count, 1)

    async def test_fivefix_cleanup_rechecks_disabled_policy_after_query(self):
        self.p._save_settings(self.m.normalize_settings({'mute_policy': {'leave_cleanup_enabled': True}}))
        await self.p._run_db(self.p._ensure_mute_history)
        await self.p._run_db(self.p._mute_history.record, self.g, 'user', 1)
        await self.p._run_db(self.p._mute_history.schedule_leave_cleanup, self.g, 'user', 1)
        event = self.event()
        async def action(*args, **kwargs):
            candidate = self.m.normalize_settings({**self.p.settings, 'mute_policy': {'leave_cleanup_enabled': False}})
            await self.p._save_settings_async(candidate)
            return []
        event.bot.call_action.side_effect = action
        self.p._notice_events = {self.g: event}
        await self.p._run_leave_cleanup(self.g, 'user', 1)
        self.assertEqual(await self.p._run_db(self.p._mute_history.count, self.g, 'user'), 1)

    async def test_fivefix_actual_due_tasks_share_query(self):
        self.p._save_settings(self.m.normalize_settings({'mute_policy': {'leave_cleanup_enabled': True}}))
        await self.p._run_db(self.p._ensure_mute_history)
        for index in range(10):
            await self.p._run_db(self.p._mute_history.record, self.g, str(index), 1)
            await self.p._run_db(self.p._mute_history.schedule_leave_cleanup, self.g, str(index), 1)
        event = self.event()
        event.bot.call_action.return_value = []
        self.p._notice_events = {self.g: event}
        await asyncio.gather(*(self.p._run_leave_cleanup(self.g, str(index), 1) for index in range(10)))
        self.assertEqual(event.bot.call_action.await_count, 1)
        self.assertEqual(await self.p._run_db(self.p._mute_history.pending_leave_cleanups), [])
