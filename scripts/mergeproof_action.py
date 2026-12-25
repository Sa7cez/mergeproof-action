"""MergeProof GitHub Action runtime and deterministic PR evidence engine.

The rubric section mirrors services/mergeproof deterministic scoring: path
classification, diff churn, test ratio, risky path flags, description and
test-plan signals, a 0-10 score with transparent deductions, and one of three
verdicts. The action wrapper uses Python 3 stdlib only, reads PR metadata and
file listings from api.github.com through a strict allowlist, and never fetches
or uploads source code, patches, or diffs.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RUBRIC_VERSION = "1.0"
ENGINE_NAME = "deterministic-v1"
SCORE_MAX = 10
VERDICTS = ("MERGE_READY", "NEEDS_HUMAN_REVIEW", "HIGH_RISK_CHANGES")

CATEGORY_ORDER = (
    "test",
    "docs",
    "source",
    "lockfile",
    "dependency",
    "migration",
    "ci",
    "infra",
    "auth",
    "secret_risk",
    "binary",
    "generated",
)

CATEGORY_META: dict[str, dict[str, str]] = {
    "test": {"label": "Tests", "severity": "info"},
    "docs": {"label": "Docs", "severity": "info"},
    "source": {"label": "Source", "severity": "info"},
    "lockfile": {"label": "Lockfiles", "severity": "review"},
    "dependency": {"label": "Dependencies", "severity": "review"},
    "migration": {"label": "Migrations", "severity": "high"},
    "ci": {"label": "CI / workflows", "severity": "high"},
    "infra": {"label": "Infra / deploy", "severity": "high"},
    "auth": {"label": "Auth / sessions", "severity": "high"},
    "secret_risk": {"label": "Secret-pattern files", "severity": "high"},
    "binary": {"label": "Binary files", "severity": "review"},
    "generated": {"label": "Generated files", "severity": "review"},
}

HIGH_RISK_CATEGORIES = ("migration", "ci", "infra", "auth", "secret_risk")
REVIEW_CATEGORIES = ("lockfile", "dependency", "binary", "generated")

_TEST_DIR_RE = re.compile(
    r"(^|/)(tests?|__tests__|specs?|e2e|testing)(/|$)", re.IGNORECASE
)
_TEST_FILE_RE = re.compile(
    r"(^|/)("
    r"test_[^/]+\.py"
    r"|[^/]+_test\.(py|go|rs|rb|js|ts)"
    r"|[^/]+\.(test|spec)\.(js|jsx|ts|tsx|mjs|cjs)"
    r"|[^/]+Test\.(java|kt)"
    r"|[^/]+_spec\.rb"
    r"|[^/]+\.snap"
    r")$",
    re.IGNORECASE,
)

_LOCKFILE_NAMES = frozenset(
    {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lock",
        "bun.lockb",
        "poetry.lock",
        "pipfile.lock",
        "uv.lock",
        "cargo.lock",
        "go.sum",
        "gemfile.lock",
        "composer.lock",
        "pubspec.lock",
        "flake.lock",
        "mix.lock",
        "podfile.lock",
        "packages.lock.json",
        "paket.lock",
        "gradle.lockfile",
    }
)

_DEPENDENCY_NAMES = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "pipfile",
        "go.mod",
        "cargo.toml",
        "gemfile",
        "composer.json",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "setup.py",
        "setup.cfg",
        "environment.yml",
        "environment.yaml",
        "conda.yaml",
        "pubspec.yaml",
        "package.swift",
    }
)
_DEPENDENCY_RE = re.compile(r"^requirements[^/]*\.txt$", re.IGNORECASE)
_DEPENDENCY_SUFFIXES = (".csproj", ".fsproj", ".vbproj")

_DOC_EXTENSIONS = frozenset({".md", ".mdx", ".rst", ".adoc", ".txt"})
_DOC_BASENAMES = frozenset(
    {
        "readme",
        "license",
        "licence",
        "changelog",
        "changes",
        "contributing",
        "code_of_conduct",
        "security",
        "notice",
        "authors",
    }
)

_CODE_EXTENSIONS = frozenset(
    {
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".kts",
        ".rb",
        ".php",
        ".cs",
        ".c",
        ".cc",
        ".cpp",
        ".hpp",
        ".h",
        ".swift",
        ".m",
        ".mm",
        ".scala",
        ".sh",
        ".bash",
        ".zsh",
        ".sql",
        ".html",
        ".css",
        ".scss",
        ".sass",
        ".less",
        ".vue",
        ".svelte",
        ".lua",
        ".r",
        ".dart",
        ".ex",
        ".exs",
        ".erl",
        ".clj",
        ".hs",
        ".ml",
        ".fs",
        ".fsx",
        ".zig",
        ".nim",
    }
)

_BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".bmp",
        ".tiff",
        ".tif",
        ".psd",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".mp3",
        ".mp4",
        ".mov",
        ".avi",
        ".mkv",
        ".wav",
        ".ogg",
        ".flac",
        ".wasm",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".bin",
        ".o",
        ".a",
        ".class",
        ".jar",
        ".war",
        ".pyc",
        ".pyo",
        ".sqlite",
        ".sqlite3",
        ".db",
        ".parquet",
        ".arrow",
        ".onnx",
        ".pt",
        ".pth",
        ".safetensors",
        ".ckpt",
    }
)

_MIGRATION_DIR_RE = re.compile(
    r"(^|/)(migrations?|alembic|db/migrate)(/|$)", re.IGNORECASE
)
_MIGRATION_FILE_RE = re.compile(
    r"(^|/)[^/]*(migration|migrate)[^/]*\.(py|js|ts|tsx|sql|rb|go|php|java|kt|cs)$",
    re.IGNORECASE,
)

_CI_DIR_RE = re.compile(
    r"(^|/)(\.github/workflows|\.github/actions|\.circleci|\.buildkite|"
    r"\.woodpecker|ci)(/|$)",
    re.IGNORECASE,
)
_CI_NAMES = frozenset(
    {
        ".gitlab-ci.yml",
        "jenkinsfile",
        "azure-pipelines.yml",
        ".travis.yml",
        "appveyor.yml",
        "bitbucket-pipelines.yml",
        ".drone.yml",
        "buildkite.yml",
        "codecov.yml",
        ".github/dependabot.yml",
        ".github/dependabot.yaml",
    }
)

_INFRA_DIR_RE = re.compile(
    r"(^|/)(infra|infrastructure|terraform|k8s|kubernetes|helm|charts|"
    r"deploy|deployments|ansible|ops|systemd)(/|$)",
    re.IGNORECASE,
)
_INFRA_NAMES = frozenset(
    {
        "dockerfile",
        "procfile",
        "caddyfile",
        "fly.toml",
        "vercel.json",
        "netlify.toml",
        "render.yaml",
        "railway.json",
        "nginx.conf",
    }
)

_AUTH_DIR_SEGMENTS = frozenset(
    {
        "auth",
        "oauth",
        "oauth2",
        "authentication",
        "authorization",
        "login",
        "logout",
        "session",
        "sessions",
        "rbac",
        "acl",
        "iam",
        "permissions",
        "permission",
        "security",
        "sso",
        "saml",
        "identity",
    }
)
_AUTH_NAME_RE = re.compile(
    r"(^|[-_.])(auth|authentication|authorization|oauth2?|login|logout|"
    r"session|sessions|rbac|acl|iam|permissions?|passwd|password|passwords|"
    r"sso|saml|jwt|csrf)([-_.]|$)",
    re.IGNORECASE,
)

_SECRET_DIR_SEGMENTS = frozenset({".ssh", "secrets", ".secrets"})
_SECRET_NAME_RE = re.compile(
    r"^(\.env(\..*)?|\.npmrc|\.pypirc|\.netrc|\.htpasswd|"
    r"id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|htpasswd|"
    r"credentials(\..*)?|secrets?(\..*)?|service-account[^/]*\.json)$"
    r"|\.(pem|key|p12|pfx|jks|keystore|kdbx)$",
    re.IGNORECASE,
)

_GENERATED_DIR_SEGMENTS = frozenset(
    {
        "dist",
        "build",
        "node_modules",
        "vendor",
        "coverage",
        ".next",
        ".nuxt",
        ".output",
        "generated",
        "__generated__",
        "__snapshots__",
    }
)
_GENERATED_NAME_RE = re.compile(
    r"(\.min\.(js|css)|\.map|\.pb\.go|_pb2\.py|\.generated\.[^/]+|"
    r"[-_.]generated\.[^/]+)$",
    re.IGNORECASE,
)

_TEST_PLAN_RE = re.compile(
    r"(?im)(?:^|\n)\s{0,3}#{1,6}\s*(?:test plan|testing|how to test|"
    r"verification|test steps|qa)\b"
    r"|\b(?:test plan|how to (?:test|verify)|test steps|verification steps|"
    r"manual test(?:ing)?|tested (?:locally|manually|with)|ran (?:the )?tests?|"
    r"automated tests?|unit tests?|pytest|npm test|pnpm test|yarn test|"
    r"go test|cargo test|make test)\b"
)

def _normalize_path(filename: str) -> str:
    return filename.replace("\\", "/").strip().lower()


def _split_path(filename: str) -> tuple[str, str]:
    lower = _normalize_path(filename)
    parts = lower.split("/")
    return lower, parts[-1]


def _is_test(lower: str, base: str) -> bool:
    return bool(_TEST_DIR_RE.search(lower) or _TEST_FILE_RE.search(lower))


def _is_lockfile(base: str) -> bool:
    return base in _LOCKFILE_NAMES


def _is_dependency(base: str) -> bool:
    if base in _DEPENDENCY_NAMES:
        return True
    if _DEPENDENCY_RE.fullmatch(base):
        return True
    return base.endswith(_DEPENDENCY_SUFFIXES)


def _is_docs(lower: str, base: str) -> bool:
    parts = lower.split("/")
    if any(part in {"docs", "doc", "documentation"} for part in parts[:-1]):
        return True
    if "." in base:
        stem, ext = base.rsplit(".", 1)
        if f".{ext}" in _DOC_EXTENSIONS:
            return True
    else:
        stem = base
    return stem in _DOC_BASENAMES


def _is_secret_risk(lower: str, base: str) -> bool:
    parts = lower.split("/")[:-1]
    if any(part in _SECRET_DIR_SEGMENTS for part in parts):
        return True
    return bool(_SECRET_NAME_RE.search(base))


def _is_migration(lower: str) -> bool:
    return bool(
        _MIGRATION_DIR_RE.search(lower) or _MIGRATION_FILE_RE.search(lower)
    )


def _is_ci(lower: str, base: str) -> bool:
    return bool(_CI_DIR_RE.search(lower) or base in _CI_NAMES)


def _is_infra(lower: str, base: str) -> bool:
    if base == "dockerfile" or base.startswith("dockerfile."):
        return True
    if base in _INFRA_NAMES:
        return True
    if (base.startswith("docker-compose") or base.startswith("compose")) and (
        base.endswith(".yml") or base.endswith(".yaml")
    ):
        return True
    if lower.endswith((".tf", ".tfvars", ".hcl")):
        return True
    return bool(_INFRA_DIR_RE.search(lower))


def _is_auth(lower: str, base: str) -> bool:
    parts = lower.split("/")
    if any(part in _AUTH_DIR_SEGMENTS for part in parts[:-1]):
        return True
    stem = base.rsplit(".", 1)[0]
    if base in _AUTH_DIR_SEGMENTS or stem in _AUTH_DIR_SEGMENTS:
        return True
    return bool(_AUTH_NAME_RE.search(stem))


def _is_generated(lower: str, base: str) -> bool:
    parts = lower.split("/")
    if any(part in _GENERATED_DIR_SEGMENTS for part in parts[:-1]):
        return True
    return bool(_GENERATED_NAME_RE.search(base))


def _is_binary(base: str) -> bool:
    return any(base.endswith(ext) for ext in _BINARY_EXTENSIONS)


def _is_source(base: str) -> bool:
    return any(base.endswith(ext) for ext in _CODE_EXTENSIONS)


def classify_file(filename: str) -> list[str]:
    """Return deterministic category codes for a repo-relative path.

    Precedence keeps docs and tests from being double-counted as risky source:
    lockfile/dependency/test/docs are classified early; remaining files can be
    flagged by several risk categories and code files also count as source.
    """
    lower, base = _split_path(filename)
    if not base:
        return []
    if _is_lockfile(base):
        return ["lockfile"]
    if _is_dependency(base):
        return ["dependency"]
    if _is_test(lower, base):
        return ["test"]
    if _is_docs(lower, base):
        return ["docs"]

    found: set[str] = set()
    if _is_generated(lower, base):
        found.add("generated")
        if _is_secret_risk(lower, base):
            found.add("secret_risk")
        return [code for code in CATEGORY_ORDER if code in found]
    if _is_secret_risk(lower, base):
        found.add("secret_risk")
    if _is_migration(lower):
        found.add("migration")
    if _is_ci(lower, base):
        found.add("ci")
    if _is_infra(lower, base):
        found.add("infra")
    if _is_auth(lower, base):
        found.add("auth")
    if _is_binary(base):
        found.add("binary")
    if _is_source(base) and not (
        found & {"migration", "ci", "infra", "binary"}
    ):
        found.add("source")
    return [code for code in CATEGORY_ORDER if code in found]


def _clean_body(body: str) -> str:
    return re.sub(r"\s+", " ", body).strip()


def ratio_pct(numerator: int, denominator: int) -> float:
    """One-decimal percentage with deterministic half-up rounding."""
    if denominator <= 0 or numerator <= 0:
        return 0.0
    tenths = (numerator * 1000 * 2 + denominator) // (2 * denominator)
    return tenths / 10.0


def detect_test_plan(body: str) -> bool:
    return bool(_TEST_PLAN_RE.search(body or ""))


HIGH_RISK_REASONS = {
    "migration": "Database migration files changed",
    "ci": "CI or workflow files changed",
    "infra": "Infrastructure or deploy files changed",
    "auth": "Auth or session files changed",
    "secret_risk": "Secret-pattern filename changed",
}


def evaluate_pr(normalized: dict[str, Any]) -> dict[str, Any]:
    """Compute the deterministic evidence receipt for a normalized PR."""
    raw_files = normalized.get("files") or []
    enriched_files: list[dict[str, Any]] = []
    counts = {code: 0 for code in CATEGORY_ORDER}
    sum_additions = 0
    sum_deletions = 0
    test_lines_added = 0
    test_churn = 0
    test_files_added = 0
    test_files_modified = 0
    test_files_removed = 0

    for item in raw_files:
        filename = str(item["filename"])
        additions = int(item.get("additions", 0))
        deletions = int(item.get("deletions", 0))
        changes = additions + deletions
        categories = classify_file(filename)
        status = str(item.get("status") or "modified")
        for code in categories:
            counts[code] += 1
        if "test" in categories:
            test_lines_added += additions
            test_churn += changes
            if status == "added":
                test_files_added += 1
            elif status == "removed":
                test_files_removed += 1
            else:
                test_files_modified += 1
        severity = "info"
        for code in categories:
            candidate = CATEGORY_META[code]["severity"]
            if candidate == "high":
                severity = "high"
                break
            if candidate == "review":
                severity = "review"
        enriched_files.append(
            {
                "filename": filename,
                "additions": additions,
                "deletions": deletions,
                "changes": changes,
                "status": status,
                "previous_filename": item.get("previous_filename"),
                "categories": categories,
                "risk_level": severity,
            }
        )
        sum_additions += additions
        sum_deletions += deletions

    reported_changed = normalized.get("reported_changed_files")
    reported_additions = normalized.get("reported_additions")
    reported_deletions = normalized.get("reported_deletions")
    files_truncated = bool(normalized.get("files_truncated")) or (
        isinstance(reported_changed, int) and reported_changed > len(raw_files)
    )
    if files_truncated:
        additions = (
            reported_additions
            if isinstance(reported_additions, int) and reported_additions >= 0
            else sum_additions
        )
        deletions = (
            reported_deletions
            if isinstance(reported_deletions, int) and reported_deletions >= 0
            else sum_deletions
        )
        changed_files = (
            reported_changed
            if isinstance(reported_changed, int) and reported_changed >= len(raw_files)
            else len(raw_files)
        )
    else:
        additions = sum_additions
        deletions = sum_deletions
        changed_files = len(raw_files)
    total_churn = additions + deletions

    body = str(normalized.get("body") or "")
    cleaned_body = _clean_body(body)
    description_chars = len(cleaned_body)
    description_present = description_chars >= 20
    test_plan_present = detect_test_plan(body)

    test_file_ratio_pct = ratio_pct(counts["test"], changed_files)
    test_churn_ratio_pct = ratio_pct(test_churn, total_churn)
    docs_only = changed_files > 0 and counts["docs"] == changed_files
    has_source = counts["source"] > 0
    has_tests = counts["test"] > 0
    low_test_share = (
        has_source
        and has_tests
        and total_churn >= 150
        and test_churn * 100 < total_churn * 10
    )

    flags = [
        {
            "code": code,
            "label": CATEGORY_META[code]["label"],
            "severity": CATEGORY_META[code]["severity"],
            "count": counts[code],
            "present": counts[code] > 0,
        }
        for code in CATEGORY_ORDER
    ]

    deductions: list[dict[str, Any]] = []

    def add(code: str, label: str, points: int, detail: str) -> None:
        deductions.append(
            {"code": code, "label": label, "points": points, "detail": detail}
        )

    if total_churn > 1000:
        add("churn_large", "Large diff", 3, f"{total_churn:,} changed lines (> 1,000)")
    elif total_churn > 400:
        add(
            "churn_medium_large",
            "Large diff",
            2,
            f"{total_churn:,} changed lines (401–1,000)",
        )
    elif total_churn > 100:
        add(
            "churn_moderate",
            "Moderate diff",
            1,
            f"{total_churn:,} changed lines (101–400)",
        )

    if changed_files > 50:
        add(
            "fanout_large",
            "Wide file fan-out",
            2,
            f"{changed_files} files changed (> 50)",
        )
    elif changed_files > 20:
        add(
            "fanout_moderate",
            "Moderate file fan-out",
            1,
            f"{changed_files} files changed (21–50)",
        )

    if has_source and not has_tests:
        add(
            "no_tests_for_source",
            "No tests changed",
            3,
            "Source files changed with no test files in the pull request",
        )
    elif low_test_share:
        add(
            "low_test_share",
            "Thin test share",
            1,
            f"Tests are {test_churn_ratio_pct:.1f}% of changed lines (< 10%)",
        )

    if not description_present:
        add(
            "missing_description",
            "Missing pull request description",
            1,
            "Description is empty or under 20 characters",
        )
    if not test_plan_present:
        add(
            "missing_test_plan",
            "No test plan found",
            1,
            "No test-plan or verification phrase in the pull request description",
        )

    if counts["lockfile"] > 0 or counts["dependency"] > 0:
        add(
            "dependency_change",
            "Dependency or lockfile change",
            1,
            f"{counts['dependency']} manifest(s), {counts['lockfile']} lockfile(s)",
        )

    if counts["migration"] > 0:
        add("migrations", "Database migrations", 2, f"{counts['migration']} migration file(s)")
    if counts["ci"] > 0:
        add("ci_workflow", "CI / workflow changes", 2, f"{counts['ci']} CI or workflow file(s)")
    if counts["infra"] > 0:
        add("infra", "Infra / deploy changes", 2, f"{counts['infra']} infrastructure file(s)")
    if counts["auth"] > 0:
        add("auth", "Auth / session changes", 2, f"{counts['auth']} auth or session file(s)")
    if counts["secret_risk"] > 0:
        add(
            "secret_pattern",
            "Secret-pattern files",
            4,
            f"{counts['secret_risk']} file(s) matching secret or credential patterns",
        )
    if counts["binary"] > 0:
        add("binary_files", "Binary files", 2, f"{counts['binary']} binary file(s)")
    if counts["generated"] > 0:
        add(
            "generated_files",
            "Generated files",
            1,
            f"{counts['generated']} generated file(s)",
        )
    if files_truncated:
        reported = reported_changed if isinstance(reported_changed, int) else len(raw_files)
        add(
            "file_list_truncated",
            "File list truncated",
            1,
            f"Analyzed {len(raw_files)} of {reported} reported files",
        )

    total_penalty = sum(int(item["points"]) for item in deductions)
    score = max(0, SCORE_MAX - total_penalty)

    high_present = [code for code in HIGH_RISK_CATEGORIES if counts[code] > 0]
    reasons: list[str] = []
    if high_present or score <= 4:
        verdict = "HIGH_RISK_CHANGES"
        reasons = [HIGH_RISK_REASONS[code] for code in high_present]
        if score <= 4:
            reasons.append(f"Deterministic score is {score}/10 (at or below 4)")
    else:
        blockers: list[str] = []
        if counts["lockfile"] > 0 or counts["dependency"] > 0:
            blockers.append("Dependency or lockfile changed")
        if counts["binary"] > 0:
            blockers.append("Binary files changed")
        if counts["generated"] > 0:
            blockers.append("Generated files changed")
        if changed_files > 50:
            blockers.append("File fan-out above 50 files")
        if files_truncated:
            blockers.append("File list was truncated")
        if not description_present:
            blockers.append("Pull request description is missing or under 20 characters")
        if not test_plan_present:
            blockers.append("No test plan or verification phrase found in the description")
        if has_source and not has_tests:
            blockers.append("Source files changed without test files")
        elif low_test_share:
            blockers.append("Test share is under 10% of a non-trivial diff")
        if score < 8:
            blockers.append(f"Deterministic score is {score}/10 (below 8)")
        if blockers:
            verdict = "NEEDS_HUMAN_REVIEW"
            reasons = blockers
        else:
            verdict = "MERGE_READY"
            if docs_only:
                reasons.append("Docs-only change")
            else:
                reasons.append("No high-risk path flags")
            reasons.append("Pull request description and test plan present")
            reasons.append(f"Deterministic score is {score}/10")

    stats = {
        "files_changed": changed_files,
        "additions": additions,
        "deletions": deletions,
        "total_churn": total_churn,
        "source_files": counts["source"],
        "test_files": counts["test"],
        "test_files_added": test_files_added,
        "test_files_modified": test_files_modified,
        "test_files_removed": test_files_removed,
        "test_lines_added": test_lines_added,
        "test_churn": test_churn,
        "test_file_ratio_pct": test_file_ratio_pct,
        "test_churn_ratio_pct": test_churn_ratio_pct,
        "docs_files": counts["docs"],
        "lockfile_files": counts["lockfile"],
        "dependency_files": counts["dependency"],
        "migration_files": counts["migration"],
        "ci_files": counts["ci"],
        "infra_files": counts["infra"],
        "auth_files": counts["auth"],
        "secret_files": counts["secret_risk"],
        "binary_files": counts["binary"],
        "generated_files": counts["generated"],
        "reported_changed_files": (
            reported_changed if isinstance(reported_changed, int) else None
        ),
        "files_truncated": files_truncated,
        "docs_only": docs_only,
    }
    signals = {
        "has_description": description_present,
        "description_chars": description_chars,
        "has_test_plan": test_plan_present,
        "has_tests": has_tests,
        "has_source_changes": has_source,
        "has_dependency_changes": counts["dependency"] > 0 or counts["lockfile"] > 0,
        "has_lockfile_changes": counts["lockfile"] > 0,
        "has_migrations": counts["migration"] > 0,
        "has_ci_changes": counts["ci"] > 0,
        "has_infra_changes": counts["infra"] > 0,
        "has_auth_changes": counts["auth"] > 0,
        "has_secret_risk": counts["secret_risk"] > 0,
        "has_binary_files": counts["binary"] > 0,
        "has_generated_files": counts["generated"] > 0,
        "docs_only": docs_only,
    }
    return {
        "title": normalized.get("title") or "Untitled pull request",
        "repo": normalized.get("repo"),
        "pr_number": normalized.get("pr_number"),
        "pr_url": normalized.get("pr_url"),
        "author": normalized.get("author"),
        "verdict": verdict,
        "score": score,
        "score_max": SCORE_MAX,
        "rubric_version": RUBRIC_VERSION,
        "engine": ENGINE_NAME,
        "verdict_reasons": reasons,
        "stats": stats,
        "signals": signals,
        "flags": flags,
        "deductions": deductions,
        "files": enriched_files,
        "description_present": description_present,
        "description_chars": description_chars,
        "test_plan_present": test_plan_present,
    }


# ---------------------------------------------------------------------------
# GitHub Action runtime (Python 3 stdlib only)
# ---------------------------------------------------------------------------

ACTION_NAME = "MergeProof PR Gate"
SERVICE_BASE_URL = "https://mergeproof.kasumi-lab.duckdns.org"
API_BASE = "https://api.github.com"
GITHUB_API_BASE = API_BASE
RECEIPTS_API_URL = f"{SERVICE_BASE_URL}/api/receipts"
ALLOWED_HOSTS = frozenset({"api.github.com"})
MERGE_PROOF_HOST = "mergeproof.kasumi-lab.duckdns.org"
MERGE_PROOF_ALLOWED_HOSTS = frozenset({MERGE_PROOF_HOST})
ACTION_MARKER = "<!-- mergeproof-action -->"
PER_PAGE = 100
MAX_PAGES = 3
MAX_FILES = 300
MAX_RESPONSE_BYTES = 5_000_000
REQUEST_TIMEOUT_SECONDS = 20.0
USER_AGENT = "MergeProof-Action/0.1"
MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 50_000
MAX_TEXT_FIELD_CHARS = 100_000
MAX_FILENAME_CHARS = 300
MAX_COUNT = 10_000_000

ALLOWED_STATUSES = frozenset(
    {"added", "removed", "modified", "renamed", "copied", "changed", "unchanged"}
)
_REPO_REF_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]+")
_LABEL_RE = re.compile(r"\s+")
_SLUG_RE = re.compile(r"^[a-z0-9]{10,16}$")


class ActionError(RuntimeError):
    """Typed, user-facing error for the action runtime."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "action_error",
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirects so allowlisted requests never leave their host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


