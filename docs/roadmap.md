# wechat-agent Product & Engineering Roadmap

This roadmap tracks the next 4 major capability phases after the **Core v2 Architecture** (8 minimal atomic verbs + dynamic skills + Heartflow v1) and the **Self-Evolution Loop** (M1–M4: CI, pull-based auto-deploy/rollback, offline diagnosis, Herdr dual-agent PR workflow).

**Architectural Guardrail**: Every phase below MUST preserve our core invariants in `CLAUDE.md` — keep the **8 always-on core LLM verbs** minimal (enhance existing verbs internally or add `skills/*.md` instead of bloating tool schemas), maintain strict per-scope isolation, and keep admin control planes out of untrusted LLM tool calls.

---

## Phase 1 — 群聊「活人感 / 读空气」2.0（最高体感收益）

- [ ] **P1.1 自然拆句分拍回复（Conversational Multi-Bubble Outbound）**
  - 在 `session.py` 出站层对普通闲聊长回复按语义拆分为 2~3 条短句（自动跳过代码块、清单、结构化播报）。
  - 在 `adapter.py` 增加 0.8~1.8s 自然打字停顿发送，告别「一大坨 AI 段落」。
- [ ] **P1.2 表情包语义索引与主动语境配图**
  - 表情包入库时一次性用视觉模型生成语义/情绪描述写入 SQLite `sticker_index`。
  - 升级现有 `send_sticker` 工具支持按情绪/梗语义检索（零新增工具），并允许左脑/右脑在合适氛围顺手附带表情包。
- [ ] **P1.3 会话元信息与轻氛围感知**
  - `ContextBuilder` 直接注入本群建档/最早记录时间（`YYYY-MM-DD HH:MM`，UTC+8），让 bot 无需查库即可准确回答入群/相识时间。
  - 根据近 5 分钟消息速率注入轻量群氛围提示（冷清 / 闲聊 / 热聊刷屏），动态调节回复字数与接梗风格。

---

## Phase 2 — 自动化长期记忆与群友画像（从「手动记」到「自动沉淀」）

- [ ] **P2.1 异步后台「记忆沉淀器」（Daily/Weekly Summarizer）**
  - 定时离线扫描当日 `normalized_messages`，自动提炼三类长期资产：
    1. **群聊日结/周结事件摘要**（记住「两周前某人说过的一件小事」）；
    2. **群友动态画像（Member Profile）**（常聊话题、兴趣偏好、性格印象、关系称呼；严格遵守 `forget_tombstone` 墓碑防复活规则）；
    3. **群内黑话与热梗词典**（按群严格隔离，绝不跨群串台）。
- [ ] **P2.2 混合语义检索（SQLite FTS5 + 轻量 Embedding RAG）**
  - 在现有 `memory` 与 `search_history` 两个原子工具内部透明升级「关键词 + 语义向量」混合检索，支持上万条历史消息下的高精度语义召回，工具数量仍保持 8 个不变。

---

## Phase 3 — Web 控制台（Tailscale 内网可视化运维与自进化驾驶舱）

- [ ] **P3.1 轻量内置 WebUI（仅绑定内网 + Token 鉴权）**
  - **运行总览**：服务状态、今日消息/回复量、左脑跳过率、Token 消耗与耗时曲线。
  - **群聊与人设配置**：可视化开关各群白名单/插话/冒泡/自动链接解析，在线编辑 `personas/*.md` 与 `skills/*.md`（保存前强制过 Prompt/Skill Lint 校验）。
  - **实时轨迹与日志面板**：查看每轮消息的左脑 `ReplyPlanner` 判定理由、右脑工具调用链路与耗时。
  - **自进化驾驶舱**：查看 `feedback_events` 信号、审核/驳回 `evolution_drafts`、追踪 GitHub Issue/PR 与自动部署历史、一键开关/重置 `auto_merge_paused` 熔断器。

---

## Phase 4 — 多模态与富媒体全入口（补齐端云信息输入）

- [ ] **P4.1 微信分享卡片深度解析**
  - Win10 适配层完整透传 AppMsg XML（小红书 / B站 / 公众号 / 小程序 / 微博卡片），VPS 侧强化正文、多图拼接与按需总结。
- [ ] **P4.2 语音消息转文字（ASR）**
  - 适配层采集语音文件上传 VPS，转写文本后写入 Silver `normalized_messages` 并保留原始时长/标记，让 bot 自然听懂语音。
- [ ] **P4.3 短视频关键帧理解**
  - VPS 端使用 `ffmpeg` 抽帧拼合成网格图，复用现有 `inspect_media` 懒加载视觉管道，按需看懂群内短视频且不阻塞主消息流。
