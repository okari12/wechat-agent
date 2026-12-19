# wechat-agent

轻量级、可自托管的个人与群聊微信 AI Agent 框架（v2.0）：原生 Function Calling、物理级多群记忆隔离、动态免 `@` 语义门控、输入/输出多层去重、小红书/B站富媒体链接解析、以及带四层评测门禁的受控自进化（Controlled RSI）。

## 核心特性

### 1. 强隔离与安全边界（Scope + Actor + RBAC）
- **物理级会话隔离**：私聊（`dm:<id>`）与每个群（`group:<chatroom>`）的对话历史、长期记忆、定时提醒、金句与策略配置在 SQLite WAL 中强制按 `scope_id` 隔离，群聊绝不泄露私聊或跨群信息。
- **不可信上下文隔离**：群名、发言人昵称、记忆卡、群旁听聊天记录全部降级包装在 `role="user"` 的 `<untrusted_reference_context>` 块中，永不进入 `system_instructions`，防止提示词注入越权。
- **统一静态工具注册表（`ToolRegistry`）**：一份 `ToolSpec` 同时驱动斜杠快捷指令、RBAC 权限校验、动态 `/help` 菜单生成与 LLM 原生工具 Schema；支持超管口头给群友下发细粒度权限（禁止二级转授与跨群生效）。
- **整轮历史与原子 `/forget`**：严格按完整工具调用轮次截断历史（不拆断 tool_call/tool_result 配对）；`/forget` 在单事务内删除记忆并递增 `context_version`。

### 2. 群聊体验与多层去重
- **零硬编码动态唤醒 + `[[SKIP]]` 语义门控**：从 `personas/*.md` 的 YAML frontmatter `aliases` + 微信实时 `selfNick` 构建零成本初筛，再由 LLM 语义门控判定是否真的在叫自己（精准放行「秦始皇派蒙恬」、第三人称闲聊与 `666`/「哈哈」等水词）。
- **90 秒免 `@` 追问窗口 & 群级 `/免艾特`**：群友被回复后 90 秒内可直接连续追问，无需反复 `@`；说「没事了/退下」即刻结束。
- **三层去重与防堆积**：
  1. **同人连发合并**：短窗（默认 `0.8s`）合并同一发言人多条气泡并折叠完全重复句；
  2. **跨人同句 `@` 合并与 15s 短窗去重**：多位群友同时 `@` 问同一句话时合并成一次回复，15 秒内其他人再复读同一句 0 token 静默去重；
  3. **内容级输出去重**：45 秒滑窗拦截完全相同或高相似（2-gram Jaccard ≥ 0.80）的纯文本群回复，避免话痨复读；外加离线陈旧消息自动忽略（`AGENT_STALE_EVENT_S`）。
- **群友复读机插话（`/插话 on|off`）**：连续 2 位不同群友发相同短句时，0 token 瞬回（50% 原样 +1 / 50% 读取人设 frontmatter `repeat_breakers` 俏皮打断），按波次防重且无冷却。

### 3. 丰富群聊工具与多模态
- **日常群聊**包括群聊总结（`/总结`）、群报长图（`/群报`）、中文词云（`/词云`）、群友画像（`/画像`）、每日定时日报（`/日报`）、群金句库（`/录金句` `/金句`）、今日运势（`/运势`）、自定义人设表情包库（`/存表情` `/发表情`）。
- **自然语言定时提醒**：支持 `5.30提醒我下班打卡`、`30分钟后 喝水`、`每天 20:30 刷题` 等中文时间表达，后台调度器准点推送。
- **富媒体链接双模式解析（Mode A + Mode B）**：
  - **自动卡片** 支持小红书、B 站、X、微博及通用网页。按站点提取文字、原图和视频。网页摘要与部分长文概括会调用模型。
  - **主动解读** 支持 `/摘要`、`/总结卡片` 和引用追问。可复用已读正文、原图及视频关键帧，按本次问题生成解读。
