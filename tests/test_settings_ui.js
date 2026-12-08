const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const path = require('node:path');
class Element {
 constructor(tag='div'){this.tag=tag;this.children=[];this.listeners={};this.value='';this.checked=false;this.disabled=false;this.textContent='';}
 append(...items){this.children.push(...items);}
 replaceChildren(...items){this.children=items;}
 addEventListener(name,fn){this.listeners[name]=fn;}
 async fire(name){if(!this.disabled) await this.listeners[name]?.({preventDefault(){}});}
}
let sequence=0;
async function setup(){
 const ids=['scope','platform','bot','group','load','save','reset','source','status','fields'];
 const e=Object.fromEntries(ids.map(id=>[id,new Element()]));
 e.scope.value='global';e.platform.value='aiocqhttp';e.bot.value='A';e.group.value='G';
 const calls=[];
 const defaults={global_rules:[],behavior:{mode:'silent',reply:'',mute_duration:600},mute_policy:{enabled:false,tiers:[],kick_count:0,kick_days:0,leave_cleanup_enabled:false,leave_cleanup_hours:24},whitelist_groups:[],whitelist_users:[],case_sensitive:false,use_ac_automaton:false,normalize_enabled:true,strip_spaces:false,split_guard_enabled:false,split_window_seconds:2,split_max_items:5,regex_timeout_ms:50};
 let overrides={};let fail=false;let gate=null;let confirms=true;
 global.document={getElementById:id=>{assert.ok(e[id],id);return e[id];},createElement:tag=>new Element(tag)};
 global.window={confirm:()=>confirms,addEventListener(){},AstrBotPluginView:{ready:async()=>{},download:async()=>{},apiPost:async(route,payload)=>{
  calls.push(structuredClone(payload)); if(gate)await gate; if(fail)throw Error('save failed');
  if(payload.action==='save')overrides=payload.patch;
  return {settings:{...defaults,...overrides},overrides:payload.scope==='global'?defaults:overrides,sources:Object.fromEntries(Object.keys(defaults).map(k=>[k,'全局'])),field_sources:{}};
 }}};
 const source=await fs.readFile(path.join(__dirname,'../views/settings/scoped.js'),'utf8');
 await import(`data:text/javascript;base64,${Buffer.from(source).toString('base64')}#${sequence++}`);
 const row=label=>e.fields.children.find(section=>section.children[0].textContent===label);
 return {e,calls,row,setFail:value=>fail=value,setGate:value=>gate=value,setConfirm:value=>confirms=value};
}
test('loads global and bot fields, displays inheritance',async()=>{
 const {e,calls,row}=await setup();assert.equal(calls[0].scope,'global');
 e.scope.value='bot';await e.load.fire('click');
 assert.equal(calls.at(-1).bot_id,'A');assert.equal(row('去空格').children[1].children[0].checked,false);
 assert.match(row('去空格').children[2].textContent,/继承中/);
});
test('explicit false and empty arrays saved, unset fields inherit',async()=>{
 const {e,calls,row}=await setup();e.scope.value='group';await e.load.fire('click');
 for(const label of ['去空格','用户白名单']){const r=row(label);const check=r.children[1].children[0];check.checked=true;await check.fire('change');}
 row('去空格').children[3].checked=false;row('用户白名单').children[3].value='[]';
 await e.save.fire('click');assert.deepEqual(calls.at(-1).patch,{strip_spaces:false,whitelist_users:[]});
 assert.equal(calls.at(-1).group_id,'G');
});
test('changing target requires reload and reset restores inheritance',async()=>{
 const {e,calls}=await setup();e.scope.value='bot';await e.save.fire('click');assert.match(e.status.textContent,/先加载/);
 await e.load.fire('click');await e.reset.fire('click');assert.deepEqual(calls.at(-1).patch,{});
});
test('malformed JSON never sends a save',async()=>{
 const {e,calls,row}=await setup();row('屏蔽规则列表').children[3].value='{';const n=calls.length;
 await e.save.fire('click');assert.equal(calls.length,n);assert.equal(e.save.disabled,false);
});
test('save failure unlocks controls and retains draft',async()=>{
 const {e,row,setFail}=await setup();row('屏蔽规则列表').children[3].value='[{"type":"simple","pattern":"draft"}]';setFail(true);
 await e.save.fire('click');assert.match(e.status.textContent,/save failed/);assert.match(row('屏蔽规则列表').children[3].value,/draft/);assert.equal(e.save.disabled,false);
});
test('busy guard prevents concurrent mutations',async()=>{
 const {e,setGate}=await setup();let release;setGate(new Promise(resolve=>release=resolve));const saving=e.save.fire('click');assert.equal(e.load.disabled,true);assert.equal(e.reset.disabled,true);release();await saving;assert.equal(e.load.disabled,false);
});
test('HTML uses active module and contains all referenced controls',async()=>{
 const root=path.join(__dirname,'../views/settings');const html=await fs.readFile(path.join(root,'index.html'),'utf8');assert.match(html,/scoped.js/);
 for(const id of ['scope','platform','bot','group','load','save','reset','source','status','fields'])assert.ok(html.includes(`id="${id}"`));
});
