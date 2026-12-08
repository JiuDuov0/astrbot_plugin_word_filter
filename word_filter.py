import json
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from time import monotonic
from unicodedata import category
from uuid import uuid4

import regex

MAX_RULES = 500
MAX_SESSIONS = 10000
MAX_PATTERN_LENGTH = 1000
MAX_REPLY_LENGTH = 1000
DEFAULT_REGEX_TIMEOUT_MS = 50
MAX_REGEX_TIMEOUT_MS = 1000
MAX_MUTE_DURATION_SECONDS = 2_592_000
MAX_WHITELIST_ENTRIES = 10_000
MAX_WHITELIST_ID_LENGTH = 256
DEFAULT_SPLIT_WINDOW_SECONDS = 2.0
DEFAULT_SPLIT_MAX_ITEMS = 5
_INVISIBLE_CHARACTERS = "\u200b\u200c\u200d\u2060\ufeff\u00ad\u180e"
_NORMALIZATION_TRANSLATION = {
    **{ord(character): None for character in _INVISIBLE_CHARACTERS},
    **{code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)},
    ord("\u3000"): ord(" "),
}
_STRIP_SPACES_TRANSLATION = {
    **_NORMALIZATION_TRANSLATION,
    **{ord(character): None for character in " \t\r\n\u3000"},
}
VALID_BEHAVIOR_MODES = {
    "silent",
    "reply",
    "recall",
    "mute",
    "kick",
    "recall_mute_kick",
}


def normalize_text(
    value: str | None, strip_spaces: bool = False, strip_symbols: bool = False
) -> str:
    if value is None:
        return ""
    translation = (
        _STRIP_SPACES_TRANSLATION if strip_spaces else _NORMALIZATION_TRANSLATION
    )
    normalized = value.translate(translation)
    if strip_symbols:
        normalized = "".join(
            char for char in normalized
            if category(char)[0] not in {"P", "S"} and char not in "\ufe0e\ufe0f\u20e3"
        )
    return normalized


@dataclass(frozen=True)
class MatchResult:
    matched_rule: dict | None
    timed_out_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class CrossMatch:
    rule: dict
    start: int
    end: int


def _rule_key(rule: dict, case_sensitive: bool) -> tuple[str, str]:
    pattern = rule["pattern"]
    if rule["type"] != "regex" and not case_sensitive:
        pattern = pattern.casefold()
    return rule["type"], pattern


