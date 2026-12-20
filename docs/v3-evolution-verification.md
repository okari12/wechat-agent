# V3 群聊体验与复杂任务验证记录

2026-12-20 · `feat/v3-agent-foundation` 本地工作树 · [设计与回退步骤](v3-evolution-design.md) · [修复前复现](v3-evolution-audit.md)

以下为 A–F 首轮记录。后续真实模型验收、日程补答、本地精排和生图交付证据见[跟进复核](v3-polish-verification.md)。

**本轮完成了本地实现。真实测试群准入仍为 `blocked`。** 验证使用合成消息、临时 SQLite、固定模型回复、模拟服务和模拟微信设备。没有向真实群发送消息，也没有调用付费生图或修改线上配置。

候选基于 `cb0b3fd` 的本地变更，评测器源码指纹前 12 位为 `eee404b38be1`。Python 3.11.16。复核时需同时核对指纹与执行配置。

## 从群友的请求看结果

| 场景 | 可以核实的行为 | 验证入口 |
|---|---|---|
| 明早九点叫醒我 | 缺时间或事项会追问。调用日程工具并成功提交后才确认。模型只口头答应，最终保留零条日程。跨年、闰日重启沿用收到请求的时间 | [委托和恢复](../tests/v3/test_delegated_reminders.py) · [动作义务](../tests/v3/test_action_obligations.py) |
| 以后叫我小蓝、明早叫我喝水、别叫我喝水了 | 称呼与动作分开判断。撤回须对应同群同人尚未提交的唯一请求，带事项时还须匹配原事项。明确撤回会停止整个在途请求。已提交日程需要单独取消 | [称呼、事项与撤回](../tests/v3/test_address_or_action.py) |
| 一个群查资料，另一个群聊天 | 默认两个聊天工作线程、一个分享工作线程。同一群在每个队列最多运行一个请求，同一人跨队列互斥。每第 4 次领取优先选最早就绪的合格请求 | [调度](../tests/v3/test_dispatch.py) · [队列移交](../tests/v3/test_dispatch_handoff.py) |
| 文字或语音要求公开查阅 | 本人的直接语音转写复用同一套原生工具。群内旁听、引用材料和转述不能授权写入。润色公告中的命令不执行，禁止外发不触发检索 | [语音](../tests/v3/test_voice_native.py) · [委托边界](../tests/v3/test_intent_scope.py) · [来源恢复](../tests/v3/test_request_view.py) |
| 查票价，另外每月 4 号提醒我发月报 | 两项可交换顺序。简单单对象查价核对公开材料中的对象、金额和币种，失败时不报猜测价格。独立提醒可单独成功。条件未核实就不设置提醒 | [任务目标](../tests/v3/test_task_goals.py) · [结果核实](../tests/v3/test_read_receipts.py) |
| 怎么没发图、刚才成功了吗 | 区分生成、选择、入队、设备确认。提醒已提交而确认消息失败时能分别解释。公开引用只暴露被引用发件项的可见投递状态 | [结果查询](../tests/v3/test_goal_projection_commit.py) · [投递查询](../tests/v3/test_goal_projection_delivery.py) |
| 按我上次的口味推荐、上次讨论定了吗 | 先限定主体、当前群和用途，再核对本人确认、提议、后续更正与遗忘。召回的近似片段只能作线索 | [记忆用途](../tests/v3/test_memory_purpose.py) · [更正与提议](../tests/v3/test_retrieval_quality.py) |
| 换模型、加载日程说明、付费生图 | 校验连接能力及版本，日程材料按需展开。付费接口需独立启用并授权，结果未知时不重发。即使模型称已送达或免费，确认信息仍由宿主依据回执生成 | [能力契约](../tests/v3/test_provider_capabilities.py) · [日程材料](../tests/v3/test_plugin_material_guides.py) · [生图](../tests/v3/test_hosted_image.py) |

## 证据和限制

