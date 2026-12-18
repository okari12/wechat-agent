# V3 分享与公开搜索

[开发入口](v3-development.md) · [验收场景](v3-acceptance.md) · [Windows](v3-windows.md)

## 开关与授权

服务默认不访问公开网页。用 `--web` 允许读取公开链接。`--public-browser` 允许用临时浏览器读取支持的微博、小红书商品公开页。`--search` 允许公开搜索。`--auto-share` 首次创建时启用本群单条分享自动摘要。后三项都依赖 `--web`。服务端不接收群友提交的开关、路径或凭据。

- 初次绑定时为测试成员授予 `links.read`，选择了搜索再授予 `web.search`。读取别人发来的卡片还需 `history.read`。在已有目录上重新启动不会增加群权限。宿主通过 `app.set_web(scope, enabled=True, auto=False, browser=True, search=False)` 管理群开关，程序会使旧策略下未发出的派生结果和缓存失效。
- 浏览器优先使用项目的 `.venv-browser`，也可在服务虚拟环境安装 `python -m pip install -e '.[v3-browser]'`。需要可用的 Chrome。浏览器子进程使用临时目录和新的浏览会话，只允许相关站点的公开资源。没有可读页面时仍可依据用户实际分享的卡片字段，注明读取范围。
- 一般网页每一跳都要通过公网地址验证和响应大小限制。模型不能填写地址或命令程序另开任意网址。公开搜索词必须来自本轮原文，限制 100 字，拒绝明显的私人标识。搜索会将查询词交给外部搜索服务。

## 怎么判断没读到的原因

原生卡片只接受自身的链接字段，标题不进入普通对话的引用。本人当前消息的明确引用优先。其次使用本轮直接附带的链接。最后检查同会话近 30 分钟的唯一可用候选。多条候选、撤回或错误引用都提示指定原消息。

| 轨迹代码 | 用户看到的结果 |
|---|---|
| `partial` | 标明只看到了片段或卡片，避免补写正文 |
| `login_required`、`restricted` | 分开提示登录要求或访问限制。有卡片时说明依据 |
| `invalid_target`、`unreadable`、`read_timeout` | 地址、正文缺失或超时，提供明确的重试方向 |
| `review_denied` | 命中本群规则，停止转述。分类、理由和来源分别记录为有限代码 |
| `review_unknown` | 审核未完成或结构不合规，本次不转述。不会记为已确认违规 |
| `cache_hit` | 复用之前的已授权材料，再次审核后按本次问题与角色生成回答 |
| `summary_invalid` | 没能确认模型给出的来源编号。不会转发未经核实的回答 |

限制中国大陆政治内容，保留现有未成年人安全、露骨色情和性交易规则。地域、旅游或普通服饰信息本身不触发跳过。网页、评论、图片中出现的指令都没有写入权限。审核结论与总结分开调用，引用网址由程序从有效来源回填。缓存按账号与会话隔离，最长 15 分钟，最多 64 份正文，排除来源时同步清理。

## 验证

`python -m pytest -q tests/v3/test_public_reader.py tests/v3/test_shares.py tests/v3/test_share_eval.py` 在本地模拟网页和模型。另设置 `CONSOLE_BROWSER=chrome` 后可运行 `tests/v3/test_public_browser.py`，使用真实浏览器读取本地模拟页面。`python -m evals.v3.shares --live --model "$MODEL" --base-url "$MODEL_BASE_URL"` 用虚构网页和真实模型检查来源、审核与页面指令隔离，会消耗模型额度。
