'use strict';
(() => {
 const {views,actions,changes,flag,title,empty,option,stamp,patch,get,post,allowed}=v3;
 const skills={
  archive:'历史检索与词云',charts:'按数据绘图',sandbox:'隔离计算',illustrations:'本地插画',grounded_memory:'分层记忆',dialogue:'对话',fortune:'今日运势',group_insights:'群报与总结',
  group_notes:'群共享记忆',image_history:'历史找图',memory:'个人记忆',quote_management:'管理金句',quotes:'查询金句',
  hosted_image:'模型生图（会消耗额度或计费）',hosted_search:'模型内置搜索',
  schedules:'定时任务',search:'公开搜索',share_media:'分享中的图片和视频',shares:'分享解读',stickers:'发送表情',
  vision:'识图',voice_input:'语音输入',voice_output:'语音回复'
 };
 const rights={
  'chat.reply':'对话与人设互动','chat.mention':'点名其他成员','memory.personal':'本人偏好与记忆','schedule.personal':'个人提醒',
  'files.read':'读群文件','files.send':'发送文件','mcp.write':'外部服务写入',
  'charts.draw':'绘图','images.create':'创建插画','hosted.image':'使用模型生图额度','sandbox.run':'使用隔离计算','history.read':'读取历史','links.media':'提取分享媒体','links.read':'读取链接','links.render':'使用受控浏览器',
  'media.read':'查看图片','memory.manage':'管理群记忆','quotes.manage':'管理金句','schedule.agent':'定时委托与问题跟进',
  'schedule.repeat':'循环提醒','schedule.report':'定时群报','schedule.watch':'事件监听','voice.transcribe':'转写他人语音','web.search':'网页搜索'
 };
 const fields=body=>'<div class="fields">'+body+'</div>';
 const text=(path,label,v)=>'<label class="wide">'+esc(label)+'<textarea id="roleText" maxlength="4096" data-path="'+esc(path)+'">'+esc(v)+'</textarea></label>';
 const bool=(path,label,v)=>check(label,path,v).replace('class="check"','class="check option"');
 const scope=()=>v3.scope;
 const custom=()=>Object.entries(scope().services.web.durations);
 function profiles(s){
  if(!custom().length)return '';
  return '<h3>扩展视频时长</h3><p>留空沿用扩展默认值，填 0 使用通用时长。</p>'+fields(custom().map(([name,n])=>
   '<label>'+esc(name)+'（秒）<input data-profile="'+esc(name)+'" type="number" min="0" max="1800" placeholder="默认 '+n+'" value="'+esc(s.site_duration_s[name])+'"></label>'
  ).join(''));
 }
 function editor(id,heading,description,specs,extra='',badge=''){
  const group=scope().settings[id];
  if(!group)return '';
  const html=specs.map(([name,label,type,min,max])=>{
   if(!name)return '';
   const path=id+'.'+name,value=group[name];
   if(typeof value==='boolean')return bool(path,label,value);
   if(type==='long')return text(path,label,value);
   if(typeof type==='object')return select(label,path,value,type);
   if(typeof value==='number')return field(label,path,value,'required type="number" min="'+type+'" max="'+min+'"');
   return field(label,path,value,'autocomplete="off" '+(type||''));
  }).join('');
  actions['save-'+id]=async()=>{
   const box=$('[data-edit="'+id+'"]'), values=Object.create(null);
   const invalid=box.querySelector(':invalid');
   if(invalid)throw Error('请检查“'+invalid.closest('label').textContent.trim()+'”的值和范围');
   for(const input of box.querySelectorAll('[data-path]')){
    const k=input.dataset.path.slice(id.length+1);
    const v=input.type==='checkbox'?input.checked:input.type==='number'?input.valueAsNumber:input.value;
    if(v!==group[k])values[k]=v;
   }
   if(id==='video'&&custom().length){
    const nodes=[...box.querySelectorAll('[data-profile]')];
    if(nodes.some(n=>String(group.site_duration_s[n.dataset.profile]??'')!==n.value))
     values.site_duration_s=Object.fromEntries(nodes.filter(n=>n.value!=='').map(n=>[n.dataset.profile,n.valueAsNumber]));
   }
   if(!Object.keys(values).length){v3.pending(id,false);return toast('没有改动')}
   if(id==='profile'&&values.enabled===false&&!await ask('关闭跨群画像？','当前群关联的授权字段将撤销。'))return;
   if(id==='voice'&&values.transcribe_all&&!await ask('开启全群语音转写？','群中收到的语音将提交给已配置的识别服务。请确保已获得授权。'))return;
   if(id==='skills'&&['schedules','group_insights','archive'].some(k=>values[k]===false)&&
      !await ask('关闭相关能力？','依赖这些能力的日程会暂停，重新开启后需逐项恢复。'))return;
   await patch(id,values);
  };
  return '<section data-edit="'+id+'" class="card stack editor">'+title(heading,badge)+
   (description?'<p>'+esc(description)+'</p>':'')+fields(html)+extra+
   '<div class="save-row">'+btn('save-'+id,'保存'+heading,'primary')+'</div></section>';
 }
 v3.editor=editor;
 v3.memberOptions=(s,current='')=>s.members.map(m=>option(m.actor,(m.name?m.name+' · ':'')+m.actor,current)).join('');
 views[4]=s=>{
  const used=s.services.used,m=s.services.model;
  return editor('limits','记忆与模型用量','调低记忆上限只限制新增。每日调用上限填 0 表示不额外限制，模拟聊天也会使用额度。',[
   ['personal_facts','每人记忆条数',0,16],[s.kind==='group'?'shared_facts':'','群共享记忆条数',0,16],
   ['max_calls','每轮模型调用次数',1,m.max_calls],['daily_calls','每日模型调用次数',0,100000],
   ['per_turn','单轮用量上限',m.reserve+1,m.per_turn]
  ],'<small>每次请求按输入字节估算，另预留 '+m.reserve+' 单位。服务端单轮最多 '+m.per_turn+' 单位。</small>',chip('今日已用 '+used.calls+' 次'))+
  editor('schedule_policy','日程配额','暂停中的日程仍占用名额。',[
   ['per_member','个人上限',1,15],['per_scope','会话上限',1,500],['min_interval','最短间隔（分钟）',5,1440]
  ],'',chip('当前 '+used.schedules+' 项'))+
  editor('watch_policy','事件监听','每天的检查和通知分别计数。',[
   ['daily_checks','每日检查次数',1,2000],['max_daily','每日通知次数',1,100],['cooldown_s','通知冷却（秒）',30,86400]
  ],'',chip('今日检查 '+used.checks+' 次 · 通知 '+used.notices+' 次'))+
  editor('history_index','本群语义检索','本地处理获准的普通文字。切换范围会清除旧索引并按新范围重建，关闭后保留聊天原文。',[
   ['mode','本地索引',{off:'关闭',new:'仅新消息',all:'新消息和历史消息'}]
  ],'',chip(s.services.history_index?.available?'已索引 '+s.services.history_index.count+' 条'+
   (s.services.history_index.reranker?' · 本地精排可用':''):'编码服务未接入'))+
  editor('recall','回忆线索','旧版规划器开启后，每轮至多额外调用一次模型。原生工具对话由模型按需查找。',[
   ['mode','生成方式',{off:'关闭',on_demand:'检索无结果时',always:'每轮尝试'}],
   ['max_daily','每日次数',0,10000],['timeout_ms','等待时间（毫秒）',250,10000]
  ]);
 };
 function library(s){
  const lib=s.stickers;
  if(!lib)return '';
  const items=lib.labels.map((label,i)=>between(esc(label),btn('removeSticker-'+i,'移除','danger'))).join('');
  const add=lib.can_add?'<button type="button" data-act="history" data-picker="yes">从消息中选择</button>':
   '<p>添加表情需要开启图片接收，并具有原文、图片和表情管理权限。</p>';
  return card(title('表情库',chip(lib.role))+(items||empty('这个角色在当前会话还没有表情'))+add)+
   '<div id="rawHistory"></div><div id="chosenImage"></div>';
 }
 views[2]=s=>{
  const svc=s.services?.voice;
  const usage=svc?row(flag('识别服务'+(svc.input?'已连接':'未接入'),svc.input)+flag('合成服务'+(svc.output?'已连接':'未接入'),svc.output))+
   line('今日已用','语音识别 '+svc.used_asr+' 次 · 合成 '+svc.used_tts+' 次'):'';
  return editor('persona','角色','仅影响当前会话。角色名称也用于区分表情库。',[
   ['name','角色名称','required maxlength="48"'],['voice','已授权的音色 ID','maxlength="256" placeholder="留空沿用默认音色"'],
   ['style','角色提示词','long']
  ])+editor('voice','语音','输入和回复可分别开关，实际可用性取决于服务端配置。',[
   ['input_enabled','识别语音消息'],['output_enabled','允许语音回复'],
   [s.kind==='group'?'transcribe_all':'','转写全群语音'],['max_duration','最长语音（秒）',1,30],
   ['daily_asr','每日识别上限',1,10000],['daily_tts','每日合成上限',1,10000]
  ],usage)+library(s);
 };
 actions.thumb=async(seq,ordinal)=>{
  const src={seq,ordinal};
  const res=await post('/v3/stickers/'+scope().id+'/thumbnail',src);
  v3.chosen={...src,proof:res.data.proof,revision:res.revision};
  const slot=$('#chosenImage')||$('#rawHistory');
  slot.innerHTML=card(title('保存到当前角色',chip(scope().stickers.role))+
   '<img class="sticker-thumb" alt="原图缩略图" src="data:image/png;base64,'+esc(res.data.image)+'">'+
   '<label>表情标签<input id="stickerLabel" required maxlength="24"></label>'+
   row(btn('discardThumb','取消')+btn('saveSticker','保存表情','primary')));
  slot.scrollIntoView({block:'nearest'});
 };
 actions.discardThumb=()=>{
  ($('#chosenImage')||$('#rawHistory')).innerHTML='';v3.chosen=null;
 };
 actions.saveSticker=async()=>{
  const label=$('#stickerLabel').value.trim();
  if(!label)return toast('请先填写表情标签');
  if(!v3.chosen||!await v3.leave())return;
  if(scope().stickers.labels.includes(label)&&!await ask('覆盖同名表情？',label))return;
  await post('/v3/stickers/'+scope().id+'/changes',{...v3.chosen,action:'save',label});
  await v3.open();toast('表情已保存');
 };
 actions.removeSticker=async i=>{
  const label=scope().stickers.labels[i];
  if(!await v3.leave()||!await ask('从当前角色移除表情？',scope().stickers.role+' · '+label))return;
  await post('/v3/stickers/'+scope().id+'/changes',{action:'remove',revision:v3.revision,label});
  await v3.open();toast('表情已移除');
 };
 function web(s){
  if(!s.settings.web)return '';
  const w=s.services.web;
  return editor('web','链接分享','关闭自动摘要后，仍可按权限明确询问链接。',[
   ['enabled','允许读取链接'],[s.kind==='group'?'auto':'','自动摘要单条分享'],
   ['browser','允许扩展使用隔离浏览器'],['search','允许公开搜索']
  ],row(flag('网页读取'+(w.available?'可用':'未接入'),w.available)+flag('浏览器'+(w.browser?'可用':'未开启'),w.browser)+
   flag('搜索'+(w.search?'可用':'未开启'),w.search)))+
  editor('video','视频设置','体积用 MiB，时长用秒。转码目标不能超过发送上限。搜图候选数为 0 时沿用发送上限，增加候选会多用图片审核额度。',[
   ['enabled','允许处理分享媒体'],['max_images','每次最多发送图片数',0,4],
   ['search_candidates','搜图候选上限',0,5],['download_mb','转发下载上限',0,200],
   ['target_mb','转码目标大小',0,100],['send_mb','发送体积上限',1,200],['duration_s','通用转发时长',0,3600],
   ['analysis_mb','主动解读体积',0,100],['analysis_s','主动解读时长',1,1800],['analysis_timeout_s','主动解读超时',0,120]
  ],profiles(s.settings.video),flag(w.media?'媒体服务可用':'媒体服务未开启',w.media))+
  editor('media','图片接收','历史补建只处理已获授权的本地原图。关闭索引会移除衍生索引。',[
   ['enabled','接收图片'],['indexing','相似图片索引',{off:'关闭',new:'只处理新图片',all:'同时补建历史图片'}]
  ],'',flag(s.services.model.vision?'模型支持识图':'模型未启用识图',s.services.model.vision));
 }
 views[6]=async s=>{
  let devices='';
  if(v3.owner){
   const reply=await get('/v3/devices');
   v3.devices=reply.data;v3.deviceRevision=reply.revision;
   devices=card(title('已登录设备',chip(reply.data.length+' 台'))+reply.data.map((d,i)=>
    '<div class="between line"><div><b>'+(d.audience==='mac'?'Mac':'手机')+' · '+d.id.slice(-6)+'</b>'+
     '<p>'+(d.s?'指定群':'管理员')+' · 最近使用 '+stamp(d.seen*1000)+'</p></div>'+
     (d.current?chip('当前设备'):btn('revoke-'+i,'撤销登录','danger'))+'</div>').join(''));
  }
  const switches=s.settings.skills;
  const image=s.services?.image_service;
  const generation=image?line('模型生图',
   ({responses:'原生工具',images:'独立图片接口',single_png:'已验证服务'}[image.route]||'已配置')+' · '+
   ({fixed:'固定费用',included:'使用套餐额度',metered:'按用量计费'}[image.billing]||'计费待核实')+
   ' · 本群今日请求 '+image.used+(image.limit?' / '+image.limit:'')+' 次'):
   (s.services?.model?line('模型生图','尚未配置生图连接'):'');
  return (s.enabled?web(s):'')+(switches?editor('skills','能力开关','会话能力还需满足成员授权和服务端配置。',
   Object.keys(switches).sort().map(k=>[k,skills[k]||k]),generation):'')+devices+
   card(between('<h2>外观</h2>',btn('theme',document.body.classList.contains('dark')?'使用浅色':'使用深色')));
 };
 actions.revoke=async i=>{
  const d=v3.devices[i];
  if(!await v3.leave()||!await ask('撤销此设备的登录？',(d.audience==='mac'?'Mac':'手机')+' · '+d.id.slice(-6)))return;
  await post('/v3/devices/'+d.id+'/revoke',{revision:v3.deviceRevision});
  await v3.open();toast('登录已撤销');
 };
 actions.theme=b=>{
  const active=document.body.classList.toggle('dark');
  localStorage.dark=active?'1':'0';
  b.textContent=active?'使用浅色':'使用深色';
 };
 function permissions(member){
  if(!member)return empty('没有已确认身份的成员');
  const caps=new Set(member.explicit_grants),denied=new Set(member.explicit_denials),live=new Set(member.capabilities);
  const items=scope().capabilities.map(k=>{
   const state=live.has(k)?(caps.has(k)?'可用':'继承群设置'):(denied.has(k)?'已拒绝':'未生效');
   return '<div class="stack"><strong>'+esc(rights[k]||k)+' · '+state+'</strong>'+row(
    '<label class="check option"><input type="checkbox" data-cap="'+esc(k)+'" '+(caps.has(k)?'checked':'')+'>单独授权</label>'+
    '<label class="check option"><input type="checkbox" data-deny="'+esc(k)+'" '+(denied.has(k)?'checked':'')+'>拒绝</label>')+'</div>';
  });
  return '<div data-edit="grants" class="stack"><p>成员 ID　'+esc(member.actor)+'</p>'+
   '<p>两项都不勾选时继承群设置。拒绝优先，单独授权不能打开群内已关闭的功能。</p>'+fields(items.join(''))+
   between('<small>授权来源 · '+({console:'控制台',service:'服务配置',room:'群设置'}[member.source]||'尚未授权')+'</small>',
    row(btn('clearCaps','恢复继承')+btn('save-grants','保存权限','primary')))+'</div>';
 }
 views[7]=s=>{
  if(!s.enabled)return empty('请先启用会话');
  const who=s.members.find(m=>m.actor===v3.actor)||s.members[0];
  v3.actor=who?.actor;
  return card(title('成员权限',chip('仅当前会话'))+
   '<p>请核对成员 ID。相同昵称可能属于不同成员，授予的能力不能用于转授权。</p>'+
   '<label>选择成员<select id="memberActor">'+v3.memberOptions(s,v3.actor)+'</select></label>'+
   (s.after?btn('loadMembers','载入更多成员'):'')+'<div id="grantEditor">'+permissions(who)+'</div>');
 };
 changes.memberActor=async t=>{
  const actor=t.value;t.value=v3.actor;
  if(!await v3.leave())return;
  v3.actor=t.value=actor;v3.pending();
  $('#grantEditor').innerHTML=permissions(scope().members.find(m=>m.actor===actor));
 };
 actions.clearCaps=()=>{document.querySelectorAll('[data-cap],[data-deny]').forEach(c=>c.checked=false);v3.pending('grants')};
 actions['save-grants']=async()=>{
  const capabilities=[...document.querySelectorAll('[data-cap]:checked')].map(e=>e.dataset.cap);
  const denied=[...document.querySelectorAll('[data-deny]:checked')].map(e=>e.dataset.deny);
  const list=ks=>ks.map(k=>rights[k]||k).join('、')||'无';
  if(!await ask('确认更新此成员的权限？',v3.actor+'\n单独授权 '+list(capabilities)+'\n拒绝 '+list(denied)+'\n其余按群设置执行'))return;
  await patch('grants',{actor:v3.actor,capabilities,denied});
 };
 actions.loadMembers=async b=>{
  const s=scope(), reply=await get('/v3/members/'+s.id,{after:s.after});
  if(reply.revision!==v3.revision)return v3.note('成员授权已变更，请重新加载。',true);
  s.members.push(...reply.data.members);s.after=reply.data.after;
  const t=$('#memberActor')||$('#planOwner');
  t.insertAdjacentHTML('beforeend',v3.memberOptions(reply.data));
  if(!s.after)b.remove();
  toast('已载入 '+s.members.length+' 名成员');
 };
})();