- **双 Provider 无状态接入**：直连 ChatGPT Plus Codex Responses API（`CodexResponsesProvider`），或任意 OpenAI 兼容接口（`OpenAICompatProvider`，如 DeepSeek / OpenAI / vLLM）。

### 4. 受控自进化（Controlled RSI）与四层评测门禁
- `wechat_agent/rsi/` 提供离线经验提炼、候选规则管理（`candidate -> verified -> active -> retired`）与四层自动化门禁：
  - **L0**：确定性安全与边界守卫（4-canary 权限边界、跨群隔离、越权拦截、重放幂等）；
  - **L1**：基于真实 `SessionRuntime.handle_event()` 与独立临时 SQLite 的黄金路由回归；
  - **L2**：交换顺序盲测 LLM-as-a-Judge；
  - **Promotion Gate**：物理隔离的 `evals/sealed/*_holdout.jsonl` 验证与事务性晋升证明，支持一键回滚（`rollback`）与停用（`deactivate`）。

---

## 架构总览

```text
Windows WeChat PC (wechatauto)
  └─ adapters/windows_wechat/adapter.py  ── HTTP(S) over Tailscale ──▶  wechat-agent-server (Linux/macOS VPS)
                                                                        ├─ gateway/http_server.py (Auth + Outbox Long-Poll)
                                                                        ├─ core/session.py        (Scope/Actor, Dedup, Repeater, Gate)
                                                                        ├─ core/loop.py           (Native Tool Calling Loop + Trace)
                                                                        ├─ core/scheduler.py      (Reminders + Daily Digest)
                                                                        ├─ memory/                (ScopedMemory + Untrusted Context)
                                                                        ├─ tools/                 (Analytics, Web, Games, Quotes, RBAC...)
                                                                        ├─ providers/             (Codex Responses / OpenAI-Compat)
                                                                        ├─ rsi/                   (Lessons, Feedback, 4-Layer Eval CLI)
                                                                        └─ storage/db.py          (Single SQLite WAL)
```

---

## 快速开始

### 1. 安装与运行测试

```bash
git clone https://github.com/okari12/wechat-agent.git
cd wechat-agent
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[wordcloud,dev]"
pytest
```

### 2. 本地终端交互试玩（无需微信客户端）

```bash
cp .env.example .env
# 编辑 .env：配置 CODEX_AUTH_PATH 或 OPENAI_API_KEY
wechat-agent-cli --scene dm
wechat-agent-cli --scene group --group-name 测试群
```

### 3. 启动服务端 HTTP 网关

```bash
# 编辑 .env 设置 WECHAT_AGENT_TOKEN、WECHAT_ADMIN_ID 与 AGENT_HOST
wechat-agent-server
```

#### 可选的微博和小红书商品读取（Linux）

自动卡片和 `read_url` 可读取公开微博正文，以及小红书商品页可见的名称、标价和已售数量。价格只代表打开页面时的展示值。直接链接的读取结果最多复用 5 分钟。追问具体商品时，可以引用原卡片或机器人回复。

在服务端安装带沙箱的 Google Chrome，保持更新并确保服务用户能运行 `/opt/google/chrome/chrome`。从项目根目录为浏览器单独安装依赖，Ubuntu 上缺少 `libatomic.so.1` 时安装 `libatomic1`。

```bash
python3 -m venv .venv-browser
.venv-browser/bin/python -m pip install 'playwright==1.66.0'
```

读取器使用临时浏览器，不需要登录。未配置浏览器或页面要求验证时，机器人会说明读取失败，有分享标题时会标明来源。此功能不读取商品规格库存或登录后价格。

#### 群聊链接卡片的视频时长和大小

在「系统设置」分别调整「自动转发视频」和「主动解读」，点击「应用视频设置」。所有群的新链接和下一次解读立即使用新配置，无需重启。正在处理的任务和同群去重窗口保持不变。配置随 `agent.db` 保存，点击「恢复视频默认值」可撤销两组覆盖。

