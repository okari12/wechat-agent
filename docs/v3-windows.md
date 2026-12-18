# V3 Windows 微信适配器

本版面向一个明确命名的测试群。服务端运行 [V3 应用](v3-development.md)，Windows 端运行 [前台进程](../adapters/windows_wechat/v3/__main__.py)，用两个独立目录分别保留服务数据与设备日志。演练时原 V2 服务与已登录的微信都无需变动。

## 在没有微信的机器上验证

```bash
python -m pytest -q tests/v3/test_bridge.py tests/v3/test_desktop.py tests/v3/test_inbound.py tests/v3/test_heartbeat.py
python -m evals.v3.desktop --live --model "$MODEL" --base-url "$MODEL_BASE_URL" --png ./first-report.png
```

第二条命令会调用真实模型并可能计费。也可用 `--codex-auth` 代替 `--base-url`。演练用 18 条虚构聊天、临时服务端和设备数据库、真实本地 HTTP 和模拟窗口。先要求按周回顾、列待办，再把时钟拨快 31 分钟，引用已确认的文字回答要求转长图。检查日期覆盖、来源、待办、两次回执、报告复用和自身回声。输出文件必须尚不存在。演练不会连接微信。

## 在独立 Windows 测试会话中接入

需要项目源码、项目 Python 依赖与 Windows 端已安装且获准使用的 `wechatauto` 桌面驱动。发送需要 `pywin32`。从仓库根目录运行。适配器复用现有进程互斥锁。若 V2 正在运行，启动会返回 `adapter_active`，不要同时启动两套收发器。

```powershell
$group = @("--account", $env:V3_ACCOUNT, "--peer", $env:V3_TEST_ROOM, "--title", $env:V3_TEST_TITLE)
python -m adapters.windows_wechat.v3 @group
```

默认 `check` 只检查绑定和窗口，既不推进游标也不联系网关。`--peer` 为群标识，`--title` 为已核实的完整群名。测试机必须使用独立账号或明确的隔离环境。

确认在同一个测试范围后，按[服务端说明](v3-development.md#本机服务与模拟设备)启动网关，设备、账号、会话类型和目标必须一致。通过进程环境提供相同的随机 `WECHAT_V3_ADAPTER_TOKEN`。网关只监听本机回环。跨机可让经过认证的 SSH 隧道将 Windows 本地端口转发到服务端回环，或使用受信的 HTTPS 反向代理。适配器禁用环境代理和重定向。使用自有 CA 时可传 `--ca`。不要向公网暴露本机服务。

```powershell
$bridge = @("--device", "desk", "--data", ".\data\v3-test-device", "--endpoint", "http://127.0.0.1:18787")
python -m adapters.windows_wechat.v3 @group @bridge --mode receive
```

`receive` 从微信读取新消息并上传至测试服务。普通群消息只归档，明确请求可能触发模型和日程写入。它不会领取发送任务。`duplex` 还会把可投递的回复发到绑定群，对应窗口必须在前台。切换到双向前需核查测试发件箱中是否仍有有效的待发项。退出前台进程用 Ctrl+C。

## 状态与故障

| 观察项 | 怎样解释 |
|---|---|
| `fresh` | 上一次设备心跳距今不足 30 秒。服务端计时。另一实例在租期内不能抢占 |
| `read`、`receiving` | 当前账号和群是否可读。读取不依赖聊天窗口。账号切换、读取中断、群缺失会停止入站和领取 |
| `desktop`、`ready` | 发送条件单独核验。同名群、目标改变、非前台、编辑器不可用或含草稿都不领取。发送时不自动切群 |
| `pending`、`blocked`、`receipts` | 设备端待上传、被隔离的输入、待补交回执。已落库但应答丢失时按原键重投。校验冲突不会卡住后续消息 |
| `history_gap`、`history_regressed` | 两次读取之间的增量超过尾部读取上限，或最新序号回退。保留已保存位置，核实数据来源与可用历史后再恢复，不能靠清空游标解决 |
| `uncertain` | 已授权提交但未获得唯一证据。仅补查或补交回执，不自动再发。发件项达到三次领取上限后也停止 |

设备日志先保存新事件再推进游标。首次连接从最新位置开始，覆盖该位置所有同序号的旧消息。后续按微信本地标识和服务端标识去重，处理服务端标识迟到。群内只接受单独出现在开头的唯一机器人昵称，或对已确认机器人回复的原生引用。转发记录、卡片内容和机器人自身消息不会发起操作。本阶段图片、语音、视频只上传类型，未接入原始媒体。

文字发送会核对输入框中的文本和实际提交后新增的本人消息。图片要求驱动报告成功，且发送后本群只有一条新增的本人图片消息。两者都要求有新的微信服务端消息标识。图片证据目前依据类型、发送人、会话和提交前后顺序，无法从消息摘要独立核实微信压缩后图片的内容。设备进程与真实微信间的行为仍需隔离账号验收。

## 接口顺序

1. 所有请求使用 `Authorization: Bearer` 和 `X-V3-Binding`。设备向 `POST /v3/heartbeat` 上报协议 3、随机进程实例、读取及窗口状态、队列计数。响应返回 `lease` 和 `valid_ms`。通常每 10 秒续约，状态变化立即上报。
2. 后续请求携带 `X-V3-Lease`。收到与当前实例不符的租约或设备已过期时，网关拒绝上传、领取、开始和查询。服务端再次核实领取与开始属于同一轮租约。停用会话会使租约失效。
3. 原设备可凭原尝试标识补交回执，授权提交后缺少完成证据的项不再发。可信宿主通过 `Application.device_status(scope, device)` 查状态，无需读取聊天正文。
