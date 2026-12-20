'use strict';
// The existing console owns the shell, navigation, accessible dialog and form helpers.
const v3 = (() => {
 const phone = onlineMode === 'phone', loginKey = 'onlineLogin';
 const state = {views:[],actions:{},changes:{},edits:new Set(),caps:[],scope:null,revision:'',busy:false};
 const errors = {
  cost_limit:'本次请求超过剩余费用额度',unpriced_model:'当前模型与配置的单价不匹配',
  group_unavailable:'群目录暂不可用，刷新后再试',
  unavailable:'权限不足或内容已不可用',invalid_request:'请检查输入内容',invalid_arguments:'请检查输入内容',
  request_conflict:'这个请求已用于另一项操作',duplicate_job:'已有同样的日程',schedule_limit:'当前日程数量已达上限',
  stale_job:'这条日程已经变化，请重新加载',job_busy:'日程正在执行',job_due:'已经到点，请检查本次运行记录',
  agent_forbidden:'请检查该成员在本群的定时委托和任务所需权限',
  job_connection_changed:'委托绑定的模型连接已变更，请恢复原连接或重新创建委托',
  report_forbidden:'需要群报和历史读取权限',repeat_forbidden:'该成员没有循环提醒权限',watch_forbidden:'缺少群消息监听权限',
  skill_disabled:'相关能力已关闭',invalid_schedule:'请检查触发时间和周期',invalid_reminder:'提醒正文需要 1–200 个字，不能包含 @ 或换行',
  interval_too_short:'间隔小于当前会话允许的最短时间',invalid_grants:'请选择本会话已确认的成员',
  invalid_video_settings:'请检查视频时长及体积，转码目标不能大于发送上限',invalid_voice_settings:'请检查语音时长和全量转写的条件',
  invalid_share_settings:'启用其他分享选项需要先允许读取链接',invalid_media_policy:'关闭图片接收时需要同时停止索引',
  invalid_persona:'请检查角色名称、提示词和音色 ID',invalid_limits:'请检查配额范围和服务端上限',
  invalid_schedule_policy:'个人上限不可超过会话上限，请检查日程间隔',invalid_sticker:'请使用 1–24 字的普通表情标签',
  sticker_unavailable:'原图已不可用',preview_used:'该样例已经提交',daily_limit:'本会话今天的模型额度已用完',
  access_changed:'权限或素材已变化，请重新加载',busy:'服务繁忙，请稍后再试',no_pending_work:'当前已没有可取消的步骤',
 };
 const key = () => Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,'0')).join('');
 const allowed = right => state.owner || state.caps.includes(right);
 const option = (v,label,current) => '<option value="'+esc(v)+'" '+(v===current?'selected':'')+'>'+esc(label)+'</option>';
 const title = (name,extra='') => between('<h2>'+esc(name)+'</h2>',extra);
 const empty = text => '<p class="empty">'+esc(text)+'</p>';
 const flag = (v,ok) => '<span class="signal '+(ok?'good':'bad')+'"><i></i>'+esc(v)+'</span>';
 const stamp = (v,full=false) => v>0?new Date(v+8*3600000).toISOString().slice(full?0:5,19).replace('T',' '):'暂无';
 function note(msg='',reload=false) {
  $('#notice').hidden=!msg;
  $('#notice').innerHTML=esc(msg)+(reload?' '+btn('reload','重新加载'):'');
 }
 function fail(e){
  if(e.code==='session_expired') return signedOut('登录已过期，请重新连接');
  if(e.code==='stale_revision') return note('另一端已修改设置。当前草稿仍在，请核对后重新加载。',true);
  if($('#loginError')) $('#loginError').textContent=e.message;
  else note(e.message, !!token);
 }
 async function send(action,body){
  let r, result;
  try {
   const headers={'Content-Type':'application/json'};
   if(token && action!=='login') headers.Authorization='Bearer '+token;
   r=await fetch('/api/'+action,{method:'POST',headers,cache:'no-store',credentials:'omit',redirect:'error',body:JSON.stringify(body)});
   result=await r.json();
  } catch {throw new Error('连接中断，请检查网络并重新加载')}
  if(!r.ok) {
   const code=result.code||(r.status===403 && action!=='login'?'session_expired':'');
   throw Object.assign(new Error(errors[code]||result.error||'操作未完成，请检查设置'),{code});
  }
  return result;
 }
 const get=(path,args={})=>send('control',{method:'GET',path,args});
 const post=(path,values={})=>send('control',{method:'POST',path,args:{request_id:key(),...values}});
 function pending(section,changed=true){
  if(!section) state.edits.clear();
  else if(changed) state.edits.add(section);
  else state.edits.delete(section);
  dirty=!!state.edits.size;
  document.body.classList.toggle('unsaved',dirty);
 }
 const leave=()=>!dirty || ask('放弃当前草稿？','未保存的修改会丢失。');
 async function patch(section,values){
  const result=await send('control',{method:'PATCH',path:'/v3/scopes/'+state.scope.id,
   args:{section,values,revision:state.revision,request_id:key()}});
  state.revision=result.revision;
  pending(section,false);
  if(!dirty)await open();
  else Object.assign(state.scope.settings[section]||{},values);
  toast('已保存');
 }
 function signedOut(reason=''){
  token=''; sessionStorage.removeItem(loginKey); pending(); note();
  Object.assign(state,{scope:null,owner:false,caps:[],plans:[],devices:[],items:[],chosen:null});
  if(dialog.open)dialog.close('cancel');
  for(const k of Object.keys(state.actions))if(k.startsWith('save-')&&k!=='save-grants')delete state.actions[k];
  document.body.classList.add('sign-in');
  $('nav').innerHTML='';
  const entry=phone?'<form id="phoneLogin" class="stack"><label>动态验证码<input id="deviceCode" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9]{6}" maxlength="6" required></label><button class="primary">登录</button></form>':
   '<p>请从 Mac 启动器重新打开控制台。</p>';
  page.innerHTML='<section class="card stack" id="onlineLogin"><div class="access-brand">'+$('.brand').innerHTML+'</div><h1>登录控制台</h1>'+entry+'<p role="alert" id="loginError">'+esc(reason)+'</p></section>';
  if(phone)$('#phoneLogin').onsubmit=e=>{e.preventDefault();guard(()=>connect({code:$('#deviceCode').value}))};
 }
 const tabRights=[['observe'],['settings','scope','schedule'],['persona','voice','stickers'],['simulate'],['settings'],['observe','history'],['settings','devices'],['grants']];
 async function open(target=tab, id=state.scope?.id, top=false){
  const list=(await get('/v3/scopes')).data;
  state.owner=list.owner;
  state.caps=list.rights;
  const choices=list.scopes, item=choices.find(x=>x.id===id)||choices.find(x=>x.enabled&&x.kind==='group')||choices[0];
  if(!item) {
   document.body.classList.remove('sign-in');state.scope=null;
   page.innerHTML=card(title('尚未发现会话')+'<p>请检查适配器的群目录同步状态。</p>'+btn('reload','刷新'));return
  }
  const result=await get('/v3/scopes/'+item.id);
  const snap=result.data, enabledTabs=tabRights.map(rights=>rights.some(allowed));
  target=enabledTabs[target]?target:enabledTabs.indexOf(true);
  const prev=state.scope, prevRevision=state.revision;
  state.scope=snap;
  state.revision=result.revision;
  let body;
  try {
   body=snap.enabled || target===6 || target===1 ? await state.views[target](snap) :
    card(title('会话已停用')+'<p>启用后可管理这项设置。</p>'+btn('tab1','会话管理'));
  } catch(e){state.scope=prev;state.revision=prevRevision;throw e}
  tab=target;pending();note();renderNav();
  document.body.classList.remove('sign-in');
  document.querySelectorAll('nav button').forEach((b,i)=>b.hidden=!enabledTabs[i]);
  $('#crumb').textContent='微信 Agent V3  /  '+(phone?'手机私网':'Mac 私有连接');
  headerStatus(snap);
  const counts=new Map();
  for(const x of choices)counts.set(x.kind+x.peer,(counts.get(x.kind+x.peer)||0)+1);
  const select=choices.map(x=>option(x.id,(x.kind==='group'?'群聊':'私聊')+' · '+(x.name?x.name+' · ':'')+x.peer+
   (x.available===false?' · 目录未确认':x.enabled?'':' · 已停用')+
   (counts.get(x.kind+x.peer)>1?' · '+x.id.slice(0,8):''),snap.id)).join('');
  page.innerHTML='<div class="v3-bar"><select aria-label="当前会话" id="v3Scope">'+select+'</select>'+
   btn('reload','刷新')+'<small id="v3Time">北京时间 · '+stamp(snap.now).slice(-8)+'</small></div>'+body;
  if(top)window.scrollTo(0,0);
 }
 function headerStatus(snap){
  const t=stamp(snap.now).slice(-8),status=$('#status'),dev=snap.monitor?.adapter;
  if($('#v3Time'))$('#v3Time').textContent='北京时间 · '+t;
  $('footer small').textContent='更新于 '+t+' · 北京时间';
  status.textContent=!snap.enabled?'已停用':!dev?'已连接':dev.ready?'收发就绪':!dev.fresh?
   (dev.seen?'心跳超时':'无设备心跳'):dev.receiving?'仅接收':'接收异常';
  status.className='badge '+(snap.enabled&&(!dev||dev.ready)?'on':'warn');
 }
 let polling=false;
 async function refresh(){
  if(!token||!state.scope||polling||state.busy||document.hidden)return;
  const session=token,scope=state.scope;
  polling=true;
  try{
   const response=await get('/v3/live/'+scope.id);
   if(session!==token||state.busy||scope!==state.scope)return;
   const snap=response.data;
   headerStatus(snap);
   if(response.revision!==state.revision){
    if($('#notice').hidden)note('设置已更新，重新加载后可查看最新版本。',true);
    return;
   }
   if(tab===0&&snap.enabled&&!$('#traceDetail')?.children.length){
    Object.assign(scope,snap);
    const bar=$('.v3-bar');
    while(bar.nextSibling)bar.nextSibling.remove();
    bar.insertAdjacentHTML('afterend',state.views[0](scope));
   }
  }catch(e){
   if(token!==session)return;
   if(e.code==='session_expired'||e.code==='unavailable')signedOut('登录或授权已失效');
   else {$('#status').textContent='连接中断';$('#status').className='badge warn'}
  }finally{polling=false}
 }
 document.addEventListener('visibilitychange',refresh);
 window.addEventListener('pageshow',e=>{if(e.persisted)refresh()});
 setInterval(refresh,15000);
 async function connect(credentials){
  if(credentials){
   token=(await send('login',credentials)).token;
   sessionStorage.setItem(loginKey,token);
  }
  if(!token) return signedOut();
  await open();
 }
 async function guard(work){
  if(state.busy)return;
  state.busy=true;
  $('#toast').hidden=true;
  page.setAttribute('aria-busy','true');
  page.inert=true;
  try {await work()} catch(e){fail(e)}
  finally {page.inert=false;page.removeAttribute('aria-busy');state.busy=false}
 }
 function edit(e){
  const group=e.target.closest('[data-edit]');
  if(group)pending(group.dataset.edit);
 }
 document.addEventListener('input',edit);
 document.addEventListener('change',e=>{
  edit(e);
  const t=e.target;
  if(t.id==='v3Scope') {
   const id=t.value;t.value=state.scope.id;
   guard(async()=>{if(await leave())await open(tab,id,true)});
  } else if(state.changes[t.id])guard(()=>state.changes[t.id](t));
 });
 document.addEventListener('click',e=>{
  const b=e.target.closest('button');
  if(!b||b.closest('dialog'))return;
  const a=b.dataset.act;
  if(b.id==='exit')return guard(async()=>{
   if(!await leave())return;
   try {await send('exit',{})} finally {signedOut()}
  });
  if(!a)return;
  guard(async()=>{
   if(a==='reload'||/^tab[0-7]$/.test(a)){
    if(await leave())await open(a==='reload'?tab:Number(a.slice(3)),undefined,true);
   }else if(state.actions[a])await state.actions[a](b);
   else if(/^trace-[a-f0-9]{32}$/.test(a))await state.actions.trace(a.slice(6));
   else if(/^thumb-\d+-\d+$/.test(a))await state.actions.thumb(...a.split('-').slice(1).map(Number));
   else if(/^(removeSticker|revoke|editPlan|changePlan)-\d+$/.test(a)){
    const [action,id]=a.split('-');await state.actions[action](Number(id),b);
   }
  });
 });
 window.addEventListener('DOMContentLoaded',()=>{
  tabs[4]='用量与预算';
  const entry=invitation.split('.');invitation='';
  if(entry[1]==='video')tab=6;
  guard(()=>connect(!phone&&entry[0]?{ticket:entry[0]}:null));
 },{once:true});
 return Object.assign(state,{allowed,option,title,empty,flag,stamp,get,post,patch,open,leave,pending,note,key});
})();
