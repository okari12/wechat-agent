# V3 迁移与回退演练

[开发进度](v3-development.md) · [存储约束](v3-storage.md) · [验收 O02](v3-acceptance.md)

这里的命令只创建隔离副本。所有输出目录必须尚不存在，父目录须可写。输入、输出、绑定文件和封存摘要均留在受限的本地目录。数据库和图片未加密。不要把真实记录放进仓库。

## 可以直接重跑的场景

```sh
python -m pytest -q tests/v3/test_handoff*.py tests/v3/test_backup.py
```

所有数据来自临时目录。测试调用旧版真实调度器推进提醒，用新版应用接收新消息、撤权、遗忘、取消和模拟设备回执。没有启动微信进程或调用在线模型。

| 场景 | 核查结果 | 用例 |
|---|---|---|
| 两个账号、同名成员、相同正文、跨群引用、同一消息多个内部编号 | 绑定不明时拒绝。按稳定标识对齐，任一别名被遗忘都先排除 | [历史与权限](../tests/v3/test_handoff.py) |
| 转发第 1 张缺失、第 2 张与普通消息相同 | 保留顺序，同范围只保存一份，原件不变。越界路径、链接和坏图不导入 | [图片](../tests/v3/test_handoff_media.py) |
| 旧版六条周期任务已推进到下一期 | 上期确认 1 条、未开始 2 条、不明 3 条。副本仅保留 1 条可继续的下期计划，无新增发送 | [日程与投递](../tests/v3/test_handoff_jobs.py) |
| 新消息重复到达、改动权限及记忆，未知回执晚到 | 按原始尝试核对，新增消息只回填一次。旧端不能表示的任务单列，所有发送保持停止 | [回退](../tests/v3/test_handoff_return.py) |
| 两条同秒消息、后补服务端编号、上传响应丢失、再次引用 | 重启后新消息各入库一次，按受控设备日志还原旧端去重键和引用。编号不全或别名冲突时停止 | [设备核对](../tests/v3/test_handoff_device.py) |
| 实例接管、发送后断线、回执响应丢失或无微信证据 | 同一提醒触发模拟窗口一次。过期租约禁止新领取，迟到确认只记一次，无法确认时单列 | [回执核对](../tests/v3/test_handoff_receipts.py) |
| 换错封存摘要或目标已存在 | 停止发布，保留原目录 | [命令](../tests/v3/test_handoff_cli.py) |

## 正向核对

`$OLD` 指向通过 SQLite 一致备份得到的 V2 数据库文件。工具以只读事务读取，避免运行旧版初始化和表升级。`$BINDINGS` 是 UTF-8 JSON 文件。最小配置只需 `scopes`。以下内容均为示例。

```json
{
  "scopes": [
    {"account": "account", "kind": "group", "peer": "a",
     "quotes": [{"number": 1, "source": "b"}]}
  ],
  "personas": {"demo": {"name": "示例角色", "style": "简短", "voice": ""}}
}
```

- `account`、`kind` 和 `peer` 分别为账号、`group` 或 `dm`、稳定会话标识。显示名不用作身份依据。不同来源账号冲突或没有可验证账号时拒绝。
- `quotes` 可省略。旧收藏没有可靠引用键，只有经核对的收藏编号和原事件 ID 才尝试绑定。还会校验作者、可见性和原文。
- `personas` 可省略。用旧角色名查找可信模板。群聊内容、旧轮次和画像不写入角色配置。
- 如需图片，给对应会话加 `media_root`，指定该会话独占的暂存目录绝对路径。只读取该目录内的有效图片，绝对路径需落在其中。转发最多 24 张，单张最多 8 MiB，合计最多 24 MiB。缺位、越界和无法识别的材料单独标记。不会自动启用媒体权限和索引。

```sh
python -m wechat_agent.v3.handoff prepare "$OLD" "$COPY" --bindings "$BINDINGS"
python -m wechat_agent.v3.backup verify "$COPY" --seal "$SEAL"
```

