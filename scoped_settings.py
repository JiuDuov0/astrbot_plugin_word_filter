"""Three-level configuration. Missing keys inherit; explicit empty values override."""
from copy import deepcopy
import json

FIELDS = {'global_rules', 'case_sensitive', 'use_ac_automaton', 'regex_timeout_ms',
          'normalize_enabled', 'strip_spaces', 'strip_symbols', 'split_guard_enabled',
          'split_window_seconds', 'split_max_items', 'whitelist_groups',
          'whitelist_users', 'behavior', 'mute_policy'}
NESTED = {'behavior', 'mute_policy'}


def scope_key(platform, bot_id, group_id=None):
    parts = [platform, bot_id] + ([group_id] if group_id is not None else [])
    if any(not isinstance(x, str) or not x.strip() or x != x.strip() for x in parts):
        raise ValueError('平台、机器人和群标识不能为空或含首尾空格')
    result = json.dumps(parts, ensure_ascii=False, separators=(',', ':'))
    if len(result) > 512:
        raise ValueError('作用域标识过长')
    return result


def parse_key(key, length):
    try:
        parts = json.loads(key)
        if not isinstance(parts, list) or len(parts) != length or scope_key(*parts) != key:
            raise ValueError()
        return parts
    except (ValueError, TypeError):
        raise ValueError('作用域标识无效') from None


def merge(base, patch):
    result = deepcopy(base)
    for key, value in patch.items():
        if key in NESTED:
            result[key] = {**result.get(key, {}), **deepcopy(value)}
        else:
            result[key] = deepcopy(value)
    return result


def rule_key(rule, settings):
    try:
        from .word_filter import normalize_text
    except ImportError:
        from word_filter import normalize_text
    pattern = rule['pattern']
    if rule['type'] == 'simple':
        pattern = pattern.strip()
        if settings['normalize_enabled']:
            pattern = normalize_text(pattern, settings['strip_spaces'], settings['strip_symbols']).strip()
        if not settings['case_sensitive']:
            pattern = pattern.casefold()
    return rule['type'], pattern


def effective(settings, session=None, bot=None):
    layers = [{key: deepcopy(settings[key]) for key in FIELDS}]
    if session is not None:
        parts = parse_key(session, 3)
        bot = scope_key(*parts[:2])
    if bot is not None:
        layers.append(settings.get('bot_settings', {}).get(bot, {}))
    if session is not None:
        layers.append(settings.get('group_settings', {}).get(session, {}))
        if session in settings.get('session_rules', {}):
            layers.append({'global_rules': settings['session_rules'][session]})
        if session in settings.get('session_mute_policies', {}):
            layers.append({'mute_policy': settings['session_mute_policies'][session]})
    result = {}
    for layer in layers:
        result = merge(result, layer)
    rules, tiers = {}, {}
    for layer in layers:
        # Same-layer collisions must not silently disappear after child normalization.
        seen = set()
        for rule in layer.get('global_rules', []):
            key = rule_key(rule, result)
            if key in seen:
                raise ValueError('当前有效归一化设置导致同一级规则重复，请先修改冲突规则')
            seen.add(key)
            rules[key] = deepcopy(rule)
        for tier in layer.get('mute_policy', {}).get('tiers', []):
            tiers[tier['count']] = deepcopy(tier)
    result['global_rules'] = list(rules.values())
    result['mute_policy']['tiers'] = [tiers[key] for key in sorted(tiers)]
    for field in ('whitelist_groups', 'whitelist_users'):
        result[field] = list(dict.fromkeys(item for layer in layers for item in layer.get(field, [])))
    result['session_rules'] = {}
    result['session_mute_policies'] = {}
    return result


def group_overrides(settings, session):
    """Combine the two group representations with the same priority as effective()."""
    own = deepcopy(settings.get('group_settings', {}).get(session, {}))
    legacy_rules = settings.get('session_rules', {}).get(session)
    if legacy_rules is not None:
        resolved = effective(settings, session=session)
        rules = {}
        for rule in [*own.get('global_rules', []), *legacy_rules]:
            rules[rule_key(rule, resolved)] = deepcopy(rule)
        own['global_rules'] = list(rules.values())
    legacy_policy = settings.get('session_mute_policies', {}).get(session)
    if legacy_policy is not None:
        current = own.get('mute_policy', {})
        policy = {**current, **deepcopy(legacy_policy)}
        if 'tiers' in current or 'tiers' in legacy_policy:
            tiers = {tier['count']: deepcopy(tier) for tier in current.get('tiers', [])}
            tiers.update({tier['count']: deepcopy(tier) for tier in legacy_policy.get('tiers', [])})
            policy['tiers'] = [tiers[count] for count in sorted(tiers)]
        own['mute_policy'] = policy
    return own


def normalize_scopes(settings, bots, groups, normalize):
    if not isinstance(bots, dict) or not isinstance(groups, dict) or len(bots) + len(groups) > 10000:
        raise ValueError('机器人和群配置必须是对象，合计最多 10000 项')
    settings['bot_settings'] = {}
    settings['group_settings'] = {}
    for name, patches, length in [('bot_settings', bots, 2), ('group_settings', groups, 3)]:
        for key, patch in patches.items():
            parts = parse_key(key, length)
            if not isinstance(patch, dict) or set(patch) - FIELDS:
                raise ValueError('独立配置含不支持的字段')
            for field in NESTED & patch.keys():
                if not isinstance(patch[field], dict):
                    raise ValueError('行为和禁言策略必须是对象')
                allowed = set(settings[field])
                if set(patch[field]) - allowed:
                    raise ValueError('行为或禁言策略包含未知字段')
            base = effective(settings, bot=scope_key(*parts[:2]))
            checked = normalize(merge(base, patch))
            normalized_patch = {}
            for field in patch:
                normalized_patch[field] = ({sub: checked[field][sub] for sub in patch[field]}
                                           if field in NESTED else checked[field])
            settings[name][key] = normalized_patch
    for key in bots:
        normalize(effective(settings, bot=key))
    # Validate descendants after parent changes, including inherited reply text.
    for key in groups:
        normalize(effective(settings, session=key))
    return settings


def import_legacy(payload, normalize):
    old = normalize(payload)
    groups = deepcopy(old.get('group_settings', {}))
    for session in old['session_rules'].keys() | old['session_mute_policies'].keys():
        groups[session] = group_overrides(old, session)
    return normalize({**old, 'session_rules': {}, 'session_mute_policies': {}, 'group_settings': groups})
