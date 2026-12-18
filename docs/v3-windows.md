# V3 Windows 微信适配器

默认绑定一个明确命名的测试群。要在控制台选群，可启用[群目录](#群目录)。服务端运行 [V3 应用](v3-development.md)，Windows 端运行 [前台进程](../adapters/windows_wechat/v3/__main__.py)，用两个独立目录分别保留服务数据与设备日志。演练时原 V2 服务与已登录的微信都无需变动。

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

## 群目录

在已授权的隔离账号上使用。服务端和 Windows 端各用一个新的数据目录，用独立令牌连接。启动前按[控制台说明](v3-console.md)为服务端目录启用管理入口。双方必须显式指定 `--group-directory`，省略 `--peer`、`--member` 和 `--title`。单群模式不能读取目录，也不能与该模式共用服务库。

```bash
python -m wechat_agent.v3 --data ./data/v3-groups --account "$V3_ACCOUNT" \
  --group-directory --device desk --port 18787 --model "$MODEL" --base-url "$MODEL_BASE_URL"
```

```powershell
python -m adapters.windows_wechat.v3 --account $env:V3_ACCOUNT --device desk --group-directory `
  --mode receive --data .\data\v3-group-device --endpoint http://127.0.0.1:18787
```

- 适配器在读取前后核对登录账号。约每 10 秒提交一次完整目录，只包含群 ID 和显示名，最多 1,024 个群，整包不超过 256 KiB。超出限制会拒收整批。无可靠显示名时按 ID 登记，只收不发。目录过期 30 秒后停止接收该凭据下的业务请求，待同步恢复。账号或设备不匹配时拒绝接管。
- 每个新群默认关闭。只有超级管理员能查看完整目录。进入「会话」核对群名、微信账号和稳定群 ID。开启后仍需单独配置成员权限和功能。目录缺失时可以关群，无法启用。群只要仍在目录中，改名不会改变其身份。群暂时消失时保留设置、拒绝收发，再出现时按原开关和新版本恢复。长期停用请显式关群。
- 每个群独立保存游标、权限和回执。首次启用或重新启用时从最近一页建立起点，默认读取 32 条，必要时扩展以覆盖同序号消息。旧的待上传项与首批历史只补录，不触发聊天、任务或图片处理。正常重启按原游标继续。已发送但缺少确认的条目即使关群也能补回执。
- `duplex` 沿用单一前台窗口限制。标题重复、已有草稿或窗口不匹配时暂停发送，适配器不会主动切群。多个群同时启用时跳过空闲缓存清理，避免与其他群的媒体传输争用。
- 用 `python -m pytest -q tests/v3/test_directory.py tests/v3/test_group_bridge.py tests/v3/test_operator_browser.py` 验证同名群、关群再开、崩溃重启、登录切换、前台判定和授权范围。浏览器测试需要 Playwright 和本机浏览器。

## 状态与故障

| 观察项 | 怎样解释 |
|---|---|
| `fresh` | 上一次设备心跳距今不足 30 秒。服务端计时。另一实例在租期内不能抢占 |
| `read`、`receiving` | 当前账号和群是否可读。读取不依赖聊天窗口。账号切换、读取中断、群缺失会停止入站和领取 |
| `desktop`、`ready` | 发送条件单独核验。同名群、目标改变、非前台、编辑器不可用或含草稿都不领取。发送时不自动切群 |
| `pending`、`blocked`、`receipts` | 设备端待上传、被隔离的输入、待补交回执。已落库但应答丢失时按原键重投。校验冲突不会卡住后续消息 |
| `history_gap`、`history_regressed` | 两次读取之间的增量超过尾部读取上限，或最新序号回退。保留已保存位置，核实数据来源与可用历史后再恢复，不能靠清空游标解决 |
| `uncertain` | 已授权提交但未获得唯一证据。仅补查或补交回执，不自动再发。发件项达到三次领取上限后也停止 |

设备日志先保存新事件再推进游标。首次连接从最新位置开始，覆盖该位置所有同序号的旧消息。后续按微信本地标识和服务端标识去重，处理服务端标识迟到。群内只接受单独出现在开头的唯一机器人昵称，或对已确认机器人回复的原生引用。转发记录、卡片内容和机器人自身消息不会发起操作。图片、语音和视频的收发范围由下方独立开关决定。

文字发送会核对输入框中的文本和实际提交后新增的本人消息。图片要求驱动报告成功，且发送后本群只有一条新增的本人图片消息。两者都要求有新的微信服务端消息标识。图片证据目前依据类型、发送人、会话和提交前后顺序，无法从消息摘要独立核实微信压缩后图片的内容。设备进程与真实微信间的行为仍需隔离账号验收。

## 30 天缓存保留策略

仅双向模式在账号一致、桌面就绪且本轮空闲时检查。默认关闭。设备端在自己的 `--data` 目录核对两个本地文件，`delivery-account` 内容为当前账号 UTF-8 字节的完整 SHA-256 小写十六进制摘要，`cache-retention.json` 内容为 `{"days":30,"account":"同一个摘要"}`。移除策略文件即停止后续批次。群聊、模型和服务端均不能指定清理路径。

沿用[已有的文件白名单](../adapters/windows_wechat/managed.py)。仅处理能确认属于当前账号的过期缩略图、缓存和临时文件。创建、修改、读取和状态变更都须超过 30 天。跳过未知路径、重定向、硬链接、无法移除的占用文件。原始图片、视频、语音、文件和聊天库全部保留。每批最多检查 256 项，约 80 毫秒后让出，一轮完成后隔一天再查。设备日志只输出数量和字节数。

`python -m pytest -q tests/test_cache_retention.py tests/v3/test_retention.py` 在模拟目录中验证，逐件核对保留文件的摘要。

## 可选的图片传输

先在测试服务配置[图片权限与模型支持](v3-media.md)。Windows 端独立选择 `--media` 模式。

| 参数值 | 行为 |
|---|---|
| `off` | 默认关闭。收到待传请求时报告无法提供原图 |
| `files` | 只读当前登录账号、目标群和原生记录行对应的合并转发图片。仅接受可直接读取且大小与摘要匹配的文件。普通单图需要预览模式 |
| `preview` | 仅用于 `duplex`。先读已验证的文件，再使用微信预览另存原图。只操作目标前台群，不唤醒窗口、不切换群、不读取进程内存。需 UIAutomation 和项目指定的 Windows SDK |

图片传输在独立线程执行，一次处理一条来源。后台读取时主线程继续接收消息。`reading_media` 表示预览占用窗口，有待发回复时心跳会请求预览让出。重启后重查待传位置，已经成功的部分不再导出。每条来源最多三次导出，仍失败时登记缺图。设备日志只存原消息标识、位置和尝试次数，临时导出目录随操作结束清除。

`python -m evals.v3.vision --live --model "$MODEL" --base-url "$MODEL_BASE_URL"` 使用合成图形、临时服务和模拟窗口，检查交错发图后本人追问与引用转发第十张。会使用真实模型额度。

## 接口顺序

1. 所有请求使用 `Authorization: Bearer` 和 `X-V3-Binding`。设备向 `POST /v3/heartbeat` 上报协议 3、随机进程实例、读取及窗口状态、队列计数。响应返回 `lease` 和 `valid_ms`。通常每 10 秒续约，状态变化立即上报。
2. 后续请求携带 `X-V3-Lease`。收到与当前实例不符的租约或设备已过期时，网关拒绝上传、领取、开始和查询。服务端再次核实领取与开始属于同一轮租约。停用会话会使租约失效。
3. 原设备可凭原尝试标识补交回执，授权提交后缺少完成证据的项不再发。可信宿主通过 `Application.device_status(scope, device)` 查状态，无需读取聊天正文。
4. 单图与合并记录通过 `POST /v3/events` 登记。按 `POST /v3/media/pending` 返回的位置，用 `POST /v3/media` 发送原始字节。类型为 `application/octet-stream`，头字段 `X-V3-Ticket` 和 `X-V3-SHA256` 对应该位置与文件。取不到原图时使用 `POST /v3/media/unavailable`。网关在解码完成后、提交前再次检查实例租约。


## 语音问答和引用转写

服务和 Windows 端各自通过 `--voice-input` 和 `--voice-output` 开启对应方向。默认均关闭。`check` 不传声音，`receive` 只允许输入，原生发送要求 `duplex`。服务端只从自己的环境接收 `DASHSCOPE_API_KEY` 和可选的 `DASHSCOPE_WORKSPACE_ID`。百炼北京使用 `qwen3-asr-flash`、`cosyvoice-v3-flash`，统一单声道 24 kHz PCM16 WAV。不要把凭据复制到 Windows、群聊或代码中。

- 新的演练库按启动参数设置本群开关。输入开启时测试群的初始成员有 `voice.transcribe`。已有群重启不重新授权。可信宿主可用 `app.set_voice(scope, input_enabled=True, output_enabled=True, transcribe_all=False, max_duration=30, daily_asr=100, daily_tts=50)`，通过 `app.voice_settings(scope)` 查看权限开关、运行时可用性和当天调用量。开关或人设修改后旧结果不再出队。
- 群中先单独 @ 助手，30 秒内同一位成员发语音，或引用原始语音请助手转写。转写他人语音还需本群 `history.read` 和 `voice.transcribe`。默认不导出未被请求的语音。全群转写需另行启用，只记录识别结果，不自动执行内容。关闭语音输入会清除本群的转写缓存，并取消全量转写。
- 设备查询 `POST /v3/voice/pending`，按原会话、发送者、服务端标识、本地编号和分片确认来源。限最近 2,048 条会话记录和 500 条原生语音索引。SDK 导出到本次临时目录，上传 `POST /v3/voice` 的头部与图片一致。录音最长 30 秒，等候最多 35 秒，每张凭单最多三次导出。音频进入识别前就从待处理行移除，临时文件处理后删除。没有可用原件时返回无法读取。
- 人设通过 `app.set_persona(scope, name=..., style=..., voice=...)` 绑定有权使用的音色。未指定 ID 时用 `longanyang`。模型只能请求语音，无法指定音色。音色或合成失败时保留文字。发送端需要项目 Windows 语音依赖和 VB-CABLE 虚拟设备。未检测到驱动时只领取文字。每次原生录音占用虚拟输入，结束后恢复原输入设置。
- 只接受新增、本人、本群、类型一致、有服务端标识的唯一语音作为回执。原生消息含时长时还会与录音核对。进入提交后无法确认则停止自动重发。`v3-recording-open` 表示前次录音未确认关闭，适配器会禁用桌面输入。先停止适配器、在微信确认录音已关闭并检查默认输入设备，再移除设备数据目录里的这个标记。不要删除设备日志。

跨平台测试使用合成音频、模拟百炼响应和模拟窗口。尚需隔离微信账号、真实声卡和已授权云端音色的联合验收。


## 视频

查看[公开附件与视频](v3-shares.md#公开附件与视频)。在前台双向模式额外传入 `--video`。设备仅向 `POST /v3/outbox/claim` 报告已配置的 `formats`，例如 `["video","voice"]`。视频按 `POST /v3/outbox/chunk` 的 `attempt` 和 `offset` 下载，临时文件在本次提交结束后移除。已经开始提交时不能继续下载。无视频能力时在开始前降级为说明文字，这一组不能标为视频全部送达。
