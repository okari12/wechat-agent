'use strict';
const words={
 enabled:'可操作',blocked:'窗口被阻挡',group_reply_expired:'群回复排队超过 15 分钟',
 active:'运行中',waiting:'等待签名包或空闲',building:'构建中',trial:'试运行',staged:'等待空闲',
 deferred:'等待任务完成',rolled_back:'已回退',incompatible:'不兼容',rejected:'已拒绝',invalid:'校验失败',
 activating:'切换中',rollback_failed:'回退异常',unknown:'未知',available:'可操作',online:'在线',offline:'离线',
 queued:'排队中',running:'处理中',sent:'已确认',ok:'成功',inflight:'发送中',uncertain:'待核对',failed:'失败',
 partial:'部分成功',skipped:'已跳过',cancelled:'已取消',pending:'待处理',received:'已接收',retry:'重试',
 ingress:'接收',route:'决策',model:'模型',tool:'工具',enqueue:'生成命令',lease:'领取',receipt:'回执',begin:'提交',
 prompt:'提示词',request:'调用',turn_commit:'回合保存',speech:'语音合成',transcribe:'语音识别',policy:'策略',
 link:'链接',cache:'缓存',fetch:'读取',download:'下载',transcode:'转码',frames:'提取画面',context:'上下文',
 review_model:'模型审核',review_rule:'本地规则',review_input:'审核材料检查',review_cache:'审核缓存',video_frame:'视频抽帧',
 planner_agent:'Planner → AgentLoop',direct_agent:'直接进入 AgentLoop',planner_only:'仅 Planner',
 automatic_link:'自动解析链接',direct_command:'命令处理',review_only:'链接预检',
 media_placeholder_without_image:'只收到图片或表情占位',auto_url_filtered:'分享已拦截',auto_url_unverified:'分享待核实',
 auto_url_async_dispatched:'已提交解析',outbound_deduped:'已抑制重复回复',
 safe:'通过',cn_politics:'中国政治',explicit_sexual:'露骨色情',minor_safety:'未成年人保护',
 sexual_services:'性交易',excluded_topic:'自定义排除话题',clear:'允许分享',configured_topic:'命中自定义排除话题',
 political_figure:'涉及政治人物',political_event:'涉及政治事件',political_issue:'涉及政治议题',
 explicit_act:'露骨性行为',explicit_nudity:'私密部位裸露',explicit_material:'露骨色情内容',
 sexualized_minor:'未成年人性化',sexual_solicitation:'性交易招揽',insufficient_evidence:'材料不足',
 review_invalid:'审核结果格式异常',review_unavailable:'审核服务异常',review_media_missing:'审核材料不可用',
 review_uncategorized:'旧记录未保留原因',
 caption:'识图',queue:'排队',planner:'规划',expire:'过期',merge:'合并',duplicate:'重复',render:'回复格式',
 text:'文字',image:'图片',sticker:'表情',voice:'语音',file:'文件',card:'卡片',video:'视频',forward_bundle:'合并转发',
 image_batch:'组图',quote:'引用',turn_timeout_exceeded:'回合超时',group_ambient_recorded:'群聊背景记录',
 group_other_member_mention_skipped:'提及了其他成员',agent_replied:'已生成回复',auto_url_duplicate_skipped:'重复链接',
 group_disabled_while_queued:'排队期间关群',group_same_prompt_deduped:'相同问题已合并',delivery_unconfirmed:'微信未确认',
 too_long:'时长超限',too_large:'文件过大',too_large_after_compress:'压缩后仍过大',download_failed:'下载失败',
 retry_limit:'达到重试上限',budget_exceeded:'超出预算',permission_denied:'权限不足',timeout:'超时',
 connection:'连接异常',cooldown:'冷却中',hourly_cap:'达到每小时上限',planner_skip:'规划器决定跳过',
 voice_not_configured:'缺少语音配置',voice_provider_failed:'语音服务失败',auto_url_summary:'自动摘要',
 auto_url_unreadable_skipped:'链接内容不可读',link_timeout:'链接处理超时',missing_credentials:'缺少凭据',
 text_input_empty:'粘贴后输入框为空',text_input_changed:'会话或内容发生变化',text_input_focus:'输入框未获焦点',
 text_input_missing:'输入框不可用',text_input_draft:'已保留原有草稿',text_window_blocked:'微信主窗口被阻挡',
 text_input_retries_exhausted:'旧驱动输入重试已耗尽',group_msg_unverified:'提交后未确认',group_chat_open_failed:'群聊未打开',
 share_unavailable:'分享不可访问',disabled:'已停用',other:'其他',unavailable:'不可用',error:'异常',
};
const zh=x=>typeof words[x]==='string'?words[x]:(x||'—');
const tone=x=>['ok','sent','active','online','received','available'].includes(x)?'good':
 ['failed','uncertain','rolled_back','offline','rejected','incompatible','invalid','error'].includes(x)?'bad':'muted';
