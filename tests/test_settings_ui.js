const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const test = require("node:test");

class Element {
  constructor(tagName) {
    this.tagName = tagName;
    this.children = [];
    this.listeners = {};
    this.value = "";
    this.hidden = false;
    this.disabled = false;
    this.textContent = "";
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; this.textContent = ""; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  async dispatch(name) {
    if (name === "click" && this.disabled) return;
    await this.listeners[name]({ preventDefault() {} });
  }
}

const clone = (value) => JSON.parse(JSON.stringify(value));
const info = (row) => row.children[0].children[0];
const actions = (row) => row.children[0].children[1].children;
const editor = (row) => row.children[1];
const control = (label) => label.children[1];
const behaviorControl = (behavior, index) => control(behavior.children[index]);
let setupSequence = 0;

async function setup(count = 11, supportsActions = true) {
  const ids = ["status", "behavior", "mute-duration-field", "action-platform-status", "use-ac", "case-sensitive", "normalize-enabled", "strip-spaces", "split-guard-enabled", "split-window-seconds", "split-max-items", "whitelist-groups", "whitelist-users", "regex-timeout", "reply", "mute-duration", "save", "get-source", "session-select", "session-platform", "session-bot", "session-group", "global-add-type", "mute-policy-section", "mute-policy-session-select", "mute-policy-bot", "mute-policy-group", "mute-policy-save", "mute-policy-status"];
  ids.push("mute-policy-enabled", "mute-tiers", "mute-kick-count", "mute-kick-days", "mute-leave-cleanup-field", "mute-leave-cleanup-enabled", "mute-leave-cleanup-hours");
  for (const scope of ["global", "session"]) {
    for (const suffix of ["rules", "add-form", "add", "add-pattern", "add-status", "add-behavior", "prev", "next", "page", "list-status"]) ids.push(`${scope}-${suffix}`);
  }
  const elements = Object.fromEntries(ids.map((id) => [id, new Element("div")]));
  elements["global-add-type"].value = "simple";
  global.document = {
    getElementById: (id) => {
      assert.ok(elements[id], `missing fake element ${id}`);
      return elements[id];
    },
    createElement: (tag) => new Element(tag),
  };
  const sessionKey = JSON.stringify(["aiocqhttp", "bot", "group"]);
  const settings = {
    global_rules: Array.from({ length: count }, (_, i) => ({ id: `g${i}`, type: "simple", pattern: `global-${i}`, behavior: { mode: "silent" } })),
    session_rules: count ? { [sessionKey]: Array.from({ length: count }, (_, i) => ({ id: `s${i}`, type: "simple", pattern: `session-${i}`, behavior: { mode: "silent" } })) } : {},
    session_mute_policies: {
      [sessionKey]: {
        enabled: false,
        tiers: [{ count: 2, duration: 1200 }, { count: 3, duration: 3600 }],
        kick_count: 0, kick_days: 0, leave_cleanup_enabled: false, leave_cleanup_hours: 24,
      },
      [JSON.stringify(["aiocqhttp", "bot-2", "group-2"])]: {
        enabled: true,
        tiers: [{ count: 5, duration: 900 }],
        kick_count: 6, kick_days: 7, leave_cleanup_enabled: true, leave_cleanup_hours: 48,
      },
    },
    use_ac_automaton: false,
    case_sensitive: false,
    normalize_enabled: true,
    strip_spaces: false,
    split_guard_enabled: false,
    split_window_seconds: 2,
    split_max_items: 5,
    whitelist_groups: ["allow-group"],
    whitelist_users: ["allow-user"],
    regex_timeout_ms: 50,
    behavior: { mode: "silent", reply: "全局提示", mute_duration: 600 },
  };
  const calls = [];
  let rejectNext = false;
  let nextId = 0;
  const findRule = (id) => {
    const lists = [settings.global_rules, ...Object.values(settings.session_rules)];
    for (const list of lists) {
      const index = list.findIndex((rule) => rule.id === id);
      if (index >= 0) return [list, index];
    }
    throw new Error("规则已删除");
  };
  global.window = {
    AstrBotPluginView: {
      ready: async () => {},
      apiGet: async () => ({ ...clone(settings), supports_onebot_actions: supportsActions }),
      apiPost: async (route, payload) => {
        calls.push({ route, payload: clone(payload) });
        if (rejectNext) { rejectNext = false; throw new Error("规则操作失败"); }
        if (route === "rules/add") {
          const rule = { id: `new${nextId++}`, type: payload.type, pattern: payload.pattern };
          if (payload.behavior !== null) rule.behavior = clone(payload.behavior);
          if (payload.scope === "global") settings.global_rules.push(rule);
          else {
            const key = JSON.stringify([payload.platform, payload.bot_id, payload.group_id]);
            (settings.session_rules[key] ??= []).push(rule);
          }
          return { saved: true, settings: clone(settings), rule_id: rule.id, merge_info: "" };
        }
        if (route === "rules/update") {
          const [list, index] = findRule(payload.id);
          const rule = { id: payload.id, type: payload.type, pattern: payload.pattern };
          if (payload.behavior !== null) rule.behavior = clone(payload.behavior);
          list[index] = rule;
          return { saved: true, settings: clone(settings), merge_info: "" };
        }
        if (route === "rules/delete") {
          const [list, index] = findRule(payload.id);
          list.splice(index, 1);
          for (const [key, rules] of Object.entries(settings.session_rules)) if (!rules.length) delete settings.session_rules[key];
          return { saved: true, settings: clone(settings) };
        }
        if (route === "rules/mute-policy") {
          const key = JSON.stringify([payload.platform, payload.bot_id, payload.group_id]);
          settings.session_mute_policies[key] = clone(payload.policy);
          return { saved: true, settings: clone(settings) };
        }
        if (route === "rules/save") return { saved: true, settings: clone(settings) };
        throw new Error(`unexpected route ${route}`);
      },
    },
  };
  const source = await fs.readFile(path.join(__dirname, "..", "views", "settings", "app.js"), "utf8");
  await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}#${count}-${setupSequence++}`);
  return { elements, settings, sessionKey, calls, failNext: () => { rejectNext = true; } };
}

