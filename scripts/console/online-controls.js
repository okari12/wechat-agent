'use strict';
const roleOptions=()=>Object.entries(people).map(([key,r])=>[key,r.name]);
const switchNames={auto_url_summary:'自动总结链接',free_reply:'自由回复',chime_enabled:'复读接话',proactive_enabled:'主动发言'};
const voiceNames={input:'接收语音',output:'回复语音',all:'群内全量转写'};
const numberFields={cooldown_s:['回复冷却（秒）',0,120,0.1],hourly_cap:['每小时回复上限',5,200,1],
 reminder_user_limit:['每人提醒上限',1,20,1],reminder_group_limit:['全群提醒上限',5,100,1],
 auto_memory_user_limit:['每人自动记忆上限',0,30,1]};
function groupNumber(key,value){
 const [title,min,max,step]=numberFields[key];
 // Deployment defaults can include limits outside the per-group edit range.
 const keep=value<min||value>max||(step===1&&!Number.isInteger(value));
 const current=key==='hourly_cap'&&value===0?'不限次数':String(value);
 const attr=keep?'data-keep="true" placeholder="留空保留，修改范围 '+min+' – '+max+'"':'required';
 return '<label>'+esc(title)+(keep?' · 当前'+esc(current):'')+'<input type="number" data-opt="'+key+'" '+attr+
   ' min="'+min+'" max="'+max+'" step="'+step+'" value="'+(keep?'':esc(value))+'"></label>';
}
async function roomView(n){
 const d=await api('room',{scope:scopeKey});
 if(n!==serial)return '';
 work.room=d;
 const group=scopeKey.startsWith('group:');
 const base='<label>会话人设<select data-opt="persona">'+listOptions(roleOptions(),d.persona)+'</select></label>';
 const main=card(titleRow('回复设置',chip(group?'群聊':'私聊'))+'<div class="fields">'+base+
  (group?opt('启用本群自动回复','enabled',d.enabled):'<small>私聊接入范围由微信发送端管理。</small>')+'</div>'+
  '<small>人设设置下一轮生效。群开关由 Windows 在后续心跳同步。</small>');
 const vo=card(titleRow('语音',label(info.tts?'百炼已配置':'百炼未配置',info.tts?'good':'bad'))+
  '<div class="fields">'+Object.entries(d.voice).map(([k,v])=>'<div>'+opt(voiceNames[k],k,v)+
  '<small>'+readable(d.voiceActive[k],'生效中','当前关闭')+' · '+(d.voiceDefault.includes(k)?'默认值':'会话设置')+'</small></div>').join('')+'</div>'+
  (group?'<small>全量转写开启后，群内语音会提交到百炼识别。</small>':''));
 let policy='';
 if(group){
  const g=d.group;
  policy=card('<h2>群聊行为</h2><div class="fields">'+Object.entries(switchNames).map(([k,s])=>opt(s,k,g[k])).join('')+'</div>'+
   '<div class="fields"><label>每日日报（北京时间）<input type="time" data-opt="digest_time" value="'+esc(g.digest_time)+'"></label>'+
   Object.keys(numberFields).map(k=>groupNumber(k,g[k])).join('')+'</div><small>清空时间即可关闭每日日报。</small>')+
   card('<h2>允许群成员使用的功能</h2><div class="fields">'+Object.entries(d.features).map(([k,f])=>opt(f.label,'f.'+k,f.enabled)).join('')+
    '</div><small>群内普通成员受这些开关限制，单独授权可在权限管理中查看。</small>');
 }
 return '<div id="roomForm" class="stack">'+main+vo+policy+'</div>'+actions('saveRoom','保存会话设置');
}
const actions=(id,name)=>'<div class="action-bar">'+btn('reloadPage','重新读取')+btn(id,name,'primary')+'</div>';
async function saveRoom(){
 const prior=work.room,changes={};
 for(const field of document.querySelectorAll('#roomForm [data-opt]')){
  if(!field.reportValidity())return;
  if(field.dataset.keep&&field.value==='')continue;
  const key=field.dataset.opt;
  const value=field.type==='checkbox'?field.checked:field.type==='number'?field.valueAsNumber:field.value;
  if(key.startsWith('f.')){
   const name=key.slice(2);
   if(value!==prior.features[name].enabled)(changes.features??={})[name]=value;
  }else if(value!==(prior.voice[key]??prior.group[key]??prior[key]))changes[key]=value;
 }
 if(!Object.keys(changes).length){pending();toast('没有更改');return}
 if(changes.all&&!await ask('开启群内全量转写？','群内语音会提交给百炼识别，可能产生费用。'))return;
 if(changes.enabled!==undefined&&!await ask(changes.enabled?'启用这个群？':'停用这个群？',
  '将修改「'+cfg.peers.find(p=>p.id===scopeKey).name+'」的自动回复状态。'))return;
 const updated=await api('room',{scope:scopeKey,revision:prior.revision,changes});
 const peer=cfg.peers.find(p=>p.id===scopeKey);
 if(peer)Object.assign(peer,{persona:updated.persona,enabled:updated.enabled});
 await showPage(true);toast('会话设置已生效');
}
async function studio(n){
 const [role,sound]=await Promise.all([api('persona',{persona:selected,scene:sceneKey}),api('voice',{persona:selected})]);
 if(n!==serial)return '';
 work.role=role;work.sound=sound;
 const settings='<div class="fields">'+choose('roleKey','人设',roleOptions(),selected)+
  choose('sceneKey','提示词场景',[['group','群聊'],['dm','私聊']],sceneKey)+'</div>';
 const body=rolePanel(role);
 const soundPanel=voicePanel(sound);
 const libraryPanel=cloudPanel();
 return card(settings)+'<div class="grid studio"><div id="rolePanel">'+body+'</div><div class="stack"><div id="voicePanel">'+soundPanel+'</div><div id="cloudPanel">'+libraryPanel+'</div></div></div>';
}
function rolePanel(role){
 return card(titleRow('人设提示词',chip(role.custom?'线上自定义':'内置正文'))+
  '<label>当前生效内容<textarea id="roleText" maxlength="30000" spellcheck="false">'+esc(role.prompt)+'</textarea></label>'+
  '<small>修改会影响使用这个角色的全部'+(sceneKey==='group'?'群聊':'私聊')+'。另一场景与角色元数据保持原样。</small>'+
  row(btn('saveRole','保存提示词','primary')+(role.custom?btn('resetRole','恢复内置正文'):'')+btn('tab3','模拟聊天 ↗')));
}
function voicePanel(sound){
 const choices=[['original',sound.bound?'原始绑定 · 云端音色':'人设默认音色'],...Object.entries(labels),...Object.entries(sound.library)];
 return card(titleRow('角色音色',chip(sound.locked?'复刻音色已锁定':sound.system||'人设音色'))+
  choose('voiceNameKey','群聊与私聊共用',choices,sound.selected)+
  input('voiceRate','语速（0.5 – 2）',sound.rate,'type="number" required min="0.5" max="2" step="0.01"')+
  row(btn('saveVoice','保存音色','primary')+(sound.overridden?btn('resetVoice','恢复原音色'):''))+
  '<small>原始云端绑定会保留。试听使用已保存音色，百炼会按用量计费。</small>'+
  choose('emotion','试听情绪',[['neutral','日常'],['happy','开心'],['sad','委屈'],['surprised','惊讶']],'neutral')+
  row(btn('tryVoice','试听已保存音色'))+'<div id="playback" class="stack"></div>');
}
function cloudPanel(){
 return card('<details><summary>添加云端音色</summary><div class="stack">'+
  input('libraryName','显示名称','','maxlength="60" autocomplete="off"')+
  input('cloudId','已有音色 ID','','autocomplete="off" type="password"')+row(btn('registerCloud','验证并登记'))+
  '<div class="line"><h3>使用授权样本复刻</h3></div><p>仅支持单声道 16 位 WAV，最长 30 秒，最多 8 MiB。</p>'+
  '<label>音频样本<input id="voiceFile" type="file" accept=".wav,audio/wav"></label>'+
  '<label class="check"><input type="checkbox" id="authorized">我已取得样本使用及音色复刻授权</label>'+
  row(btn('enrollCloud','提交至百炼复刻'))+'</div></details>');
}
function simulation(){
 return simulate().replace('全部工具可用。','使用所选场景的已保存提示词。');
}
async function registerVoice(enroll){
 const name=$('#libraryName').value.trim();
 if(!name)throw Error('请填写显示名称');
 const args={name};
 if(enroll){
  const file=$('#voiceFile').files[0];
  if(!file||file.size>8*1024*1024||!$('#authorized').checked)throw Error('请选择有效样本并确认授权');
  if(!await ask('上传到百炼复刻？','创建音色可能产生费用。成功后先加入音色库，保存选择后才会替换当前音色。'))return;
  args.authorized=true;
  args.sample=await new Promise((resolve,reject)=>{
   const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=reject;
   reader.readAsDataURL(file);
  });
 }else{
  args.id=$('#cloudId').value.trim();
  if(!args.id)throw Error('请填写要登记的云端音色 ID');
 }
 await api(enroll?'enroll':'register',args);
 work.sound=await api('voice',{persona:selected});
 $('#voicePanel').innerHTML=voicePanel(work.sound);
 $('#cloudPanel').innerHTML=cloudPanel();
 pending('voice',false);
 toast('已加入音色库，就绪后可选择并保存');
}
async function roleAction(id){
 if(['tryVoice','simulate'].includes(id)){
  const preview=id==='tryVoice';
  const result=$(preview?'#playback':'#player');
  result.textContent=preview?'正在合成…':'正在模拟…';
  try{
   const d=await (preview?api('preview',{persona:selected,emotion:$('#emotion').value}):
     api('simulate',{persona:selected,text:$('#message').value,group:$('#simScope').value==='group',admin:$('#simAdmin').checked}));
   d.voice=people[selected]?.bound?'角色绑定音色':people[selected]?.voice;
   showAudio(d,result);
  }catch(e){result.textContent=e.message}
  return;
 }
 if(id==='clear'){$('#message').value='';$('#player').replaceChildren();return}
 const role=id.endsWith('Role'),reset=id.startsWith('reset');
 if(['registerCloud','enrollCloud'].includes(id)){
  if(dirtyParts.has('voice')&&!await ask('重新加载音色库？','未保存的音色选择与语速将被清除。'))return;
  return registerVoice(id==='enrollCloud');
 }
 if(role){
  const text=sceneKey==='group'?'群聊':'私聊';
  if(!await ask(reset?'恢复内置正文？':'保存这份提示词？','此操作会更新使用「'+names[selected]+'」的全部'+text+'。'))return;
  work.role=await api('persona',{persona:selected,scene:sceneKey,revision:work.role.revision,...(reset?{reset:true}:{prompt:$('#roleText').value})});
  $('#rolePanel').innerHTML=rolePanel(work.role);
 }else{
  const rate=$('#voiceRate');
  if(!reset&&!rate.reportValidity())return;
  if(reset&&!await ask('恢复原音色？','将恢复原始音色和语速，对该角色的群聊和私聊同时生效。'))return;
  work.sound=await api('voice',{persona:selected,revision:work.sound.revision,...(reset?{reset:true}:{selected:$('#voiceNameKey').value,rate:rate.valueAsNumber})});
  $('#voicePanel').innerHTML=voicePanel(work.sound);
  Object.assign(people[selected],{voice:work.sound.system,bound:work.sound.bound,rate:work.sound.rate});
 }
 pending(role?'role':'voice',false);
 toast(role?'提示词已生效':'音色设置已生效');
}
function captureBudget(input){
 const key=input.id;
 if(key==='budgetDaily'||key==='budgetMonthly')pending('budget');
 if(!['groupDaily','groupMonthly'].includes(key))return;
 const scope=$('#budgetScope').value;
 const values={daily:$('#groupDaily').value.trim(),monthly:$('#groupMonthly').value.trim()};
 const clean=Object.fromEntries(Object.entries(values).filter(([,v])=>v!==''));
 if(Object.keys(clean).length)work.budget.groups[scope]=clean;
 else delete work.budget.groups[scope];
 pending('budget');
}
const currency='inputmode="decimal" pattern="[0-9]{1,10}([.][0-9]{1,9})?" maxlength="20"';
function groupBudgetHTML(scope){
 const caps=work.budget.groups[scope]||{};
 return input('groupDaily','群每日预算（元）',caps.daily||'',currency+' placeholder="仅受全局限制"')+
  input('groupMonthly','群每月预算（元）',caps.monthly||'',currency+' placeholder="仅受全局限制"');
}
function drawBudgetGroup(){
 const scope=$('#budgetScope').value;
 $('#groupCaps').innerHTML=groupBudgetHTML(scope);
}
async function budgetView(n){
 const data=await api('budget');
 if(n!==serial)return '';
 work.budget=data;
 const groups=peersOf(true),group=groups.find(p=>p.id===scopeKey)||groups[0];
 const panel=titleRow('全局预算',chip(data.overridden?'线上覆盖':'环境默认值'))+
  '<div class="fields">'+input('budgetDaily','每日上限（元）',data.daily,currency+' required')+
   input('budgetMonthly','每月上限（元）',data.monthly,currency+' required')+'</div>'+
  (group?choose('budgetScope','分群预算',groups.map(p=>[p.id,p.name]),group.id)+
   '<div class="fields" id="groupCaps">'+groupBudgetHTML(group.id)+'</div>':'')+
  '<small>用量含预留，按北京时间结算。分群金额留空表示仅受全局限制。填 0 会拦截对应范围内的后续请求。</small>'+
  row(btn('saveBudget','保存预算','primary')+(data.overridden?btn('resetBudget','恢复环境默认值'):''));
 const bill=card(titleRow('费用明细',chip('人民币'))+'<div class="fields">'+
  choose('billPeriod','周期',[['今天','今天'],['本月','本月']],'今天')+
  choose('billBy','分组',['','会话','人设','日期','消息'].map(v=>[v,v||'模型']),'')+'</div><pre id="bill"></pre>');
 return '<div class="cards">'+stats('今日费用',money(info.daily[info.day]||0),'日预算 ¥'+data.daily)+
  stats('本月费用',money(info.month),'月预算 ¥'+data.monthly)+stats('本月调用',info.calls+' 次','含 '+info.unpriced+' 次未定价')+
  '</div><div class="grid studio">'+card(titleRow('近七日费用')+chart()+'<small>估算包含预留，未定价调用不计金额。</small>')+
  '<section id="budgetForm" class="card stack">'+panel+'</section></div>'+bill;
}
async function readBill(){
 const out=$('#bill'),period=$('#billPeriod').value,by=$('#billBy').value;
 const report=await api('report',{period,by});
 if(out.isConnected&&$('#billPeriod').value===period&&$('#billBy').value===by)out.textContent=report.text;
}
async function saveBudget(reset){
 const d=work.budget;
 if(reset&&!await ask('恢复所有预算？','全局和分群预算将恢复到启动配置中的数值。'))return;
 if(!reset)for(const field of document.querySelectorAll('#budgetForm input'))if(!field.reportValidity())return;
 await api('budget',{revision:d.revision,...(reset?{reset:true}:{daily:$('#budgetDaily').value,monthly:$('#budgetMonthly').value,groups:d.groups})});
 await showPage(true);toast('预算已生效');
}
async function accessView(n){
 const d=await api('permissions',{scope:scopeKey});
 if(n!==serial)return '';
 work.grants=d;
 const members=Object.entries(d.members);
 return card(titleRow('群成员授权',chip(members.length+' 名已同步'))+
   '<p>只向当前群中已同步的成员授权。群小管不能向其他成员转授权。</p>'+
   (members.length?'<div class="fields">'+choose('member','成员',members.map(([k,v])=>[k,v+' · '+k.slice(-5)]),members[0][0])+
   choose('cap','权限',Object.entries(d.caps),'group_mod')+'</div>'+row(btn('grantMember','授予权限','primary')):
   noData('暂无已同步成员，请等待微信心跳更新。')))+
   card(titleRow('当前权限',chip(d.grants.length+' 条'))+
    (d.grants.map((item,i)=>'<div class="between line">'+row('<strong>'+esc(d.members[item.user]||'未同步成员')+'</strong>'+
      chip(d.caps[item.capability]||item.capability))+btn('revoke-'+i,'撤销','danger')+'</div>').join('')||noData('本群没有单独授权')));
}
async function grant(id){
 const d=work.grants,grant=id==='grantMember';
 const item=grant?{user:$('#member').value,capability:$('#cap').value}:d.grants[Number(id.slice(7))];
 if(!await ask(grant?'授予群内权限？':'撤销群内权限？',(d.members[item.user]||'未同步成员')+' · '+d.caps[item.capability]+'，仅对当前群生效。'))return;
 await api('grant',{scope:scopeKey,revision:d.revision,...item,grant});
 await showPage(true);toast('群内权限已更新');
}
