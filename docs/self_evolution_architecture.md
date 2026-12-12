# Self-Evolution Architecture (Feedback Triage → Automated PR Gates → Pull-Based CD)

This document defines the closed-loop self-evolution pipeline for `wechat-agent`: turning real production group-chat friction into verified, privacy-safe improvements with risk-tiered autonomy.

## 1. Design Principles

1. **Untrusted Input Boundary**: Group chat messages are untrusted external input (prone to banter, noise, and prompt injection). Raw chat transcripts, nicknames, `wxid_*`, and `@chatroom` IDs must **never** be published directly to public GitHub Issues or PRs.
2. **Separation of Concerns**:
   - **Rule-based telemetry (0 LLM cost)** captures objective friction signals at runtime.
   - **Offline Diagnosis Agent** clusters and abstracts root causes on a schedule.
   - **Dual-Agent Review & Implementation** keeps independent review separated from code implementation in isolated git worktrees so the implementer never grades its own work.
3. **Pull-Based Safe Deployment**: The server pulls verified `main` commits, runs the full test suite in an isolated staging checkout before restarting the live service, health-checks `/health`, automatically rolls back on failure, and notifies the admin via the existing DM outbox.
4. **Risk-Tiered Autonomy**: Low-risk bug fixes can flow end-to-end autonomously only when passing **all 5 hard deterministic gates**; high-risk core changes always pause at PR for explicit human Merge.

---

## 2. End-to-End Pipeline

1. **Runtime Friction Signals (0-cost rules)** — captures tool failures, explicit bug pushback, rapid repeated follow-ups, and post-reply ambient complaints into SQLite `feedback_events`.
2. **Offline Diagnosis & Double Anonymizer (`wechat_agent/rsi/diagnosis.py`)** — scrubs runtime nicknames, group names, and identifiers BEFORE and AFTER LLM clustering; persists strictly anonymized technical specs into `evolution_drafts`.
3. **Authenticated Admin Draft Queue APIs** — exposes `GET /wechat/agent/admin/evolution/drafts`, `POST /diagnose`, `POST /drafts/create`, `POST /drafts/update`, and `GET /status` behind Bearer token auth for external review/coding runners.
4. **Risk-Tier Hard Gates (`wechat_agent/rsi/gates.py`)** — deterministically enforces Tier 1/2/3 path rules, small blast radius (`<= 200` lines), mandatory regression tests, CI + privacy scan green, daily auto-merge cap (`<= 2/24h`), and rollback circuit breakers.
5. **Pull-Based VPS Auto-Deploy (`scripts/vps_auto_deploy.sh`)** — polls `origin/main`, verifies staging `privacy_check.py` + `pytest`, restarts `wechat-agent.service`, verifies `/health == 200`, rolls back automatically on failure, and notifies the admin with concrete commit & diff summaries.

---

## 3. Risk-Tiered Autonomy Matrix

| Tier | Allowed File Paths | Autonomy | Required Safeguards |
| :--- | :--- | :--- | :--- |
| **Tier 1 (Low Risk)** | `wechat_agent/tools/*.py` (excluding `permissions.py`, `schedule_tools.py`), `wechat_agent/core/preprocess.py`, `skills/*.md`, `tests/*.py`, `docs/*.md` | **Auto-Merge eligible** | Must pass **all 5 hard gates** in `wechat_agent/rsi/gates.py` |
| **Tier 2 (Medium/High Risk)** | `wechat_agent/core/session.py`, `loop.py`, `planner.py`, `wechat_agent/memory/`, `wechat_agent/storage/`, `wechat_agent/gateway/`, `wechat_agent/tools/permissions.py`, `schedule_tools.py`, `personas/`, `adapters/`, `pyproject.toml`, or diff > 200 lines | **Human Merge required** | Auto-creates PR + runs CI + review; pauses and notifies admin for explicit Merge |
| **Tier 3 (Forbidden)** | `.env*`, `deploy/`, `scripts/vps_auto_deploy.sh`, `scripts/privacy_check.py`, `.github/workflows/`, `CLAUDE.md`, deleting tests or weakening lint assertions | **Hard-blocked** | Automated PRs touching these paths are rejected immediately |