- **整仓回归**通过 4,035 项，跳过 3 项。当前 macOS 环境无法执行 Windows TLS 加载、工作线程控制管道和 Win32 内核互斥锁测试。模块依赖、改动文件 Ruff、Git 空白差异和仓库隐私检查通过。离线 Wheel 包含 6 份日程说明，安装内容可导入新增模块及启动命令。
- **固定脚本**覆盖 [16 组、31 个场景](v3-quality.md)。开启本地插画后，机器检查无失败，E12、E13 通过，29 项待独立文字或视觉评审。关闭插画后，E15-meme 命中缺图检查。两个配置分别生成并复核，均未达到试点门槛。另行查看了日报、条形图和梗图样张，未发现中文缺字、截断或明显重叠。该次人工抽查不计入独立评审。
- **记忆检索**使用 [1,848 条合成消息](v3-retrieval.md)。混合检索精确词命中 24/24，换说法命中 15/24，与既有基线持平。48 次跨群和撤回检查均无越界。24 个没有对应结论的问题中 3 个仍返回候选。这个数字度量召回，不能当作回答准确率。
- **口语改写独立题集**新增 48 个正例和 48 个缺少对应结论的问题。混合检索找回 20 条目标原话。38 个缺结论问题仍会返回片段，全部标为只命中部分词或语义近似。展开及重新查询时保留各自的证据强度。详见[指标口径](v3-retrieval.md)。
- **价格核对**覆盖单一对象的明确金额和部分免票表达。摘要会标注来源。金额相符不足以证明当前有效、票种正确或来源权威。多来源计算由[比较模块](../wechat_agent/v3/comparison.py)单独核验。
- **投递和费用**只验证了[模拟设备回执](../tests/v3/test_delivery_evidence.py)和模拟计费。Windows 桥接器尚未声明原图或合并原件能力，会退为文字。托管生图只提供受限接口与校验器，默认关闭。`--connection-limit` 只在一个服务进程内控制工作轮次，连接等待与排队时间可能重叠。

## 并发对照

在临时 SQLite 中一次性给 8 个模拟群各提交 6 个独立问题。每次模型调用固定等待约 25 毫秒。用同一进程中的 1 个或 2 个 Application 实例运行工作线程，后者使用独立数据库连接。以下是单次本地观测。

| 配置 | 模型并发峰值 | 首次排队 P50 | 首次排队 P95 | 重复业务提交 |
|---|---:|---:|---:|---:|
| 单实例，限制一个名额 | 1 | 740 ms | 1,535 ms | 0 |
| 单实例，默认线程数 | 2 | 433 ms | 835 ms | 0 |
| 双实例，各自使用默认线程数 | 4 | 208 ms | 405 ms | 0 |

每组 48 个请求都提交了 48 份答复，每个请求只调用一次模型，每个群内的普通请求未出现重叠。测试未包含外部模型的排队、限流或设备发送延迟。

## 本地复核方法

在项目根目录、装好测试依赖和 Chrome 的环境中运行。评测目录须使用新路径。固定脚本未满足试点条件时，评测和复核命令都返回退出码 1。查看报告中的 `failures`、`pending` 和 `test_group_quality` 分别定位机器检查和独立评审的缺口。

```bash
CONSOLE_BROWSER=chrome python -m pytest -q tests -rs
python scripts/v3_boundaries.py
python scripts/privacy_check.py
out=$(mktemp -d)
python -m evals.v3.golden --native-read --native-actions --illustrations --output "$out/art"
python -m evals.v3.golden --verify --output "$out/art"
python -m evals.v3.golden --native-read --native-actions --output "$out/no-art"
python -m evals.v3.golden --verify --output "$out/no-art"
```

上线前还需要同一份候选构建的独立文字与视觉评审、经授权的真实群反馈和 V2 对照。Windows 端需在隔离测试会话中核实实际文件、目标、顺序、回执、合并形态和异常恢复。升级前排空老工作线程。缺少当前来源绑定的旧检查点会停止，禁止清空检查点重做已发出的外部调用。
