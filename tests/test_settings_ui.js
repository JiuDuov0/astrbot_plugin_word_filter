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
  get childElementCount() { return this.children.filter((item) => item instanceof Element).length; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  async dispatch(name) { await this.listeners[name]({ preventDefault() {} }); }
}

test("each rule has independent editable behavior without losing other drafts", async () => {
  const ids = ["global-rules", "session-rules", "status", "behavior", "mute-duration-field",
    "use-ac", "case-sensitive", "regex-timeout", "reply", "mute-duration", "save", "get-source",
    "global-add-form", "global-add", "global-add-type", "global-add-pattern", "global-add-status",
    "session-add-form", "session-add", "session-select", "session-platform", "session-bot",
    "session-group", "session-add-pattern", "session-add-status"];
  const elements = Object.fromEntries(ids.map((id) => [id, new Element("div")]));
  global.document = {
    getElementById: (id) => elements[id],
    createElement: (tag) => new Element(tag),
  };
  const sessionKey = JSON.stringify(["aiocqhttp", "bot", "group"]);
  const settings = {
    global_rules: [
      { id: "simple", type: "simple", pattern: "简单", behavior: { mode: "silent" } },
      { id: "regex", type: "regex", pattern: "r.*", behavior: { mode: "reply", reply: "独立提示" } },
    ],
    session_rules: { [sessionKey]: [{ id: "session", type: "simple", pattern: "群词" }] },
    use_ac_automaton: true,
    case_sensitive: false,
    regex_timeout_ms: 50,
    behavior: { mode: "silent", reply: "全局提示", mute_duration: 600 },
  };
  const calls = [];
  let rejectNext = false;
  global.window = { AstrBotPluginView: {
    ready: async () => {},
    apiGet: async () => settings,
    apiPost: async (route, payload) => {
      calls.push({ route, payload });
      if (rejectNext) { rejectNext = false; throw new Error("规则已删除"); }
      if (route === "rules/add") {
        const rule = { id: `new-${calls.length}`, type: payload.type, pattern: payload.pattern, behavior: { mode: "silent" } };
        let merge_info = "";
        if (payload.scope === "global") {
          settings.global_rules.push(rule);
          if (payload.pattern === "群词") {
            settings.session_rules[sessionKey] = settings.session_rules[sessionKey].filter((item) => item.pattern !== "群词");
            merge_info = "已合并 1 条重复的群会话规则，以全局规则行为为准。";
          }
        } else {
          const key = JSON.stringify([payload.platform, payload.bot_id, payload.group_id]);
          (settings.session_rules[key] ??= []).push(rule);
        }
        return { saved: true, settings, merge_info };
      }
      return route === "rules/save" ? { settings } : { saved: true };
    },
  } };
  const source = await fs.readFile(path.join(__dirname, "..", "views", "settings", "app.js"), "utf8");
  await import(`data:text/javascript;base64,${Buffer.from(source).toString("base64")}`);

  const simple = elements["global-rules"].children[0];
  const regex = elements["global-rules"].children[1];
  const session = elements["session-rules"].children[1];
  const mode = (row) => row.children[2].children[1];
  const reply = (row) => row.children[3].children[1];
  const duration = (row) => row.children[4].children[1];
  const save = (row) => row.children[5];

  assert.equal(mode(regex).value, "reply");
  assert.equal(reply(regex).value, "独立提示");
  assert.equal(regex.children[3].hidden, false);
  assert.equal(regex.children[4].hidden, true);
  mode(simple).value = "mute";
  await mode(simple).dispatch("change");
  assert.equal(simple.children[4].hidden, false);
  duration(simple).value = "0";
  await save(simple).dispatch("click");
  assert.match(simple.children[6].textContent, /禁言时长/);
  assert.equal(calls.length, 0);
  duration(simple).value = "120";
  reply(regex).value = "未保存的提示";
  await save(simple).dispatch("click");
  assert.deepEqual(calls[0], { route: "rules/behavior", payload: { id: "simple", behavior: { mode: "mute", mute_duration: 120 } } });
  assert.equal(reply(regex).value, "未保存的提示");

  await elements.save.dispatch("click");
  assert.equal(reply(regex).value, "未保存的提示");
  await save(regex).dispatch("click");
  assert.deepEqual(calls[2], { route: "rules/behavior", payload: { id: "regex", behavior: { mode: "reply", reply: "未保存的提示" } } });
  mode(session).value = "inherit";
  await save(session).dispatch("click");
  assert.deepEqual(calls[3], { route: "rules/behavior", payload: { id: "session", behavior: null } });

  rejectNext = true;
  await save(regex).dispatch("click");
  assert.equal(regex.children[6].textContent, "规则已删除");
  assert.equal(reply(regex).value, "未保存的提示");
  assert.equal(save(regex).disabled, false);

  elements["session-select"].value = sessionKey;
  await elements["session-select"].dispatch("change");
  assert.equal(elements["session-platform"].value, "aiocqhttp");
  assert.equal(elements["session-bot"].value, "bot");
  assert.equal(elements["session-group"].value, "group");
  elements["session-add-pattern"].value = "新群词";
  elements["reply"].value = "未保存的全局提示";
  mode(session).value = "mute";
  duration(session).value = "90";
  await elements["session-add-form"].dispatch("submit");
  assert.deepEqual(calls.at(-1), { route: "rules/add", payload: { scope: "session", type: "simple", pattern: "新群词", platform: "aiocqhttp", bot_id: "bot", group_id: "group" } });
  assert.equal(elements["session-add-pattern"].value, "");
  assert.equal(elements["session-rules"].children[2].children[1].textContent, "新群词");
  assert.equal(reply(regex).value, "未保存的提示");
  assert.equal(mode(elements["session-rules"].children[1]).value, "mute");
  assert.equal(duration(elements["session-rules"].children[1]).value, "90");
  assert.equal(elements.reply.value, "未保存的全局提示");

  elements["session-bot"].value = "other-bot";
  elements["session-group"].value = "other-group";
  elements["session-add-pattern"].value = "新群";
  await elements["session-add-form"].dispatch("submit");
  assert.equal(calls.at(-1).payload.bot_id, "other-bot");
  assert.equal(calls.at(-1).payload.group_id, "other-group");
  assert.equal(elements["session-select"].children.length, 3);

  elements["global-add-type"].value = "regex";
  elements["global-add-pattern"].value = " foo ";
  await elements["global-add-form"].dispatch("submit");
  assert.deepEqual(calls.at(-1), { route: "rules/add", payload: { scope: "global", type: "regex", pattern: " foo " } });
  assert.equal(elements["global-rules"].children[2].children[1].textContent, " foo ");
  assert.equal(reply(regex).value, "未保存的提示");

  rejectNext = true;
  elements["global-add-pattern"].value = "错误";
  await elements["global-add-form"].dispatch("submit");
  assert.equal(elements["global-add-status"].textContent, "规则已删除");
  assert.equal(elements["global-add-pattern"].value, "错误");
  assert.equal(elements["global-add"].disabled, false);
  assert.equal(reply(regex).value, "未保存的提示");

  elements["global-add-type"].value = "simple";
  elements["global-add-pattern"].value = "群词";
  await elements["global-add-form"].dispatch("submit");
  assert.match(elements["global-add-status"].textContent, /已合并 1 条/);
  assert.equal(elements["session-rules"].children.length, 4);
  assert.equal(elements["session-rules"].children[1].children[1].textContent, "新群词");
  assert.equal(reply(regex).value, "未保存的提示");
});

test("settings page contains the controls referenced by the script", async () => {
  const root = path.join(__dirname, "..", "views", "settings");
  const html = await fs.readFile(path.join(root, "index.html"), "utf8");
  const source = await fs.readFile(path.join(root, "app.js"), "utf8");
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map((match) => match[1]);
  assert.equal(new Set(ids).size, ids.length);
  for (const match of source.matchAll(/document\.getElementById\("([^"]+)"\)/g)) {
    assert.ok(ids.includes(match[1]), `missing #${match[1]}`);
  }
  assert.match(html, /<form id="global-add-form">/);
  assert.match(html, /<form id="session-add-form">/);
  assert.match(html, /id="global-add" type="submit" disabled/);
  assert.match(html, /id="session-add" type="submit" disabled/);
});
