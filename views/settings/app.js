const bridge = window.AstrBotPluginView;
const status = document.getElementById("status");
const behaviorSelect = document.getElementById("behavior");
const muteDurationField = document.getElementById("mute-duration-field");
const sessionSelect = document.getElementById("session-select");
const addButtons = [document.getElementById("global-add"), document.getElementById("session-add")];
const pageSize = 10;
const pages = { global: 0, session: 0 };
const ruleRows = new Map();
const modeOptions = [
  ["silent", "静默"], ["reply", "回复"], ["recall", "撤回"],
  ["mute", "禁言"], ["kick", "踢出"], ["recall_mute_kick", "撤回、禁言并踢出"],
  ["inherit", "沿用全局默认行为"],
];
let knownSessions = new Map();
let currentSettings;
let busy = false;

function showStatus(message, kind = "") {
  status.textContent = message;
  status.className = kind;
}

function setMessage(element, message, kind = "") {
  element.textContent = message;
  element.className = `hint ${kind}`;
}

function syncBehaviorFields() {
  muteDurationField.hidden = !["mute", "recall_mute_kick"].includes(behaviorSelect.value);
}

function createField(title, control) {
  const label = document.createElement("label");
  label.className = "field";
  label.append(title, control);
  return label;
}

function createBehaviorEditor(initial = { mode: "silent" }) {
  const element = document.createElement("div");
  element.className = "form-grid";
  const mode = document.createElement("select");
  for (const [value, text] of modeOptions) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = text;
    mode.append(option);
  }
  mode.value = initial?.mode ?? "inherit";
  const reply = document.createElement("textarea");
  reply.maxLength = 1000;
  reply.value = initial?.reply ?? "";
  const duration = document.createElement("input");
  duration.type = "number";
  duration.min = "1";
  duration.max = "2592000";
  duration.step = "1";
  duration.value = initial?.mute_duration ?? "";
  const replyLabel = createField("独立提示内容（留空使用全局提示）", reply);
  const durationLabel = createField("禁言时长（秒，留空使用全局时长）", duration);
  function syncFields() {
    replyLabel.hidden = mode.value !== "reply";
    durationLabel.hidden = !["mute", "recall_mute_kick"].includes(mode.value);
  }
  mode.addEventListener("change", syncFields);
  syncFields();
  element.append(createField("命中行为", mode), replyLabel, durationLabel);
  return {
    element,
    controls: [mode, reply, duration],
    read() {
      if (mode.value === "inherit") return null;
      const behavior = { mode: mode.value };
      if (mode.value === "reply" && reply.value.trim()) behavior.reply = reply.value;
      if (["mute", "recall_mute_kick"].includes(mode.value) && duration.value !== "") {
        const seconds = Number(duration.value);
        if (!Number.isInteger(seconds) || seconds < 1 || seconds > 2592000) {
          throw new Error("禁言时长必须是 1 到 2592000 秒之间的整数");
        }
        behavior.mute_duration = seconds;
      }
      return behavior;
    },
  };
}

function sessionParts(session) {
  try {
    const parts = JSON.parse(session);
    return Array.isArray(parts) && parts.length === 3 && parts.every((part) => typeof part === "string" && part)
      ? parts : null;
  } catch (error) {
    if (!(error instanceof SyntaxError)) throw error;
    return null;
  }
}

function sessionLabel(session) {
  const parts = sessionParts(session);
  return parts ? `平台 ${parts[0]} · 机器人 ${parts[1]} · 群 ${parts[2]}` : session;
}

function ruleEntries(settings, scope) {
  if (scope === "global") return settings.global_rules.map((rule) => ({ rule, session: null }));
  return Object.entries(settings.session_rules).flatMap(([session, rules]) =>
    rules.map((rule) => ({ rule, session })));
}

