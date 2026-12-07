const bridge = window.AstrBotPluginView;
const globalRulesContainer = document.getElementById("global-rules");
const sessionRulesContainer = document.getElementById("session-rules");
const status = document.getElementById("status");
const behaviorSelect = document.getElementById("behavior");
const muteDurationField = document.getElementById("mute-duration-field");
const sessionSelect = document.getElementById("session-select");
const addButtons = [document.getElementById("global-add"), document.getElementById("session-add")];
const ruleRows = new Map();
let knownSessions = new Map();
let adding = false;

function syncBehaviorFields() {
  muteDurationField.hidden = !["mute", "recall_mute_kick"].includes(
    behaviorSelect.value,
  );
}

function showStatus(message, kind = "") {
  status.textContent = message;
  status.className = kind;
}

function createRuleRow(label, rule) {
  const row = document.createElement("div");
  row.className = "rule";
  const kind = document.createElement("strong");
  kind.textContent = label;
  const content = document.createElement("span");
  content.className = "rule-pattern";
  content.textContent = rule.pattern;

  const modeLabel = document.createElement("label");
  modeLabel.className = "field";
  modeLabel.append("命中行为");
  const mode = document.createElement("select");
  for (const [value, text] of [
    ["inherit", "沿用全局默认行为"],
    ["silent", "静默"],
    ["reply", "回复"],
    ["recall", "撤回"],
    ["mute", "禁言"],
    ["kick", "踢出"],
    ["recall_mute_kick", "撤回、禁言并踢出"],
  ]) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = text;
    mode.append(option);
  }
  mode.value = rule.behavior?.mode ?? "inherit";
  modeLabel.append(mode);

  const replyLabel = document.createElement("label");
  replyLabel.className = "field";
  replyLabel.append("独立提示内容（留空使用全局提示）");
  const reply = document.createElement("textarea");
  reply.maxLength = 1000;
  reply.value = rule.behavior?.reply ?? "";
  replyLabel.append(reply);

  const durationLabel = document.createElement("label");
  durationLabel.className = "field";
  durationLabel.append("禁言时长（秒，留空使用全局时长）");
  const duration = document.createElement("input");
  duration.type = "number";
  duration.min = "1";
  duration.max = "2592000";
  duration.step = "1";
  duration.value = rule.behavior?.mute_duration ?? "";
  durationLabel.append(duration);

  function syncFields() {
    replyLabel.hidden = mode.value !== "reply";
    durationLabel.hidden = !["mute", "recall_mute_kick"].includes(mode.value);
  }
  mode.addEventListener("change", syncFields);
  syncFields();

  const save = document.createElement("button");
  save.type = "button";
  save.textContent = "保存此规则行为";
  const ruleStatus = document.createElement("span");
  ruleStatus.className = "hint";
  ruleStatus.setAttribute("role", "status");
  ruleStatus.setAttribute("aria-live", "polite");
  save.addEventListener("click", async () => {
    let behavior = null;
    if (mode.value !== "inherit") {
      behavior = { mode: mode.value };
      if (mode.value === "reply" && reply.value.trim()) {
        behavior.reply = reply.value;
      }
      if (["mute", "recall_mute_kick"].includes(mode.value) && duration.value !== "") {
        const seconds = Number(duration.value);
        if (!Number.isInteger(seconds) || seconds < 1 || seconds > 2592000) {
          ruleStatus.textContent = "禁言时长必须是 1 到 2592000 秒之间的整数";
          return;
        }
        behavior.mute_duration = seconds;
      }
    }
    save.disabled = true;
    ruleStatus.textContent = "正在保存…";
    try {
      await bridge.apiPost("rules/behavior", { id: rule.id, behavior });
      ruleStatus.textContent = "规则行为已保存";
    } catch (error) {
      ruleStatus.textContent = error.message || "保存规则行为失败";
    } finally {
      save.disabled = false;
    }
  });
  row.append(kind, content, modeLabel, replyLabel, durationLabel, save, ruleStatus);
  return row;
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

