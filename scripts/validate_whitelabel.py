#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Whitelabel Security Validator — AXION Enterprise

Scans repository files for secrets and private identifiers so they never
reach a public/whitelabel branch.

Design rules (2026-12-16, after a literal denylist leaked the very values
it was meant to protect):
- NO literal secret, phone, IP, account id, e-mail or internal hostname is
  stored in this file or anywhere in the repository.
- Detection uses generic patterns (token shapes, phone/JID shapes, tailnet
  ranges, document formats) plus an optional PRIVATE denylist kept OUTSIDE
  the repository:
    * WHITELABEL_PRIVATE_DENYLIST_FILE: path to a file outside the repo
      with one forbidden literal per line (matched in memory, never
      printed), and/or
    * WHITELABEL_PRIVATE_DENYLIST_SHA256: comma/space separated SHA-256
      hex digests of forbidden literals. Candidate tokens from scanned
      files are hashed and compared; a hash does not reveal the value.
      Generate one with:
        printf '%s' 'the-literal' | sha256sum
- This validator scans ITSELF too. There is no self-exclusion.
- Violation reports print only file, line and category — never the
  matched text.
"""

import fnmatch
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Generic detection patterns: (category, regex, placeholder predicate or None)
# A match is ignored when the predicate recognises it as an obvious
# placeholder/example value.
# ---------------------------------------------------------------------------

def _digits(value):
    return re.sub(r"\D", "", value)


def _is_placeholder_number(value):
    """Repeated-digit / sequential example numbers are not real contacts."""
    d = _digits(value)
    if len(set(d)) <= 3:
        return True
    # Block-repeated examples such as 55 11 99999-8888.
    runs = [len(m.group(0)) for m in re.finditer(r"(\d)\1+", d)]
    if len(set(d)) <= 4 and runs and max(runs) >= 4:
        return True
    return any(mark in d for mark in ("999999", "000000", "12345678"))


def _is_placeholder_tailnet(value):
    # Documentation range used across the templates.
    return value.startswith("100.64.0.")


GENERIC_PATTERNS = [
    ("telegram-bot-token", r"\b\d{8,10}:[A-Za-z0-9_-]{30,}\b", None),
    ("openai-style-key", r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b", None),
    ("github-token", r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}\b", None),
    ("aws-access-key", r"\bAKIA[0-9A-Z]{16}\b", None),
    ("slack-token", r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b", None),
    ("jwt", r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", None),
    ("private-key-block", r"BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY", None),
    ("whatsapp-jid", r"\b\d{10,15}@(?:s\.whatsapp\.net|g\.us|lid)\b",
     _is_placeholder_number),
    ("br-phone-international", r"\b55\d{10,11}\b", _is_placeholder_number),
    ("tailnet-ip", r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b",
     _is_placeholder_tailnet),
    ("cpf", r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b", _is_placeholder_number),
    ("cnpj", r"\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b", _is_placeholder_number),
    ("secret-assignment",
     r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|"
     r"client[_-]?secret)\b\s*[:=]\s*[\"'][^\"'\s]{12,}[\"']",
     lambda v: any(mark in v.lower() for mark in (
         "example", "placeholder", "your-", "your_", "xxxx", "<", "changeme",
         "redacted", "os.environ", "getenv", "process.env"))),
]

# Sensitive file shapes that must never be tracked. Generic globs only —
# exact internal paths belong in the private denylist file outside the repo.
FORBIDDEN_FILE_GLOBS = [
    ".env",
    ".env.*",
    "*/.env",
    "*/.env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    "credentials.json",
    "*/credentials.json",
    "service-account*.json",
    "*/service-account*.json",
]
# Explicitly allowed templates that match a glob above.
ALLOWED_FILE_GLOBS = [
    ".env.example",
    "*/.env.example",
    ".env.sample",
    "*/.env.sample",
]

EXCLUDED_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".next",
}

BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip",
    ".gz", ".mp3", ".mp4", ".woff", ".woff2", ".ttf", ".eot", ".bin",
}

_TOKEN_RE = re.compile(r"[A-Za-z0-9@._:+\-/]{4,}")


def load_private_denylist():
    """Return (literals, sha256_digests) from outside-the-repo sources."""
    literals = []
    path = os.environ.get("WHITELABEL_PRIVATE_DENYLIST_FILE", "").strip()
    if path:
        try:
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    literals.append(line)
        except OSError:
            # A configured-but-unreadable denylist must fail closed.
            raise SystemExit(
                "WHITELABEL_PRIVATE_DENYLIST_FILE is set but unreadable; "
                "refusing to validate without it."
            )
    digests = set()
    raw = os.environ.get("WHITELABEL_PRIVATE_DENYLIST_SHA256", "")
    for item in re.split(r"[,\s]+", raw.strip()):
        if re.fullmatch(r"[0-9a-fA-F]{64}", item or ""):
            digests.add(item.lower())
    return literals, digests


def _hash_candidates(content):
    """Yield SHA-256 digests of candidate tokens and trimmed lines."""
    seen = set()
    for token in _TOKEN_RE.findall(content):
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if digest not in seen:
            seen.add(digest)
            yield digest
    for line in content.splitlines():
        stripped = line.strip().strip("\"',")
        if len(stripped) >= 4:
            digest = hashlib.sha256(stripped.encode("utf-8")).hexdigest()
            if digest not in seen:
                seen.add(digest)
                yield digest


def _is_forbidden_file(rel_path):
    if any(fnmatch.fnmatch(rel_path, glob) for glob in ALLOWED_FILE_GLOBS):
        return False
    return any(fnmatch.fnmatch(rel_path, glob) for glob in FORBIDDEN_FILE_GLOBS)


def tracked_files(repo_root):
    try:
        res = subprocess.run(
            ["git", "ls-files"], cwd=str(repo_root),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if res.returncode == 0:
            files = [f.strip() for f in res.stdout.splitlines() if f.strip()]
            if files:
                return files
    except Exception:
        pass
    found = []
    for root, dirs, names in os.walk(repo_root):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
        for name in names:
            found.append(str((Path(root) / name).relative_to(repo_root)))
    return found


def scan_repository(repo_root):
    repo_root = Path(repo_root)
    literals, digests = load_private_denylist()
    compiled = [
        (category, re.compile(pattern), predicate)
        for category, pattern, predicate in GENERIC_PATTERNS
    ]
    violations = []

    for rel_path in tracked_files(repo_root):
        rel_str = rel_path.replace(os.sep, "/")
        if any(part in EXCLUDED_DIRS for part in rel_str.split("/")):
            continue
        if _is_forbidden_file(rel_str):
            violations.append({
                "type": "forbidden-file",
                "file": rel_str,
                "category": "sensitive-file-tracked",
            })
            continue
        full_path = repo_root / rel_path
        if not full_path.is_file():
            continue
        if full_path.suffix.lower() in BINARY_EXTENSIONS:
            continue
        try:
            content = full_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            violations.append({
                "type": "read-error", "file": rel_str, "category": str(exc),
            })
            continue

        for category, pattern, predicate in compiled:
            for match in pattern.finditer(content):
                if predicate and predicate(match.group(0)):
                    continue
                violations.append({
                    "type": "pattern",
                    "file": rel_str,
                    "line": content[:match.start()].count("\n") + 1,
                    "category": category,
                })

        for literal in literals:
            start = content.find(literal)
            if start != -1:
                violations.append({
                    "type": "private-denylist",
                    "file": rel_str,
                    "line": content[:start].count("\n") + 1,
                    "category": "private-denylist-match",
                })

        if digests and digests.intersection(_hash_candidates(content)):
            violations.append({
                "type": "private-denylist-hash",
                "file": rel_str,
                "category": "private-denylist-hash-match",
            })

    return violations


def main():
    repo_root = Path(__file__).resolve().parent.parent
    violations = scan_repository(repo_root)
    if violations:
        print("=" * 70)
        print(f"WHITELABEL VALIDATION FAILED: {len(violations)} violation(s)")
        print("=" * 70)
        for violation in violations[:50]:
            location = violation["file"]
            if violation.get("line"):
                location += f":{violation['line']}"
            print(f"  {location}  [{violation['category']}]")
        if len(violations) > 50:
            print(f"  ... and {len(violations) - 50} more")
        print("=" * 70)
        sys.exit(1)
    print("Whitelabel validation passed: no secrets or private identifiers found.")
    sys.exit(0)


if __name__ == "__main__":
    main()
