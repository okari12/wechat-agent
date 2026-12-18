"""Run with python -m evals.v3.parity --count 24 from a checkout containing the baseline."""

import argparse
import json
import platform
import sqlite3
import subprocess
import sys

from . import BASELINE, FIXTURE, KINDS, compare
from .replay import ROOT, execute


def revisions():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True, timeout=5).strip()

    head = git("rev-parse", "HEAD")
    if git("status", "--porcelain", "--", "wechat_agent", "evals/v3/parity"):
        head += "-modified"
    return head


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=24, choices=range(1, 201), metavar="1..200")
    parser.add_argument("--candidate-first", action="store_true")
    parser.add_argument("--samples", action="store_true", help="include synthetic case IDs and timings")
    args = parser.parse_args()
    variants = ["baseline", "candidate"]
    if args.candidate_first:
        variants.reverse()
    head = revisions()
    runs = {v: execute(v, args.count) for v in variants}
    if head != revisions():
        raise SystemExit("working tree changed during replay")
    result = {
        "baseline_rev": BASELINE,
        "candidate_rev": head,
        "fixture_rev": FIXTURE,
        "model_rev": "fixed-output",
        "policy_rev": "no-merge,no-network,reviews-enabled",
        "environment": {
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.system(),
            "machine": platform.machine(),
        },
        "order": variants,
        "confirmed_by": "simulated_device",
        "input_unit": "json_chars_without_base64",
        "timing": "receive_to_simulated_receipt_ms",
        "cost": None,
        "memory_kib": {v: {k: run[k] for k in ("warm_kib", "idle_kib")} for v, run in runs.items()},
        "groups": {
            kind: compare(runs["baseline"]["groups"][kind], runs["candidate"]["groups"][kind]) for kind in KINDS
        },
    }
    if args.samples:
        result["samples"] = {v: run["groups"] for v, run in runs.items()}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