test("create, paginate, edit and delete rules without losing unrelated drafts", async () => {
  const { elements: e, settings, sessionKey, calls, failNext } = await setup();
  assert.equal(e["global-rules"].children.length, 10);
  assert.equal(e["session-rules"].children.length, 10);
  assert.match(e["global-page"].textContent, /第 1 \/ 2 页 · 共 11 条/);
  assert.equal(e["global-prev"].disabled, true);
  assert.equal(e["global-next"].disabled, false);

  const firstGlobal = e["global-rules"].children[0];
  await actions(firstGlobal)[0].dispatch("click");
  const globalEditor = editor(firstGlobal);
  assert.equal(globalEditor.hidden, false);
  control(globalEditor.children[1]).value = "修改草稿";
  e.reply.value = "未保存的全局设置";
  await e["global-next"].dispatch("click");
  assert.equal(e["global-rules"].children.length, 1);
  assert.match(e["session-page"].textContent, /第 1 \/ 2/);
  await e["global-prev"].dispatch("click");
  assert.equal(editor(e["global-rules"].children[0]), globalEditor);
  assert.equal(control(globalEditor.children[1]).value, "修改草稿");

  const globalBehavior = e["global-add-behavior"].children[0];
  behaviorControl(globalBehavior, 0).value = "reply";
  await behaviorControl(globalBehavior, 0).dispatch("change");
  assert.equal(globalBehavior.children[1].hidden, false);
  behaviorControl(globalBehavior, 1).value = "独立提示";
  e["global-add-type"].value = "regex";
  e["global-add-pattern"].value = " foo ";
  await e["global-add-form"].dispatch("submit");
  assert.deepEqual(calls.at(-1), { route: "rules/add", payload: { scope: "global", type: "regex", pattern: " foo ", behavior: { mode: "reply", reply: "独立提示" } } });
  assert.equal(e["global-add-pattern"].value, "");
  assert.match(e["global-page"].textContent, /第 2 \/ 2 页 · 共 12 条/);
  assert.equal(info(e["global-rules"].children[1]).children[1].textContent, " foo ");
  assert.equal(e.reply.value, "未保存的全局设置");
  await e["global-prev"].dispatch("click");
  assert.equal(editor(e["global-rules"].children[0]), globalEditor);

  control(globalEditor.children[0]).value = "regex";
  const editBehavior = globalEditor.children[2];
  behaviorControl(editBehavior, 0).value = "mute";
  await behaviorControl(editBehavior, 0).dispatch("change");
  behaviorControl(editBehavior, 2).value = "0";
  await globalEditor.children[3].children[0].dispatch("click");
  assert.match(e["global-list-status"].textContent, /禁言时长/);
  behaviorControl(editBehavior, 2).value = "90";
  await globalEditor.children[3].children[0].dispatch("click");
  assert.deepEqual(calls.at(-1), { route: "rules/update", payload: { id: "g0", type: "regex", pattern: "修改草稿", behavior: { mode: "mute", mute_duration: 90 } } });
  assert.equal(info(e["global-rules"].children[0]).children[1].textContent, "修改草稿");
  assert.match(info(e["global-rules"].children[0]).children[2].textContent, /禁言/);

  e["session-select"].value = sessionKey;
  await e["session-select"].dispatch("change");
  assert.equal(e["session-platform"].value, "aiocqhttp");
  assert.equal(e["session-bot"].value, "bot");
  assert.equal(e["session-group"].value, "group");
  const sessionBehavior = e["session-add-behavior"].children[0];
  behaviorControl(sessionBehavior, 0).value = "mute";
  behaviorControl(sessionBehavior, 2).value = "60";
  e["session-add-pattern"].value = "新群词";
  await e["session-add-form"].dispatch("submit");
  assert.deepEqual(calls.at(-1), { route: "rules/add", payload: { scope: "session", type: "simple", pattern: "新群词", platform: "aiocqhttp", bot_id: "bot", group_id: "group", behavior: { mode: "mute", mute_duration: 60 } } });
  assert.match(e["session-page"].textContent, /第 2 \/ 2 页 · 共 12 条/);
  assert.match(info(e["session-rules"].children[1]).children[0].textContent, /群 group/);
  await e["session-prev"].dispatch("click");
  const sessionRow = e["session-rules"].children[0];
  await actions(sessionRow)[0].dispatch("click");
  const sessionEditor = editor(sessionRow);
  control(sessionEditor.children[0]).value = "群词修改";
  behaviorControl(sessionEditor.children[1], 0).value = "inherit";
  failNext();
  await sessionEditor.children[2].children[0].dispatch("click");
  assert.equal(e["session-list-status"].textContent, "规则操作失败");
  assert.equal(control(sessionEditor.children[0]).value, "群词修改");
  await sessionEditor.children[2].children[0].dispatch("click");
  assert.deepEqual(calls.at(-1), { route: "rules/update", payload: { id: "s0", type: "simple", pattern: "群词修改", behavior: null } });
  assert.equal(settings.session_rules[sessionKey][0].pattern, "群词修改");
  assert.equal("behavior" in settings.session_rules[sessionKey][0], false);

  await e["session-next"].dispatch("click");
  const before = calls.length;
  const toCancel = e["session-rules"].children[0];
  await actions(toCancel)[1].dispatch("click");
  assert.equal(toCancel.children[2].hidden, false);
  await toCancel.children[2].children[2].dispatch("click");
  assert.equal(toCancel.children[2].hidden, true);
  assert.equal(calls.length, before);
  for (const index of [1, 0]) {
    const row = e["session-rules"].children[index];
    await actions(row)[1].dispatch("click");
    await row.children[2].children[1].dispatch("click");
  }
  assert.match(e["session-page"].textContent, /第 1 \/ 1 页 · 共 10 条/);
  assert.equal(e["session-rules"].children.length, 10);
  assert.equal(e.reply.value, "未保存的全局设置");

  await e["global-next"].dispatch("click");
  for (const index of [1, 0]) {
    const row = e["global-rules"].children[index];
    await actions(row)[1].dispatch("click");
    await row.children[2].children[1].dispatch("click");
  }
  assert.match(e["global-page"].textContent, /第 1 \/ 1 页 · 共 10 条/);
  assert.equal(e["global-rules"].children.length, 10);

  behaviorControl(globalBehavior, 0).value = "mute";
  behaviorControl(globalBehavior, 2).value = "0";
  e["global-add-pattern"].value = "保留输入";
  const beforeInvalid = calls.length;
  await e["global-add-form"].dispatch("submit");
  assert.equal(calls.length, beforeInvalid);
  assert.match(e["global-add-status"].textContent, /禁言时长/);
  behaviorControl(globalBehavior, 2).value = "30";
  failNext();
  await e["global-add-form"].dispatch("submit");
  assert.equal(e["global-add-status"].textContent, "规则操作失败");
  assert.equal(e["global-add-pattern"].value, "保留输入");
  behaviorControl(globalBehavior, 0).value = "inherit";
  await e["global-add-form"].dispatch("submit");
  assert.equal(calls.at(-1).payload.behavior, null);
  assert.equal(e["global-add-pattern"].value, "");
  assert.match(e["global-page"].textContent, /第 2 \/ 2 页 · 共 11 条/);
});

