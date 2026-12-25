"""Offline tests for the MergeProof GitHub Action package."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import io
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import yaml

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = PACKAGE_ROOT.parent.parent
SCRIPT_PATH = PACKAGE_ROOT / "scripts" / "mergeproof_action.py"
ACTION_YML = PACKAGE_ROOT / "action.yml"
README_PATH = PACKAGE_ROOT / "README.md"
LICENSE_PATH = PACKAGE_ROOT / "LICENSE"
SERVICE_ROOT = REPO_ROOT / "services" / "mergeproof"
SERVICE_APP_DIR = SERVICE_ROOT / "app"
SERVICE_SCORING_PATH = SERVICE_APP_DIR / "scoring.py"
SERVICE_ENGINE_PATH = SERVICE_APP_DIR / "engine.py"

SERVICE_URL = "https://mergeproof.kasumi-lab.duckdns.org"
REPOSITORY = "acme/widgets"
PR_NUMBER = 7
PULL_URL = f"https://api.github.com/repos/{REPOSITORY}/pulls/{PR_NUMBER}"
FILES_URL = (
    f"https://api.github.com/repos/{REPOSITORY}/pulls/{PR_NUMBER}/files"
    "?per_page=100&page=1"
)
COMMENTS_URL = (
    f"https://api.github.com/repos/{REPOSITORY}/issues/{PR_NUMBER}/comments"
    "?per_page=100&page=1"
)
COMMENT_CREATE_URL = (
    f"https://api.github.com/repos/{REPOSITORY}/issues/{PR_NUMBER}/comments"
)
COMMENT_UPDATE_URL = (
    f"https://api.github.com/repos/{REPOSITORY}/issues/comments/42"
)
RECEIPTS_URL = f"{SERVICE_URL}/api/receipts"
PATCH_SECRET = "SECRET_SOURCE_PATCH_SHOULD_NEVER_LEAVE_RUNNER"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def mp() -> Any:
    return _load_module("mergeproof_action_under_test", SCRIPT_PATH)


@pytest.fixture(scope="session")
def service_scoring() -> Any:
    # Preferred parity target: services/mergeproof/app/scoring.py. The
    # deterministic rubric currently lives in services/mergeproof/app/engine.py.
    if SERVICE_SCORING_PATH.exists():
        try:
            return _load_module("mergeproof_service_scoring", SERVICE_SCORING_PATH)
        except ImportError:
            service_root_text = str(SERVICE_ROOT)
            if service_root_text not in sys.path:
                sys.path.insert(0, service_root_text)
            return importlib.import_module("app.scoring")
    return _load_module("mergeproof_service_engine", SERVICE_ENGINE_PATH)


@pytest.fixture(scope="session")
def service_normalize() -> Any:
    service_root_text = str(SERVICE_ROOT)
    if service_root_text not in sys.path:
        sys.path.insert(0, service_root_text)
    return importlib.import_module("app.normalize")


class FakeResponse:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        if isinstance(payload, bytes):
            self._raw = payload
        else:
            self._raw = json.dumps(payload).encode("utf-8")

    def read(self, amount: int = -1) -> bytes:
        if amount is None or amount < 0:
            return self._raw
        return self._raw[:amount]

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False


class FakeGateway:
    def __init__(self, responder: Any) -> None:
        self.responder = responder
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: Any, timeout: float | None = None) -> FakeResponse:
        raw_body = request.data
        parsed_body: Any = None
        if raw_body:
            parsed_body = json.loads(raw_body.decode("utf-8"))
        record = {
            "method": request.get_method(),
            "url": request.full_url,
            "headers": {k.lower(): v for k, v in request.header_items()},
            "body": parsed_body,
            "timeout": timeout,
        }
        self.requests.append(record)
        result = self.responder(record)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, FakeResponse):
            return result
        status, payload = result
        return FakeResponse(status, payload)


def _pull(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "number": PR_NUMBER,
        "title": "Add CSV export",
        "body": (
            "Adds a CSV export action with clear intent and scope.\n\n"
            "Test plan: ran pytest and verified the export locally."
        ),
        "user": {"login": "octocat"},
        "html_url": f"https://github.com/{REPOSITORY}/pull/{PR_NUMBER}",
        "additions": 246,
        "deletions": 6,
        "changed_files": 4,
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": "abc123"},
    }
    payload.update(overrides)
    return payload


def _files() -> list[dict[str, Any]]:
    return [
        {
            "filename": "src/reports/export.ts",
            "additions": 120,
            "deletions": 4,
            "status": "added",
            "patch": f"@@ -0,0 +1,120 @@ {PATCH_SECRET}",
        },
        {
            "filename": "src/routes/reports.ts",
            "additions": 18,
            "deletions": 2,
            "status": "modified",
            "patch": "@@ -1,2 +1,18 @@",
        },
        {
            "filename": "tests/export.test.ts",
            "additions": 96,
            "deletions": 0,
            "status": "added",
            "patch": "@@ -0,0 +1,96 @@",
        },
        {
            "filename": "docs/reports.md",
            "additions": 12,
            "deletions": 0,
            "status": "added",
            "patch": "@@ -0,0 +1,12 @@",
        },
    ]


def _route_factory(
    pull: dict[str, Any],
    files: list[dict[str, Any]],
    *,
    comments: list[dict[str, Any]] | None = None,
    receipt: dict[str, Any] | None = None,
) -> Any:
    def responder(record: dict[str, Any]) -> Any:
        method = record["method"]
        url = record["url"]
        if method == "GET" and url == PULL_URL:
            return 200, pull
        if method == "GET" and url == FILES_URL:
            return 200, files
        if method == "GET" and url == COMMENTS_URL:
            return 200, comments or []
        if method == "POST" and url == COMMENT_CREATE_URL:
            return 201, {"id": 555, "body": record["body"]["body"]}
        if method == "PATCH" and url == COMMENT_UPDATE_URL:
            return 200, {"id": 42, "body": record["body"]["body"]}
        if method == "POST" and url == RECEIPTS_URL and receipt is not None:
            return 201, receipt
        raise AssertionError(f"Unexpected request: {method} {url}")

    return responder


def _env(
    tmp_path: Path,
    *,
    event: dict[str, Any] | None = None,
    overrides: dict[str, str] | None = None,
    credential: str = "test-credential",
) -> tuple[dict[str, str], Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    if event is None:
        event = {"pull_request": {"number": PR_NUMBER}, "number": PR_NUMBER}
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    output_path = tmp_path / "github_output.txt"
    summary_path = tmp_path / "summary.md"
    env = {
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_TOKEN": credential,
        "GITHUB_OUTPUT": str(output_path),
        "GITHUB_STEP_SUMMARY": str(summary_path),
        "INPUT_MIN_SCORE": "0",
        "INPUT_FAIL_ON_HIGH_RISK": "false",
        "INPUT_PUBLISH_CARD": "false",
        "INPUT_COMMENT_ON_PR": "true",
    }
    if overrides:
        env.update(overrides)
    return env, output_path, summary_path


def _read_outputs(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        result[key] = value
    return result


# ---------------------------------------------------------------------------
# Packaging, manifest, and content policy
# ---------------------------------------------------------------------------


def test_action_manifest_is_composite_and_stdlib_only() -> None:
    data = yaml.safe_load(ACTION_YML.read_text(encoding="utf-8"))
    assert data["name"] == "MergeProof PR Gate"
    assert data["author"] == "Kasumi Lab"
    assert data["branding"]["icon"] == "shield"
    assert data["runs"]["using"] == "composite"
    inputs = data["inputs"]
    assert set(inputs) == {
        "github-token",
        "min-score",
        "fail-on-high-risk",
        "publish-card",
        "comment-on-pr",
    }
    assert inputs["github-token"]["required"] is True
    assert inputs["min-score"]["default"] == "0"
    assert inputs["fail-on-high-risk"]["default"] == "false"
    assert inputs["publish-card"]["default"] == "false"
    assert inputs["comment-on-pr"]["default"] == "true"
    outputs = data["outputs"]
    assert set(outputs) == {"score", "verdict", "badge_url", "card_url"}
    for name, output in outputs.items():
        assert f"steps.mergeproof.outputs.{name}" in output["value"]
    assert len(data["runs"]["steps"]) == 1
    step = data["runs"]["steps"][0]
    assert step["id"] == "mergeproof"
    assert step["shell"] == "bash"
    assert "python3" in step["run"]
    assert "scripts/mergeproof_action.py" in step["run"]
    assert "pip" not in step["run"].lower()
    env = step["env"]
    assert "GITHUB_TOKEN" in env
    assert "INPUT_MIN_SCORE" in env
    assert "INPUT_FAIL_ON_HIGH_RISK" in env
    assert "INPUT_PUBLISH_CARD" in env
    assert "INPUT_COMMENT_ON_PR" in env


def test_script_uses_python_stdlib_only_and_enforces_allowlist() -> None:
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    allowed_imports = set(sys.stdlib_module_names) | {"__future__"}
    assert imported <= allowed_imports, f"non-stdlib imports: {imported - allowed_imports}"
    assert "urllib.request" in source
    assert "urllib.parse" in source
    assert 'ALLOWED_HOSTS = frozenset({"api.github.com"})' in source
    assert 'API_BASE = "https://api.github.com"' in source
    assert "is_allowed_outbound_url" in source
    assert "is_allowed_mergeproof_url" in source
    assert "redirect_request" in source
    for module_name in (
        "fastapi",
        "httpx",
        "requests",
        "pydantic",
        "aiohttp",
        "yaml",
    ):
        assert f"import {module_name}" not in source
        assert f"from {module_name}" not in source


def test_no_prohibited_terms_in_package_artifacts() -> None:
    forbidden = [
        "x" + "402",
        "cry" + "pto",
        "wal" + "let",
        "us" + "dc",
        "block" + "chain",
        "on" + "chain",
        "on-" + "chain",
        "pay" + "to",
        "de" + "fi",
        "n" + "ft",
        "hyper" + "liquid",
        "base " + "mainnet",
        "0" + "x",
        "air" + "drop",
        "stable" + "coin",
        "meta" + "mask",
        "web" + "3",
        "trad" + "ing",
        "coin" + "base",
    ]
    credential_word = "tok" + "en"
    credential_contexts = ("github-" + credential_word, "github_" + credential_word)
    excluded = {"__pycache__", ".pytest_cache"}
    files = [
        path
        for path in PACKAGE_ROOT.rglob("*")
        if path.is_file() and not any(part in excluded for part in path.parts)
    ]
    assert files
    for path in files:
        content = path.read_text(encoding="utf-8", errors="replace").lower()
        for term in forbidden:
            assert term not in content, (
                f"prohibited term {term!r} found in {path.relative_to(PACKAGE_ROOT)}"
            )
        for line in content.splitlines():
            if credential_word in line:
                assert any(context in line for context in credential_contexts), (
                    f"unexpected {credential_word!r} context in "
                    f"{path.relative_to(PACKAGE_ROOT)}"
                )


def test_readme_license_and_marketplace_assets() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    assert SERVICE_URL in readme
    assert "pull_request" in readme
    assert "github-token" in readme
    assert "min-score" in readme
    assert "fail-on-high-risk" in readme
    assert "publish-card" in readme
    assert "comment-on-pr" in readme
    for output in ("score", "verdict", "badge_url", "card_url"):
        assert output in readme
    assert "<!-- mergeproof-action -->" in readme
    assert "Sample PR comment" in readme or "sample PR comment" in readme.lower()
    assert "Privacy guarantee" in readme
    assert "api.github.com" in readme
    assert "no source code or diffs" in readme.lower()
    assert "MIT" in readme
    assert (SERVICE_URL + "/checklist") in readme
    license_text = LICENSE_PATH.read_text(encoding="utf-8")
    assert license_text.startswith("MIT License")
    assert "Copyright (c) 2026 Kasumi Lab" in license_text


# ---------------------------------------------------------------------------
# Scoring parity against the MergeProof service rubric
# ---------------------------------------------------------------------------


def test_scoring_constants_match_service(mp: Any, service_scoring: Any) -> None:
    assert SERVICE_SCORING_PATH.exists() or SERVICE_ENGINE_PATH.exists()
    assert mp.RUBRIC_VERSION == service_scoring.RUBRIC_VERSION
    assert mp.ENGINE_NAME == service_scoring.ENGINE_NAME
    assert mp.SCORE_MAX == service_scoring.SCORE_MAX
    assert mp.VERDICTS == service_scoring.VERDICTS
    assert mp.CATEGORY_ORDER == service_scoring.CATEGORY_ORDER
    assert mp.CATEGORY_META == service_scoring.CATEGORY_META
    assert mp.HIGH_RISK_CATEGORIES == service_scoring.HIGH_RISK_CATEGORIES
    assert mp.HIGH_RISK_REASONS == service_scoring.HIGH_RISK_REASONS


def test_classify_file_parity(mp: Any, service_scoring: Any) -> None:
    paths = [
        "tests/test_api.py",
        "test/unit.js",
        "src/__tests__/app.test.tsx",
        "src/app.spec.ts",
        "src/feature_test.go",
        "app/src/main/LoginTest.java",
        "README.md",
        "docs/setup.md",
        "CHANGELOG",
        "src/app.py",
        "src/ui/Card.tsx",
        "src/styles/app.css",
        "package-lock.json",
        "yarn.lock",
        "uv.lock",
        "package.json",
        "requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
        "db/migrations/001_init.sql",
        "src/models/20261225_create_users.py",
        "alembic/versions/abc_add_col.py",
        ".github/workflows/ci.yml",
        ".gitlab-ci.yml",
        "Dockerfile",
        "docker-compose.prod.yml",
        "infra/main.tf",
        "deploy/k8s/service.yaml",
        "app/auth/session.py",
        "src/session_store.ts",
        "src/author_profile.ts",
        ".env",
        ".env.local",
        "certs/server.pem",
        "config/credentials.json",
        "assets/logo.png",
        "static/font.woff2",
        "dist/bundle.min.js",
        "build/output.js",
        "src/schema_pb2.py",
        "coverage/lcov.info",
        "config/settings.yaml",
        "docs/auth-guide.md",
        "tests/credentials.json",
        "dist/auth/session.py",
    ]
    for path in paths:
        assert mp.classify_file(path) == service_scoring.classify_file(path), path


def test_ratio_and_test_plan_parity(mp: Any, service_scoring: Any) -> None:
    for numerator, denominator in ((0, 0), (1, 3), (2, 3), (1, 8), (96, 252)):
        assert mp.ratio_pct(numerator, denominator) == service_scoring.ratio_pct(
            numerator, denominator
        )
    bodies = [
        "Test plan: run pytest and click through the page.",
        "## How to test\nRun the unit tests.",
        "Verification steps are listed below.",
        "I ran the tests locally on Linux.",
        "Small cleanup of wording and links.",
        "No plan included.",
        "",
    ]
    for body in bodies:
        assert mp.detect_test_plan(body) == service_scoring.detect_test_plan(body)


def test_evaluate_pr_full_output_parity(
    mp: Any, service_scoring: Any, service_normalize: Any
) -> None:
    default_body = (
        "Adds a focused change with clear intent and scope.\n\n"
        "Test plan: ran the relevant tests locally."
    )
    scenarios = [
        {
            "title": "Docs cleanup",
            "body": default_body,
            "author": "octocat",
            "repo": REPOSITORY,
            "pr_number": 1,
            "files": [
                {"filename": "docs/setup.md", "additions": 24, "deletions": 3},
                {"filename": "README.md", "additions": 8, "deletions": 1},
            ],
        },
        {
            "title": "Add CSV export",
            "body": default_body,
            "author": "octocat",
            "repo": REPOSITORY,
            "pr_number": 2,
            "files": [
                {"filename": "src/reports/export.ts", "additions": 120, "deletions": 4, "status": "added"},
                {"filename": "src/routes/reports.ts", "additions": 18, "deletions": 2},
                {"filename": "tests/export.test.ts", "additions": 96, "deletions": 0, "status": "added"},
                {"filename": "docs/reports.md", "additions": 12, "deletions": 0},
            ],
        },
        {
            "title": "Dashboard cards",
            "body": "Small layout cleanup for the dashboard cards.",
            "files": [
                {"filename": "src/components/Header.tsx", "additions": 70, "deletions": 15},
                {"filename": "src/components/StatCard.tsx", "additions": 60, "deletions": 10},
                {"filename": "src/components/Chart.tsx", "additions": 80, "deletions": 12},
                {"filename": "src/pages/dashboard.tsx", "additions": 50, "deletions": 15},
                {"filename": "src/styles/dashboard.css", "additions": 15, "deletions": 3},
            ],
        },
        {
            "title": "Risky migration",
            "body": default_body,
            "files": [
                {"filename": "db/migrations/20261225_add_audit_events.sql", "additions": 84},
                {"filename": "app/auth/session.py", "additions": 62, "deletions": 18},
                {"filename": "tests/test_session.py", "additions": 48, "deletions": 4},
                {"filename": "package-lock.json", "additions": 120, "deletions": 40},
            ],
        },
        {
            "title": "Binary asset",
            "body": default_body,
            "files": [{"filename": "assets/logo.png", "additions": 0, "deletions": 0}],
        },
        {
            "title": "Generated bundle",
            "body": default_body,
            "files": [{"filename": "dist/app.min.js", "additions": 20, "deletions": 0}],
        },
        {
            "title": "CI change",
            "body": default_body,
            "files": [
                {"filename": ".github/workflows/deploy.yml", "additions": 12, "deletions": 2},
                {"filename": "tests/test_ci.py", "additions": 10, "deletions": 0},
            ],
        },
        {
            "title": "Infra change",
            "body": default_body,
            "files": [
                {"filename": "Dockerfile", "additions": 4, "deletions": 1},
                {"filename": "tests/test_infra.py", "additions": 4, "deletions": 0},
            ],
        },
        {
            "title": "Secret pattern",
            "body": default_body,
            "files": [{"filename": "config/.env.production", "additions": 3, "deletions": 0}],
        },
        {
            "title": "Truncated file list",
            "body": default_body,
            "changed_files": 5,
            "additions": 100,
            "deletions": 20,
            "files": [
                {"filename": "docs/one.md", "additions": 2},
                {"filename": "docs/two.md", "additions": 2},
            ],
        },
        {
            "title": "Thin test share",
            "body": default_body,
            "files": [
                {"filename": "src/app.py", "additions": 200, "deletions": 0},
                {"filename": "tests/test_app.py", "additions": 5, "deletions": 0},
            ],
        },
        {
            "title": "Description too short",
            "body": "short text",
            "files": [{"filename": "README.md", "additions": 2, "deletions": 0}],
        },
        {
            "title": "Test statuses",
            "body": default_body,
            "files": [
                {"filename": "tests/test_new.py", "additions": 10, "status": "added"},
                {"filename": "tests/test_existing.py", "additions": 4, "deletions": 2, "status": "modified"},
                {"filename": "tests/test_old.py", "additions": 0, "deletions": 12, "status": "removed"},
                {"filename": "src/app.py", "additions": 12, "deletions": 0},
            ],
        },
        {
            "title": "Low score alone",
            "body": "short",
            "files": [{"filename": "src/app.py", "additions": 1200}],
        },
        {
            "title": "Wide docs fan-out",
            "body": default_body,
            "files": [
                {"filename": f"docs/page-{index}.md", "additions": 1}
                for index in range(51)
            ],
        },
    ]
    for scenario in scenarios:
        normalized = service_normalize.normalize_manual_object(scenario)
        expected = service_scoring.evaluate_pr(normalized)
        actual = mp.evaluate_pr(normalized)
        assert actual == expected, scenario["title"]
        assert set(actual) == set(expected)


def test_action_normalization_matches_service_normalize(
    mp: Any, service_normalize: Any
) -> None:
    pull = _pull()
    files = _files()
    expected = service_normalize.normalize_manual_object({**pull, "files": files})
    actual = mp.build_normalized_pr(
        owner="acme",
        repo="widgets",
        number=PR_NUMBER,
        pull=pull,
        raw_files=files,
    )
    assert actual == expected
    assert PATCH_SECRET not in json.dumps(actual)


def test_build_normalized_pr_rejects_parent_segments(mp: Any) -> None:
    with pytest.raises(mp.ActionError) as excinfo:
        mp.build_normalized_pr(
            owner="acme",
            repo="widgets",
            number=PR_NUMBER,
            pull=_pull(),
            raw_files=[{"filename": "../secrets.txt", "additions": 1, "deletions": 0}],
        )
    assert excinfo.value.code == "invalid_pr"


# ---------------------------------------------------------------------------
# URL allowlist, configuration, event parsing, and payload sanitization
# ---------------------------------------------------------------------------


def test_url_allowlists_and_no_redirect_handler(mp: Any) -> None:
    assert mp.is_allowed_outbound_url(PULL_URL)
    assert mp.is_allowed_outbound_url(FILES_URL)
    assert mp.is_allowed_outbound_url(COMMENT_CREATE_URL)
    for blocked in (
        "http://api.github.com/repos/acme/widgets/pulls/7",
        "https://evil.example/repos/acme/widgets/pulls/7",
        "https://api.github.com.evil.example/repos/acme/widgets/pulls/7",
        "https://user@api.github.com/repos/acme/widgets/pulls/7",
        "https://api.github.com:444/repos/acme/widgets/pulls/7",
        "https://api.github.com/user",
        "https://api.github.com/repos/acme/widgets/pulls/7#frag",
        "file:///etc/passwd",
        f"{RECEIPTS_URL}",
    ):
        assert not mp.is_allowed_outbound_url(blocked), blocked
    assert mp.is_allowed_mergeproof_url(RECEIPTS_URL)
    for blocked in (
        "http://mergeproof.kasumi-lab.duckdns.org/api/receipts",
        "https://evil.example/api/receipts",
        "https://mergeproof.kasumi-lab.duckdns.org/api/receipts/extra",
        "https://mergeproof.kasumi-lab.duckdns.org/api/receipts?x=1",
        "https://mergeproof.kasumi-lab.duckdns.org/checklist",
        PULL_URL,
    ):
        assert not mp.is_allowed_mergeproof_url(blocked), blocked
    handler = mp._NoRedirectHandler()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example") is None


def test_http_json_blocks_disallowed_urls_and_redirects(
    mp: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network call should not happen")

    monkeypatch.setattr(mp, "_open_request", fail_if_called)
    with pytest.raises(mp.ActionError) as excinfo:
        mp.http_json("GET", "https://evil.example/repos/a/b/pulls/1")
    assert excinfo.value.code == "blocked_url"

    redirect = urllib.error.HTTPError(
        "https://api.github.com/repos/a/b/pulls/1",
        302,
        "Found",
        {"Location": "https://evil.example/"},
        io.BytesIO(b""),
    )
    monkeypatch.setattr(mp, "_open_request", lambda *_a, **_k: (_ for _ in ()).throw(redirect))
    with pytest.raises(mp.ActionError) as excinfo:
        mp.http_json("GET", "https://api.github.com/repos/a/b/pulls/1")
    assert excinfo.value.code == "redirect_blocked"
    assert excinfo.value.status == 302

    error_body = io.BytesIO(b'{"message":"Bad credentials"}')
    unauthorized = urllib.error.HTTPError(
        "https://api.github.com/repos/a/b/pulls/1",
        401,
        "Unauthorized",
        {"Content-Type": "application/json"},
        error_body,
    )
    monkeypatch.setattr(mp, "_open_request", lambda *_a, **_k: (_ for _ in ()).throw(unauthorized))
    with pytest.raises(mp.ActionError) as excinfo:
        mp.http_json("GET", "https://api.github.com/repos/a/b/pulls/1")
    assert excinfo.value.code == "http_error"
    assert excinfo.value.status == 401
    assert "Bad credentials" in excinfo.value.message


def test_config_parsing_and_event_number_extraction(
    mp: Any, tmp_path: Path
) -> None:
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps({"pull_request": {"number": 12}}), encoding="utf-8")
    env = {
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_TOKEN": "credential-value",
    }
    config = mp.load_config(env)
    assert config.credential == "credential-value"
    assert config.min_score == 0
    assert config.fail_on_high_risk is False
    assert config.publish_card is False
    assert config.comment_on_pr is True
    assert config.output_path == ""
    assert config.summary_path == ""

    env_full = {
        **env,
        "INPUT_MIN_SCORE": "8",
        "INPUT_FAIL_ON_HIGH_RISK": "true",
        "INPUT_PUBLISH_CARD": "yes",
        "INPUT_COMMENT_ON_PR": "off",
        "GITHUB_OUTPUT": str(tmp_path / "out.txt"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }
    config_full = mp.load_config(env_full)
    assert config_full.min_score == 8
    assert config_full.fail_on_high_risk is True
    assert config_full.publish_card is True
    assert config_full.comment_on_pr is False
    assert config_full.output_path.endswith("out.txt")
    assert config_full.summary_path.endswith("summary.md")

    for bad_env in (
        {**env, "INPUT_MIN_SCORE": "11"},
        {**env, "INPUT_MIN_SCORE": "-1"},
        {**env, "INPUT_MIN_SCORE": "high"},
        {**env, "INPUT_FAIL_ON_HIGH_RISK": "maybe"},
        {**env, "GITHUB_EVENT_PATH": ""},
        {k: v for k, v in env.items() if k != "GITHUB_REPOSITORY"},
    ):
        with pytest.raises(mp.ActionError):
            mp.load_config(bad_env)

    assert mp.parse_repository("acme/widgets") == ("acme", "widgets")
    for bad_repo in ("not-a-repo", "owner/../repo", "owner/..", "./repo", "a/b/c"):
        with pytest.raises(mp.ActionError):
            mp.parse_repository(bad_repo)
    assert mp.extract_pr_number({"pull_request": {"number": 5}, "number": 5}) == 5
    assert mp.extract_pr_number({"number": 9}) == 9
    assert mp.extract_pr_number({"issue": {"number": 14, "pull_request": {}}}) == 14
    with pytest.raises(mp.ActionError):
        mp.extract_pr_number({"ref": "refs/heads/main"})


def test_receipt_payload_is_sanitized_metadata_only(
    mp: Any, service_normalize: Any
) -> None:
    normalized = mp.build_normalized_pr(
        owner="acme",
        repo="widgets",
        number=PR_NUMBER,
        pull=_pull(),
        raw_files=_files(),
    )
    payload = mp.build_receipt_payload(normalized)
    assert set(payload) == {"mode", "listed", "pr"}
    assert payload["mode"] == "manual"
    assert payload["listed"] is False
    assert set(payload["pr"]) <= {
        "title",
        "body",
        "author",
        "repo",
        "pr_number",
        "pr_url",
        "additions",
        "deletions",
        "changed_files",
        "files",
    }
    assert len(payload["pr"]["files"]) == 4
    for item in payload["pr"]["files"]:
        assert set(item) <= {
            "filename",
            "additions",
            "deletions",
            "status",
            "previous_filename",
        }
    serialized = json.dumps(payload)
    for forbidden_key in (
        "patch",
        "diff",
        "blob_url",
        "raw_url",
        "contents_url",
        PATCH_SECRET,
        "test-credential",
    ):
        assert forbidden_key not in serialized
    # The service accepts the sanitized payload shape for manual scoring.
    normalized_again = service_normalize.normalize_manual_object(payload["pr"])
    assert normalized_again["files"] == normalized["files"]


# ---------------------------------------------------------------------------
# End-to-end mocked HTTP flows
# ---------------------------------------------------------------------------


def test_run_action_success_writes_outputs_summary_and_comment(
    mp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    event = {"pull_request": {"number": PR_NUMBER}, "number": PR_NUMBER}
    env, output_path, summary_path = _env(tmp_path, event=event)
    gateway = FakeGateway(_route_factory(_pull(), _files()))
    monkeypatch.setattr(mp, "_open_request", gateway)

    exit_code = mp.run_action(env)
    assert exit_code == 0
    outputs = _read_outputs(output_path)
    assert outputs == {
        "score": "9",
        "verdict": "MERGE_READY",
        "badge_url": "",
        "card_url": "",
    }
    summary = summary_path.read_text(encoding="utf-8")
    assert "9/10" in summary
    assert "MERGE_READY" in summary
    assert SERVICE_URL in summary
    assert "Add CSV export" in summary

    methods_urls = [(r["method"], r["url"]) for r in gateway.requests]
    assert methods_urls == [
        ("GET", PULL_URL),
        ("GET", FILES_URL),
        ("GET", COMMENTS_URL),
        ("POST", COMMENT_CREATE_URL),
    ]
    for request in gateway.requests:
        assert request["url"].startswith("https://api.github.com/repos/")
        assert request["headers"]["authorization"] == "Bearer test-credential"
        assert request["headers"]["x-github-api-version"] == "2022-11-28"
        assert request["headers"]["user-agent"].startswith("MergeProof-Action/")
    comment_body = gateway.requests[-1]["body"]["body"]
    assert comment_body.startswith("<!-- mergeproof-action -->")
    assert "9/10" in comment_body
    assert "MERGE_READY" in comment_body
    assert SERVICE_URL in comment_body
    all_request_text = json.dumps(gateway.requests)
    assert PATCH_SECRET not in all_request_text
    assert "test-credential" not in comment_body
    assert "/contents" not in all_request_text
    assert not any("mergeproof.kasumi-lab.duckdns.org" in r["url"] for r in gateway.requests)
    captured = capsys.readouterr()
    assert "test-credential" not in captured.out
    assert "test-credential" not in captured.err


def test_run_action_updates_existing_marker_comment_in_place(
    mp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, output_path, _summary_path = _env(tmp_path)
    existing = [
        {"id": 10, "body": "unrelated discussion"},
        {"id": 42, "body": f"<!-- mergeproof-action -->\nold score"},
    ]
    gateway = FakeGateway(_route_factory(_pull(), _files(), comments=existing))
    monkeypatch.setattr(mp, "_open_request", gateway)

    assert mp.run_action(env) == 0
    methods_urls = [(r["method"], r["url"]) for r in gateway.requests]
    assert ("PATCH", COMMENT_UPDATE_URL) in methods_urls
    assert ("POST", COMMENT_CREATE_URL) not in methods_urls
    update = next(r for r in gateway.requests if r["method"] == "PATCH")
    assert update["body"]["body"].startswith("<!-- mergeproof-action -->")
    assert _read_outputs(output_path)["verdict"] == "MERGE_READY"


def test_run_action_finds_marker_comment_on_later_page(
    mp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, _output_path, _summary_path = _env(tmp_path)
    page_one = [{"id": index, "body": "chatter"} for index in range(1, 101)]
    comments_url_two = (
        f"https://api.github.com/repos/{REPOSITORY}/issues/{PR_NUMBER}/comments"
        "?per_page=100&page=2"
    )

    def responder(record: dict[str, Any]) -> Any:
        method = record["method"]
        url = record["url"]
        if method == "GET" and url == PULL_URL:
            return 200, _pull()
        if method == "GET" and url == FILES_URL:
            return 200, _files()
        if method == "GET" and url == COMMENTS_URL:
            return 200, page_one
        if method == "GET" and url == comments_url_two:
            return 200, [{"id": 77, "body": "<!-- mergeproof-action -->\nold"}]
        if method == "PATCH" and url.endswith("/issues/comments/77"):
            return 200, {"id": 77, "body": record["body"]["body"]}
        raise AssertionError(f"Unexpected request: {method} {url}")

    gateway = FakeGateway(responder)
    monkeypatch.setattr(mp, "_open_request", gateway)
    assert mp.run_action(env) == 0
    assert any(
        r["method"] == "PATCH" and r["url"].endswith("/issues/comments/77")
        for r in gateway.requests
    )
    assert not any(r["method"] == "POST" for r in gateway.requests)


def test_run_action_comment_disabled_and_publish_card_enabled(
    mp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    receipt = {
        "slug": "abc123xyz789",
        "public_url": f"{SERVICE_URL}/p/abc123xyz789",
        "api_url": f"{SERVICE_URL}/api/receipts/abc123xyz789",
        "badge_url": f"{SERVICE_URL}/badge/abc123xyz789.svg",
        "og_url": f"{SERVICE_URL}/og/abc123xyz789.svg",
        "verdict": "MERGE_READY",
        "score": 9,
        "receipt": {},
    }
    env, output_path, summary_path = _env(
        tmp_path,
        overrides={
            "INPUT_COMMENT_ON_PR": "false",
            "INPUT_PUBLISH_CARD": "true",
        },
    )
    gateway = FakeGateway(_route_factory(_pull(), _files(), receipt=receipt))
    monkeypatch.setattr(mp, "_open_request", gateway)

    assert mp.run_action(env) == 0
    outputs = _read_outputs(output_path)
    assert outputs["score"] == "9"
    assert outputs["verdict"] == "MERGE_READY"
    assert outputs["badge_url"] == f"{SERVICE_URL}/badge/abc123xyz789.svg"
    assert outputs["card_url"] == f"{SERVICE_URL}/p/abc123xyz789"
    summary = summary_path.read_text(encoding="utf-8")
    assert outputs["badge_url"] in summary
    assert outputs["card_url"] in summary
    assert SERVICE_URL in summary

    assert [r["method"] for r in gateway.requests] == ["GET", "GET", "POST"]
    publish = gateway.requests[-1]
    assert publish["url"] == RECEIPTS_URL
    assert "authorization" not in publish["headers"]
    assert "test-credential" not in json.dumps(publish)
    body = publish["body"]
    assert body["mode"] == "manual"
    assert body["listed"] is False
    assert set(body["pr"]) <= {
        "title",
        "body",
        "author",
        "repo",
        "pr_number",
        "pr_url",
        "additions",
        "deletions",
        "changed_files",
        "files",
    }
    assert "patch" not in json.dumps(body)
    assert PATCH_SECRET not in json.dumps(body)


def test_run_action_min_score_gate_reports_before_failing(
    mp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    pull = _pull(
        number=PR_NUMBER,
        title="Dashboard cards",
        body="Small layout cleanup for the dashboard cards.",
        additions=340,
        deletions=55,
        changed_files=5,
    )
    files = [
        {"filename": "src/components/Header.tsx", "additions": 70, "deletions": 15, "status": "modified"},
        {"filename": "src/components/StatCard.tsx", "additions": 60, "deletions": 10, "status": "modified"},
        {"filename": "src/components/Chart.tsx", "additions": 80, "deletions": 12, "status": "modified"},
        {"filename": "src/pages/dashboard.tsx", "additions": 50, "deletions": 15, "status": "modified"},
        {"filename": "src/styles/dashboard.css", "additions": 15, "deletions": 3, "status": "modified"},
    ]
    env, output_path, summary_path = _env(
        tmp_path, overrides={"INPUT_MIN_SCORE": "6"}
    )
    gateway = FakeGateway(_route_factory(pull, files))
    monkeypatch.setattr(mp, "_open_request", gateway)

    assert mp.run_action(env) == 1
    outputs = _read_outputs(output_path)
    assert outputs["score"] == "5"
    assert outputs["verdict"] == "NEEDS_HUMAN_REVIEW"
    assert "5/10" in summary_path.read_text(encoding="utf-8")
    assert any(r["method"] == "POST" for r in gateway.requests)
    captured = capsys.readouterr()
    assert "::error" in captured.err
    assert "below min-score 6" in captured.err


def test_run_action_fail_on_high_risk_flag(
    mp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pull = _pull()
    files = [
        {"filename": "db/migrations/001_add.sql", "additions": 84, "deletions": 0, "status": "added"},
        {"filename": "app/auth/session.py", "additions": 62, "deletions": 18, "status": "modified"},
        {"filename": "tests/test_session.py", "additions": 48, "deletions": 4, "status": "modified"},
        {"filename": "package-lock.json", "additions": 120, "deletions": 40, "status": "modified"},
    ]
    gateway = FakeGateway(_route_factory(pull, files))
    monkeypatch.setattr(mp, "_open_request", gateway)

    env_fail, output_fail, _ = _env(
        tmp_path / "fail",
        overrides={"INPUT_FAIL_ON_HIGH_RISK": "true"},
    )
    assert mp.run_action(env_fail) == 1
    outputs = _read_outputs(output_fail)
    assert outputs["score"] == "4"
    assert outputs["verdict"] == "HIGH_RISK_CHANGES"

    gateway = FakeGateway(_route_factory(pull, files))
    monkeypatch.setattr(mp, "_open_request", gateway)
    env_pass, output_pass, _ = _env(
        tmp_path / "pass",
        overrides={"INPUT_FAIL_ON_HIGH_RISK": "false"},
    )
    assert mp.run_action(env_pass) == 0
    assert _read_outputs(output_pass)["verdict"] == "HIGH_RISK_CHANGES"


def test_run_action_paginates_files_and_marks_truncation(
    mp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pull = _pull(
        title="Large documentation refresh",
        body=(
            "Refreshes a large set of documentation pages with clear scope.\n\n"
            "Test plan: verified links and ran the docs checks locally."
        ),
        additions=350,
        deletions=0,
        changed_files=350,
    )
    all_files = [
        {"filename": f"docs/page-{index}.md", "additions": 1, "deletions": 0, "status": "modified"}
        for index in range(350)
    ]
    pages = {
        1: all_files[0:100],
        2: all_files[100:200],
        3: all_files[200:300],
    }

    def responder(record: dict[str, Any]) -> Any:
        method = record["method"]
        url = record["url"]
        if method == "GET" and url == PULL_URL:
            return 200, pull
        if method == "GET" and url.startswith(f"{PULL_URL}/files?"):
            page = int(url.rsplit("page=", 1)[1])
            return 200, pages.get(page, [])
        if method == "GET" and url == COMMENTS_URL:
            return 200, []
        if method == "POST" and url == COMMENT_CREATE_URL:
            return 201, {"id": 555}
        raise AssertionError(f"Unexpected request: {method} {url}")

    env, output_path, _summary_path = _env(tmp_path)
    gateway = FakeGateway(responder)
    monkeypatch.setattr(mp, "_open_request", gateway)
    assert mp.run_action(env) == 0
    outputs = _read_outputs(output_path)
    assert outputs["verdict"] == "NEEDS_HUMAN_REVIEW"
    files_requests = [
        r["url"] for r in gateway.requests if r["url"].startswith(f"{PULL_URL}/files?")
    ]
    assert len(files_requests) == 3
    assert files_requests[0].endswith("page=1")
    assert files_requests[1].endswith("page=2")
    assert files_requests[2].endswith("page=3")
    assert not any("page=4" in url for url in files_requests)
    comment_body = next(
        r for r in gateway.requests if r["method"] == "POST"
    )["body"]["body"]
    assert "file list truncated" in comment_body.lower()
    assert "300 of 350" in comment_body


def test_run_action_publish_failure_warns_and_keeps_result(
    mp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    def responder(record: dict[str, Any]) -> Any:
        method = record["method"]
        url = record["url"]
        if method == "GET" and url == PULL_URL:
            return 200, _pull()
        if method == "GET" and url == FILES_URL:
            return 200, _files()
        if method == "GET" and url == COMMENTS_URL:
            return 200, []
        if method == "POST" and url == COMMENT_CREATE_URL:
            return 201, {"id": 555}
        if method == "POST" and url == RECEIPTS_URL:
            return 503, {"error": "unavailable", "message": "Try later"}
        raise AssertionError(f"Unexpected request: {method} {url}")

    env, output_path, summary_path = _env(
        tmp_path, overrides={"INPUT_PUBLISH_CARD": "true"}
    )
    gateway = FakeGateway(responder)
    monkeypatch.setattr(mp, "_open_request", gateway)
    assert mp.run_action(env) == 0
    outputs = _read_outputs(output_path)
    assert outputs["score"] == "9"
    assert outputs["badge_url"] == ""
    assert outputs["card_url"] == ""
    assert SERVICE_URL in summary_path.read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert "::warning" in captured.err
    assert "Could not publish evidence card" in captured.err


def test_run_action_invalid_event_fails_without_network(
    mp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("network call should not happen")

    monkeypatch.setattr(mp, "_open_request", fail_if_called)
    env, output_path, _summary_path = _env(tmp_path, event={"ref": "refs/heads/main"})
    assert mp.run_action(env) == 1
    assert not output_path.exists()
    captured = capsys.readouterr()
    assert "::error" in captured.err
    assert "pull request number" in captured.err
