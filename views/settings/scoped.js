const bridge = window.AstrBotPluginView;
const $ = id => document.getElementById(id);
const fields = {
 global_rules: ['屏蔽规则列表', 'json'], behavior: ['默认处罚行为', 'json'], mute_policy: ['禁言阶梯与退群清理', 'json'],
 whitelist_groups: ['群白名单', 'json'], whitelist_users: ['用户白名单', 'json'],
 case_sensitive: ['区分大小写', 'bool'], use_ac_automaton: ['AC 自动机', 'bool'],
 normalize_enabled: ['文本归一化', 'bool'], strip_spaces: ['去空格', 'bool'],
 split_guard_enabled: ['拆条检测', 'bool'], split_window_seconds: ['拆条窗口（秒）', 'number'],
 split_max_items: ['拆条消息数', 'number'], regex_timeout_ms: ['正则总预算（毫秒）', 'number']
};
let loaded = null;
let rows = new Map();
let busy = false;
let dirty = false;
function target() {
 const result = {scope: $('scope').value};
 if (result.scope !== 'global') {result.platform = $('platform').value.trim(); result.bot_id = $('bot').value.trim();}
 if (result.scope === 'group') result.group_id = $('group').value.trim();
 return result;
}
function show(message) {$('status').textContent = message;}
function lock(value) {
 busy = value;
 for (const id of ['load','save','reset','scope','platform','bot','group']) $(id).disabled = value;
 for (const {check, input} of rows.values()) {check.disabled = value || loaded?.scope === 'global'; input.disabled = value || !check.checked;}
}
function render(result) {
 rows = new Map(); $('fields').replaceChildren();
 for (const [field, [label, kind]] of Object.entries(fields)) {
  const section = document.createElement('section');
  const title = document.createElement('h3'); title.textContent = label;
  const check = document.createElement('input'); check.type = 'checkbox'; check.checked = loaded?.scope === 'global' || Object.hasOwn(result.overrides, field);
  const checkLabel = document.createElement('label'); checkLabel.append(check, ' 本级覆盖（取消勾选恢复继承）');
  const source = document.createElement('p'); source.textContent = `有效值来源：${result.sources[field]}${check.checked ? '；本级已配置' : '；继承中'}`;
  if (result.field_sources?.[field]) source.textContent += '；子字段：' + Object.entries(result.field_sources[field]).map(([key,value]) => `${key}=${value}`).join('，');
  const input = document.createElement(kind === 'json' ? 'textarea' : 'input');
  if (kind === 'bool') {input.type = 'checkbox'; input.checked = result.settings[field];}
  else if (kind === 'number') {input.type = 'number'; input.step = 'any'; input.value = result.settings[field];}
  else {input.rows = 9; input.value = JSON.stringify(Object.hasOwn(result.overrides,field) ? result.overrides[field] : result.settings[field], null, 2);}
  input.disabled = !check.checked;
  check.addEventListener('change', () => {dirty = true; input.disabled = !check.checked;});
  input.addEventListener('input', () => {dirty = true;});
  section.append(title, checkLabel, source, input);
  if (kind === 'json') {
   const help = document.createElement('p');
   help.textContent = field === 'global_rules' ? 'JSON 数组。新增规则可不填 id。格式：{"type":"simple","pattern":"词语","behavior":{"mode":"silent"}}；正则使用 type="regex"。本级列表整体替代上级。' :
     ['behavior','mute_policy'].includes(field) ? 'JSON 对象按子字段继承；删除某个键即恢复该字段继承。行为支持 silent/reply/recall/mute/kick/recall_mute_kick。禁言策略包含 enabled、tiers、kick_count、kick_days、leave_cleanup_enabled、leave_cleanup_hours。' : 'JSON 字符串数组；[] 明确覆盖为空。';
   section.append(help);
  }
  $('fields').append(section); rows.set(field, {check,input,kind});
 }
 dirty = false; lock(false);
}
$('load').addEventListener('click', async () => {
 if (busy || dirty && !window.confirm('切换将丢弃未保存修改，继续？')) return;
 const selected = target(); lock(true);
 try {const result = await bridge.apiPost('scoped', {...selected,action:'get'}); loaded = selected; render(result); show('配置已加载');}
 catch(error) {show(error.message || '加载失败');} finally {lock(false);}
});
$('save').addEventListener('click', async () => {
 if (busy || !loaded) return;
 if (JSON.stringify(target()) !== JSON.stringify(loaded)) {show('目标已改变，请先加载目标配置'); return;}
 lock(true);
 try {
  const patch = {};
  for (const [field,{check,input,kind}] of rows) if (check.checked) patch[field] = kind === 'json' ? JSON.parse(input.value) : kind === 'bool' ? input.checked : Number(input.value);
  const result = await bridge.apiPost('scoped', {...loaded,action:'save',patch}); render(result); show('已保存；历史禁言次数未重置');
 } catch(error) {show(error.message || '保存失败');} finally {lock(false);}
});
$('reset').addEventListener('click', async () => {
 if (busy || !loaded || loaded?.scope === 'global') {show('全局没有上级可继承'); return;}
 if (JSON.stringify(target()) !== JSON.stringify(loaded)) {show('目标已改变，请先加载目标配置'); return;}
 if (!window.confirm('删除本作用域全部覆盖并恢复继承？禁言计数保留。')) return;
 lock(true);
 try {const result = await bridge.apiPost('scoped', {...loaded, action:'save',patch:{}}); render(result); show('已恢复继承');}
 catch(error) {show(error.message || '恢复失败');} finally {lock(false);}
});
$('source').addEventListener('click', () => bridge.download('source', {}, 'astrbot_plugin_word_filter-source.zip').catch(error => show(error.message)));
window.addEventListener('beforeunload', event => {if(dirty){event.preventDefault(); event.returnValue='';}});
try {await bridge.ready(); loaded = target(); render(await bridge.apiPost('scoped', {...loaded,action:'get'})); show('已加载全局设置');}
catch(error) {show(error.message || '加载失败');}
