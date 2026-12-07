import json
from collections import deque
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

import regex

MAX_RULES = 500
MAX_SESSIONS = 10000
MAX_PATTERN_LENGTH = 1000
MAX_REPLY_LENGTH = 1000
DEFAULT_REGEX_TIMEOUT_MS = 50
MAX_REGEX_TIMEOUT_MS = 1000
MAX_MUTE_DURATION_SECONDS = 2_592_000
VALID_BEHAVIOR_MODES = {
    "silent",
    "reply",
    "recall",
    "mute",
    "kick",
    "recall_mute_kick",
}


@dataclass(frozen=True)
class MatchResult:
    matched_rule: dict | None
    timed_out_patterns: tuple[str, ...] = ()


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
        "regex_timeout_ms", "behavior",
    }
    if any(key not in allowed_fields for key in payload):
        raise ValueError("设置包含不支持的字段")

    case_sensitive = payload.get("case_sensitive", False)
    use_ac_automaton = payload.get("use_ac_automaton", False)
    if not isinstance(case_sensitive, bool):
        raise ValueError("区分大小写选项必须为布尔值")
    if not isinstance(use_ac_automaton, bool):
        raise ValueError("AC 自动机选项必须为布尔值")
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
        global_rules, case_sensitive, allow_regex=True
    )
    global_keys = set()
    for rule in normalized_global:
        key = _rule_key(rule, case_sensitive)
        if key in global_keys:
            raise ValueError(
                f"全局规则 {rule['pattern']!r} 与其他全局规则重复；"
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
            rules, case_sensitive, allow_regex=False, existing_ids=global_ids
        )
        session_keys = set()
        for rule in normalized_rules:
            key = _rule_key(rule, case_sensitive)
            if key in global_keys or key in session_keys:
                raise ValueError(
                    f"会话 {session_key} 的屏蔽词 {rule['pattern']!r} 与全局或本会话规则重复；"
                    "请先在设置页或对应群聊删除冲突规则后再保存设置"
                )
            session_keys.add(key)
            global_ids.add(rule["id"])
        if normalized_rules:
            normalized_sessions[session_key] = normalized_rules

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

    return {
        "global_rules": normalized_global,
        "session_rules": normalized_sessions,
        "case_sensitive": case_sensitive,
        "use_ac_automaton": use_ac_automaton,
        "regex_timeout_ms": regex_timeout_ms,
        "behavior": {
            "mode": mode,
            "reply": reply,
            "mute_duration": mute_duration,
        },
    }


def _normalize_rule_list(
    rules: object,
    case_sensitive: bool,
    allow_regex: bool,
    existing_ids: set[str] | None = None,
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
    )[0]
    key = _rule_key(candidate, normalized["case_sensitive"])
    if any(
        _rule_key(existing, normalized["case_sensitive"]) == key
        for existing in normalized["global_rules"]
    ):
        raise ValueError("该规则已存在于全局规则中")
    _merge_session_rules(normalized, key)
    normalized["global_rules"].append(candidate)
    return normalize_settings(normalized)


def add_global_word(settings: dict, word: str) -> dict:
    return add_global_rule(settings, word, "simple")


def remove_global_rule(settings: dict, pattern: str, rule_type: str = "simple") -> dict:
    normalized = normalize_settings(settings)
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
    )[0]
    key = _rule_key(candidate, normalized["case_sensitive"])
    if any(
        _rule_key(rule, normalized["case_sensitive"]) == key
        for rule in normalized["global_rules"]
    ) or any(
        _rule_key(rule, normalized["case_sensitive"]) == key
        for rule in normalized["session_rules"].get(session_key, [])
    ):
        raise ValueError("该屏蔽词已存在于全局或本会话规则中")
    total_rules = len(normalized["global_rules"]) + sum(
        map(len, normalized["session_rules"].values())
    )
    if total_rules >= MAX_RULES:
        raise ValueError(f"全局与会话屏蔽规则总数不能超过 {MAX_RULES} 条")
    normalized["session_rules"].setdefault(session_key, []).append(candidate)
    return normalize_settings(normalized)


def remove_session_word(settings: dict, session_key: str, word: str) -> dict:
    normalized = normalize_settings(settings)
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
        [rule], normalized["case_sensitive"], allow_regex=session_key is None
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
    def __init__(self, settings: dict, session_rules: list[dict] | None = None):
        self.case_sensitive = settings["case_sensitive"]
        self.regex_timeout_seconds = settings["regex_timeout_ms"] / 1000
        rules = [*settings["global_rules"], *(session_rules or [])]
        self._simple_rules = [rule for rule in rules if rule["type"] == "simple"]
        simple_patterns = [
            (rule["pattern"] if self.case_sensitive else rule["pattern"].casefold(), rule)
            for rule in self._simple_rules
        ]
        self._regex_rules = [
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
        self._automaton = None
        if settings["use_ac_automaton"] and self._simple_rules:
            self._automaton = self._build_automaton(simple_patterns)
            self._simple_patterns = []
        else:
            self._simple_patterns = simple_patterns

    def find_match(self, message: str) -> MatchResult:
        searchable_message = message if self.case_sensitive else message.casefold()
        if self._automaton is None:
            for pattern, rule in self._simple_patterns:
                if pattern in searchable_message:
                    return MatchResult(rule)
        else:
            rule = self._find_in_automaton(searchable_message)
            if rule is not None:
                return MatchResult(rule)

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
                if compiled.search(message, timeout=remaining):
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
