"""Evaluate an isolated V3 trial. Offline by default. Exit 1 for a blocked or incomplete decision."""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
from contextlib import ExitStack, closing
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from wechat_agent.v3.hosted.providers import NativeRead, provider_for

from .audit import load, verify
from .catalog import CASES, SUITE
from .judge import review
from .measure import grade
from .observation import Observation
from .release import assess, decision_view, feedback, parity, reassess
from .replay import OFFLINE, exercise

ROOT = Path(__file__).resolve().parents[3]


def current():
    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=ROOT, text=True, timeout=10, stderr=subprocess.DEVNULL
        ).strip()

    try:
        rev = git("rev-parse", "HEAD")
        paths = ("wechat_agent", "adapters/windows_wechat", "evals/v3", "pyproject.toml")
        if git("status", "--porcelain", "--", *paths):
            # A dirty run must never match another worktree just because the base HEAD is the same.
            from .source import fingerprint

            files = git("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *paths)
            return rev + "-modified-" + fingerprint(ROOT, files.split("\x00"))
        return rev
    except (OSError, subprocess.SubprocessError):
        return "unversioned"


def write(path, data):
    encoded = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    with path.open("xb") as f:
        f.write(encoded)
    return sha256(encoded).hexdigest()


def run(
    output,
    *,
    cases=SUITE,
    candidate=None,
    judge=None,
    model_name="",
    judge_name="",
    field=None,
    comparison=None,
    rev=None,
    notify=None,
    effort="default",
    native=None,
    illustrations=False,
    text_only=False,
):
    if candidate is None and native is None and not text_only:
        native = OFFLINE
    if illustrations and not (native and native.image_in and native.actions):
        raise ValueError("illustrations_require_native_actions_and_vision")
    revision = rev or current()
    feedback(field, revision)
    parity(comparison, revision)
    if candidate is not None and candidate is judge:
        raise ValueError("separate_judge_required")
    if not cases or len({c.key for c in cases}) != len(cases) or any(CASES.get(c.key) != c for c in cases):
        raise ValueError("invalid_selection")
    output.mkdir(mode=0o700)
    executor = (
        "text"
        if native is None
        else {
            "protocol": native.protocol,
            "image_in": native.image_in,
            "actions": native.actions,
            "effort": native.effort,
            "chat_continuation": native.chat_continuation,
        }
    )
    if illustrations:
        from wechat_agent.v3.illustration.render import Illustrator

        executor["illustrations"] = Illustrator.identity
    fixed = (
        run(
            output / "fixed",
            cases=cases,
            rev=revision,
            native=native,
            illustrations=illustrations,
            text_only=native is None,
        )
        if candidate is not None
        else None
    )
    results = []
    for case in cases:
        folder = output / case.key
        folder.mkdir(mode=0o700)
        try:
            obs = exercise(case, candidate, native=native, illustrations=illustrations, text_only=text_only)
        except (ImportError, OSError) as exc:
            obs = Observation(error="missing_dependency" if isinstance(exc, ImportError) else "asset_error")
        except Exception:  # noqa: BLE001 - Report failed cases with no provider details.
            # A fixture failure must remain visible without exposing stack traces or provider data.
            obs = Observation(error="replay_error")
        vote = review(judge, case, obs)
        result = grade(case, obs, vote)
        evidence = {"case": asdict(case), "observation": obs.evidence(), "judge": vote, "executor": executor}
        for digest, payload in obs.outputs.items():
            if sha256(payload).hexdigest() != digest:
                raise ValueError("bad_artifact")
            (folder / (digest + ".png")).write_bytes(payload)
        result["evidence_sha256"] = write(folder / "evidence.json", evidence)
        results.append(result)
        if notify:
            notify(result)
    if revision != current():
        raise RuntimeError("revision_changed")
    report = assess(
        results,
        revision=revision,
        live=candidate is not None,
        independent=judge is not None and not (model_name and model_name == judge_name),
        field=field,
        comparison=comparison,
        fixed=fixed,
        executor=executor,
    )
    report.update(
        candidate_model=model_name or "scripted",
        reviewer=judge_name or "none",
        reasoning_effort=effort,
        simulation="synthetic_materials_and_simulated_receipts",
        generated_at=datetime.now(timezone.utc).isoformat(),
        python=platform.python_version(),
    )
    write(output / "report.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--cases", choices=list(CASES), nargs="+", help="Exact variant IDs. Omitting any variant blocks clearance."
    )
    parser.add_argument("--verify", action="store_true", help="Recheck a saved packet locally without calling a model")
    parser.add_argument("--native-read",action="store_true",help="Run the candidate and the fixed replay with native functions")
    parser.add_argument("--native-actions",action="store_true",help="Include typed business proposals in the isolated fixture")
    parser.add_argument("--illustrations",action="store_true",help="Enable the local illustration plugin in the isolated fixture")
    parser.add_argument("--native-effort",action="store_true",help="Use per-turn low/medium effort on a verified connection")
    parser.add_argument("--chat-continuation",action="store_true",help="Enable explicit continuation for verified Chat endpoints")
    parser.add_argument(
        "--fixed", type=Path, help="Attach a matching offline replay to an older live run at verification"
    )
    parser.add_argument("--feedback", type=Path, help="Local reviewed counts and pseudonymous issue labels")
    parser.add_argument("--parity", type=Path, help="Prior V2 comparison JSON. For diagnostics only.")
    parser.add_argument(
        "--live", action="store_true", help="Enable real candidate and optional judge calls on synthetic data"
    )
    parser.add_argument("--model")
    parser.add_argument("--effort", choices=("low", "medium", "high"), help="Codex evaluator clients only")
    parser.add_argument("--judge-model", help="Stateless independent text and image reviewer")
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument("--base-url")
    backend.add_argument("--codex-auth", type=Path)
    args = parser.parse_args(argv)
    if args.verify:
        if any(
            (
                args.cases,
                args.live,
                args.effort,
                args.model,
                args.judge_model,
                args.base_url,
                args.codex_auth,
                args.native_read, args.native_actions, args.native_effort, args.chat_continuation, args.illustrations,
            )
        ):
            parser.error("--verify accepts only saved evidence, --feedback and --parity")
        report = reassess(
            verify(args.output),
            fixed=verify(args.fixed) if args.fixed else None,
            field=load(args.feedback),
            comparison=load(args.parity),
        )
        return display(report)
    if args.fixed:
        parser.error("--fixed is only for --verify")
    if args.illustrations and not (args.native_read and args.native_actions):
        parser.error("--illustrations requires --native-read --native-actions")
    if (args.native_actions or args.native_effort or args.chat_continuation) and not args.native_read:
        parser.error("native options require --native-read")
    if args.chat_continuation and (args.codex_auth or not args.live):
        parser.error("--chat-continuation requires --live --base-url")
    if args.effort and args.native_read:
        parser.error("use --native-effort for per-turn effort")
    if args.live and not (args.model and (args.codex_auth or args.base_url)):
        parser.error("--live requires --model and an explicit endpoint")
    if args.effort and not args.codex_auth:
        parser.error("--effort requires --codex-auth")
    if not args.live and any((args.model, args.judge_model, args.base_url, args.codex_auth)):
        parser.error("provider options require --live")
    if args.cases and len(args.cases) != len(set(args.cases)):
        parser.error("duplicate case")
    field, comparison = load(args.feedback), load(args.parity)
    rev = current()
    with ExitStack() as stack:

        def provider(model):
            if not model:
                return None
            if args.codex_auth:
                from wechat_agent.providers.codex_responses import (
                    CodexResponsesProvider,
                )

                client = CodexResponsesProvider(
                    auth_path=args.codex_auth,
                    model=model,
                    reasoning_effort="" if args.native_read and model==args.model else args.effort or "medium",
                    require_completion=True,
                )
            else:
                client = provider_for(argparse.Namespace(**{**vars(args), "model": model}))
            backend = stack.enter_context(closing(client))
            backend.supports_vision = True
            return backend

        native = (NativeRead("chat" if args.base_url else "responses",args.model or "synthetic",
                             image_in=True,effort=args.native_effort,actions=args.native_actions,
                             chat_continuation=args.chat_continuation) if args.native_read else None)
        report = run(
            args.output,
            cases=[CASES[k] for k in args.cases] if args.cases else SUITE,
            candidate=provider(args.model),
            judge=provider(args.judge_model),
            rev=rev,
            model_name=args.model,
            judge_name=args.judge_model,
            field=field,
            comparison=comparison,
            effort="per_step" if args.native_effort else "default" if native or not args.codex_auth else args.effort or "medium",
            native=native,
            illustrations=args.illustrations,
        )
    return display(report)


def display(report):
    print(json.dumps(decision_view(report), ensure_ascii=False, indent=2))
    return 0 if report["test_group_quality"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
