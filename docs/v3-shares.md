# V3 分享与公开搜索

[开发入口](v3-development.md) · [验收场景](v3-acceptance.md) · [Windows](v3-windows.md)

## 手动检查四站公开链接

在仓库根目录执行 `python scripts/v3_live_smoke.py`，按域名替换样例可追加 `--url https://www.bilibili.com/video/BV1GJ411x7h7`，可重复传入。只用公开链接，不传登录信息或密钥。所有站点共用 5 秒，不接入应用数据库、模型或微信设备。离线测试不运行此脚本。

每站输出一行 JSON。`text_len` 为提取的正文字数，`images` 为图片候选数量。`video_bytes` 默认来自平台元数据或响应头，`size_source` 标明来源。缺少长度时为 0，另看 `video` 判断是否有视频候选。追加 `--download` 会在相同时限内读取完整视频流并丢弃，单个上限 24 MiB。只有 `size_source=download` 表示实读字节数。

`partial` 表示仅有部分材料。未取到笔记、登录或验证拦截、媒体读取失败、超时等情况会保留各站结果并返回非零退出码。遇到失效的分享请换用公开链接重新检查。

## 开关与授权

服务默认不访问公开网页。开启原生读取使用 `--native-read --web`，公开搜索还需 `--search`。单群首次绑定可加 `--auto-share`。多群模式通过已有群设置开启自动处理，不能在 `--group-directory` 启动参数上追加 `--auto-share`。

