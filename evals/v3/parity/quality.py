"""Produce or score paired responses using synthetic fixtures. No model calls unless --live is passed."""

import argparse
import hashlib
import json
import platform
import re
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from . import BASELINE, FIXTURE, KINDS
from .__main__ import revisions
from .blind import DIMENSIONS, build, score
from .fixed import Case
from .observed import INPUT_CHARS, LIMIT, TIMEOUT, observe


def _write(path, data):
    with path.open("x", encoding="utf8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def _load(path):
    def strict(pairs):
        if len(pairs) != len(dict(pairs)):
            raise ValueError("duplicate_field")
        return dict(pairs)

    return json.loads(path.read_text(encoding="utf8"), object_pairs_hook=strict)


def generate(provider, output, model, *, kinds=KINDS, count=1):
    if (
        not kinds
        or len(set(kinds)) != len(kinds)
        or not set(kinds) <= set(KINDS)
        or type(count) is not int
        or not 1 <= count <= 200
    ):
        raise ValueError("invalid_sample")
    head = revisions()
    output.mkdir(mode=0o700)
    public = output / "review"
    rows = {"baseline": [], "candidate": []}
    with TemporaryDirectory(prefix="quality-images-") as cache:
        folder = Path(cache)
        for i in range(count):
            for j, kind in enumerate(kinds):
                case = Case(kind, i)
                order = list(rows)
                if (i + j) % 2:
                    order.reverse()
                for version in order:
                    row = observe(version, case, provider, folder)
                    rows[version].append(row)
        if head != revisions():
            raise RuntimeError("changed_during_comparison")
        pairs, key = build(**rows)
        public.mkdir(mode=0o700)
        for path in sorted(folder.glob("*.png")):
            (public / path.name).write_bytes(path.read_bytes())
    _write(public / "cases.json", pairs)
    _write(public / "ratings.json", {cid: {"ratings": [""] * len(DIMENSIONS), "critical": [], "note": ""} for cid in pairs})
    _write(
        output / "private.json",
        {
            "key": key,
            "baseline_rev": BASELINE,
            "candidate_rev": head,
            "fixture_rev": FIXTURE,
            "model_rev": model,
            "policy_rev": f"synthetic,simulated_device,calls={LIMIT},seconds_per_call={TIMEOUT},chars={INPUT_CHARS}",
            "environment": {"python": platform.python_version(), "platform": platform.system()},
            "metrics": {
                v: [{k: value for k, value in r.items() if k != "messages"} for r in turns] for v, turns in rows.items()
            },
        },
    )


def review(output):
    folder = output / "review"
    key = _load(output / "private.json")["key"]
    pairs = _load(folder / "cases.json")
    stats = score(pairs, key, _load(folder / "ratings.json"))
    for pair in pairs.values():
        for side in ("A", "B"):
            for message in pair[side]["messages"]:
                if message["kind"] == "image":
                    digest = message["sha256"]
                    if not re.fullmatch(r"[a-f0-9]{64}", digest):
                        raise ValueError("invalid_report")
                    path = folder / (digest + ".png")
                    if (
                        not path.is_file()
                        or path.is_symlink()
                        or hashlib.sha256(path.read_bytes()).hexdigest() != digest
                    ):
                        raise ValueError("changed_report")
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--score", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model")
    parser.add_argument("--kinds", choices=KINDS, nargs="+", default=KINDS)
    parser.add_argument("--count", type=int, default=1)
    endpoint = parser.add_mutually_exclusive_group()
    endpoint.add_argument("--base-url")
    endpoint.add_argument("--codex-auth", type=Path)
    args = parser.parse_args()
    if args.score:
        print(json.dumps(review(args.output), indent=2))
        return
    if not args.model or not (args.base_url or args.codex_auth):
        parser.error("select a model and endpoint for the live trial")
    from wechat_agent.v3.hosted.providers import provider_for

    with closing(provider_for(args)) as provider:
        generate(provider, args.output, args.model, kinds=args.kinds, count=args.count)
    print(f"Review {args.output / 'review'} and rate {', '.join(DIMENSIONS)} before scoring.")


if __name__ == "__main__":
    main()
