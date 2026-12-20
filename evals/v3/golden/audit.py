"""Local replay of an evidence packet. Content hashes detect changes, not authorship."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from hashlib import sha256

from wechat_agent.v3.contracts import parse

from .catalog import CASES, REVISION
from .measure import grade, summarize
from .observation import Attempt, Observation, Packet
from .release import fixed_checks, trial_decision

MAX_JSON = 12 * 1024**2


def read(path, limit):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("invalid_local_data")
    return path.read_bytes()


def load(path):
    return None if path is None else parse(read(path, MAX_JSON).decode(), max_chars=MAX_JSON)


def restore(folder, raw):
    attrs = dict(raw)
    attrs["attempts"] = [Attempt(**v) for v in attrs["attempts"]]
    attrs["packets"] = [
        Packet(**dict(v, parts=tuple(v["parts"]), dimensions=tuple(v["dimensions"]))) for v in attrs["packets"]
    ]
    obs = Observation(**attrs)
    if obs.outputs:
        raise ValueError("untrusted_bytes")
    for p in obs.packets:
        digests=(p.sha256,) if p.kind=="image" else p.parts if p.kind=="forward_bundle" else ()
        for checksum in digests:
            if not re.fullmatch("[a-f0-9]{64}", checksum):
                raise ValueError("unverified_filename")
            image = read(folder / (checksum + ".png"), 4 * 1024**2)
            if sha256(image).hexdigest() != checksum:
                raise ValueError("changed_image")
            obs.outputs[checksum] = image
    return obs


def verify(output, *, nested=False):
    if output.is_symlink():
        raise ValueError("invalid_folder")
    report = load(output / "report.json")
    if report["suite_rev"] != REVISION:
        raise ValueError("wrong_suite")
    if type(report["live"]) is not bool or type(report["independent_judge"]) is not bool:
        raise ValueError("invalid_mode")
    if nested and (report["live"] or report["independent_judge"]):
        raise ValueError("nested_live_evaluation")
    fixed = None
    if report["live"] and "fixed" in report:
        fixed = verify(output / "fixed", nested=True)
    executor=report.get("executor","planner")
    checks = fixed_checks(fixed, report["candidate_rev"],executor)
    results = report["results"]
    for item in results:
        case = CASES.get(item["key"])
        if not case or (output / case.key).is_symlink():
            raise ValueError("unregistered_case")
        folder = output / case.key
        raw = read(folder / "evidence.json", MAX_JSON)
        digest = sha256(raw).hexdigest()
        if item["evidence_sha256"] != digest:
            raise ValueError("changed_observation")
        entry = parse(raw.decode(), max_chars=MAX_JSON)
        if entry.get("executor","planner")!=executor:
            raise ValueError("changed_executor")
        if entry["case"] != json.loads(json.dumps(asdict(case))):
            raise ValueError("changed_fixture")
        replayed = grade(case, restore(folder, entry["observation"]), entry["judge"])
        if dict(replayed, evidence_sha256=digest) != item:
            raise ValueError("different_grade")
    recomputed = summarize(results, live=report["live"], independent=report["independent_judge"])
    if (
        report["independent"] != recomputed
        or report["production"] != "not_evaluated"
        or ("fixed" in report and report["fixed"] != checks)
        or report["test_group_quality"]
        != trial_decision(recomputed, report["feedback"], report["candidate_rev"], checks)
    ):
        raise ValueError("changed_summary")
    return report