function createRuleRow(scope, session, rule) {
  const row = document.createElement("li");
  row.className = "rule";
  const summary = document.createElement("div");
  summary.className = "rule-summary";
  const info = document.createElement("div");
  info.className = "rule-info";
  const kind = document.createElement("strong");
  kind.textContent = scope === "global" ? (rule.type === "regex" ? "全局正则" : "全局简单词") : sessionLabel(session);
  const content = document.createElement("span");
  content.className = "rule-pattern";
  content.textContent = rule.pattern;
  const action = document.createElement("span");
  action.className = "hint";
  action.textContent = `命中行为：${modeOptions.find(([value]) => value === (rule.behavior?.mode ?? "inherit"))[1]}`;
  info.append(kind, content, action);
  const actions = document.createElement("div");
  actions.className = "toolbar";
  const edit = document.createElement("button");
  edit.type = "button";
  edit.textContent = "修改";
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "danger";
  remove.textContent = "删除";
  actions.append(edit, remove);
  summary.append(info, actions);

  const editor = document.createElement("div");
  editor.className = "rule-editor";
  editor.hidden = true;
  const pattern = document.createElement("input");
  pattern.maxLength = 1000;
  pattern.value = rule.pattern;
  const controls = [pattern];
  let type;
  if (scope === "global") {
    type = document.createElement("select");
    for (const [value, label] of [["simple", "简单词"], ["regex", "正则表达式"]]) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      type.append(option);
    }
    type.value = rule.type;
    controls.push(type);
    editor.append(createField("规则类型", type));
  }
  const behavior = createBehaviorEditor(rule.behavior ?? null);
  controls.push(...behavior.controls);
  editor.append(createField("屏蔽内容", pattern), behavior.element);
  const editActions = document.createElement("div");
  editActions.className = "toolbar";
  const save = document.createElement("button");
  save.type = "button";
  save.className = "primary";
  save.textContent = "保存修改";
  const cancel = document.createElement("button");
  cancel.type = "button";
  cancel.textContent = "取消";
  editActions.append(save, cancel);
  editor.append(editActions);
  const confirmation = document.createElement("div");
  confirmation.className = "form-actions";
  confirmation.hidden = true;
  const prompt = document.createElement("span");
  prompt.textContent = "确定删除此规则？删除后无法恢复。";
  const confirmDelete = document.createElement("button");
  confirmDelete.type = "button";
  confirmDelete.className = "danger";
  confirmDelete.textContent = "确认删除";
  const cancelDelete = document.createElement("button");
  cancelDelete.type = "button";
  cancelDelete.textContent = "取消删除";
  confirmation.append(prompt, confirmDelete, cancelDelete);
  row.append(summary, editor, confirmation);
  const listStatus = document.getElementById(`${scope}-list-status`);

  edit.addEventListener("click", () => { editor.hidden = false; });
  cancel.addEventListener("click", () => {
    ruleRows.delete(rule.id);
    renderRules(currentSettings);
  });
  save.addEventListener("click", async () => {
    try {
      if (!pattern.value.trim()) throw new Error("请输入屏蔽内容");
      const payload = { id: rule.id, type: type ? type.value : "simple", pattern: pattern.value, behavior: behavior.read() };
      await mutateRule("rules/update", payload, listStatus, "修改", { scope, id: rule.id });
    } catch (error) {
      setMessage(listStatus, error.message || "修改规则失败", "error");
    }
  });
  remove.addEventListener("click", () => { confirmation.hidden = false; });
  cancelDelete.addEventListener("click", () => { confirmation.hidden = true; });
  confirmDelete.addEventListener("click", async () => {
    await mutateRule("rules/delete", { id: rule.id }, listStatus, "删除", { scope, id: rule.id });
  });
  return { row, controls: [...controls, edit, remove, save, cancel, confirmDelete, cancelDelete] };
}

function setBusy(value) {
  busy = value;
  addButtons.forEach((button) => { button.disabled = value; });
  for (const entry of ruleRows.values()) entry.controls.forEach((control) => { control.disabled = value; });
  if (currentSettings) updatePagination();
}

function updatePagination() {
  for (const scope of ["global", "session"]) {
    const count = ruleEntries(currentSettings, scope).length;
    const total = Math.max(1, Math.ceil(count / pageSize));
    pages[scope] = Math.min(pages[scope], total - 1);
    document.getElementById(`${scope}-page`).textContent = `第 ${pages[scope] + 1} / ${total} 页 · 共 ${count} 条`;
    document.getElementById(`${scope}-prev`).disabled = busy || pages[scope] === 0;
    document.getElementById(`${scope}-next`).disabled = busy || pages[scope] >= total - 1;
  }
}

function renderRules(settings, focus = null) {
  currentSettings = settings;
  const activeIds = new Set();
  for (const scope of ["global", "session"]) {
    const entries = ruleEntries(settings, scope);
    entries.forEach(({ rule }) => activeIds.add(rule.id));
    if (focus?.scope === scope) {
      const index = entries.findIndex(({ rule }) => rule.id === focus.id);
      if (index >= 0) pages[scope] = Math.floor(index / pageSize);
    }
  }
  for (const id of ruleRows.keys()) if (!activeIds.has(id)) ruleRows.delete(id);
  updatePagination();
  for (const scope of ["global", "session"]) {
    const container = document.getElementById(`${scope}-rules`);
    container.replaceChildren();
    const entries = ruleEntries(settings, scope);
    for (const { rule, session } of entries.slice(pages[scope] * pageSize, (pages[scope] + 1) * pageSize)) {
      if (!ruleRows.has(rule.id)) ruleRows.set(rule.id, createRuleRow(scope, session, rule));
      const entry = ruleRows.get(rule.id);
      entry.controls.forEach((control) => { control.disabled = busy; });
      container.append(entry.row);
    }
    if (!entries.length) {
      const empty = document.createElement("li");
      empty.className = "hint";
      empty.textContent = scope === "global" ? "暂无全局规则" : "暂无群会话屏蔽词";
      container.append(empty);
    }
  }
  const selected = sessionSelect.value;
  knownSessions = new Map();
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = "手动填写";
  sessionSelect.replaceChildren(placeholder);
  for (const session of Object.keys(settings.session_rules)) {
    const parts = sessionParts(session);
    if (!parts) continue;
    knownSessions.set(session, parts);
    const option = document.createElement("option");
    option.value = session;
    option.textContent = sessionLabel(session);
    sessionSelect.append(option);
  }
  sessionSelect.value = knownSessions.has(selected) ? selected : "";
}