test("normalization and split-detection options load and save", async () => {
  const { elements: e, calls } = await setup(0);
  assert.equal(e["normalize-enabled"].checked, true);
  assert.equal(e["strip-spaces"].checked, false);
  assert.equal(e["split-guard-enabled"].checked, false);
  assert.equal(e["split-window-seconds"].value, 2);
  assert.equal(e["split-max-items"].value, 5);
  e["normalize-enabled"].checked = false;
  e["strip-spaces"].checked = true;
  e["split-guard-enabled"].checked = true;
  e["split-window-seconds"].value = "3.5";
  e["split-max-items"].value = "8";
  assert.equal(e["whitelist-groups"].value, "allow-group");
  assert.equal(e["whitelist-users"].value, "allow-user");
  e["whitelist-groups"].value = "group-a\ngroup-b, group-c";
  e["whitelist-users"].value = "user-a，user-b";
  await e.save.dispatch("click");
  assert.deepEqual(
    Object.fromEntries(Object.entries(calls.at(-1).payload).filter(([key]) =>
      ["normalize_enabled", "strip_spaces", "split_guard_enabled", "split_window_seconds", "split_max_items", "whitelist_groups", "whitelist_users"].includes(key))),
    {
      normalize_enabled: false,
      strip_spaces: true,
      split_guard_enabled: true,
      split_window_seconds: 3.5,
      split_max_items: 8,
      whitelist_groups: ["group-a", "group-b", "group-c"],
      whitelist_users: ["user-a", "user-b"],
    },
  );
});

