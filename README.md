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
- **日常群聊**：群聊总结（`/总结`）、中文词云（`/词云`）、群友画像（`/画像`）、每日定时日报（`/日报`）、群金句库（`/录金句` `/金句`）、海龟汤（`/海龟汤`）、今日运势（`/运势`）、自定义人设表情包库（`/存表情` `/发表情`）。
- **自然语言定时提醒**：支持 `5.30提醒我下班打卡`、`30分钟后 喝水`、`每天 20:30 刷题` 等中文时间表达，后台调度器准点推送。
- **富媒体链接双模式解析（Mode A + Mode B）**：
  - **Mode A（群内发链接/分享卡片自动解析，0 LLM 成本）**：支持小红书/Rednote、B站与通用网页，自动提取正文/作者/互动数据并将多图拼成高清两列拼图发到群里，同时缓存最新卡片；
  - **Mode B（按需深度总结 `/总结卡片`）**：群友说“帮我总结下刚才那个链接”时，直接将缓存的高清拼图送入多模态视觉模型解读 PPT/长图。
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

### 4. 连接 Windows 微信客户端

参见 [adapters/windows_wechat/README.md](adapters/windows_wechat/README.md)，配置 `WECHAT_BRIDGE_URL`、`WECHAT_AGENT_TOKEN`、`WECHAT_TARGET` 后启动 `adapter.py` 即可自动同步群列表并收发消息。

### 5. 自定义人设

在 `personas/` 下新建 `<name>.md`（支持 YAML frontmatter 动态唤醒词与复读打断台词）：

```markdown
---
name: 可莉
aliases: [可莉, 火花骑士]
repeat_breakers:
  - 打断施法！再复读可莉要丢蹦蹦炸弹啦～
---
你的系统人设正文...
```

在聊天中发 `/人设 <name>` 即可切换（支持按群独立设置）。

---

## License

[MIT](LICENSE)
