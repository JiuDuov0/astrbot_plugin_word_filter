const bridge = window.AstrBotPluginView;
const status = document.getElementById("status");
const behaviorSelect = document.getElementById("behavior");
const muteDurationField = document.getElementById("mute-duration-field");
const sessionSelect = document.getElementById("session-select");
const mutePolicySelect = document.getElementById("mute-policy-session-select");
const addButtons = [document.getElementById("global-add"), document.getElementById("session-add")];
const pageSize = 10;
const defaultMutePolicy = {
  enabled: false,
  tiers: [{ count: 2, duration: 1200 }, { count: 3, duration: 3600 }],
  kick_count: 0,
  kick_days: 0,
  leave_cleanup_enabled: false,
  leave_cleanup_hours: 24,
};
const mutePolicyDrafts = new Map();
const pages = { global: 0, session: 0 };
const ruleRows = new Map();
const modeOptions = [
  ["silent", "静默"], ["reply", "回复"], ["recall", "撤回"],
  ["mute", "禁言"], ["kick", "踢出"], ["recall_mute_kick", "撤回、禁言并踢出"],
  ["inherit", "沿用全局默认行为"],
];
const onebotModes = new Set(["recall", "mute", "kick", "recall_mute_kick"]);
const behaviorModeSelects = new Set();
let supportsOnebotActions = false;
let knownSessions = new Map();
let currentSettings;
let activeMutePolicyKey = "";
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
  muteDurationField.hidden = !supportsOnebotActions
    || !["mute", "recall_mute_kick"].includes(behaviorSelect.value);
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
    option.hidden = onebotModes.has(value) && !supportsOnebotActions;
    mode.append(option);
  }
  behaviorModeSelects.add(mode);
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
    durationLabel.hidden = !supportsOnebotActions
      || !["mute", "recall_mute_kick"].includes(mode.value);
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
    discardRuleRow(rule.id);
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
  return { signature: JSON.stringify(rule), row, controls: [...controls, edit, remove, save, cancel, confirmDelete, cancelDelete] };
}

function discardRuleRow(id) {
  const entry = ruleRows.get(id);
  if (entry) for (const control of entry.controls) behaviorModeSelects.delete(control);
  ruleRows.delete(id);
}