test("per-group mute policy loads, saves tiers and rejects malformed rows", async () => {
  const { elements: e, calls, sessionKey } = await setup(0);
  assert.equal(e["mute-policy-section"].hidden, false);
  assert.equal(e["mute-leave-cleanup-field"].hidden, false);
  e["mute-policy-session-select"].value = sessionKey;
  await e["mute-policy-session-select"].dispatch("change");
  assert.equal(e["mute-policy-bot"].value, "bot");
  assert.equal(e["mute-policy-group"].value, "group");
  assert.equal(e["mute-policy-enabled"].checked, false);
  assert.equal(e["mute-tiers"].value, "2:1200\n3:3600");
  assert.equal(e["mute-kick-count"].value, 0);
  assert.equal(e["mute-leave-cleanup-enabled"].checked, false);
  assert.equal(e["mute-leave-cleanup-hours"].value, 24);
  e["mute-policy-enabled"].checked = true;
  e["mute-leave-cleanup-enabled"].checked = true;
  e["mute-leave-cleanup-hours"].value = "48";
  e["mute-tiers"].value = "2:1200\n3：3600";
  e["mute-kick-count"].value = "4";
  e["mute-kick-days"].value = "7";
  await e["mute-policy-save"].dispatch("click");
  assert.deepEqual(calls.at(-1), {
    route: "rules/mute-policy",
    payload: {
      platform: "aiocqhttp", bot_id: "bot", group_id: "group",
      policy: {
        enabled: true, tiers: [{ count: 2, duration: 1200 }, { count: 3, duration: 3600 }],
        kick_count: 4, kick_days: 7,
        leave_cleanup_enabled: true, leave_cleanup_hours: 48,
      },
    },
  });
  assert.equal("mute_policy" in calls.at(-1).payload, false);
  const count = calls.length;
  e["mute-leave-cleanup-hours"].value = "0";
  await e["mute-policy-save"].dispatch("click");
  assert.equal(calls.length, count);
  assert.match(e["mute-policy-status"].textContent, /清理时间必须是 1 到 87600/);
  e["mute-leave-cleanup-hours"].value = "24";
  e["mute-tiers"].value = "bad";
  await e["mute-policy-save"].dispatch("click");
  assert.equal(calls.length, count);
  assert.match(e["mute-policy-status"].textContent, /阶梯格式/);
  assert.equal(e["mute-policy-save"].disabled, false);
  e["mute-tiers"].value = "";
  e["mute-kick-count"].value = "";
  await e["mute-policy-save"].dispatch("click");
  assert.equal(calls.length, count);
  assert.match(e["mute-policy-status"].textContent, /踢出次数必须/);
});

