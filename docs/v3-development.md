# 微信 Agent V3 首期开发说明

[概要设计](v3-design.md) · [详细设计](v3-detail.md) · [验收场景](v3-acceptance.md) · [测试方案](v3-testing.md)

2026-12-18。本次交付覆盖隔离环境的三条流程。V3 使用独立入口、数据库、设备日志和消息协议。现有 V2 服务、微信登录和部署配置保持原状。

## 能验证的结果

| 用户输入 | V3 的处理 | 关键用例 |
|---|---|---|
| “总结上周，最后列待办” → “做成长图” → “换个风格” | 以北京时间自然周统计。按日期、小时取材。只接受能回查的来源编号，原话、作者、时间取自记录。文字与两种长图共用已保存的报告 | [报告](../tests/v3/test_snapshot.py)、[渲染](../tests/v3/test_layout.py)、[追问](../tests/v3/test_followup.py) |
| “每周五晚上九点发本群周报长图” | 保存每周五 21 点的规则，按计划时刻取本周材料。21 点 10 分恢复时不纳入 21 点及以后的发言。分析成功后即保存检查点 | [定时流程](../tests/v3/test_flows.py)、[中断恢复](../tests/v3/test_process.py) |
| “每个月4号提醒发月报” → “改五号吧” → “下个月跳一次” | 未指定时间采用北京时间 09:00。固定时钟下依次得到 2027-01-04、01-05、02-05。到点的固定通知不调用模型。支持查看、暂停、恢复和取消 | [控制面竞争](../tests/v3/test_control.py)、[重复领取](../tests/v3/test_recovery.py)、[设备](../tests/v3/test_device.py) |

群报还支持今天、昨天、本周、滚动七天和最近 1 至 1000 条。明确引用可用原请求键或已确认的发件项编号。没有明确引用时，查同账号、同群、同一发起人最近 30 分钟内的报告。最新报告未确认时先请用户指定范围。换样式仍需理解用户意图，统计、引语和分析结果保持不变。

## 在仓库根目录重跑

使用 Python 3.10 及以上和项目开发依赖。生成图片需要 Pillow 和一款 [渲染器识别的中文字体](../wechat_agent/v3/render.py)。Linux 可使用 Noto Sans CJK。仅运行文字版可省略图片依赖。

```bash
python -m pip install -e '.[dev]' 'Pillow>=10'
python -m pytest -q tests/v3
python -m evals.v3.replay
python -m evals.v3.replay --png ./weekly-example.png
python -m evals.v3.profile --runs 30
python scripts/privacy_check.py
```

`replay` 使用临时库、虚构消息、固定模型响应和模拟回执。导出时目标文件必须尚不存在。`profile` 另建临时库，对相同的 4200 条长消息做热读测量。两条命令都不访问微信或模型服务。缺字体、渲染失败或文件校验不通过时，消息流程发文字说明及相同统计。显式要求导出 PNG 的命令会报告缺失依赖。

### 本机实测

| 项目 | V2 对照 `c0af6fb` | V3 |
|---|---:|---:|
| 七天均匀发言，统计条数 / 人数 | 4200 / 12 | 4200 / 12 |
| 最后一天有 4190 条，非空日期覆盖 | 2 / 6 | 6 / 6 |
| 两组样本各自选中条数 | 240 | 100 |
| 每条 2048 字，取材中位数 | 211.15 ms | 3.11 ms |
| 同组取材 P95 | 219.99 ms | 3.19 ms |
| 取材阶段 Python 分配峰值 | 0.203 MiB | 0.129 MiB |

取材对照只计入库后的统计和选材。V3 在入站时算好分类与字数，使用覆盖索引读取元数据，再读取入选正文。两版候选数不同。`tracemalloc` 不计 SQLite 原生分配，时间不含建库、写入、真实模型、图片渲染和微信。日期覆盖只证明模型能看到相应日期的材料。

### 真实模型评测

[语义评测](../evals/v3/semantic.py)检查创建、改期、跳过、取消、周五群报、上周待办、否定和转述。它通过操作结果评分，模型没响应也会判失败。评测只写临时库，输出各项结果、调用次数和模型返回的用量，外发内容仅为虚构测试材料。真实调用可能计费，默认测试和回放不运行该命令。

```bash
python -m evals.v3.semantic --live --model "$MODEL" --base-url "$MODEL_BASE_URL"
```

使用 Chat Completions 时，通过进程环境 `WECHAT_V3_MODEL_KEY` 提供所选服务的密钥。使用 Codex Responses 时，改用 `--codex-auth` 指定已配置的认证文件。两条路径使用同一个决策内核。2026-12-18 使用开发环境中可用的 `gpt-6.3-astra` 验证，开启完成标志检查后，本轮 8 项通过，9 次调用，模型报告输入 4532、输出 250 个 token。另一次[桌面演练](v3-windows.md)通过 9 项检查，3 次调用，输入 1833、输出 399 个 token。评测只覆盖这批合成输入，事实准确性还需要按场景人工复核。

V3 只执行明确完成的模型响应。Chat Completions 需要 `finish_reason=stop`，Codex Responses 需要 `response.completed`。流中断、截断、模型拒绝或缺少结束标记都不能落地写操作。轨迹记录有界错误类别，不保存供应商错误正文。