`$SEAL` 来自上一步回执的 `seal`，须独立保存。`held` 统计待核对的来源行，一条消息可能关联多行。`confirmed`、`not_started`、`uncertain`、`closed` 按旧发件项分别统计。未提交的旧项保持待处理。`missing` 统计清单中引用却不存在的文件。`backup.inspect` 可按范围查看 `migration_sources` 和 `migration_dispatch`。原始记录保留在旧库，映射保存主键、摘要、去向和状态。

## 反向核对

`$FROZEN` 是停止写入后封存的 V3 演练快照，必须带有同一批迁移来源。只验证往返时可以直接使用 `$COPY` 和它的摘要。涉及切换后的变更时必须使用最新快照及独立保管的摘要。较早的有效摘要无法证明其后没有发生过撤权和遗忘。

```sh
python -m wechat_agent.v3.handoff reconcile "$OLD" "$FROZEN" "$RETURN" --expected "$FROZEN_SEAL"
python -m wechat_agent.v3.handoff verify-return "$RETURN" --expected "$RETURN_SEAL"
```

`$RETURN_SEAL` 为 `reconcile` 返回的摘要。通过 `handoff.rollback.inspect` 只读核对旧版表、`handoff_jobs`、`handoff_work`、`handoff_deliveries`、`handoff_attempts`、`handoff_receipts` 和 `handoff_images`。`handoff_parent` 保存原始快照摘要，回退副本需与该快照及原始附件一起保留。旧端缺少的原始微信服务端编号不会从摘要反推。`handoff_events` 保存 V3 稳定键和回填事件编号的对应关系。

回退副本禁用所有会话和自动发布。已执行的一次性计划标为已触发，取消保留，普通未来计划暂停。事件订阅、条件、间隔或群报等无法直接转成旧提醒的任务保留在核对表及原快照中。双方新增的排除记录合并，权限取仍有效的部分。没有确认凭证的 V3 成功记录会中止演练。旧命令只有在尝试、内容和归属都未变时才接纳迟到确认。

## 核对切换期间的入站编号

普通 `reconcile` 命令不访问设备。输出的 `new_events` 是回填条数，`native_events` 只统计有设备证据的新事件。无证据的记录使用内部编号，可用于核对内容，不能用于恢复接收。需还原原始微信编号时，在隔离环境按如下步骤操作。仅处理已授权且已暂停写入的设备和副本。

1. 用 `handoff.device_log.requested(frozen, scope, expected=seal)` 取出该会话新增的稳定键。对每个绑定的范围分别操作。
2. 在设备停止上传和发送、完成待查回执核对后，调用 `handoff.device_log.capture(device, chat, keys)`。`device` 指向该会话原先的 V3 设备日志，`chat` 是同一账号的只读接口。先后核对账号、日志版本、游标、同序号消息和本地与服务端编号。默认最多查最近 2048 条，最大 8192 条。结果仅在内存中传递，不保留消息正文。
3. 合并各会话结果，将其传给 `handoff.rollback.reconcile(old, frozen, target, expected=seal, origins=records)`。在封存快照内复核范围、作者、时间、来源键和完整性，按旧版适配器使用的会话、创建时间原值和本地编号生成事件 ID。任意缺号、冲突或不一致都会取消此次输出。原始数据不变。

## 核对切换期间的发送

在每个绑定过的设备上调用 `handoff.device_receipts.audit(frozen, device, chat, expected=seal)`。同一设备的已开始尝试要和设备日志、回执逐项一致。已确认项还需有本群、本人、相同微信编号的唯一源消息，文字逐字核对，附件核对封存文件摘要和微信消息类型。语音有时长时另按实际录音容差核对。设备上显示的图片或视频类型无法证明接收方拿到相同字节。

返回该设备的确认数、未确认数和快照摘要。按每个账号、会话和设备汇总，确认总数须与快照对应。没有足够原始证据、设备停用后未完成回执、发送日志不符均不能作为放行依据。该核对只读，不会补发、修改回执或变更日程。

## 切换前还要做什么

以上工具不接管线上发送。正式切换需要停止旧端领取和投递、冻结两端写入、核对设备侧增量和原始微信编号、处理待查项、验证新旧端只有一个有效发送者，再用授权测试会话核对实际投递。任何一项缺证，副本保持隔离。