test("per-group policy drafts survive group changes and global settings saves", async () => {
  const { elements: e, calls, sessionKey } = await setup(0);
  const otherKey = JSON.stringify(["aiocqhttp", "bot-2", "group-2"]);
  e["mute-policy-session-select"].value = otherKey;
  await e["mute-policy-session-select"].dispatch("change");
  e["mute-policy-enabled"].checked = true;
  e["mute-tiers"].value = "5:600";
  e["mute-kick-count"].value = "8";
  e["mute-policy-session-select"].value = sessionKey;
  await e["mute-policy-session-select"].dispatch("change");
  assert.equal(e["mute-policy-enabled"].checked, false);
  assert.equal(e["mute-tiers"].value, "2:1200\n3:3600");
  e["mute-policy-session-select"].value = otherKey;
  await e["mute-policy-session-select"].dispatch("change");
  assert.equal(e["mute-policy-enabled"].checked, true);
  assert.equal(e["mute-tiers"].value, "5:600");
  assert.equal(e["mute-kick-count"].value, "8");
  await e.save.dispatch("click");
  assert.equal(e["mute-policy-enabled"].checked, true);
  assert.equal(e["mute-tiers"].value, "5:600");
  assert.equal(e["mute-kick-count"].value, "8");
  assert.equal("mute_policy" in calls.at(-1).payload, false);
});

test("manually entering an existing group loads its policy and restores drafts", async () => {
  const { elements: e, sessionKey } = await setup(0);
  e["mute-policy-session-select"].value = sessionKey;
  await e["mute-policy-session-select"].dispatch("change");
  e["mute-tiers"].value = "unsaved invalid draft";
  e["mute-kick-count"].value = "12";

  e["mute-policy-bot"].value = "bot-2";
  await e["mute-policy-bot"].dispatch("input");
  e["mute-policy-group"].value = "group-2";
  await e["mute-policy-group"].dispatch("input");
  await e["mute-policy-group"].dispatch("change");
  assert.equal(e["mute-policy-session-select"].value, "");
  assert.equal(e["mute-policy-enabled"].checked, true);
  assert.equal(e["mute-tiers"].value, "5:900");
  assert.equal(e["mute-kick-count"].value, 6);
  assert.equal(e["mute-kick-days"].value, 7);
  assert.equal(e["mute-leave-cleanup-enabled"].checked, true);
  assert.equal(e["mute-leave-cleanup-hours"].value, 48);
  e["mute-tiers"].value = "8:100";

  e["mute-policy-bot"].value = "bot";
  await e["mute-policy-bot"].dispatch("input");
  e["mute-policy-group"].value = "group";
  await e["mute-policy-group"].dispatch("input");
  assert.equal(e["mute-tiers"].value, "unsaved invalid draft");
  assert.equal(e["mute-kick-count"].value, "12");
  e["mute-policy-bot"].value = "bot-2";
  await e["mute-policy-bot"].dispatch("input");
  e["mute-policy-group"].value = "group-2";
  await e["mute-policy-group"].dispatch("input");
  assert.equal(e["mute-tiers"].value, "8:100");
});

