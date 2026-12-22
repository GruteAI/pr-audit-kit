# GruteAI PR audit: run it yourself in 30 minutes

One engineer, one laptop, about 30 minutes. It runs on your machine with your own model provider. Nothing is
sent to GruteAI: the only network calls go to GitHub, your Jira (if you use one) and your model provider
(`api.anthropic.com` or `api.openai.com`) with your own key.

For each merged pull request it drafts what the story asked for with one model, grades each criterion
against the merged diff with a **different** model, and writes `readout.md` (no diff text in it). Everything
it prints is labelled "Draft criteria, not approved. Retrospective, not verified." and `verified=false`.

## What is in this kit
| File | What it is |
|---|---|
| `pr_audit_export.py` | Reads merged pull requests, their diffs and their stories with your read-only token. Writes `pr_audit_bundle.json`. Uploads nothing. |
| `pr_audit_local.py` | Drafts and grades the bundle with your model key. Writes `readout.md`, `results.json` and a spot-check sheet. |
| `pr_audit_scheduled.yml` | Optional: the same audit weekly in your own GitHub Actions, scripts pinned by SHA-256 (step 6). |
| `LICENSE` | The licence this kit is released under (named below). |
| `SHA256SUMS` | The SHA-256 of every file above and of this README. |

The same files come as one archive, `pr-audit-kit-<version>.tar.gz`, with its SHA-256 in
`pr-audit-kit-<version>.tar.gz.sha256`. Check the archive with `shasum -a 256 -c pr-audit-kit-<version>.tar.gz.sha256`
before you unpack it, then check the files inside as in step 0.

Licence: Apache License, Version 2.0 (`LICENSE`)

Both scripts are one readable file each: Python 3.8 or later, standard library only, nothing to install.
Read them before you run them.

## 0. Check the files (1 minute)
```
shasum -a 256 -c SHA256SUMS        # macOS
sha256sum -c SHA256SUMS            # Linux
```
Every line must say `OK`. If one does not, stop: the file is not the one GruteAI released.

## 1. First trial on a public repository, no tokens (10 minutes)
Try it on apache/kafka before you point it at your own code. Its stories are in Apache's public Jira, which
`--jira-anonymous` reads with no token.
```
python3 pr_audit_export.py --repo apache/kafka --since <a date about two weeks ago, YYYY-MM-DD> --limit 8 \
    --jira-url https://issues.apache.org/jira --jira-anonymous
```
Without `GITHUB_TOKEN`, GitHub allows 60 requests an hour and each pull request takes about 5, so keep
`--limit` at 8 or less. With any GitHub token set (even one with no repository access) you can use up to 30.
Read the preview it prints, then open `pr_audit_bundle.json`. Pull requests with no story key in the title or
branch are left out and listed. Then run step 3 on this bundle; that step needs your model key.

## 2. Your own repository: tokens and the export (5 minutes)
**GitHub token.** A fine-grained personal access token, read only, for the one repository:
- Contents: read, Pull requests: read, Metadata: read (required);
- Checks: read and Commit statuses: read (optional; without them the read-out says CI "unknown").

**Stories.** Pick one source:
- Jira: `--jira-url https://your-site.atlassian.net` with `JIRA_TOKEN` (and `JIRA_EMAIL` on Jira Cloud) set;
- a CSV you exported: `--stories-csv stories.csv` (columns Issue key, Summary, Description);
- GitHub issues: `--github-issues` (the story is the issue the pull request closes).

```
export GITHUB_TOKEN=...            # the read-only token above
python3 pr_audit_export.py --repo your-org/your-repo --since 2026-11-01 --limit 30 \
    --jira-url https://your-site.atlassian.net
```
The bundle holds your diffs and stories. It stays on your machine. Env files, anything named `*secret*`,
keys, certificates and lockfiles are left out by default; add `--exclude <glob>` for more.

## 3. Draft and grade with your own model key (10 minutes)
**Model key.** Exactly one of `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` (add `--provider` if both are set).
**Two models.** `--draft-model` and `--grade-model` must be two different models from that provider; the
script refuses one model for both.
```
export ANTHROPIC_API_KEY=...       # or OPENAI_API_KEY with --provider openai
python3 pr_audit_local.py pr_audit_bundle.json --draft-model <model A> --grade-model <model B> \
    --results results.json --spot-check-sheet spot_check.csv
```
It prints the endpoint, both models and the number of characters it will send, and asks before sending
anything. The token cost is on your own account. A pull request whose model call failed is marked
"not checked" with the reason; nothing is guessed.

## 4. Spot-check the grader yourself (as long as you want to spend)
Open `spot_check.csv`. For each row you check, read the pull request and the story and put an `x` in exactly
one of `agree`, `disagree` or `unsure`. Delete the rows you do not check; never leave a row unmarked. Check
every `not_met` row if you can: those are the flags.

## 5. Score it (1 minute, no model is called)
```
python3 pr_audit_local.py --from-results results.json --score spot_check.csv --out readout.md
```
It prints your agreement rate, the agreement on `not_met` verdicts alone (how often a flag is a false flag)
and the confirmed misses on pull requests that already had a non-author approval and green CI, and appends
them to `readout.md` as one reviewer's check, not a benchmark.

## 6. Optional: every week in your own CI
Copy both scripts unchanged to `.github/pr-audit/` in your repository and `pr_audit_scheduled.yml` to
`.github/workflows/pr-audit.yml`. The header of that file lists the secret and the variables to set. The job
checks both scripts against the SHA-256 values in the workflow (the same values as in `SHA256SUMS`) and
stops on any mismatch. It uses the job's own read-only `GITHUB_TOKEN` and uploads only `readout.md` and
`results.json` to the run's artifacts in your repository.

## What this is and is not
- It runs on your machine (or your own CI runner) with your own model provider. It is not a GruteAI
  deployment, and GruteAI never sees it run.
- GruteAI's hosted product is multi-tenant SaaS. Security status: SOC 2 Type II readiness in progress.
- There is no published sample result yet. Any number you get comes from your own run and your own check.
- If you want a read-out call, you can send GruteAI `readout.md` only. You never have to send anything else.