主动解读默认每个视频最多下载 30 MB，若环境中的下载上限更低，沿用较低的值。单个视频默认最长 180 秒。可将下载上限调整到 0–100 MB，0 表示禁止新下载。时长可调至 1–1800 秒，解读超时可设为 0–120 秒，0 表示跟随对话。等待已有任务、读取、抽帧和总结共用这一时限，也受当前对话剩余时间约束。

同一进程最多保存 256 条公开链接索引、160 MiB 媒体副本。解读可复用转发时已提取的画面。转发时只复用符合当前发送策略的成品，每次发送使用独立文件。带访问参数的链接、卡片兜底描述和每次追问的模型答案不进入共享缓存。

独立部署可用 [Mac 和手机线上控制台](docs/online-console.md)。两端共用八个管理页面和线上数据，支持查看消息轨迹、投递与版本，修改会话、人设、音色、权限、预算和视频设置。退出登录不影响机器人。管理接口默认关闭。

Windows 本机控制台管理本机数据库。仅需独立视频页面时，可在运行服务的项目目录用同一环境执行 `python scripts/local_console.py --video-only`，只管理该服务的视频设置，不启动微信或迁移数据库。远程使用时可通过 SSH 将本机 `127.0.0.1:8791` 转发到服务端同一地址和端口，追加 `--no-open`，保持标准输入开启。启动时输出的临时会话链接含访问令牌，仅供本人打开，不要转发或记录。退出该页面的控制台不会停止机器人。

自动卡片按单个视频计算。服务端 `.env` 提供以下默认值，修改文件后需重启服务。

| 配置 | 默认值 | 作用 |
|---|---:|---|
| `AGENT_MAX_VIDEO_MB` | 100 | 原视频下载上限，最大 200，设为 0 关闭视频下载 |
| `AGENT_VIDEO_TARGET_MB` | 14 | FFmpeg 压缩目标，最大 100，设为 0 跳过压缩 |
| `AGENT_VIDEO_SEND_MAX_MB` | 24 | 机器人允许附带的单个成品上限，范围 1 到 200，跳过压缩时仍生效 |
| `AGENT_VIDEO_MAX_DURATION_S` | 480 | X 和小红书视频时长上限，最多 3600 秒，设为 0 不限时长 |
| `AGENT_BILIBILI_VIDEO_MAX_DURATION_S` | 300 | B 站视频时长上限，最多 1800 秒，设为 0 不限时长 |

例如将前三项分别设为 200、30、50，可以下载最多 200 MB 的源视频，尝试压缩到 30 MB，成品超过 50 MB 时保留链接和可用预览。非零压缩目标高于发送上限时，按发送上限压缩。这里的 MB 按 1,048,576 字节计算。微信客户端仍可能因上传耗时等原因无法完成合并转发。

### 4. 连接 Windows 微信客户端

参见 [adapters/windows_wechat/README.md](adapters/windows_wechat/README.md)，配置 `WECHAT_BRIDGE_URL`、`WECHAT_AGENT_TOKEN`、`WECHAT_TARGET` 后启动 `adapter.py` 即可自动同步群列表并收发消息。

### 5. 自定义人设

如果只想在自己的服务上替换现有角色的正文，可把 UTF-8 纯文本放在 `AGENT_DATA_DIR` 下的 `persona_prompts/` 目录。默认路径示例为 `data/persona_prompts/assistant.dm.txt`（私聊）和 `data/persona_prompts/assistant.group.txt`（所有使用该角色的群聊）。每轮分别读取，缺失、空白或无法读取时回到内置正文。删除文件即可恢复。昵称、唤醒词和语音设置仍沿用角色原有配置。

这些文件作为系统提示词交给模型，只应由服务管理者写入。请把具体群成员和群内约定留在对应会话的记忆中。

同一角色的所有群聊共用一份群聊正文，私聊也共用一份私聊正文。文件只写角色身份、性格和表达习惯。群友昵称、聊天原句、群内梗和临时偏好都留在各自会话里。修改人设或群聊决策提示时，使用虚构场景做测试。