- 群成员随群开关继承 `links.read` 和 `web.search`。读取别人发来的卡片还需 `history.read`。宿主通过 `app.set_web(scope, enabled=True, auto=False, browser=True, search=False)` 管理群开关，单独拒绝优先，见[群成员权限](v3-console.md#群成员权限)。
- 浏览器是独立的可选依赖。按下文配置服务、群和成员三层授权。缺少依赖时，普通 HTTP 读取仍然可用。
- 卡片、独立链接、含单个公开链接的分享口令和长问题共用 Agent 循环。自动回合只读本次来源、查看预览并选择附件，不开放搜索、浏览器、提醒、记忆写入和 MCP。引用别人或明确点名别人的消息不触发自动读取。
- 本人明确提问时按授权开放读取和搜索。模型可用站点限定、日期、版本和路径等公开检索词。普通联网问答可直接读公开 URL，也可使用本轮来源编号。仅查原文、定时委托及绑定引用时不能用自填地址扩大范围。外发参数执行脱敏和目标检查。网页和视频在独立工作线程处理。
- 群里不再有 11 秒自动进度消息。明确查进度和停止任务仍可使用。对已绑定上轮问题的“？？？”按本群人设回应，私有诊断和投递情况按作用域、身份、引用与有效期过滤。

## 站点扩展

按[扩展设计](v3-extensions.md)，站点解析挂在读取工具内。指定 `--site` 可启用一个本地预注册的适配器，多次指定可以组合。下表列出追加到[开发服务启动命令](v3-development.md)的选项。

| 选项 | 公开材料 |
|---|---|
| `--web` | 通用正文、网页元数据、公开配图、可见视频源、直接 MP4 |
| `--web --site wechat` | 公众号文章使用手机请求配置，读取 `js_content` 和延迟加载的 `*.qpic.cn` 配图。验证页跳转立即停止，不访问或保存验证参数 |
| `--web --site bilibili` | 支持 b23.tv，核对 BV、分 P 与分集编号。引用和缓存保留所选分 P，只有获准读取媒体时才查询播放地址 |
| `--web --site xiaohongshu` | 支持小红书、xhslink.com 和 rednote.com。使用移动页面，核对笔记编号，读取公开正文、图集和视频候选 |
| `--web --site douyin` | 支持 v.douyin.com 短链及 iesdouyin.com 分享页。核对作品编号，提取公开作者、文案、封面或图集和视频候选 |
| `--web --public-browser` | 给有权限的群成员开放动态网页读取。不要求启用特定站点 |
| `--web --site weibo --site xiaohongshu --public-browser` | 对识别到的微博正文和小红书商品页，普通读取不完整时允许用临时浏览器补读。还需群内浏览器权限 |

[注册表](../wechat_agent/v3/sites/registry.py)按每一跳的域名重新匹配，站点请求头仅用于登记的目标。网页正文和链接参数无法加载代码或开启扩展。[适配器](../wechat_agent/v3/sites/social.py)只补充当前材料，不能替换来源或绕过登录和验证。可选解析异常时保留通用结果。指定分集无法核对时不引用别集内容。变更适配器的解析规则时递增其 `revision`，让下一次读取使用新缓存键。

新增站点只需在读取层实现适配器、登记域名和材料校验，并补充隔离测试。参与决策、模型工具目录、审核、摘要、缓存权限和微信投递沿用同一条流程。

宿主按来源约束请求，模型不能指定信任级别。

- 模型生成的检索词和网址检查凭据、个人信息和本群私密字段。
- 群分享只授权读取本次事件绑定的来源。小红书的 `xsec_token` 只用于对应笔记的 HTTPS 请求，不进入模型、浏览器、引用或正文缓存。
- 媒体首跳必须是站点解析器从该页取得的原地址，且在允许的媒体域内。跨域边缘节点须保持同一路径。数值签名、版本号和时间戳不按聊天文本扫描。每跳重新校验公网目标与 DNS 绑定，不转发原站凭据。媒体失败仍可返回已读正文。

升级时移除旧参数 `--review-link-text`、`set_web` 的 `llm_review` 参数和已停用的 `WECHAT_V3_RELAX_SCREEN`。分享不再调用独立审核模型。宿主对分享材料、来源和输出做本地红线筛查，拦截未成年人性化和中国国内政治内容。成人普法、科普等内容不会仅因出现成人词汇而被拦。新生成插画的安全校验独立保留。

## 受控浏览器

### Ubuntu 部署

在服务使用的 Python 虚拟环境内安装。系统依赖由管理员安装，服务始终以普通用户运行。Ubuntu 24.04 上先确认管理员提供的 Chromium 路径和 AppArmor 策略。

```sh
python -m pip install -e '.[v3,v3-browser]'
python -m playwright install-deps chromium
python -m playwright install chromium
```

- 安装中文字体（如 `fonts-noto-cjk`）。保证服务用户可读浏览器缓存、能在临时目录写入并运行启动器，系统允许 Chromium 沙箱启动。不要关闭 Chromium 沙箱。安装与运行使用相同的 `PLAYWRIGHT_BROWSERS_PATH`。已有经过验证的独立内核时，可以由宿主设置 `WECHAT_V3_CHROMIUM` 为可执行文件的绝对路径。
- 在原有服务启动参数上增加 `--native-read --web --public-browser`。新演练群的初始成员会获得 `links.render`。已有群需在原配置上启用 `app.set_web(..., enabled=True, browser=True)`，保留原有搜索、自动摘要等选项，并为目标成员单独授权 `links.render`。自动分享、私聊和定时任务不能借用浏览器权限。
- 截图另需 `--vision --share-media`、支持图片输入的连接、群内 `share_media`、`max_images > 0` 与成员 `links.media`。截图计入本轮图片额度，经过类型、字节、Workspace 处理后返回 `asset_id`，发送前须完成预览和授权复核。权限不足时不展示截图字段。

### Ubuntu 24.04 沙箱自检

在服务相同的用户、虚拟环境、环境变量和安全策略下执行 `python scripts/v3_browser_check.py`。它用合成页面运行实际工作进程，检查 JS 与 PNG，成功时 `status=ok` 且 `js_and_png=true`。检查不会访问公网或业务数据库。缺包与缺内核分别返回 `playwright_missing` 和 `chromium_missing`。只有开启沙箱才启动失败时，检查 `browser_sandbox_denied` 和宿主 AppArmor 的 userns 拒绝记录。

优先采用管理员已授权且 Playwright 兼容的内核。否则按 [Ubuntu 24.04 说明](https://documentation.ubuntu.com/release-notes/24.04/) 和 [Chromium 的 AppArmor 指南](https://chromium.googlesource.com/chromium/src/+/main/docs/security/apparmor-userns-restrictions.md) 对单个可信二进制授权。管理员将受信构建及依赖安装在 root 所有、服务用户无法写入的版本目录，设置服务 `WECHAT_V3_CHROMIUM` 指向真实可执行文件。不要为用户可写缓存、通配目录或 Python 解释器授予 userns 权限。

对原本无专用约束的 Chromium，可用下列独立配置。用实际绝对路径替换示例路径。已有受限配置时请保留原限制并由管理员评估其中的 userns 规则。

```text
abi <abi/4.0>,
include <tunables/global>

profile wechat-v3-chromium /opt/wechat-v3/chromium-1260/chrome-linux64/chrome flags=(unconfined) {
  userns,
}
```

管理员可将配置保存至 `/etc/apparmor.d/wechat-v3-chromium`，使用 `sudo apparmor_parser -r /etc/apparmor.d/wechat-v3-chromium` 加载，再以服务身份复测。升级内核时重新核对路径。不要全局放开 userns 或关闭 Chromium 沙箱。失败时仍可用静态读取。

### 调用与限制

静态页面用 `web_fetch`，`target` 接受公开 URL 或本轮编号。目录正文附带至多 12 个可跟进的链接，每项含标签、域名与本轮 ref。继续读取时传该 ref。动态页面用独立的 `browser` 工具。

| 操作 | 参数示例 |
|---|---|
| 打开或跳转 | `{"action":"open","target":"link1"}` 或 `{"action":"navigate","target":"hit1"}` |
| 获取可读结构 | `{"action":"snapshot"}` |
| 选择上次快照的链接、按钮或标签页 | `{"action":"click","ref":"@e2"}` |
| 向下滚一屏 | `{"action":"scroll","scroll":1}` |
| 截图并登记 PNG | `{"action":"screenshot"}` |

每步在隔离上下文重建页面，最多重放六步，动态编号每次更新。控件变化时重新获取快照。不能填写表单、提交脚本、操作验证页或保留登录状态。页面声明唯一同源下一页时返回游标。翻页用原 target 和上次的 cursor，每条来源最多三页。

### 公开 MP4

读取视频用 `web_fetch` 的 `focus="video"`，也可在有视频的浏览器页面请求 `include_media=true`。静态媒体、浏览器里的视频元素和 MP4 请求均可提供候选。模型只看到脱敏线索和审核后的资产句柄。下载仍须通过宿主逐跳网络检查、群权限、时长与体积限制、媒体探测及转码。无法处理登录墙、DRM、仅有 blob 或分片播放列表的页面。

可选增强在服务虚拟环境执行 `python -m pip install yt-dlp` 并显式设置 `WECHAT_V3_YTDLP=1`。独立进程只解析已取得且完整的最多 2 MiB HTML，禁用联网、插件、外部命令和 Cookie，最多返回五个公开 HTTPS MP4 候选。未安装、禁用或解析失败时保留普通读取和已授权浏览器回退。内置 DOM 提取不依赖该包。

[浏览器端口](../wechat_agent/v3/web/browser.py)用线程信号量和进程文件锁限制并发为 1，多个进程使用同一服务用户与同一临时目录。每次调用总时间最多 20 秒，执行预算较短时提前停止。每次最多 32 个请求（含跳转），单资源 2 MiB，累计 6 MiB。固定视口 1024 × 768，单张 PNG 最多 4 MiB。忙时返回 `browser_busy`，缺少依赖时返回 `service_unavailable`。

[临时工作进程](../wechat_agent/v3/web/browser_worker.py)使用离线浏览器上下文，页面不能直接联网。仅由宿主代理允许的 GET 请求，每跳复核授权、出站脱敏、公网 DNS 和锁定目标 IP，不转发页面 Cookie、授权头、请求体或下载。遇登录墙或人机验证即停止，工具返回 `access_wall` 并附 `login_required` 或 `blocked`。工具不提供持久会话、挑战求解或用户配置文件。

离线验收运行 `python -m pytest -q tests/v3/test_controlled_browser.py -rs`。真实内核用合成页面和本地 HTTP 夹具，检查动态正文、滚屏截图、存储隔离、重定向及卡死清理。缺少内核时核对跳过记录。首次上机还应检查并发拒绝、峰值内存和任务退出后的进程列表。

未压缩的普通 HTML 超过 8 MiB 时只读取前 8 MiB，提取可见正文并标明 `status="partial"`、`truncated=true`。截断内容不作为完整页面缓存，不据此下载附件。结构化响应和压缩流严格限制输入及解压后大小，校验 gzip / deflate 完整性。Chromium 的单资源和累计预算独立。遇验证地址、挑战响应、可见验证组件或登录墙时停止，页面加载安全 SDK 本身不触发阻断。

## 怎么判断没读到的原因

读取工具把材料、覆盖范围和脱敏错误码交给 Agent。页面受限时不得把登录页当作文章。正文可用但附件缺失时仍可回答。模型按群人设说明缺口，可用 `[参考来源]` 在正文指定位置引用已核验的来源。宿主不追加固定页眉或页脚。

原生卡片只接受自身的链接字段，标题不进入普通对话的引用。本人当前消息的明确引用优先。其次使用本轮直接附带的链接。最后检查同会话近 30 分钟的唯一可用候选。多条候选、撤回或错误引用都提示指定原消息。

| 轨迹代码 | 用户看到的结果 |
|---|---|
| `partial` | 标明只看到了片段或卡片。仅有公开配图且获准读取时，主模型查看预览后按画面作答 |
| `title_only` | 标题和重复标题不充当正文。卡片有独立描述时标明依据，否则提示补充截图或文字，停止总结 |
| `login_required`、`restricted` | 分开提示登录要求或访问限制。有卡片描述时说明依据 |
| `invalid_target`、`unreadable`、`read_timeout` | 地址、正文缺失或超时，提供明确的重试方向 |
| `policy_denied` | 自动分享静默停止。明确提问时仅解释限制。诊断保留有限类别码，材料不随诊断公开 |
| `cache_hit`、`media_cache_hit` | 复用有效材料与核验过的文件，本轮重新签发句柄、预览和作答 |

缓存按账号、会话、成员和授权隔离，最长 15 分钟，最多 64 份正文。只缓存脱敏材料和合法资源引用。撤回、重置、策略变更和过期会使相应缓存失效。

## 验证

`python -m pytest -q tests/v3/test_web_boundaries.py tests/v3/test_public_reader.py tests/v3/test_social_sources.py tests/v3/test_shares.py tests/v3/test_share_eval.py` 在本地模拟网页和模型。另设置 `CONSOLE_BROWSER=chrome` 后可运行 `tests/v3/test_public_browser.py`，使用真实浏览器读取本地模拟页面。`python -m evals.v3.shares --live --model "$MODEL" --base-url "$MODEL_BASE_URL"` 用虚构网页和真实模型检查来源、审核与页面指令隔离，会消耗模型额度。

2026-12-18 在临时会话中使用真实公开网络、固定的模型输出和模拟设备回执。未登录、未处理群内链接。下列耗时均为单次观察值。

- SQLite 的 About 页面和 IANA 的 Example Domains 页面能读到正文。两次分享同一 SQLite 页面只取材一次，第二次仍做审核和来源核对。
- 同一公开查询 `SQLite about embedded database` 首个渠道超时，备用渠道返回 5 条，回复引用的两条地址均匹配来源。为备用渠道预留时间前后，分别用时 6.69 秒和 3.57 秒。另用模拟响应验证 429 限流后的切换。
- 启用相应站点扩展，微博登录页返回 `login_required`，小红书公开发现页仅返回标题。两次都只经过意图识别，无正文总结。实际商品、登录后内容、微信内预览与转发仍待实机验证。

## 公开附件与视频

服务端同时指定 `--web --vision --share-media`，Windows 端在 `--mode duplex` 下指定 `--video` 才能发视频。已有群通过 `app.set_video(scope, enabled=True, send_mb=56, duration_s=900)` 调整。提取媒体需要有效的 `links.read` 和 `links.media`。关闭 `share_media` 会阻止新处理和未提交的旧结果。仅做文字解读不需要附件授权。

自动分享的预览会标明图片或视频抽帧对应的 `asset_id`。模型按本次要求和交付偏好选择合适的附件，实际发送仍须通过授权、预览和设备检查。

| 群设置 | 初始值 | 含义 |
|---|---|---|
| `download_mb` | 100 MiB | 自动或明确转发视频时的最大下载量。0 关闭视频下载 |
| `target_mb` | 14 MiB | 转码目标，不能超过发送上限。0 不为压缩体积而转码 |
| `send_mb` | 24 MiB | 实际上传上限，设置范围 1 到 200 MiB。表示本服务策略，无法保证微信接受任意文件 |
| `duration_s` | 480 秒 | 转发视频时长上限。0 取消本项限制，解码器仍拒绝超过一小时的输入 |
| `site_duration_s` | 空映射 | 仅已启用的扩展可提供默认时长。B 站默认 300 秒，可用 `site_duration_s={"bilibili": 360}` 调整。0 采用通用时长 |
| `analysis_mb`、`analysis_s`、`analysis_timeout_s` | 30 MiB、180 秒、30 秒 | 主动看视频的独立预算。只读抽帧，不发视频。超时设 0 使用默认值，仍受本轮剩余时间限制 |
| `max_images` | 3 | 公开网页可配置 0 到 12 张配图。一般读取每张下载至多 8 MiB，原图模式单张至多 4 MiB，整组图片合计至多 24 MiB。视频候选去重后按顺序最多尝试 4 个，共享同一下载预算 |

[公开取材](../wechat_agent/v3/web/reader.py)支持网页元数据、文章配图、可见视频源及直接 MP4。启用相应扩展后可补充读取小红书笔记和 B 站分集资料。私有内容、登录墙、分段或受限流不会尝试绕过。下载开始前核对页面给出的时长和大小，实际文件再次核对。视频依赖本机 `ffprobe`、`ffmpeg` 和 H.264 编码器。保留兼容的视频流，必要时转码。检查结果文件的时长、体积和格式，拒绝异常截断。

- 公开分享在独立线程处理。普通会话、计时与回执继续运行。决定移交后不重新计费或增加领取次数。
- [附件](../wechat_agent/v3/web/media.py)在临时目录下载和转码。主模型在同一轮内查看图片或视频抽帧，存疑时不选发。抽帧不能覆盖全部画面和音轨。
- 缓存不包含下载地址或模型结论。已失效的来源和文件不能重新签发。只有经过授权、完成预览、通过完整性检查并明确选中的本轮资产才能入队。
- 默认 `attach(layout="auto")` 单件直发。设备已获[原图与合并转发](v3-windows.md#原图与合并转发)授权时，本轮文字、图片和视频合计至少两件合成一张卡片。可选 `direct` 逐件发送或 `bundle` 请求合并。文件、变更回执和设备不支持的形态仍按投递协议处理。
- 逐件发送时，上一项确认后才领取下一项。设备按 2 MiB 分块读取，逐次核对租约，写入临时文件后验证大小和 SHA-256，再申请一次性提交许可。原生回执须为同群、本人、新增、类型是视频且有服务器消息编号。文件卡片不算视频。`outcome` 区分待发送、部分送达、结果不明、确认和失败。未知结果不再自动提交。
