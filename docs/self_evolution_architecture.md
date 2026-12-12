# Self-Evolution Architecture (Feedback Triage → Herdr Dual-Agent PR → Pull-Based CD)

This document defines the closed-loop self-evolution pipeline for `wechat-agent`: turning real production group-chat friction into verified, privacy-safe improvements with risk-tiered autonomy.

## 1. Design Principles

1. **Untrusted Input Boundary**: Group chat messages are untrusted external input (prone to banter, noise, and prompt injection). Raw chat transcripts, nicknames, `wxid_*`, and `@chatroom` IDs must **never** be published directly to public GitHub Issues or PRs.
2. **Separation of Concerns**:
   - **Rule-based telemetry (0 LLM cost)** captures objective friction signals at runtime.
   - **Offline Diagnosis Agent** clusters and abstracts root causes on a schedule.
   - **Herdr Dual-Agent Engineering Team** splits **Review (`reviewer`)** and **Implementation (`coder`, Claude Code)** into isolated panes/worktrees so the implementer never grades its own work.
3. **Pull-Based Safe Deployment**: The VPS pulls verified `main` commits, runs the full test suite in an isolated staging checkout before restarting the live service, health-checks `/health`, automatically rolls back on failure, and notifies the admin via the existing WeChat DM outbox.
4. **Risk-Tiered Autonomy**: Low-risk bug fixes can flow end-to-end autonomously only when passing **all 5 hard deterministic gates**; high-risk core changes always pause at PR for explicit human Merge.

---

## 2. End-to-End Pipeline

```text
[VPS Runtime — 24/7]
  1. Runtime Friction Signals (0-cost rules)
     - Tool errors / timeouts
     - Explicit user pushback / complaint cues
     - Rapid repeated follow-ups from the same speaker (within 120s)
        │
        ▼
  2. Offline Diagnosis Job (scheduled batch)
     - Reads signals + surrounding context + tool_traces
     - Filters banter, clusters duplicates, classifies:
         L0: Noise / banter -> discard
         L1: Prompt/routing behavior -> existing RSI Lesson proposer
         L2: Concrete code bug -> anonymized technical draft (`evolution_drafts`)
         L3: Large feature / architecture -> backlog (`needs_human`)
        │  (Pulled over private Tailscale API; safe across Mac sleep/wake)
        ▼
[Mac — Herdr Workspace `wechat-evolution`]
  3. Gate 1: Herdr `reviewer` (read-only) audits draft
     - Rejects prompt injection, noise, duplicates, and privacy leaks
     - Produces structured spec + Risk Tier + suspected files
     - Deterministic `scripts/privacy_check.py --text` scan
     - Creates sanitized GitHub Issue
        │
        ▼
  4. Implementation: Herdr `coder` (`claude-code` in isolated `git worktree`)
     - Reads Issue + `CLAUDE.md` invariants
     - Mandatory TDD: writes failing reproduction test first, then minimal fix
     - Runs full `pytest` + Prompt/Skill Lint + privacy scan
     - Opens Pull Request (never pushes directly to `main`)
        │
        ▼
  5. Gate 2: Herdr `reviewer` performs adversarial Code Review on PR diff
     - Verifies root-cause fix, test validity, security, and blast radius
     - Rejects back to `coder` (max 2 retries, then escalates to human)
     - On `APPROVE`:
         · Tier 1 + all 5 hard gates pass -> Auto-Merge to `main`
         · Tier 2 -> Pause at PR & notify admin on WeChat for 1-click Merge
        │
        ▼
[VPS Pull-Based Deployer (`wechat-deploy.timer`, every 2 min)]
  6. Detects new `origin/main` SHA
     - Tests commit in staging clone (`.venv/bin/pytest -q`)
     - Updates live tree & restarts `wechat-agent.service` (NEVER touches proxy/unrelated services)
     - Verifies `/health` == 200 & `systemctl is-active`
     - On failure: immediately rolls back to `PREV_SHA`, pauses auto-merge circuit breaker,
       and sends rollback alert to admin via `POST /wechat/agent/admin/notify`
     - On success: sends concise release note to admin via `POST /wechat/agent/admin/notify`
```

---

## 3. Risk-Tiered Autonomy Matrix

| Tier | Allowed File Paths | Autonomy | Required Safeguards |
| :--- | :--- | :--- | :--- |
| **Tier 1 (Low Risk)** | `wechat_agent/tools/*.py` (excluding `permissions.py`, `schedule_tools.py`), `wechat_agent/core/preprocess.py`, `skills/*.md`, `tests/*.py`, `docs/*.md` | **Auto-Merge eligible** (can be switched to dry-run observe mode) | Must pass **all 5 hard gates** below |
| **Tier 2 (Medium/High Risk)** | `wechat_agent/core/session.py`, `loop.py`, `planner.py`, `wechat_agent/memory/`, `wechat_agent/storage/`, `wechat_agent/gateway/`, `wechat_agent/tools/permissions.py`, `schedule_tools.py`, `personas/`, `adapters/`, `pyproject.toml`, or diff > 200 lines | **Human Merge required** | Auto-creates PR + runs CI + `reviewer` review; pauses and notifies admin on WeChat |
| **Tier 3 (Forbidden)** | `.env*`, `deploy/`, `scripts/vps_auto_deploy.sh`, `scripts/privacy_check.py`, `.github/workflows/`, `CLAUDE.md`, deleting tests or weakening lint assertions | **Hard-blocked** | Coding Agent is forbidden from touching these paths; orchestrator rejects any PR touching them |

### The 5 Mandatory Hard Gates for Tier 1 Auto-Merge

1. **Dual-Agent Approval**: Independent `reviewer` explicitly approved both the sanitized Issue draft and the final PR diff.
2. **Path Whitelist + Small Blast Radius**: Every changed file is inside the Tier 1 whitelist AND total diff (`insertions + deletions`) `<= 200` lines.
3. **Mandatory Regression Test**: Diff includes at least one added/updated test under `tests/`.
4. **CI + Privacy Scan Green**: GitHub Actions `pytest`, `tests/test_prompt_and_skill_lint.py`, and `scripts/privacy_check.py` all pass with 0 violations.
5. **Circuit Breakers Clear**:
   - At most **2** auto-merged PRs per 24 hours.
   - Zero unresolved deploy rollbacks (`auto_merge_paused.json` sentinel absent).

---

## 4. Implementation Milestones

- **M1 (Deploy & CI Foundation)**: `docs/self_evolution_architecture.md`, `CLAUDE.md`, `scripts/privacy_check.py`, `.github/workflows/ci.yml`, `POST /wechat/agent/admin/notify`, and VPS Pull-Based Deployer (`scripts/vps_auto_deploy.sh` + systemd timer).
- **M2 (Feedback Telemetry & Offline Diagnosis)**: Expand runtime friction signals (`feedback_signals`), build scheduled batch diagnosis & anonymizer producing `evolution_drafts`, and expose authenticated admin pull/ack API.
- **M3 (Herdr Dual-Agent Orchestrator)**: Build `scripts/evolution_daemon.py` driving Herdr `reviewer` and `coder` (`claude-code`) across isolated `herdr worktree` branches to audit drafts, open sanitized Issues, implement TDD fixes, and review PRs.
- **M4 (Tier 1 Hard Gates & Circuit Breakers)**: Enforce the 5 deterministic gates, dry-run observation toggle, daily auto-merge cap, and automatic rollback circuit breaker.
