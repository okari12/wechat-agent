# 微信 Agent V3 验收进度

2026-12-20 更新 · 本地开发分支 `feat/v3-agent-foundation` · 尚未上线

本轮进展见[日程、检索和生图复核](v3-polish-verification.md)。此前 A–F 的实现和阶段性证据见[群聊体验与复杂任务验证记录](v3-evolution-verification.md)。

新一轮的[原生工具试验](v3-native-trial.md)、[复杂任务运行说明](v3-runtime.md)、[定期群报](v3-scheduling.md)和[可选检索基准](v3-retrieval.md)已单列。下方 2026-12-18 的评审和证据数量是历史基线。

**当前不进真实测试群。** [独立质量首轮实测](v3-quality-results.md)覆盖 16 组、31 个变体。真实模型单独通过 6 组，叠加固定动作检查后 5 组满足本轮要求。详见[评测规则](v3-quality.md)和[分批修复计划](v3-quality-plan.md)。下表记录的是已有证据类型，不能据此推断回答质量。

按[原设计](v3-design.md)的阶段 0 至 5 记录。设计、旧版样本和三个主流程已有验证结果。阶段 3 的日常能力和共用控制台已接入隔离环境，阶段 4 的扩展已有分项评测。阶段 5 已有[迁移与回退的隔离演练](v3-handoff.md)。[同输入对照](v3-comparison.md)已覆盖五类请求和主动任务。首轮匿名打分已发现并复测两处回退。仍需扩大独立评审样本，改进图片追问、链接和提醒的开销，验证真实设备和独占切换。

[原验收表](v3-acceptance.md)共 85 项。各项只记一次，优先列阻碍放行的因素。下列数字用于追踪证据，不能当作发布通过率。

| 标记 | 数量 | 含义 |
|---|---:|---|
| 有隔离验证 | 69 | 有针对性的本地用例。使用合成群聊、可控时钟、模拟故障和设备，个别场景另有真实模型结果 |
| 待实机 | 12 | 已有回放，还需要真实站点、系统、微信或授权设备验证 |
| 部分 | 0 | 已实现部分行为，缺少对应功能或完整对比 |
| 停用 | 4 | 按计划移出默认能力或继续暂停，只验证隔离与留档 |

