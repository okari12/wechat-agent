# wechat-agent Product & Engineering Roadmap

This roadmap tracks the next 4 major capability phases after the **Core v2 Architecture** (8 minimal atomic verbs + dynamic skills + Heartflow v1) and the **Self-Evolution Loop** (CI, pull-based auto-deploy/rollback, offline diagnosis, automated PR gates).

**Architectural Guardrail**: Every phase below MUST preserve our core invariants in `CLAUDE.md` — keep the **8 always-on core LLM verbs** minimal (enhance existing verbs internally or add `skills/*.md` instead of bloating tool schemas), maintain strict per-scope isolation, and keep admin control planes out of untrusted LLM tool calls.

---

## Phase 1 — 群聊「活人感 / 读空气」2.0（最高体感收益）

- [ ] **P1.1 自然拆句分拍回复（Conversational Multi-Bubble Outbound）**
  - 在 `session.py` 出站层对普通闲聊长回复按语义拆分为 2~3 条短句（自动跳过代码块、清单、长链接与结构化播报），历史库仍保持 1 条完整记录不污染上下文。
  - 每条短气泡附带模拟打字节奏 `delay_ms`（如 600~1800ms），适配层按节奏顺序发送，告别「一大坨 AI 段落」。
- [ ] **P1.2 表情包语义索引、防复读与纯斗图动作（`sticker_only`）**
  - 表情包入库时一次性用视觉模型生成情绪/场景描述写入 SQLite `sticker_index`。
  - 升级现有 `send_sticker` 工具支持语义检索并强制过滤 30 分钟内已发过的表情包（防复读，零新增工具）。
  - 扩展左脑 `ReplyPlanner` 支持 `sticker_only` 极简动作（合适场景直接甩一张表情包，不打废话）。
- [ ] **P1.3 轻量群氛围感知与历史年份补全**
  - 根据近 5 分钟消息速率感知群聊热度（冷清 / 闲聊 / 热聊刷屏）调节回复节奏。
  - `search_history` 的 `earliest_time` 补齐年份（`YYYY-MM-DD HH:MM`，不静态塞进每轮系统提示词，保持按需查询）。

---

## Phase 2 — 自动化海马体记忆与群表达学习（参考 MaiBot）

- [ ] **P2.1 异步离线「海马体 + 表达学习器」（`consolidator.py`）**
  - 挂载至后台调度器离线批处理当日 `normalized_messages`（零聊天延迟），按群隔离沉淀三类长期资产：
    1. **群聊日结/周结事件摘要（`episode_summaries`）**；
    2. **群友动态画像与轻印象（`member_profiles`）**（严格遵守 `forget_tombstones` 墓碑防复活规则）；
    3. **本群表达风格库（`expression_styles`：`Situation → Style`）**（自动学会群内黑话、口癖与吐槽节奏，回复前按语境捞 2~3 条参考，替代手动给 Prompt 打补丁）。
- [ ] **P2.2 混合语义检索（SQLite FTS5 + 轻量 Embedding RAG）**
  - 在现有 `memory` 与 `search_history` 内部透明升级「关键词 + 语义向量」混合检索，支持上万条历史消息下的高精度回忆，保持 8 个原子动词不变。

---

## Phase 3 — Web 控制台（内网可视化运维与自进化驾驶舱）

- [ ] **P3.1 轻量内置 WebUI（仅绑定内网 + Token 鉴权）**
  - **运行总览**：服务状态、今日消息/回复量、左脑跳过率、Token 消耗与耗时统计。
  - **网页试聊沙箱（ChatUI）**：无需污染真实群聊即可在线测试人设、工具轨迹与拆句效果。
  - **群管理与人设/Skill 热编辑**：在线开关各群配置、热编辑 `personas/*.md` 与 `skills/*.md`（保存前强制跑 Prompt/Skill Lint 校验）。
  - **实时轨迹与自进化驾驶舱**：查看左脑判定与右脑工具链路、审批/驳回 `evolution_drafts`、追踪部署历史与熔断器状态。

---

## Phase 4 — 多模态与富媒体全入口（端云协同）

- [ ] **P4.1 微信分享卡片深度解析**：适配层完整透传 AppMsg XML（小红书 / B站 / 公众号 / 小程序），服务端强化正文与多图拼接。
- [ ] **P4.2 语音消息转文字（ASR）**：语音上传转写后写入 Silver `normalized_messages`，全链路无缝理解语音。
- [ ] **P4.3 短视频关键帧理解**：服务端 `ffmpeg` 抽帧拼网格图，复用 `inspect_media` 懒加载视觉管道按需理解短视频。
