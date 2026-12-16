"""Isolated code execution tool backed by Shipyard Neo Bay API v1.

Design & Security Invariants:
- Skill-scoped (`skill_scoped=True`, mounted via `skills/code_sandbox.md`) so the 8
  always-on core LLM verbs stay untouched on normal chat turns.
- Strict per-scope isolation: each `scope_id` owns its own Shipyard Sandbox instance;
  sandboxes are never shared across groups or DMs.
- Scope-locked media input: optional `input_media_id` is resolved strictly inside
  `ctx.scope.scope_id` before uploading to `/workspace/input.<ext>`.
- Automatic image delivery: Base64 PNG outputs from IPython (`plt.show()`) and optional
  `output_files` under `/workspace` are saved into `ctx.config.media_dir` and attached as
  `OutboundItem(kind="image")` for direct WeChat delivery.
- Never leaks internal endpoint URLs or bearer tokens in user/LLM-facing errors.
"""

from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

from wechat_agent.core.preprocess import resolve_safe_media_path
from wechat_agent.core.tools import ToolContext, ToolRegistry, ToolSpec
from wechat_agent.tools.sandbox_artifacts import (
    ALLOWED_IMAGE_EXTS, MAX_FILES, MAX_IMAGE_BYTES, MAX_IMAGES, MAX_VIDEOS, _extract_ipython_images,
    requested_paths, retrieve, workspace_path,
)
from wechat_agent.tools.sandbox_cjk import (
    CJK_FONT_CANDIDATES, _code_needs_cjk_font_setup, _PY_IMAGE_CODE_RE, _reports_missing_cjk_font,
    drawing_backends, inject,
)
from wechat_agent.types import OutboundItem, ToolResult

MAX_OUTPUT_CHARS = 3500


def _inject_cjk_font_bootstrap(code: str) -> str:
    return inject(code, CJK_FONT_CANDIDATES)


def _cjk_font_missing_result(language: str = "python") -> ToolResult:
    msg = (
        "沙箱环境中未找到可用的中文字体，或中文字体初始化失败（Noto CJK / 文泉驿等），"
        "无法正确绘制含中文的图片。本次未生成或发送任何图片，请先在沙箱中安装可用中文字体后重试。"
    )
    return ToolResult(
        ok=False,
        data={"language": language, "success": False, "degraded": True, "font_missing": True,
              "missing_cjk_font": True, "image_count": 0, "file_count": 0},
        display_text=msg,
        llm_summary=msg,
        error="cjk_font_missing",
        outbound_media=(),
    )

# Bound the whole sandbox call (exec + artifact downloads) inside the turn budget.
SANDBOX_LOOP_HEADROOM_S = 1.5
SANDBOX_OUTPUT_BUDGET_S = 15.0
SANDBOX_HTTP_GRACE_S = 5.0
SANDBOX_MIN_OP_S = 0.1


def _now() -> float:
    return time.monotonic()


def _deadline_left(deadline: float) -> float:
    return deadline - _now()


def _exec_budget(deadline: float, configured_timeout_s: int) -> tuple[int, float] | None:
    remaining = _deadline_left(deadline)
    if remaining <= SANDBOX_MIN_OP_S:
        return None
    body_timeout = max(1, min(configured_timeout_s, int(remaining)))
    http_timeout = max(0.1, min(float(body_timeout) + SANDBOX_HTTP_GRACE_S, remaining))
    return body_timeout, http_timeout