function setBusy(value) {
  busy = value;
  addButtons.forEach((button) => { button.disabled = value; });
  document.getElementById("save").disabled = value;
  document.getElementById("mute-policy-save").disabled = value;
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
  for (const id of ruleRows.keys()) if (!activeIds.has(id)) discardRuleRow(id);
  updatePagination();
  for (const scope of ["global", "session"]) {
    const container = document.getElementById(`${scope}-rules`);
    container.replaceChildren();
    const entries = ruleEntries(settings, scope);
    for (const { rule, session } of entries.slice(pages[scope] * pageSize, (pages[scope] + 1) * pageSize)) {
      if (ruleRows.has(rule.id) && ruleRows.get(rule.id).signature !== JSON.stringify(rule)) discardRuleRow(rule.id);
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
  renderMutePolicySessions(settings);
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
    if (route !== "rules/add") discardRuleRow(payload.id);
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

function setOnebotActionSupport(supported) {
  supportsOnebotActions = supported === true;
  for (const select of behaviorModeSelects) {
    for (const option of select.children) {
      option.hidden = onebotModes.has(option.value) && !supportsOnebotActions;
    }
  }
  const status = document.getElementById("action-platform-status");
  status.hidden = supportsOnebotActions;
  status.textContent = supportsOnebotActions
    ? "检测到 aiocqhttp：可配置撤回、禁言和踢出行为。"
    : "尚未检测到 aiocqhttp：撤回、禁言和踢出仅支持 aiocqhttp，相关选项已隐藏。";
  document.getElementById("mute-leave-cleanup-field").hidden = !supportsOnebotActions;
  document.getElementById("mute-policy-section").hidden = !supportsOnebotActions;
}

function parseIdList(value) {
  return value.split(/[\n,，]/).map((item) => item.trim()).filter(Boolean);
}

function renderGlobalSettings(settings) {
  document.getElementById("use-ac").checked = settings.use_ac_automaton === true;
  document.getElementById("case-sensitive").checked = settings.case_sensitive === true;
  document.getElementById("normalize-enabled").checked = settings.normalize_enabled !== false;
  document.getElementById("strip-spaces").checked = settings.strip_spaces === true;
  document.getElementById("split-guard-enabled").checked = settings.split_guard_enabled === true;
  document.getElementById("split-window-seconds").value = settings.split_window_seconds ?? 2;
  document.getElementById("split-max-items").value = settings.split_max_items ?? 5;
  document.getElementById("whitelist-groups").value = (settings.whitelist_groups ?? []).join("\n");
  document.getElementById("whitelist-users").value = (settings.whitelist_users ?? []).join("\n");
  document.getElementById("regex-timeout").value = settings.regex_timeout_ms ?? 50;
  behaviorSelect.value = settings.behavior?.mode ?? "silent";
  document.getElementById("reply").value = settings.behavior?.reply ?? "";
  document.getElementById("mute-duration").value = settings.behavior?.mute_duration ?? 600;
  syncBehaviorFields();
}

function mutePolicyKey(botId, groupId) {
  const bot = String(botId).trim();
  const group = String(groupId).trim();
  return bot && group ? JSON.stringify(["aiocqhttp", bot, group]) : "";
}

function mutePolicyFormSnapshot() {
  return {
    enabled: document.getElementById("mute-policy-enabled").checked,
    tiers: document.getElementById("mute-tiers").value,
    kick_count: document.getElementById("mute-kick-count").value,
    kick_days: document.getElementById("mute-kick-days").value,
    leave_cleanup_enabled: document.getElementById("mute-leave-cleanup-enabled").checked,
    leave_cleanup_hours: document.getElementById("mute-leave-cleanup-hours").value,
  };
}

function setMutePolicyForm(policy) {
  const value = { ...defaultMutePolicy, ...(policy ?? {}) };
  document.getElementById("mute-policy-enabled").checked = value.enabled === true;
  document.getElementById("mute-tiers").value = typeof value.tiers === "string"
    ? value.tiers
    : (value.tiers ?? defaultMutePolicy.tiers).map((tier) => `${tier.count}:${tier.duration}`).join("\n");
  document.getElementById("mute-kick-count").value = value.kick_count;
  document.getElementById("mute-kick-days").value = value.kick_days;
  document.getElementById("mute-leave-cleanup-enabled").checked = value.leave_cleanup_enabled === true;
  document.getElementById("mute-leave-cleanup-hours").value = value.leave_cleanup_hours;
}

function renderMutePolicySessions(settings) {
  const selected = mutePolicySelect.value || mutePolicyKey(
    document.getElementById("mute-policy-bot").value,
    document.getElementById("mute-policy-group").value,
  );
  const sessions = new Set([
    ...Object.keys(settings.session_rules ?? {}),
    ...Object.keys(settings.session_mute_policies ?? {}),
  ]);
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = "手动填写";
  mutePolicySelect.replaceChildren(placeholder);
  for (const session of sessions) {
    const parts = sessionParts(session);
    if (!parts || parts[0] !== "aiocqhttp") continue;
    const option = document.createElement("option");
    option.value = session;
    option.textContent = sessionLabel(session);
    mutePolicySelect.append(option);
  }
  mutePolicySelect.value = [...mutePolicySelect.children].some((option) => option.value === selected) ? selected : "";
}

function readMuteTiers(value) {
  return value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean).map((line) => {
    const match = /^(\d+)\s*[:：]\s*(\d+)$/.exec(line);
    if (!match) throw new Error("禁言阶梯格式应为每行 次数:秒数");
    return { count: Number(match[1]), duration: Number(match[2]) };
  });
}

function readNonnegativeInteger(id, label) {
  const value = String(document.getElementById(id).value).trim();
  if (!/^\d+$/.test(value)) throw new Error(`${label}必须是非负整数`);
  return Number(value);
}

function readPositiveInteger(id, label, max) {
  const value = readNonnegativeInteger(id, label);
  if (value < 1 || value > max) throw new Error(`${label}必须是 1 到 ${max} 之间的整数`);
  return value;
}

const globalBehavior = createBehaviorEditor();
const sessionBehavior = createBehaviorEditor();
document.getElementById("global-add-behavior").append(globalBehavior.element);
document.getElementById("session-add-behavior").append(sessionBehavior.element);
behaviorSelect.addEventListener("change", syncBehaviorFields);
behaviorModeSelects.add(behaviorSelect);
sessionSelect.addEventListener("change", () => {
  const parts = knownSessions.get(sessionSelect.value);
  if (!parts) return;
  ["session-platform", "session-bot", "session-group"].forEach((id, index) => {
    document.getElementById(id).value = parts[index];
  });
});

function activateMutePolicy(key) {
  if (key === activeMutePolicyKey) return;
  if (activeMutePolicyKey) mutePolicyDrafts.set(activeMutePolicyKey, mutePolicyFormSnapshot());
  activeMutePolicyKey = key;
  const saved = currentSettings?.session_mute_policies?.[key];
  setMutePolicyForm(mutePolicyDrafts.get(key) ?? saved ?? defaultMutePolicy);
}

mutePolicySelect.addEventListener("change", () => {
  const parts = sessionParts(mutePolicySelect.value);
  const bot = document.getElementById("mute-policy-bot");
  const group = document.getElementById("mute-policy-group");
  bot.value = parts?.[1] ?? "";
  group.value = parts?.[2] ?? "";
  activateMutePolicy(mutePolicyKey(bot.value, group.value));
});

for (const id of ["mute-policy-bot", "mute-policy-group"]) {
  const input = document.getElementById(id);
  const updateManualGroup = () => {
    mutePolicySelect.value = "";
    activateMutePolicy(mutePolicyKey(
      document.getElementById("mute-policy-bot").value,
      document.getElementById("mute-policy-group").value,
    ));
  };
  input.addEventListener("input", updateManualGroup);
  input.addEventListener("change", updateManualGroup);
}

document.getElementById("mute-policy-save").addEventListener("click", async () => {
  if (busy) return;
  const resultStatus = document.getElementById("mute-policy-status");
  const botId = document.getElementById("mute-policy-bot").value.trim();
  const groupId = document.getElementById("mute-policy-group").value.trim();
  const key = mutePolicyKey(botId, groupId);
  try {
    if (!key) throw new Error("请填写机器人 ID 和群号");
    const snapshot = mutePolicyFormSnapshot();
    const policy = {
      enabled: snapshot.enabled,
      tiers: readMuteTiers(snapshot.tiers),
      kick_count: readNonnegativeInteger("mute-kick-count", "踢出次数"),
      kick_days: readNonnegativeInteger("mute-kick-days", "踢出统计天数"),
      leave_cleanup_enabled: snapshot.leave_cleanup_enabled,
      leave_cleanup_hours: readPositiveInteger("mute-leave-cleanup-hours", "退群后清理时间", 87600),
    };
    if (busy) return;
    setBusy(true);
    setMessage(resultStatus, "正在保存…");
    try {
      const result = await bridge.apiPost("rules/mute-policy", {
        platform: "aiocqhttp", bot_id: botId, group_id: groupId, policy,
      });
      currentSettings = result.settings;
      const draft = activeMutePolicyKey === key ? mutePolicyFormSnapshot() : mutePolicyDrafts.get(key);
      if (draft && JSON.stringify(draft) !== JSON.stringify(snapshot)) mutePolicyDrafts.set(key, draft);
      else mutePolicyDrafts.delete(key);
      renderRules(result.settings);
      if (activeMutePolicyKey === key) mutePolicySelect.value = key;
      setMessage(resultStatus, "此群禁言策略已保存", "success");
    } catch (error) {
      setMessage(resultStatus, error.message || "保存禁言策略失败", "error");
    } finally {
      setBusy(false);
    }
  } catch (error) {
    setMessage(resultStatus, error.message || "保存禁言策略失败", "error");
  }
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
  if (busy) return;
  setBusy(true);
  showStatus("正在保存…");
  try {
    const payload = {
      use_ac_automaton: document.getElementById("use-ac").checked,
      case_sensitive: document.getElementById("case-sensitive").checked,
      normalize_enabled: document.getElementById("normalize-enabled").checked,
      strip_spaces: document.getElementById("strip-spaces").checked,
      split_guard_enabled: document.getElementById("split-guard-enabled").checked,
      split_window_seconds: Number.parseFloat(document.getElementById("split-window-seconds").value),
      split_max_items: Number.parseInt(document.getElementById("split-max-items").value, 10),
      whitelist_groups: parseIdList(document.getElementById("whitelist-groups").value),
      whitelist_users: parseIdList(document.getElementById("whitelist-users").value),
      regex_timeout_ms: Number.parseInt(document.getElementById("regex-timeout").value, 10),
      behavior: {
        mode: behaviorSelect.value,
        reply: document.getElementById("reply").value,
        mute_duration: Number.parseInt(document.getElementById("mute-duration").value, 10),
      },
    };
    const result = await bridge.apiPost("rules/save", payload);
    renderRules(result.settings);
    renderGlobalSettings(result.settings);
    showStatus("设置已保存", "success");
  } catch (error) {
    showStatus(error.message || "保存失败", "error");
  } finally {
    setBusy(false);
  }
});

setMutePolicyForm(defaultMutePolicy);

try {
  await bridge.ready();
  const settings = await bridge.apiGet("rules");
  setOnebotActionSupport(settings.supports_onebot_actions);
  renderRules(settings);
  renderGlobalSettings(settings);
  addButtons.forEach((button) => { button.disabled = false; });
} catch (error) {
  showStatus(error.message || "加载设置失败", "error");
}
