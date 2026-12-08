import asyncio
import hashlib
import io
import json
import re
import sqlite3
import sys
import zipfile
from collections import OrderedDict, deque
from collections.abc import Mapping
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from time import monotonic, time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.api.util import get_astrbot_plugin_data_path
from astrbot.api.web import error_response, json_response, request, stream_response

from copy import deepcopy
from .scoped_settings import FIELDS, NESTED, scope_key, effective, merge, import_legacy, rule_key, group_overrides
from .mute_history import MuteHistory
from .settings_store import SettingsStore
from .word_filter import (
    RuleMatcher,
    add_global_rule,
    add_session_word,
    default_session_mute_policy,
    make_group_session_key,
    normalize_settings,
    normalize_text,
    remove_global_rule,
    remove_rule_by_id,
    remove_session_word,
    set_rule_behavior,
    update_rule,
)

PLUGIN_NAME = "astrbot_plugin_word_filter"
MATCHER_CACHE_MAX_SIZE = 128
MATCHER_CACHE_LOG_INTERVAL = 1000
COMMAND_BEHAVIOR_MODES = {
    "静默": "silent",
    "回复": "reply",
    "撤回": "recall",
    "禁言": "mute",
    "踢出": "kick",
    "撤回禁言踢出": "recall_mute_kick",
}
COMMAND_BEHAVIOR_LABELS = {value: key for key, value in COMMAND_BEHAVIOR_MODES.items()}
ONEBOT_ACTION_MODES = {"recall", "mute", "kick", "recall_mute_kick"}
ONEBOT_PLATFORM_NAME = "aiocqhttp"
COMMAND_USAGE = "可选参数：--行为 静默|回复|撤回|禁言|踢出|撤回禁言踢出 [--秒 秒数]"


@dataclass(frozen=True)
class CommandResult:
    reply: str
    succeeded: bool


def _format_rule_behavior(rule: dict) -> str:
    behavior = rule.get("behavior")
    if not behavior:
        return ""
    label = COMMAND_BEHAVIOR_LABELS[behavior["mode"]]
    duration = behavior.get("mute_duration")
    suffix = f"，{duration} 秒" if duration is not None else ""
    return f"（行为：{label}{suffix}）"


def _format_merged_session_rules(previous: dict, updated: dict) -> str:
    before = sum(len(rules) for rules in previous["session_rules"].values())
    after = sum(len(rules) for rules in updated["session_rules"].values())
    removed = before - after
    return f"已合并 {removed} 条重复的群会话规则，以全局规则行为为准。" if removed else ""


def _llm_rule_behavior(mode: str, mute_duration: int | None, reply: str | None) -> dict:
    if not isinstance(mode, str):
        raise ValueError("命中行为必须是字符串")
    mode = mode.strip()
    mode = COMMAND_BEHAVIOR_MODES.get(mode, mode.lower())
    if mode not in COMMAND_BEHAVIOR_LABELS:
        raise ValueError(f"不支持的行为，请选择：{'、'.join(COMMAND_BEHAVIOR_MODES)}")
    behavior: dict[str, str | int] = {"mode": mode}
    if mute_duration is not None:
        behavior["mute_duration"] = mute_duration
    if reply is not None:
        behavior["reply"] = reply
    return behavior


def _format_llm_rule_behavior(behavior: dict, settings: dict) -> str:
    text = _format_rule_behavior({"behavior": behavior})
    if behavior["mode"] in {"mute", "recall_mute_kick"} and "mute_duration" not in behavior:
        text += f"禁言时长沿用全局设置，当前为 {settings['behavior']['mute_duration']} 秒。"
    if behavior["mode"] == "reply" and "reply" not in behavior:
        text += "提示内容沿用全局设置。"
    return text


def _find_llm_rule(
    rules: list[dict], pattern: str, rule_type: str, case_sensitive: bool,
    normalize_enabled: bool = True, strip_spaces: bool = False, strip_symbols: bool = False,
) -> dict:
    if not isinstance(pattern, str):
        raise ValueError("原规则内容必须是字符串")
    normalized_pattern = pattern
    if rule_type == "simple":
        normalized_pattern = pattern.strip()
        if normalize_enabled:
            normalized_pattern = normalize_text(normalized_pattern, strip_spaces, strip_symbols)
        normalized_pattern = normalized_pattern.strip()
    key = (
        normalized_pattern
        if case_sensitive or rule_type == "regex"
        else normalized_pattern.casefold()
    )
    for rule in rules:
        rule_key = rule["pattern"]
        if rule_type == "simple":
            rule_key = rule_key.strip()
            if normalize_enabled:
                rule_key = normalize_text(rule_key, strip_spaces, strip_symbols).strip()
        if rule_type == "simple" and not case_sensitive:
            rule_key = rule_key.casefold()
        if rule["type"] == rule_type and rule_key == key:
            return rule
    raise ValueError("未找到指定的规则，请确认原内容和规则类型")


def _updated_llm_behavior(
    rule: dict, behavior: str | None, mute_duration: int | None, reply: str | None
) -> dict | None:
    if behavior is None:
        if mute_duration is not None or reply is not None:
            raise ValueError("请指定行为后再设置禁言时长或提示内容")
        return rule.get("behavior")
    return _llm_rule_behavior(behavior, mute_duration, reply)


def _parse_rule_command_options(value: str) -> tuple[str, dict | None]:
    marker = re.search(r"\s+--行为\s+", value)
    if marker is None:
        if "--行为" in value or "--秒" in value:
            raise ValueError(f"命令参数格式错误。{COMMAND_USAGE}")
        return value.strip(), None

    pattern = value[: marker.start()].rstrip()
    options = value[marker.end() :].strip()
    match = re.fullmatch(r"(\S+)(?:\s+--秒\s+(\S+))?", options)
    if not pattern or match is None:
        raise ValueError(f"命令参数格式错误。{COMMAND_USAGE}")
    mode = COMMAND_BEHAVIOR_MODES.get(match.group(1))
    if mode is None:
        raise ValueError(f"不支持的行为，请选择：{'、'.join(COMMAND_BEHAVIOR_MODES)}")

    behavior = {"mode": mode}
    duration_text = match.group(2)
    if duration_text is not None:
        if mode not in {"mute", "recall_mute_kick"}:
            raise ValueError("只有禁言或撤回禁言踢出行为可以设置秒数")
        try:
            behavior["mute_duration"] = int(duration_text)
        except ValueError as error:
            raise ValueError("禁言秒数必须是整数") from error
    return pattern, behavior


def _parse_regex_json(value: str, action: str) -> tuple[str, dict | None]:
    try:
        pattern, end = json.JSONDecoder().raw_decode(value[len("--json "):].lstrip())
    except json.JSONDecodeError as error:
        raise ValueError("--json 后必须是有效的 JSON 字符串") from error
    if not isinstance(pattern, str):
        raise ValueError("--json 后必须是有效的 JSON 字符串")
    remainder = value[len("--json "):].lstrip()[end:].strip()
    if not remainder:
        return pattern, None
    if action != "添加" or not remainder.startswith("--行为 "):
        raise ValueError(f"命令参数格式错误。{COMMAND_USAGE}")
    _, behavior = _parse_rule_command_options(f"pattern {remainder}")
    return pattern, behavior