def _format_media_progress(
    outbound_media: list[OutboundItem],
    output_files: list[str],
    missing_files: list[str],
    not_attempted_files: list[str],
    *,
    stage: str = "",
    requested_total: int | None = None,
) -> tuple[str, int, int, list[str], bool]:
    sent_count = len(outbound_media)
    requested_count = (
        requested_total
        if requested_total is not None
        else len(output_files)
        if output_files
        else sent_count + len(missing_files) + len(not_attempted_files)
    )
    remaining = list(dict.fromkeys([*missing_files, *not_attempted_files]))
    all_requested_images = bool(output_files) and all(
        Path(workspace_path(p) or str(p)).suffix.lower() in ALLOWED_IMAGE_EXTS
        for p in output_files
    )
    images_only = all_requested_images or (
        not output_files
        and bool(outbound_media)
        and all(it.kind == "image" for it in outbound_media)
    )
    unit = "张" if images_only else "个"
    prefix = f"沙箱在{stage}阶段超出本轮时间预算：" if stage else ""
    if remaining:
        msg = (
            f"{prefix}已取回 {sent_count} {unit}，另有 {len(remaining)} {unit}未取回/尚未尝试："
            f"{'、'.join(remaining)}（共请求 {requested_count} {unit}）。"
        )
    else:
        msg = (
            f"{prefix}已取回 {sent_count} {unit}，另有 "
            f"{max(0, requested_count - sent_count)} {unit}未取回/尚未尝试"
            f"（共请求 {requested_count} {unit}）。"
        )
    partial = bool(sent_count > 0 and (remaining or requested_count > sent_count))
    return msg, sent_count, requested_count, remaining, partial


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    raw = text.strip()
    if len(raw) <= limit:
        return raw
    return raw[:limit] + f"\n...(输出已截断，共 {len(raw)} 字)"


