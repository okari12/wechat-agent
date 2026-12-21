# 微信 Agent V3 SQLite 与故障恢复

[详细设计](v3-detail.md) · [扩展契约](v3-extensions.md) · [日程规则](v3-scheduling.md) · [记忆规则](v3-memory.md) · 设计稿

## 存储边界

本地一份 SQLite 主库保存权威业务状态。Windows 只保留设备侧入站暂存和发送证据。媒体放文件存储，由业务记录引用。空库按 V3 结构创建。旧数据从一致性副本一次性导入。本文是实现约束与事务示例，部署脚本另行实现。

- 每个连接启用外键。主库使用 WAL，一个写连接排队做短事务，读请求使用独立连接。入站、回执、撤权、取消、到期登记优先。长查询按冻结位置分页，释放读事务后再调模型。维持有界队列，容量不足时向设备返回可重试错误，设备保留未确认事件。
- 业务 ID 用应用生成的不透明文本。`s` 代表 `scope_id`，由账号、会话类型和平台会话键唯一确定。所有会话子表都带 `s`。主键为 `(s, id)` 的表，其子表用相同范围的复合外键。跨会话引用默认非法。索引和向量库不向调用方暴露全局任意查询。
- 时刻统一为 UTC 整数毫秒。规则另存时区和日历。区间一律左闭右开。运行用单调时钟测量耗时，同时保存可跨重启核对的绝对到期时刻。余额用整数最小计价单位，计价版本、币种和未定价用量单列。
- 以下表格省略常规创建与更新时间。`PK`、`U`、`I` 分别表示主键、唯一约束、查询索引。键列必填，`?` 表示可空。状态与枚举有白名单检查，版本与尝试次数非负。可变参数用带模式版本的结构化值，授权、范围、时间、状态与去重键独立成列。
- 一期预留记忆基础表。全文和向量索引、图关系到对应能力接入时创建。避免全量复制聊天正文。`*_ref` 的业务引用带所属范围与类型，禁止用机器路径、外部 URL 或隐式行号作持久身份。

## 关系与查询

### 会话、入站和授权

| 表 | 主要字段 | 约束与访问方式 |
|---|---|---|
| `scopes` | `s, account, kind, peer, enabled, owner_epoch, policy_rev, memory_rev, persona_rev, last_seq, settings` | `PK(s) U(account,kind,peer)`。更改策略单调增版本 |
| `members`、`grants` | 稳定成员 ID、显示名、身份状态。授权记录含 `member, capability, granted_by, expires_at?, revoked_at?` | 分别 `PK(s,member)`、`PK(s,member,capability)`。授权变化同步递增 `policy_rev` |
| `contexts` | `s, actor, context_rev, start_seq, pending_ref?, expires_at?` | `PK(s,actor)`。重开对话提升版本并清掉待补充引用 |
| `persona_bindings` | `s, persona_rev, persona_id, template_rev, voice_ref, sticker_set_ref` | `PK(s,persona_rev)`。按会话类型选模板，音色与文字随同一版本切换 |
| `events` | `s, id, source_key, seq, actor, origin, source_at, received_at, kind, body_ref?, quote_key?, digest, route_state, route_at, primary_event?` | `PK(s,id) U(s,source_key) U(s,seq) I(s,source_at,seq) I(s,actor,source_at,seq) I(route_state,route_at)` |
| `changes` | `s, seq, kind, entity_id, version, cause, live` | `PK(s,seq) U(s,kind,entity_id,version)`。记录入站、媒体补齐、更正和失效，供按序增量扫描 |
| `media_slots` | `s, event_id, position, ordinal, kind, state, media_ref?, digest?, expires_at, version, change_seq` | `PK(s,event_id,position) U(s,event_id,kind,ordinal) I(state,expires_at)`。嵌套路径固定，按原扫描顺序分类型编号 |
| `devices`、`send_owners` | 设备登记、吊销、设备类型、账号、最后心跳、登录与桌面状态。发送者含 `account, instance, epoch, until` | `PK(device_id)`、`PK(account)`。控制台会话与适配器凭据隔离，凭据只存校验材料 |

`scopes.last_seq` 在主库写事务内递增。新事件与它的首条变更共用一个序号，附件和更正取得新序号。`events` 中原文不可原位覆盖。聚合按事件身份计数，版本更新不会多出一条发言。停用及未授权内容按归档策略只存最少去重与状态信息。

