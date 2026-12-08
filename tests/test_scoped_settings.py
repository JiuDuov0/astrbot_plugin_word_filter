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
        self.assertEqual(value['whitelist_users'], ['x'])
        self.assertTrue(self.p._effective(self.m.scope_key('aiocqhttp','B','G'))['strip_spaces'])

    async def test_two_bots_same_group_and_empty_rule_override(self):
        self.p._save_settings(self.m.normalize_settings({'global_rules':[{'type':'simple','pattern':'global'}],
            'bot_settings':{self.a:{'global_rules':[{'type':'simple','pattern':'onlyA'}]}},
            'group_settings':{self.g:{'global_rules':[]}}}))
        for bot, group, text, expected in [('A','G','onlyA',True),('A','other','onlyA',True),('B','G','onlyA',False),('B','G','global',True)]:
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

    async def test_strip_symbols_inheritance_persistence_and_group_tool(self):
        self.p._save_settings(self.m.normalize_settings({
            'global_rules': [{'type': 'simple', 'pattern': '色图'}],
        }))
        target = {'scope': 'bot', 'platform': 'aiocqhttp', 'bot_id': 'A'}
        result = await self.save({**target, 'action': 'save', 'patch': {'strip_symbols': True}})
        self.assertEqual(result['sources']['strip_symbols'], '机器人')
        self.assertTrue(self.p._read_settings()['bot_settings'][self.a]['strip_symbols'])
        event = self.event(text='色.？”¥）图')
        self.assertEqual([x async for x in self.p.filter_blocked_words(event)], [])
        event.stop_event.assert_called_once()
        other = self.event(bot='B', text='色.？”¥）图')
        _ = [x async for x in self.p.filter_blocked_words(other)]
        other.stop_event.assert_not_called()
        updated = await self.p.llm_update_session_word(self.event(role='admin'), '色。图', '色图', behavior='mute')
        self.assertIn('已修改', updated)
        result = await self.save({**target, 'action': 'save', 'patch': {}})
        self.assertFalse(result['settings']['strip_symbols'])

    async def test_strip_symbols_group_override_and_conflict_rejection(self):
        self.p._save_settings(self.m.normalize_settings({
            'strip_symbols': True,
            'global_rules': [{'type': 'simple', 'pattern': '色图'}],
        }))
        target = {'scope': 'group', 'platform': 'aiocqhttp', 'bot_id': 'A', 'group_id': 'G'}
        result = await self.save({**target, 'action': 'save', 'patch': {'strip_symbols': False}})
        self.assertEqual(result['sources']['strip_symbols'], '当前群')
        event = self.event(text='色。图')
        _ = [x async for x in self.p.filter_blocked_words(event)]
        event.stop_event.assert_not_called()
        result = await self.save({**target, 'action': 'save', 'patch': {}})
        self.assertTrue(result['settings']['strip_symbols'])
        event = self.event(text='色。图')
        _ = [x async for x in self.p.filter_blocked_words(event)]
        event.stop_event.assert_called_once()

        self.p._save_settings(self.m.normalize_settings({
            'global_rules': [{'type': 'simple', 'pattern': 'a.b'}, {'type': 'simple', 'pattern': 'ab'}],
        }))
        result = await self.save({**target, 'action': 'save', 'patch': {'strip_symbols': True}})
        self.assertEqual(result['status'], 400)
        self.assertFalse(self.p._effective(self.g)['strip_symbols'])
        self.assertFalse(self.p._read_settings()['strip_symbols'])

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

    async def test_old_rule_api_survives_group_save_and_remains_editable(self):
        target = {'scope': 'group', 'platform': 'aiocqhttp', 'bot_id': 'A', 'group_id': 'G'}
        self.m.request.json = AsyncMock(return_value={**target, 'scope': 'session', 'type': 'simple',
                                                      'pattern': 'legacy', 'behavior': None})
        added = await self.p.add_rule()
        rule_id = added['rule_id']
        rule = self.p.settings['group_settings'][self.g]['global_rules'][0]
        self.assertEqual(rule['id'], rule_id)
        self.assertNotIn('behavior', rule)
        self.assertNotIn(self.g, self.p.settings['session_rules'])
        self.assertEqual(self.p._read_settings(), self.p.settings)
        with patch.object(self.m, 'get_astrbot_plugin_data_path', return_value=self.temp.name):
            restarted = self.m.WordFilterPlugin(types.SimpleNamespace(register_web_api=Mock()))
        self.addAsyncCleanup(restarted.terminate)
        self.assertEqual(restarted.settings, self.p.settings)
        self.assertEqual(restarted._effective(self.g)['global_rules'][0]['id'], rule_id)
        shown = await self.save({**target, 'action': 'get'})
        self.assertEqual(shown['overrides']['global_rules'][0]['id'], rule_id)
        self.assertEqual(shown['rule_sources'], ['当前群'])
        saved = await self.save({**target, 'action': 'save', 'patch': {**shown['overrides'], 'strip_spaces': True}})
        self.assertEqual(saved['settings']['global_rules'][0]['id'], rule_id)
        self.assertEqual(self.p._read_settings(), self.p.settings)
        self.m.request.json = AsyncMock(return_value={'id': rule_id, 'type': 'simple', 'pattern': 'changed', 'behavior': None})
        self.assertTrue((await self.p.update_rule())['saved'])
        self.m.request.json.return_value = {'id': rule_id, 'behavior': {'mode': 'mute', 'mute_duration': 60}}
        self.p._seen_platforms.add('aiocqhttp')
        self.assertTrue((await self.p.save_rule_behavior())['saved'])
        self.assertEqual(self.p._effective(self.g)['global_rules'][0]['behavior']['mode'], 'mute')
        self.m.request.json.return_value = {'id': rule_id}
        self.assertTrue((await self.p.delete_rule())['saved'])
        self.assertEqual(self.p._effective(self.g)['global_rules'], [])
        self.assertEqual(self.p._read_settings(), self.p.settings)

    async def test_old_rule_api_checks_effective_duplicates_and_actions(self):
        self.p._save_settings(self.m.normalize_settings({
            'global_rules': [{'id': 'global', 'type': 'simple', 'pattern': 'global'}],
            'bot_settings': {self.a: {'global_rules': [{'id': 'bot', 'type': 'simple', 'pattern': 'bot'}]}},
            'group_settings': {self.g: {'strip_symbols': True, 'case_sensitive': False,
                                        'global_rules': [{'id': 'local', 'type': 'simple', 'pattern': 'a.b',
                                                          'behavior': {'mode': 'reply', 'reply': 'old'}}]}},
        }))
        payload = {'scope': 'session', 'platform': 'aiocqhttp', 'bot_id': 'A', 'group_id': 'G',
                   'type': 'simple', 'pattern': 'AB', 'behavior': {'mode': 'silent'}}
        original = self.p.settings
        for word in ('AB', 'GLOBAL', 'b.o.t'):
            self.m.request.json = AsyncMock(return_value={**payload, 'pattern': word})
            self.assertEqual((await self.p.add_rule())['status'], 400)
            self.assertIs(self.p.settings, original)
            self.assertEqual(self.p._read_settings(), original)
        self.assertEqual(self.p._effective(self.g)['global_rules'][-1]['behavior']['reply'], 'old')
        for changes in ({'type': 'regex'}, {'pattern': '...'}, {'behavior': {'mode': 'mute'}}):
            self.m.request.json = AsyncMock(return_value={**payload, 'pattern': 'new', **changes})
            self.assertEqual((await self.p.add_rule())['status'], 400)
            self.assertIs(self.p.settings, original)
        self.p._seen_platforms.add('aiocqhttp')
        self.m.request.json = AsyncMock(return_value={**payload, 'pattern': 'N.e.w',
                                                     'behavior': {'mode': 'mute', 'mute_duration': 60}})
        result = await self.p.add_rule()
        rule = self.p.settings['group_settings'][self.g]['global_rules'][-1]
        self.assertEqual((rule['id'], rule['pattern'], rule['behavior']),
                         (result['rule_id'], 'New', {'mode': 'mute', 'mute_duration': 60}))
        self.assertEqual(self.p._read_settings(), self.p.settings)

    async def test_old_rule_api_uses_group_case_and_normalization_settings(self):
        self.p._save_settings(self.m.normalize_settings({
            'global_rules': [{'id': 'global', 'type': 'simple', 'pattern': 'ABC'}],
            'group_settings': {self.g: {'case_sensitive': True, 'normalize_enabled': False}},
        }))
        payload = {'scope': 'session', 'platform': 'aiocqhttp', 'bot_id': 'A', 'group_id': 'G',
                   'type': 'simple', 'pattern': 'abc'}
        self.m.request.json = AsyncMock(return_value=payload)
        result = await self.p.add_rule()
        self.assertTrue(result['saved'])
        self.assertEqual(self.p.settings['group_settings'][self.g]['global_rules'][0]['pattern'], 'abc')
        self.m.request.json.return_value = {**payload, 'pattern': 'ＡＢＣ'}
        self.assertTrue((await self.p.add_rule())['saved'])
        self.assertEqual(self.p.settings['group_settings'][self.g]['global_rules'][1]['pattern'], 'ＡＢＣ')
        self.assertEqual(self.p._read_settings(), self.p.settings)

    async def test_old_rule_api_edit_migrates_existing_session_rules(self):
        self.p._save_settings(self.m.normalize_settings({
            'session_rules': {self.g: [
                {'id': 'legacy', 'type': 'simple', 'pattern': 'old'},
                {'id': 'other', 'type': 'simple', 'pattern': 'other'},
            ]},
        }))
        self.m.request.json = AsyncMock(return_value={
            'id': 'legacy', 'type': 'simple', 'pattern': 'new', 'behavior': None,
        })
        self.assertTrue((await self.p.update_rule())['saved'])
        self.assertNotIn(self.g, self.p.settings['session_rules'])
        self.assertEqual([rule['pattern'] for rule in self.p.settings['group_settings'][self.g]['global_rules']], ['new', 'other'])
        self.m.request.json.return_value = {'id': 'other'}
        self.assertTrue((await self.p.delete_rule())['saved'])
        self.assertEqual([rule['pattern'] for rule in self.p._effective(self.g)['global_rules']], ['new'])
        self.assertEqual(self.p._read_settings(), self.p.settings)

    async def test_old_rule_api_migrates_conflicts_with_legacy_priority(self):
        self.p._save_settings(self.m.normalize_settings({
            'group_settings': {self.g: {'global_rules': [
                {'id': 'group', 'type': 'simple', 'pattern': 'same', 'behavior': {'mode': 'silent'}},
                {'id': 'keep', 'type': 'simple', 'pattern': 'keep'}]}},
            'session_rules': {self.g: [{'id': 'legacy', 'type': 'simple', 'pattern': 'SAME',
                                        'behavior': {'mode': 'reply', 'reply': 'legacy'}}]},
        }))
        before = self.p._effective(self.g)['global_rules']
        self.assertEqual([r['id'] for r in before], ['legacy', 'keep'])
        payload = {'scope': 'session', 'platform': 'aiocqhttp', 'bot_id': 'A', 'group_id': 'G',
                   'type': 'simple', 'pattern': 'new'}
        original = self.p.settings
        self.m.request.json = AsyncMock(return_value={**payload, 'pattern': 'same'})
        self.assertEqual((await self.p.add_rule())['status'], 400)
        self.assertIs(self.p.settings, original)
        self.assertEqual(self.p._read_settings(), original)
        self.m.request.json.return_value = payload
        result = await self.p.add_rule()
        rules = self.p.settings['group_settings'][self.g]['global_rules']
        self.assertEqual(rules[:2], before)
        self.assertEqual(rules[2]['id'], result['rule_id'])
        self.assertEqual(rules[2]['behavior'], {'mode': 'silent'})
        self.assertNotIn(self.g, self.p.settings['session_rules'])
        self.assertEqual(self.p._read_settings(), self.p.settings)

    async def test_legacy_and_group_rule_priority_survives_import_and_save(self):
        settings = self.m.normalize_settings({
            'bot_settings': {self.a: {'global_rules': [{'id': 'bot', 'type': 'simple', 'pattern': 'same'}]}},
            'group_settings': {self.g: {'global_rules': [
                {'id': 'group', 'type': 'simple', 'pattern': 'same'},
                {'id': 'group-only', 'type': 'simple', 'pattern': 'other'}]}},
            'session_rules': {self.g: [{'id': 'legacy', 'type': 'simple', 'pattern': 'SAME'}]},
        })
        before = self.m.effective(settings, session=self.g)
        imported = self.m.import_legacy(settings, self.m.normalize_settings)
        self.assertEqual(self.m.effective(imported, session=self.g), before)
        self.p._save_settings(settings)
        target = {'scope': 'group', 'platform': 'aiocqhttp', 'bot_id': 'A', 'group_id': 'G'}
        shown = await self.save({**target, 'action': 'get'})
        self.assertEqual([r['id'] for r in shown['overrides']['global_rules']], ['legacy', 'group-only'])
        saved = await self.save({**target, 'action': 'save', 'patch': {'strip_spaces': False}})
        self.assertEqual([r['id'] for r in saved['settings']['global_rules']], ['legacy', 'group-only'])
        self.assertEqual(self.p._read_settings(), self.p.settings)
        reset = await self.save({**target, 'action': 'save', 'patch': {'global_rules': []}})
        self.assertEqual([r['id'] for r in reset['settings']['global_rules']], ['bot'])

    async def test_incremental_policy_update_migrates_all_legacy_fields(self):
        legacy = {'enabled': True, 'tiers': [{'count': 2, 'duration': 70}], 'kick_count': 4,
                  'kick_days': 3, 'leave_cleanup_enabled': True, 'leave_cleanup_hours': 12}
        self.p._save_settings(self.m.normalize_settings({
            'mute_policy': {'tiers': [{'count': 1, 'duration': 10}]},
            'group_settings': {self.g: {'mute_policy': {'tiers': [{'count': 2, 'duration': 20},
                                                                  {'count': 3, 'duration': 30}],
                                                       'kick_days': 8}}},
            'session_mute_policies': {self.g: legacy},
        }))
        before = self.p._effective(self.g)['mute_policy']
        original = self.p.settings
        with self.assertRaises(ValueError):
            await self.p._update_session_mute_policy(self.g, {'kick_count': -1})
        self.assertIs(self.p.settings, original)
        self.assertEqual(self.p._read_settings(), original)
        await self.p._run_db(self.p._ensure_mute_history)
        await self.p._run_db(self.p._mute_history.record, self.g, 'user', 123)
        result = await self.p._update_session_mute_policy(self.g, {'kick_count': 7})
        self.assertEqual(result, {**before, 'kick_count': 7})
        self.assertEqual(await self.p._run_db(self.p._mute_history.count, self.g, 'user'), 1)
        self.assertEqual(result['tiers'], [{'count': 1, 'duration': 10}, {'count': 2, 'duration': 70},
                                           {'count': 3, 'duration': 30}])
        self.assertNotIn(self.g, self.p.settings['session_mute_policies'])
        self.assertEqual(self.p._read_settings(), self.p.settings)
        previous = self.p.settings
        with self.assertRaises(ValueError):
            await self.p._update_session_mute_policy(self.g, {'kick_count': -1})
        self.assertIs(self.p.settings, previous)
        self.assertEqual(self.p._read_settings(), previous)

    async def test_scope_save_and_import_preserve_legacy_policy_tiers(self):
        settings = self.m.normalize_settings({
            'group_settings': {self.g: {'mute_policy': {'tiers': [{'count': 2, 'duration': 20},
                                                                  {'count': 3, 'duration': 30}]}}},
            'session_mute_policies': {self.g: {'enabled': True, 'tiers': [{'count': 2, 'duration': 70}],
                                                'kick_count': 4}},
        })
        before = self.m.effective(settings, session=self.g)['mute_policy']
        imported = self.m.import_legacy(settings, self.m.normalize_settings)
        self.assertEqual(self.m.effective(imported, session=self.g)['mute_policy'], before)
        self.p._save_settings(settings)
        target = {'scope': 'group', 'platform': 'aiocqhttp', 'bot_id': 'A', 'group_id': 'G'}
        shown = await self.save({**target, 'action': 'get'})
        self.assertEqual(shown['overrides']['mute_policy']['kick_count'], 4)
        self.assertEqual(shown['tier_sources'], ['当前群', '当前群'])
        result = await self.save({**target, 'action': 'save', 'patch': {'strip_spaces': True}})
        self.assertEqual(result['settings']['mute_policy'], before)
        self.assertEqual(self.p._read_settings(), self.p.settings)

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
        result = await self.p.llm_update_session_word(self.event(role='admin'), 'a b', 'ab', behavior='mute', mute_duration=60)
        self.assertIn('已修改', result)
        self.assertEqual(self.p.settings['global_rules'][0]['pattern'], 'a b')
        self.assertEqual(self.p._effective(self.g)['global_rules'][0]['pattern'], 'ab')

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

    async def test_additive_tiers_rules_and_whitelist_priority(self):
        self.p._save_settings(self.m.normalize_settings({
            'global_rules':[{'type':'simple','pattern':'spam','behavior':{'mode':'silent'}}],
            'whitelist_users':['global'], 'mute_policy':{'tiers':[{'count':2,'duration':20},{'count':4,'duration':40}]},
            'bot_settings':{self.a:{'global_rules':[{'type':'simple','pattern':'spam','behavior':{'mode':'mute'}}], 'whitelist_users':['bot'], 'mute_policy':{'tiers':[{'count':2,'duration':60}]}}},
            'group_settings':{self.g:{'global_rules':[{'type':'simple','pattern':'spam','behavior':{'mode':'kick'}}], 'whitelist_users':['group'], 'mute_policy':{'tiers':[{'count':2,'duration':90},{'count':3,'duration':100}]}}}}))
        resolved=self.p._effective(self.g)
        self.assertEqual(resolved['global_rules'][0]['behavior']['mode'],'kick')
        self.assertEqual(resolved['whitelist_users'],['global','bot','group'])
        self.assertEqual(resolved['mute_policy']['tiers'],[{'count':2,'duration':90},{'count':3,'duration':100},{'count':4,'duration':40}])
        await self.save({'scope':'group','platform':'aiocqhttp','bot_id':'A','group_id':'G','action':'save','patch':{}})
        self.assertEqual(self.p._effective(self.g)['global_rules'][0]['behavior']['mode'],'mute')

    async def test_discovery_uses_login_account_not_instance_name(self):
        client=types.SimpleNamespace(call_action=AsyncMock(return_value={'user_id':12345}))
        instance=types.SimpleNamespace(config={'id':'default','type':'aiocqhttp'},get_client=lambda:client)
        self.p.context=types.SimpleNamespace(platform_manager=types.SimpleNamespace(get_insts=lambda:[instance]))
        response=await self.p.discover_robots()
        self.assertEqual(response['robots'][0]['bot_id'],'12345')
        self.assertEqual(response['robots'][0]['name'],'default')
        await self.p.discover_robots()
        self.assertEqual(client.call_action.await_count,1)

    async def test_discovery_failure_does_not_guess_account(self):
        client=types.SimpleNamespace(call_action=AsyncMock(side_effect=RuntimeError('offline')))
        instance=types.SimpleNamespace(config={'id':'default','type':'aiocqhttp'},get_client=lambda:client)
        self.p.context=types.SimpleNamespace(platform_manager=types.SimpleNamespace(get_insts=lambda:[instance]))
        response=await self.p.discover_robots()
        self.assertEqual(response['robots'][0]['bot_id'],'')

    async def test_revision_conflict_does_not_overwrite(self):
        response=await self.save({'scope':'global','action':'get'})
        revision=response['revision']
        await self.save({'scope':'global','action':'save','patch':{'strip_spaces':True}})
        conflict=await self.save({'scope':'global','action':'save','revision':revision,'patch':{'strip_spaces':False}})
        self.assertEqual(conflict['status'],400)
        self.assertTrue(self.p.settings['strip_spaces'])