const signal=x=>label(zh(x),tone(x));
const rateText=v=>v==null?'样本不足':(100*v).toFixed(1)+'%';
const shortCode=x=>x?'<code>'+esc(x)+'</code>':'<small>未知</small>';
const stats=(name,value,foot)=>'<section class="card metric"><p>'+esc(name)+'</p><div class="stat">'+
 esc(value)+'</div><small>'+esc(foot)+'</small></section>';
function dashboard(){
 const a=info.adapter,q=info.queue,r=info.release;
 const blocked=a.wechatWindow==='blocked', free=a.systemFreeMiB;
 const low=Number.isInteger(free)&&free<3072;
 const space=!Number.isInteger(free)?'未知':low?free+' MiB':(free/1024).toFixed(2)+' GiB';
 const count=cfg.peers.filter(p=>p.group&&p.enabled).length;
 const issue=!a.fresh?'心跳已延迟':a.wechatLogin==='offline'?'微信已退出登录':!a.protocolCompatible?'投递协议不兼容':
  a.listenerActive===false?'消息监听已停止':a.receivingPaused?'适配器已暂停接收':
  blocked?'微信窗口被阻挡，已暂停领取':info.paused?'正在暂停领取':
  a.wechatLogin!=='online'||a.listenerActive!==true?'正在确认微信状态':
  a.textInput&&!['sent','unknown'].includes(a.textInput)?'上次群文字投递 · '+zh(a.textInput):q.uncertain?'有待核对的发送记录':'';
 const detail=blocked?'请查看 Windows 微信是否有弹窗，处理后将自动恢复领取。':
  issue?'服务在线，可查看各环节的最近状态。':info.model+' · '+(a.pendingReceipts?'有 '+a.pendingReceipts+' 条回执待补':'心跳 '+age(a.lastHeartbeat));
 const hero='<section class="hero">'+scene+'<small>WECHAT AGENT　/　线上</small><h2>'+esc(issue||'微信在线，正在监听 '+count+' 个群')+'</h2>'+
  '<p>'+esc(detail)+'</p>'+
  row(btn('tab5','查看运行记录','primary')+btn('tab1','管理会话'))+'</section>';
 const flow=['ingress','route','model','tool','enqueue','lease','receipt'].map(k=>{
  const s=info.stages[k];
  return '<div class="step"><strong>'+zh(k)+'</strong>'+(s?signal(s.status):label('暂无','muted'))+
   '<small>'+(s?localTime(s.time):'—')+'</small>'+(s?.reason?'<small>'+esc(zh(s.reason))+'</small>':'')+'</div>'
 }).join('');
 const recent=card(titleRow('收发链路',btn('tab5','按消息查看 ↗'))+'<div class="steps">'+flow+'</div>'+
   '<small>近 24 小时各环节最后一次记录，时间为北京时间。不同环节可能来自不同消息。</small>');
 const adapter=card(titleRow('Windows 与微信',!a.fresh?label('心跳延迟','bad'):
   blocked?label('发送暂停','bad'):low?label('系统盘空间偏低','bad'):label('心跳正常'))+
   '<div>'+line('微信登录',zh(a.wechatLogin))+line('消息监听',readable(a.listenerActive,'监听中','已停止'))+
   line('微信主窗口',zh(a.wechatWindow))+line('系统盘剩余',space)+
   (low?'<small>系统盘可用空间低于 3 GiB，请检查微信存储和临时文件。</small>':'')+
   line('上次群文字投递',zh(a.textInput))+line('桌面状态',zh(a.desktopState))+line('最后心跳',age(a.lastHeartbeat))+
   line('适配器实例',a.instanceTag||'未知')+line('待补回执',number(a.pendingReceipts,' 条'))+
   line('协议 '+a.deliveryProtocol,a.protocolCompatible?'兼容':'不兼容')+'</div>');
 const service=card(titleRow('Linux 服务',label('运行中'))+'<div>'+line('数据库','就绪')+
   line('模型',info.model)+line('模型凭据',info.llm?'已配置':'未检测到')+line('百炼语音',info.tts?'已配置':'未配置')+
   line('待处理入站',q.inbox+' 条')+line('发送领取',info.paused||blocked||a.receivingPaused||a.wechatLogin==='offline'?'暂停中':'开放')+
   line('轨迹采集',info.recorder?'已写 '+info.recorder.written+' · 丢弃 '+info.recorder.dropped:'未开启')+'</div>');
 const deployment=card(titleRow('版本与发布',signal(r.phase))+
  '<div class="versions"><div><h3>Linux</h3>'+line('运行版本',r.running||'未知')+
  line('目标版本',r.target||'未知')+line('上一版本',r.previous||'暂无')+line('最近发布',localTime(r.updated,true))+
  (r.reason?line('原因',zh(r.reason)):'')+'</div><div><h3>Windows</h3>'+line('运行版本',a.adapterVersion||'未知')+
  line('目标版本',r.adapter||'暂无')+line('更新状态',zh(a.updateState))+line('待切换版本',a.updateBuild||'无')+
  '</div></div><small>静态页面和桌面端可以单独更新，Linux 运行版本可能与发布目标不同。</small>');
 const total=Object.values(info.sent).reduce((v,n)=>v+n,0);
 const metrics='<div class="cards">'+stats('今日已确认',total+' 条','文字 '+(info.sent.text||0)+' · 语音 '+(info.sent.voice||0)+' · 视频 '+(info.sent.video||0))+
  stats('待发送',q.pending+' 条','发送中 '+q.inflight+' · 待核对 '+q.uncertain+' · 最久等待 '+q.oldest+' 秒')+
  stats('今日费用',money(info.daily[info.day]||0),'本月 '+info.calls+' 次 · 未定价 '+info.unpriced+' 次')+'</div>';
 const queue=card(titleRow('投递结果',btn('tab5','查看详情'))+'<div>'+line('今日失败',q.failed+' 条')+
  line('今日额外领取',q.retries+' 次')+line('今日最近确认',localTime(q.confirmed))+
  line('最近异常',q.reason?zh(q.reason):'暂无')+'</div>');
 return '<div id="onlineOverview" class="stack">'+hero+metrics+recent+'<div class="versions">'+service+adapter+'</div>'+
   deployment+'<div class="grid">'+card(titleRow('近七日费用',btn('tab4','费用明细 ↗'))+chart())+queue+'</div></div>';
}
const recordNav={traces:'运行轨迹',deliveries:'投递记录',messages:'消息记录',compare:'版本对比'};
function recordBar(){
 return '<div class="between"><div class="segmented">'+Object.entries(recordNav).map(([k,v])=>
  btn('records-'+k,v,k===viewMode?'active':'')).join('')+'</div>'+btn('latestRecords','刷新记录')+'</div>';
}
function commandSummary(c){
 return '<div class="record">'+between(row(signal(c.status)+'<strong>'+esc(zh(c.kind))+'</strong>'),
  '<small>'+localTime(c.created||c.started,true)+'</small>')+between(
    '<span>已领取 '+esc(c.attempts)+' 次 · 更新于 '+localTime(c.updated)+'</span>',
    (c.reason||c.error?chip(zh(c.reason||c.error)):'')+(c.trace?btn('inspect-'+c.trace,'看轨迹'):'')
  )+'</div>';
}
function reviewSummary(review){
 if(!review)return '';
 const action=review.status==='ok'?'允许分享':review.status==='rejected'?'分享已拦截':'暂时无法判断';
 const stage=review.stage==='review_cache'?(review.status==='ok'?'命中通过缓存':'命中拦截缓存'):zh(review.stage);
 return [action,review.category==='unknown'||review.category==='safe'?'':zh(review.category),
  review.source==='unknown'?'':zh(review.source),review.status==='ok'?'':zh(review.reason),stage]
  .filter(Boolean).join(' · ');
}
function traceRow(rowData){
 const t=rowData;
 return '<button class="trace-row" data-act="inspect-'+esc(t.id)+'"><span class="trace-head">'+signal(t.status)+
  '<strong>'+esc(zh(t.kind))+'</strong><small>'+localTime(t.started,true)+'</small></span>'+
  '<span>'+esc([t.flow?zh(t.flow):'',reviewSummary(t.review)||(t.reason?zh(t.reason):'已确认 '+t.confirmed+' / '+t.commands.length)]
   .filter(Boolean).join(' · '))+(t.incomplete?' · 记录不完整':'')+
  '</span><small>'+duration(t.elapsed_ms)+'　›</small></button>';
}
function traceDetail(t){
 const spans=t.spans.map(s=>'<li class="stage">'+between(row('<strong>'+esc(zh(s.stage))+'</strong>'+signal(s.status)),
  '<small>'+localTime(s.started)+' · '+duration(s.duration)+'</small>')+
  (s.name||s.reason?'<small>'+[s.name,s.reason].filter(Boolean).map(x=>esc(zh(x))).join(' · ')+'</small>':'')+'</li>').join('');
 return '<section class="card stack" id="traceDetail" tabindex="-1">'+titleRow('消息轨迹',btn('closeTrace','关闭明细'))+
  between(shortCode(t.id),signal(t.status))+row(chip('服务 '+(t.version||'未知'))+chip('适配器 '+(t.adapter||'未知'))+
    chip('总耗时 '+duration(t.elapsed_ms)))+(t.flow?line('处理流程',zh(t.flow)):'')+
  (t.review?line('分享审核',reviewSummary(t.review)):'')+(t.reason?'<p>'+esc(zh(t.reason))+'</p>':'')+
  (t.leader?row(btn('inspect-'+t.leader,'查看合并后的主消息')):'')+
  (t.incomplete?'<p>缺少部分阶段记录，下方只显示已采集步骤。</p>':'')+
  (spans?'<ol class="timeline">'+spans+'</ol>':noData('没有保留分阶段明细'))+
  (t.commands.length?'<h3>发送命令</h3>'+t.commands.map(commandSummary).join(''):'')+'</section>';
}
function versionSummary(v){
 return card(titleRow(v.version==='unknown'?'未知版本':v.version,label('入站 '+v.inbound+' 条','muted'))+
   '<div>'+line('已确认 / 应答',v.confirmed+' / '+v.responses)+line('确认率',rateText(v.confirmation_rate))+
   line('失败 / 待核对 / 排队',v.failed+' / '+v.uncertain+' / '+v.pending)+line('中位 / P95 耗时',duration(v.latency.p50_ms)+' / '+duration(v.latency.p95_ms))+
   line('请求重试 / 恢复',v.retries.extra_attempts+' / '+v.retries.recovered)+line('视频确认 / 符合条件',v.video.confirmed+' / '+v.video.eligible)+
   line('账单 / 估算',money(v.fees.reported_nano/1e9)+' / '+money(v.fees.estimated_nano/1e9))+'</div>'+
   '<details><summary>耗时与原因分布</summary>'+Object.entries(v.stages).map(([k,x])=>line(zh(k)+' · P95',duration(x.p95_ms))).join('')+
    Object.entries(v.outcomes).map(([k,x])=>line(zh(k),x+' 条')).join('')+'</details>');
}
async function recordsView(){
 const mode=viewMode;
 const args={scope:scopeKey};
 if(mode==='compare')args.hours=Number(rangeHours);
 if(mode==='messages')args.before=recordCursor.at(-1)||null;
 const d=await api(mode,args);
 let content;
 if(mode==='compare'){
  content='<section id="comparisons" class="stack">'+card(choose('rangeHours','对比时段',['1','6','24','72','168'].map(h=>[h,'近 '+h+' 小时']),rangeHours)+
   '<small>入站 '+d.total+' · 已读取 '+d.scanned+' · 完整 '+d.complete+'。至少 '+d.min_sample+' 个样本才显示比率及分位数。'+(d.truncated?'当前显示近期样本。':'')+'</small>')+
    (d.versions.length?'<div class="versions">'+d.versions.map(versionSummary).join('')+'</div>':noData('该时段暂无轨迹'))+'</section>';
 }else if(mode==='messages'){
  content='<section class="card stack" id="messageList">'+titleRow('消息记录',chip('本会话'))+
    (d.items.map(v=>'<div class="record">'+between('<strong>'+esc(v.direction==='in'?v.name||'群成员':'机器人')+'</strong>',
     '<small>'+localTime(v.started,true)+' · '+esc(zh(v.status))+'</small>')+'<div class="reply '+(v.direction==='in'?'user':'')+'">'+
     esc(v.text||'['+zh(v.kind)+']')+'</div></div>').join('')||noData('暂无记录'))+
     row((recordCursor.length?btn('newer','上一页'):'')+(d.before?btn('older','更早消息'):''))+'</section>';
  work.before=d.before;
 }else if(mode==='deliveries'){
  content='<section class="card stack" id="deliveryList">'+titleRow('投递记录',chip('最近 60 条'))+
   (d.items.map(commandSummary).join('')||noData('该会话暂无投递记录'))+'</section>';
 }else content=card(titleRow('消息运行轨迹',chip('最近 80 条'))+'<p>选择一条消息，查看路由决定、工具调用和微信回执。此视图不显示聊天正文。</p>'+
    '<div class="trace-list">'+(d.items.map(traceRow).join('')||noData('该会话暂无轨迹'))+'</div>');
 return recordBar()+'<div id="detailSlot"></div>'+content;
}
async function recordAction(id){
 if(id.startsWith('inspect-')){
  const n=serial;
  const t=await api('detail',{scope:scopeKey,trace:id.slice(8)});
  if(n!==serial)return;
  $('#detailSlot').innerHTML=traceDetail(t);$('#traceDetail').focus({preventScroll:true});
  $('#traceDetail').scrollIntoView({block:'start'});return;
 }
 if(id==='closeTrace'){$('#detailSlot').replaceChildren();return}
 if(id==='older')recordCursor.push(work.before);
 else if(id==='newer')recordCursor.pop();
 else{recordCursor=[];if(id.startsWith('records-'))viewMode=id.slice(8)}
 return showPage(true);
}