### 执行与计划

| 表 | 主要字段 | 约束与访问方式 |
|---|---|---|
| `runs` | `s, id, trace_id, request_key, actor, owner?, origin, parent?, dependency?, job_id?, occurrence_key?, job_rev?, revision, guards, intent_ref, budget, state, stage, ready_at, deadline, attempts, max_attempts, lease_token?, lease_until?, snapshot_ref?, outcome?, reason?` | `PK(s,id) U(s,request_key) I(state,ready_at) I(state,lease_until) I(s,actor,state)`。计划运行额外 `U(s,job_id,occurrence_key)` |
| `run_inputs` | `s, run_id, event_id, purpose, ordinal, revision` | `PK(s,run_id,event_id,purpose,revision) I(s,event_id)`。分别标明主消息、补充、证据与引用。一次入站只有一个主路由，可另供多个订阅读取 |
| `waits` | `s, run_id, revision, dependency_key, checkpoint, resume_kind, due_at, consumed_at?` | `PK(s,run_id,revision,dependency_key,checkpoint) I(s,dependency_key) I(due_at)`。同一等待只唤醒一次 |
| `operations` | `s, operation_id, principal, request_key, action, input_hash, run_id?, step_id?, state, result_ref?, remote_key?, valid_until?` | `PK(s,operation_id) U(s,principal,request_key) I(s,run_id,step_id)`。控制台、聊天和后台命令共用判重规则 |
| `usage` | `s, run_id, call_id, class, provider_ref, model_rev, reserved, actual?, tokens_in?, tokens_out?, state, period` | `PK(s,run_id,call_id) I(period,s,state)`。所有模型分支共享预算 |
| `jobs` | `s, id, owner, grant_limit, rule, zone, action, entry_rev, params, policy, next_at?, state, revision, valid_until?` | `PK(s,id) I(state,next_at) I(s,owner,state)`。已取消保留标识。订阅按会话与类别取候选 |
| `job_exceptions` | `s, job_id, occurrence_key, operation_id, reason` | `PK(s,job_id,occurrence_key)`。跳过一次不改变周期 |
| `job_progress` | `s, job_id, scan_seq, pending_through?, window_key?, condition_state?, revision` | `PK(s,job_id)`。处理水位、条件边沿和合并后的增量上限 |
| `job_updates` | `s, job_id, item_ref, change_rev, run_id, action_id?, status, confirmed_at?` | `PK(s,job_id,item_ref,change_rev) I(s,run_id)`。区分跟进中、已排队、已通知和待核对 |

`runs` 约束计划 ID、版本与期次键同时存在或同时为空。动作包含触发依据、截止条件、预期输出和静默条件。时间键按计划 UTC 时刻，事件键按实时来源 ID，条件键按规则和业务窗口，手动键按显式请求 ID。键使用不同类型前缀。计划版本不参与同一期的唯一性。手动运行不推进自动计划。

### 原生循环增加的记录

以下名称对应当前 [SQLite 建表语句](../wechat_agent/v3/persistence/storage.py)，与上面的目标模型分开。恢复时先查运行、有效修订和主体权限。

| 记录 | 写入及失效规则 |
|---|---|
| `mention_candidates`、`bound_inputs`、`media_renewals`、`clarification_holds` | 绑定同人未解问题、材料事件和续取窗口。歧义暂停目标任务。明确引用、终态或过期释放等待，不将另一人的最近图片充当缺失图片 |
| `read_runs`、`read_cursors` | 固定连接、首次领取、累计调用、下个队列和检查点。游标仅授权同群、同任务、同修订、同目标及同查询。换修订和终态清除检查点及游标，已用预算不重置。服务商推理续接项仅在同进程本轮使用 |
| `external_attempts` | 每次付费来源调用前登记操作摘要、次数、日期和待定结果。按来源、群和运行扣额度，限流等待跨午夜。未知结果禁止自动重发 |
| `diagnostic_steps`、`diagnostic_refs` | 只向用户和模型投影安全枚举。异常追问使用原任务引用，不复制查询词、外部响应或堆栈。五分钟是查询有效窗口，不代表已物理删除审计行 |
| `artifacts`、`media_reads`、`read_handles`、`presentations` | 原件、预览、短期访问柄与实际展示顺序独立。原件可重取窗口 15 分钟，跨轮重新核权并签发。修订或终态清除运行句柄。清理时保留待投递、投递中和结果不确定的素材，详见 [sweep](../wechat_agent/v3/workspace/assets.py) |
| `schedule_views`、`report_requests`、`current_report_requests` | 序号指向当时看到的任务版本。等价公共群报只共用生成和投递，保留独立请求。查询视图校验双方修订，撤销或更正时解除失效关联 |

