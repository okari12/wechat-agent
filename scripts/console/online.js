'use strict';
// The shared app supplies navigation, fields, dialogs, chart and video controls.
const stateKey='onlineLogin', phone=onlineMode==='phone';
const readable=(v,yes='正常',no='异常')=>v==null?'未知':v?yes:no;
const localTime=(time,full=false)=>time?new Date(time*1000+28800000).toISOString().slice(full?5:11,19).replace('T',' '):'暂无';
const number=(v,unit='')=>v==null?'—':String(v)+unit;
const duration=v=>v==null?'—':v<1000?Math.round(v)+' ms':(v/1000).toFixed(1)+' 秒';
const age=(stamp,at=info.serviceTime)=>stamp?Math.max(0,Math.round(at-stamp))+' 秒前':'暂无';
const label=(text,tone='good')=>'<span class="signal '+tone+'"><i></i>'+esc(text)+'</span>';
const titleRow=(title,more='')=>between('<h2>'+esc(title)+'</h2>',more);
const noData=text=>'<p class="empty">'+esc(text)+'</p>';
const listOptions=(values,chosen)=>values.map(([k,v])=>'<option value="'+esc(k)+'" '+(k===chosen?'selected':'')+'>'+esc(v)+'</option>').join('');
const choose=(id,title,values,chosen)=>'<label>'+esc(title)+'<select id="'+id+'">'+listOptions(values,chosen)+'</select></label>';
const opt=(title,key,yes,attr='')=>'<label class="check option"><input type="checkbox" data-opt="'+esc(key)+'" '+(yes?'checked ':'')+attr+'>'+esc(title)+'</label>';
const input=(id,title,value,attr='')=>'<label>'+esc(title)+'<input id="'+id+'" value="'+esc(value)+'" '+attr+'></label>';
const notice=(text='')=>{const n=$('#notice');n.textContent=text;n.hidden=!text};
const peersOf=(groups=false)=>cfg.peers.filter(p=>!groups||p.group);
const displayPeer=p=>p.name+' · '+(p.group?'群聊':'私聊')+(p.enabled?'':' · 已停用');
let connected=true, serial=0, scopeKey='', busy=false, work={}, currentLogin=0;
const dirtyParts=new Set();
let entryTab=0, viewMode='traces', rangeHours='24', sceneKey='group', recordCursor=[], monitorTimer;
const validTab=()=>Number.isInteger(tab)&&tab>=0&&tab<tabs.length;
function pending(value='',changed=true){
 if(!value)dirtyParts.clear();
 else if(changed)dirtyParts.add(value);
 else dirtyParts.delete(value);
 dirty=dirtyParts.size>0;
 document.body.classList.toggle('unsaved',dirty);
}
function staleError(){
 return new Error('页面内容已变化，请刷新');
}
function onlineHeader(){
 if(!token||!info)return;
 const h=$('#status'), a=info.adapter;
 const message=!connected?'连接已断开':!a.fresh?'心跳延迟':a.wechatLogin==='offline'?'微信已退出':
  a.wechatWindow==='blocked'?'窗口被阻挡':info.paused?'暂停领取':a.listenerActive===false?'监听异常':
  a.wechatLogin==='online'?'微信在线':'登录未知';
 h.textContent=message;
 h.className='badge '+(message==='微信在线'?'on':'warn');
 $('#crumb').textContent='线上控制台  /  '+(phone?'手机私网':'Mac 私有连接');
 $('.local').innerHTML='<i></i> 线上管理服务';
 $('footer small').textContent='数据更新于 '+localTime(info.serviceTime);
}
function offline(){
 connected=false;
 page.inert=true;
 onlineHeader();
 notice('连接中断，已暂停所有操作。重新连接后请核对表单。');
}
function showLogin(message=''){
 currentLogin++;serial++;
 token='';sessionStorage.removeItem(stateKey);
 document.body.classList.add('sign-in');
 pending();page.inert=false;busy=false;
 if(dialog.open)dialog.close('cancel');
 $('#toast').hidden=true;
 $('#notice').hidden=true;
 $('nav').replaceChildren();
 info=null;cfg=null;work={};people={};scopeKey='';selected=null;
 page.innerHTML='<section id="onlineLogin" class="card stack"><div class="access-brand">'+$('.brand').innerHTML+
  '</div><div><small>线上控制台</small><h1>'+(phone?'输入动态验证码':'通过 Mac 登录')+'</h1></div>'+
  (phone?'<p>打开验证器，输入「微信 Agent」当前的六位动态码。</p><form id="phoneLogin" class="stack">'+
    '<label>动态码<input id="deviceCode" autofocus autocomplete="one-time-code" inputmode="numeric" pattern="[0-9]{6}" minlength="6" maxlength="6" required placeholder="000000"></label>'+
    '<button class="primary" type="submit">登录</button></form>':
    '<p>请重新打开「微信机器人控制台.command」获取一次性登录链接。</p>')+
   '<small role="alert" id="loginError">'+esc(message)+'</small></section>';
}
async function onlineRequest(action,args={}){
 const turn=currentLogin;
 if(action!=='login'&&!token)throw Error('请重新登录');
 if(!connected&&!['login','load','state','exit'].includes(action))throw Error('连接中断，未提交修改');
 const abort=new AbortController();
 const timeout=setTimeout(()=>abort.abort(),['simulate','preview','enroll','register','voice'].includes(action)?100000:15000);
 let response,data;
 try{
  const headers={'Content-Type':'application/json'};
  if(action!=='login')headers.Authorization='Bearer '+token;
  response=await fetch('/api/'+action,{method:'POST',headers,redirect:'error',cache:'no-store',
   body:JSON.stringify(args),signal:abort.signal});
  data=await response.json();
 }catch(e){
  if(turn===currentLogin&&info)offline();
  throw Error('无法确认线上操作结果，请重连后刷新核对。');
 }finally{clearTimeout(timeout)}
 if(turn!==currentLogin)throw staleError();
 if(response.status===403&&action!=='login'){showLogin('登录已失效');throw Error('请重新登录')}
 if(!response.ok){
  if(response.status===409)notice(data.error||'请刷新后再试');
  if(response.status>=500&&info)offline();
  throw Error(data.error||'线上操作失败');
 }
 return data;
}
async function enter(data){
 if(data){
  const result=await api('login',data);
  token=result.token;sessionStorage.setItem(stateKey,token);
 }
 const d=await api('load');
 if(!d.online)throw Error('线上管理服务不可用');
 document.body.classList.remove('sign-in');
 cfg=d.settings;info=d.summary;people=d.people;names=Object.create(null);
 for(const [key,value] of Object.entries(people))names[key]=value.name;
 cfg.profiles=people;
 selected=people[d.defaultPersona]?d.defaultPersona:Object.keys(people)[0];
 scopeKey=cfg.peers.find(p=>p.enabled&&p.group)?.id||cfg.peers[0]?.id||'';
 tab=entryTab;entryTab=0;connected=true;
 await showPage();
}
function scopePick(groups=false){
 const views=peersOf(groups);
 if(!views.some(p=>p.id===scopeKey))scopeKey=views[0]?.id||'';
 if(!scopeKey)return noData('暂时没有已同步的'+(groups?'群聊':'会话'));
 return '<section class="scope-bar">'+choose('scopeKey',groups?'选择群聊':'选择会话',views.map(p=>[p.id,displayPeer(p)]),scopeKey)+
  '<small>'+esc(groups?'成员与权限仅限所选群聊':'设置和记录仅限所选会话')+'</small></section>';
}
async function showPage(keepPosition=false){
 if(!info||!validTab())return;
 const n=++serial;
 pending();work={};
 page.inert=!connected;
 renderNav();onlineHeader();notice();
 const active=$('nav .active');
 if(active&&window.innerWidth<=760)active.scrollIntoView({inline:'nearest',block:'nearest'});
 page.innerHTML='<div class="loading" role="status">正在读取线上数据…</div>';
 if(!keepPosition)window.scrollTo(0,0);
 const groups=tab===7;
 const scope=[1,5,7].includes(tab)?scopePick(groups):'';
 try{
  const view=scope&&!scopeKey?'':await [dashboard,roomView,studio,simulation,budgetView,recordsView,systemView,accessView][tab](n);
  if(n!==serial)return;
  page.innerHTML=scope+view;
  if(tab===6)await videoSettings();
  if(tab===4)await readBill();
 }catch(e){
  if(n===serial&&info){
   page.innerHTML=scope+card('<p>'+esc(e.message)+'</p>'+row(btn('reloadPage','重新加载')));
  }
 }
}
async function loseChanges(){
 return !dirty||await ask('放弃未保存的更改？','离开前可以取消，返回页面保存当前内容。');
}
async function switchTab(next){
 if(!await loseChanges())return;
 tab=next;
 if(tab===5){recordCursor=[];viewMode='traces'}
 await showPage();
}
async function pollOnline(force=false){
 if(loading||!info||!token||(!force&&(busy||document.hidden)))return;
 loading=true;
 const n=serial;
 try{
  const next=await api('state');
  if(!next.adapter)throw staleError();
  const back=!connected;
  connected=true;if(!busy)page.inert=false;
  if(back)notice(dirty?'连接已恢复，请核对当前内容再保存。':'');
  info=next;cfg.peers=next.peers;
  onlineHeader();
  if(n===serial&&tab===0&&!busy&&!dirty&&$('#onlineOverview')&&!page.contains(document.activeElement))
   page.innerHTML=dashboard();
  if(force&&connected&&n===serial&&!dirty)await showPage(true);
 }catch(e){if(info)offline()}finally{loading=false}
}
async function execute(id){
 if(!id)return;
 if(!connected&&!['refreshOnline','reloadPage','exit'].includes(id))throw Error('请等待连接恢复');
 if(id==='exit'){
  if(!await loseChanges())return;
  let message='已退出，机器人继续运行';
  try{await api('exit')}catch(e){message='本机登录已清除，服务端登录将自动过期。'}
  showLogin(message);return;
 }
 if(id==='refreshOnline'||id==='reloadPage'){
  if(!await loseChanges())return;
  pending();await pollOnline(true);return;
 }
 if(id.startsWith('tab'))return switchTab(Number(id.slice(3)));
 if(id.startsWith('day')){
  selectedDate=id.slice(3);$('#trend').outerHTML=chart();return;
 }
 if(id.startsWith('inspect-')||id.startsWith('records-')||['older','newer','closeTrace','latestRecords'].includes(id))return recordAction(id);
 return settingAction(id);
}
async function changedOnline(e){
 const el=e.target;
 if(['scopeKey','roleKey','sceneKey','rangeHours'].includes(el.id)){
  const old={scopeKey,roleKey:selected,sceneKey,rangeHours}[el.id];
  if(!await loseChanges()){el.value=old;return}
  if(el.id==='scopeKey'){scopeKey=el.value;recordCursor=[]}
  if(el.id==='roleKey')selected=el.value;
  if(el.id==='sceneKey')sceneKey=el.value;
  if(el.id==='rangeHours')rangeHours=el.value;
  await showPage(true);
 }else if(el.dataset.path==='selected'){selected=el.value}
 else if(el.id==='billPeriod'||el.id==='billBy')await readBill();
 else if(el.id==='darkTheme'){
  document.body.classList.toggle('dark',el.checked);
  localStorage.dark=el.checked?'1':'0';
 }else if(el.id==='budgetScope')drawBudgetGroup();
}
function listen(){
 document.addEventListener('click',async e=>{
  const b=e.target.closest('button');
  if(!b||b.closest('dialog')||b.closest('#phoneLogin')||!info||busy)return;
  const id=b.dataset.act||b.id;
  if(!id)return;
  const lock=/^(save|reset|apply|grant|revoke|register|enroll|simulate|tryVoice)/.test(id);
  busy=true;b.disabled=true;
  if(lock)page.inert=true;
  const old=b.getAttribute('aria-busy');b.setAttribute('aria-busy','true');
  try{await execute(id)}catch(err){if(info)toast(err.message)}
  finally{busy=false;b.disabled=false;if(lock)page.inert=Boolean(info&&!connected);if(!old)b.removeAttribute('aria-busy')}
 });
 document.addEventListener('input',e=>{
  const el=e.target;
  if(el.dataset.video)pending('video');
  else if(el.dataset.opt||el.closest('#roomForm'))pending('room');
  else if(el.closest('#budgetForm')){captureBudget(el)}
  else if(el.id==='roleText')pending('role');
  else if(el.id==='voiceNameKey'||el.id==='voiceRate')pending('voice');
 });
 document.addEventListener('change',e=>changedOnline(e).catch(err=>toast(err.message)));
 document.addEventListener('submit',async e=>{
  if(e.target.id!=='phoneLogin')return;
  e.preventDefault();
  const b=e.target.querySelector('button');
  b.disabled=true;
  try{await enter({code:$('#deviceCode').value.trim()})}
  catch(err){showLogin(err.message)}
  finally{b.disabled=false}
 });
 window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue=''}});
 document.addEventListener('visibilitychange',()=>pollOnline());
 window.addEventListener('online',()=>pollOnline());
 window.addEventListener('offline',()=>{if(info)offline()});
 monitorTimer=setInterval(()=>pollOnline(),10000);
}
async function launchOnline(){
 listen();
 $('#crumb').textContent='线上控制台';
 $('#exit').textContent='退出登录';
 $('#status').insertAdjacentHTML('afterend','<button id="refreshOnline" aria-label="刷新线上数据" title="刷新线上数据"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 11a8 8 0 1 0-2 6M20 4v7h-7"/></svg></button>');
 const [ticket,destination]=invitation.split('.');
 invitation='';
 if(destination==='video')entryTab=6;
 try{
  if(!phone&&ticket)await enter({ticket});
  else if(token)await enter();
  else showLogin();
 }catch(e){showLogin(e.message)}
}
document.addEventListener('DOMContentLoaded',launchOnline);