test("manually entering a new group uses defaults and preserves its draft", async () => {
  const { elements: e, calls } = await setup(0);
  const otherKey = JSON.stringify(["aiocqhttp", "bot-2", "group-2"]);
  e["mute-policy-session-select"].value = otherKey;
  await e["mute-policy-session-select"].dispatch("change");
  e["mute-policy-group"].value = "new";
  await e["mute-policy-group"].dispatch("input");
  assert.equal(e["mute-policy-enabled"].checked, false);
  assert.equal(e["mute-tiers"].value, "2:1200\n3:3600");
  assert.equal(e["mute-kick-count"].value, 0);
  assert.equal(e["mute-kick-days"].value, 0);
  assert.equal(e["mute-leave-cleanup-enabled"].checked, false);
  assert.equal(e["mute-leave-cleanup-hours"].value, 24);
  e["mute-tiers"].value = "4:500";
  e["mute-policy-group"].value = "group-2";
  await e["mute-policy-group"].dispatch("input");
  assert.equal(e["mute-tiers"].value, "5:900");
  e["mute-policy-group"].value = "new";
  await e["mute-policy-group"].dispatch("input");
  assert.equal(e["mute-tiers"].value, "4:500");
  await e["mute-policy-save"].dispatch("click");
  assert.equal(calls.at(-1).payload.group_id, "new");
  assert.deepEqual(calls.at(-1).payload.policy.tiers, [{ count: 4, duration: 500 }]);
});

test("changing groups while a policy save is pending preserves both group drafts", async () => {
  const { elements: e, sessionKey } = await setup(0);
  e["mute-policy-session-select"].value = sessionKey;
  await e["mute-policy-session-select"].dispatch("change");
  e["mute-tiers"].value = "4:500";
  const post = window.AstrBotPluginView.apiPost;
  let release;
  window.AstrBotPluginView.apiPost = async (...args) => {
    await new Promise((resolve) => { release = resolve; });
    return post(...args);
  };
  const saving = e["mute-policy-save"].dispatch("click");
  e["mute-tiers"].value = "7:700";
  e["mute-policy-group"].value = "new";
  await e["mute-policy-group"].dispatch("input");
  e["mute-tiers"].value = "8:800";
  release();
  await saving;
  assert.equal(e["mute-policy-group"].value, "new");
  assert.equal(e["mute-tiers"].value, "8:800");
  e["mute-policy-group"].value = "group";
  await e["mute-policy-group"].dispatch("input");
  assert.equal(e["mute-tiers"].value, "7:700");
  e["mute-policy-group"].value = "new";
  await e["mute-policy-group"].dispatch("input");
  assert.equal(e["mute-tiers"].value, "8:800");
});