_OPENER: Any = None


def _get_opener() -> Any:
    global _OPENER
    if _OPENER is None:
        _OPENER = urllib.request.build_opener(_NoRedirectHandler())
    return _OPENER


def _open_request(request: urllib.request.Request, timeout: float) -> Any:
    return _get_opener().open(request, timeout=timeout)


def is_allowed_outbound_url(url: str) -> bool:
    """Strict allowlist for GitHub REST requests: https://api.github.com/repos/..."""
    if not isinstance(url, str) or not url or len(url) > 2000:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() != "https":
        return False
    if (parts.hostname or "").lower() not in ALLOWED_HOSTS:
        return False
    if parts.username or parts.password or parts.port:
        return False
    if parts.fragment:
        return False
    if not parts.path.startswith("/repos/"):
        return False
    return True


def is_allowed_mergeproof_url(url: str) -> bool:
    """Allow only the exact MergeProof receipts endpoint over HTTPS."""
    if not isinstance(url, str) or len(url) > 500:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() != "https":
        return False
    if (parts.hostname or "").lower() not in MERGE_PROOF_ALLOWED_HOSTS:
        return False
    if parts.username or parts.password or parts.port:
        return False
    if parts.query or parts.fragment:
        return False
    return parts.path == "/api/receipts"


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def http_json(
    method: str,
    url: str,
    *,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
    validator: Callable[[str], bool] = is_allowed_outbound_url,
) -> Any:
    """Small JSON over HTTPS helper with allowlist and no redirects."""
    if not validator(url):
        raise ActionError(
            "Blocked outbound URL outside the allowlist.", code="blocked_url"
        )
    request_headers: dict[str, str] = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if headers:
        request_headers.update(headers)
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        request_headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(
        url, data=data, method=method.upper(), headers=request_headers
    )
    try:
        with _open_request(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            status_int = int(status)
            if not 200 <= status_int < 300:
                raise ActionError(
                    f"Unexpected HTTP status {status_int}.",
                    code="http_error",
                    status=status_int,
                )
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ActionError(
                    "Remote API response is too large.", code="response_too_large"
                )
            if not raw.strip():
                return None
            try:
                return json.loads(
                    raw.decode("utf-8"), parse_constant=_reject_json_constant
                )
            except (UnicodeDecodeError, ValueError) as exc:
                raise ActionError(
                    "Remote API response was not valid JSON.", code="invalid_json"
                ) from exc
    except ActionError:
        raise
    except urllib.error.HTTPError as exc:
        status_code = int(getattr(exc, "code", 0) or 0)
        if 300 <= status_code < 400:
            raise ActionError(
                "Redirects are blocked for outbound requests.",
                code="redirect_blocked",
                status=status_code,
            ) from exc
        message = ""
        try:
            raw_error = exc.read(2000)
            if raw_error:
                parsed = json.loads(raw_error.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
                    message = _LABEL_RE.sub(
                        " ", _CONTROL_RE.sub(" ", parsed["message"])
                    ).strip()[:200]
        except Exception:
            message = ""
        detail = f"HTTP {status_code}" + (f": {message}" if message else "")
        raise ActionError(
            f"Remote API request failed ({detail}).",
            code="http_error",
            status=status_code,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ActionError(
            "Could not reach the remote API.", code="network_error"
        ) from exc


# ---------------------------------------------------------------------------
# Inputs and event parsing
# ---------------------------------------------------------------------------


def _parse_bool(value: str | None, *, default: bool, name: str) -> bool:
    if value is None:
        return default
    cleaned = value.strip().lower()
    if not cleaned:
        return default
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    raise ActionError(f"Input {name} must be true or false.", code="invalid_input")


def _parse_min_score(value: str | None) -> int:
    if value is None or not value.strip():
        return 0
    try:
        score = int(value.strip())
    except ValueError as exc:
        raise ActionError(
            "Input min-score must be an integer from 0 to 10.",
            code="invalid_input",
        ) from exc
    if score < 0 or score > 10:
        raise ActionError(
            "Input min-score must be an integer from 0 to 10.",
            code="invalid_input",
        )
    return score


@dataclass(frozen=True)
class ActionConfig:
    credential: str
    repository: str
    event_path: str
    min_score: int
    fail_on_high_risk: bool
    publish_card: bool
    comment_on_pr: bool
    output_path: str
    summary_path: str


def load_config(env: Mapping[str, str]) -> ActionConfig:
    repository = (env.get("GITHUB_REPOSITORY") or "").strip()
    if not repository:
        raise ActionError("GITHUB_REPOSITORY is required.", code="invalid_input")
    event_path = (env.get("GITHUB_EVENT_PATH") or "").strip()
    if not event_path:
        raise ActionError("GITHUB_EVENT_PATH is required.", code="invalid_input")
    credential = (
        env.get("GITHUB_TOKEN") or env.get("INPUT_GITHUB_TOKEN") or ""
    ).strip()
    return ActionConfig(
        credential=credential,
        repository=repository,
        event_path=event_path,
        min_score=_parse_min_score(env.get("INPUT_MIN_SCORE")),
        fail_on_high_risk=_parse_bool(
            env.get("INPUT_FAIL_ON_HIGH_RISK"),
            default=False,
            name="fail-on-high-risk",
        ),
        publish_card=_parse_bool(
            env.get("INPUT_PUBLISH_CARD"), default=False, name="publish-card"
        ),
        comment_on_pr=_parse_bool(
            env.get("INPUT_COMMENT_ON_PR"), default=True, name="comment-on-pr"
        ),
        output_path=(env.get("GITHUB_OUTPUT") or "").strip(),
        summary_path=(env.get("GITHUB_STEP_SUMMARY") or "").strip(),
    )


def parse_repository(value: str) -> tuple[str, str]:
    cleaned = _LABEL_RE.sub(" ", _CONTROL_RE.sub(" ", value or "")).strip()
    if not _REPO_REF_RE.fullmatch(cleaned):
        raise ActionError(
            "GITHUB_REPOSITORY must look like owner/repo.", code="invalid_input"
        )
    owner, repo = cleaned.split("/", 1)
    for part in (owner, repo):
        if part in {".", ".."} or ".." in part:
            raise ActionError("GITHUB_REPOSITORY is not valid.", code="invalid_input")
    return owner, repo


def load_event(event_path: str) -> Any:
    try:
        raw = Path(event_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ActionError(
            "Could not read GITHUB_EVENT_PATH.", code="invalid_event"
        ) from exc
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except ValueError as exc:
        raise ActionError(
            "GITHUB_EVENT_PATH is not valid JSON.", code="invalid_event"
        ) from exc


def extract_pr_number(event: Any) -> int:
    candidates: list[Any] = []
    if isinstance(event, dict):
        pull_request = event.get("pull_request")
        if isinstance(pull_request, dict):
            candidates.append(pull_request.get("number"))
        candidates.append(event.get("number"))
        issue = event.get("issue")
        if isinstance(issue, dict):
            candidates.append(issue.get("number"))
    for candidate in candidates:
        if (
            isinstance(candidate, int)
            and not isinstance(candidate, bool)
            and 1 <= candidate <= 1_000_000_000
        ):
            return candidate
    raise ActionError(
        "Could not find a pull request number in GITHUB_EVENT_PATH.",
        code="invalid_event",
    )


# ---------------------------------------------------------------------------
# PR normalization (metadata and file-list fields only)
# ---------------------------------------------------------------------------


def _sanitize_label(value: Any, field: str, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ActionError(f"{field} is required.", code="invalid_pr")
        return None
    if not isinstance(value, str):
        raise ActionError(f"{field} must be a string.", code="invalid_pr")
    if len(value) > MAX_TEXT_FIELD_CHARS:
        raise ActionError(f"{field} is too long.", code="invalid_pr")
    cleaned = _LABEL_RE.sub(" ", _CONTROL_RE.sub(" ", value)).strip()
    if not cleaned:
        if required:
            raise ActionError(f"{field} must not be blank.", code="invalid_pr")
        return None
    if len(cleaned) > MAX_TITLE_CHARS:
        cleaned = cleaned[:MAX_TITLE_CHARS].rstrip()
    return cleaned


def _sanitize_body(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ActionError("body must be a string.", code="invalid_pr")
    return _CONTROL_RE.sub(" ", value)[:MAX_BODY_CHARS]


def _sanitize_count(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ActionError(f"{field} must be a non-negative integer.", code="invalid_pr")
    if value < 0 or value > MAX_COUNT:
        raise ActionError(f"{field} is out of range.", code="invalid_pr")
    return value


def _sanitize_optional_count(value: Any, field: str) -> int | None:
    if value is None:
        return None
    return _sanitize_count(value, field)


def _sanitize_filename(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ActionError(f"{field} must be a string.", code="invalid_pr")
    if len(value) > MAX_TEXT_FIELD_CHARS:
        raise ActionError(f"{field} is too long.", code="invalid_pr")
    cleaned = _CONTROL_RE.sub("", value).strip().replace("\\", "/")
    while cleaned.startswith("/"):
        cleaned = cleaned[1:]
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = _LABEL_RE.sub(" ", cleaned)
    if not cleaned:
        raise ActionError(f"{field} must not be blank.", code="invalid_pr")
    if len(cleaned) > MAX_FILENAME_CHARS:
        raise ActionError(f"{field} is too long.", code="invalid_pr")
    if cleaned in {".", ".."} or "/../" in f"/{cleaned}/":
        raise ActionError(
            f"{field} must not contain parent directory segments.",
            code="invalid_pr",
        )
    return cleaned


def _sanitize_status(value: Any, field: str) -> str:
    if value is None:
        return "modified"
    if not isinstance(value, str):
        raise ActionError(f"{field} must be a string.", code="invalid_pr")
    cleaned = _LABEL_RE.sub(" ", _CONTROL_RE.sub(" ", value)).strip().lower()
    if not cleaned:
        return "modified"
    if cleaned not in ALLOWED_STATUSES:
        return "modified"
    return cleaned


def _extract_author(pull: dict[str, Any]) -> str | None:
    raw: Any = None
    user = pull.get("user")
    if isinstance(user, dict):
        raw = user.get("login")
    if raw is None:
        author = pull.get("author")
        if isinstance(author, dict):
            raw = author.get("login")
        else:
            raw = author
    if not isinstance(raw, str):
        return None
    cleaned = _LABEL_RE.sub(" ", _CONTROL_RE.sub(" ", raw)).strip().lstrip("@")
    if not cleaned:
        return None
    return cleaned[:100]


def build_normalized_pr(
    *,
    owner: str,
    repo: str,
    number: int,
    pull: dict[str, Any],
    raw_files: list[dict[str, Any]],
    files_truncated: bool = False,
) -> dict[str, Any]:
    """Map GitHub REST metadata and file listings into the scoring input shape.

    Only metadata and file-list fields are read. Fields such as patch, diff,
    blob contents, or repository content are never carried forward.
    """
    if not isinstance(pull, dict):
        raise ActionError(
            "GitHub pull request response must be a JSON object.", code="invalid_pr"
        )
    if not isinstance(raw_files, list):
        raise ActionError(
            "GitHub pull request files response must be a JSON array.",
            code="invalid_pr",
        )
    title = _sanitize_label(pull.get("title"), "title", required=True)
    assert title is not None
    body = _sanitize_body(pull.get("body"))
    author = _extract_author(pull)
    reported_additions = _sanitize_optional_count(pull.get("additions"), "additions")
    reported_deletions = _sanitize_optional_count(pull.get("deletions"), "deletions")
    reported_changed = _sanitize_optional_count(
        pull.get("changed_files"), "changed_files"
    )
    if reported_changed is None:
        reported_changed = _sanitize_optional_count(
            pull.get("files_changed"), "files_changed"
        )

    truncated = bool(files_truncated) or len(raw_files) > MAX_FILES
    files: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_files[:MAX_FILES]):
        prefix = f"files[{index}]"
        if not isinstance(raw, dict):
            raise ActionError(f"{prefix} must be an object.", code="invalid_pr")
        filename = _sanitize_filename(raw.get("filename"), f"{prefix}.filename")
        additions_value = raw.get("additions")
        additions = (
            0
            if additions_value is None
            else _sanitize_count(additions_value, f"{prefix}.additions")
        )
        deletions_value = raw.get("deletions")
        deletions = (
            0
            if deletions_value is None
            else _sanitize_count(deletions_value, f"{prefix}.deletions")
        )
        changes_value = raw.get("changes")
        if changes_value is not None:
            _sanitize_count(changes_value, f"{prefix}.changes")
        status = _sanitize_status(raw.get("status"), f"{prefix}.status")
        previous_raw = raw.get("previous_filename")
        previous_filename = (
            _sanitize_filename(previous_raw, f"{prefix}.previous_filename")
            if previous_raw is not None
            else None
        )
        files.append(
            {
                "filename": filename,
                "additions": additions,
                "deletions": deletions,
                "status": status,
                "previous_filename": previous_filename,
            }
        )

    repo_ref = f"{owner}/{repo}"
    pr_url = f"https://github.com/{repo_ref}/pull/{number}"
    if isinstance(reported_changed, int) and reported_changed > len(files):
        truncated = True
    return {
        "title": title,
        "body": body,
        "author": author,
        "repo": repo_ref,
        "pr_number": number,
        "pr_url": pr_url,
        "files": files,
        "reported_additions": reported_additions,
        "reported_deletions": reported_deletions,
        "reported_changed_files": reported_changed,
        "files_truncated": truncated,
    }


# ---------------------------------------------------------------------------
# GitHub REST client
# ---------------------------------------------------------------------------


def _repo_path(owner: str, repo: str) -> str:
    return (
        f"/repos/{urllib.parse.quote(owner, safe='')}/"
        f"{urllib.parse.quote(repo, safe='')}"
    )


def _github_url(path: str, query: dict[str, Any] | None = None) -> str:
    if not path.startswith("/repos/"):
        raise ActionError("GitHub API path is outside /repos/.", code="blocked_url")
    url = f"{API_BASE}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"
    return url


class GitHubClient:
    """Minimal GitHub REST client limited to api.github.com/repos/..."""

    def __init__(
        self, credential: str, *, timeout: float = REQUEST_TIMEOUT_SECONDS
    ) -> None:
        self.credential = credential
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.credential:
            headers["Authorization"] = f"Bearer {self.credential}"
        return headers

    def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        url = _github_url(path, query)
        return http_json(
            method,
            url,
            payload=payload,
            headers=self._headers(),
            timeout=self.timeout,
            validator=is_allowed_outbound_url,
        )

    def get_pull(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        data = self.request("GET", f"{_repo_path(owner, repo)}/pulls/{number}")
        if not isinstance(data, dict):
            raise ActionError(
                "GitHub pull request response was not an object.",
                code="invalid_pr",
            )
        return data

    def get_pull_files(
        self, owner: str, repo: str, number: int, page: int
    ) -> list[dict[str, Any]]:
        data = self.request(
            "GET",
            f"{_repo_path(owner, repo)}/pulls/{number}/files",
            query={"per_page": PER_PAGE, "page": page},
        )
        if not isinstance(data, list):
            raise ActionError(
                "GitHub pull request files response was not an array.",
                code="invalid_pr",
            )
        return data

    def list_issue_comments(
        self, owner: str, repo: str, number: int, page: int
    ) -> list[dict[str, Any]]:
        data = self.request(
            "GET",
            f"{_repo_path(owner, repo)}/issues/{number}/comments",
            query={"per_page": PER_PAGE, "page": page},
        )
        if not isinstance(data, list):
            raise ActionError(
                "GitHub comments response was not an array.", code="invalid_response"
            )
        return data

    def create_issue_comment(
        self, owner: str, repo: str, number: int, body: str
    ) -> dict[str, Any]:
        data = self.request(
            "POST",
            f"{_repo_path(owner, repo)}/issues/{number}/comments",
            payload={"body": body},
        )
        if not isinstance(data, dict):
            raise ActionError(
                "GitHub comment response was not an object.",
                code="invalid_response",
            )
        return data

    def update_issue_comment(
        self, owner: str, repo: str, comment_id: int, body: str
    ) -> dict[str, Any]:
        data = self.request(
            "PATCH",
            f"{_repo_path(owner, repo)}/issues/comments/{comment_id}",
            payload={"body": body},
        )
        if not isinstance(data, dict):
            raise ActionError(
                "GitHub comment response was not an object.",
                code="invalid_response",
            )
        return data


def fetch_pull_files(
    client: GitHubClient,
    owner: str,
    repo: str,
    number: int,
    *,
    reported_changed_files: int | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    files: list[dict[str, Any]] = []
    truncated = isinstance(reported_changed_files, int) and reported_changed_files > MAX_FILES
    target: int | None = None
    if isinstance(reported_changed_files, int) and reported_changed_files > 0:
        target = min(reported_changed_files, MAX_FILES)
    for page in range(1, MAX_PAGES + 1):
        batch = client.get_pull_files(owner, repo, number, page)
        files.extend(batch)
        if len(files) >= MAX_FILES:
            if len(files) > MAX_FILES:
                files = files[:MAX_FILES]
            if reported_changed_files is None or reported_changed_files > len(files):
                truncated = True
            break
        if len(batch) < PER_PAGE:
            break
        if target is not None and len(files) >= target:
            break
        if page == MAX_PAGES and len(batch) == PER_PAGE:
            truncated = True
    files = files[:MAX_FILES]
    if isinstance(reported_changed_files, int) and reported_changed_files > len(files):
        truncated = True
    return files, truncated


# ---------------------------------------------------------------------------
# Optional receipt publishing (sanitized metadata only)
# ---------------------------------------------------------------------------


def build_receipt_payload(normalized: dict[str, Any]) -> dict[str, Any]:
    """Build a sanitized mode=manual payload for MergeProof receipt creation.

    Only metadata, file paths, statuses, and line counts are included. File
    patches, diffs, blob contents, and credentials are never included.
    """
    files: list[dict[str, Any]] = []
    for item in normalized.get("files") or []:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {
            "filename": str(item.get("filename") or ""),
            "additions": int(item.get("additions") or 0),
            "deletions": int(item.get("deletions") or 0),
            "status": str(item.get("status") or "modified"),
        }
        previous = item.get("previous_filename")
        if isinstance(previous, str) and previous:
            entry["previous_filename"] = previous
        files.append(entry)
    pr_payload: dict[str, Any] = {
        "title": str(normalized.get("title") or "Untitled pull request"),
        "body": str(normalized.get("body") or ""),
        "author": normalized.get("author"),
        "repo": normalized.get("repo"),
        "pr_number": normalized.get("pr_number"),
        "pr_url": normalized.get("pr_url"),
        "files": files,
    }
    for source_key, target_key in (
        ("reported_additions", "additions"),
        ("reported_deletions", "deletions"),
        ("reported_changed_files", "changed_files"),
    ):
        value = normalized.get(source_key)
        if isinstance(value, int) and not isinstance(value, bool):
            pr_payload[target_key] = value
    return {"mode": "manual", "listed": False, "pr": pr_payload}


def _safe_service_url(url: Any, *, path_prefix: str) -> str:
    if not isinstance(url, str) or len(url) > 500:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme.lower() != "https":
        return ""
    if (parts.hostname or "").lower() != MERGE_PROOF_HOST:
        return ""
    if parts.username or parts.password or parts.port:
        return ""
    if parts.query or parts.fragment:
        return ""
    if not parts.path.startswith(path_prefix):
        return ""
    return url


def publish_receipt(normalized: dict[str, Any]) -> tuple[str, str]:
    """POST sanitized metadata to MergeProof and return (badge_url, card_url)."""
    payload = build_receipt_payload(normalized)
    response = http_json(
        "POST",
        RECEIPTS_API_URL,
        payload=payload,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        validator=is_allowed_mergeproof_url,
    )
    if not isinstance(response, dict):
        raise ActionError(
            "MergeProof receipt response was not an object.",
            code="invalid_response",
        )
    badge_url = _safe_service_url(response.get("badge_url"), path_prefix="/badge/")
    card_url = _safe_service_url(response.get("public_url"), path_prefix="/p/")
    if not card_url:
        card_url = _safe_service_url(response.get("card_url"), path_prefix="/p/")
    if not card_url:
        card_url = _safe_service_url(response.get("og_url"), path_prefix="/og/")
    slug = response.get("slug")
    if isinstance(slug, str) and _SLUG_RE.fullmatch(slug):
        if not card_url:
            card_url = f"{SERVICE_BASE_URL}/p/{slug}"
        if not badge_url:
            badge_url = f"{SERVICE_BASE_URL}/badge/{slug}.svg"
    if not card_url or not badge_url:
        raise ActionError(
            "MergeProof receipt response is missing card or badge links.",
            code="invalid_response",
        )
    return badge_url, card_url


# ---------------------------------------------------------------------------
# Markdown summary, comment, and idempotent upsert
# ---------------------------------------------------------------------------


def _md_escape(value: Any) -> str:
    text = str(value)
    for char in ("\\", "`", "*", "_", "[", "]", "<", ">", "|", "#"):
        text = text.replace(char, "\\" + char)
    return text


def _deduction_text(result: dict[str, Any]) -> str:
    deductions = result.get("deductions") or []
    if not deductions:
        return "none (full 10/10)"
    parts: list[str] = []
    for item in deductions:
        parts.append(
            f"-{int(item['points'])} {_md_escape(str(item['label']).lower())} "
            f"({_md_escape(item['detail'])})"
        )
    return "; ".join(parts)


def _present_flags_text(result: dict[str, Any]) -> str:
    present: list[str] = []
    for flag in result.get("flags") or []:
        if flag.get("present"):
            present.append(f"{flag['label']} ({flag['count']})")
    return ", ".join(present) if present else "none"


def build_pr_comment(
    result: dict[str, Any], *, badge_url: str = "", card_url: str = ""
) -> str:
    stats = result["stats"]
    score = int(result["score"])
    verdict = str(result["verdict"])
    reasons = result.get("verdict_reasons") or []
    file_word = "file" if stats["files_changed"] == 1 else "files"
    test_word = "file" if stats["test_files"] == 1 else "files"
    lines = [
        ACTION_MARKER,
        f"### MergeProof PR Gate — {score}/10 · {verdict}",
        "",
        (
            f"**PR:** {_md_escape(result.get('title') or 'Untitled pull request')} · "
            f"{stats['files_changed']} {file_word} · +{stats['additions']} / "
            f"-{stats['deletions']} ({stats['total_churn']} changed lines)"
        ),
        (
            f"**Tests:** {stats['test_files']} test {test_word} changed · "
            f"{stats['test_churn_ratio_pct']:.1f}% of churn · "
            f"{stats['test_lines_added']} test lines added"
        ),
        f"**Score deductions:** {_deduction_text(result)}",
        f"**Risk flags:** {_present_flags_text(result)}",
        "**Verdict reasons:**",
    ]
    lines.extend(f"- {_md_escape(reason)}" for reason in reasons)
    lines.append("")
    if card_url and badge_url:
        lines.append(
            f"**Evidence:** [View the full MergeProof card]({card_url})"
        )
        lines.append(f"**Badge:** [![MergeProof {score}/10 {verdict}]({badge_url})]({card_url})")
    else:
        lines.append(f"**Evidence:** [MergeProof]({SERVICE_BASE_URL})")
    lines.extend(
        [
            "",
            (
                "_Deterministic metadata-only review. No code execution, no external "
                f"AI API. [MergeProof]({SERVICE_BASE_URL})_"
            ),
        ]
    )
    return "\n".join(lines)


def build_summary(
    result: dict[str, Any], *, badge_url: str = "", card_url: str = ""
) -> str:
    stats = result["stats"]
    score = int(result["score"])
    verdict = str(result["verdict"])
    reasons = result.get("verdict_reasons") or []
    lines = [
        f"## MergeProof PR Gate — {score}/10 · {verdict}",
        "",
        f"**PR:** {_md_escape(result.get('title') or 'Untitled pull request')}",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Verdict | `{verdict}` |",
        f"| Score | {score}/10 |",
        f"| Files changed | {stats['files_changed']} |",
        (
            f"| Lines changed | +{stats['additions']} / -{stats['deletions']} "
            f"({stats['total_churn']} total) |"
        ),
        (
            f"| Tests | {stats['test_files']} files · "
            f"{stats['test_churn_ratio_pct']:.1f}% of churn |"
        ),
        f"| Risk flags | {_present_flags_text(result)} |",
        f"| Deductions | {_deduction_text(result)} |",
        "",
        "**Verdict reasons:**",
    ]
    lines.extend(f"- {_md_escape(reason)}" for reason in reasons)
    lines.append("")
    if card_url and badge_url:
        lines.append(f"![MergeProof {score}/10 {verdict}]({badge_url})")
        lines.append("")
        lines.append(f"[View the full MergeProof evidence card]({card_url})")
    lines.append(f"[MergeProof]({SERVICE_BASE_URL}) — deterministic, metadata-only PR evidence.")
    return "\n".join(lines) + "\n"


def find_existing_comment(
    client: GitHubClient,
    owner: str,
    repo: str,
    number: int,
    *,
    max_pages: int = 10,
) -> dict[str, Any] | None:
    for page in range(1, max_pages + 1):
        comments = client.list_issue_comments(owner, repo, number, page)
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            body = comment.get("body")
            if isinstance(body, str) and ACTION_MARKER in body:
                return comment
        if len(comments) < PER_PAGE:
            break
    return None


def upsert_pr_comment(
    client: GitHubClient,
    owner: str,
    repo: str,
    number: int,
    body: str,
) -> str:
    existing = find_existing_comment(client, owner, repo, number)
    if existing is not None:
        comment_id = existing.get("id")
        if (
            isinstance(comment_id, int)
            and not isinstance(comment_id, bool)
            and comment_id > 0
        ):
            client.update_issue_comment(owner, repo, comment_id, body)
            return "updated"
    client.create_issue_comment(owner, repo, number, body)
    return "created"


def write_github_output(path: str, outputs: dict[str, Any]) -> None:
    if not path:
        return
    try:
        parent = Path(path).parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            for key in ("score", "verdict", "badge_url", "card_url"):
                value = str(outputs.get(key, "")).replace("\r", " ").replace("\n", " ")
                handle.write(f"{key}={value}\n")
    except OSError as exc:
        raise ActionError("Could not write GITHUB_OUTPUT.", code="io_error") from exc


def write_step_summary(path: str, content: str) -> None:
    if not path:
        return
    try:
        parent = Path(path).parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(content.rstrip("\n") + "\n")
    except OSError as exc:
        raise ActionError("Could not write GITHUB_STEP_SUMMARY.", code="io_error") from exc


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _command_escape(message: str) -> str:
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def run_action(env: Mapping[str, str] | None = None) -> int:
    environment = os.environ if env is None else env
    try:
        config = load_config(environment)
        owner, repo = parse_repository(config.repository)
        event = load_event(config.event_path)
        number = extract_pr_number(event)
        client = GitHubClient(config.credential)
        pull = client.get_pull(owner, repo, number)
        reported = pull.get("changed_files")
        if not isinstance(reported, int) or isinstance(reported, bool):
            fallback = pull.get("files_changed")
            reported = (
                fallback
                if isinstance(fallback, int) and not isinstance(fallback, bool)
                else None
            )
        raw_files, truncated = fetch_pull_files(
            client,
            owner,
            repo,
            number,
            reported_changed_files=reported,
        )
        normalized = build_normalized_pr(
            owner=owner,
            repo=repo,
            number=number,
            pull=pull,
            raw_files=raw_files,
            files_truncated=truncated,
        )
        result = evaluate_pr(normalized)
        score = int(result["score"])
        verdict = str(result["verdict"])
        badge_url = ""
        card_url = ""
        if config.publish_card:
            try:
                badge_url, card_url = publish_receipt(normalized)
            except ActionError as exc:
                print(
                    "::warning title=MergeProof::Could not publish evidence card "
                    f"({_command_escape(exc.message)})",
                    file=sys.stderr,
                )
        if config.summary_path:
            write_step_summary(
                config.summary_path,
                build_summary(result, badge_url=badge_url, card_url=card_url),
            )
        if config.comment_on_pr:
            try:
                action = upsert_pr_comment(
                    client,
                    owner,
                    repo,
                    number,
                    build_pr_comment(
                        result, badge_url=badge_url, card_url=card_url
                    ),
                )
                print(f"MergeProof PR comment {action}.")
            except ActionError as exc:
                print(
                    "::warning title=MergeProof::Could not update PR comment "
                    f"({_command_escape(exc.message)})",
                    file=sys.stderr,
                )
        write_github_output(
            config.output_path,
            {
                "score": score,
                "verdict": verdict,
                "badge_url": badge_url,
                "card_url": card_url,
            },
        )
        print(f"MergeProof: score {score}/10, verdict {verdict}.")
        failed = score < config.min_score or (
            config.fail_on_high_risk and verdict == "HIGH_RISK_CHANGES"
        )
        if failed:
            reasons: list[str] = []
            if score < config.min_score:
                reasons.append(
                    f"score {score} is below min-score {config.min_score}"
                )
            if config.fail_on_high_risk and verdict == "HIGH_RISK_CHANGES":
                reasons.append("verdict is HIGH_RISK_CHANGES")
            print(
                f"::error title=MergeProof::{' and '.join(reasons)}.",
                file=sys.stderr,
            )
            return 1
        return 0
    except ActionError as exc:
        print(
            f"::error title=MergeProof::{_command_escape(exc.message)}",
            file=sys.stderr,
        )
        return 1


def main() -> int:
    return run_action()


if __name__ == "__main__":
    raise SystemExit(main())