class WordFilterPlugin(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        data_path = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        data_path.mkdir(parents=True, exist_ok=True)
        self.database_path = data_path / "scoped_word_filter.sqlite3"
        self._timed_out_patterns: set[str] = set()
        self._split_buffers = OrderedDict()
        self._reported_action_failures: set[tuple[str, str]] = set()
        self._reported_unsupported_actions: set[str] = set()
        self._seen_platforms: set[str] = set()
        self._settings_lock = asyncio.Lock()
        self._mute_locks = {}
        self._mute_history = None
        self._leave_cleanup_tasks = {}

        self.settings, imported = SettingsStore(self.database_path).initialize(data_path / "rules.json")
        self._whitelist_groups = frozenset(self.settings["whitelist_groups"])
        self._whitelist_users = frozenset(self.settings["whitelist_users"])
        self._last_prune_ts = None
        self._global_matcher = None
        if imported:
            logger.info("已将旧版 rules.json 导入 SQLite 数据库；后续以数据库为准")

        self._matcher_cache = OrderedDict()
        self._matcher_cache_accesses = 0
        self._matcher_cache_hits = 0
        self._matcher_cache_rebuilds = 0
        self._matcher_cache_evictions = 0
        context.register_web_api(f"/{PLUGIN_NAME}/robots", self.discover_robots, ["GET"], "List configured robots")
        context.register_web_api(f"/{PLUGIN_NAME}/scoped", self.scoped_config, ["POST"], "Read or save scoped settings")
        context.register_web_api(
            f"/{PLUGIN_NAME}/rules",
            self.get_rules,
            ["GET"],
            "Get word filter rules",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/rules/save",
            self.save_rules,
            ["POST"],
            "Save word filter rules",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/rules/behavior",
            self.save_rule_behavior,
            ["POST"],
            "Save a rule's behavior",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/rules/mute-policy",
            self.save_session_mute_policy,
            ["POST"],
            "Save a group mute policy",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/rules/add",
            self.add_rule,
            ["POST"],
            "Add a word filter rule",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/rules/update",
            self.update_rule,
            ["POST"],
            "Update a word filter rule",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/rules/delete",
            self.delete_rule,
            ["POST"],
            "Delete a word filter rule",
        )
        context.register_web_api(
            f"/{PLUGIN_NAME}/source",
            self.download_source,
            ["GET"],
            "Download plugin source code",
        )

    def _effective(self, session):
        root, cache = getattr(self, '_effective_cache', (None, {}))
        if root is not self.settings:
            self._effective_cache = (self.settings, {})
            cache = self._effective_cache[1]
        if session not in cache:
            if len(cache) >= 512:
                cache.pop(next(iter(cache)))
            cache[session] = effective(self.settings, session=session)
        return cache[session]

    def _whitelists(self, session, settings):
        root, cache = getattr(self, '_whitelist_cache', (None, {}))
        if root is not self.settings:
            self._whitelist_cache = (self.settings, {})
            cache = self._whitelist_cache[1]
        if session not in cache:
            if len(cache) >= 512:
                cache.pop(next(iter(cache)))
            cache[session] = (frozenset(settings['whitelist_groups']), frozenset(settings['whitelist_users']))
        return cache[session]

    def _event_settings(self, event):
        return self._effective(make_group_session_key(
            self._event_platform_name(event), str(event.message_obj.self_id), str(event.get_group_id())))

    async def discover_robots(self):
        if not hasattr(self, '_discovery_lock'):
            self._discovery_lock = asyncio.Lock()
        async with self._discovery_lock:
            cached = getattr(self, '_discovery_cache', None)
            if cached and monotonic() - cached[0] < 15:
                return json_response({'robots': cached[1]})
            manager = getattr(getattr(self, 'context', None), 'platform_manager', None)
            rows = []
            for instance in getattr(manager, 'get_insts', lambda: [])() or []:
                config = getattr(instance, 'config', {})
                if not isinstance(config, dict):
                    continue
                platform = config.get('type', '')
                name = str(config.get('id', '未命名'))
                row = {'name': name, 'platform': platform, 'bot_id': '', 'status': '账号未获取'}
                client = getattr(instance, 'get_client', lambda: None)()
                if platform == ONEBOT_PLATFORM_NAME and client is not None:
                    routing = getattr(client, '_wsr_api_clients', None)
                    ids = list(routing) if isinstance(routing, dict) and routing else [None]
                    for account in ids:
                        item = dict(row)
                        try:
                            params = {'self_id': account} if account is not None else {}
                            info = await asyncio.wait_for(client.call_action('get_login_info', **params), 3)
                            if isinstance(info, dict) and 'data' in info:
                                if info.get('retcode', 0) != 0 or info.get('status', 'ok') not in {'ok', 'success'}:
                                    raise ValueError('login query failed')
                                info = info['data']
                            if not isinstance(info, dict) or not info.get('user_id'):
                                raise ValueError('missing user_id')
                            item.update(bot_id=str(info['user_id']), status='已获取')
                        except Exception:
                            known = getattr(self, '_observed_bot_accounts', {}).get(id(client), set())
                            if account is not None and str(account) in known:
                                item.update(bot_id=str(account), status='消息已确认；连接状态未确认')
                            elif account is None and len(known) == 1:
                                item.update(bot_id=next(iter(known)), status='消息已确认；连接状态未确认')
                        rows.append(item)
                else:
                    rows.append(row)
            self._discovery_cache = (monotonic(), rows)
            return json_response({'robots': rows})

    async def scoped_config(self):
        payload = await request.json(default=None)
        try:
            if not isinstance(payload, dict):
                raise ValueError('配置请求必须是对象')
            if payload.get('action', 'get') not in {'get', 'save'}:
                raise ValueError('操作必须为 get 或 save')
            scope = payload.get('scope', 'global')
            if scope not in {'global', 'bot', 'group'}:
                raise ValueError('作用域无效')
            key = None
            if scope != 'global':
                key = scope_key(payload.get('platform'), payload.get('bot_id'),
                                payload.get('group_id') if scope == 'group' else None)
            async with self._settings_lock:
                revision = hashlib.sha256(json.dumps(self.settings, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                if payload.get('action', 'get') != 'get' and payload.get('revision', revision) != revision:
                    raise ValueError('配置已被其他操作修改，请重新加载后再保存')
                if payload.get('action', 'get') != 'get':
                    patch = payload.get('patch')
                    if not isinstance(patch, dict) or set(patch) - FIELDS:
                        raise ValueError('覆盖设置包含未知字段')
                    candidate = deepcopy(self.settings)
                    if scope == 'global':
                        candidate = merge(candidate, patch)
                    else:
                        container = 'bot_settings' if scope == 'bot' else 'group_settings'
                        if scope == 'group':
                            own = group_overrides(candidate, key)
                            patch = deepcopy(patch)
                            for field, legacy in (('global_rules', 'session_rules'),
                                                  ('mute_policy', 'session_mute_policies')):
                                if key in candidate[legacy] and field not in patch:
                                    patch[field] = own[field]
                            candidate['session_rules'].pop(key, None)
                            candidate['session_mute_policies'].pop(key, None)
                        if patch:
                            candidate[container][key] = patch
                        else:
                            candidate[container].pop(key, None)
                    candidate = await self._run_db(normalize_settings, candidate)
                    platform = payload.get('platform')
                    resolved = (effective(candidate) if scope == 'global' else
                                effective(candidate, bot=key) if scope == 'bot' else effective(candidate, session=key))
                    if scope != 'global' and platform != ONEBOT_PLATFORM_NAME:
                        if (resolved['behavior']['mode'] in ONEBOT_ACTION_MODES or resolved['mute_policy']['enabled'] or resolved['mute_policy']['leave_cleanup_enabled'] or any(r.get('behavior', {}).get('mode') in ONEBOT_ACTION_MODES for r in resolved['global_rules'])):
                            raise ValueError('禁言、踢出和退群清理仅支持 aiocqhttp')
                    await self._save_settings_async(candidate)
                resolved = (effective(self.settings) if scope == 'global' else
                            effective(self.settings, bot=key) if scope == 'bot' else effective(self.settings, session=key))
                own = ({k: self.settings[k] for k in FIELDS} if scope == 'global' else
                       group_overrides(self.settings, key) if scope == 'group' else
                       self.settings['bot_settings'].get(key, {}))
                sources = {field: '全局' for field in FIELDS}
                if scope != 'global':
                    botkey = scope_key(payload['platform'], payload['bot_id'])
                    for field in self.settings['bot_settings'].get(botkey, {}):
                        sources[field] = '机器人'
                if scope == 'group':
                    for field in own:
                        sources[field] = '当前群'
                field_sources = {}
                for field in NESTED:
                    field_sources[field] = {sub: '全局' for sub in resolved[field]}
                    if scope != 'global':
                        for sub in self.settings['bot_settings'].get(botkey, {}).get(field, {}):
                            field_sources[field][sub] = '机器人'
                    if scope == 'group':
                        for sub in own.get(field, {}):
                            field_sources[field][sub] = '当前群'
                layers = [('全局', self.settings)]
                if scope != 'global':
                    layers.append(('机器人', self.settings['bot_settings'].get(botkey, {})))
                if scope == 'group':
                    layers.append(('当前群', own))
                rule_sources, tier_sources = {}, {}
                for label, layer in layers:
                    for item in layer.get('global_rules', []):
                        rule_sources[rule_key(item, resolved)] = label
                    for item in layer.get('mute_policy', {}).get('tiers', []):
                        tier_sources[item['count']] = label
                return json_response({'revision': hashlib.sha256(json.dumps(self.settings, sort_keys=True, ensure_ascii=False).encode()).hexdigest(), 'settings': resolved, 'overrides': own, 'sources': sources,
                    'field_sources': field_sources,
                    'rule_sources': [rule_sources.get(rule_key(item, resolved), '当前群') for item in resolved['global_rules']],
                    'tier_sources': [tier_sources.get(item['count'], '当前群') for item in resolved['mute_policy']['tiers']]})
        except ValueError as error:
            return error_response(str(error), status_code=400)

    def _group_rule_edit(self, session, operation, *args):
        resolved = self._effective(session)
        local = group_overrides(self.settings, session).get('global_rules', [])
        if operation is update_rule:
            identifier, pattern, kind, behavior = args
            inherited = next((r for r in resolved['global_rules'] if r['id'] == identifier), None)
            own = next((r for r in local if r['id'] == identifier), None)
            if own is None:
                if inherited is None:
                    raise ValueError('未找到该规则')
                if rule_key(inherited, resolved) != rule_key({'type': kind, 'pattern': pattern}, resolved):
                    raise ValueError('不能通过改名排除上级规则；请新增规则，原上级规则仍会生效')
                local.append(deepcopy(inherited))
        temporary = normalize_settings({**resolved, 'global_rules': local})
        updated = operation(temporary, *args)
        candidate = deepcopy(self.settings)
        candidate['group_settings'].setdefault(session, {})['global_rules'] = updated['global_rules']
        candidate['session_rules'].pop(session, None)
        return normalize_settings(candidate)

    async def _run_db(self, function, *args):
        executor = getattr(self, "_db_executor", None)
        if executor is None:
            self._db_executor = executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="word-filter-db")
        future = asyncio.get_running_loop().run_in_executor(executor, partial(function, *args))
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            await future
            raise

    @asynccontextmanager
    async def _member_mute_lock(self, key, *, event_lock=False):
        name = "_event_locks" if event_lock else "_mute_locks"
        if not hasattr(self, name):
            setattr(self, name, {})
        locks = getattr(self, name)
        entry = locks.setdefault(key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                locks.pop(key, None)

    async def _match_message(self, matcher, text, normalized):
        if normalized is None:
            normalized = matcher.normalize_message(text)
        result = matcher.find_simple_match(text, normalized_message=normalized)
        if result.matched_rule is not None or not matcher._regex_rules:
            return result
        if not hasattr(self, "_regex_slots"):
            self._regex_slots = asyncio.Semaphore(2)
            self._regex_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="word-filter-regex")
        async with self._regex_slots:
            future = asyncio.get_running_loop().run_in_executor(
                self._regex_executor,
                partial(matcher.find_regex_match, text, normalized_message=normalized),
            )
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                await future
                raise

    def _read_settings(self) -> dict:
        return SettingsStore(self.database_path).load()

    def _write_settings(self, settings: dict) -> None:
        SettingsStore(self.database_path).save(settings)

    async def get_rules(self):
        return json_response({
            **self.settings,
            "supports_onebot_actions": self._supports_onebot_actions(),
        })

    @filter.on_astrbot_loaded()
    async def restore_leave_cleanup_tasks(self) -> None:
        try:
            if self._mute_history is None:
                await self._run_db(self._ensure_mute_history)
            pending = await self._run_db(self._mute_history.pending_leave_cleanups)
        except (OSError, sqlite3.Error) as error:
            logger.warning(f"恢复退群后禁言计数清理任务失败：{str(error)[:300]}")
            return
        for session, user_id, delete_after in pending:
            self._schedule_leave_cleanup(session, user_id, delete_after)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_onebot_group_member_decrease(self, event: AstrMessageEvent) -> None:
        if self._event_platform_name(event) != ONEBOT_PLATFORM_NAME:
            return
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if not isinstance(raw, Mapping):
            return
        if raw.get("post_type") != "notice" or raw.get("notice_type") not in {"group_decrease", "group_increase"}:
            return
        group_id = raw.get("group_id") or event.get_group_id()
        user_id = raw.get("user_id")
        if group_id is None or group_id == "" or user_id is None or user_id == "":
            logger.warning("收到 aiocqhttp 群成员减少事件，但缺少群号或成员 ID，无法安排禁言计数清理")
            return
        session = make_group_session_key(
            ONEBOT_PLATFORM_NAME,
            str(event.message_obj.self_id),
            str(group_id),
        )
        if not hasattr(self, '_notice_events'):
            self._notice_events = {}
        self._notice_events[session] = event
        if raw.get('notice_type') == 'group_increase':
            key = (session, str(user_id))
            async with self._member_mute_lock(key):
                if self._mute_history is None:
                    await self._run_db(self._ensure_mute_history)
                await self._run_db(self._mute_history.cancel_leave_cleanup, *key)
                task = getattr(self, '_leave_cleanup_tasks', {}).pop(key, None)
                if task is not None:
                    task.cancel()
            return
        policy = self._effective(session)["mute_policy"]
        if not policy or not policy["leave_cleanup_enabled"]:
            return
        member_id = str(user_id)
        key = (session, member_id)
        async with self._member_mute_lock(key):
            delete_after = time() + policy["leave_cleanup_hours"] * 3600
            try:
                if self._mute_history is None:
                    await self._run_db(self._ensure_mute_history)
                await self._run_db(
                    self._mute_history.schedule_leave_cleanup,
                    session,
                    member_id,
                    delete_after,
                )
            except (OSError, sqlite3.Error) as error:
                logger.warning(f"安排成员退群后的禁言计数清理失败：{str(error)[:300]}")
                return
            self._schedule_leave_cleanup(session, member_id, delete_after)

    @staticmethod
    def _event_platform_name(event: AstrMessageEvent) -> str:
        platform_name = event.get_platform_name()
        return platform_name if isinstance(platform_name, str) else str(platform_name)

    def _supports_onebot_actions(self, event: AstrMessageEvent | None = None) -> bool:
        if event is not None:
            return self._event_platform_name(event) == ONEBOT_PLATFORM_NAME

        context = getattr(self, "context", None)
        platform_manager = getattr(context, "platform_manager", None)
        get_insts = getattr(platform_manager, "get_insts", None)
        if callable(get_insts):
            instances = get_insts()
            if instances is not None:
                return any(
                    getattr(instance, "config", {}).get("type") == ONEBOT_PLATFORM_NAME
                    for instance in instances
                    if isinstance(getattr(instance, "config", None), dict)
                )
        return ONEBOT_PLATFORM_NAME in self._seen_platforms

    @staticmethod
    def _requires_onebot_actions(behavior: dict | None) -> bool:
        return isinstance(behavior, dict) and behavior.get("mode") in ONEBOT_ACTION_MODES

    @staticmethod
    def _action_signature(behavior: dict | None) -> tuple | None:
        if not WordFilterPlugin._requires_onebot_actions(behavior):
            return None
        mode = behavior["mode"]
        duration = behavior.get("mute_duration") if mode in {"mute", "recall_mute_kick"} else None
        return mode, duration

    @staticmethod
    def _validate_action_change(
        previous: dict | None, updated: dict | None, supports_actions: bool
    ) -> None:
        signature = WordFilterPlugin._action_signature(updated)
        if signature is not None and not supports_actions:
            if signature != WordFilterPlugin._action_signature(previous):
                raise ValueError("撤回、禁言和踢出仅支持 aiocqhttp 平台")

    @staticmethod
    def _find_rule_in_settings(settings: dict, rule_id: str) -> dict:
        for rule in settings["global_rules"]:
            if rule["id"] == rule_id:
                return rule
        for rules in settings["session_rules"].values():
            for rule in rules:
                if rule["id"] == rule_id:
                    return rule
        for group in settings['group_settings'].values():
            for rule in group.get('global_rules', []):
                if rule['id'] == rule_id:
                    return rule
        raise ValueError("未找到该屏蔽规则，可能已被删除，请刷新页面")

    def _scoped_rule_session(self, rule_id):
        if any(rule['id'] == rule_id for rule in self.settings['global_rules']):
            return None
        for session, rules in self.settings['session_rules'].items():
            if any(rule['id'] == rule_id for rule in rules):
                return session
        return next((session for session, group in self.settings['group_settings'].items()
                     if any(rule['id'] == rule_id for rule in group.get('global_rules', []))), None)

    async def _save_settings_async(self, settings: dict) -> None:
        # Caller owns _settings_lock. Preparation and persistence share the DB worker.
        sessions = self._publication_sessions()
        prepared = []
        def commit():
            decisions = self._prepare_publication(settings, sessions)
            self._write_settings(settings)
            prepared.append(decisions)
        try:
            await self._run_db(commit)
        except asyncio.CancelledError:
            if prepared:
                self._publish_settings(settings, prepared[0])
            raise
        self._publish_settings(settings, prepared[0])

    def _save_settings(self, settings: dict) -> None:
        self._write_settings(settings)
        self._publish_settings(settings)

    def _prepare_publication(self, settings, sessions):
        old = self.settings
        matcher_keys = ('global_rules', 'case_sensitive', 'use_ac_automaton',
                        'regex_timeout_ms', 'normalize_enabled', 'strip_spaces', 'strip_symbols')
        split_keys = ('global_rules', 'case_sensitive', 'normalize_enabled', 'strip_spaces', 'strip_symbols',
                      'split_guard_enabled', 'split_window_seconds', 'split_max_items')
        decisions = {}
        for session in sessions:
            try:
                before = effective(old, session=session)
                after = effective(settings, session=session)
            except ValueError:
                before = {**old, 'global_rules': old['global_rules'] + old['session_rules'].get(session, [])}
                after = {**settings, 'global_rules': settings['global_rules'] + settings['session_rules'].get(session, [])}
            decisions[session] = (
                any(before[k] != after[k] for k in matcher_keys),
                any(before[k] != after[k] for k in split_keys),
            )
        return decisions

    def _publication_sessions(self):
        return set(self._matcher_cache) | {key[0] for key in getattr(self, '_split_buffers', {})}

    def _publish_settings(self, settings: dict, decisions=None) -> None:
        old_settings = self.settings
        if decisions is None:
            decisions = self._prepare_publication(settings, self._publication_sessions())
        # Sessions first seen while persistence awaited cannot use the old cache/buffer.
        for session in list(self._matcher_cache):
            if decisions.get(session, (True, True))[0]:
                self._matcher_cache.pop(session, None)
        for key in list(getattr(self, '_split_buffers', {})):
            if decisions.get(key[0], (True, True))[1]:
                self._split_buffers.pop(key, None)
        if any(old_settings[k] != settings[k] for k in self._MATCH_KEYS):
            self._global_matcher = None
        self.settings = settings
        self._whitelist_groups = frozenset(settings['whitelist_groups'])
        self._whitelist_users = frozenset(settings['whitelist_users'])
        self._timed_out_patterns.clear()

    def _get_global_matcher(self) -> RuleMatcher:
        matcher = getattr(self, "_global_matcher", None)
        if matcher is None:
            matcher = RuleMatcher(self.settings, [])
            self._global_matcher = matcher
            self._matcher_cache_rebuilds += 1
        return matcher

    _MATCH_KEYS = ('global_rules', 'case_sensitive', 'normalize_enabled', 'strip_spaces', 'strip_symbols',
                   'use_ac_automaton', 'regex_timeout_ms')

    def _global_effective(self):
        root, value = getattr(self, '_global_effective_cache', (None, None))
        if root is not self.settings:
            value = effective(self.settings)
            self._global_effective_cache = (self.settings, value)
        return value

    def _get_matcher(self, session_key: str) -> RuleMatcher:
        if self.settings.get('bot_settings') or self.settings.get('group_settings'):
            matcher = self._matcher_cache.get(session_key)
            if matcher is not None:
                self._matcher_cache.move_to_end(session_key)
                return matcher
            resolved = self._effective(session_key)
            global_settings = self._global_effective()
            if all(resolved[k] == global_settings[k] for k in self._MATCH_KEYS):
                matcher = self._get_global_matcher()
            else:
                matcher = RuleMatcher(normalize_settings(resolved))
            self._matcher_cache[session_key] = matcher
            if len(self._matcher_cache) > MATCHER_CACHE_MAX_SIZE:
                self._matcher_cache.popitem(last=False)
            return matcher
        self._matcher_cache_accesses += 1
        session_rules = self.settings["session_rules"].get(session_key, [])
        if not session_rules:
            if getattr(self, "_global_matcher", None) is not None:
                self._matcher_cache_hits += 1
            matcher = self._get_global_matcher()
            self._log_matcher_cache_stats()
            return matcher
        matcher = self._matcher_cache.get(session_key)
        if matcher is not None:
            self._matcher_cache_hits += 1
            self._matcher_cache.move_to_end(session_key)
        else:
            matcher = RuleMatcher(
                self.settings,
                session_rules,
                compiled_regex_rules=self._get_global_matcher()._regex_rules,
            )
            self._matcher_cache[session_key] = matcher
            self._matcher_cache_rebuilds += 1
            if len(self._matcher_cache) > MATCHER_CACHE_MAX_SIZE:
                self._matcher_cache.popitem(last=False)
                self._matcher_cache_evictions += 1

        self._log_matcher_cache_stats()
        return matcher

    def _log_matcher_cache_stats(self) -> None:
        if self._matcher_cache_accesses % MATCHER_CACHE_LOG_INTERVAL == 0:
            hit_rate = self._matcher_cache_hits / self._matcher_cache_accesses
            logger.debug(
                f"匹配器缓存统计：访问 {self._matcher_cache_accesses} 次，"
                f"命中 {self._matcher_cache_hits} 次（{hit_rate:.1%}），"
                f"重建 {self._matcher_cache_rebuilds} 次，"
                f"容量淘汰 {self._matcher_cache_evictions} 次，"
                f"当前缓存 {len(self._matcher_cache)}/{MATCHER_CACHE_MAX_SIZE}。"
            )

    async def _update_session_mute_policy(self, session_key: str, changes: dict) -> dict:
        async with self._settings_lock:
            candidate = deepcopy(self.settings)
            policy = group_overrides(candidate, session_key).get('mute_policy', {})
            group = candidate['group_settings'].setdefault(session_key, {})
            group['mute_policy'] = {**policy, **changes}
            candidate['session_mute_policies'].pop(session_key, None)
            settings = normalize_settings(candidate)
            await self._save_settings_async(settings)
            return self._effective(session_key)['mute_policy']

    @filter.llm_tool(name="configure_group_mute_policy")
    async def llm_configure_group_mute_policy(
        self, event: AstrMessageEvent, action: str, changes_json: str = "{}"
    ) -> str:
        """View or configure the current group's mute ladder; only group owners, group admins or AstrBot admins may use it.

        Args:
            action(string): One of view, enable, disable, or update.
            changes_json(string): For update only, a JSON object with fields tiers (array of count/duration objects in seconds), kick_count, kick_days, leave_cleanup_enabled, leave_cleanup_hours, or enabled. Omitted fields are preserved.
        """
        group_id = event.get_group_id()
        if not group_id:
            return "当前会话不是群聊，无法管理禁言阶梯。"
        if not self._can_manage_session_rules(event):
            return "权限不足：只有群主、群管理员或 AstrBot 管理员可以管理本群禁言阶梯。"
        if not self._supports_onebot_actions(event):
            return "禁言计数与阶梯处罚仅支持 aiocqhttp 平台。"
        session_key = make_group_session_key(
            self._event_platform_name(event), str(event.message_obj.self_id), str(group_id)
        )
        if action == "view":
            policy = self._effective(session_key)["mute_policy"]
            return "本群禁言阶梯：" + json.dumps(policy, ensure_ascii=False)
        if action in {"enable", "disable"}:
            changes = {"enabled": action == "enable"}
        elif action == "update":
            try:
                changes = json.loads(changes_json)
            except (TypeError, ValueError):
                return "禁言阶梯修改内容必须是有效的 JSON 对象。"
            if not isinstance(changes, dict) or not changes:
                return "请提供非空的禁言阶梯 JSON 对象。"
        else:
            return "操作必须是 view、enable、disable 或 update。"
        try:
            policy = await self._update_session_mute_policy(session_key, changes)
        except ValueError as error:
            return str(error)
        return "已保存本群禁言阶梯：" + json.dumps(policy, ensure_ascii=False)

    @filter.llm_tool(name="add_session_blocked_word")
    async def llm_add_session_word(
        self, event: AstrMessageEvent, word: str, behavior: str = "silent",
        mute_duration: int | None = None, reply: str | None = None,
    ) -> str:
        """Add a simple blocked word to the current group as a group or AstrBot administrator.

        Args:
            word(string): The exact word or phrase to block in the current group.
            behavior(string): Optional action: silent (default), reply, recall, mute, kick, or recall_mute_kick (recall, mute and kick). Omit when no action was requested.
            mute_duration(number): Optional whole number of seconds from 1 to 2592000, only for mute or recall_mute_kick. Convert minutes or hours to seconds. Omit to use the global mute duration.
            reply(string): Optional rule-specific reply text, only for reply. Omit to use the configured global reply, which must not be empty.
        """
        group_id = event.get_group_id()
        if not group_id:
            return "当前会话不是群聊，无法添加群会话屏蔽词。"
        if not self._can_manage_session_rules(event):
            return "权限不足：只有群主、群管理员或 AstrBot 管理员可以管理本群屏蔽词。"

        session_key = make_group_session_key(
            event.get_platform_name(),
            str(event.message_obj.self_id),
            str(group_id),
        )
        try:
            rule_behavior = _llm_rule_behavior(behavior, mute_duration, reply)
            self._validate_action_change(None, rule_behavior, self._supports_onebot_actions(event))
            async with self._settings_lock:
                settings = self._group_rule_edit(session_key, add_global_rule, word, "simple", rule_behavior)
                await self._save_settings_async(settings)
                behavior_info = _format_llm_rule_behavior(rule_behavior, settings)
        except ValueError as error:
            return str(error)
        return f"已添加本群会话屏蔽词。{behavior_info}"

    @filter.llm_tool(name="add_global_blocked_word")
    async def llm_add_global_word(
        self, event: AstrMessageEvent, word: str, behavior: str = "silent",
        mute_duration: int | None = None, reply: str | None = None,
    ) -> str:
        """Add a simple blocked word globally; only AstrBot administrators may use it.

        Args:
            word(string): The exact word or phrase to block in every group.
            behavior(string): Optional action: silent (default), reply, recall, mute, kick, or recall_mute_kick (recall, mute and kick). Omit when no action was requested.
            mute_duration(number): Optional whole number of seconds from 1 to 2592000, only for mute or recall_mute_kick. Convert minutes or hours to seconds. Omit to use the global mute duration.
            reply(string): Optional rule-specific reply text, only for reply. Omit to use the configured global reply, which must not be empty.
        """
        if not event.is_admin():
            return "权限不足：只有 AstrBot 管理员可以添加全局屏蔽词。"

        try:
            rule_behavior = _llm_rule_behavior(behavior, mute_duration, reply)
            self._validate_action_change(None, rule_behavior, self._supports_onebot_actions(event))
            async with self._settings_lock:
                settings = add_global_rule(self.settings, word, "simple", rule_behavior)
                merge_info = _format_merged_session_rules(self.settings, settings)
                await self._save_settings_async(settings)
                behavior_info = _format_llm_rule_behavior(rule_behavior, settings)
        except ValueError as error:
            return str(error)
        return f"已添加全局屏蔽词。{behavior_info}{merge_info}"

    @filter.llm_tool(name="update_session_blocked_word")
    async def llm_update_session_word(
        self, event: AstrMessageEvent, old_word: str, new_word: str,
        behavior: str | None = None, mute_duration: int | None = None,
        reply: str | None = None,
    ) -> str:
        """Update a simple blocked word in the current group; only group owners, group admins, and AstrBot administrators may use it.

        Args:
            old_word(string): The exact existing word or phrase in the current group.
            new_word(string): The replacement word or phrase.
            behavior(string): Optional replacement action. Omit to preserve the existing action.
            mute_duration(number): Optional whole number of seconds from 1 to 2592000, only when behavior is mute or recall_mute_kick.
            reply(string): Optional rule-specific reply text, only when behavior is reply.
        """
        group_id = event.get_group_id()
        if not group_id:
            return "当前会话不是群聊，无法修改群会话屏蔽词。"
        if not self._can_manage_session_rules(event):
            return "权限不足：只有群主、群管理员或 AstrBot 管理员可以管理本群屏蔽词。"

        try:
            session_key = make_group_session_key(
                event.get_platform_name(),
                str(event.message_obj.self_id),
                str(group_id),
            )
            async with self._settings_lock:
                rules = self._effective(session_key)["global_rules"]
                rule = _find_llm_rule(
                    rules, old_word, "simple", self._effective(session_key)["case_sensitive"],
                    self._effective(session_key)["normalize_enabled"], self._effective(session_key)["strip_spaces"],
                    self._effective(session_key)["strip_symbols"],
                )
                updated_behavior = _updated_llm_behavior(
                    rule, behavior, mute_duration, reply
                )
                current_behavior = rule.get("behavior", self._effective(session_key)["behavior"])
                next_behavior = updated_behavior or self._effective(session_key)["behavior"]
                self._validate_action_change(
                    current_behavior, next_behavior, self._supports_onebot_actions(event)
                )
                settings = self._group_rule_edit(session_key, update_rule, rule["id"], new_word, "simple", updated_behavior)
                await self._save_settings_async(settings)
                updated_rule = next(
                    item
                    for item in settings["group_settings"][session_key]["global_rules"]
                    if item["id"] == rule["id"]
                )
                behavior_info = _format_rule_behavior(updated_rule)
        except ValueError as error:
            return str(error)
        return f"已修改本群会话屏蔽词。{behavior_info}"

    @filter.llm_tool(name="update_global_blocked_rule")
    async def llm_update_global_rule(
        self, event: AstrMessageEvent, old_pattern: str, new_pattern: str,
        rule_type: str = "simple", behavior: str | None = None,
        mute_duration: int | None = None, reply: str | None = None,
    ) -> str:
        """Update a global simple or regex rule; only AstrBot administrators may use it.

        Args:
            old_pattern(string): The exact existing global rule content.
            new_pattern(string): The replacement content.
            rule_type(string): Existing rule type, simple (default) or regex.
            behavior(string): Optional replacement action. Omit to preserve the existing action.
            mute_duration(number): Optional whole number of seconds from 1 to 2592000, only when behavior is mute or recall_mute_kick.
            reply(string): Optional rule-specific reply text, only when behavior is reply.
        """
        if not event.is_admin():
            return "权限不足：只有 AstrBot 管理员可以修改全局屏蔽规则。"
        if not isinstance(rule_type, str) or rule_type not in {"simple", "regex"}:
            return "全局规则类型必须是 simple 或 regex。"

        try:
            async with self._settings_lock:
                rule = _find_llm_rule(
                    self.settings["global_rules"], old_pattern, rule_type,
                    self.settings["case_sensitive"], self.settings["normalize_enabled"],
                    self.settings["strip_spaces"], self.settings["strip_symbols"],
                )
                updated_behavior = _updated_llm_behavior(
                    rule, behavior, mute_duration, reply
                )
                current_behavior = rule.get("behavior", self.settings["behavior"])
                next_behavior = updated_behavior or self.settings["behavior"]
                self._validate_action_change(
                    current_behavior, next_behavior, self._supports_onebot_actions(event)
                )
                settings = update_rule(
                    self.settings, rule["id"], new_pattern, rule_type,
                    updated_behavior,
                )
                merge_info = _format_merged_session_rules(self.settings, settings)
                await self._save_settings_async(settings)
                updated_rule = next(
                    item for item in settings["global_rules"] if item["id"] == rule["id"]
                )
                behavior_info = _format_rule_behavior(updated_rule)
        except ValueError as error:
            return str(error)
        return f"已修改全局屏蔽规则。{behavior_info}{merge_info}"

    async def _call_group_action(self, event, action: str, **params) -> None:
        bot = getattr(event, "bot", None)
        call_action = getattr(bot, "call_action", None)
        if not callable(call_action):
            call_action = getattr(getattr(bot, "api", None), "call_action", None)
        if not callable(call_action):
            raise RuntimeError("当前平台适配器未提供 OneBot action 接口")

        result = await call_action(action, **params)
        if isinstance(result, dict):
            status = result.get("status")
            retcode = result.get("retcode")
            if status is not None and status not in {"ok", "success"}:
                raise RuntimeError(str(result.get("message", status)))
            if retcode is not None:
                try:
                    retcode = int(retcode)
                except (TypeError, ValueError) as error:
                    raise RuntimeError("平台接口返回了无效状态") from error
                if retcode != 0:
                    raise RuntimeError(str(result.get("message", f"retcode={retcode}")))

    def _clear_split_buffer(self, session_key: str, sender_id: object) -> None:
        buffers = getattr(self, "_split_buffers", None)
        if buffers is not None and sender_id is not None:
            buffers.pop((session_key, str(sender_id)), None)

    def _prune_split_buffers(self, now: float, window_seconds: float) -> None:
        last_prune_ts = getattr(self, "_last_prune_ts", None)
        prune_interval = min(1.0, window_seconds / 2)
        if last_prune_ts is not None and now - last_prune_ts < prune_interval:
            return
        self._last_prune_ts = now
        buffers = getattr(self, "_split_buffers", None)
        if buffers is None:
            self._split_buffers = buffers = OrderedDict()
        active = {
            (make_group_session_key(*key[:3]), key[3])
            for key in getattr(self, '_event_locks', {})
        }
        for key in list(islice(buffers, 64)):
            entries = buffers.pop(key)
            if key in active:
                buffers[key] = entries
                continue
            while entries and now > entries[0].get("expires_at", entries[0]["timestamp"] + window_seconds):
                entries.popleft()
            if entries:
                buffers[key] = entries

    async def _execute_split_match_actions(
        self, event, rule: dict, entries: list[dict]
    ) -> None:
        behavior = rule.get("behavior", {})
        mode = behavior.get("mode", self._event_settings(event)["behavior"]["mode"])
        mute_duration = behavior.get(
            "mute_duration", self._event_settings(event)["behavior"]["mute_duration"]
        )
        if mode not in ONEBOT_ACTION_MODES:
            return

        platform_name = str(event.get_platform_name())
        if not self._supports_onebot_actions(event):
            if platform_name not in self._reported_unsupported_actions:
                logger.warning(
                    f"平台 {platform_name} 不支持撤回、禁言或踢出操作，已跳过对应屏蔽行为"
                )
                self._reported_unsupported_actions.add(platform_name)
            return

        if mode in {"recall", "recall_mute_kick"}:
            failure_key = (platform_name, "split_delete_msg")
            had_failure = False
            for entry in entries:
                message_id = entry["message_id"]
                if message_id is None or message_id == "":
                    continue
                try:
                    await self._call_group_action(event, "delete_msg", message_id=message_id)
                except Exception as error:
                    had_failure = True
                    if failure_key not in self._reported_action_failures:
                        self._reported_action_failures.add(failure_key)
                        logger.warning(
                            f"拆条命中后撤回消息失败（{platform_name}）：{str(error)[:300]}"
                        )
            if not had_failure:
                self._reported_action_failures.discard(failure_key)

        if mode == "mute":
            await self._execute_behavior_actions(event, "mute", mute_duration)
        elif mode == "kick":
            await self._execute_behavior_actions(event, "kick", mute_duration)
        elif mode == "recall_mute_kick":
            await self._execute_behavior_actions(event, mode, mute_duration, skip_recall=True)

    async def _execute_behavior_actions(
        self, event, mode: str, mute_duration: int | None = None, *, skip_recall: bool = False
    ) -> None:
        if mode in ONEBOT_ACTION_MODES and not self._supports_onebot_actions(event):
            raise ValueError("撤回、禁言和踢出仅支持 aiocqhttp 平台")
        group_id = event.get_group_id()
        user_id = event.get_sender_id()
        message_id = getattr(event.message_obj, "message_id", None)
        if mute_duration is None:
            mute_duration = self._event_settings(event)["behavior"]["mute_duration"]
        actions = {
            "recall": [("撤回", "delete_msg", {"message_id": message_id})],
            "mute": [
                (
                    "禁言",
                    "set_group_ban",
                    {
                        "group_id": group_id,
                        "user_id": user_id,
                        "duration": mute_duration,
                    },
                )
            ],
            "kick": [
                ("踢出", "set_group_kick", {"group_id": group_id, "user_id": user_id})
            ],
            "recall_mute_kick": [
                ("撤回", "delete_msg", {"message_id": message_id}),
                (
                    "禁言",
                    "set_group_ban",
                    {
                        "group_id": group_id,
                        "user_id": user_id,
                        "duration": mute_duration,
                    },
                ),
                (
                    "踢出",
                    "set_group_kick",
                    {"group_id": group_id, "user_id": user_id},
                ),
            ],
        }.get(mode, [])

        platform_name = str(event.get_platform_name())
        for label, action, params in actions:
            if skip_recall and action == "delete_msg":
                continue
            failure_key = (platform_name, action)
            try:
                if any(value is None or value == "" for value in params.values()):
                    raise RuntimeError("缺少执行操作所需的群、用户或消息标识")
                if action == "set_group_ban":
                    await self._execute_counted_mute(event, params, mode == "recall_mute_kick")
                elif action == "set_group_kick" and mode == "recall_mute_kick":
                    session = make_group_session_key(
                        platform_name,
                        str(event.message_obj.self_id),
                        str(params["group_id"]),
                    )
                    user_id = str(params["user_id"])
                    async with self._member_mute_lock((session, user_id)):
                        await self._call_group_action(event, action, **params)
                        try:
                            if self._mute_history is None:
                                await self._run_db(self._ensure_mute_history)
                            await self._run_db(self._mute_history.clear, session, user_id)
                        except (OSError, sqlite3.Error) as error:
                            clear_failure_key = (platform_name, "clear_mute_history")
                            if clear_failure_key not in self._reported_action_failures:
                                self._reported_action_failures.add(clear_failure_key)
                                logger.warning(
                                    f"撤回禁言踢出成功，但清空累计次数失败（{platform_name}）：{str(error)[:300]}"
                                )
                        else:
                            self._reported_action_failures.discard(
                                (platform_name, "clear_mute_history")
                            )
                else:
                    await self._call_group_action(event, action, **params)
            except Exception as error:
                if failure_key not in self._reported_action_failures:
                    self._reported_action_failures.add(failure_key)
                    logger.warning(
                        f"屏蔽命中后执行{label}失败（{platform_name}）：{str(error)[:300]}"
                    )
            else:
                self._reported_action_failures.discard(failure_key)

    def _ensure_mute_history(self):
        if self._mute_history is None:
            self._mute_history = MuteHistory(self.database_path)

    def _schedule_leave_cleanup(self, session: str, user_id: str, delete_after: float) -> None:
        tasks = getattr(self, "_leave_cleanup_tasks", None)
        if tasks is None:
            self._leave_cleanup_tasks = tasks = {}
        key = (session, user_id)
        current = tasks.get(key)
        if current is not None and not current.done():
            current.cancel()
        tasks[key] = asyncio.create_task(
            self._run_leave_cleanup(session, user_id, delete_after)
        )

    async def _fetch_cleanup_members(self, session):
        if not hasattr(self, '_cleanup_query_slots'):
            self._cleanup_query_slots = asyncio.Semaphore(2)
        async with self._cleanup_query_slots:
            # Let simultaneously due member tasks join the same request.
            await asyncio.sleep(0)
            event = getattr(self, '_notice_events', {}).get(session)
            bot = getattr(event, 'bot', None)
            if bot is None:
                _, bot_id, _ = json.loads(session)
                manager = getattr(getattr(self, 'context', None), 'platform_manager', None)
                for instance in getattr(manager, 'get_insts', lambda: [])() or []:
                    client = getattr(instance, 'get_client', lambda: None)()
                    if str(getattr(client, 'self_id', '')) == bot_id:
                        bot = client
                        break
            call = getattr(bot, 'call_action', None) or getattr(getattr(bot, 'api', None), 'call_action', None)
            if not callable(call):
                raise RuntimeError('无法查询群成员，暂不清理')
            response = await asyncio.wait_for(call('get_group_member_list', group_id=json.loads(session)[2]), timeout=15)
            if isinstance(response, dict):
                if response.get('status', 'ok') not in {'ok', 'success'} or response.get('retcode', 0) != 0:
                    raise RuntimeError('查询群成员失败，暂不清理')
                response = response.get('data')
            if not isinstance(response, list) or any(not isinstance(member, dict) or 'user_id' not in member for member in response):
                raise RuntimeError('群成员响应无效，暂不清理')
            return response

    async def _cleanup_members(self, session):
        if not hasattr(self, '_cleanup_queries'):
            self._cleanup_queries = {}
        task = self._cleanup_queries.get(session)
        if task is None:
            task = asyncio.create_task(self._fetch_cleanup_members(session))
            self._cleanup_queries[session] = task
            def finished(done):
                if self._cleanup_queries.get(session) is done:
                    self._cleanup_queries.pop(session, None)
                if not done.cancelled():
                    done.exception()  # retrieve errors even if all waiters cancelled
            task.add_done_callback(finished)
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self._cleanup_queries.get(session) is task:
                self._cleanup_queries.pop(session, None)

    async def _run_leave_cleanup(self, session: str, user_id: str, delete_after: float) -> None:
        key = (session, user_id)
        retry_delay = 60
        try:
            while True:
                await asyncio.sleep(max(0, delete_after - time()))
                try:
                    async with self._member_mute_lock(key):
                        if self._mute_history is None:
                            await self._run_db(self._ensure_mute_history)
                        policy = self._effective(session)['mute_policy']
                        if not policy['leave_cleanup_enabled']:
                            await self._run_db(self._mute_history.cancel_leave_cleanup, session, user_id)
                            return
                        response = await self._cleanup_members(session)
                        if not self._effective(session)['mute_policy']['leave_cleanup_enabled']:
                            await self._run_db(self._mute_history.cancel_leave_cleanup, session, user_id)
                            return
                        if any(str(member['user_id']) == user_id for member in response):
                            await self._run_db(self._mute_history.cancel_leave_cleanup, session, user_id)
                            return
                        await self._run_db(
                            self._mute_history.cleanup_member_if_due,
                            session,
                            user_id,
                            time(),
                        )
                    return
                except Exception as error:
                    if not hasattr(self, '_cleanup_warning_times'):
                        self._cleanup_warning_times = {}
                    now = monotonic()
                    if now - self._cleanup_warning_times.get(session, float('-inf')) >= retry_delay:
                        self._cleanup_warning_times[session] = now
                        logger.warning(f"清理退群成员禁言计数失败，将在 {retry_delay} 秒后重试：{str(error)[:300]}")
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(900, retry_delay * 2)
        except asyncio.CancelledError:
            raise
        finally:
            tasks = getattr(self, "_leave_cleanup_tasks", {})
            if tasks.get(key) is asyncio.current_task():
                tasks.pop(key, None)

    async def _execute_counted_mute(self, event, params: dict, already_kicking: bool) -> None:
        session = make_group_session_key(
            str(event.get_platform_name()), str(event.message_obj.self_id), str(params["group_id"])
        )
        user_id = str(params["user_id"])
        async with self._member_mute_lock((session, user_id)):
            policy = self._effective(session)["mute_policy"]
            if not policy or not policy["enabled"]:
                await self._call_group_action(event, "set_group_ban", **params)
                return
            if self._mute_history is None:
                await self._run_db(self._ensure_mute_history)
            session = make_group_session_key(
                str(event.get_platform_name()), str(event.message_obj.self_id), str(params["group_id"])
            )
            user_id = str(params["user_id"])
            next_count = await self._run_db(self._mute_history.count, session, user_id) + 1
            for tier in policy["tiers"]:
                if tier["count"] > next_count:
                    break
                params["duration"] = tier["duration"]
            await self._call_group_action(event, "set_group_ban", **params)
            now = time()
            try:
                await self._run_db(self._mute_history.record, session, user_id, now)
            except (OSError, sqlite3.Error) as error:
                raise RuntimeError(f"禁言已成功，但计数保存失败：{error}") from error
            if policy["kick_count"] and not already_kicking:
                count = next_count
                if policy["kick_days"]:
                    count = await self._run_db(self._mute_history.count, session, user_id, now - policy["kick_days"] * 86400)
                if count >= policy["kick_count"]:
                    failure_key = (str(event.get_platform_name()), "set_group_kick")
                    try:
                        await self._call_group_action(
                            event, "set_group_kick", group_id=params["group_id"], user_id=params["user_id"]
                        )
                    except Exception as error:
                        if failure_key not in self._reported_action_failures:
                            self._reported_action_failures.add(failure_key)
                            logger.warning(f"屏蔽命中后执行踢出失败（{failure_key[0]}）：{str(error)[:300]}")
                    else:
                        self._reported_action_failures.discard(failure_key)
                        try:
                            await self._run_db(self._mute_history.clear, session, user_id)
                        except (OSError, sqlite3.Error) as error:
                            raise RuntimeError(f"踢出已成功，但累计次数清空失败：{error}") from error

    @staticmethod
    def _can_manage_session_rules(event: AstrMessageEvent) -> bool:
        if event.is_admin():
            return True
        raw_message = getattr(event.message_obj, "raw_message", None)
        if isinstance(raw_message, Mapping):
            sender = raw_message.get("sender")
        else:
            sender = getattr(raw_message, "sender", None)
        if isinstance(sender, Mapping):
            role = sender.get("role")
        else:
            role = getattr(sender, "role", None)
        return isinstance(role, str) and role in {"owner", "admin"}

    async def _process_group_command(
        self, event: AstrMessageEvent, text: str, session_key: str
    ) -> CommandResult | None:
        parts = text.strip().split(maxsplit=2)
        if not parts:
            return None

        command = parts[0]
        if not command.startswith("/") and getattr(event, "is_at_or_wake_command", False):
            command = "/" + command
        if command == "/禁言阶梯":
            if not self._can_manage_session_rules(event):
                return CommandResult("权限不足：只有群主、群管理员或 AstrBot 管理员可以管理本群禁言阶梯。", False)
            if not self._supports_onebot_actions(event):
                return CommandResult("禁言计数与阶梯处罚仅支持 aiocqhttp 平台。", False)
            usage = "用法：/禁言阶梯 查看|开启|关闭；/禁言阶梯 修改 <JSON对象>"
            if len(parts) < 2:
                return CommandResult(usage, False)
            action = parts[1]
            if action == "查看" and len(parts) == 2:
                policy = self._effective(session_key)["mute_policy"]
                return CommandResult("本群禁言阶梯：" + json.dumps(policy, ensure_ascii=False), True)
            if action in {"开启", "关闭"} and len(parts) == 2:
                changes = {"enabled": action == "开启"}
            elif action == "修改" and len(parts) == 3:
                try:
                    changes = json.loads(parts[2])
                except json.JSONDecodeError:
                    return CommandResult("禁言阶梯修改内容必须是有效的 JSON 对象。", False)
                if not isinstance(changes, dict) or not changes:
                    return CommandResult("请提供非空的禁言阶梯 JSON 对象。", False)
            else:
                return CommandResult(usage, False)
            try:
                policy = await self._update_session_mute_policy(session_key, changes)
            except ValueError as error:
                return CommandResult(str(error), False)
            return CommandResult("已保存本群禁言阶梯：" + json.dumps(policy, ensure_ascii=False), True)
        if command == "/屏蔽词":
            if len(parts) < 2:
                return CommandResult(f"用法：/屏蔽词 添加 <词语>、/屏蔽词 删除 <词语>、/屏蔽词 列表；添加可带 {COMMAND_USAGE}", False)
            action = parts[1]
            if action == "列表":
                if len(parts) > 2:
                    return CommandResult("用法：/屏蔽词 列表", False)
                words = [
                    rule["pattern"] + _format_rule_behavior(rule)
                    for rule in self._effective(session_key)["global_rules"] if rule["type"] == "simple"
                ]
                return CommandResult("本群会话屏蔽词：" + ("、".join(words) if words else "暂无"), True)
            if action not in {"添加", "删除"}:
                return CommandResult(f"用法：/屏蔽词 添加 <词语>、/屏蔽词 删除 <词语>、/屏蔽词 列表；添加可带 {COMMAND_USAGE}", False)
            if not self._can_manage_session_rules(event):
                return CommandResult("权限不足：只有群主、群管理员或 AstrBot 管理员可以管理本群屏蔽词。", False)
            if len(parts) < 3 or not parts[2].strip():
                return CommandResult(f"请提供要{action}的词语。", False)
            try:
                pattern, rule_behavior = (
                    _parse_rule_command_options(parts[2])
                    if action == "添加"
                    else (parts[2].strip(), None)
                )
                if action == "添加":
                    self._validate_action_change(
                        None, rule_behavior, self._supports_onebot_actions(event)
                    )
                async with self._settings_lock:
                    settings = (
                        self._group_rule_edit(session_key, add_global_rule, pattern, "simple", rule_behavior)
                        if action == "添加"
                        else self._group_rule_edit(session_key, remove_global_rule, pattern, "simple")
                    )
                    await self._save_settings_async(settings)
            except ValueError as error:
                return CommandResult(str(error), False)
            behavior_info = (
                _format_rule_behavior({"behavior": rule_behavior})
                if action == "添加"
                else ""
            )
            return CommandResult(f"已{action}本群会话屏蔽词。{behavior_info}", True)

        if command not in {"/全局屏蔽词", "/全局正则"}:
            return None
        if len(parts) < 2:
            return CommandResult("用法：/全局屏蔽词 添加|删除 <词语>；/全局正则 添加|删除 <表达式>", False)
        if not event.is_admin():
            return CommandResult("只有 AstrBot 管理员可以管理全局屏蔽规则。", False)

        action = parts[1]
        rule_type = "regex" if command == "/全局正则" else "simple"
        if action == "列表":
            if len(parts) > 2:
                return CommandResult(f"用法：{command} 列表", False)
            rules = [
                f"{'正则' if rule['type'] == 'regex' else '简单'}："
                f"{rule['pattern']}{_format_rule_behavior(rule)}"
                for rule in self.settings["global_rules"]
            ]
            return CommandResult("全局屏蔽规则：" + ("；".join(rules) if rules else "暂无"), True)
        if action not in {"添加", "删除"}:
            return CommandResult(f"用法：/全局屏蔽词 添加|删除 <词语>；/全局正则 添加|删除 <表达式>；添加可带 {COMMAND_USAGE}", False)
        if len(parts) < 3 or not parts[2].strip():
            return CommandResult(f"请提供要{action}的规则内容。", False)
        try:
            if rule_type == "regex" and parts[2].startswith("--json "):
                pattern, rule_behavior = _parse_regex_json(parts[2], action)
            else:
                pattern, rule_behavior = (
                    _parse_rule_command_options(parts[2])
                    if action == "添加"
                    else (parts[2].strip(), None)
                )
            if action == "添加":
                self._validate_action_change(
                    None, rule_behavior, self._supports_onebot_actions(event)
                )
            async with self._settings_lock:
                settings = (
                    add_global_rule(self.settings, pattern, rule_type, rule_behavior)
                    if action == "添加"
                    else remove_global_rule(self.settings, pattern, rule_type)
                )
                merge_info = (
                    _format_merged_session_rules(self.settings, settings)
                    if action == "添加" else ""
                )
                await self._save_settings_async(settings)
        except ValueError as error:
            return CommandResult(str(error), False)
        behavior_info = (
            _format_rule_behavior({"behavior": rule_behavior})
            if action == "添加"
            else ""
        )
        return CommandResult(f"已{action}全局屏蔽规则。{behavior_info}{merge_info}", True)

    @staticmethod
    def _build_source_archive(plugin_root: Path) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in plugin_root.rglob("*"):
                relative_path = path.relative_to(plugin_root)
                if not path.is_file() or any(
                    part in {".git", ".vs", "__pycache__"}
                    for part in relative_path.parts
                ):
                    continue
                archive.write(path, Path(PLUGIN_NAME) / relative_path)
        return buffer.getvalue()

    async def download_source(self):
        archive = await asyncio.to_thread(
            self._build_source_archive, Path(__file__).resolve().parent
        )
        return stream_response(
            iter([archive]),
            content_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{PLUGIN_NAME}-source.zip"'},
        )

    async def save_session_mute_policy(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict) or not isinstance(payload.get("policy"), dict):
            return error_response("请提供群会话和禁言阶梯配置", status_code=400)
        platform = payload.get("platform")
        bot_id = payload.get("bot_id")
        group_id = payload.get("group_id")
        if platform != ONEBOT_PLATFORM_NAME or not self._supports_onebot_actions():
            return error_response("禁言计数与阶梯处罚仅支持 aiocqhttp 平台", status_code=400)
        if not all(isinstance(value, str) and value.strip() for value in (bot_id, group_id)):
            return error_response("请填写机器人 ID 和群号", status_code=400)
        session_key = make_group_session_key(platform, bot_id.strip(), group_id.strip())
        try:
            await self._update_session_mute_policy(session_key, payload["policy"])
        except ValueError as error:
            return error_response(str(error), status_code=400)
        return json_response({"saved": True, "settings": self.settings})

    async def save_rule_behavior(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict) or "behavior" not in payload:
            return error_response("请提供规则 ID 和行为配置", status_code=400)
        try:
            async with self._settings_lock:
                rule_id = payload.get("id")
                current_rule = self._find_rule_in_settings(self.settings, rule_id)
                session = self._scoped_rule_session(rule_id)
                settings = (self._group_rule_edit(session, set_rule_behavior, rule_id, payload["behavior"])
                            if session is not None else set_rule_behavior(self.settings, rule_id, payload["behavior"]))
                updated_rule = self._find_rule_in_settings(settings, rule_id)
                self._validate_action_change(
                    current_rule.get("behavior", self.settings["behavior"]),
                    updated_rule.get("behavior", settings["behavior"]),
                    self._supports_onebot_actions(),
                )
                await self._save_settings_async(settings)
        except ValueError as error:
            return error_response(str(error), status_code=400)
        return json_response({"saved": True})

    async def add_rule(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            return error_response("规则内容必须是 JSON 对象", status_code=400)
        try:
            scope = payload.get("scope")
            rule_type = payload.get("type")
            pattern = payload.get("pattern")
            behavior = payload.get("behavior", {"mode": "silent"})
            if scope == "session":
                if rule_type != "simple":
                    raise ValueError("群会话规则只支持简单屏蔽词")
                identifiers = [payload.get(key) for key in ("platform", "bot_id", "group_id")]
                if not all(isinstance(value, str) and value.strip() for value in identifiers):
                    raise ValueError("请填写平台名、机器人 ID 和群号")
                session_key = make_group_session_key(*(value.strip() for value in identifiers))
            elif scope != "global":
                raise ValueError("规则作用域无效")

            async with self._settings_lock:
                if scope == "global":
                    settings = add_global_rule(self.settings, pattern, rule_type, behavior)
                    added_rule = settings["global_rules"][-1]
                    merge_info = _format_merged_session_rules(self.settings, settings)
                else:
                    # The legacy API rejects duplicates, including inherited rules, using
                    # the group's effective normalization settings.
                    add_session_word(self._effective(session_key), session_key, pattern, behavior)
                    settings = self._group_rule_edit(session_key, add_global_rule, pattern, rule_type, behavior)
                    added_rule = settings['group_settings'][session_key]['global_rules'][-1]
                    merge_info = ""
                if behavior is None:
                    if scope == 'session':
                        added_rule.pop('behavior', None)
                        settings = normalize_settings(settings)
                    else:
                        settings = set_rule_behavior(settings, added_rule["id"], None)
                    added_rule = self._find_rule_in_settings(settings, added_rule["id"])
                self._validate_action_change(
                    None,
                    added_rule.get("behavior"),
                    self._supports_onebot_actions(),
                )
                await self._save_settings_async(settings)
        except ValueError as error:
            return error_response(str(error), status_code=400)
        return json_response({
            "saved": True, "settings": settings,
            "rule_id": added_rule["id"], "merge_info": merge_info,
        })

    async def update_rule(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict) or "behavior" not in payload:
            return error_response("请提供规则 ID、类型、内容和行为配置", status_code=400)
        try:
            async with self._settings_lock:
                rule_id = payload.get("id")
                current_rule = self._find_rule_in_settings(self.settings, rule_id)
                session = self._scoped_rule_session(rule_id)
                args = (rule_id, payload.get("pattern"), payload.get("type"), payload["behavior"])
                if session is not None and payload.get('type') != 'simple':
                    raise ValueError('群会话规则只支持简单屏蔽词')
                settings = (self._group_rule_edit(session, update_rule, *args)
                            if session is not None else update_rule(self.settings, *args))
                updated_rule = self._find_rule_in_settings(settings, rule_id)
                if session is not None:
                    resolved = self._effective(session)
                    updated_key = rule_key(updated_rule, resolved)
                    if any(rule['id'] != rule_id and rule_key(rule, resolved) == updated_key
                           for rule in resolved['global_rules']):
                        raise ValueError('该规则归一化后与已有规则重复')
                self._validate_action_change(
                    current_rule.get("behavior", self.settings["behavior"]),
                    updated_rule.get("behavior", settings["behavior"]),
                    self._supports_onebot_actions(),
                )
                merge_info = _format_merged_session_rules(self.settings, settings)
                await self._save_settings_async(settings)
        except ValueError as error:
            return error_response(str(error), status_code=400)
        return json_response({"saved": True, "settings": settings, "merge_info": merge_info})

    async def delete_rule(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            return error_response("请提供规则 ID", status_code=400)
        try:
            async with self._settings_lock:
                rule_id = payload.get('id')
                session = self._scoped_rule_session(rule_id)
                settings = (self._group_rule_edit(session, remove_rule_by_id, rule_id)
                            if session is not None else remove_rule_by_id(self.settings, rule_id))
                await self._save_settings_async(settings)
        except ValueError as error:
            return error_response(str(error), status_code=400)
        return json_response({"saved": True, "settings": settings})

    async def save_rules(self):
        payload = await request.json(default=None)
        if not isinstance(payload, dict):
            return error_response("设置内容必须是 JSON 对象", status_code=400)
        try:
            async with self._settings_lock:
                settings = normalize_settings(
                    {
                        **self.settings,
                        "case_sensitive": payload.get(
                            "case_sensitive", self.settings["case_sensitive"]
                        ),
                        "use_ac_automaton": payload.get(
                            "use_ac_automaton", self.settings["use_ac_automaton"]
                        ),
                        "regex_timeout_ms": payload.get(
                            "regex_timeout_ms", self.settings["regex_timeout_ms"]
                        ),
                        "normalize_enabled": payload.get(
                            "normalize_enabled", self.settings["normalize_enabled"]
                        ),
                        "strip_spaces": payload.get(
                            "strip_spaces", self.settings["strip_spaces"]
                        ),
                        "strip_symbols": payload.get(
                            "strip_symbols", self.settings["strip_symbols"]
                        ),
                        "split_guard_enabled": payload.get(
                            "split_guard_enabled", self.settings["split_guard_enabled"]
                        ),
                        "split_window_seconds": payload.get(
                            "split_window_seconds", self.settings["split_window_seconds"]
                        ),
                        "split_max_items": payload.get(
                            "split_max_items", self.settings["split_max_items"]
                        ),
                        "whitelist_groups": payload.get(
                            "whitelist_groups", self.settings["whitelist_groups"]
                        ),
                        "whitelist_users": payload.get(
                            "whitelist_users", self.settings["whitelist_users"]
                        ),
                        "behavior": payload.get(
                            "behavior", self.settings["behavior"]
                        ),
                    },
                )
                supports_onebot = self._supports_onebot_actions()
                self._validate_action_change(
                    self.settings["behavior"], settings["behavior"],
                    supports_onebot,
                )
                if "mute_policy" in payload or "session_mute_policies" in payload:
                    raise ValueError("禁言阶梯请通过群禁言策略接口按群设置")
                await self._save_settings_async(settings)
        except ValueError as error:
            return error_response(str(error), status_code=400)

        return json_response({"saved": True, "settings": settings})

    @filter.event_message_type(filter.EventMessageType.ALL, priority=sys.maxsize)
    async def filter_blocked_words(self, event: AstrMessageEvent):
        arrival_time = monotonic()
        # Worker awaits must not reorder fragments from the same sender.
        sender = getattr(event, "get_sender_id", lambda: None)()
        key = (str(event.get_platform_name()), str(event.message_obj.self_id),
               str(event.get_group_id()), str(sender))
        async with self._member_mute_lock(key, event_lock=True):
            async for result in self._filter_blocked_words(event, arrival_time):
                yield result

    async def _filter_blocked_words(self, event: AstrMessageEvent, arrival_time: float):
        platform_name = self._event_platform_name(event)
        if not hasattr(self, '_observed_bot_accounts'):
            self._observed_bot_accounts = {}
        if getattr(event, 'bot', None) is not None:
            self._observed_bot_accounts.setdefault(id(event.bot), set()).add(str(event.message_obj.self_id))
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if (
            platform_name == ONEBOT_PLATFORM_NAME
            and isinstance(raw, Mapping)
            and raw.get("post_type") == "notice"
        ):
            return
        self._seen_platforms.add(platform_name)
        group_id = event.get_group_id()
        if not group_id:
            return

        session_key = make_group_session_key(
            platform_name,
            str(event.message_obj.self_id),
            str(group_id),
        )
        settings = self._effective(session_key)
        group_whitelist, user_whitelist = self._whitelists(session_key, settings)
        get_sender_id = getattr(event, "get_sender_id", None)
        sender_id = get_sender_id() if callable(get_sender_id) else None
        if (
            str(group_id) in group_whitelist
            or (sender_id is not None and str(sender_id) in user_whitelist)
        ):
            self._clear_split_buffer(session_key, sender_id)
            return
        is_self_message = (
            sender_id is not None
            and str(sender_id) == str(event.message_obj.self_id)
        )
        if is_self_message:
            self._clear_split_buffer(session_key, sender_id)
            return

        message_text = event.message_str or ""
        command_result = await self._process_group_command(
            event, message_text, session_key
        )
        if command_result is not None and command_result.succeeded:
            self._clear_split_buffer(session_key, sender_id)
            event.stop_event()
            yield event.plain_result(command_result.reply)
            return

        settings = self._effective(session_key)
        matcher = self._get_matcher(session_key)
        normalized_text = (
            matcher.normalize_message(message_text)
            if settings["split_guard_enabled"] and sender_id is not None
            else None
        )
        matching_root = self.settings
        matching_settings = settings
        result = await self._match_message(matcher, message_text, normalized_text)
        for pattern in result.timed_out_patterns:
            if pattern not in self._timed_out_patterns:
                logger.warning(f"正则屏蔽词超时或匹配预算耗尽，已跳过：{pattern}")
                self._timed_out_patterns.add(pattern)

        if result.matched_rule is not None:
            self._clear_split_buffer(session_key, sender_id)
            scope = "全局" if matcher.is_global_rule(result.matched_rule) else "本群会话"
            logger.info(
                f"已拦截命中{scope}屏蔽规则「{result.matched_rule['pattern']}」的消息"
            )
            event.stop_event()
            rule_behavior = result.matched_rule.get("behavior", {})
            mode = rule_behavior.get("mode", matching_settings["behavior"]["mode"])
            mute_duration = rule_behavior.get(
                "mute_duration", matching_settings["behavior"]["mute_duration"]
            )
            if mode == "reply":
                yield event.plain_result(
                    rule_behavior.get("reply", matching_settings["behavior"]["reply"])
                )
            elif mode != "silent":
                if mode in ONEBOT_ACTION_MODES and not self._supports_onebot_actions(event):
                    if platform_name not in self._reported_unsupported_actions:
                        logger.warning(
                            f"平台 {platform_name} 不支持撤回、禁言或踢出操作，已跳过对应屏蔽行为"
                        )
                        self._reported_unsupported_actions.add(platform_name)
                else:
                    await self._execute_behavior_actions(event, mode, mute_duration)
            return

        if (
            self.settings is matching_root
            and settings["split_guard_enabled"]
            and sender_id is not None
            and not is_self_message
        ):
            now = arrival_time
            window_seconds = settings["split_window_seconds"]
            self._prune_split_buffers(now, window_seconds)
            buffer_key = (session_key, str(sender_id))
            buffers = self._split_buffers
            entries = buffers.pop(buffer_key, deque())
            while entries and now > entries[0].get("expires_at", entries[0]["timestamp"] + window_seconds):
                entries.popleft()
            normalized_text = (
                normalized_text
                if normalized_text is not None
                else matcher.normalize_message(message_text)
            )
            entries.append(
                {
                    "text": normalized_text,
                    "message_id": getattr(event.message_obj, "message_id", None),
                    "timestamp": now,
                    "expires_at": now + window_seconds,
                }
            )
            while len(entries) > settings["split_max_items"]:
                entries.popleft()
            buffers[buffer_key] = entries
            buffers.move_to_end(buffer_key)
            if len(buffers) > 10_000:
                buffers.popitem(last=False)

            if len(entries) >= 2:
                # Only matches crossing into the newest message can be newly actionable.
                # casefold can expand a pattern (e.g. ß -> ss), so use searchable length.
                context_length = matcher.cross_context_length
                previous_entries = list(entries)[:-1]
                previous_full = "".join(entry["text"] for entry in previous_entries)
                previous = previous_full[-context_length:]
                current = entries[-1]["text"][:context_length]
                joined = previous + current
                cross_match = matcher.find_cross_match(joined, [len(previous)])
                if cross_match is not None:
                    # Map folded offsets back to the normalized, possibly trimmed message fragments.
                    offset = max(0, len(previous_full) - context_length)
                    position = 0
                    folded_position = 0
                    matched_entries = []
                    for entry in entries:
                        text = entry["text"]
                        if entry is entries[-1]:
                            fragment = current
                        else:
                            fragment = text[max(0, offset - position):]
                            position += len(text)
                        length = len(fragment if matcher.case_sensitive else fragment.casefold())
                        if length and folded_position < cross_match.end and folded_position + length > cross_match.start:
                            matched_entries.append(entry)
                        folded_position += length
                    cross_rule = cross_match.rule
                    buffers.pop(buffer_key, None)
                    logger.info(
                        f"已拦截跨消息命中简单屏蔽规则「{cross_rule['pattern']}」的消息"
                    )
                    event.stop_event()
                    await self._execute_split_match_actions(
                        event, cross_rule, matched_entries
                    )
                    behavior = cross_rule.get("behavior", {})
                    mode = behavior.get("mode", settings["behavior"]["mode"])
                    if mode == "reply":
                        yield event.plain_result(
                            behavior.get("reply", settings["behavior"]["reply"])
                        )
                    return

            # Keep the tail for the next boundary, not the beginning of long messages.
            if entries:
                entries[-1]["text"] = entries[-1]["text"][-matcher.cross_context_length:]

        if command_result is not None:
            event.stop_event()
            yield event.plain_result(command_result.reply)

    async def terminate(self) -> None:
        cleanup_tasks = list(getattr(self, "_leave_cleanup_tasks", {}).values())
        for task in cleanup_tasks:
            task.cancel()
        if cleanup_tasks:
            await asyncio.gather(*cleanup_tasks, return_exceptions=True)
        getattr(self, "_leave_cleanup_tasks", {}).clear()
        queries = list(getattr(self, '_cleanup_queries', {}).values())
        for task in queries:
            task.cancel()
        if queries:
            await asyncio.gather(*queries, return_exceptions=True)
        getattr(self, '_cleanup_queries', {}).clear()
        if self._mute_history is not None:
            await self._run_db(self._mute_history.close)
            self._mute_history = None
        for name in ("_db_executor", "_regex_executor"):
            executor = getattr(self, name, None)
            if executor is not None:
                await asyncio.to_thread(executor.shutdown, wait=True)
                delattr(self, name)