群管理员可以用 `/记群` 保存全群共享的约定。只属于某个群和角色的互动背景，由服务端通过该群的 `ScopedMemory.add_persona_note(persona, content)` 保存。仅在群和角色都匹配时，最近 3 条作为普通参考信息加入对话。切换角色不会改写共用人设。当前角色的记录可用 `/记忆` 查看和 `/删记忆 <编号>` 管理。

在 `personas/` 下新建 `<name>.md`（支持 YAML frontmatter 动态唤醒词与复读打断台词）：

```markdown
---
name: 可莉
aliases: [可莉, 火花骑士]
voice_id: longhuhu_v3
voice_role: 可爱孩童
voice_rate: 1.04
repeat_breakers:
  - 打断施法！再复读可莉要丢蹦蹦炸弹啦～
---
你的系统人设正文...
```

超级管理员可发 `/人设` 查看当前会话的人设和可选项，用 `/人设 刻晴` 或 `/persona keqing` 切换。切换只影响当前会话，不能改写人设提示词。角色别名须唯一。

服务端可按群向全员单独开放以下能力。两项默认都关闭，在 `group_member_access(scope_id, permission)` 中为目标群添加对应记录即可开启，删除对应记录即可撤销。使用已核实的群 `scope_id`，不要按重名的群名称批量操作。

| permission | 普通成员获得的能力 |
| --- | --- |
| `persona` | 通过上述显式命令查看和切换本群人设 |
| `repeat_reminder` | 创建每日、每周、每月等重复提醒，沿用个人和全群数量上限。到点时重新检查权限 |

这两项不会授予群管理、转授权或免限流权限。撤销全员开放不影响已有个人授权。

### 6. 可选技能

默认只加载 `skills/` 顶层的技能。海龟汤已移到[可选技能](skills/optional/turtle_soup.md)。默认不注册游戏命令、不给模型提供游戏工具，也不查询旧对局。金句功能独立保留。

要启用海龟汤，在服务端设置 `AGENT_OPTIONAL_SKILLS=turtle_soup` 并重启。启用后可用 `/海龟汤` 或 `/soup` 开局，并可通过 `/功能开关 海龟汤 off` 在特定群关闭。移除配置并重启即可停用，已有对局数据保留。技能说明文件只声明流程和所需工具，执行代码由服务端显式注册。

[飞花令、猜词和 20 个问题](skills/optional/party_games.md)只需要对话规则，默认不加载。设置 `AGENT_OPTIONAL_SKILLS=party_games` 后重启即可启用，不会增加工具、命令或数据库查询。两类游戏同时开启时用 `AGENT_OPTIONAL_SKILLS=turtle_soup,party_games`。选择要保留的功能前，可[查看匿名使用量](docs/feature-usage.md)。

## 链接分享范围

可以在服务端 `.env` 里填写希望跳过的话题。例如设置 `AGENT_LINK_REVIEW_TOPICS=中国政治` 并重启服务，自动分享、手动摘要和追问会按正文、引用、可用的配图和视频关键帧判断主题。中国地名、商品、文化和旅行信息仍可分享。这个设置只影响链接处理，留空时沿用本地规则。

启用后，X 的「可能敏感」标记和非露骨成人写真交给模型结合实际内容判断。露骨色情、性交易和未成年人性化内容仍会被拦截。首次读取一般会多一次模型调用，内容包括公开文字、配图缩略图或视频抽帧，需要能读图的模型和 Pillow，视频还需要 FFmpeg。抽样检查无法覆盖每个画面。同一规则下可以复用已通过检查的链接缓存。

被拦截时自动分享静默跳过，明确请求读取时只返回简短提示。同一群、同一微信账号对同一分享的连续追问会复用提示，默认去重 45 秒。上次投递失败后允许重试。平台链接的不同追踪参数是否视为同一分享，取决于解析器能否识别同一个帖子。