async function mutateRule(route, payload, resultStatus, verb, focus) {
  if (busy) {
    setMessage(resultStatus, "请等待当前规则操作完成", "error");
    return false;
  }
  setBusy(true);
  setMessage(resultStatus, `正在${verb}…`);
  try {
    const result = await bridge.apiPost(route, payload);
    if (route !== "rules/add") ruleRows.delete(payload.id);
    const target = route === "rules/add" ? { scope: payload.scope, id: result.rule_id } : focus;
    renderRules(result.settings, target);
    setMessage(resultStatus, `${verb}成功。${result.merge_info ?? ""}`, "success");
    return true;
  } catch (error) {
    setMessage(resultStatus, error.message || `${verb}规则失败`, "error");
    return false;
  } finally {
    setBusy(false);
  }
}

function renderGlobalSettings(settings) {
  document.getElementById("use-ac").checked = settings.use_ac_automaton === true;
  document.getElementById("case-sensitive").checked = settings.case_sensitive === true;
  document.getElementById("regex-timeout").value = settings.regex_timeout_ms ?? 50;
  behaviorSelect.value = settings.behavior?.mode ?? "silent";
  document.getElementById("reply").value = settings.behavior?.reply ?? "";
  document.getElementById("mute-duration").value = settings.behavior?.mute_duration ?? 600;
  syncBehaviorFields();
}

const globalBehavior = createBehaviorEditor();
const sessionBehavior = createBehaviorEditor();
document.getElementById("global-add-behavior").append(globalBehavior.element);
document.getElementById("session-add-behavior").append(sessionBehavior.element);
behaviorSelect.addEventListener("change", syncBehaviorFields);
sessionSelect.addEventListener("change", () => {
  const parts = knownSessions.get(sessionSelect.value);
  if (!parts) return;
  ["session-platform", "session-bot", "session-group"].forEach((id, index) => {
    document.getElementById(id).value = parts[index];
  });
});

for (const scope of ["global", "session"]) {
  for (const [direction, offset] of [["prev", -1], ["next", 1]]) {
    document.getElementById(`${scope}-${direction}`).addEventListener("click", () => {
      if (busy || !currentSettings) return;
      const total = Math.max(1, Math.ceil(ruleEntries(currentSettings, scope).length / pageSize));
      pages[scope] = Math.max(0, Math.min(total - 1, pages[scope] + offset));
      renderRules(currentSettings);
    });
  }
}

for (const [scope, behavior] of [["global", globalBehavior], ["session", sessionBehavior]]) {
  document.getElementById(`${scope}-add-form`).addEventListener("submit", async (event) => {
    event.preventDefault();
    const pattern = document.getElementById(`${scope}-add-pattern`);
    const resultStatus = document.getElementById(`${scope}-add-status`);
    try {
      if (!pattern.value.trim()) throw new Error("请输入屏蔽内容");
      const payload = { scope, pattern: pattern.value, behavior: behavior.read() };
      if (scope === "global") payload.type = document.getElementById("global-add-type").value;
      else {
        payload.type = "simple";
        payload.platform = document.getElementById("session-platform").value.trim();
        payload.bot_id = document.getElementById("session-bot").value.trim();
        payload.group_id = document.getElementById("session-group").value.trim();
      }
      if (await mutateRule("rules/add", payload, resultStatus, "添加", null) && pattern.value === payload.pattern) pattern.value = "";
    } catch (error) {
      setMessage(resultStatus, error.message || "添加规则失败", "error");
    }
  });
}

document.getElementById("get-source").addEventListener("click", async () => {
  try {
    await bridge.download("source", {}, "astrbot_plugin_word_filter-source.zip");
    showStatus("源代码已开始下载", "success");
  } catch (error) {
    showStatus(error.message || "下载源代码失败", "error");
  }
});

document.getElementById("save").addEventListener("click", async () => {
  const payload = {
    use_ac_automaton: document.getElementById("use-ac").checked,
    case_sensitive: document.getElementById("case-sensitive").checked,
    regex_timeout_ms: Number.parseInt(document.getElementById("regex-timeout").value, 10),
    behavior: {
      mode: behaviorSelect.value,
      reply: document.getElementById("reply").value,
      mute_duration: Number.parseInt(document.getElementById("mute-duration").value, 10),
    },
  };
  const saveButton = document.getElementById("save");
  saveButton.disabled = true;
  showStatus("正在保存…");
  try {
    const result = await bridge.apiPost("rules/save", payload);
    renderGlobalSettings(result.settings);
    showStatus("设置已保存", "success");
  } catch (error) {
    showStatus(error.message || "保存失败", "error");
  } finally {
    saveButton.disabled = false;
  }
});

try {
  await bridge.ready();
  const settings = await bridge.apiGet("rules");
  renderRules(settings);
  renderGlobalSettings(settings);
  addButtons.forEach((button) => { button.disabled = false; });
} catch (error) {
  showStatus(error.message || "加载设置失败", "error");
}