模型样本、性能和复跑步骤见[开发说明](v3-development.md)。双端浏览器通过不等于真实手机完成私网配对。发布仍须逐项满足[放行条件](v3-acceptance.md#上线前的判断)。

## 最近一次跨平台核查

| 环境 | 范围 | 结果 | 不包含的验证 |
|---|---|---|---|
| Mac | 全仓库 2,420 项，其中 V3 974 项 | 2,417 通过、3 跳过，72.14 秒 | Windows TLS、控制管道与内核互斥 |
| Windows 宿主机 | V3 隔离包 971 项，包含 Win32 互斥 | 957 通过、14 跳过，281.25 秒 | 缺少浏览器依赖 11 项，旧提交归档 2 项，Linux 生命周期 1 项。未接管登录微信的虚拟机 |
| Linux | 群报、媒体、日程、模型契约等专项 | 229 通过，9.06 秒。系统现有字体生成中文日报 | 未连接线上数据或切换服务 |

各平台存在重复项。Windows 这一轮在新增 3 项字体用例之前执行。Mac 全量包含最新字体兼容与出图失败跟踪。随后 `0428142` 修正近期对话的索引，新增一项历史扫描检查。Mac 的对话、语音和备份专项通过 61 项。Linux 与 Windows 分别通过 90 项对话与出图相关检查，均覆盖新索引和字体。真实微信、百炼语音、真实手机和切换均待单独核实。日常开发可用[分模块命令](v3-testing.md#执行分层与反馈时间)，完整跑法和测试合并记录见[测试审查](v3-test-audit.md)。

固定回复回放中的图片追问，V3 先按位置提示选图，再请求视觉模型，旧版和 V3 各用 1 次和 2 次调用。真实模型在首组样本里分别用了 3 次和 2 次。需扩大样本才能判断实际耗时差异，见[分项结果](v3-comparison.md#五类回答的匿名对照)。

## 日常请求

| 编号 | 状态 | 核查内容与缺口 | 本地用例 |
|---|---|---|---|
| U01 | 有隔离验证 | 帮助只列出当前成员可用的能力 | [conversation](../tests/v3/test_conversation.py)、[registry](../tests/v3/test_registry.py) |
| U02 | 有隔离验证 | 重置本人的短期对话和隐式报告引用 | [conversation](../tests/v3/test_conversation.py)、[memory_eval](../tests/v3/test_memory_eval.py) |
| U03 | 有隔离验证 | 运势按群启用，重启与停用均验证 | [skill_policy](../tests/v3/test_skill_policy.py) |
| U04 | 有隔离验证 | 活跃榜按成员去重并过滤机器人和指令 | [archive](../tests/v3/test_archive.py) |
| U05 | 有隔离验证 | 仅查本人的本会话记忆 | [memory](../tests/v3/test_memory.py)、[memory_eval](../tests/v3/test_memory_eval.py) |
| U06 | 有隔离验证 | 个人偏好须由本人的消息提供依据 | [memory](../tests/v3/test_memory.py) |
| U07 | 有隔离验证 | 按可确认的昵称绑定，重名时拒绝写入 | [memory](../tests/v3/test_memory.py) |
| U08 | 有隔离验证 | 群管理员能写入本群共同记录 | [memory](../tests/v3/test_memory.py)、[skill_policy](../tests/v3/test_skill_policy.py) |
| U09 | 有隔离验证 | 遗忘阻止旧证据复活并拦截待发结果 | [memory](../tests/v3/test_memory.py)、[recovery](../tests/v3/test_recovery.py)、[handoff_return](../tests/v3/test_handoff_return.py) |
| U10 | 有隔离验证 | 精确引用和自定义金句分别处理 | [quotes](../tests/v3/test_quotes.py) |
| U11 | 有隔离验证 | 查询本群有效收藏，限定关键词 | [quotes](../tests/v3/test_quotes.py) |
| U12 | 有隔离验证 | 金句榜按作者身份统计，删除后刷新 | [quotes](../tests/v3/test_quotes.py) |
| U13 | 有隔离验证 | 管理权限和同号不同群隔离 | [quotes](../tests/v3/test_quotes.py) |
| U14 | 有隔离验证 | 区分自然周、滚动七天、最近条数并覆盖稀疏日期 | [reports](../tests/v3/test_reports.py)、[snapshot](../tests/v3/test_snapshot.py)、[flows](../tests/v3/test_flows.py) |
| U15 | 有隔离验证 | 复用同一结构化报告生成或重画，渲染失败退回文字 | [actions](../tests/v3/test_actions.py)、[followup](../tests/v3/test_followup.py)、[layout](../tests/v3/test_layout.py) |
| U16 | 有隔离验证 | 词云排除已失效材料，缺字体时返回词频并记录原因 | [cloud](../tests/v3/test_cloud.py) |
| U17 | 有隔离验证 | 群内画像引证发言，样本不足时不写长期记录 | [archive](../tests/v3/test_archive.py) |
| U18 | 有隔离验证 | 摘要优先使用明确引用，多条来源要求澄清 | [shares](../tests/v3/test_shares.py) |
| U19 | 有隔离验证 | 实测公开页复用与登录限制，标题不充当正文。微信分享实机见W03 | [shares](../tests/v3/test_shares.py)、[social_sources](../tests/v3/test_social_sources.py)、[share_media](../tests/v3/test_share_media.py) |
| U20 | 有隔离验证 | 公开查询与引用地址已核对，模拟限流和超时切换 | [shares](../tests/v3/test_shares.py)、[public_reader](../tests/v3/test_public_reader.py) |
| U21 | 有隔离验证 | 只展示当前角色和本群可用的表情标签 | [stickers](../tests/v3/test_stickers.py) |
| U22 | 待实机 | 已检验角色、来源和失效保护，微信表情到达待验 | [stickers](../tests/v3/test_stickers.py)、[device](../tests/v3/test_device.py) |
| U23 | 有隔离验证 | 每月四号按北京时间九点提醒，重复事件只建一次 | [flows](../tests/v3/test_flows.py)、[semantic_eval](../tests/v3/test_semantic_eval.py)、[turn_parity](../tests/v3/test_turn_parity.py) |
| U24 | 有隔离验证 | 成员查看自己的计划，管理员通过控制台查看本群计划 | [actions](../tests/v3/test_actions.py)、[operator_jobs](../tests/v3/test_operator_jobs.py) |
| U25 | 有隔离验证 | 按身份、版本和请求区分跳过与取消 | [control](../tests/v3/test_control.py)、[actions](../tests/v3/test_actions.py) |
| U26 | 有隔离验证 | 按日期、姓名、短词、明确引用和获准的图片描述检索 | [archive](../tests/v3/test_archive.py)、[archive_images](../tests/v3/test_archive_images.py)、[retrieval_eval](../tests/v3/test_retrieval_eval.py) |
| U27 | 待实机 | 引用转写与权限已测，百炼真实识别和桌面采集待验 | [speech](../tests/v3/test_speech.py)、[speech_service](../tests/v3/test_speech_service.py)、[wechat_voice](../tests/v3/test_wechat_voice.py) |

## 控制台

| 编号 | 状态 | 核查内容与缺口 | 本地用例 |
|---|---|---|---|
| C01 | 有隔离验证 | 会话独立绑定人设与音色，修改后旧回复失效 | [operator_commands](../tests/v3/test_operator_commands.py)、[conversation](../tests/v3/test_conversation.py)、[speech](../tests/v3/test_speech.py) |
| C02 | 有隔离验证 | 只同步群名和稳定标识，跨群目录仅超级管理员可见 | [directory](../tests/v3/test_directory.py)、[group_bridge](../tests/v3/test_group_bridge.py)、[operator_access](../tests/v3/test_operator_access.py) |
| C03 | 有隔离验证 | 双端核对账号和群标识，重名拒发，开群首批与旧队列仅补录 | [directory](../tests/v3/test_directory.py)、[group_bridge](../tests/v3/test_group_bridge.py)、[operator_browser](../tests/v3/test_operator_browser.py)、[inbound](../tests/v3/test_inbound.py) |
| C04 | 有隔离验证 | 停用群阻断排队任务，已提交项保留证据 | [operator_commands](../tests/v3/test_operator_commands.py)、[recovery](../tests/v3/test_recovery.py) |
| C05 | 有隔离验证 | 区分设备心跳、桌面就绪、合并和投递状态 | [operator_records](../tests/v3/test_operator_records.py)、[heartbeat](../tests/v3/test_heartbeat.py) |
| C06 | 有隔离验证 | 语音接收、回复和群全量转写使用独立开关 | [operator_commands](../tests/v3/test_operator_commands.py)、[speech](../tests/v3/test_speech.py) |
| C07 | 有隔离验证 | 保存用户选中的具体原图并固定角色 | [operator_stickers](../tests/v3/test_operator_stickers.py) |
| C08 | 有隔离验证 | 删除指定角色素材，失效项禁止发送 | [operator_stickers](../tests/v3/test_operator_stickers.py)、[stickers](../tests/v3/test_stickers.py) |
| C09 | 有隔离验证 | 控制台与聊天共用日程、群报和词云权限 | [operator_jobs](../tests/v3/test_operator_jobs.py)、[cloud](../tests/v3/test_cloud.py) |
| C10 | 有隔离验证 | 分群控制插话与复读，发送前再核对 | [participation](../tests/v3/test_participation.py)、[operator_commands](../tests/v3/test_operator_commands.py) |
| C11 | 有隔离验证 | 低频冒泡受沉默时间与名额约束 | [participation](../tests/v3/test_participation.py) |
| C12 | 有隔离验证 | 关闭自动分享处理不扩大显式读取权限 | [shares](../tests/v3/test_shares.py)、[skill_policy](../tests/v3/test_skill_policy.py) |
| C13 | 有隔离验证 | 免提及的发言不能抢答他人对话 | [participation](../tests/v3/test_participation.py)、[burst](../tests/v3/test_burst.py) |
| C14 | 有隔离验证 | 稳定成员编号与授予权限由管理员核对 | [operator_commands](../tests/v3/test_operator_commands.py) |
| C15 | 有隔离验证 | 收权使排队任务与执行中的旧版本失效 | [recovery](../tests/v3/test_recovery.py)、[operator_commands](../tests/v3/test_operator_commands.py) |
| C16 | 有隔离验证 | 分页查看成员授权与来源，禁止外群访问 | [operator_commands](../tests/v3/test_operator_commands.py)、[operator_access](../tests/v3/test_operator_access.py) |
| C17 | 有隔离验证 | 用户、群、调用与单轮预算可设，过期编辑不能覆盖 | [operator_limits](../tests/v3/test_operator_limits.py)、[operator_commands](../tests/v3/test_operator_commands.py) |
| C18 | 有隔离验证 | 技能停用限制挂载、任务和缓存结果 | [skill_policy](../tests/v3/test_skill_policy.py)、[registry](../tests/v3/test_registry.py) |

## 暂停与可选

| 编号 | 状态 | 核查内容与缺口 | 本地用例 |
|---|---|---|---|
| P01 | 停用 | 需求草稿保留在旧档，迁移只核对来源，无自动提交 | [handoff](../tests/v3/test_handoff.py) |
| P02 | 停用 | 自进化诊断未注册，状态检查独立于诊断 | [handoff](../tests/v3/test_handoff.py)、[registry](../tests/v3/test_registry.py) |
| P03 | 停用 | 旧审计留档，不提供恢复自动进化的聊天动作 | [handoff](../tests/v3/test_handoff.py) |
| P04 | 停用 | 海龟汤退出默认能力，旧进度留档，可选娱乐以运势验证 | [handoff](../tests/v3/test_handoff.py)、[skill_policy](../tests/v3/test_skill_policy.py) |

## Agent 与扩展

| 编号 | 状态 | 核查内容与缺口 | 本地用例 |
|---|---|---|---|
| A01 | 有隔离验证 | 中途补充与确认后的词云引用互不冒用 | [interrupts](../tests/v3/test_interrupts.py)、[report_dependencies](../tests/v3/test_report_dependencies.py) |
| A02 | 有隔离验证 | 取消、超时与受限扩展权限经过故障注入 | [hooks](../tests/v3/test_hooks.py)、[interrupts](../tests/v3/test_interrupts.py) |
| A03 | 有隔离验证 | 末尾技能仍可发现，重复技能与已停用能力拒绝挂载 | [actions](../tests/v3/test_actions.py)、[registry](../tests/v3/test_registry.py) |
| A04 | 有隔离验证 | 两种模型协议的连接重试、读取超时、写入去重、产物与计量已对照 | [provider_parity](../tests/v3/test_provider_parity.py)、[provider_contract](../tests/v3/test_provider_contract.py)、[metering](../tests/v3/test_metering.py)、[context_budget](../tests/v3/test_context_budget.py)、[recovery](../tests/v3/test_recovery.py) |

## 日程与持续跟进

| 编号 | 状态 | 核查内容与缺口 | 本地用例 |
|---|---|---|---|
| T01 | 有隔离验证 | 连续改期、跳过与取消复用原计划 | [flows](../tests/v3/test_flows.py)、[semantic_eval](../tests/v3/test_semantic_eval.py) |
| T02 | 有隔离验证 | 按所有人和版本暂停、恢复与作废旧执行者 | [control](../tests/v3/test_control.py)、[actions](../tests/v3/test_actions.py)、[recovery](../tests/v3/test_recovery.py) |
| T03 | 有隔离验证 | 短月、月末、跨年与并发领取，固定提醒到点不调模型 | [calendar](../tests/v3/test_calendar.py)、[flows](../tests/v3/test_flows.py)、[recovery](../tests/v3/test_recovery.py)、[proactive_eval](../tests/v3/test_proactive_eval.py) |
| T04 | 有隔离验证 | 群报生成和入队中断可恢复，开始提交后结果未知则停止重发 | [flows](../tests/v3/test_flows.py)、[recovery](../tests/v3/test_recovery.py)、[device](../tests/v3/test_device.py) |
| T05 | 有隔离验证 | 单独授权委托，静默与查证失败分别记账 | [scheduled_tasks](../tests/v3/test_scheduled_tasks.py) |
| T06 | 有隔离验证 | 同一来源只登记一次，迟到的图片能唤醒原任务，逐条统计漏报与误报 | [event_watch](../tests/v3/test_event_watch.py)、[proactive_eval](../tests/v3/test_proactive_eval.py) |
| T07 | 有隔离验证 | 第501条触发，同日一次，跨日再计数 | [conditions](../tests/v3/test_conditions.py) |
| T08 | 有隔离验证 | 手动与定时使用独立请求，停用后核对进行中项 | [triggers](../tests/v3/test_triggers.py)、[control](../tests/v3/test_control.py) |
| T09 | 有隔离验证 | 反复离线轮询不消耗发送次数，已领取项最多三次 | [flows](../tests/v3/test_flows.py)、[recovery](../tests/v3/test_recovery.py)、[device](../tests/v3/test_device.py) |
| T10 | 有隔离验证 | 已扫描与已通知分开，补取截止前迟到的实时更正，失效后阻止旧内容送出 | [scheduled_tasks](../tests/v3/test_scheduled_tasks.py) |

## 记忆与上下文

| 编号 | 状态 | 核查内容与缺口 | 本地用例 |
|---|---|---|---|
| M01 | 有隔离验证 | 百轮与千轮短对话保持同等输入，问句和引用不拆断 | [context_budget](../tests/v3/test_context_budget.py) |
| M02 | 有隔离验证 | 角色重置、群内证据、授权画像和撤销均受范围约束 | [sharing](../tests/v3/test_sharing.py)、[conversation](../tests/v3/test_conversation.py)、[memory](../tests/v3/test_memory.py) |
| M03 | 有隔离验证 | 固定字面查询与真实模型生成线索分别打分 | [retrieval_eval](../tests/v3/test_retrieval_eval.py)、[recall_policy](../tests/v3/test_recall_policy.py) |
| M04 | 有隔离验证 | 两跳证据链区分建议和更正，排除失效来源 | [archive](../tests/v3/test_archive.py) |
| M05 | 有隔离验证 | 同图去重、图文线索、过期原件与192个合成查询已验，真实微信取图另见W01 | [media_index](../tests/v3/test_media_index.py)、[image_availability](../tests/v3/test_image_availability.py)、[image_retrieval](../tests/v3/test_image_retrieval.py)、[archive_images](../tests/v3/test_archive_images.py) |
| M06 | 有隔离验证 | 关闭、按需、每轮模式的调用上限与失败恢复已测 | [recall_policy](../tests/v3/test_recall_policy.py)、[burst](../tests/v3/test_burst.py) |

## 群报与画图

| 编号 | 状态 | 核查内容与缺口 | 本地用例 |
|---|---|---|---|
| R01 | 有隔离验证 | 两批各 4200 条样本覆盖 7 个和 6 个活跃日期，保留更正和不同发言人，18 条同主题引用分条核实 | [reports](../tests/v3/test_reports.py)、[replay](../tests/v3/test_replay.py)、[blind_parity](../tests/v3/test_blind_parity.py)、[report_sampling](../tests/v3/test_report_sampling.py) |
| R02 | 有隔离验证 | 文字和换主题复用报告，下一次定时另取截止时间 | [flows](../tests/v3/test_flows.py)、[report_dependencies](../tests/v3/test_report_dependencies.py) |
| R03 | 有隔离验证 | 群报模板与用户数据图表分开渲染，检查中文与来源、柱图数字与时间、空话题排版和出图失败轨迹 | [charts](../tests/v3/test_charts.py)、[layout](../tests/v3/test_layout.py)、[creation_eval](../tests/v3/test_creation_eval.py)、[turn_parity](../tests/v3/test_turn_parity.py)、[actions](../tests/v3/test_actions.py) |
| R04 | 有隔离验证 | 周五晚恢复后仍按原计划时间截取，不吸收后续发言 | [flows](../tests/v3/test_flows.py)、[snapshot](../tests/v3/test_snapshot.py) |

## 微信收发

| 编号 | 状态 | 核查内容与缺口 | 本地用例 |
|---|---|---|---|
| W01 | 待实机 | 图片交错与迟到回放通过，真实图片获取和等待时间待验 | [media](../tests/v3/test_media.py)、[wechat_media](../tests/v3/test_wechat_media.py) |
| W02 | 待实机 | 嵌套、缺位和第十张定位已测，真实微信转发链待验 | [wechat_media](../tests/v3/test_wechat_media.py)、[media](../tests/v3/test_media.py) |
| W03 | 待实机 | 公共读取、独立站点扩展、审核、复用与视频限制已测，真实发送待验 | [social_sources](../tests/v3/test_social_sources.py)、[shares](../tests/v3/test_shares.py)、[share_media](../tests/v3/test_share_media.py) |
| W04 | 待实机 | 角色音色与未确认语音的恢复已测，真实合成与录音送达待验 | [speech](../tests/v3/test_speech.py)、[wechat_voice](../tests/v3/test_wechat_voice.py) |
| W05 | 待实机 | 空提及、引用、合并和撤销已测，客户端实际展示与接收待验 | [burst](../tests/v3/test_burst.py)、[participation](../tests/v3/test_participation.py)、[inbound](../tests/v3/test_inbound.py) |
| W06 | 待实机 | 离线和互斥锁在隔离环境通过，真实微信登录恢复与设备接管待验 | [heartbeat](../tests/v3/test_heartbeat.py)、[bridge](../tests/v3/test_bridge.py)、[device](../tests/v3/test_device.py) |
| W07 | 待实机 | 逐项回执、部分成功和迟到确认已有故障回放，微信实际凭证待验 | [share_media](../tests/v3/test_share_media.py)、[device](../tests/v3/test_device.py) |
| W08 | 待实机 | 仅清过期缓存和临时文件已测，实际微信目录不做试删 | [retention](../tests/v3/test_retention.py) |

## 运维与交接

| 编号 | 状态 | 核查内容与缺口 | 本地用例 |
|---|---|---|---|
| O01 | 待实机 | 桌面和窄屏浏览器同一控制台已测，真实手机私网接入待验 | [operator_browser](../tests/v3/test_operator_browser.py)、[operator_records](../tests/v3/test_operator_records.py)、[operator_http](../tests/v3/test_operator_http.py) |
| O02 | 待实机 | 旧库往返、设备增量、迟到回执与独占租约已回放，真实微信及切换仍待验 | [handoff](../tests/v3/test_handoff.py)、[handoff_return](../tests/v3/test_handoff_return.py)、[handoff_jobs](../tests/v3/test_handoff_jobs.py)、[handoff_device](../tests/v3/test_handoff_device.py)、[handoff_receipts](../tests/v3/test_handoff_receipts.py) |
| O03 | 有隔离验证 | 低空间与并发补建测试已记录写等待、前台耗时和日志峰值 | [storage_load](../tests/v3/test_storage_load.py)、[media_index](../tests/v3/test_media_index.py) |
| O04 | 有隔离验证 | 一致快照、附件摘要、恢复和不启动服务约束已验 | [backup](../tests/v3/test_backup.py)、[handoff_media](../tests/v3/test_handoff_media.py) |
