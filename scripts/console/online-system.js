'use strict';
const settingNames={
 provider:'模型提供方',default_persona:'默认人设',max_model_turns:'最大模型轮数',max_tool_calls:'最多工具调用',
 turn_timeout_s:'回合超时（秒）',history_max_turns:'历史轮数',history_max_chars:'历史字符上限',
 group_cooldown_s:'群回复冷却（秒）',group_hourly_cap:'每小时回复上限',command_lease_s:'领取租约（秒）',
 in_dialog_window_s:'对话窗口（秒）',proactive_cooldown_s:'主动发言冷却（秒）',ambient_probe_every_n:'背景观察间隔',
 auto_image_caption:'自动识图',diagnosis_interval_s:'诊断间隔（秒）',consolidation_interval_s:'记忆整理间隔（秒）',
 heartflow_mode:'群聊接话模式',image_batch_enabled:'批量图片',link_merge_forward:'合并转发链接',
 auto_url_async:'异步摘要',url_cache_ttl_s:'公开内容缓存（秒）',auto_url_dedup_window_s:'链接去重（秒）',
 trace_enabled:'运行轨迹',voice_input:'语音接收',voice_output:'语音回复',voice_group_all:'默认群全量转写',voice_max_duration:'最长语音（秒）',
};
async function systemView(){
 const d=await api('system');
 const settings=Object.entries(d.settings).filter(([key])=>settingNames[key]).map(([key,x])=>{
  const entry=typeof x.value==='boolean'?readable(x.value,'开启','关闭'):x.value;
  const source=({file:'配置文件',environment:'进程环境',default:'默认值'})[x.source]||'部署配置';
  return line(settingNames[key],entry+' · '+source);
 }).join('');
 const ready=v=>v?'已配置':'未配置';
 const summary=card(titleRow('线上服务',chip('配置状态'))+'<div>'+line('对话模型',info.model)+
  line('模型凭据',ready(info.llm))+line('规划模型',d.planner?'单独配置':'复用对话模型')+
  line('百炼语音',ready(d.voice))+line('搜索凭据',ready(d.search))+line('代码沙箱',ready(d.sandbox))+
  line('超级管理员',ready(d.admin))+'</div><small>账号、密钥与部署地址由服务端管理。语音与工具权限可在会话中设置。</small>');
 return videoBox+'<div class="versions studio">'+summary+
  card('<h2>控制台偏好</h2><label class="check"><input id="darkTheme" type="checkbox" '+
    (document.body.classList.contains('dark')?'checked':'')+'>深色模式</label>'+
    '<p>当前连接到线上机器人。退出登录后，微信收发和定时任务继续运行。</p>'+
    '<div>'+line('管理路径',phone?'手机私网':'Mac · SSH')+line('数据目标','线上服务')+
    line('语音识别','Qwen3 ASR Flash')+line('语音合成','CosyVoice V3 Flash')+'</div>')+'</div>'+
  card('<details><summary>服务启动配置与来源</summary><div class="settings-grid">'+settings+'</div></details>')+
  card(titleRow('功能使用统计',btn('usage','查看近七天'))+'<p>只统计已启用群的保留记录，不显示聊天内容。</p><div id="usageReport"></div>');
}
async function usage(){
 const el=$('#usageReport');
 const d=await api('usage',{days:7});
 const items=Object.entries(d.features).map(([k,v])=>[k,v,v.commands+v.tools+v.background]).filter(i=>i[2]).sort((a,b)=>b[2]-a[2]);
 el.innerHTML=between(chip(d.groups+' 个群'),'<small>入站 '+d.coverage.inbound+' 条 · 有轨迹标识 '+d.coverage.with_trace_id+' 条</small>')+
  (items.map(([k,v])=>line(zh(k),'指令 '+v.commands+' · 工具成功 '+v.tools_ok+'/'+v.tools+' · 后台 '+v.background)).join('')||noData('暂无使用记录'));
}
async function settingAction(id){
 if(id==='saveRoom')return saveRoom();
 if(id==='saveBudget'||id==='resetBudget')return saveBudget(id==='resetBudget');
 if(id==='grantMember'||id.startsWith('revoke-'))return grant(id);
 if(['simulate','clear','saveRole','resetRole','saveVoice','resetVoice','tryVoice','registerCloud','enrollCloud'].includes(id))
  return roleAction(id);
 if(id==='usage')return usage();
 const action=({applyVideo:'save',readVideo:'read',resetVideo:'reset'})[id];
 if(action){
  if(action==='read'&&dirty&&!await loseChanges())return;
  if(await videoSettings(action)){
   pending();notice();
   if(action==='read')toast('已读取最新视频设置');
  }
 }
}