def normalize_settings(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("设置内容必须是 JSON 对象")
    allowed_fields = {
        "global_rules", "session_rules", "case_sensitive", "use_ac_automaton",
        "regex_timeout_ms", "behavior", "normalize_enabled", "strip_spaces", "strip_symbols",
        "split_guard_enabled", "split_window_seconds", "split_max_items",
        "whitelist_groups", "whitelist_users", "mute_policy", "session_mute_policies", "bot_settings", "group_settings",
    }
    if any(key not in allowed_fields for key in payload):
        raise ValueError("设置包含不支持的字段")

    case_sensitive = payload.get("case_sensitive", False)
    use_ac_automaton = payload.get("use_ac_automaton", False)
    normalize_enabled = payload.get("normalize_enabled", True)
    strip_spaces = payload.get("strip_spaces", False)
    strip_symbols = payload.get("strip_symbols", False)
    split_guard_enabled = payload.get("split_guard_enabled", False)
    split_window_seconds = payload.get(
        "split_window_seconds", DEFAULT_SPLIT_WINDOW_SECONDS
    )
    split_max_items = payload.get("split_max_items", DEFAULT_SPLIT_MAX_ITEMS)
    if not isinstance(case_sensitive, bool):
        raise ValueError("区分大小写选项必须为布尔值")
    if not isinstance(use_ac_automaton, bool):
        raise ValueError("AC 自动机选项必须为布尔值")
    if not isinstance(normalize_enabled, bool):
        raise ValueError("文本归一化选项必须为布尔值")
    if not isinstance(strip_spaces, bool):
        raise ValueError("去除空格选项必须为布尔值")
    if not isinstance(strip_symbols, bool):
        raise ValueError("去除所有符号选项必须为布尔值")
    if not isinstance(split_guard_enabled, bool):
        raise ValueError("拆条检测选项必须为布尔值")
    if (
        isinstance(split_window_seconds, bool)
        or not isinstance(split_window_seconds, (int, float))
        or not 0.5 <= split_window_seconds <= 10.0
    ):
        raise ValueError("拆条检测时间窗口必须是 0.5 到 10 秒之间的数字")
    if (
        isinstance(split_max_items, bool)
        or not isinstance(split_max_items, int)
        or not 2 <= split_max_items <= 10
    ):
        raise ValueError("拆条检测消息条数上限必须是 2 到 10 之间的整数")
    whitelist_groups = _normalize_whitelist(payload.get("whitelist_groups", []), "群聊")
    whitelist_users = _normalize_whitelist(payload.get("whitelist_users", []), "用户")
    regex_timeout_ms = payload.get("regex_timeout_ms", DEFAULT_REGEX_TIMEOUT_MS)
    if (
        isinstance(regex_timeout_ms, bool)
        or not isinstance(regex_timeout_ms, int)
        or not 1 <= regex_timeout_ms <= MAX_REGEX_TIMEOUT_MS
    ):
        raise ValueError(
            f"正则匹配时间预算必须是 1 到 {MAX_REGEX_TIMEOUT_MS} 毫秒之间的整数"
        )

    global_rules = payload.get("global_rules", [])
    normalized_global = _normalize_rule_list(
        global_rules, case_sensitive, allow_regex=True,
        normalize_enabled=normalize_enabled, strip_spaces=strip_spaces, strip_symbols=strip_symbols,
    )
    global_keys = set()
    for rule in normalized_global:
        key = _rule_key(rule, case_sensitive)
        if key in global_keys:
            duplicate_message = (
                "归一化后与已有全局规则重复"
                if normalize_enabled
                else "与已有全局规则重复"
            )
            raise ValueError(
                f"全局规则 {rule['pattern']!r}{duplicate_message}；"
                "请先在设置页或群聊删除冲突规则后再保存设置"
            )
        global_keys.add(key)
    global_ids = {rule["id"] for rule in normalized_global}

    session_rules = payload.get("session_rules", {})
    if not isinstance(session_rules, dict) or len(session_rules) > MAX_SESSIONS:
        raise ValueError(f"会话规则必须是对象，且会话数不能超过 {MAX_SESSIONS}")

    normalized_sessions = {}
    for session_key, rules in session_rules.items():
        if not isinstance(session_key, str) or not session_key or len(session_key) > 512:
            raise ValueError("会话标识无效")
        normalized_rules = _normalize_rule_list(
            rules, case_sensitive, allow_regex=False, existing_ids=global_ids,
            normalize_enabled=normalize_enabled, strip_spaces=strip_spaces, strip_symbols=strip_symbols,
        )
        session_keys = set()
        for rule in normalized_rules:
            key = _rule_key(rule, case_sensitive)
            if key in global_keys or key in session_keys:
                duplicate_message = (
                    "归一化后与已有全局/本群规则重复"
                    if normalize_enabled
                    else "与已有全局/本群规则重复"
                )
                raise ValueError(
                    f"会话 {session_key} 的屏蔽词 {rule['pattern']!r}{duplicate_message}；"
                    "请先在设置页或对应群聊删除冲突规则后再保存设置"
                )
            session_keys.add(key)
            global_ids.add(rule["id"])
        if normalized_rules:
            normalized_sessions[session_key] = normalized_rules

    session_mute_policies = payload.get("session_mute_policies", {})
    if not isinstance(session_mute_policies, dict) or len(session_mute_policies) > MAX_SESSIONS:
        raise ValueError(f"群禁言策略必须是对象，且群数不能超过 {MAX_SESSIONS}")
    normalized_policies = {}
    for session_key, policy in session_mute_policies.items():
        if not isinstance(session_key, str) or len(session_key) > 512:
            raise ValueError("群禁言策略会话标识无效")
        try:
            parts = json.loads(session_key)
        except (ValueError, TypeError) as error:
            raise ValueError("群禁言策略会话标识无效") from error
        if (
            not isinstance(parts, list) or len(parts) != 3
            or parts[0] != "aiocqhttp"
            or any(not isinstance(part, str) or not part or part != part.strip() for part in parts)
            or make_group_session_key(*parts) != session_key
        ):
            raise ValueError("群禁言策略仅支持有效的 aiocqhttp 群会话标识")
        normalized_policies[session_key] = _normalize_mute_policy(policy)

    total_rules = len(normalized_global) + sum(
        len(rules) for rules in normalized_sessions.values()
    )
    if total_rules > MAX_RULES:
        raise ValueError(f"全局与会话屏蔽规则总数不能超过 {MAX_RULES} 条")

    behavior = payload.get("behavior", {})
    if not isinstance(behavior, dict):
        raise ValueError("屏蔽后的行为配置无效")
    mode = behavior.get("mode", "silent")
    reply = behavior.get("reply", "")
    mute_duration = behavior.get("mute_duration", 600)
    if not isinstance(mode, str) or mode not in VALID_BEHAVIOR_MODES:
        raise ValueError("屏蔽后的行为配置无效")
    if not isinstance(reply, str) or len(reply) > MAX_REPLY_LENGTH:
        raise ValueError(f"提示消息不能超过 {MAX_REPLY_LENGTH} 个字符")
    if mode == "reply" and not reply.strip():
        raise ValueError("选择拦截并提示时，提示内容不能为空")
    if not reply.strip() and any(
        rule.get("behavior", {}).get("mode") == "reply"
        and "reply" not in rule["behavior"]
        for rule in [
            *normalized_global,
            *(rule for rules in normalized_sessions.values() for rule in rules),
        ]
    ):
        raise ValueError("单条规则选择回复行为前，请先设置全局提示内容或该规则的独立提示内容")
    if (
        isinstance(mute_duration, bool)
        or not isinstance(mute_duration, int)
        or not 1 <= mute_duration <= MAX_MUTE_DURATION_SECONDS
    ):
        raise ValueError("禁言时长必须是 1 到 2592000 秒之间的整数")

    result = {
        "global_rules": normalized_global,
        "session_rules": normalized_sessions,
        "case_sensitive": case_sensitive,
        "use_ac_automaton": use_ac_automaton,
        "regex_timeout_ms": regex_timeout_ms,
        "normalize_enabled": normalize_enabled,
        "strip_spaces": strip_spaces,
        "strip_symbols": strip_symbols,
        "split_guard_enabled": split_guard_enabled,
        "split_window_seconds": float(split_window_seconds),
        "split_max_items": split_max_items,
        "whitelist_groups": whitelist_groups,
        "whitelist_users": whitelist_users,
        "mute_policy": _normalize_mute_policy(payload.get("mute_policy", {})),
        "session_mute_policies": normalized_policies,
        "behavior": {
            "mode": mode,
            "reply": reply,
            "mute_duration": mute_duration,
        },
    }

    if 'bot_settings' in payload or 'group_settings' in payload:
        try:
            from .scoped_settings import normalize_scopes
        except ImportError:
            from scoped_settings import normalize_scopes
        return normalize_scopes(result, payload.get('bot_settings', {}), payload.get('group_settings', {}), normalize_settings)
    result['bot_settings'] = {}
    result['group_settings'] = {}
    return result


def default_session_mute_policy() -> dict:
    return _normalize_mute_policy({
        "tiers": [{"count": 2, "duration": 1200}, {"count": 3, "duration": 3600}],
    })


def _normalize_mute_policy(value: object) -> dict:
    if not isinstance(value, dict) or set(value) - {
        "enabled", "tiers", "kick_count", "kick_days",
        "leave_cleanup_enabled", "leave_cleanup_hours",
    }:
        raise ValueError("禁言计数配置无效")
    enabled = value.get("enabled", False)
    tiers = value.get("tiers", [])
    kick_count = value.get("kick_count", 0)
    kick_days = value.get("kick_days", 0)
    leave_cleanup_enabled = value.get("leave_cleanup_enabled", False)
    leave_cleanup_hours = value.get("leave_cleanup_hours", 24)
    if not isinstance(enabled, bool):
        raise ValueError("禁言计数开关必须为布尔值")
    if not isinstance(tiers, list) or len(tiers) > 100:
        raise ValueError("禁言阶梯必须是最多 100 项的列表")
    normalized_tiers = []
    last_count = 0
    for tier in tiers:
        if not isinstance(tier, dict) or set(tier) != {"count", "duration"}:
            raise ValueError("禁言阶梯必须包含次数和时长")
        count, duration = tier["count"], tier["duration"]
        if isinstance(count, bool) or not isinstance(count, int) or not last_count < count <= 1000000:
            raise ValueError("禁言阶梯次数必须为递增的 1 到 1000000 之间的整数")
        if isinstance(duration, bool) or not isinstance(duration, int) or not 1 <= duration <= MAX_MUTE_DURATION_SECONDS:
            raise ValueError("禁言阶梯时长必须是 1 到 2592000 秒之间的整数")
        normalized_tiers.append({"count": count, "duration": duration})
        last_count = count
    if isinstance(kick_count, bool) or not isinstance(kick_count, int) or not 0 <= kick_count <= 1000000:
        raise ValueError("踢出次数必须是 0 到 1000000 之间的整数")
    if isinstance(kick_days, bool) or not isinstance(kick_days, int) or not 0 <= kick_days <= 36500:
        raise ValueError("踢出统计天数必须是 0 到 36500 之间的整数")
    if not isinstance(leave_cleanup_enabled, bool):
        raise ValueError("退群后禁言计数自动清理开关必须为布尔值")
    if (
        isinstance(leave_cleanup_hours, bool)
        or not isinstance(leave_cleanup_hours, int)
        or not 1 <= leave_cleanup_hours <= 87600
    ):
        raise ValueError("退群后禁言计数清理时间必须是 1 到 87600 小时之间的整数")
    return {
        "enabled": enabled,
        "tiers": normalized_tiers,
        "kick_count": kick_count,
        "kick_days": kick_days,
        "leave_cleanup_enabled": leave_cleanup_enabled,
        "leave_cleanup_hours": leave_cleanup_hours,
    }


def _normalize_whitelist(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_WHITELIST_ENTRIES:
        raise ValueError(f"{label}白名单必须是列表，且不能超过 {MAX_WHITELIST_ENTRIES} 项")
    normalized = []
    seen = set()
    for identifier in value:
        if (
            not isinstance(identifier, str)
            or not identifier.strip()
            or len(identifier.strip()) > MAX_WHITELIST_ID_LENGTH
        ):
            raise ValueError(f"{label}白名单中的 ID 必须是 1 到 {MAX_WHITELIST_ID_LENGTH} 个字符")
        identifier = identifier.strip()
        if identifier not in seen:
            normalized.append(identifier)
            seen.add(identifier)
    return normalized


def _normalize_rule_list(
    rules: object,
    case_sensitive: bool,
    allow_regex: bool,
    existing_ids: set[str] | None = None,
    normalize_enabled: bool = True,
    strip_spaces: bool = False,
    strip_symbols: bool = False,
) -> list[dict]:
    if not isinstance(rules, list) or len(rules) > MAX_RULES:
        raise ValueError(f"屏蔽规则必须是列表，且不能超过 {MAX_RULES} 条")

    rule_ids = set(existing_ids or ())
    normalized_rules = []
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError("每条屏蔽规则必须是 JSON 对象")
        rule_type = rule.get("type")
        allowed_types = {"simple", "regex"} if allow_regex else {"simple"}
        if not isinstance(rule_type, str) or rule_type not in allowed_types:
            raise ValueError("该作用域不支持此屏蔽规则类型")
        pattern = rule.get("pattern")
        if not isinstance(pattern, str):
            raise ValueError("屏蔽内容必须是字符串")
        if not pattern.strip():
            raise ValueError("屏蔽内容不能为空")
        if rule_type == "simple":
            pattern = pattern.strip()
            if normalize_enabled:
                pattern = normalize_text(pattern, strip_spaces, strip_symbols).strip()
            if not pattern:
                raise ValueError("屏蔽内容归一化后不能为空")
        if len(pattern) > MAX_PATTERN_LENGTH:
            raise ValueError(f"单条屏蔽内容不能超过 {MAX_PATTERN_LENGTH} 个字符")

        rule_id = rule.get("id") or uuid4().hex
        if (
            not isinstance(rule_id, str)
            or not rule_id
            or len(rule_id) > 64
            or rule_id in rule_ids
        ):
            raise ValueError("屏蔽规则 ID 无效或重复")
        rule_ids.add(rule_id)
        normalized_rule = {"id": rule_id, "type": rule_type, "pattern": pattern}
        if "behavior" in rule:
            normalized_rule["behavior"] = _normalize_rule_behavior(rule["behavior"])
        if rule_type == "regex":
            try:
                regex.compile(pattern, 0 if case_sensitive else regex.IGNORECASE)
            except regex.error as error:
                raise ValueError(f"无效的正则表达式“{pattern}”：{error}") from error
        normalized_rules.append(normalized_rule)
    return normalized_rules


def _normalize_rule_behavior(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("规则行为配置无效")
    mode = value.get("mode")
    if not isinstance(mode, str) or mode not in VALID_BEHAVIOR_MODES:
        raise ValueError("规则行为配置无效")

    normalized = {"mode": mode}
    if "reply" in value:
        reply = value["reply"]
        if mode != "reply":
            raise ValueError("只有回复行为可以设置单条提示内容")
        if not isinstance(reply, str) or not reply.strip() or len(reply) > MAX_REPLY_LENGTH:
            raise ValueError(f"单条提示内容不能为空且不能超过 {MAX_REPLY_LENGTH} 个字符")
        normalized["reply"] = reply
    if "mute_duration" in value:
        duration = value["mute_duration"]
        if mode not in {"mute", "recall_mute_kick"}:
            raise ValueError("只有禁言行为可以设置禁言时长")
        if (
            isinstance(duration, bool)
            or not isinstance(duration, int)
            or not 1 <= duration <= MAX_MUTE_DURATION_SECONDS
        ):
            raise ValueError("禁言时长必须是 1 到 2592000 秒之间的整数")
        normalized["mute_duration"] = duration
    return normalized


@lru_cache(maxsize=512)
def make_group_session_key(platform_name: str, bot_id: str, group_id: str) -> str:
    if not all(
        isinstance(value, str) and value
        for value in (platform_name, bot_id, group_id)
    ):
        raise ValueError("仅支持有效的群聊会话")
    return json.dumps(
        [platform_name, bot_id, group_id], ensure_ascii=False, separators=(",", ":")
    )


def _find_rule(settings: dict, rule_id: str) -> tuple[str | None, int]:
    if not isinstance(rule_id, str) or not rule_id:
        raise ValueError("屏蔽规则 ID 无效")
    for index, rule in enumerate(settings["global_rules"]):
        if rule["id"] == rule_id:
            return None, index
    for session_key, rules in settings["session_rules"].items():
        for index, rule in enumerate(rules):
            if rule["id"] == rule_id:
                return session_key, index
    raise ValueError("未找到该屏蔽规则，可能已被删除，请刷新页面")


def set_rule_behavior(settings: dict, rule_id: str, behavior: dict | None) -> dict:
    normalized = normalize_settings(settings)
    session_key, index = _find_rule(normalized, rule_id)
    rules = normalized["global_rules"] if session_key is None else normalized["session_rules"][session_key]
    if behavior is None:
        rules[index].pop("behavior", None)
    else:
        rules[index]["behavior"] = _normalize_rule_behavior(behavior)
    return normalize_settings(normalized)


def _merge_session_rules(settings: dict, key: tuple[str, str]) -> None:
    settings["session_rules"] = {
        session_key: remaining
        for session_key, rules in settings["session_rules"].items()
        if (remaining := [
            existing for existing in rules
            if _rule_key(existing, settings["case_sensitive"]) != key
        ])
    }


def add_global_rule(
    settings: dict,
    pattern: str,
    rule_type: str = "simple",
    behavior: dict | None = None,
) -> dict:
    normalized = normalize_settings(settings)
    rule = {"type": rule_type, "pattern": pattern}
    rule["behavior"] = behavior if behavior is not None else {"mode": "silent"}
    candidate = _normalize_rule_list(
        [rule],
        normalized["case_sensitive"],
        allow_regex=True,
        normalize_enabled=normalized["normalize_enabled"],
        strip_spaces=normalized["strip_spaces"],
        strip_symbols=normalized["strip_symbols"],
    )[0]
    key = _rule_key(candidate, normalized["case_sensitive"])
    if any(
        _rule_key(existing, normalized["case_sensitive"]) == key
        for existing in normalized["global_rules"]
    ):
        message = (
            "该规则归一化后已存在于全局规则中"
            if normalized["normalize_enabled"]
            else "该规则已存在于全局规则中"
        )
        raise ValueError(message)
    _merge_session_rules(normalized, key)
    normalized["global_rules"].append(candidate)
    return normalize_settings(normalized)


def add_global_word(settings: dict, word: str) -> dict:
    return add_global_rule(settings, word, "simple")


def remove_global_rule(settings: dict, pattern: str, rule_type: str = "simple") -> dict:
    normalized = normalize_settings(settings)
    if rule_type == "simple":
        pattern = pattern.strip()
        if normalized["normalize_enabled"]:
            pattern = normalize_text(pattern, normalized["strip_spaces"], normalized["strip_symbols"]).strip()
    key = _rule_key(
        {"type": rule_type, "pattern": pattern}, normalized["case_sensitive"]
    )
    remaining = [
        rule
        for rule in normalized["global_rules"]
        if not (
            rule["type"] == rule_type
            and _rule_key(rule, normalized["case_sensitive"]) == key
        )
    ]
    if len(remaining) == len(normalized["global_rules"]):
        raise ValueError("未找到该全局规则")
    normalized["global_rules"] = remaining
    return normalized


def remove_global_word(settings: dict, word: str) -> dict:
    return remove_global_rule(settings, word, "simple")


def add_session_word(
    settings: dict,
    session_key: str,
    word: str,
    behavior: dict | None = None,
) -> dict:
    normalized = normalize_settings(settings)
    if not isinstance(session_key, str) or not session_key or len(session_key) > 512:
        raise ValueError("仅支持有效的群聊会话")
    rule = {"type": "simple", "pattern": word}
    rule["behavior"] = behavior if behavior is not None else {"mode": "silent"}
    candidate = _normalize_rule_list(
        [rule],
        normalized["case_sensitive"],
        allow_regex=False,
        normalize_enabled=normalized["normalize_enabled"],
        strip_spaces=normalized["strip_spaces"],
        strip_symbols=normalized["strip_symbols"],
    )[0]
    key = _rule_key(candidate, normalized["case_sensitive"])
    if any(
        _rule_key(rule, normalized["case_sensitive"]) == key
        for rule in normalized["global_rules"]
    ) or any(
        _rule_key(rule, normalized["case_sensitive"]) == key
        for rule in normalized["session_rules"].get(session_key, [])
    ):
        message = (
            "该屏蔽词归一化后已存在于全局或本会话规则中"
            if normalized["normalize_enabled"]
            else "该屏蔽词已存在于全局或本会话规则中"
        )
        raise ValueError(message)
    total_rules = len(normalized["global_rules"]) + sum(
        map(len, normalized["session_rules"].values())
    )
    if total_rules >= MAX_RULES:
        raise ValueError(f"全局与会话屏蔽规则总数不能超过 {MAX_RULES} 条")
    normalized["session_rules"].setdefault(session_key, []).append(candidate)
    return normalize_settings(normalized)


def remove_session_word(settings: dict, session_key: str, word: str) -> dict:
    normalized = normalize_settings(settings)
    word = word.strip()
    if normalized["normalize_enabled"]:
        word = normalize_text(word, normalized["strip_spaces"], normalized["strip_symbols"]).strip()
    key = _rule_key({"type": "simple", "pattern": word}, normalized["case_sensitive"])
    rules = normalized["session_rules"].get(session_key, [])
    remaining = [
        rule
        for rule in rules
        if _rule_key(rule, normalized["case_sensitive"]) != key
    ]
    if len(remaining) == len(rules):
        raise ValueError("未找到该会话屏蔽词")
    if remaining:
        normalized["session_rules"][session_key] = remaining
    else:
        normalized["session_rules"].pop(session_key, None)
    return normalized


def update_rule(
    settings: dict, rule_id: str, pattern: str, rule_type: str, behavior: dict | None
) -> dict:
    normalized = normalize_settings(settings)
    session_key, index = _find_rule(normalized, rule_id)
    rules = normalized["global_rules"] if session_key is None else normalized["session_rules"][session_key]
    if session_key is not None and rule_type != "simple":
        raise ValueError("群会话规则只支持简单屏蔽词")
    rule = {"id": rule_id, "type": rule_type, "pattern": pattern}
    if behavior is not None:
        rule["behavior"] = behavior
    candidate = _normalize_rule_list(
        [rule], normalized["case_sensitive"], allow_regex=session_key is None,
        normalize_enabled=normalized["normalize_enabled"],
        strip_spaces=normalized["strip_spaces"],
        strip_symbols=normalized["strip_symbols"],
    )[0]
    rules[index] = candidate
    if session_key is None:
        _merge_session_rules(normalized, _rule_key(candidate, normalized["case_sensitive"]))
    return normalize_settings(normalized)


def remove_rule_by_id(settings: dict, rule_id: str) -> dict:
    normalized = normalize_settings(settings)
    session_key, index = _find_rule(normalized, rule_id)
    rules = normalized["global_rules"] if session_key is None else normalized["session_rules"][session_key]
    rules.pop(index)
    if session_key is not None and not rules:
        del normalized["session_rules"][session_key]
    return normalized


class RuleMatcher:
    def __init__(
        self,
        settings: dict,
        session_rules: list[dict] | None = None,
        compiled_regex_rules: list[tuple[dict, regex.Pattern]] | None = None,
    ):
        self.case_sensitive = settings["case_sensitive"]
        self.normalize_enabled = settings.get("normalize_enabled", True)
        self.strip_spaces = settings.get("strip_spaces", False)
        self.strip_symbols = settings.get("strip_symbols", False)
        self.regex_timeout_seconds = settings["regex_timeout_ms"] / 1000
        global_rules = settings["global_rules"]
        rules = [*global_rules, *(session_rules or [])]
        self._global_rule_ids = {id(rule) for rule in global_rules}
        self._simple_rules = [rule for rule in rules if rule["type"] == "simple"]
        simple_patterns = [
            (
                normalize_text(rule["pattern"], self.strip_spaces, self.strip_symbols)
                if self.normalize_enabled else rule["pattern"],
                rule,
            )
            for rule in self._simple_rules
        ]
        if not self.case_sensitive:
            simple_patterns = [
                (pattern.casefold(), rule) for pattern, rule in simple_patterns
            ]
        self.cross_context_length = max(1, max((len(pattern) for pattern, _ in simple_patterns), default=1) - 1)
        self._cross_patterns = simple_patterns
        self._cross_automaton = None
        self._regex_rules = (
            compiled_regex_rules
            if compiled_regex_rules is not None
            else [
                (
                    rule,
                    regex.compile(
                        rule["pattern"],
                        0 if self.case_sensitive else regex.IGNORECASE,
                    ),
                )
                for rule in rules
                if rule["type"] == "regex"
            ]
        )
        self._automaton = None
        if settings["use_ac_automaton"] and self._simple_rules:
            self._automaton = self._build_automaton(simple_patterns)
            self._simple_patterns = []
        else:
            self._simple_patterns = simple_patterns

    def normalize_message(self, message: str) -> str:
        return (
            normalize_text(message, self.strip_spaces, self.strip_symbols)
            if self.normalize_enabled else message
        )

    def is_global_rule(self, rule: dict) -> bool:
        return id(rule) in self._global_rule_ids

    def find_match(self, message: str, *, normalized_message: str | None = None) -> MatchResult:
        if normalized_message is None:
            normalized_message = self.normalize_message(message)
        result = self.find_simple_match(message, normalized_message=normalized_message)
        if result.matched_rule is not None:
            return result
        return self.find_regex_match(message, normalized_message=normalized_message)

    def find_simple_match(
        self, message: str, *, normalized_message: str | None = None
    ) -> MatchResult:
        if normalized_message is None:
            normalized_message = self.normalize_message(message)
        searchable_message = (
            normalized_message
            if self.case_sensitive
            else normalized_message.casefold()
        )
        if self._automaton is None:
            for pattern, rule in self._simple_patterns:
                if pattern in searchable_message:
                    return MatchResult(rule)
        else:
            rule = self._find_in_automaton(searchable_message)
            if rule is not None:
                return MatchResult(rule)

        return MatchResult(None)

    def find_regex_match(self, message: str, *, normalized_message: str | None = None) -> MatchResult:
        if normalized_message is None:
            normalized_message = self.normalize_message(message)
        regex_message = (
            normalize_text(message)
            if self.normalize_enabled and (self.strip_spaces or self.strip_symbols)
            else message if not self.normalize_enabled else normalized_message
        )
        deadline = monotonic() + self.regex_timeout_seconds
        timed_out_patterns = []
        for index, (rule, compiled) in enumerate(self._regex_rules):
            remaining = deadline - monotonic()
            if remaining <= 0:
                timed_out_patterns.extend(
                    candidate["pattern"]
                    for candidate, _ in self._regex_rules[index:]
                    if candidate["pattern"] not in timed_out_patterns
                )
                break
            try:
                if compiled.search(regex_message, timeout=remaining):
                    return MatchResult(rule, tuple(timed_out_patterns))
            except TimeoutError:
                timed_out_patterns.append(rule["pattern"])

        return MatchResult(None, tuple(timed_out_patterns))

    @staticmethod
    def _build_automaton(
        patterns: list[tuple[str, dict]],
    ) -> tuple[list[dict], list[int], list[int | None]]:
        transitions = [{}]
        failures = [0]
        outputs = [None]

        for index, (pattern, _) in enumerate(patterns):
            state = 0
            for character in pattern:
                next_state = transitions[state].get(character)
                if next_state is None:
                    next_state = len(transitions)
                    transitions[state][character] = next_state
                    transitions.append({})
                    failures.append(0)
                    outputs.append(None)
                state = next_state
            if outputs[state] is None or index < outputs[state]:
                outputs[state] = index

        queue = deque(transitions[0].values())
        while queue:
            state = queue.popleft()
            for character, next_state in transitions[state].items():
                queue.append(next_state)
                failure_state = failures[state]
                while failure_state and character not in transitions[failure_state]:
                    failure_state = failures[failure_state]
                failures[next_state] = transitions[failure_state].get(character, 0)
                inherited = outputs[failures[next_state]]
                if inherited is not None and (
                    outputs[next_state] is None or inherited < outputs[next_state]
                ):
                    outputs[next_state] = inherited

        return transitions, failures, outputs

    def _find_in_automaton(self, message: str) -> dict | None:
        transitions, failures, outputs = self._automaton
        state = 0
        best_index = None
        for character in message:
            while state and character not in transitions[state]:
                state = failures[state]
            state = transitions[state].get(character, 0)
            index = outputs[state]
            if index is not None and (best_index is None or index < best_index):
                best_index = index
                if best_index == 0:
                    break
        return self._simple_rules[best_index] if best_index is not None else None

    def find_cross_match(
        self,
        joined: str,
        boundaries: list[int],
        *,
        boundaries_casefolded: bool = False,
    ) -> CrossMatch | None:
        """Return the match interval in case-folded text, or original text if case-sensitive."""
        if not self._simple_rules:
            return None

        searchable_text = joined if self.case_sensitive else joined.casefold()
        searchable_boundaries = (
            boundaries
            if self.case_sensitive or boundaries_casefolded
            else _casefold_boundaries(joined, boundaries)
        )
        if not searchable_boundaries:
            return None

        if self._cross_automaton is None:
            self._cross_automaton = self._build_cross_automaton(self._cross_patterns)
        transitions, failures, outputs = self._cross_automaton
        state = 0
        best_index = None
        best_match = None
        for end, character in enumerate(searchable_text, start=1):
            while state and character not in transitions[state]:
                state = failures[state]
            state = transitions[state].get(character, 0)
            for index, pattern_length in outputs[state]:
                start = end - pattern_length
                boundary_index = bisect_right(searchable_boundaries, start)
                if (
                    boundary_index < len(searchable_boundaries)
                    and searchable_boundaries[boundary_index] < end
                    and (best_index is None or index < best_index)
                ):
                    best_index = index
                    best_match = CrossMatch(self._simple_rules[index], start, end)
                    if best_index == 0:
                        return best_match

        return best_match

    @staticmethod
    def _build_cross_automaton(
        patterns: list[tuple[str, dict]],
    ) -> tuple[list[dict], list[int], list[list[tuple[int, int]]]]:
        transitions = [{}]
        failures = [0]
        outputs = [[]]

        for index, (pattern, _) in enumerate(patterns):
            if not pattern:
                continue
            state = 0
            for character in pattern:
                next_state = transitions[state].get(character)
                if next_state is None:
                    next_state = len(transitions)
                    transitions[state][character] = next_state
                    transitions.append({})
                    failures.append(0)
                    outputs.append([])
                state = next_state
            outputs[state].append((index, len(pattern)))

        queue = deque(transitions[0].values())
        while queue:
            state = queue.popleft()
            for character, next_state in transitions[state].items():
                queue.append(next_state)
                failure_state = failures[state]
                while failure_state and character not in transitions[failure_state]:
                    failure_state = failures[failure_state]
                failures[next_state] = transitions[failure_state].get(character, 0)
                outputs[next_state].extend(outputs[failures[next_state]])

        return transitions, failures, outputs


def _casefold_boundaries(text: str, boundaries: list[int]) -> list[int]:
    folded_boundaries = []
    raw_position = 0
    folded_position = 0
    for boundary in boundaries:
        folded_position += len(text[raw_position:boundary].casefold())
        folded_boundaries.append(folded_position)
        raw_position = boundary
    return folded_boundaries


def find_cross_match(
    rules: list[dict], joined: str, boundaries: list[int], case_sensitive: bool
) -> dict | None:
    searchable_text = joined if case_sensitive else joined.casefold()
    searchable_boundaries = (
        boundaries if case_sensitive else _casefold_boundaries(joined, boundaries)
    )
    for rule in rules:
        if rule["type"] != "simple":
            continue
        needle = rule["pattern"] if case_sensitive else rule["pattern"].casefold()
        if not needle:
            continue
        start = 0
        while (index := searchable_text.find(needle, start)) != -1:
            end = index + len(needle)
            if any(index < boundary < end for boundary in searchable_boundaries):
                return rule
            start = index + 1
    return None
