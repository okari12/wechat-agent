'use strict';
(() => {
 const {views,actions,stamp,allowed,title,flag,empty,get,post}=v3;
 const words={
  ok:'读取正常',ready:'可发送',wrong_account:'微信账号不匹配',group_unavailable:'群聊不可用',history_unavailable:'记录不可读',
  history_gap:'缺少消息记录',history_regressed:'收件位置回退',cursor_changed:'收件位置已变化',storage_failure:'存储异常',stopped:'已停止',
  receive_only:'仅接收',reading_media:'读取媒体中',unfocused:'微信不在前台',wrong_window:'窗口不匹配',wrong_target:'会话不匹配',
  ambiguous_title:'会话重名',window_unavailable:'窗口不可用',input_unavailable:'输入不可用',draft:'有待发草稿',desktop_unavailable:'桌面不可用',
  text:'文字',image:'图片',card:'分享卡片',video:'视频',sticker:'表情',voice:'语音',system:'系统',bot:'机器人',
  fragment:'合并至同一轮',amendment:'修订请求',history:'历史补录',archived:'已入库，未单独触发',auto_share:'自动摘要',join:'群聊参与',ambient:'群语音转写',direct:'直接请求',
  partial:'部分送达',uncertain:'结果不明',confirmed:'已确认',failed:'失败',pending:'待投递',none:'无投递',leased:'已领取',
  submitting:'提交中',cancelled:'已取消',silent:'静默结束',queued:'排队中',running:'处理中',expired:'已过期',committed:'处理完成',
  input:'接收',delivery:'投递',intent:'意图识别',answer:'生成回复',dialogue:'日常对话',run:'执行',model_started:'模型请求',model_finished:'模型完成',
  received:'已接收',claimed:'开始处理',create:'创建日程',pause:'暂停',resume:'恢复',cancel:'取消日程',skill:'选择能力',report:'群报',read_share:'分享解读',
  skipped:'已跳过',overlap:'上期仍在处理，本期跳过',missed_window:'错过执行时间',job_changed:'日程已变更',
  admission:'参与判断',schedule:'定时触发',model_limit:'调用次数达到上限',turn_budget:'单轮用量达到上限',daily_limit:'今日额度已用完',
  render:'生成图片',missing_font:'缺少可用中文字体，改用文字',missing_renderer:'缺少绘图组件，改用文字',
  render_limit:'图片超出排版限制，改用文字',render_failed:'出图失败，改用文字',
  image_fallback:'图片不可用，改用文字',video_fallback:'视频不可用，改用文字',
  cost_limit:'模型费用额度不足',unpriced_model:'模型单价不匹配',
  model_unavailable:'模型未完成',access_changed:'权限或材料已变更',waiting_media:'等待原图',waiting_voice:'等待语音',
  waiting_report:'等待群报',review_denied:'审核拦截',review_unknown:'审核未完成',login_required:'需要登录',collecting:'等待合并',
 };
 const show=k=>words[k]||k||'暂无';
 const num=n=>Number(n||0).toLocaleString('zh-CN');
 const status=s=>flag(show(s),!['partial','uncertain','failed','expired','cancelled','stopped'].includes(s));
 const metric=(name,n,detail)=>card('<p>'+esc(name)+'</p><div class="stat">'+num(n)+'</div><small>'+esc(detail)+'</small>','metric compact');
 const yuan=n=>'¥'+(n/1e9).toFixed(9).replace(/\.?0+$/,'');
 function usage(m){
  if(!m?.calls)return '';
  return [m.settled?'估算 '+yuan(m.nano):'',m.unpriced?'未定价 '+num(m.unpriced)+' 次':'',
   m.uncertain?'待核对 '+num(m.uncertain)+' 次'+(m.held?'（预留 '+yuan(m.held)+'）':''):'',
   m.rejected?'未连接或被拒绝 '+num(m.rejected)+' 次':'',m.cached?'缓存命中 '+num(m.cached)+' tokens':''
  ].filter(Boolean).join(' · ');
 }
 const viewTrace=id=>btn('trace-'+id,'查看轨迹');
 function nextStep(d){
  if(!d.fresh)return '没有近期设备心跳，请检查适配器连接和微信窗口。';
  if(!d.receiving)return show(d.read)+'。请核对微信账号和当前会话。';
  if(!d.ready)return '正在接收消息。当前发送端状态为“'+show(d.desktop)+'”。';
  return '设备能接收消息，桌面已准备好发送。';
 }
 views[0]=s=>{
  const m=s.monitor,d=m.adapter,q=m.queue,o=m.outbox;
  const recent=m.recent.slice(0,7).map(e=>'<div class="event-line">'+
   '<time>'+stamp(e.received).slice(-8)+'</time>'+chip(show(e.kind))+'<span>'+esc(show(e.route))+'</span>'+
   (e.run?viewTrace(e.run):'')+'</div>').join('');
  const reported=value=>(d.seen&&!d.fresh?'上次上报 · ':'')+show(value);
  const marks=Object.entries(o).map(([k,v])=>line(show(k),num(v)+' 项')).join('');
  const urgent=o.uncertain?'<p class="caution">'+num(o.uncertain)+' 项投递结果不明，请先核对微信回执，避免重复发送。</p>':'';
  return '<section class="v3-health" id="onlineOverview" data-ok="'+d.ready+'">'+
   '<div class="pulse" aria-hidden="true"><svg viewBox="0 0 32 32" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"><path d="M3 17h6l4-10 6 18 4-10 2 2h4"/></svg></div>'+
   '<div><h2>'+esc(s.peer)+'</h2><p>'+esc(nextStep(d))+'</p></div>'+btn('tab5','运行记录')+'</section>'+
   '<div class="cards">'+metric('今日收件',m.inbound,'实时消息，不计历史补录')+
   metric('处理中',q.running,'另有 '+num(q.queued)+' 项排队')+
   metric('今日模型调用',m.calls,'输入 '+num(m.input)+' · 输出 '+num(m.output)+' tokens'+(m.calls?' · '+usage(m.metering):''))+'</div>'+
   '<div class="grid">'+card(title('最近收件',chip('按接收顺序'))+(recent||empty('未找到接收记录')),'compact')+
   '<div class="stack">'+card(title('微信设备',flag(d.fresh?'心跳正常':d.seen?'心跳超时':'暂无心跳',d.fresh))+
    line('最近心跳',stamp(d.seen))+line('接收端',reported(d.read))+line('发送端',reported(d.desktop))+
    (d.seen?line(d.fresh?'设备积压':'上次积压',num(d.pending)+' 项 · 等待回执 '+num(d.receipts)+' 项'):'')+
    '<small>心跳只表示设备有连接。收发状态由适配器分别上报。</small>','compact')+
   card(title('投递情况')+urgent+(marks||empty('暂无投递记录')),'compact')+'</div></div><div id="traceDetail"></div>';
 };
 function runRows(batch){
  return batch.items.map(x=>'<button class="trace-row" data-act="trace-'+x.id+'">'+
   '<span class="trace-head"><time>'+stamp(x.anchor)+'</time>'+chip(x.agent_action||(x.scheduled?'日程':'消息'))+
   '<strong>'+esc(show(x.reason||x.state))+'</strong><small>'+x.id.slice(0,8)+'</small></span>'+
   status(x.outcome==='none'?x.state:x.outcome)+'</button>').join('')+
   (batch.before?btn('moreRuns','更早的记录'):'');
 }
 views[5]=async s=>{
  let list='';
  if(allowed('observe')){
   const batch=(await get('/v3/runs/'+s.id)).data;
   v3.runBefore=batch.before;
   list='<div class="trace-list">'+(runRows(batch)||empty('还没有运行记录'))+'</div>';
  }
  return card(title('运行记录',allowed('history')?btn('history','查看消息原文'):'')+
   '<p>轨迹按处理顺序显示。消息正文单独授权，访问会留下记录。</p>'+list)+
   '<div id="traceDetail"></div><div id="rawHistory"></div>';
 };
 actions.moreRuns=async b=>{
  const batch=(await get('/v3/runs/'+v3.scope.id,{before:v3.runBefore})).data;
  b.outerHTML=runRows(batch);v3.runBefore=batch.before;
 };
 async function trace(id){
  const t=(await get('/v3/traces/'+v3.scope.id+'/'+id)).data;
  const timeline=t.trace.map(e=>'<li class="stage">'+between('<strong>'+esc(show(e.stage))+' · '+esc(show(e.code))+'</strong>',
   '<small>'+stamp(e.at).slice(-8)+'　+'+num(e.elapsed_ms)+' ms</small>')+
   (e.tokens_in||e.tokens_out?'<small>输入 '+num(e.tokens_in)+' · 输出 '+num(e.tokens_out)+' tokens</small>':'')+'</li>').join('');
  const parts=t.delivery.map(x=>line('第 '+(x.part+1)+' 项 · '+show(x.kind),show(x.state)+' · 已领取 '+x.attempts+' 次')).join('');
  const links=t.links.map(x=>viewTrace(x.child===id?x.parent:x.child)).join('');
  const stop=v3.owner&&!t.job&&(['running','queued'].includes(t.state)||
   t.reason==='report'&&t.delivery.some(x=>['pending','leased'].includes(x.state)));
  const box=$('#traceDetail');
  box.innerHTML=card(title(t.agent_action||'执行轨迹',status(t.outcome==='none'?t.state:t.outcome))+
   '<small class="run-key">'+esc(id)+'</small>'+between(chip(show(t.state)),chip('模型调用 '+t.model_calls+' 次'),chip('策略版本 '+t.policy))+
   (t.metering?.calls?'<p>'+esc(usage(t.metering))+'</p>':'')+
   '<ol class="timeline">'+timeline+'</ol>'+parts+(links?row('关联运行'+links):'')+
   (stop?btn('stopRun','取消待处理步骤','danger'):''));
  v3.run=id;
  box.scrollIntoView({block:'nearest'});
 }
 actions.trace=trace;
 actions.stopRun=async()=>{
  if(!await ask('取消尚未提交的步骤？','已开始发送的消息仍需核对回执。'))return;
  await post('/v3/runs/'+v3.scope.id+'/'+v3.run+'/cancel',{revision:v3.revision});
  await v3.open();
 };
 async function history(older=false,picker=false){
  const batch=(await post('/v3/history/'+v3.scope.id,older?{before:v3.before}:{})).data;
  const html=batch.items.map(item=>{
   const buttons=(item.images||[]).map(n=>btn('thumb-'+item.cursor+'-'+n,'预览图片 '+n)).join('');
   if(picker&&!buttons)return '';
   return '<article class="message">'+between('<strong>'+esc(item.author||show(item.kind))+'</strong>',
    '<small>'+stamp(item.at)+'</small>')+'<div class="raw-message">'+esc(item.text)+'</div>'+row(buttons)+'</article>';
  }).join('');
  const box=$('#rawHistory');
  box.innerHTML=card(title(picker?'选择原图':'消息原文',btn('hideHistory','收起'))+
    (html||empty(picker?'这一页没有可用原图':'没有可见的消息'))+
    row((older?btn('firstHistory','回到最新'):'')+(batch.before?btn('olderHistory','更早的消息'):'')));
  v3.before=batch.before;v3.picker=picker;
  box.scrollIntoView({block:'start'});
 }
 actions.hideHistory=()=>{$('#rawHistory').innerHTML='';v3.chosen=null};
 actions.firstHistory=()=>history(false,v3.picker);
 actions.olderHistory=()=>history(true,v3.picker);
 actions.history=async b=>{
  if(await ask('查看本会话的原文？','本次访问会记录设备、会话和时间。切换页面后正文会收起。'))
   await history(false,b.dataset.picker==='yes');
 };
 views[3]=s=>card(title('模拟聊天',chip(s.settings.persona?.name||'默认角色'))+
  '<p>发送给当前配置的模型，计入当天用量。这里只使用本次样例，临时记忆和日程随预览结束清除，不会发到微信。</p>'+
  '<label>测试消息<textarea id="sampleText" maxlength="2000" placeholder="例如，每个月 4 号提醒我发月报"></textarea></label>'+
  between('<small>单轮模拟 · 不读取群聊记录</small>',btn('preview','运行预览','primary'))+'<div id="sampleReply" aria-live="polite"></div>');
 actions.preview=async()=>{
  const text=$('#sampleText').value.trim();
  if(!text)return toast('请先输入测试消息');
  const slot=$('#sampleReply');
  slot.textContent='正在生成…';
  try {
   const data=(await post('/v3/preview',{text,scope:v3.scope.id,revision:v3.revision})).data;
   slot.innerHTML='<div class="reply">'+esc(data.text)+'</div><small>模拟投递 · 调用 '+data.calls+' 次 · '+esc(show(data.reason))+'</small>';
  } catch(e){slot.textContent='';throw e}
 };
})();