test("empty lists and first additions use silent behavior and valid pagination", async () => {
  const { elements: e, calls } = await setup(0);
  assert.equal(e["global-rules"].children[0].textContent, "暂无全局规则");
  assert.equal(e["session-rules"].children[0].textContent, "暂无群会话屏蔽词");
  assert.match(e["global-page"].textContent, /第 1 \/ 1 页 · 共 0 条/);
  assert.equal(e["global-prev"].disabled, true);
  assert.equal(e["global-next"].disabled, true);
  e["global-add-pattern"].value = "新词";
  await e["global-add-form"].dispatch("submit");
  assert.deepEqual(calls.at(-1).payload.behavior, { mode: "silent" });
  assert.equal(info(e["global-rules"].children[0]).children[1].textContent, "新词");
  assert.match(e["global-page"].textContent, /共 1 条/);
  e["session-platform"].value = "aiocqhttp";
  e["session-bot"].value = "bot";
  e["session-group"].value = "group";
  e["session-add-pattern"].value = "群词";
  await e["session-add-form"].dispatch("submit");
  assert.deepEqual(calls.at(-1).payload.behavior, { mode: "silent" });
  assert.equal(info(e["session-rules"].children[0]).children[1].textContent, "群词");
  assert.match(e["session-page"].textContent, /共 1 条/);
});

test("hides OneBot action options when aiocqhttp is not detected", async () => {
  const { elements: e } = await setup(1, false);
  assert.match(e["action-platform-status"].textContent, /尚未检测到 aiocqhttp/);
  assert.equal(e["mute-leave-cleanup-field"].hidden, true);
  assert.equal(e["mute-policy-section"].hidden, true);
  const behaviorMode = behaviorControl(e["global-add-behavior"].children[0], 0);
  assert.equal(e["global-add-behavior"].children[0].children[2].hidden, true);
  assert.equal(e["session-add-behavior"].children[0].children[2].hidden, true);
  for (const option of behaviorMode.children) {
    if (["recall", "mute", "kick", "recall_mute_kick"].includes(option.value)) {
      assert.equal(option.hidden, true);
    }
  }
  const rule = e["global-rules"].children[0];
  await actions(rule)[0].dispatch("click");
  const editBehavior = editor(rule).children[2];
  for (const option of control(editBehavior.children[0]).children) {
    if (["recall", "mute", "kick", "recall_mute_kick"].includes(option.value)) {
      assert.equal(option.hidden, true);
    }
  }
});

test("settings page contains the controls referenced by the script", async () => {
  const root = path.join(__dirname, "..", "views", "settings");
  const html = await fs.readFile(path.join(root, "index.html"), "utf8");
  const source = await fs.readFile(path.join(root, "app.js"), "utf8");
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]);
  assert.equal(new Set(ids).size, ids.length);
  for (const match of source.matchAll(/document\.getElementById\("([^"]+)"\)/g)) assert.ok(ids.includes(match[1]), `missing #${match[1]}`);
  for (const scope of ["global", "session"]) {
    for (const suffix of ["rules", "add-form", "add", "add-pattern", "add-status", "add-behavior", "prev", "next", "page", "list-status"]) assert.ok(ids.includes(`${scope}-${suffix}`));
    assert.match(html, new RegExp(`<ul id="${scope}-rules"`));
    assert.match(html, new RegExp(`id="${scope}-add" type="submit" disabled`));
  }
});


test("saving settings refreshes changed rules and invalidates cached editors", async () => {
  const { elements: e, settings } = await setup(1);
  const oldRow = e["global-rules"].children[0];
  settings.global_rules[0].pattern = "normalized";
  await e.save.dispatch("click");
  const newRow = e["global-rules"].children[0];
  assert.notEqual(oldRow, newRow);
  assert.equal(info(newRow).children[1].textContent, "normalized");
  assert.equal(control(editor(newRow).children[1]).value, "normalized");
});

test("settings save and rule mutations share one busy guard", async () => {
  const { elements: e } = await setup(1);
  const post = window.AstrBotPluginView.apiPost;
  let release;
  window.AstrBotPluginView.apiPost = async (...args) => {
    await new Promise(resolve => { release = resolve; });
    return post(...args);
  };
  const saving = e.save.dispatch("click");
  assert.equal(e["global-add"].disabled, true);
  assert.equal(e.save.disabled, true);
  release();
  await saving;
  assert.equal(e["global-add"].disabled, false);
  assert.equal(e.save.disabled, false);
});