审核模型在原有调用中一次返回动作、分类、原因代码和材料来源。格式异常、超时、材料不全或无法判断时不转发，不写入七天拦截缓存。更换审核话题或格式版本后重新判断。可在[运行记录](docs/online-console.md#查看消息的处理流程)核对实际流程与审核结果。

## 群聊总结与日报

| 在已启用的群里发送 | 结果 |
| --- | --- |
| `/总结` 或 `/总结 100` | AI 提炼文字要点 |
| `/群报` 或 `/总结 图片` | 今日群报长图。也可以 @ 机器人说「生成今天的群报长图」 |
| `/群报 本周` | 近七天的群报长图 |
| `/词云` | 从本群聊天分词、计数、排版得到词云 |
| `/日报`、`/日报 22:30`、`/日报 off` | 超级管理员查看时间、设定每日发送、关闭定时发送 |

日报默认关闭，按北京时间执行。群报长图和词云分开发送，分别受「总结」「词云」开关控制。关掉自动日报仍可手动看群报。群报按当前群的可用人类发言计算总量、参与人数、表情包、文字字数及各时段消息数，排除机器人和斜杠指令。文字字数不含分享和媒体。时段并列时卡片显示最早的一段。

话题和点评由模型整理。聊天量大时最多选取 240 条文字与分享，覆盖时段首尾，按输入长度进一步抽样。引用和署名来自原始消息，头像用昵称首字代替。活动统计不受抽样限制。模型不可用时仍可查看统计，缺少绘图依赖时回退到文字。服务端安装 `pip install '.[wordcloud]'` 和中文字体，可用 `WORDCLOUD_FONT_PATH` 指定字体文件。

## 微信提醒

私聊直接说「每个月4号提醒发月报」。群聊按原有规则 @ 机器人或使用 `/提醒 每月4号 发月报`。到点后在创建提醒的会话发文字。群内可向全员开放重复提醒。未开放时，仅管理员和有「重复提醒」权限的成员可创建循环提醒。执行前会复查权限。

- 支持「30分钟后提醒我喝水」「每天 20:00 打卡」「每周一上午9点半提醒我开会」「每月最后一天 18:00 对账」。
- 使用北京时间。循环提醒省略时刻时默认 09:00。每月 29 至 31 号遇到没有这一天的月份会跳过。若想每个月都触发，请用「每月最后一天」。
- 发送 `/提醒列表` 查看本会话下次时间和编号，用 `/删提醒 1` 取消编号 1。服务恢复时，同一条提醒错过多期只补发一次。

## 语音与试听

在本地 `.env` 配置北京地域的 `DASHSCOPE_API_KEY`。在仓库根目录运行下面的命令，会将四句固定示例送到百炼合成，按实际用量计费。打开 `data/voice_preview/index.html` 可离线对比播放。无需启动微信。

```powershell
.venv\Scripts\python.exe -X utf8 scripts\voice_preview.py
.venv\Scripts\python.exe -X utf8 scripts\voice_preview.py --persona klee --emotion happy sad
```

人设文件中的 `voice_id` 优先于全局 `VOICE_ID`。可填写 `voice_fallback` 指定备用音色，`voice_rate` 范围为 0.5 到 2。龙呼呼支持 `voice_role`，如可爱孩童、元气少女。内置的龙呼呼、龙安欢和龙安洋使用标准情绪指令。其他音色按各自支持的格式填写 `voice_style`。合成超过 30 秒或配置的更短上限时改发文字。

仅使用获授权的 WAV 样本。第一条命令上传样本到百炼，等待复刻完成并绑定。第二条仅解除本地绑定。复刻 ID 保存在数据目录下的 `.voices/`，原始录音由你自行保管。

```powershell
.venv\Scripts\python.exe -X utf8 scripts\voice_enroll.py sample.wav --authorized --persona klee
.venv\Scripts\python.exe -X utf8 scripts\voice_enroll.py --reset --persona klee
```

已有复刻音色可用 `--bind VOICE_ID --persona klee` 绑定。解绑后可用 `--delete VOICE_ID --confirm-delete` 永久删除云端音色，先确认其他应用也已停止使用。可莉与刻晴使用各自绑定的复刻音色。复刻合成失败时，试听会提示错误，聊天会改发文字。其他人设收到 400 或 404 错误时可尝试备用音色。

---

## D 版音色样本

下载 [可莉 D 版](personas/samples/klee-D.wav) 或 [刻晴 D 版](personas/samples/keqing-D.wav)。样本仅供有权使用该声音的用户复刻。请先确认授权范围。

配置北京地域的 DASHSCOPE_API_KEY 后，暂停自动回复，在「人设与音色」选择角色，展开「管理音色绑定」，点击「复刻并绑定 D 版」。确认后上传 WAV，百炼就绪后自动绑定。等待期间请留在当前角色页。超时可从音色库选择刚创建的音色并点击「检查并绑定」。重新复刻的效果可能略有差异。

运行时优先读取本机数据目录中的 `.voices/`（默认 `data/.voices/`），缺失时兼容 `personas/.voices/`。使用命令行时可运行 `python scripts/voice_enroll.py personas/samples/klee-D.wav --authorized`，再将返回的 ID 绑定到对应角色。

### 迁移已有绑定

在项目根目录运行 `python scripts/voice_bindings.py` 检查待复制数量，确认后加 `--apply` 复制到数据目录。保留旧文件，已绑定的旧人设再次绑定时同步更新两处。解绑请使用控制台或 `python scripts/voice_enroll.py --persona 角色名 --reset`。删除云端音色前会检查两个目录的引用。

回退至只读旧目录的版本时，先用新版脚本执行 `python scripts/voice_bindings.py --restore-legacy --apply`，核对两份绑定后启动旧服务。如果旧部署会清空人设目录，先保留新版代码，在同步之后、启动服务之前从新版目录运行恢复命令，加上 `--root 旧版项目绝对路径`。脚本只补缺失文件，遇到内容冲突时停止。请同时备份私有数据目录。

## Windows 本机控制台

默认提供可莉和刻晴，新会话预选可莉。每个会话可在「会话管理」单独选择人设。已绑定的复刻音色优先使用，绑定信息保存在本机数据目录，默认不会随代码提交。

双击 [open_console.bat](open_console.bat) 打开已登录的本机管理页面。首次打开时白名单为空，自动回复关闭。访问令牌由启动器传入，请勿分享本地访问链接和 `data/console/access`。关闭浏览器标签页不会停止后台回复，请使用「停止服务」或「退出控制台」。

- 在「会话管理」搜索微信好友或群聊，可分多次搜索后统一保存。每个会话都需要单独启用。群聊默认只接收提及自己的文字消息，好友语音转写和语音回复可分别开启。
- 在「运行概览」点击「启动回复」并确认账号和目标会话。修改配置前先暂停。恢复时从最新消息开始监听。
- 群聊沿用原有的回复判断、限频、连发合并和文字分段规则。开启接收所有新文字后，普通群消息也会参与判断。决定回复后可选择文字、语音或两者搭配。语音一般不超过 15 秒，明确要求长语音时最多 30 秒。
- 「运行概览」和「运行记录」显示近期处理进度、排队数和桌面重连次数。微信发送前会等待键鼠空闲 2 秒。录音结束后检查浮窗，无法确认安全关闭时暂停桌面发送。请检查微信录音窗口及默认麦克风，确认后停止并重新启动回复。发送结果不确定的消息不会自动重发。
- 「运行记录」可按会话翻页查看 Agent 收到的消息和发出的任务，显示发送人、正文、时间和投递状态。语音显示可用的转写或朗读稿。新发送任务会记录当时的账号和人设，旧记录只显示已保存的信息。
- 「模拟聊天」和正式运行共用原版工具注册入口。可模拟私聊、群聊和超级管理员。每轮使用独立临时数据库，权限、记忆和提醒随本轮结束清除，不连接微信发送端。联网工具、模型与语音可能实际调用外部服务，模型与语音计入共享账本。
- 「权限管理」支持搜索联系人并写入 `WECHAT_ADMIN_ID`，下一次启动回复生效。系统环境变量优先。超级管理员私聊需加入白名单。选择群聊后可读取成员并授予或收回群权限。管理员可从已启用会话发送 `/开群 群ID` 或 `/关群 群ID`，群名需唯一。监听名单随之更新。
- 「系统设置」可关闭语音收发。默认使用 DeepSeek，选择「沿用原版 .env」可使用原有模型、凭据和 `AGENT_PLANNER_MODEL`。本机控制台保持独立的回环端口与临时网关令牌。媒体直接发送到白名单会话，不经过合并转发中转群。
- 控制台与原版使用 `AGENT_DATA_DIR/agent.db`（默认 `data/agent.db`）。请先停止旧服务和同库的其他监听进程，再打开新控制台。首次迁移会在 `data/console/backups/` 留存旧控制台库和已有目标库的 SQLite 快照。旧文件保留，合并历史、记忆、用量和提醒，保留原版权限及已有开关，优先采用控制台人设和语音设置。旧控制台未确认投递的任务只保留失败记录。恢复时请先停止服务，再从对应快照恢复数据库，避免遗留 WAL 文件。备份含聊天内容，请妥善保管。
- 调度器随正式监听启停。只向已启用白名单投递，错过的提醒恢复后补一次，周期提醒跳到下次触发。
- 测试使用临时数据库和模拟服务。安装可选 Python 测试依赖 `playwright` 并确保本机已安装 Edge 后，执行 `python -m pytest tests/test_local_console.py -q` 可包含无头浏览器用例。

## 费用与预算

在 `.env` 设置 `AGENT_BUDGET_DAILY` 和 `AGENT_BUDGET_MONTHLY`，默认每天 5 元、每月 50 元，0 表示停止调用。按北京时间、每个数据库独立累计。群聊可追加更低的限额，例如 `AGENT_GROUP_BUDGETS={"123@chatroom":{"daily":1,"monthly":10}}`。重启服务后配置生效。

正式运行时，管理员从 `WECHAT_ADMIN_ID` 对应的私聊发送 `/费用` 可查看今天和本月的用量。支持 `/费用 今天 消息`、`/费用 本月 会话`、`/费用 本月 人设` 和 `/费用 本月 日期`。消息维度按触发请求的事件 ID 汇总。达到 80% 和余额不足时，每个周期各提醒一次。测试服务关闭管理员私信，使用下方本地查询。

```powershell
.venv\Scripts\python.exe -X utf8 scripts\usage_report.py
.venv\Scripts\python.exe -X utf8 scripts\usage_report.py --period 2026-12 --by 人设
.venv\Scripts\python.exe -X utf8 scripts\usage_report.py --db data/voice_test/group/agent.db --by 消息
.venv\Scripts\python.exe -X utf8 scripts\usage_report.py --db data/voice_test/agent.db
```

本地账本从启用时开始记录，包含模型调用、Agent 语音合成和转写。试听使用默认数据库。独立探测脚本、复刻管理、第三方工具和其他应用的开销不在其中。用量表不存消息正文、音频或密钥。模型与语音使用 [DeepSeek 标价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) 和 [百炼北京地域标价](https://help.aliyun.com/zh/model-studio/model-pricing) 折算。DeepSeek Flash 和 V4 Pro 按请求开始时段及缓存计费，内置 2026、2027 年放假日期，可用 `AGENT_BUDGET_HOLIDAYS` 补充。其他模型标为未定价，金额不计入预算。优惠、免费额度及供应商计量差异以实际账单为准。

每次请求先在 SQLite 事务中预留额度，完成后按返回用量结算。DeepSeek 输入按请求大小保守预留，输出按剩余额度限制，单次最多 8192 tokens。用量缺失时记录估算，超时或中断时保留预留金额，明确拒绝的请求释放额度。预算用于本地控制，不能保证供应商扣款绝对不超限。

## License

[MIT](LICENSE)
