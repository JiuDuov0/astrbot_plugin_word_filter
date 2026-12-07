const bridge = window.AstrBotPluginView;
const globalRulesContainer = document.getElementById("global-rules");
const sessionRulesContainer = document.getElementById("session-rules");
const status = document.getElementById("status");
const behaviorSelect = document.getElementById("behavior");
const replyField = document.getElementById("reply-field");
const muteDurationField = document.getElementById("mute-duration-field");

function syncBehaviorFields() {
  replyField.hidden = behaviorSelect.value !== "reply";
  muteDurationField.hidden = !["mute", "recall_mute_kick"].includes(
    behaviorSelect.value,
  );
}

function showStatus(message, kind = "") {
  status.textContent = message;
  status.className = kind;
}

function appendRule(container, label, pattern, behavior) {
  const row = document.createElement("div");
  row.className = "rule";
  const kind = document.createElement("strong");
  kind.textContent = label;
  const content = document.createElement("span");
  content.textContent = pattern;
  row.append(kind, content);
  if (behavior) {
    const behaviorName = {
      silent: "静默",
      reply: "回复",
      recall: "撤回",
      mute: "禁言",
      kick: "踢出",
      recall_mute_kick: "撤回禁言踢出",
    }[behavior.mode] ?? behavior.mode;
    const details = document.createElement("small");
    const duration = behavior.mute_duration
      ? `；${behavior.mute_duration} 秒`
      : "";
    details.textContent = `行为：${behaviorName}${duration}`;
    row.append(details);
  }
  container.append(row);
}

function render(settings) {
  globalRulesContainer.replaceChildren();
  for (const rule of settings.global_rules ?? []) {
    appendRule(
      globalRulesContainer,
      rule.type === "regex" ? "正则" : "简单",
      rule.pattern,
      rule.behavior,
    );
  }
  if (!globalRulesContainer.childElementCount) {
    globalRulesContainer.textContent = "暂无全局规则";
  }

  sessionRulesContainer.replaceChildren();
  for (const [session, rules] of Object.entries(settings.session_rules ?? {})) {
    const heading = document.createElement("strong");
    heading.textContent = `${session}：`;
    sessionRulesContainer.append(heading);
    for (const rule of rules) {
      appendRule(sessionRulesContainer, "本群", rule.pattern, rule.behavior);
    }
  }
  if (!sessionRulesContainer.childElementCount) {
    sessionRulesContainer.textContent = "暂无群会话屏蔽词";
  }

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
    render(result.settings);
    showStatus("设置已保存", "success");
  } catch (error) {
    showStatus(error.message || "保存失败", "error");
  } finally {
    saveButton.disabled = false;
  }
});

try {
  await bridge.ready();
  render(await bridge.apiGet("rules"));
} catch (error) {
  showStatus(error.message || "加载设置失败", "error");
}
