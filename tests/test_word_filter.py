import itertools
import unittest
from unittest.mock import Mock, patch

from word_filter import (
    RuleMatcher,
    find_cross_match,
    normalize_text,
    add_global_rule,
    add_global_word,
    add_session_word,
    make_group_session_key,
    normalize_settings,
    remove_global_rule,
    remove_global_word,
    remove_session_word,
    set_rule_behavior,
    update_rule,
)


class RuleMatcherTests(unittest.TestCase):
    def make_matcher(self, rules, case_sensitive=False, use_ac_automaton=True):
        return RuleMatcher(
            normalize_settings(
                {
                    "global_rules": rules,
                    "case_sensitive": case_sensitive,
                    "use_ac_automaton": use_ac_automaton,
                    "behavior": {"mode": "silent", "reply": ""},
                }
            )
        )

    def test_text_normalization_removes_formats_and_converts_fullwidth_ascii(self):
        self.assertEqual(normalize_text(None), "")
        self.assertEqual(
            normalize_text("ＡＢＣ\u3000x\u200b\u200c\u200d\u2060\ufeff\u00ad\u180e"),
            "ABC x",
        )
        self.assertEqual(normalize_text("A B\tC\n\u3000D", strip_spaces=True), "ABCD")

    def test_simple_rule_and_message_are_normalized(self):
        matcher = self.make_matcher([{"type": "simple", "pattern": " ＡＢＣ "}])
        self.assertEqual(matcher.find_match("xA\u200bBCy").matched_rule["pattern"], "ABC")
        stripped = RuleMatcher(normalize_settings({
            "strip_spaces": True,
            "global_rules": [{"type": "simple", "pattern": "A B"}],
        }))
        self.assertIsNotNone(stripped.find_match("A\tB").matched_rule)

    def test_regex_preserves_spaces_while_still_normalizing_text(self):
        matcher = RuleMatcher(normalize_settings({
            "strip_spaces": True,
            "global_rules": [{"type": "regex", "pattern": r"foo.*bar"}],
        }))
        self.assertIsNotNone(matcher.find_match("f\u200boo bar").matched_rule)
        self.assertIsNotNone(matcher.find_match("ｆｏｏ bar").matched_rule)

    def test_strip_symbols_matches_unicode_punctuation_and_symbols(self):
        text = '色.？”¥）図、图'
        for use_ac in (False, True):
            with self.subTest(use_ac=use_ac):
                settings = normalize_settings({
                    "strip_symbols": True, "use_ac_automaton": use_ac,
                    "global_rules": [{"type": "simple", "pattern": "色図图"}],
                })
                matcher = RuleMatcher(settings)
                self.assertIsNotNone(matcher.find_match(text).matched_rule)
                self.assertIsNone(matcher.find_match("色 図图").matched_rule)
                self.assertEqual(normalize_text("色.？”¥）图", strip_symbols=True), "色图")
                self.assertIsNotNone(matcher.find_match("色❤️図、图").matched_rule)
                settings["strip_spaces"] = True
                self.assertIsNotNone(RuleMatcher(settings).find_match("色 🐱 図 图").matched_rule)
                settings["normalize_enabled"] = False
                self.assertIsNone(RuleMatcher(settings).find_match(text).matched_rule)
                settings["normalize_enabled"] = True
                settings["strip_symbols"] = False
                self.assertIsNone(RuleMatcher(settings).find_match(text).matched_rule)

    def test_strip_symbols_preserves_regex_and_validates_rules(self):
        matcher = RuleMatcher(normalize_settings({
            "strip_symbols": True,
            "global_rules": [{"type": "regex", "pattern": r"色[.?]图"}],
        }))
        self.assertIsNotNone(matcher.find_match("色.图").matched_rule)
        self.assertIsNotNone(matcher.find_match("色？图").matched_rule)
        self.assertIsNone(matcher.find_match("色图").matched_rule)
        with self.assertRaisesRegex(ValueError, "归一化后不能为空"):
            normalize_settings({"strip_symbols": True, "global_rules": [{"type": "simple", "pattern": "!?¥"}]})
        with self.assertRaisesRegex(ValueError, "重复"):
            normalize_settings({"strip_symbols": True, "global_rules": [
                {"type": "simple", "pattern": "色图"}, {"type": "simple", "pattern": "色.图"},
            ]})
        settings = normalize_settings({"strip_symbols": True, "global_rules": [{"type": "simple", "pattern": "色图"}]})
        self.assertEqual(remove_global_word(settings, "色。图")["global_rules"], [])

    def test_disabling_normalization_preserves_original_simple_text(self):
        matcher = RuleMatcher(normalize_settings({
            "normalize_enabled": False,
            "global_rules": [{"type": "simple", "pattern": "ABC"}],
        }))
        self.assertIsNone(matcher.find_match("ＡＢＣ").matched_rule)

    def test_simple_words_are_stripped_after_normalization_and_removable(self):
        with self.assertRaisesRegex(ValueError, "归一化后不能为空"):
            normalize_settings({
                "global_rules": [{"type": "simple", "pattern": "\u200b   \u200b"}],
            })

        global_settings = normalize_settings({
            "global_rules": [{"id": "global", "type": "simple", "pattern": "ABC"}],
        })
        self.assertEqual(
            remove_global_word(global_settings, "\u200bＡＢＣ\u200b")["global_rules"],
            [],
        )
        session_settings = normalize_settings({
            "session_rules": {
                "group": [{"id": "session", "type": "simple", "pattern": "ABC"}],
            },
        })
        self.assertEqual(
            remove_session_word(session_settings, "group", "\u200bＡＢＣ\u200b")["session_rules"],
            {},
        )

    def test_normalization_conflicts_are_explained(self):
        with self.assertRaisesRegex(ValueError, "归一化后与已有全局/本群规则重复"):
            normalize_settings({
                "global_rules": [{"type": "simple", "pattern": "敏感词"}],
                "session_rules": {"group": [{"type": "simple", "pattern": "敏\u200b感词"}]},
            })

    def test_whitelist_settings_validate_and_deduplicate_ids(self):
        settings = normalize_settings({
            "whitelist_groups": [" group-1 ", "group-1", "group-2"],
            "whitelist_users": ["user-1"],
        })
        self.assertEqual(settings["whitelist_groups"], ["group-1", "group-2"])
        self.assertEqual(settings["whitelist_users"], ["user-1"])
        for config in (
            {"whitelist_groups": "group-1"},
            {"whitelist_users": [""]},
            {"whitelist_users": [1]},
            {"whitelist_groups": ["x" * 257]},
        ):
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    normalize_settings(config)

    def test_split_settings_validate_types_and_ranges(self):
        self.assertEqual(normalize_settings({})["split_window_seconds"], 2.0)
        for config in (
            {"normalize_enabled": 1}, {"strip_spaces": 1}, {"strip_symbols": 1}, {"split_guard_enabled": 1},
            {"split_window_seconds": True}, {"split_window_seconds": 0.49},
            {"split_window_seconds": 10.1}, {"split_max_items": True},
            {"split_max_items": 1}, {"split_max_items": 11},
        ):
            with self.subTest(config=config):
                with self.assertRaises(ValueError):
                    normalize_settings(config)

    def test_cross_match_requires_a_real_message_boundary_and_ignores_regex(self):
        simple = {"type": "simple", "pattern": "敏感词"}
        regex_rule = {"type": "regex", "pattern": "敏感词"}
        self.assertIsNone(find_cross_match([simple], "敏感词", [3], True))
        self.assertEqual(find_cross_match([simple], "敏感词", [1, 3], True), simple)
        self.assertIsNone(find_cross_match([regex_rule], "敏感词", [1], True))
        self.assertEqual(
            find_cross_match([{"type": "simple", "pattern": "STRASSE"}], "straSSe", [3], False)["pattern"],
            "STRASSE",
        )

    def test_cached_cross_matcher_preserves_rule_priority_and_casefold_boundaries(self):
        settings = normalize_settings({
            "global_rules": [
                {"id": "suffix", "type": "simple", "pattern": "b"},
                {"id": "longer", "type": "simple", "pattern": "ab"},
                {"id": "later", "type": "simple", "pattern": "cd"},
                {"id": "regex", "type": "regex", "pattern": "ab"},
            ],
        })
        matcher = RuleMatcher(settings)
        match = matcher.find_cross_match("ab", [1])
        self.assertEqual((match.rule["id"], match.start, match.end), ("longer", 0, 2))
        self.assertIsNone(matcher.find_cross_match("ab", [2]))
        cross_automaton = matcher._cross_automaton
        self.assertEqual(matcher.find_cross_match("abcd", [1, 3]).rule["id"], "longer")
        self.assertIs(matcher._cross_automaton, cross_automaton)

        priority_settings = normalize_settings({
            "global_rules": [
                {"id": "later-position", "type": "simple", "pattern": "cd"},
                {"id": "earlier-position", "type": "simple", "pattern": "ab"},
            ],
        })
        priority_matcher = RuleMatcher(priority_settings)
        self.assertEqual(priority_matcher.find_cross_match("abcd", [1, 3]).rule["id"], "later-position")

        casefold_settings = normalize_settings({
            "global_rules": [{"id": "casefold", "type": "simple", "pattern": "SSE"}],
        })
        casefold_matcher = RuleMatcher(casefold_settings)
        match = casefold_matcher.find_cross_match("Straße", [5])
        self.assertEqual((match.rule["id"], match.start, match.end), ("casefold", 4, 7))
        partial = self.make_matcher([{"type": "simple", "pattern": "se"}])
        match = partial.find_cross_match("ße", [1])
        self.assertEqual((match.start, match.end), (1, 3))
        self.assertEqual(partial.find_cross_match("ße", [2], boundaries_casefolded=True), match)

    def test_simple_rule_matches_a_substring(self):
        matcher = self.make_matcher([{"type": "simple", "pattern": "广告"}])
        self.assertEqual(
            matcher.find_match("这是一条广告消息").matched_rule["pattern"], "广告"
        )

    def test_simple_rule_ignores_case_by_default(self):
        matcher = self.make_matcher([{"type": "simple", "pattern": "blocked"}])
        self.assertIsNotNone(matcher.find_match("BLOCKED").matched_rule)

    def test_simple_rule_can_match_case_sensitively(self):
        matcher = self.make_matcher(
            [{"type": "simple", "pattern": "blocked"}], case_sensitive=True
        )
        self.assertIsNone(matcher.find_match("BLOCKED").matched_rule)

    def test_simple_pattern_casefolding_for_both_matching_modes(self):
        for use_ac in (True, False):
            with self.subTest(use_ac_automaton=use_ac):
                matcher = self.make_matcher(
                    [{"type": "simple", "pattern": "Straße"}],
                    use_ac_automaton=use_ac,
                )
                self.assertEqual(
                    matcher.find_match("STRASSE").matched_rule["pattern"], "Straße"
                )
                sensitive = self.make_matcher(
                    [{"type": "simple", "pattern": "Straße"}],
                    case_sensitive=True,
                    use_ac_automaton=use_ac,
                )
                self.assertIsNone(sensitive.find_match("STRASSE").matched_rule)
                self.assertIsNotNone(sensitive.find_match("Straße").matched_rule)

    def test_regex_rule_matches_and_respects_case_option(self):
        insensitive = self.make_matcher([{"type": "regex", "pattern": r"bad\d+"}])
        self.assertIsNotNone(insensitive.find_match("BAD123").matched_rule)
        sensitive = self.make_matcher(
            [{"type": "regex", "pattern": r"bad\d+"}], case_sensitive=True
        )
        self.assertIsNone(sensitive.find_match("BAD123").matched_rule)

    def test_invalid_regex_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "无效的正则表达式"):
            self.make_matcher([{"type": "regex", "pattern": "("}])

    def test_regex_whitespace_is_preserved(self):
        matcher = self.make_matcher([{"type": "regex", "pattern": " foo "}])
        self.assertIsNotNone(matcher.find_match("x foo y").matched_rule)
        self.assertIsNone(matcher.find_match("xfooy").matched_rule)

    def test_pathological_regex_times_out(self):
        matcher = self.make_matcher([{"type": "regex", "pattern": r"(a+)+$"}])
        result = matcher.find_match("a" * 5000 + "!")
        self.assertIsNone(result.matched_rule)
        self.assertIn("(a+)+$", result.timed_out_patterns)

    def test_budget_exhaustion_does_not_report_completed_regexes(self):
        matcher = self.make_matcher([
            {"type": "regex", "pattern": "first"},
            {"type": "regex", "pattern": "second"},
            {"type": "regex", "pattern": "third"},
        ])
        first = Mock()
        first.search.return_value = None
        matcher._regex_rules[0] = (matcher._regex_rules[0][0], first)
        with patch("word_filter.monotonic", side_effect=[0, 0.001, 0.1]):
            result = matcher.find_match("message")
        first.search.assert_called_once()
        self.assertEqual(result.timed_out_patterns, ("second", "third"))

    def test_global_duplicates_are_rejected_after_case_change(self):
        settings = normalize_settings({"case_sensitive": True, "global_rules": [
            {"type": "simple", "pattern": "abc"},
            {"type": "simple", "pattern": "ABC"},
        ]})
        with self.assertRaisesRegex(ValueError, "全局规则.*重复"):
            normalize_settings({**settings, "case_sensitive": False})
        repaired = remove_global_word(settings, "abc")
        self.assertEqual(len(normalize_settings({**repaired, "case_sensitive": False})["global_rules"]), 1)

    def test_case_change_reports_conflicting_session(self):
        settings = normalize_settings({
            "case_sensitive": True,
            "global_rules": [{"type": "simple", "pattern": "abc"}],
            "session_rules": {"group": [{"type": "simple", "pattern": "ABC"}]},
        })
        with self.assertRaisesRegex(ValueError, "group.*ABC.*删除"):
            normalize_settings({**settings, "case_sensitive": False})

    def test_regex_timeout_budget_is_configurable_and_bounded(self):
        settings = normalize_settings({"regex_timeout_ms": 125})
        self.assertEqual(settings["regex_timeout_ms"], 125)
        matcher = RuleMatcher(settings)
        self.assertEqual(matcher.regex_timeout_seconds, 0.125)
        for budget in [True, 0, 1001, 1.5, "50"]:
            with self.subTest(budget=budget):
                with self.assertRaisesRegex(ValueError, "正则匹配时间预算"):
                    normalize_settings({"regex_timeout_ms": budget})

    def test_rule_behavior_override_is_preserved(self):
        settings = add_global_rule(
            normalize_settings({}),
            "blocked",
            behavior={"mode": "mute", "mute_duration": 90},
        )
        rule = settings["global_rules"][0]
        self.assertEqual(rule["behavior"], {"mode": "mute", "mute_duration": 90})
        self.assertEqual(RuleMatcher(settings).find_match("blocked").matched_rule, rule)

    def test_rule_mute_duration_is_validated(self):
        for duration in [True, 0, 2_592_001, 1.5, "60"]:
            with self.subTest(duration=duration):
                with self.assertRaisesRegex(ValueError, "禁言时长"):
                    add_global_rule(
                        normalize_settings({}),
                        "blocked",
                        behavior={"mode": "mute", "mute_duration": duration},
                    )

    def test_rule_reply_behavior_requires_global_reply_text(self):
        with self.assertRaisesRegex(ValueError, "请先设置全局提示内容"):
            add_global_rule(
                normalize_settings({}), "blocked", behavior={"mode": "reply"}
            )

    def test_rule_specific_reply_is_independent_and_validated(self):
        settings = add_global_rule(
            normalize_settings({}), "blocked", behavior={"mode": "reply", "reply": "独立提示"}
        )
        rule = settings["global_rules"][0]
        self.assertEqual(rule["behavior"]["reply"], "独立提示")
        self.assertEqual(settings["behavior"]["reply"], "")
        for reply in ("", "  ", "x" * 1001, None):
            with self.subTest(reply=reply):
                with self.assertRaisesRegex(ValueError, "单条提示内容"):
                    set_rule_behavior(settings, rule["id"], {"mode": "reply", "reply": reply})
        with self.assertRaisesRegex(ValueError, "只有回复行为"):
            set_rule_behavior(settings, rule["id"], {"mode": "kick", "reply": "提示"})
        with self.assertRaisesRegex(ValueError, "请先设置全局提示内容"):
            set_rule_behavior(settings, rule["id"], {"mode": "reply"})

    def test_set_rule_behavior_updates_only_selected_rule_and_supports_inheritance(self):
        settings = normalize_settings({
            "behavior": {"mode": "kick"},
            "global_rules": [
                {"id": "simple", "type": "simple", "pattern": "bad"},
                {"id": "regex", "type": "regex", "pattern": r"spam\d+"},
            ],
            "session_rules": {"group": [{"id": "session", "type": "simple", "pattern": "local"}]},
        })
        updated = set_rule_behavior(settings, "regex", {"mode": "mute", "mute_duration": 90})
        updated = set_rule_behavior(updated, "session", {"mode": "reply", "reply": "群提示"})
        self.assertNotIn("behavior", settings["global_rules"][1])
        self.assertNotIn("behavior", updated["global_rules"][0])
        self.assertEqual(updated["global_rules"][1]["behavior"], {"mode": "mute", "mute_duration": 90})
        self.assertEqual(updated["session_rules"]["group"][0]["behavior"]["reply"], "群提示")
        inherited = set_rule_behavior(updated, "regex", None)
        self.assertNotIn("behavior", inherited["global_rules"][1])
        self.assertEqual(inherited["behavior"]["mode"], "kick")
        with self.assertRaisesRegex(ValueError, "未找到"):
            set_rule_behavior(settings, "missing", {"mode": "silent"})
        with self.assertRaisesRegex(ValueError, "ID 无效"):
            set_rule_behavior(settings, None, {"mode": "silent"})

    def test_automaton_building_follows_manual_toggle(self):
        rules = [{"type": "simple", "pattern": "blocked"}]
        enabled = self.make_matcher(rules, use_ac_automaton=True)
        disabled = self.make_matcher(rules, use_ac_automaton=False)
        self.assertIsNotNone(enabled._automaton)
        self.assertIsNone(disabled._automaton)
        self.assertIsNotNone(enabled.find_match("blocked").matched_rule)
        self.assertIsNotNone(disabled.find_match("blocked").matched_rule)

    def test_automaton_is_disabled_by_default_but_explicit_setting_is_preserved(self):
        self.assertFalse(normalize_settings({})["use_ac_automaton"])
        self.assertTrue(normalize_settings({"use_ac_automaton": True})["use_ac_automaton"])

    def test_automaton_finds_suffix_and_overlapping_rules(self):
        rules = [
            {"type": "simple", "pattern": word}
            for word in ["he", "she", "his", "hers", "her", "ers", "is", "s"]
        ]
        matcher = self.make_matcher(rules)
        self.assertIsNotNone(matcher.find_match("ushers").matched_rule)

    def test_automaton_preserves_rule_order_and_behavior(self):
        cases = [
            (["later", "earlier"], "earlier later"),
            (["she", "he"], "she"),
            (["hers", "he"], "hers"),
            (["Straße", "ss"], "STRASSE"),
        ]
        for patterns, message in cases:
            with self.subTest(patterns=patterns):
                settings = normalize_settings({
                    "use_ac_automaton": True,
                    "global_rules": [
                        {"type": "simple", "pattern": patterns[0],
                         "behavior": {"mode": "kick"}},
                        {"type": "simple", "pattern": patterns[1],
                         "behavior": {"mode": "silent"}},
                    ],
                })
                enabled = RuleMatcher(settings).find_match(message).matched_rule
                settings["use_ac_automaton"] = False
                disabled = RuleMatcher(settings).find_match(message).matched_rule
                self.assertEqual(enabled, disabled)
                self.assertEqual(enabled["pattern"], patterns[0])
                self.assertEqual(enabled["behavior"]["mode"], "kick")

    def test_global_simple_rules_precede_session_and_regex_rules(self):
        settings = normalize_settings({
            "global_rules": [
                {"type": "regex", "pattern": "local.*"},
                {"type": "simple", "pattern": "global"},
            ],
            "session_rules": {"group": [{"type": "simple", "pattern": "local"}]},
        })
        for enabled in (False, True):
            settings["use_ac_automaton"] = enabled
            matcher = RuleMatcher(settings, settings["session_rules"]["group"])
            self.assertEqual(matcher.find_match("local global").matched_rule["pattern"], "global")

    def test_automaton_and_sequential_matching_agree_for_overlaps(self):
        patterns = ["a", "b", "aa", "ab", "ba", "bb"]
        messages = ["".join(chars) for length in range(5)
                    for chars in itertools.product("ab", repeat=length)]
        for first, second in itertools.permutations(patterns, 2):
            settings = normalize_settings({"global_rules": [
                {"type": "simple", "pattern": first},
                {"type": "simple", "pattern": second},
            ]})
            settings["use_ac_automaton"] = True
            automaton = RuleMatcher(settings)
            settings["use_ac_automaton"] = False
            sequential = RuleMatcher(settings)
            for message in messages:
                self.assertEqual(
                    automaton.find_match(message), sequential.find_match(message),
                    (first, second, message),
                )

    def test_new_rules_default_to_silent_even_with_global_behavior(self):
        settings = normalize_settings({"behavior": {"mode": "kick"}})
        settings = add_global_rule(settings, "global")
        settings = add_global_rule(settings, "regex.*", "regex")
        settings = add_session_word(settings, "group", "local")
        self.assertEqual(settings["global_rules"][0]["behavior"], {"mode": "silent"})
        self.assertEqual(settings["global_rules"][1]["behavior"], {"mode": "silent"})
        self.assertEqual(settings["session_rules"]["group"][0]["behavior"], {"mode": "silent"})

    def test_regex_is_not_added_to_automaton(self):
        rules = [{"type": "simple", "pattern": f"word{i}"} for i in range(7)]
        rules.append({"type": "regex", "pattern": r"regex\d+"})
        matcher = self.make_matcher(rules)
        self.assertIsNotNone(matcher._automaton)
        self.assertEqual(len(matcher._simple_rules), 7)
        self.assertEqual(len(matcher._regex_rules), 1)
        self.assertIsNotNone(matcher.find_match("regex123").matched_rule)

    def test_settings_validate_and_require_reply_text(self):
        with self.assertRaisesRegex(ValueError, "提示内容不能为空"):
            normalize_settings(
                {
                    "global_rules": [],
                    "behavior": {"mode": "reply", "reply": "  "},
                }
            )

    def test_all_post_match_behavior_modes_are_supported(self):
        modes = [
            "silent",
            "reply",
            "recall",
            "mute",
            "kick",
            "recall_mute_kick",
        ]
        for mode in modes:
            with self.subTest(mode=mode):
                settings = normalize_settings(
                    {
                        "behavior": {
                            "mode": mode,
                            "reply": "提示" if mode == "reply" else "",
                        }
                    }
                )
                self.assertEqual(settings["behavior"]["mode"], mode)
                self.assertEqual(settings["behavior"]["mute_duration"], 600)

    def test_mute_duration_must_be_a_bounded_integer(self):
        for duration in [True, 0, 2_592_001, 1.5, "600"]:
            with self.subTest(duration=duration):
                with self.assertRaisesRegex(ValueError, "禁言时长"):
                    normalize_settings(
                        {"behavior": {"mode": "mute", "mute_duration": duration}}
                    )

    def test_malformed_rule_type_returns_validation_error(self):
        with self.assertRaisesRegex(ValueError, "作用域不支持"):
            normalize_settings({"global_rules": [{"type": [], "pattern": "x"}]})

    def test_unknown_settings_fields_are_rejected(self):
        for field in ("rules", "blocked_words", "unexpected"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, "不支持的字段"):
                    normalize_settings({field: []})

    def test_group_session_key_is_cached(self):
        make_group_session_key.cache_clear()
        first = make_group_session_key("onebot", "bot", "group")
        second = make_group_session_key("onebot", "bot", "group")
        self.assertIs(first, second)
        self.assertEqual(make_group_session_key.cache_info().hits, 1)

    def test_session_rules_are_isolated_by_group_and_bot(self):
        first = make_group_session_key("onebot", "bot-a", "group-1")
        another_group = make_group_session_key("onebot", "bot-a", "group-2")
        another_bot = make_group_session_key("onebot", "bot-b", "group-1")
        self.assertNotEqual(first, another_group)
        self.assertNotEqual(first, another_bot)

    def test_global_and_same_session_rules_cannot_duplicate(self):
        settings = normalize_settings(
            {"global_rules": [{"type": "simple", "pattern": "blocked"}]}
        )
        with self.assertRaisesRegex(ValueError, "已存在"):
            add_session_word(settings, "group-a", "BLOCKED")
        with self.assertRaisesRegex(ValueError, "已存在"):
            add_global_word(settings, "BLOCKED")

    def test_global_rule_merges_sessions_without_mutating_input(self):
        settings = normalize_settings({
            "session_rules": {
                "group-a": [
                    {"type": "simple", "pattern": "广告", "behavior": {"mode": "kick"}},
                    {"type": "simple", "pattern": "other"},
                ],
                "group-b": [{"type": "simple", "pattern": "广告", "behavior": {"mode": "mute"}}],
                "group-c": [{"type": "simple", "pattern": "unrelated"}],
            },
        })
        updated = add_global_rule(settings, "广告", behavior={"mode": "silent"})
        self.assertEqual(len(settings["session_rules"]["group-a"]), 2)
        self.assertIn("group-b", settings["session_rules"])
        self.assertEqual([r["pattern"] for r in updated["session_rules"]["group-a"]], ["other"])
        self.assertNotIn("group-b", updated["session_rules"])
        self.assertEqual(updated["session_rules"]["group-c"], settings["session_rules"]["group-c"])
        for session in ("group-a", "group-b", "group-c"):
            matched = RuleMatcher(updated, updated["session_rules"].get(session, [])).find_match("广告").matched_rule
            self.assertEqual(matched["behavior"]["mode"], "silent")
        self.assertNotIn("group-b", remove_global_word(updated, "广告")["session_rules"])

    def test_global_merge_respects_case(self):
        for case_sensitive in (False, True):
            settings = normalize_settings({
                "case_sensitive": case_sensitive,
                "session_rules": {
                    "group-a": [{"type": "simple", "pattern": "blocked"}],
                    "group-b": [{"type": "simple", "pattern": "BLOCKED"}],
                },
            })
            updated = add_global_word(settings, "BLOCKED")
            self.assertNotIn("group-b", updated["session_rules"])
            self.assertEqual("group-a" in updated["session_rules"], case_sensitive)

    def test_regex_and_simple_rules_with_same_pattern_are_distinct(self):
        for case_sensitive in (False, True):
            for automaton in (False, True):
                with self.subTest(case_sensitive=case_sensitive, automaton=automaton):
                    settings = normalize_settings({
                        "case_sensitive": case_sensitive, "use_ac_automaton": automaton,
                        "session_rules": {"group": [{"id": "local", "type": "simple", "pattern": "^foo$"}]},
                    })
                    updated = add_global_rule(settings, "^foo$", "regex")
                    self.assertEqual(updated["session_rules"], settings["session_rules"])
                    matcher = RuleMatcher(updated, updated["session_rules"]["group"])
                    self.assertEqual(matcher.find_match("x^foo$y").matched_rule["id"], "local")
                    self.assertEqual(matcher.find_match("foo").matched_rule["type"], "regex")
                    updated = add_global_word(normalize_settings({}), "^foo$")
                    updated = add_global_rule(updated, "^foo$", "regex")
                    self.assertEqual(len(normalize_settings(updated)["global_rules"]), 2)
                    with self.assertRaisesRegex(ValueError, "已存在"):
                        add_global_rule(updated, "^foo$", "regex")
                    self.assertEqual(remove_global_rule(updated, "^foo$", "regex")["global_rules"][0]["type"], "simple")
                    self.assertEqual(remove_global_word(updated, "^foo$")["global_rules"][0]["type"], "regex")
                    self.assertEqual(add_session_word(add_global_rule(normalize_settings({}), "^foo$", "regex"), "group", "^foo$")["session_rules"]["group"][0]["type"], "simple")

    def test_update_preserves_other_rules_and_rejects_conflicts(self):
        settings = normalize_settings({
            "global_rules": [
                {"id": "first", "type": "regex", "pattern": "local"},
                {"id": "second", "type": "simple", "pattern": "other"},
            ],
            "session_rules": {
                "group-a": [{"id": "a", "type": "simple", "pattern": "local", "behavior": {"mode": "kick"}}],
                "group-b": [{"id": "b", "type": "simple", "pattern": "local"}],
            },
        })
        updated = update_rule(settings, "first", "local", "regex", {"mode": "mute"})
        self.assertEqual(updated["session_rules"], settings["session_rules"])
        self.assertEqual([rule["id"] for rule in updated["global_rules"]], ["first", "second"])
        self.assertEqual(updated["global_rules"][0]["behavior"], {"mode": "mute"})
        merged = update_rule(settings, "first", "local", "simple", None)
        self.assertEqual(merged["session_rules"], {})
        self.assertEqual([rule["id"] for rule in merged["global_rules"]], ["first", "second"])
        self.assertNotIn("behavior", merged["global_rules"][0])
        with self.assertRaisesRegex(ValueError, "重复"):
            update_rule(settings, "first", "other", "simple", None)
        with self.assertRaisesRegex(ValueError, "重复"):
            update_rule(settings, "a", "other", "simple", None)
        self.assertEqual(settings["session_rules"]["group-a"][0]["behavior"], {"mode": "kick"})
        updated = update_rule(settings, "a", " changed ", "simple", None)
        self.assertEqual(updated["session_rules"]["group-a"][0], {"id": "a", "type": "simple", "pattern": "changed"})
        self.assertEqual(updated["session_rules"]["group-b"], settings["session_rules"]["group-b"])

    def test_update_global_simple_merges_same_words_like_add(self):
        for case_sensitive in (False, True):
            for automaton in (False, True):
                with self.subTest(case_sensitive=case_sensitive, automaton=automaton):
                    settings = normalize_settings({
                        "case_sensitive": case_sensitive,
                        "use_ac_automaton": automaton,
                        "global_rules": [
                            {"id": "first", "type": "simple", "pattern": "广告"},
                            {"id": "second", "type": "simple", "pattern": "other"},
                        ],
                        "session_rules": {
                            "a": [{"id": "a", "type": "simple", "pattern": "Word", "behavior": {"mode": "kick"}},
                                  {"id": "keep", "type": "simple", "pattern": "keep"}],
                            "b": [{"id": "b", "type": "simple", "pattern": "word"}],
                        },
                    })
                    updated = update_rule(settings, "first", " Word ", "simple", {"mode": "mute"})
                    self.assertEqual([r["id"] for r in updated["global_rules"]], ["first", "second"])
                    self.assertEqual(updated["global_rules"][0]["pattern"], "Word")
                    self.assertEqual([r["id"] for r in updated["session_rules"]["a"]], ["keep"])
                    self.assertEqual("b" in updated["session_rules"], case_sensitive)
                    self.assertEqual(len(settings["session_rules"]["a"]), 2)
                    matcher = RuleMatcher(updated, updated["session_rules"]["a"])
                    self.assertEqual(matcher.find_match("Word").matched_rule["behavior"], {"mode": "mute"})
                    added = add_global_rule(remove_global_word(settings, "广告"), " Word ", behavior={"mode": "mute"})
                    self.assertEqual(updated["session_rules"], added["session_rules"])
                    with self.assertRaisesRegex(ValueError, "提示"):
                        update_rule(settings, "first", "Word", "simple", {"mode": "reply"})
                    self.assertEqual(len(settings["session_rules"]["a"]), 2)

    def test_global_merge_applies_limit_after_removing_duplicates(self):
        settings = normalize_settings({"session_rules": {
            "group": [{"type": "simple", "pattern": f"word-{i}"} for i in range(500)]
        }})
        merged = add_global_word(settings, "word-0")
        self.assertEqual(len(merged["session_rules"]["group"]), 499)
        with self.assertRaisesRegex(ValueError, "总数不能超过"):
            add_global_word(settings, "new")
        self.assertEqual(len(settings["session_rules"]["group"]), 500)

    def test_session_words_can_repeat_in_different_groups(self):
        first = make_group_session_key("onebot", "bot", "group-a")
        second = make_group_session_key("onebot", "bot", "group-b")
        settings = add_session_word(normalize_settings({}), first, "blocked")
        settings = add_session_word(settings, second, "blocked")
        self.assertIn(first, settings["session_rules"])
        self.assertIn(second, settings["session_rules"])

    def test_matcher_combines_global_and_current_session_rules(self):
        settings = normalize_settings(
            {"global_rules": [{"type": "simple", "pattern": "global"}]}
        )
        settings = add_session_word(settings, "group-a", "local")
        matcher = RuleMatcher(settings, settings["session_rules"]["group-a"])
        self.assertIsNotNone(matcher.find_match("global hit").matched_rule)
        self.assertIsNotNone(matcher.find_match("local hit").matched_rule)
        self.assertIsNone(matcher.find_match("other hit").matched_rule)

    def test_add_and_remove_global_and_session_rules(self):
        settings = add_global_word(normalize_settings({}), "global")
        settings = add_session_word(settings, "group", "local")
        settings = remove_global_word(settings, "global")
        settings = remove_session_word(settings, "group", "local")
        self.assertEqual(settings["global_rules"], [])
        self.assertEqual(settings["session_rules"], {})

    def test_session_scope_rejects_regular_expressions(self):
        with self.assertRaisesRegex(ValueError, "作用域不支持"):
            normalize_settings(
                {
                    "session_rules": {
                        "group": [{"type": "regex", "pattern": "blocked"}]
                    }
                }
            )

    def test_regex_escape_case_is_not_normalized_as_duplicate(self):
        settings = normalize_settings(
            {"global_rules": [{"type": "regex", "pattern": r"\D+"}]}
        )
        updated = add_global_word(settings, r"\d+")
        self.assertEqual(len(updated["global_rules"]), 2)

    def test_total_rule_limit_includes_all_scopes(self):
        rules = [
            {"type": "simple", "pattern": f"word-{index}"}
            for index in range(500)
        ]
        with self.assertRaisesRegex(ValueError, "总数不能超过"):
            normalize_settings(
                {
                    "global_rules": rules,
                    "session_rules": {
                        "group": [{"type": "simple", "pattern": "session-word"}]
                    },
                }
            )


if __name__ == "__main__":
    unittest.main()