## 本机服务与模拟设备

```bash
export WECHAT_V3_ADAPTER_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
python -m wechat_agent.v3 --data ./data/v3-rehearsal \
  --account sample --kind group --peer workshop --member alice --device desk \
  --model "$MODEL" --base-url "$MODEL_BASE_URL"
```

命令使用专用目录，只在 `127.0.0.1` 监听。启动时以 JSON 打印本机地址，默认由系统分配端口。输入由调用方提供。第一次启动给示例成员授予循环提醒、本群历史读取和定时群报权限。重启沿用现有授权，停用的会话不会自动开启。不要让演练服务指向实际微信或复用生产数据目录。

[设备端口](../wechat_agent/v3/device.py)接受绑定到上述端点的 `httpx.Client`，`base_url` 为启动地址加 `/v3/`，使用 `Authorization: Bearer` 加同一适配器令牌，关闭环境代理。`Device` 自动附带 `X-V3-Binding`，校验账号、会话类型、目标和设备的一致性。服务端从启动参数绑定目标。首次使用需登记设备实例并定期续约。调用 `Device.heartbeat` 后客户端会携带 `X-V3-Lease`。Windows 端只连本机回环或经证书验证的 HTTPS。参见 [Windows 接入与设备状态](v3-windows.md)。

| POST 路径 | 请求内容 | 结果 |
|---|---|---|
| `/v3/heartbeat` | 协议、实例、读取状态、窗口状态与计数 | 返回实例租约，有效期 30 秒。已失效的实例不能领取或开始发送 |
| `/v3/events` | `Message` 字段，时间为 UTC 毫秒 | 同键同内容返回原运行编号。普通群消息只存档，明确提问才进入处理队列 |
| `/v3/history` | `events` 数组，最多 128 条 | 只补录历史，整批校验，不启动请求 |
| `/v3/runs/status`、`/v3/runs/cancel` | `actor` 和 `run` | 查询本人运行轨迹、取消未提交工作或拦截未发送的手动报告 |
| `/v3/runs/amend` | 原 `run`、预期 `revision` 和新 `event` | 同一作者更正进行中的请求。原令牌失效，截止时间和累计模型调用次数延续 |
| `/v3/outbox/claim` | 布尔值 `ready` | 设备不能发送时不计领取。图片以 Base64 和摘要传输，不暴露本机路径 |
| `/v3/outbox/begin` | `attempt` | 重新核对租约、版本和权限，签发一次性提交许可 |
| `/v3/outbox/receipt` | `attempt` 与 `result` | 记录 `confirmed`、`before_submit`、`failed` 或 `uncertain`。已开始后无确认证据时禁止自动重发 |

真实 HTTP 示例见[设备集成测试](../tests/v3/test_device.py)和[服务进程测试](../tests/v3/test_cli.py)。`Device.stage` 在推进微信读取位置前保存事件。`upload` 只清除已确认入库的临时副本，冲突项单独保留。`poll` 先补回执再领取，Windows 平台回调拿到平台证据后返回 `Confirmation`，确认提交到服务端后才能关联后续引用。Windows 宿主机的 97 条聚焦测试已通过，包含真实 Win32 互斥检查。窗口、微信数据和发送回执均使用替身。

## 代码入口与边界

- [应用入口](../wechat_agent/v3/app.py)组合服务。[运行时](../wechat_agent/v3/runtime.py)负责去重、领取、修订和停止，[存储](../wechat_agent/v3/storage.py)维护隔离、权限版本和轨迹。投递与执行分别最多三次，计数跨重启保留。
- [决策内核](../wechat_agent/v3/agent.py)只处理受限 JSON 和按需展开的 [Skill](../wechat_agent/v3/skills.py)。授权和写入由程序检查。[上下文 Hook](../wechat_agent/v3/hooks.py)只选择已授权的提示。单项最多等 50 ms，合计最多 100 ms。仅注册受信的本地代码。
- [群报](../wechat_agent/v3/reporting.py)把时间窗、入库位置和授权版本绑定到一次任务。话题有可追溯编号，无法据此自动判定语义正确。模型分析异常时保留统计。启动清理只处理本服务生成、超过 30 天且没有待投或待查引用的缓存。
- [日程](../wechat_agent/v3/jobs.py)支持每天、每周、每月及每月最后一天。短月没有指定日期时跳过。管理入口 `Application.preview` 和 `manage` 与聊天共用规则和版本检查。管理入口只供可信宿主调用。完整控制台尚未接入。
- [发送](../wechat_agent/v3/delivery.py)和[设备日志](../wechat_agent/v3/device.py)分别记录服务端许可与设备端尝试。两侧分别使用 `v3.sqlite3` 和 `v3-device.sqlite3`。生成结果与微信确认分开统计。

## 切换前的缺口

还需用隔离测试会话验证 Windows 原生适配器、双端凭据、真实回执、媒体和模型表现。其余日常能力、Mac 与手机控制台、历史迁移、回退演练按[验收清单](v3-acceptance.md)逐项推进。演练阶段停止前台进程即可停止处理，保留专用目录用于恢复测试。V2 不读取这些文件。