这些运行表与长期记忆分开。进入试用前需单列检查点体积、诊断和账本保留期、过期文件回收及数据库增长。任何文件清理只涉及本服务管理的派生产物。

### 证据、记忆与产物

| 表 | 主要字段 | 约束与访问方式 |
|---|---|---|
| `evidence` | `s, id, revision, event_id, position?, change_seq, content_ref, visible, role_id?, classification` | `PK(s,id,revision) I(s,event_id,change_seq)`。补图或更正追加版本，原附件保留 |
| `facts`、`fact_evidence` | 旧版个人偏好与群记录，按 `s,id,revision` 管理 | 一期保留现有读写。二期回查有效来源后才允许单独迁入新结构，不能直接从旧表名推定分类 |
| `quotes` | 金句含 `author, event_ref?, custom, text_ref, state` | 保留原消息关联，引用或收藏不提供当事人确认 |
| `derived_sources` | `s, output_kind, output_id, output_rev, evidence_id, evidence_rev` | 以上字段构成主键。`I(s,evidence_id,evidence_rev)` 反查派生项。写入时将派生依赖展开到原证据，引用到同范围证据版本 |
| `exclusions` | `s, kind, ref, effective_seq, cause, operation_id` | `PK(s,kind,ref)`。遗忘屏障保留最少标识及生效水位，不存被忘记的原文 |
| `snapshots` | `s, id, start_at, end_at, zone, through_seq, filter_rev, guards, coverage_ref?, manifest_ref?` | `PK(s,id) I(s,start_at,end_at,through_seq)`。明确按条数查询时另记取样模式及数量 |
| `artifacts` | `s, id, kind, revision, snapshot_id?, parent_ref?, cache_key, payload_ref, digest, guards, state, expires_at?` | `PK(s,id,revision) I(s,kind,cache_key,state)`。结构化报告、主题渲染和文件分开记 |
| `maintenance` | `s, kind, partition, watermark, target_rev, state, due_at, attempts, lease_until?` | `PK(s,kind,partition) I(state,due_at)`。增量整理、清除与索引补建可恢复 |

报告引用和统计以冻结的 `through_seq` 为入库上界。查询在指定业务窗口内，按原时间排序，取各来源不超过上界的最新版本。再按**当前**可见性、撤权和遗忘规则过滤。冻结位置不能保留过期权限。整窗统计与精确引语同时受限。事件删除或权限变化时整窗聚合先失效，禁止只剔除引语后继续显示旧统计。

### 记忆表预留

