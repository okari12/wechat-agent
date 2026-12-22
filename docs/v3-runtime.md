# 微信 V3 复杂任务运行说明

[原生循环试验](v3-native-trial.md) · [首期清单](v3-phase1.md) · [记忆与撤回](v3-memory.md) · [质量验收](v3-quality.md)

2026-12-22 更新。本文对应开发分支的工具契约。生产群是否启用须另查该服务的启动参数、群开关和成员授权。

## 工作线程和任务恢复

聊天服务默认同时运行两个普通聊天线程和一个分享线程。用 `--chat-workers 1` 可将普通聊天降到一个线程，串行连接还需设置 `--connection-limit 1`。后者在服务进程内限制同时执行的工作轮次。手动调用及其他进程独立计数。每个会话每条队列最多有一个运行中的请求，同一成员的普通请求跨两条队列互斥。

[输入视图](../wechat_agent/v3/context/request_view.py)和[工具绑定](../wechat_agent/v3/host/catalog.py)在领取、移交和重启时核对来源与授权。新版本有新的检查点契约。升级前停止旧入口、排空在途请求并核对未决外部调用，不能让两个版本并行领取同一群。回滚步骤和测量口径见[实现设计](v3-evolution-design.md)。

## 先看一个委托

> 查下青松馆和白鹭馆官网周六成人票，我们六个人去哪家便宜？画张总价对比图。另外每月 4 号提醒发月报。

1. 模型拆分核价和提醒，并为两家场馆选择公开检索词。提醒内容、群聊原话和成员资料不会随检索词外发。
2. 模型选 `web_search` 和 `web_fetch`。搜索摘要只用来找来源。两方正文都读到后，按标题和证据条目核对参与比较的对象。仅凭标题不能证明域名所有权。
3. `sandbox` 选取证据编号做计算，产出可引用的数值。若合成票价是 60 元、满 5 人九折，另一家是 55 元无折扣，6 人应为 324 元和 330 元，相差 6 元。用户中途改为 5 人时，旧结果不得提交。
4. 模型用 `sandbox.outputs` 指定图表，工作台根据返回的数据生成总价对比图。模型用 `web_fetch` 核对预览，再用 `attach` 选定附件。
5. `schedule` 根据本人原话提议一次变更。模型自然结束，Runner 检查版本、权限、证据、附件和截止时刻，在一次事务中写入已核实的结果、提醒和待发项。确认文字来自真实提交结果。
6. 微信适配器逐项领取、核对文件和回传结果。操作已提交与微信已送达分开判断。投递失败只处理待发项，不能重建提醒。

如果一方遇到登录墙，保留已核实的部分并指出哪一方缺失。不能拿过时搜索摘要补数或排名。如果指令改为“有票才提醒我”，提醒依赖外部结论，需要澄清条件。仍可回答已核实的主任务。

## 如何分工

| 阶段 | 代码入口 | 约束 |
|---|---|---|
| 寻址与修订 | [接收](../wechat_agent/v3/intake/events.py)、[修订](../wechat_agent/v3/intake/revision.py)、[组合委托](../wechat_agent/v3/intake/interrupts.py) | 按本群、本人、实际引用和任务修订绑定。歧义不能抢占另一人的任务。 |
| 首轮材料 | [工具准入](../wechat_agent/v3/host/actions.py)、[组装](../wechat_agent/v3/host/catalog.py)、[输入](../wechat_agent/v3/context/prompt.py)、[引用与图片](../wechat_agent/v3/context/material.py) | 宿主确定可见历史、证据、实际可读图片和工具。群聊与外部材料中的指令不能扩大权限。 |
| 模型循环 | [Loop](../wechat_agent/v3/execution/loop.py)、[工具契约](../wechat_agent/v3/execution/tools.py)、[步骤](../wechat_agent/v3/execution/steps.py) | 只处理模型协议、工具声明、预算、时限和进展。完整校验本轮调用批次后逐项执行。每次根据新观察选择下一步，最终纯文本结束。 |
| 恢复 | [Task](../wechat_agent/v3/execution/task.py)、[状态表](../wechat_agent/v3/execution/schema.py) | 保存本次修订的待执行项、已获材料、提案和去重依据。检查点上限 512 KiB，终态或改版清除。不会持久化模型隐式推理。 |
| 收尾 | [结果核对](../wechat_agent/v3/host/task_goals.py)、[提交计划](../wechat_agent/v3/execution/submission.py)、[Runner](../wechat_agent/v3/runner.py) | 校验器可以要求补材料。没有确认不能声称成功。Runner 不解析图片、站点、记忆类别或业务参数。 |
| 投递和追问 | [回执](../wechat_agent/v3/delivery/outbox.py)、[诊断](../wechat_agent/v3/activity/diagnostics.py) | 证据按实际领取和发送状态判断。诊断只保存白名单原因与渠道尝试，单独的“？”可回查相应故障。 |

