'use strict';
(() => {
 const {views,actions,changes,title,flag,option,stamp,empty,post,get,allowed}=v3;
 const periods={today:'今日',yesterday:'昨日',this_week:'本周',previous_week:'上周',rolling_week:'近七天',this_month:'本月',previous_month:'上月'};
 const focus={tasks:'待办清单',unresolved:'未解决问题',track:'持续跟进'};
 const triggers={daily:'每天',weekly:'每周',monthly:'每月',at:'指定日期',every:'固定间隔',condition:'消息量达标',event:'发现相关话题'};
 const formats={image:'群报长图',text:'文字群报',wordcloud:'词云',tasks:'待办清单',unresolved:'未解决问题',track:'持续跟进',reminder:'文字提醒'};
 const planName=p=>p.format==='agent'?'定时委托':p.rule.kind==='event'?'话题监听':!p.period?'文字提醒':
  periods[p.period]+(focus[p.focus]||({wordcloud:'词云',image:'群报长图',text:'群报'})[p.format]);
 const button=(i,a,label)=>'<button type="button" data-act="changePlan-'+i+'" data-change="'+a+'">'+esc(label)+'</button>';
 const input=(id,label,value,params)=>'<label>'+esc(label)+'<input id="'+id+'" value="'+esc(value)+'" '+params+'></label>';
 const choose=(id,label,items,v)=>'<label>'+esc(label)+'<select id="'+id+'">'+Object.entries(items).map(([k,l])=>option(k,l,v)).join('')+'</select></label>';
 const selected=id=>$('#'+id).value;
 function item(p,i){
  const waiting=!p.next_at,active=p.state==='active';
  let commands='';
  if(!waiting){
   if(p.rule.kind!=='event')commands+=btn('editPlan-'+i,'改期');
   commands+=active?button(i,'pause','暂停'):button(i,'resume','恢复');
   if(active&&p.next_at>0){
    if(p.rule.kind!=='at')commands+=button(i,'skip','跳过一次');
    commands+=button(i,'run_now',p.format==='agent'?'立即执行委托':'立即运行');
   }
  }
  commands+=button(i,'cancel','取消日程');
  const time=waiting?(p.format==='agent'?'本期处理中':'投递中'):p.next_at>0?'下次 '+stamp(p.next_at,true):'等待触发';
  return '<article class="plan-item">'+between('<h3>'+esc(planName(p))+'</h3>',flag(active?time:'已暂停',active))+
   '<p>'+esc(p.label)+' · '+esc(p.owner)+' · '+p.id.slice(0,6)+'</p>'+row(commands)+'</article>';
 }
 async function plans(s){
  if(!allowed('schedule'))return '';
  const reply=await get('/v3/jobs/'+s.id);
  if(reply.revision!==v3.revision)throw Error('日程权限已变更，请重新加载。');
  v3.plans=reply.data.items;v3.ownerActor=reply.data.actor;
  return '<section id="plans" class="card stack">'+title('日程',btn('newPlan','新建日程','primary'))+
   '<div id="planEditor"></div>'+(v3.plans.map(item).join('')||empty('当前没有日程'))+
   '<small>定时委托请在本会话中创建。到点执行会消耗模型预算。列表不展示任务正文。</small></section>';
 }
 views[1]=async s=>{
  const toggle=s.available===false&&!s.enabled?'<small>群目录暂不可用，刷新后再试</small>':
   btn('scopeEnabled',s.enabled?'停用会话':'启用会话',s.enabled?'danger':'primary');
  const accounts=v3.owner?card(between('<div><h2>'+esc(s.name||s.peer)+'</h2><p>'+esc(s.kind==='group'?'群聊':'私聊')+
   (s.name?' · '+esc(s.peer):'')+' · 账号 '+esc(s.account)+' · 会话 '+s.id.slice(0,8)+'</p></div>',toggle)):'';
  if(!s.enabled)return accounts;
  const used=s.services?.used;
  return accounts+await plans(s)+
   v3.editor('participation','群聊参与','只有本群会使用这些规则。明确发给其他成员的消息不参与。',[
    ['free','免 @ 回复'],['echo','复读接梗'],['bubble','安静后冒泡'],['cooldown_s','最短冷却（秒）',10,86400],
    ['max_daily','每日主动回复次数',1,500],['quiet_s','冒泡前安静时长（秒）',60,86400]
   ],'',chip('今日已用 '+(used?.participation||0)+' 次'))+
   v3.editor('profile','跨群画像','需要来源群、目标群和本人分别授权。仅共享本人同意的字段，关闭后撤销本群关联的授权。',[
    ['enabled','允许本群参与本人授权的画像共享']
   ]);
 };
 actions.scopeEnabled=async()=>{
  const s=v3.scope;
  const warning=s.enabled?'将暂停日程，取消尚未提交的处理和投递，关闭语音和媒体等设置。已开始投递的条目仍需核实。':'历史消息仅补录，已暂停的日程不会自动恢复。';
  if(!await v3.leave()||!await ask((s.enabled?'停用':'启用')+'该会话？',(s.name?s.name+'\n':'')+s.account+' · '+s.peer+' · '+s.id.slice(0,8)+'\n'+warning))return;
  v3.pending();await v3.patch('scope',{enabled:!s.enabled});
 };
 function timeFields(kind,r={}){
  const pad=n=>String(n).padStart(2,'0');
  const clock=input('planTime','北京时间',pad(r.hour??21)+':'+pad(r.minute??0),'type="time" required');
  if(kind==='daily')return clock;
  if(kind==='weekly')return choose('planWeek','星期',Object.fromEntries([...'一二三四五六日'].map((x,i)=>[i+1,'星期'+x])),String(r.weekday||5))+clock;
  if(kind==='monthly')return choose('planMonth','日期',{...Object.fromEntries(Array.from({length:31},(_,i)=>[i+1,i+1+' 号'])),last:'最后一天'},String(r.day||4))+clock;
  if(kind==='every')return input('planEvery','间隔（分钟）',r.minutes||60,'required type="number" min="1" max="525600"');
  if(kind==='at')return input('planAt','触发时刻（北京时间）',r.at_ms?stamp(r.at_ms,true).slice(0,16).replace(' ','T'):'','required type="datetime-local"');
  if(kind==='condition')return input('planCount','当天消息首次超过（条）',r.messages_gt||100,'required type="number" min="1" max="100000"');
  if(kind==='event')return input('planTopic','关注的话题','','required minlength="2" maxlength="40"')+
   '<label class="check option"><input id="planImages" type="checkbox">同时监听图片</label>';
  return '';
 }
 function content(){
  const kind=selected('planKind'), group=v3.scope.kind==='group';
  const valid=Object.fromEntries(Object.entries(formats).filter(([k])=>group&&
   (kind!=='condition'||['image','text','tasks'].includes(k))&&(kind!=='at'||k!=='track')||!group&&k==='reminder'));
  const previous=$('#planFormat')?.value;
  $('#planTask').innerHTML=kind==='event'?'':choose('planFormat','发送内容',valid,previous)+'<div id="planContent"></div>';
  if(kind!=='event')changes.planFormat();
 }
 changes.planFormat=()=>{
  const kind=selected('planKind'),task=selected('planFormat');
  $('#planContent').innerHTML=task==='reminder'?input('planText','提醒正文','','required maxlength="200"'):
   choose('planPeriod','统计范围',kind==='condition'?{today:'今日'}:periods,'today');
 };
 changes.planKind=()=>{
  $('#planClock').innerHTML=timeFields(selected('planKind'));content();
 };
 function begin(i){
  const p=v3.plans[i],s=v3.scope;
  let fields='';
  if(p)fields='<p>'+esc(planName(p))+' · '+esc(p.owner)+'</p><div class="fields">'+timeFields(p.rule.kind,p.rule)+'</div>';
  else{
   const kinds=Object.fromEntries(Object.entries(triggers).filter(([k])=>s.kind==='group'||!['condition','event'].includes(k)));
   fields='<div class="fields">'+(v3.owner?
    '<label>使用成员的权限<select id="planOwner" required>'+option('','请选择成员','')+v3.memberOptions(s)+'</select></label>':
    '<p>成员 · '+esc(v3.ownerActor)+'</p>')+choose('planKind','触发方式',kinds,'daily')+'</div>'+
    (s.after?btn('loadMembers','载入更多成员'):'')+'<div id="planClock" class="fields"></div><div id="planTask" class="fields"></div>';
  }
  const el=$('#planEditor');
  el.innerHTML='<div data-edit="plan" class="stack"><h3>'+(p?'调整时间':'新建日程')+'</h3>'+fields+
   row(btn('createPlan',p?'保存改期':'创建日程','primary')+btn('dismissPlan','收起'))+'</div>';
  v3.editing=i;if(!p)changes.planKind();
  el.scrollIntoView({block:'nearest'});
 }
 actions.newPlan=()=>begin(-1);
 actions.editPlan=i=>begin(i);
 actions.dismissPlan=()=>{$('#planEditor').innerHTML='';v3.pending('plan',false)};
 function rule(kind,edit=false){
  if(kind==='at')return {local:selected('planAt').replace('T',' ')};
  if(kind==='every')return {minutes:Number(selected('planEvery'))};
  if(kind==='condition')return {messages_gt:Number(selected('planCount'))};
  if(kind==='event')return {topic:selected('planTopic').trim(),images:$('#planImages').checked};
  const [hour,minute]=selected('planTime').split(':').map(Number), result={hour,minute};
  if(kind==='monthly')result.day=selected('planMonth')==='last'?'last':Number(selected('planMonth'));
  if(kind==='weekly')result.weekday=Number(selected('planWeek'));
  return result;
 }
 async function update(actor,change){
  if([...v3.edits].some(k=>k!=='plan'))throw Error('请先保存当前会话的其他修改。');
  await post('/v3/jobs/'+v3.scope.id+'/changes',{actor,change,revision:v3.revision});
  await v3.open();toast('日程已更新');
 }
 actions.createPlan=async()=>{
  if($('#planEditor :invalid'))throw Error('请选择成员并补全日程、时间和发送内容。');
  const p=v3.plans[v3.editing];
  if(p)return update(p.owner,{action:'edit',ref:p.ref,changes:rule(p.rule.kind,true)});
  const kind=selected('planKind'),change={action:'create',trigger:{kind,...rule(kind)}};
  if(kind!=='event'){
   const task=selected('planFormat');
   if(task==='reminder')change.text=selected('planText').trim();
   else{
    change.period=selected('planPeriod');
    change.format=task in focus?'text':task;
    if(task in focus)change.focus=task;
   }
  }
  await update(v3.owner?selected('planOwner'):v3.ownerActor,change);
 };
 actions.changePlan=async(i,b)=>{
  const p=v3.plans[i],action=b.dataset.change;
  if(v3.edits.has('plan'))throw Error('请先提交或收起日程草稿。');
  const prompt={run_now:'现在发到当前会话？',cancel:'取消这条日程？',skip:'跳过下一次执行？',resume:'恢复日程？'};
  if(p.format==='agent'&&action==='run_now')prompt.run_now='立即执行委托并将结果发到当前会话？本次会调用模型并消耗预算。';
  if(prompt[action]&&!await ask(prompt[action],v3.scope.peer+' · '+planName(p)+' · '+p.label+' · '+p.id.slice(0,6)))return;
  await update(p.owner,{action,ref:p.ref});
 };
})();