class _ScopeSandboxPool:
    """In-memory per-scope Shipyard Sandbox cache (thread-safe, strictly scope-locked)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # scope_id -> (sandbox_id, expires_at_monotonic)
        self._entries: dict[str, tuple[str, float]] = {}
        # A failed setup for one renderer must not hide a working one.
        self._cjk_states: dict[str, dict[tuple[str, ...], str]] = {}

    def get(self, scope_id: str) -> str | None:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(scope_id)
            if entry is None:
                return None
            sbx_id, exp = entry
            if now >= exp:
                self._entries.pop(scope_id, None)
                self._cjk_states.pop(scope_id, None)
                return None
            return sbx_id

    def set(self, scope_id: str, sandbox_id: str, ttl_s: int) -> None:
        # Leave a 30s safety margin before Bay's actual TTL expiry
        exp = time.monotonic() + max(30, ttl_s - 30)
        with self._lock:
            self._entries[scope_id] = (sandbox_id, exp)
            self._cjk_states.pop(scope_id, None)

    def clear(self, scope_id: str) -> str | None:
        with self._lock:
            entry = self._entries.pop(scope_id, None)
            self._cjk_states.pop(scope_id, None)
            return entry[0] if entry else None

    def get_cjk_state(self, scope_id, sandbox_id, backends):
        with self._lock:
            if self._entries.get(scope_id, (None,))[0] == sandbox_id:
                return self._cjk_states.get(scope_id, {}).get(backends)
            return None

    def set_cjk_state(self, scope_id, sandbox_id, backends, state):
        with self._lock:
            if self._entries.get(scope_id, (None,))[0] == sandbox_id:
                self._cjk_states.setdefault(scope_id, {})[backends] = state


_SANDBOX_POOL = _ScopeSandboxPool()


def _bay_headers(token: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _create_sandbox(
    client: httpx.Client,
    *,
    base_url: str,
    token: str,
    profile: str,
    ttl_s: int,
    timeout_s: float = 30.0,
) -> str:
    resp = client.post(
        f"{base_url}/v1/sandboxes",
        headers=_bay_headers(token),
        json={"profile": profile, "ttl": ttl_s},
        timeout=max(0.1, float(timeout_s)),
    )
    resp.raise_for_status()
    payload = resp.json()
    sbx_id = str(payload.get("id") or "").strip()
    if not sbx_id:
        raise RuntimeError("Bay returned empty sandbox id")
    return sbx_id


def _delete_sandbox_best_effort(
    client: httpx.Client,
    *,
    base_url: str,
    token: str,
    sandbox_id: str,
    timeout_s: float = 10.0,
) -> None:
    try:
        client.delete(
            f"{base_url}/v1/sandboxes/{sandbox_id}",
            headers=_bay_headers(token),
            timeout=max(0.1, float(timeout_s)),
        )
    except Exception:
        pass


def _resolve_scope_media(ctx: ToolContext, media_id: str) -> Path | None:
    """Resolve a stored media file strictly within `ctx.scope.scope_id`."""
    if ctx.config is None or ctx.db is None or not media_id:
        return None
    with ctx.db.read() as conn:
        row = conn.execute(
            """
            SELECT m.media_path FROM normalized_messages m
            WHERE m.scope_id = ? AND m.media_id = ?
              AND (?='' OR EXISTS (
                SELECT 1 FROM normalized_messages req WHERE req.scope_id=m.scope_id AND req.event_id=?
                AND m.account_id=req.account_id AND m.id<=req.id
              ))
            ORDER BY m.id DESC LIMIT 1
            """,
            (ctx.scope.scope_id, media_id, ctx.event_id, ctx.event_id),
        ).fetchone()
    if not row or not row["media_path"]:
        return None
    path = resolve_safe_media_path(ctx.config.media_dir, str(row["media_path"]))
    try:
        if path and path.suffix.lower() in ALLOWED_IMAGE_EXTS and 0 < path.stat().st_size <= MAX_IMAGE_BYTES:
            return path
    except OSError:
        pass
    return None


def _upload_input_media(
    client: httpx.Client,
    *,
    base_url: str,
    token: str,
    sandbox_id: str,
    local_path: Path,
    timeout_s: float = 20.0,
) -> str:
    ext = local_path.suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        ext = ".png"
    target_rel = f"input{ext}"
    with local_path.open("rb") as fh:
        resp = client.post(
            f"{base_url}/v1/sandboxes/{sandbox_id}/filesystem/upload",
            headers=_bay_headers(token),
            data={"path": target_rel},
            files={"file": (target_rel, fh, "application/octet-stream")},
            timeout=max(0.1, float(timeout_s)),
        )
    resp.raise_for_status()
    return f"/workspace/{target_rel}"


def _exec_once(
    client: httpx.Client,
    *,
    base_url: str,
    token: str,
    sandbox_id: str,
    language: str,
    code: str,
    timeout_s: int,
    http_timeout_s: float | None = None,
) -> httpx.Response:
    headers = _bay_headers(token)
    http_timeout = (
        max(0.1, float(http_timeout_s))
        if http_timeout_s is not None
        else float(timeout_s) + SANDBOX_HTTP_GRACE_S
    )

    if language == "python":
        return client.post(
            f"{base_url}/v1/sandboxes/{sandbox_id}/python/exec",
            headers=headers,
            json={"code": code, "timeout": timeout_s},
            timeout=http_timeout,
        )

    if language == "javascript":
        script_name = f"_run_{uuid.uuid4().hex[:8]}.mjs"
        write_resp = client.put(
            f"{base_url}/v1/sandboxes/{sandbox_id}/filesystem/files",
            headers=headers,
            json={"path": script_name, "content": code},
            timeout=max(0.1, min(15.0, http_timeout)),
        )
        if write_resp.status_code in (404, 409):
            return write_resp
        write_resp.raise_for_status()
        return client.post(
            f"{base_url}/v1/sandboxes/{sandbox_id}/shell/exec",
            headers=headers,
            json={"command": f"node {script_name}", "timeout": timeout_s},
            timeout=http_timeout,
        )

    # shell
    return client.post(
        f"{base_url}/v1/sandboxes/{sandbox_id}/shell/exec",
        headers=headers,
        json={"command": code, "timeout": timeout_s},
        timeout=http_timeout,
    )


def _h_run_code(
    ctx: ToolContext,
    args: dict[str, Any],
    *,
    http_client: httpx.Client | None = None,
) -> ToolResult:
    cfg = ctx.config
    if cfg is None or not cfg.sandbox_bay_url:
        return ToolResult(
            ok=False,
            display_text="代码沙箱尚未配置或未开启，暂时不能运行程序。",
            error="sandbox_not_configured",
        )

    code = str(args.get("code") or "").strip()
    if not code:
        return ToolResult(
            ok=False,
            display_text="缺少要执行的代码内容（code）。",
            error="missing_code",
        )

    language = str(args.get("language") or "python").strip().lower()
    if language in ("py", "python3"):
        language = "python"
    elif language in ("js", "node", "nodejs"):
        language = "javascript"
    elif language in ("sh", "bash"):
        language = "shell"
    if language not in ("python", "javascript", "shell"):
        return ToolResult(
            ok=False,
            display_text=f"暂不支持语言 `{language}`，支持 python / javascript / shell。",
            error="unsupported_language",
        )

    max_timeout = max(1, min(60, int(cfg.sandbox_timeout_s)))
    raw_timeout = args.get("timeout_s")
    try:
        timeout_s = max(1, min(max_timeout, int(raw_timeout))) if raw_timeout is not None else max_timeout
    except (TypeError, ValueError):
        timeout_s = max_timeout

    reset = bool(args.get("reset", False))
    input_media_id = str(args.get("input_media_id") or "").strip()
    output_files = requested_paths(args.get("output_files"))

    local_input_path: Path | None = None
    if input_media_id:
        local_input_path = _resolve_scope_media(ctx, input_media_id)
        if local_input_path is None:
            return ToolResult(
                ok=False,
                display_text=f"当前会话中未找到图片 `{input_media_id}`，无法传入沙箱。",
                error="media_not_found_in_scope",
            )

    base_url = cfg.sandbox_bay_url.rstrip("/")
    token = cfg.sandbox_bay_token
    profile = cfg.sandbox_profile
    ttl_s = max(60, int(cfg.sandbox_ttl_s))
    scope_id = ctx.scope.scope_id
    cjk_drawing = language == "python" and _code_needs_cjk_font_setup(code)
    backends = drawing_backends(code) if cjk_drawing else ()

    def _code_for_sandbox(sid: str) -> tuple[str, bool, bool]:
        """Return (code_to_exec, injected, cached_missing) for this sandbox."""
        if not cjk_drawing:
            return code, False, False
        state = _SANDBOX_POOL.get_cjk_state(scope_id, sid, backends)
        if state == "missing":
            return code, False, True
        if state == "ready":
            return code, False, False
        return _inject_cjk_font_bootstrap(code), True, False

    call_start = _now()
    turn_deadline = float(getattr(ctx, "deadline_monotonic", 0.0) or 0.0)
    own_deadline = call_start + float(max_timeout) + SANDBOX_OUTPUT_BUDGET_S
    overall_deadline = (
        min(own_deadline, turn_deadline - SANDBOX_LOOP_HEADROOM_S)
        if turn_deadline > 0
        else own_deadline
    )

    outbound_media: list[OutboundItem] = []
    rejected_files: list[str] = []
    missing_files: list[str] = []
    not_attempted_files: list[str] = []

    def _timeout_result(stage: str) -> ToolResult:
        if output_files and not outbound_media and not missing_files and not not_attempted_files:
            not_attempted_files.extend(output_files)
        if not output_files and not outbound_media and not missing_files and not not_attempted_files:
            msg = f"沙箱执行超时（超过 {timeout_s} 秒），请简化代码或减少循环次数。"
            return ToolResult(
                ok=False,
                data={
                    "language": language,
                    "success": False,
                    "degraded": True,
                    "partial": False,
                    "timed_out": True,
                    "timeout_stage": stage,
                    "missing_files": [],
                    "not_attempted_files": [],
                    "remaining_files": [],
                    "rejected_files": rejected_files,
                    "requested_output_files": [],
                    "requested_count": 0,
                    "sent_count": 0, "retrieved_count": 0, "retrieved_files": [], "video_count": 0, "failures": {},
                    "image_count": 0,
                    "file_count": 0,
                },
                display_text=msg,
                llm_summary=msg,
                error="sandbox_timeout",
                outbound_media=(),
            )
        requested_total = len(output_files) + len(outbound_media)
        msg, sent_count, requested_count, remaining, partial = _format_media_progress(
            outbound_media,
            output_files,
            missing_files,
            not_attempted_files,
            stage=stage,
            requested_total=requested_total,
        )
        return ToolResult(
            ok=False,
            data={
                "language": language,
                "success": False,
                "degraded": True,
                "partial": partial,
                "timed_out": True,
                "timeout_stage": stage,
                "missing_files": missing_files,
                "not_attempted_files": not_attempted_files,
                "remaining_files": remaining,
                "rejected_files": rejected_files,
                "requested_output_files": output_files,
                "requested_count": requested_count,
                "sent_count": sent_count, "retrieved_count": sent_count, "retrieved_files": [],
                "video_count": 0, "failures": {p: "not_attempted" for p in remaining},
                "image_count": sum(1 for it in outbound_media if it.kind == "image"),
                "file_count": sum(1 for it in outbound_media if it.kind == "file"),
            },
            display_text=msg,
            llm_summary=msg,
            error="sandbox_timeout",
            outbound_media=tuple(outbound_media),
        )

    if _deadline_left(overall_deadline) <= SANDBOX_MIN_OP_S:
        return _timeout_result("执行")

    own_client = http_client is None
    client = http_client or httpx.Client()
    try:
        if reset:
            old_id = _SANDBOX_POOL.clear(scope_id)
            if old_id:
                _delete_sandbox_best_effort(
                    client,
                    base_url=base_url,
                    token=token,
                    sandbox_id=old_id,
                    timeout_s=min(10.0, max(0.1, _deadline_left(overall_deadline))),
                )

        sandbox_id = _SANDBOX_POOL.get(scope_id)
        if not sandbox_id:
            sandbox_id = _create_sandbox(
                client,
                base_url=base_url,
                token=token,
                profile=profile,
                ttl_s=ttl_s,
                timeout_s=min(30.0, max(0.1, _deadline_left(overall_deadline))),
            )
            _SANDBOX_POOL.set(scope_id, sandbox_id, ttl_s)

        exec_code, cjk_injected, cjk_cached_missing = _code_for_sandbox(sandbox_id)
        if cjk_cached_missing:
            return _cjk_font_missing_result(language)

        uploaded_ws_path = ""
        if local_input_path is not None:
            try:
                uploaded_ws_path = _upload_input_media(
                    client,
                    base_url=base_url,
                    token=token,
                    sandbox_id=sandbox_id,
                    local_path=local_input_path,
                    timeout_s=min(20.0, max(0.1, _deadline_left(overall_deadline))),
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (404, 409):
                    _SANDBOX_POOL.clear(scope_id)
                    if _deadline_left(overall_deadline) <= SANDBOX_MIN_OP_S:
                        return _timeout_result("上传")
                    sandbox_id = _create_sandbox(
                        client,
                        base_url=base_url,
                        token=token,
                        profile=profile,
                        ttl_s=ttl_s,
                        timeout_s=min(30.0, max(0.1, _deadline_left(overall_deadline))),
                    )
                    _SANDBOX_POOL.set(scope_id, sandbox_id, ttl_s)
                    exec_code, cjk_injected, _ = _code_for_sandbox(sandbox_id)
                    uploaded_ws_path = _upload_input_media(
                        client,
                        base_url=base_url,
                        token=token,
                        sandbox_id=sandbox_id,
                        local_path=local_input_path,
                        timeout_s=min(20.0, max(0.1, _deadline_left(overall_deadline))),
                    )
                else:
                    raise

        exec_pair = _exec_budget(overall_deadline, timeout_s)
        if exec_pair is None:
            return _timeout_result("执行")
        exec_timeout_s, exec_http_timeout = exec_pair
        resp = _exec_once(
            client,
            base_url=base_url,
            token=token,
            sandbox_id=sandbox_id,
            language=language,
            code=exec_code,
            timeout_s=exec_timeout_s,
            http_timeout_s=exec_http_timeout,
        )
        # Transparently recreate once if the cached sandbox expired or was GC'd
        if resp.status_code in (404, 409):
            _SANDBOX_POOL.clear(scope_id)
            if _deadline_left(overall_deadline) <= SANDBOX_MIN_OP_S:
                return _timeout_result("执行")
            sandbox_id = _create_sandbox(
                client,
                base_url=base_url,
                token=token,
                profile=profile,
                ttl_s=ttl_s,
                timeout_s=min(30.0, max(0.1, _deadline_left(overall_deadline))),
            )
            _SANDBOX_POOL.set(scope_id, sandbox_id, ttl_s)
            exec_code, cjk_injected, _ = _code_for_sandbox(sandbox_id)
            if local_input_path is not None:
                uploaded_ws_path = _upload_input_media(
                    client,
                    base_url=base_url,
                    token=token,
                    sandbox_id=sandbox_id,
                    local_path=local_input_path,
                    timeout_s=min(20.0, max(0.1, _deadline_left(overall_deadline))),
                )
            exec_pair = _exec_budget(overall_deadline, timeout_s)
            if exec_pair is None:
                return _timeout_result("执行")
            exec_timeout_s, exec_http_timeout = exec_pair
            resp = _exec_once(
                client,
                base_url=base_url,
                token=token,
                sandbox_id=sandbox_id,
                language=language,
                code=exec_code,
                timeout_s=exec_timeout_s,
                http_timeout_s=exec_http_timeout,
            )

        resp.raise_for_status()
        payload = resp.json()

        success = bool(payload.get("success", False))
        raw_output = str(payload.get("output") or "")
        raw_error = str(payload.get("error") or "")
        if cjk_drawing and _reports_missing_cjk_font(raw_output, raw_error, injected=cjk_injected):
            _SANDBOX_POOL.set_cjk_state(scope_id, sandbox_id, backends, "missing")
            return _cjk_font_missing_result(language)
        if cjk_injected and success:
            _SANDBOX_POOL.set_cjk_state(scope_id, sandbox_id, backends, "ready")
        exit_code = payload.get("exit_code")
        exec_ms = payload.get("execution_time_ms")

        inline_overflow: list[str] = []
        if success and language == "python":
            outbound_media.extend(
                _extract_ipython_images(payload, cfg.media_dir, inline_overflow)
            )
        inline_artifact_count = len(outbound_media)
        requested_total = len(output_files) + inline_artifact_count + len(inline_overflow)
        batch = retrieve(
            client, f"{base_url}/v1/sandboxes/{sandbox_id}/filesystem/download",
            headers=_bay_headers(token), paths=output_files, media_dir=cfg.media_dir,
            existing_images=len(outbound_media), remaining=lambda: _deadline_left(overall_deadline),
            success=success,
        )
        outbound_media.extend(batch.items)
        rejected_files = batch.rejected
        missing_files = batch.missing
        not_attempted_files = [*inline_overflow, *batch.skipped]
        timed_out = batch.timed_out

        img_items = [it for it in outbound_media if it.kind == "image"]
        file_items = [it for it in outbound_media if it.kind == "file"]
        inline_image_missing = (
            language == "python"
            and not outbound_media
            and not output_files
            and bool(_PY_IMAGE_CODE_RE.search(code))
        )
        outputs_unavailable = (
            bool(output_files)
            and not batch.items
            and bool(missing_files or rejected_files)
        )
        degraded_artifacts = bool(
            missing_files
            or not_attempted_files
            or outputs_unavailable
            or inline_image_missing
            or timed_out
        )
        progress_msg, sent_count, requested_count, remaining_files, partial = (
            _format_media_progress(
                outbound_media,
                output_files,
                missing_files,
                not_attempted_files,
                requested_total=requested_total,
            )
        )

        out_text = _truncate(raw_output)
        err_text = _truncate(raw_error, limit=1800)

        parts: list[str] = []
        if uploaded_ws_path:
            parts.append(f"[已载入输入图片至 {uploaded_ws_path}]")
        if out_text:
            parts.append(f"输出：\n{out_text}")
        if err_text:
            parts.append(f"错误：\n{err_text}")
        if batch.retrieved:
            parts.append("已取回文件：" + "、".join(batch.retrieved))
        if inline_artifact_count:
            parts.append(f"已取回 {inline_artifact_count} 张内联图片。")
        if timed_out or not_attempted_files:
            parts.append(progress_msg)
        if inline_overflow or "count_limit" in batch.failures.values():
            parts.append(f"单次最多回传 {MAX_IMAGES} 张图片、{MAX_FILES} 个文件和 {MAX_VIDEOS} 个视频。")
        if rejected_files:
            parts.append("路径或格式不支持：" + "、".join(rejected_files))
        if missing_files:
            reasons = {"not_found": "文件不存在", "empty": "文件为空", "too_large": "文件过大",
                       "save_failed": "保存失败", "timeout": "超时", "download_failed": "下载失败"}
            details = "、".join(f"{p}（{reasons.get(batch.failures[p], '未取回')}）" for p in missing_files)
            parts.append("未生成或未取回：" + details)
        if outputs_unavailable and not missing_files:
            parts.append("本次未生成可用的文件。")
        if inline_image_missing:
            parts.append("未生成内联图片，无法生成图片或未产出图片，请如实说明。")
        if not parts:
            parts.append("执行完成（无标准输出）。" if success else "执行失败（无错误详情）。")

        ok = success and not degraded_artifacts
        if not success:
            error_code = err_text or "sandbox_execution_failed"
        elif timed_out:
            error_code = "sandbox_timeout"
        elif missing_files or inline_image_missing:
            error_code = "output_artifacts_missing"
        elif not_attempted_files:
            error_code = "output_artifacts_incomplete"
        elif outputs_unavailable:
            error_code = "output_artifacts_rejected"
        else:
            error_code = None
        summary_text = "\n".join(parts)
        return ToolResult(
            ok=ok,
            data={
                "language": language,
                "success": success,
                "exit_code": exit_code,
                "execution_time_ms": exec_ms,
                "output": out_text,
                "error": err_text,
                "degraded": degraded_artifacts,
                "partial": partial,
                "timed_out": timed_out,
                "missing_files": missing_files,
                "not_attempted_files": not_attempted_files,
                "remaining_files": remaining_files,
                "rejected_files": rejected_files,
                "requested_output_files": output_files,
                "requested_count": requested_count,
                "sent_count": sent_count,  # Compatibility for previous clients counting prepared attachments.
                "retrieved_count": len(outbound_media),
                "retrieved_files": batch.retrieved,
                "failures": {**batch.failures, **{name: "count_limit" for name in inline_overflow}},
                "video_count": sum(it.kind == "video" for it in outbound_media),
                "inline_image_missing": inline_image_missing,
                "image_count": len(img_items),
                "file_count": len(file_items),
            },
            display_text=summary_text,
            llm_summary=summary_text,
            error=error_code,
            outbound_media=tuple(outbound_media),
        )
    except httpx.TimeoutException:
        return _timeout_result("执行")
    except httpx.HTTPStatusError as exc:
        return ToolResult(
            ok=False,
            display_text=f"代码沙箱服务返回异常状态（HTTP {exc.response.status_code}），请稍后再试。",
            error=f"sandbox_http_{exc.response.status_code}",
        )
    except Exception:
        return ToolResult(
            ok=False,
            display_text="代码沙箱暂时不可达（可能宿主机离线或服务重启中），请稍后再试。",
            error="sandbox_unreachable",
        )
    finally:
        if own_client:
            client.close()


def register_sandbox_tools(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="run_code",
            handler=_h_run_code,
            scopes=("dm", "group"),
            expose_to_llm=True,
            skill_scoped=True,
            expensive=True,
            description=(
                "在独立隔离的 Docker 沙箱容器（Shipyard Neo）中运行代码并返回真实输出。"
                "支持 python（持久 IPython 内核，预装 numpy/pandas/matplotlib/Pillow/opencv 与中文字体，"
                "调用 plt.show() 会自动把图片发到群里）、javascript（Node.js）与 shell。"
                "也可通过 input_media_id 把当前聊天里的图片传进 /workspace 处理，或通过 output_files 回传保存的图片或安全文件附件（如 .html/.csv/.txt/.md/.json/.py/.pdf/.xlsx/.zip）。"
            ),
            parameters_schema={
                "type": "object",
                "properties": {
                    "language": {
                        "type": "string",
                        "enum": ["python", "javascript", "shell"],
                        "description": "执行语言，默认 python",
                    },
                    "code": {
                        "type": "string",
                        "description": "要执行的完整代码或 shell 命令",
                    },
                    "input_media_id": {
                        "type": "string",
                        "description": "可选：当前会话中的图片 ID（如 img_xxxx），会自动上传到 /workspace/input.<ext>",
                    },
                    "output_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选：脚本保存在 /workspace 下的相对图片或安全文件路径列表（如 ['out.png', 'game.html', 'report.csv']），自动作为图片或微信文件附件发回聊天",
                    },
                    "timeout_s": {
                        "type": "integer",
                        "description": "可选：超时秒数（1-60）",
                    },
                    "reset": {
                        "type": "boolean",
                        "description": "可选：为 true 时重置本会话沙箱环境后再执行",
                    },
                },
                "required": ["code"],
            },
        )
    )