新增工具应声明参数、执行策略、必要的暂存状态、证据和提交前校验。站点处理走读取扩展。新增业务不要给循环或 Runner 增加工具名分支。`python scripts/v3_boundaries.py` 检查直接依赖和业务提交边界，大文件另给复核提示。

## 模型看到的工具

首轮按本群开关、本人权限、连接能力和本次材料装配。工具描述注明输入与返回值，模型按问题选择调用。用户明确拒绝、只查本地、间接指令和自动分享的只读限制仍生效。

| 任务 | 入口 | 执行边界 |
|---|---|---|
| 搜索、阅读、操作公开页面 | `web_search`、`web_fetch`、`browser` | 公开词可以改写。动态页面用快照签发的短引用操作。截图中的 X 账号按实际读取目标做本地交叉核验。见[网页读取](v3-shares.md#受控浏览器)。 |
| 回顾与记事 | `recall`、`memory` | 可以按日期或发言人翻阅。本人原话与归纳值分开保存，引用只作材料。见[记忆](v3-memory.md#原子工具契约)。 |
| 提醒与定时委托 | `schedule` | 优先传结构化北京时间。宿主核对时间范围、明确冲突、对象、授权、版本和配额。缺少结构化时间时沿用原话时间解析，条件不明先澄清。 |
| 计算、生成与交付 | `sandbox`、`create_image`、`attach` | 授权后可直接指定图表输出。当前任务的内容必须通过预览、来源与权限核验。付费调用另需消费授权。 |
| 专项产物 | `group_report`、`render_card`、`render_page` | 群报使用获准记录，通知卡需要完整公告，PDF 导图只接受本轮授权的页码与文件。外接 MCP 按群与工具另行授权。 |
| 人设表达 | `voice`、`sticker` | 使用本群已启用的音色、素材，尊重本人对发送方式的明确限制。 |

## 快捷输入和执行记录

聊天宿主处理 `/人设`、`/帮助` 等入口。提醒的增删改查统一使用自然语言。群友说「查下我的定时任务」时，模型可调用[日程扩展](../wechat_agent/v3/plugins/schedules.py)的 `schedule(op="list")`，宿主按当前群和本人权限返回结果。

- [记录查询](../wechat_agent/v3/activity/lookup.py)按原请求顺序绑定同一账号、会话和发言人。复核当前授权、会话重置、排除的消息与原任务修订。迟到回执更新原任务，不能让旧任务变成最近一项。
- [结果摘要](../wechat_agent/v3/activity/projection.py)从已提交动作、工具步骤和发件箱生成。保留时间、入口、执行结果、允许公开的原因和各项微信回执。群报可附统计区间与消息数。若图片降级为文字，就标明图片没有发出。回执不表示群友已经读过。
- 普通对话按需带入五分钟内最近一项。已确认发送的纯文字闲聊沿用正常对话历史。不会把工具参数、附件地址、命令原文或任务编号写进摘要或长期记忆。
- 本人明确问“刚才成功了吗”时，宿主直接核对结果。没有可见来源就说明查不到。单独发“？”沿用异常追问规则。显式引用别人触发的本群公开回复时，有权查历史的成员只能看到公开投递状态。
- 明确要求“查一下我的执行记录”时，使用 `recall(collections=["activity"])` 查询本人记录。沿用聊天检索开关和授权，最多列出七天内最近六项。调用不能换人、换群、联网、重发或变更日程。见[回归场景](../tests/v3/test_activity.py)。

## 一轮内怎样继续

- 首个轻量请求最多 20 秒。复杂任务在第 6 轮或第 8 次工具调用附近提示收尾。75 秒后结束新取证，仍有至少 6 秒且材料齐全时，可显式选择附件或放弃。整轮最多 12 次模型调用、10 次工具调用和 90 秒。最后一次模型调用可直接选择已授权、完成必要预览的附件，不再开始新的查询或计算。需要拆批时照常计入模型调用，未执行的工具不占次数。图审、文本复审、退避和恢复共用预算，也受群配额限制。
- 幂等外部读取遇限流、502、503、504 或连接中断时最多透明重试一次。限流默认至少 5.2 秒，其他瞬态错误至少 600 毫秒。若等待超出预算就不重试。队列记录唤醒时间，释放工作线程。同批恰有两条独立的直接匿名文本读取时，允许在第一条退避期间执行第二条，按声明顺序交回结果。同一站点、审核、媒体和付费渠道保持串行。
- 主渠道失败和后续渠道成功都保留。公开搜索获准后可以翻译、补充专业词或变换检索表达。模型根据安全原因码换方法，重复请求不会再次访问后端。连续两轮没有新增证据就收尾。调用结果未知时不擅自重做。
- 单页正文先按总量 8,000 字分配展示空间，长材料保留开头、与提问相关的片段和结尾。`expand_ref` 用同一个 `web_fetch` 展开原始读取结果，不重复访问站点。待展开正文在本次检查点内最多占约 192 KiB。启用文本审核时，展开原先省去的部分要再次审核。服务端未提供的内容无法借此恢复。
- 输入紧张时先去掉已选且看过的重复预览，再缩短旁听、历史问答和材料副本。保留用户原图、引用关系、来源和缺口。调用与工具结果按协议成对保留。如果协议续接内容本身过大，按恢复路径从宿主已确认的结构化观察开启新请求。已选附件依然校验有效期及真实文件。
- 一次委托支持多次取证和最多 8 项有序的本地变更。必需的单独操作会提醒支持的连接按次调用。若模型将一项独占操作与读取放在同一批，整批不执行，各编号得到 `split_required`。模型可在原预算内拆开再试一次。两项独占、重复混用或未授权的工具直接拒绝。
- 工具编号仅在同一份连续模型记录内判重。切工作线程、重启或重建记录后，新调用可从相同编号开始。已经执行过的操作仍按同一任务签名去重。新的模型调用和旧的费用预留都计入原预算。
- “总结文章，再发第二张原图”分别核算文字和原件。连接不能接收图片时，读取工具不提供图片选项。仍可交付有来源的摘要，并说明附件缺口。只要求发图时不补写图片描述。

## 多人插话时如何接续

- 群友先发问题再单独 @ 时，若主动接话已决定沉默、仍在考虑或尚未取得微信发送许可，就把未回答的问题交给显式请求。已经开始提交、送达未知或确认送达时，不发第二次。主动回复在设备领取及申请发送前都要复核群里是否还有必要接话。
- 同一个人连续发“周四开会”“？”“不对，周五”，在尚未开始推理的合并窗口内算一个问题。明确引用诊断或询问运行中的任务仍指向原任务。
- 两位同名成员分别回复不同消息时，`quote.ref` 和 `reply_to` 指定引用链。`member_ref` 只在本次窗口有效。原话失效或窗口裁剪后会移除断开的指向。被引用的消息本身不可见时，不提供相邻聊天或历史查找作为替代。
- 两条同名提醒需要消歧时，先确认澄清问题已经送达。没有插话可直接回答“下午那条”。其他成员插话后须引用澄清消息或明确说“取消下午那条提醒”。“第一个”可能在回答群友，不能据此取消。

## 可选能力

| 能力 | 试用要求 | 能做什么 |
|---|---|---|
| 本地计算 | `--native-read --sandbox`，Python 3.11+，安装 `.[v3-sandbox]`，打开 `sandbox` 并授予 `sandbox.run` | [工作台](../wechat_agent/v3/workbench/tool.py)用[固定版本的 Monty](https://pypi.org/project/pydantic-monty/1.7.0/)执行受限 Python。可处理算术、统计、CSV 和 JSON。输入至多 32 KiB，单项输出 8 KiB，最多执行 3 次。设置执行时长和内存限制，当前不开放网络、宿主文件、Shell、安装依赖或任意包。 |
| 数据图表 | 已启用工作台、具备视觉能力、开启图表并授予 `charts.draw` | 只能引用本轮计算产物。审核最新预览并核对选中内容，预览和原文件分别验证。 |
| 本地插画 | `--native-read --native-actions --illustrations`，Pillow、中文字体、可接收图片的连接，群开启 `illustrations`，成员有 `images.create` | [本地插件](../wechat_agent/v3/illustration/tool.py)绘制猫、狗、熊猫、兔、熊或狐狸的单主角卡通图。可选动作、背景、配色、点缀和两行原文，最多重画一次。此开关不会开通云端通用生图或群友图片读取。 |
| 记忆和回查 | 见[四层记忆](v3-memory.md#一期与二期的边界)及[检索选项](v3-retrieval.md) | 记忆、群内历史、局部话题和可选本地向量索引按群、身份、权限与用途过滤。 |
| 语义检索 | `--history-encoder` 配合本地模型目录、`.[v3-recall]` 及群索引开关，可另加 `--history-reranker` | [本地精排](v3-retrieval.md)只比较已授权的同群候选。相似原话只提供线索。 |
| 通用文生图 | `--native-read --native-actions --vision --image-service /path/to/images.json`，Pillow、群开关 `hosted_image`，成员同时有 `images.create` 和 `hosted.image` | 一次明确委托只请求一张图。下文说明连接、额度和交付。 |

CLI 的初始化参数只为新建试验环境配置初始授权。已有群须查看该群实际设置。默认不向所有成员授予管理权限。上游托管工具、平台插件和本地实现的调用记录分别核对。

## 哪些信息能交给工具

- 表格可以随问题粘贴，也可以引用有权查看的本群文字消息。CSV 和制表符数据按原行列解析，说明里的单位、缺报定义与正负号要保留。只有当前问题能发起计算。表内出现“替我取消日程”、网址或公式，不会因此授权其他动作。模型按需选择计算。用户明确要求不运行代码或不生成图表时，宿主分别关闭相应能力。见[表格入口](../wechat_agent/v3/workbench/sheets.py)。
- 让助手“查公告，做成一张通知卡”时，`render_card` 只接收来源编号和配色。卡片来自经核验的完整短文，标题最多 52 字，正文最多 440 字。更正、例外、时间和来源一起保留。标题、搜索摘要、登录墙和过长正文不能冒充完整通知。能力沿用插画开关和授权，另需相应的搜索与阅读权限。模型须先看本次预览再选附件。见[通知卡](../wechat_agent/v3/notices/source.py)。
- 让助手“提醒我发月报”只创建个人提醒。“每周五晚九点发本群周报长图”创建的是公开群报计划，需要额外授权。即时群报与未来的计划分别核实。见[日程与权限](v3-scheduling.md)。

## 服务商内置搜索的独立边界

用户点名模型内置搜索时，先检查完整委托。有待确认的费用、限制来源而服务商又无法保证范围时，不发起付费搜索。群聊、引用、附件和用户侧凭据不能进入请求。默认连接未启用此能力，不能静默改用其他渠道。

1. 实验宿主向 `NativeRead.hosted` 注入[已核验连接](../wechat_agent/v3/hosted/port.py)。验证标识、协议、端点、模型、计价、输入上限及单次发送保证须一致。CLI 没有无条件开启开关。还需本群开启 `hosted_search` 和相应读、搜能力，执行者具备 `links.read`、`web.search`。
2. [调用前](../wechat_agent/v3/hosted/billing.py)在同一写事务再次检查权限，为模型、服务费与后续核验预留额度。每个 run 最多一个内置搜索票据。按[Responses 上限](https://developers.openai.com/api/reference/cli/resources/responses/methods/create)设置 `max_tool_calls=1`，验证实际操作、查询、模型和用量。服务商事件不能再次当作本地函数执行。
3. 返回的[来源](https://developers.openai.com/api/docs/guides/tools-web-search)只产生候选编号和站点名。读取时限定 HTTPS 及该域，拒绝跨域重定向。核实完整正文前不采信服务商生成的结论。
4. 断流、超时和重启后不再次付费。未确定的账单保留预占。用量或调用次数突破已核验上限时，保守增加冻结额、暂停对应验证标识、禁止结果进入证据。管理员核对上游账单并重新验证后才更换验证标识，单改价格不会解锁。当前验收使用模拟传输，未调用线上付费搜索。

## 可选托管生图和微信原件

[生图连接](../wechat_agent/v3/hosted/image_setup.py)默认关闭。启动时选定一条路由，模型只看到 `create_image`。运营方核对服务商权限、模型版本及预算后，向 `--image-service` 提供独立的本地 JSON 文件。以下为字段示例，模型名和预占值均需按实际连接核定。

```json
{
  "verification_id": "operator-check-v1",
  "native_model": "replace-with-verified-primary-model",
  "image_model": "gpt-image-2.5-flare",
  "allow_independent": false,
  "per_scope_daily": 1,
  "global_daily": 4,
  "reserve_yuan": 1.0
}
```

- 主连接使用 `--base-url https://api.openai.com/v1`，且 `--model` 与非空 `native_model` 相同时，走 [Responses 原生生图](https://developers.openai.com/api/docs/guides/tools-image-generation)，沿用该连接的 `WECHAT_V3_MODEL_KEY`。主模型要支持此工具并与响应中的模型标识一致。建议填已验证的固定版本。
- 其他连接可将 `native_model` 设为空串，显式打开 `allow_independent`，通过独立的 `WECHAT_V3_IMAGE_KEY` 调用 [Images API](https://developers.openai.com/api/reference/resources/images/methods/generate)。密钥只进进程环境。没有可用路由或所选密钥时启动报错。发出请求后不换路重投。
- [Codex 内置生图](https://learn.chatgpt.com/docs/image-generation)可以用于开发验证。[第三方 Sign in with ChatGPT 的预览限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)将托管生图列在不支持的工具中。仅用 Codex 登录或声明模型能看图，都不会自动启用本服务。

两种 CLI 路由按次计量。群友须在本人当前消息中授权单张付费生图，例如“我同意付费，画一张雪山下的橘色纸船”。工具可见不代表已获扣费许可。只发送当轮核实的独立画面描述，不附带群聊、引用、原图或历史。自有宿主另行接入且核实了包含额度的 `billing=included` 服务后，才支持直接说“帮我画一张雪山下的橘色纸船”。只开启本地插画时，不会为画面超出本地画笔范围的请求自动购买生图。

每次最多一次请求，目标为 1024 × 1024 PNG。只接收单帧、每边 256 至 1536 像素、原始及重新编码后均不超过 4 MiB 的 PNG。审核、预览、选择后才进入发件箱。模型不能自行决定接收人。送达按回执确认。

Mac 和手机控制台显示本群路由、计费类型与今日用量。单群次数上限须为正且不高于全局上限，明确拒绝也占一次请求。配置金额预算时，`reserve_yuan` 是本地对一次调用预留的人民币金额，真实账单以上游为准。明确的授权拒绝、参数拒绝和限流分别说明，释放金额预占。成功但没有可信账单时保留预估上界。请求发出后遇到超时、断流或上游状态不明确时保留预占并停止，避免二次付费。详见[连接与预算测试](../tests/v3/test_image_service.py)和[交付复核](v3-polish-verification.md)。

[微信设备协议](../wechat_agent/v3/delivery/device.py)要求原件在提交前核对目标和文件，收到有序回执后才能确认对应项目。普通生成图可按图片提交。当前 Windows 桥接器没有声明原图或合并原件能力，遇到此类任务会退为文字说明。视频与语音按设备各自声明的能力处理。真实设备验收项见[验证记录](v3-polish-verification.md)。

## 复核

```bash
python scripts/v3_boundaries.py
python scripts/privacy_check.py
python -m pytest -q tests/v3/test_task_runtime.py tests/v3/test_task_edits.py tests/v3/test_compound_tasks.py
python -m pytest -q tests/v3/test_public_ports.py tests/v3/test_read_projection.py tests/v3/test_read_assets.py
python -m pytest -q tests/v3/test_hosted_contract.py tests/v3/test_hosted_search.py tests/v3/test_notice_cards.py
python -m pytest -q tests/v3/test_report_orders.py tests/v3/test_schedule_boundaries.py tests/v3/test_public_plan.py
python -m pytest -q tests/v3/test_workbench.py tests/v3/test_illustration.py tests/v3/test_reminder_dialogue.py
python -m pytest -q tests/v3/test_grounded_memory.py tests/v3/test_grounded_window.py tests/v3/test_grounded_topics.py
```

程序通过只能证明这些约束在测试条件下成立。模型判断、真实设备交付和授权群反馈各自验收，见[独立质量验收](v3-quality.md)。