[基础记忆表](../wechat_agent/v3/knowledge/schema.py) 和 [证据与失效表](../wechat_agent/v3/knowledge/schema.py) 随 [Store 初始化](../wechat_agent/v3/persistence/storage.py) 在同一事务内幂等创建。全新环境默认不开启四层记忆。只有单群显式开启后，才为相应新消息收集身份和话题线索并接受已授权提案。不回填旧资料，不向旧 `facts` 双写。见[四层记忆试用边界](v3-memory.md#一期与二期的边界)和[结构测试](../tests/v3/test_memory_schema.py)。

| 层 | 预留表 | 数据约束 |
|---|---|---|
| 0 | `memory_identities`、`memory_aliases` | 同一 `s` 内以 `wxid` 为身份锚点。别名按类型、原名、检索键和有效区间关联。当前群名片与原昵称各限一个，多人可同名。确认称呼必有同范围来源，二期核验发言人为本人 |
| 1 | 复用 `events`、引用与重置边界 | `s` 对应 `scope_id`，`key` 对应 `event_id`。读取 最多 20 条现场窗口及本人近期轮次，不另存一份聊天正文 |
| 2 | `memory_episodes`、`memory_episode_events` | 每个话题版本记录起止时间、快照、摘要。按提议、变更、决议、撤回或上下文关联同范围原消息。原消息可参与多个话题与阶段 |
| 3 | `memory_entries`、`memory_entry_sources` | 分类仅 `fact / meme / tentative`。主来源必填，从 `events.actor / at` 还原发言人和原时间。个人对象绑定同群身份，群决议绑定话题版本。附加证据区分支持、上下文、确认和纠正，同一原话可支持多条主张 |

同一 `(s,id)` 最多一个活动版本，后继只能引用该记录的前一版。`tentative` 必须有晚于入库时刻的到期时间，当前只接收实时委托，有效期 3 天。在模型调用、提交、投递领取和开始发送前检查依赖。到期直接停用，后台清理的进度不决定可见性。

- `verified_notes` 限定经核验的类别。`memory_spans` 记录每条原话的字符区间及指纹。每次回查都从 `events` 验证署名、原文、排除标记和范围。
- `memory_entry_sources` 为共同决定保留多份独立确认。旧版纠正后，即使撤掉新来源也不恢复旧版。`memory_uses` 绑定本轮实际读取的版本。`memory_lookups` 排除后续会话中的记忆问答，防止把玩笑重新当作事实。
- `topic_sources` 记录排队状态，`topic_links` 记录候选关系。`topic_steps` 绑定来源事件、说话人、版本及片段偏移，`topic_fts` 按消息序号和群内词元检索。`topic_omissions` 保留遗忘对应来源的排除标志。撤回、排除或停用时同步清理相关派生项，保留原始聊天和附件。

二期用 SQLite FTS5 分词与轻量向量索引检索同范围事件和主张，均为可重建派生项。索引绑定范围、来源版本和用途，向量另记模型、维度、预处理版本和内容摘要。撤权、纠正和遗忘立即阻止旧版被访问，再异步清理。旧 `profile_fields` 不接入二期跨群召回。关系边 `edges(s,src,relation,dst,revision)` 和图片索引按需扩展。

### 投递与审计

| 表 | 主要字段 | 约束与访问方式 |
|---|---|---|
| `outbox` | `s, id, run_id, action_id, part_no, required, kind, payload_ref, payload_digest, guards, state, attempts, max_attempts, ready_at, expires_at, current_attempt?, lease_until?` | `PK(s,id) U(s,action_id,part_no) I(state,ready_at,expires_at) I(s,run_id)`。目标由 `s` 解出，不接受正文中的地址 |
| `delivery_attempts` | `s, id, item_id, attempt_no, instance, owner_epoch, device_epoch, token_hash, claimed_at, begun_at?, ended_at?, result?` | `PK(s,id) U(s,item_id,attempt_no)`。令牌仅用于相应设备的本次尝试 |
| `receipts` | `s, attempt_id, receipt_key, kind, proof_ref?, observed_at, received_at` | `PK(s,attempt_id,receipt_key)`。保留迟到与矛盾证据，重复上报不重复计数 |
| `trace_events` | `trace_id, ordinal, s, run_id?, stage, code, ref?, duration_ms?, at` | `PK(trace_id,ordinal) I(s,at)`。只写结构化元数据，区分执行、投递、审核和观察失败 |
| `audit_log` | `id, actor_ref, scope_ref?, command, before_rev?, after_rev?, result, at` | `PK(id) I(scope_ref,at)`。凭证变更、授权、正文访问、迁移和人工处理均可核对 |

文件先写临时位置，核验类型、大小和摘要后原子移至稳定引用。数据库只引用已就绪文件。提交失败留下的孤立文件过宽限期后按引用清理。投递不明、仍在生成、已归档原件和有活动引用的文件不参加缓存回收。

## 提交与恢复

所有命令在事务内重读权限及业务对象。条件更新必须命中预期行数，任何一步失败整笔回滚。下列编号可用来标识崩溃位置。

| 提交点 | 同一笔事务完成什么 | 故障后从哪里继续 |
|---|---|---|
| D1 接收 | 查来源键、分配序号、写事件与变更、登记路由状态 | 设备重投同一键拿回原凭证。未路由事件从库恢复 |
| D2 路由 | 记录合并去向、参与结果、关联输入与唯一运行。订阅扫描另有可靠进度 | 同一主事件只能登记一个聊天运行。订阅以独立计划键去重 |
| D3 变更 | 按操作键与期望版本创建或修改计划、记忆等，更新凭证和必要确认项 | 读操作凭证。确认未送达只恢复投递。作为聊天终步时与 D6 合并 |
| D4 到期登记 | 核对计划、例外、有效期和重叠策略，写期次运行并推进下一次。固定通知在此直接完成 D6 | 事务前重扫到期计划，事务后扫未完成运行。无须回拨日历 |
| D5 执行领取 | 核对当前版本、时限、授权，分配令牌与租约，原子累计次数，恢复必需步骤引用 | 看租约、已登记外部动作及工作是否可重做。旧持有者失去提交权 |
| D6 结果提交 | 核对执行权、材料与权限。写业务修改、产物及依赖、执行结论、处理水位、待发项、必需后台工作 | 已提交复用结果，未提交按已确认步骤恢复。取材失败不推进扫描位置 |
| D7 发送领取 | 设备可用且有所有权后，锁定单项，累计尝试，写尝试凭证 | 未获开始许可而租约过期可有限重领。暂停领取期间只查心跳和期限 |
| D8 开始提交 | 再校验任务、材料、授权、设备、顺序和当前尝试。先持久化开始标记，再返回一次性许可 | 许可可能丢失也按不明处理。设备核对本地凭证，不重放微信操作 |
| D9 记录结果 | 匹配历史尝试，写不可变证据，更新分项状态。全部必要项确认才更新整轮与通知版本 | 重复凭证不重复入账。迟到成功可解开同项不明，矛盾证据转人工查证 |

### 运行领取示意

```sql
UPDATE runs
   SET state = 'running', attempts = attempts + 1,
       lease_token = :token, lease_until = :until
 WHERE s = :s AND id = :id AND revision = :revision
   AND state = 'queued' AND ready_at <= :now
   AND attempts < max_attempts AND deadline > :now
```

- 该语句用于首次执行和失败后重新领取。选取时按优先级、`ready_at` 和稳定 ID 排序。执行同一事务内还须验证 `owner_epoch`、策略、计划版本和上一步结果。若操作数为零则不执行。超限和超期由扫描器直接终结，不能永久留在待领队列。
- 正常等待附件或依赖的步骤先持久化检查点。新材料到达和登记等待都检查对方状态，避免信号先到造成永久挂起。恢复时原子消费匹配的 `waits` 并换令牌，只能继续后续步骤。已消费的依赖、超时重试、同一步再次执行不得走免计次续行。无进展由步骤和总时限终结。
- 续租与提交均要求 `state=running`、`revision`、`lease_token` 匹配且租约仍有效。过期扫描先检查步骤记录，只有安全接力才把任务改回 `queued`。永久错误与取消终止，不等到次数耗尽。生成首次加重做共最多 3 次，费用和截止时间贯穿所有轮次。
- 保存结果时若程序已撤权、所有者变化或计划失效，拒绝旧提交。若更正或遗忘改变了证据，只能重新核验仍有效的材料。更换模型不改变 `operation_id`。外部结果不明时只查询，不能以执行失败为由重复付费或外发。

### 日程竞争

- 到期读取旧版本后有人改期，登记时按 `revision` 与原 `next_at` 做条件更新，失败则重读。登记先成功时，改期事务使旧版未提交的运行和发送项失效。相同的计划时刻复用原期次记录，已确认或已进入 `begin` 的部分不可重建。
- 关闭群、停用技能或收回权限时提升版本。阻断未开始的发送。过期计划保留原因，恢复不集中补发。固定提醒最多合并补一次。日报只在本业务周期内补跑。跨天任务按上次成功的 `scan_seq` 继续。
- 事件和条件的真实来源、条件状态与消费位置同事务推进。条件“超过 500”只在同一业务日首次从不超过 500 到超过 500 时触发。逐条处理时对应第 501 条，批处理按变更序号定位第一次越界。无新增可静默推进，取材失败不能推进。跨天跟进按 `job_id + item_ref + change_rev` 判重，`confirmed_at` 只能由 D9 写入。

### 分项投递状态机

| 状态 | 允许变化 |
|---|---|
| `pending` | 设备就绪且未过期才到 `leased`。停用、撤权或取消到 `cancelled`，过期到 `expired` |
| `leased` | D8 成功到 `submitting`。失去租约且未开始、或明确提交前失败时，按剩余次数与时间退避到 `pending`，耗尽到 `failed` |
| `submitting` | 有平台成功证据到 `confirmed`。能证明没有提交才可按策略重试。掉线、超时或无法核实到 `uncertain` |
| `uncertain` | 只追加匹配尝试的证据。证实成功到 `confirmed`，证实没有提交后按有效性处理。无证据保持待查，不自动重新发送 |
| `confirmed`、`failed`、`expired`、`cancelled` | 不进入常规领取队列。重复回执去重，矛盾回执保留并告警，不能改写其他尝试或新运行 |

- Windows 调用 `begin` 前先将准备信息写本地日志。获准后先记录即将操作，再向微信提交，保存本地结果直到服务端确认。丢失响应或设备重启时先查证，不凭再次收到同一项重做操作。只有确认凭证才能写入已发送历史。
- 每项从入队起建议最长 15 分钟，业务期限更短时按短者，最多领取 3 次含首次。离线、弹窗或配置阻塞期间不反复领取。扫描器处理从未被领取但已过期的项目。超过发送期限不影响核对之前的回执。首次登记的补跑时限与入队后投递时限分开。
- 整轮按必要项聚合，展示各状态数量。有未知先标待核对，存在已确认且其余最终失败时标部分成功。无必需外发的静默和后台操作单列。只有全部必要项确认才计交付成功。已确认部分不得随失败项重发。

## 只读连接

[读连接管理](../wechat_agent/v3/persistence/readers.py)在每个 Store 最多保留两个空闲连接。并发或嵌套读另开快照，写连接继续独立提交。只读 URI 和 `query_only` 限制写入，禁止挂接其他库和改变连接配置。离开读事务即关闭遗留游标并结束快照，下一次访问重新检查授权和数据版本。取消、异常或关闭中的连接不回池。实际运行中连接数量还包括活跃的读取任务。

[并发和撤销用例](../tests/v3/test_reader_pool.py)覆盖同一连接跨线程复用、事务期间的撤销、游标过期、异常退出、日志截断和关闭。需要回退此项时可单独恢复每次连接、使用后立即关闭的行为，数据结构不变。

## 失效、迁移与回退

**更正和遗忘。** 在一笔事务内关闭事实、写失效记录、提升版本、登记清理工作。查询、上下文构建、提交、复用与开始发送先验版本，再核对来源。背景整理、图关系、向量与缓存随后分批清理。写入时重核版本，避免后台重建恢复旧材料。保留微信记录和原附件。独立提醒不随记忆删除，引用失效材料的计划等用户重新指定。

**迁移映射。** 以[当前数据库定义](../wechat_agent/storage/db.py)为输入。导入保存 `(source_table, source_key, scope, new_id, digest, outcome)`，可重复核对，线上服务不依赖该映射。

| 旧数据 | 交接方式 |
|---|---|
| `scopes / group_settings / member_grants / known_members` | 核对账号和会话归属后创建范围、成员、授权和人设绑定。缺授权依据的对象隔离 |
| `inbound_events / normalized_messages / group_messages / forward_media` | 统一来源键、时间与附件位置，按稳定 ID 对齐。回补标记为历史。缺少可信 ID 时保留待核对项，不按正文猜重 |
| `forgotten_sources / memory_items / derived_sources / group_quotes` | 先导入排除标记，再导入有依据的事实与收藏。旧模型轮次保留可查历史，派生索引从有效来源重建 |
| `reminders / reminder_requests`、群报设置 | 核对创建者、权限、时区、下次时间、已有请求与已发期次后建立计划。不能确定是否已发的期次暂停核查 |
| `inbox_tasks / outbound_commands / outbound_senders`、媒体回执 | 区分未开始、已确认与不明，保留在途证据。旧记录无充分提交证明时禁止当成待重发 |
| 旧玩法与 RSI 记录 | 保存历史和审计，不自动恢复后台任务，不注册默认能力 |

**切换记录。** 切换前备份主库与媒体清单，按会话核对有效条数、附件摘要、排除记录、任务版本、下次时间和回执分类。停旧领取和投递，设备持久缓存新事件。核对增量后提升所有权版本，由新服务独占写入。新旧协议隔离在切换入口。已提交但没有回执的任务先查证。

**回退记录。** 冻结新领取，回填切换后新增的事件、撤权、遗忘、取消、已确认与不明凭证。旧端无法表示的任务单列暂停，不能丢弃。确认只有一个有效发送者后恢复。恢复到较早备份时须先补齐最新撤权、遗忘和回执增量，缺少增量则保持隔离，禁止对外发送和自动学习。
