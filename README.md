# MergeProof PR Gate Action

Deterministic, metadata-only pull request evidence for GitHub Actions: a 0-10 score, a clear merge verdict, a GitHub Step Summary, and one idempotent PR comment. Zero external Python dependencies — it runs with Python 3 stdlib on `ubuntu-latest`.

Live service: **https://mergeproof.kasumi-lab.duckdns.org**

[![MergeProof live](https://img.shields.io/badge/MergeProof-live-brightgreen)](https://mergeproof.kasumi-lab.duckdns.org)

## Quick start

```yaml
name: MergeProof PR Gate
on:
  pull_request:
    types: [opened, synchronize, reopened, edited]

permissions:
  contents: read
  pull-requests: write

jobs:
  mergeproof:
    runs-on: ubuntu-latest
    steps:
      - uses: kasumi-lab/mergeproof-action@v1
        with:
          github-token: ${{ secrets.GITHUB_TOKEN }}
          min-score: '8'
          fail-on-high-risk: 'true'
          publish-card: 'true'
          comment-on-pr: 'true'
```

Replace the `uses:` owner with the account or organization that publishes the action. On pull requests from forks the default `GITHUB_TOKEN` is read-only, so comment updates are skipped with a warning while scoring, outputs, and the step summary still work.

## Inputs

| Input | Required | Default | Description |
| --- | --- | --- | --- |
| `github-token` | yes | — | GitHub credential used only against `api.github.com` for PR metadata reads and comment updates. |
| `min-score` | no | `'0'` | Minimum 0-10 score required for the action to pass. |
| `fail-on-high-risk` | no | `'false'` | When `true`, fail the action if the verdict is `HIGH_RISK_CHANGES`. |
| `publish-card` | no | `'false'` | When `true`, POST a sanitized metadata-only payload to MergeProof (`mode=manual`) to mint a shareable card and badge. |
| `comment-on-pr` | no | `'true'` | Create or update one idempotent PR comment carrying the `<!-- mergeproof-action -->` marker. |

## Outputs

| Output | Description |
| --- | --- |
| `score` | Deterministic score from 0 to 10. |
| `verdict` | `MERGE_READY`, `NEEDS_HUMAN_REVIEW`, or `HIGH_RISK_CHANGES`. |
| `badge_url` | Shareable SVG badge URL when `publish-card` is `true`; empty otherwise. |
| `card_url` | Shareable evidence card URL when `publish-card` is `true`; empty otherwise. |

## What it does

- Reads PR metadata and the changed-file listing from the GitHub REST API using `urllib.request` and a strict `api.github.com` allowlist (redirects rejected).
- Scores the pull request locally with the same deterministic rubric as the MergeProof service: churn, test ratio, lockfile and dependency changes, migrations, CI, infra, auth and secret-pattern paths, binary and generated files, plus description and test-plan signals.
- Writes a Markdown GitHub Step Summary and an idempotent PR comment that links to **https://mergeproof.kasumi-lab.duckdns.org**.
- Optionally publishes a sanitized metadata-only payload to `https://mergeproof.kasumi-lab.duckdns.org/api/receipts` with `mode=manual` to mint a shareable card and badge.
- Fails the check when `score` is below `min-score`, or when `fail-on-high-risk` is `true` and the verdict is `HIGH_RISK_CHANGES`. Outputs, summary, and comment are written first.

## Scoring rubric (v1.0)

Starts at 10 and clamps to 0-10. Each deduction is shown in the summary and comment.

| Signal | Deduction |
| --- | --- |
| Changed lines > 100 / > 400 / > 1,000 | -1 / -2 / -3 |
| Files changed > 20 / > 50 | -1 / -2 |
| Source files changed with no test files | -3 |
| Tests under 10% of a non-trivial diff (≥ 150 changed lines) | -1 |
| Description missing or under 20 characters | -1 |
| No test plan or verification phrase detected | -1 |
| Dependency manifest or lockfile changed | -1 |
| Migration / CI / infra / auth files | -2 each |
| Secret-pattern filename | -4 |
| Binary files | -2 |
| Generated files | -1 |
| File list truncated | -1 |

Verdicts:

- `MERGE_READY` — score 8 or higher, no blocking deductions, complete file data.
- `NEEDS_HUMAN_REVIEW` — dependency or lockfile change, binary or generated files, truncated file list, wide fan-out, missing description or test plan, source changes without tests, thin test share, or score below 8.
- `HIGH_RISK_CHANGES` — migrations, CI or workflow files, infrastructure or deploy files, auth or session files, secret-pattern filenames, or score at or below 4.

## Sample PR comment

```markdown
<!-- mergeproof-action -->
### MergeProof PR Gate — 9/10 · MERGE_READY

**PR:** Add CSV export · 4 files · +246 / -6 (252 changed lines)
**Tests:** 1 test file changed · 38.1% of churn · 96 test lines added
**Score deductions:** -1 moderate diff (252 changed lines (101–400))
**Risk flags:** Tests (1), Docs (1), Source (2)
**Verdict reasons:**
- No high-risk path flags
- Pull request description and test plan present
- Deterministic score is 9/10

**Evidence:** [View the full MergeProof card](https://mergeproof.kasumi-lab.duckdns.org/p/abc123xyz789)
**Badge:** [![MergeProof 9/10 MERGE_READY](https://mergeproof.kasumi-lab.duckdns.org/badge/abc123xyz789.svg)](https://mergeproof.kasumi-lab.duckdns.org/p/abc123xyz789)

_Deterministic metadata-only review. No code execution, no external AI API. [MergeProof](https://mergeproof.kasumi-lab.duckdns.org)_
```

The first line marker lets the action find and update its previous comment instead of posting duplicates.

## Privacy guarantee

- **No source code or diffs leave the runner.** The action calls only `api.github.com` pull request metadata and changed-file listing endpoints. It never requests file contents, blobs, patches, or raw diffs. `patch` fields returned by GitHub are discarded immediately and never stored, printed, or uploaded.
- **No code execution, no external AI API, no telemetry.** Scoring is a deterministic set of path, filename, count, description, and test-plan rules running locally with Python 3 stdlib.
- **GitHub credential scope.** The `github-token` input is sent only to `https://api.github.com` over HTTPS with redirects blocked. It is never sent to MergeProof or any other host.
- **Metadata-only publishing (opt-in).** With `publish-card: 'true'`, the action POSTs only sanitized PR metadata to the exact endpoint `https://mergeproof.kasumi-lab.duckdns.org/api/receipts` with `mode=manual` and `listed=false`: title, description, author, repository, PR number and URL, additions/deletions/changed-file counts, and file paths with status and line counts. No source code, file contents, patches, or diffs are uploaded. The description is used only for description and test-plan signals; MergeProof never stores raw PR bodies.
- **Idempotent comments.** Existing PR comments are searched for the `<!-- mergeproof-action -->` marker; a matching comment is updated in place instead of creating a new comment.

## Links

- Live MergeProof: https://mergeproof.kasumi-lab.duckdns.org
- Checklist and rubric guide: https://mergeproof.kasumi-lab.duckdns.org/checklist
- Public receipts API: `https://mergeproof.kasumi-lab.duckdns.org/api/receipts`

## Development and tests

```sh
cd packages/mergeproof-action
/home/office/projects/idea/services/kasumi-lab/.venv/bin/pytest -q
```

The test suite uses mocked HTTP responses only (no live network calls) and includes scoring parity checks against the MergeProof service deterministic rubric.

## License

MIT — see [LICENSE](./LICENSE).
