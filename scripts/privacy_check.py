#!/usr/bin/env python3
"""Deterministic privacy, PII, and secret scanner for CI, Issue drafts, and PR diffs.

Usage:
  python scripts/privacy_check.py                 # Scan all git-tracked files in repo
  python scripts/privacy_check.py --text "..."    # Strict scan for Issue/PR text payloads
  echo "..." | python scripts/privacy_check.py --stdin
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

FORBIDDEN_FILENAMES: frozenset[str] = frozenset({".env", ".env.local", ".env.prod"})
FORBIDDEN_SUFFIXES: tuple[str, ...] = (".db", ".db-shm", ".db-wal", ".pem", ".key")

# Synthetic RFC / test fixture values allowed ONLY in repo source/tests (NEVER in Issue/PR text)
REPO_SYNTHETIC_IPS: frozenset[str] = frozenset({"100.64.0.1"})
REPO_SYNTHETIC_CHATROOMS: frozenset[str] = frozenset({"10000000001@chatroom"})

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("github_pat", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("private_key_header", re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----")),
)

TAILSCALE_IP_RE = re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")
REAL_CHATROOM_RE = re.compile(r"\b\d{8,}@chatroom\b")
ANY_CHATROOM_RE = re.compile(r"\b[A-Za-z0-9_-]+@chatroom\b")
# Real WeChat IDs are random alphanumeric strings (e.g. wxid_ + 10+ chars containing BOTH letters and digits)
REAL_WXID_RE = re.compile(r"\bwxid_(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{10,}\b")
ANY_WXID_RE = re.compile(r"\bwxid_[A-Za-z0-9_-]{2,}\b")


def scan_text(
    text: str,
    *,
    source: str = "<text>",
    strict_issue_mode: bool = False,
    extra_forbidden_terms: tuple[str, ...] = (),
) -> list[str]:
    """Return a list of human-readable privacy/secret violation descriptions."""
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(line):
                findings.append(f"{source}:{lineno}: matched forbidden pattern `{label}`")

        for m in TAILSCALE_IP_RE.finditer(line):
            ip = m.group(0)
            if strict_issue_mode or ip not in REPO_SYNTHETIC_IPS:
                findings.append(f"{source}:{lineno}: matched forbidden Tailscale/CGNAT IP `{ip}`")

        chatroom_re = ANY_CHATROOM_RE if strict_issue_mode else REAL_CHATROOM_RE
        for m in chatroom_re.finditer(line):
            cid = m.group(0)
            if strict_issue_mode or cid not in REPO_SYNTHETIC_CHATROOMS:
                findings.append(f"{source}:{lineno}: matched forbidden chatroom ID")

        wxid_re = ANY_WXID_RE if strict_issue_mode else REAL_WXID_RE
        for m in wxid_re.finditer(line):
            findings.append(f"{source}:{lineno}: matched forbidden WeChat ID `{m.group(0)[:10]}...`")

        for term in extra_forbidden_terms:
            clean = term.strip()
            if len(clean) >= 2 and clean in line:
                findings.append(f"{source}:{lineno}: matched forbidden runtime identifier")
    return findings


def scan_repo(repo_root: Path) -> list[str]:
    """Scan all git-tracked text files (or working tree fallback) for leaks."""
    findings: list[str] = []
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "--cached", "--others", "--exclude-standard"],
            check=True,
            capture_output=True,
            text=True,
        )
        rel_paths = [p.strip() for p in proc.stdout.splitlines() if p.strip()]
    except Exception:
        rel_paths = [
            str(p.relative_to(repo_root))
            for p in repo_root.rglob("*")
            if p.is_file() and ".git" not in p.parts and ".venv" not in p.parts and "data" not in p.parts
        ]

    for rel in rel_paths:
        p = repo_root / rel
        if not p.is_file():
            continue
        name = p.name
        if name in FORBIDDEN_FILENAMES or name.endswith(FORBIDDEN_SUFFIXES):
            findings.append(f"{rel}: forbidden sensitive file committed/tracked")
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="ignore")
        findings.extend(scan_text(text, source=rel, strict_issue_mode=False))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan repository or text payload for PII/secrets.")
    parser.add_argument("--repo", default=".", help="Repository root to scan (default: .)")
    parser.add_argument("--text", default=None, help="Strict-scan a literal Issue/PR text string")
    parser.add_argument("--stdin", action="store_true", help="Strict-scan stdin Issue/PR text")
    args = parser.parse_args(argv)

    if args.text is not None:
        findings = scan_text(args.text, source="<arg>", strict_issue_mode=True)
    elif args.stdin:
        findings = scan_text(sys.stdin.read(), source="<stdin>", strict_issue_mode=True)
    else:
        findings = scan_repo(Path(args.repo).resolve())

    if findings:
        print(f"PRIVACY CHECK FAILED ({len(findings)} finding(s)):", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print("PRIVACY CHECK PASSED (0 findings).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
