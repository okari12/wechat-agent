# 按版本检查群聊回复

在运行服务的主机上执行以下命令。默认读取最近 24 小时，分别输出启用的群，不输出群标识。排查单个会话时可改用 `--scope`，传入有权查看的完整会话标识。输出适合在本机查看。

```sh
.venv/bin/python scripts/compare_releases.py --enabled-groups --hours 24
.venv/bin/python scripts/compare_releases.py --enabled-groups --route automatic_link --hours 48
```

报表用独立只读连接打开已有数据目录，不会启动机器人或初始化数据库。可通过 `--data-dir` 指定快照目录。观察期为 1 到 720 小时，默认每个会话最多检查最新 5,000 条带轨迹编号的入站。筛选在取样之后执行。

## 先看数据是否足够

- `total` 是期间入站数，`tracked` 是写入了轨迹编号的数量。`scanned` 表示实际扫描的数量，`truncated` 表示窗口内仍有更早的记录未扫描。`observed` 和 `complete` 分别表示有入口记录、关键阶段完整的数量，都在筛选前统计。
- `first` 和 `latest` 是版本在窗口中的首末样本时间，按 Unix 秒保存。版本取入口记录，轨迹缺失时将业务回执归入 `unknown`。结果以读取时的已知回执为准，迟到回执可以修正后续报表。
- 可按 `version`、`adapter`、`kind`、`route`、`model` 和 `policy` 筛选。模型标识来自本次计费的模型集合，策略标识来自进程的对话、工具、冷却和视频配置默认值。群内临时开关、私有提示词正文和配置密钥均不进入策略标识。选择相似流量、时段和策略再比较。
- 样本不足 20 时比率和分位数显示为空。延迟采用最近秩，单位为毫秒。空值代表证据不足。

## 指标口径

| 指标 | 计算方法 |
|---|---|
| 整轮确认 | 正常应答主回合中所有必要命令都收到成功回执。主动接话单列。合并跟随消息、策略跳过和无法判定的记录不进入分母 |
| 排队与失败 | 运行中或仍有待发命令算未决。部分送达可以同时带有未决、失败或未确认命令，这几列不能相加。端到端耗时只取全部确认的回合 |
| 重试 | 同一个逻辑请求发出第二次尝试才计入模型重试。额外耗时包括退避和第二次起的请求。微信重复领取及最终确认另计 |
| 视频 | 分母取发生视频转发处理或已产生视频命令的回合，分子取至少一项视频确认的回合。包括合并转发，不包括仅供解读的抽帧。看不到视频地址的网页不在分母内 |
| 费用 | 金额按十亿分之一人民币元保存。已知、估算、未定价、未决及拒绝分别统计。每次确认的已知费用为当前筛选范围内主回合的已知总额除以正常确认数，含未成功回复的支出。没有已知定价时留空 |

## 发布回归

以下合成用例由全量 pytest 在发布前执行。仅复查核心路径时可在仓库根目录运行以下命令。

```sh
.venv/bin/python -m pytest -q tests/test_release_comparison.py tests/test_diagnostics.py tests/test_delivery.py tests/test_delivery_journal.py tests/test_turn_settlement.py tests/test_link_deadline.py tests/test_link_jobs.py tests/test_issue69_visitor_wall_card_fallback.py tests/test_voice_confirmation.py tests/test_sticker_delivery_lifecycle.py
```

用例覆盖重试上限、延迟回执、气泡只送达一部分、合并追问、超时降级、验证页、语音及表情。报表只反映这些路径的运行结果。误跳过和回复内容是否恰当仍需抽样复核。