function renderRules(settings) {
  const activeIds = new Set();
  function rowFor(label, rule) {
    activeIds.add(rule.id);
    if (!ruleRows.has(rule.id)) ruleRows.set(rule.id, createRuleRow(label, rule));
    return ruleRows.get(rule.id);
  }

  globalRulesContainer.replaceChildren();
  for (const rule of settings.global_rules ?? []) {
    globalRulesContainer.append(rowFor(rule.type === "regex" ? "正则" : "简单", rule));
  }
  if (!globalRulesContainer.childElementCount) {
    globalRulesContainer.textContent = "暂无全局规则";
  }

  sessionRulesContainer.replaceChildren();
  const selectedSession = sessionSelect.value;
  knownSessions = new Map();
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = "手动填写";
  sessionSelect.replaceChildren(placeholder);
  for (const [session, rules] of Object.entries(settings.session_rules ?? {})) {
    const parts = sessionParts(session);
    const sessionLabel = parts ? `平台 ${parts[0]} · 机器人 ${parts[1]} · 群 ${parts[2]}` : session;
    if (parts) {
      knownSessions.set(session, parts);
      const option = document.createElement("option");
      option.value = session;
      option.textContent = sessionLabel;
      sessionSelect.append(option);
    }
    const heading = document.createElement("strong");
    heading.textContent = `${sessionLabel}：`;
    sessionRulesContainer.append(heading);
    for (const rule of rules) {
      sessionRulesContainer.append(rowFor("本群", rule));
    }
  }
  sessionSelect.value = knownSessions.has(selectedSession) ? selectedSession : "";
  if (!sessionRulesContainer.childElementCount) {
    sessionRulesContainer.textContent = "暂无群会话屏蔽词";
  }
  for (const id of ruleRows.keys()) {
    if (!activeIds.has(id)) ruleRows.delete(id);
  }
}

function renderGlobalSettings(settings) {
  document.getElementById("use-ac").checked = settings.use_ac_automaton === true;
  document.getElementById("case-sensitive").checked = settings.case_sensitive === true;
  document.getElementById("regex-timeout").value = settings.regex_timeout_ms ?? 50;
  behaviorSelect.value = settings.behavior?.mode ?? "silent";
  document.getElementById("reply").value = settings.behavior?.reply ?? "";
  document.getElementById("mute-duration").value =
    settings.behavior?.mute_duration ?? 600;
  syncBehaviorFields();
}

behaviorSelect.addEventListener("change", syncBehaviorFields);
sessionSelect.addEventListener("change", () => {
  const parts = knownSessions.get(sessionSelect.value);
  if (!parts) return;
  ["session-platform", "session-bot", "session-group"].forEach((id, index) => {
    document.getElementById(id).value = parts[index];
  });
});

async function addRule(payload, patternInput, resultStatus) {
  if (adding) return;
  if (!payload.pattern.trim()) {
    resultStatus.textContent = "请输入屏蔽内容";
    resultStatus.className = "hint error";
    return;
  }
  adding = true;
  addButtons.forEach((button) => { button.disabled = true; });
  resultStatus.textContent = "正在添加…";
  resultStatus.className = "hint";
  try {
    const result = await bridge.apiPost("rules/add", payload);
    renderRules(result.settings);
    if (patternInput.value === payload.pattern) patternInput.value = "";
    resultStatus.textContent = `添加成功。${result.merge_info}`;
    resultStatus.className = "hint success";
  } catch (error) {
    resultStatus.textContent = error.message || "添加规则失败";
    resultStatus.className = "hint error";
  } finally {
    adding = false;
    addButtons.forEach((button) => { button.disabled = false; });
  }
}

document.getElementById("global-add-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const pattern = document.getElementById("global-add-pattern");
  await addRule({ scope: "global", type: document.getElementById("global-add-type").value, pattern: pattern.value }, pattern, document.getElementById("global-add-status"));
});

document.getElementById("session-add-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const pattern = document.getElementById("session-add-pattern");
  await addRule({
    scope: "session", type: "simple", pattern: pattern.value,
    platform: document.getElementById("session-platform").value.trim(),
    bot_id: document.getElementById("session-bot").value.trim(),
    group_id: document.getElementById("session-group").value.trim(),
  }, pattern, document.getElementById("session-add-status"));
});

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
    regex_timeout_ms: Number.parseInt(
      document.getElementById("regex-timeout").value,
      10,
    ),
    behavior: {
      mode: behaviorSelect.value,
      reply: document.getElementById("reply").value,
      mute_duration: Number.parseInt(
        document.getElementById("mute-duration").value,
        10,
      ),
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
