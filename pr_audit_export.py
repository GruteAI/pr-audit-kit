#!/usr/bin/env python3
"""Build a GruteAI PR audit bundle on your own machine, with your own read-only token.

The "no vendor access" option for the Build Agent PR audit (docs/gtm/BUILD_AGENT_PR_AUDIT.md). You run this
file; GruteAI never gets a connection to your repository or your Jira. It:

1. reads each merged pull request and its merged diff from GitHub with YOUR token (GITHUB_TOKEN), using
   ``GET /repos/{repo}/pulls/{n}`` and ``GET /repos/{repo}/compare/{base}...{head}``;
1a. reads what each pull request already passed, with the same token and read calls only:
   ``GET /repos/{repo}/pulls/{n}/reviews`` (who approved it, other than its author, and which reviewers are
   bots such as copilot-pull-request-reviewer[bot]) and, for the head commit,
   ``GET /repos/{repo}/commits/{sha}/check-runs`` and ``GET /repos/{repo}/commits/{sha}/status`` (CI green,
   failed or none). A read that fails (for example 403 when the token lacks Checks or Commit statuses read)
   is recorded as "unknown", never guessed;
2. reads each pull request's story from Jira with YOUR token (JIRA_TOKEN, plus JIRA_EMAIL on Jira Cloud) or,
   for a public Jira, with no token (--jira-anonymous), or
   from a CSV of stories you exported, or from the GitHub issue the pull request closes;
3. drops files that match the exclusions (by default env files, anything named *secret*, keys, certificates
   and lockfiles) and keeps each diff within --max-diff characters (whole files only);
4. writes ``pr_audit_bundle.json`` and prints a preview: pull requests, story keys, files included and excluded,
   total characters.

It never uploads anything. Read the bundle, redact what you want, and only then send it (the upload is
``POST /api/v1/tenant/context/contracts/pr-audits/upload``). Note that the diff and story text in the bundle
DO leave your environment when you upload it: GruteAI grades them on its SaaS and does not keep the diff
after grading. Each item also carries ``passed`` (approvals, bot reviewers, CI); the upload ignores it.

For the read-out's cycle time each item carries, when the source gives them, ``pr_created_at`` and
``pr_merged_at`` (GitHub's own times for the pull request) and ``story_created_at`` (Jira's ``created``, the
GitHub issue's ``created_at``, or a CSV ``created`` column). Only ISO 8601 times with a time zone are written;
anything else is left out (that pull request is then "not measured"), never guessed.

Python 3.8+, standard library only. Nothing to install.

Examples
  export GITHUB_TOKEN=...                      # fine-grained, read-only: Contents + Pull requests + Metadata
                                               # (+ Checks + Commit statuses to read CI; else CI is "unknown")
  python3 pr_audit_export.py --repo acme/billing --prs 412,415,431 \\
      --jira-url https://acme.atlassian.net    # with JIRA_EMAIL and JIRA_TOKEN set
  python3 pr_audit_export.py --repo acme/billing --since 2026-11-01 --stories-csv stories.csv
  python3 pr_audit_export.py --repo psf/requests --since 2026-10-01 --github-issues
  python3 pr_audit_export.py --repo apache/kafka --since 2026-11-01 \\
      --jira-url https://issues.apache.org/jira --jira-anonymous    # public Jira, no token
"""

from __future__ import annotations

import argparse
import base64
import csv
import fnmatch
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

MAX_PRS = 30  # the audit's own limit
MAX_DIFF = 60_000  # the verifier's diff cap: the upload refuses a longer diff
MAX_STORY = 8_000  # the drafting prompt's story cap: the upload refuses a longer story
DEFAULT_EXCLUDES = [
    "*.env",
    ".env",
    ".env.*",
    "*secret*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "Pipfile.lock",
    "Cargo.lock",
    "go.sum",
    "Gemfile.lock",
    "composer.lock",
    "*.lock",
]
DEFAULT_KEY_REGEX = r"\b([A-Z][A-Z0-9]+-\d+)\b"
# "Fixes #12", "closes owner/repo#12", "resolves https://github.com/owner/repo/issues/12" in a pull request
# body (GitHub's own closing keywords)
CLOSES_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+"
    r"(?:https?://[^\s/]+/([\w.-]+/[\w.-]+)/issues/|([\w.-]+/[\w.-]+)?#)(\d+)\b",
    re.IGNORECASE,
)
_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")
UNKNOWN = "unknown"
CI_OK = {"success", "neutral", "skipped"}
CI_FAILED = {"failure", "cancelled", "timed_out", "startup_failure"}


# ── pure helpers (unit-tested, no network) ─────────────────────────────────────────────────────────


def split_diff(diff: str) -> List[Tuple[str, str]]:
    """A unified git diff split into (path, text) per file, in order. Text before the first header is
    dropped (there is none in a GitHub diff)."""
    out: List[Tuple[str, str]] = []
    path, buf = None, []  # type: Optional[str], List[str]
    for line in diff.splitlines(keepends=True):
        m = _DIFF_HEADER.match(line.rstrip("\n"))
        if m:
            if path is not None:
                out.append((path, "".join(buf)))
            path, buf = m.group(2), [line]
        elif path is not None:
            buf.append(line)
    if path is not None:
        out.append((path, "".join(buf)))
    return out


def is_excluded(path: str, patterns: Iterable[str]) -> Optional[str]:
    """The first pattern that matches the path or its file name (case-insensitive), or None."""
    p = path.lower()
    name = p.rsplit("/", 1)[-1]
    for pat in patterns:
        q = pat.lower()
        if fnmatch.fnmatch(p, q) or fnmatch.fnmatch(name, q):
            return pat
    return None


def filter_diff(diff: str, patterns: Iterable[str], max_chars: int) -> Dict[str, Any]:
    """Drop excluded files, then keep whole files in order while the total stays within ``max_chars``.
    Returns the kept diff and what was included, excluded (with the matching pattern) and left out for size."""
    patterns = list(patterns)
    kept: List[str] = []
    included: List[str] = []
    excluded: List[Dict[str, str]] = []
    over: List[str] = []
    total = 0
    for path, text in split_diff(diff):
        hit = is_excluded(path, patterns)
        if hit:
            excluded.append({"path": path, "pattern": hit})
            continue
        if total + len(text) > max_chars:
            over.append(path)
            continue
        kept.append(text)
        included.append(path)
        total += len(text)
    return {
        "diff": "".join(kept),
        "included": included,
        "excluded": excluded,
        "left_out_for_size": over,
        "truncated": bool(over),
    }


def story_key(text: str, regex: str) -> Optional[str]:
    m = re.search(regex, text or "")
    if not m:
        return None
    return m.group(1) if m.groups() else m.group(0)


def closed_issue(body: str, repo: Optional[str] = None) -> Optional[int]:
    """The first issue of ``repo`` the body says it closes (an issue in another repository is ignored)."""
    for m in CLOSES_RE.finditer(body or ""):
        other = m.group(1) or m.group(2)
        if other and repo and other.lower() != repo.lower():
            continue
        return int(m.group(3))
    return None


def story_text(summary: str, description: str) -> Tuple[str, bool]:
    """The story as the drafting model sees it, cut to ``MAX_STORY`` (True when it was cut)."""
    text = (summary or "").strip()
    if (description or "").strip():
        text = f"{text}\n\n{description.strip()}"
    return text[:MAX_STORY], len(text) > MAX_STORY


def stories_from_csv(path: str) -> Dict[str, Dict[str, str]]:
    """Stories from a CSV export. Accepts Jira's own export headers ("Issue key", "Summary", "Description")
    or plain ``key,summary,description`` (and an optional url / link column)."""
    out: Dict[str, Dict[str, str]] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            norm = {(k or "").strip().lower(): (v or "") for k, v in row.items()}
            key = (norm.get("issue key") or norm.get("key") or "").strip()
            if not key:
                continue
            out[key] = {
                "summary": norm.get("summary", ""),
                "description": norm.get("description", ""),
                "url": (norm.get("url") or norm.get("link") or "").strip(),
                "created": (norm.get("created") or "").strip(),
            }
    return out


def is_bot(user: Optional[Dict[str, Any]]) -> bool:
    u = user or {}
    return u.get("type") == "Bot" or str(u.get("login") or "").lower().endswith("[bot]")


def review_summary(reviews: List[Dict[str, Any]], author: Optional[str]) -> Dict[str, List[str]]:
    """From ``pulls/{n}/reviews`` (oldest first, as GitHub lists them): the logins, other than the author, whose
    latest deciding review (APPROVED, CHANGES_REQUESTED or DISMISSED; a later COMMENTED review does not undo an
    approval, as on GitHub) is APPROVED, and the logins of every bot that reviewed, in first-seen order."""
    latest: Dict[str, str] = {}
    order: List[str] = []
    bots: List[str] = []
    me = (author or "").lower()
    for r in reviews:
        user = r.get("user") or {}
        login = str(user.get("login") or "")
        if not login:
            continue
        if is_bot(user) and login not in bots:
            bots.append(login)
        state = str(r.get("state") or "").upper()
        if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            if login not in latest:
                order.append(login)
            latest[login] = state
    approvals = [lg for lg in order if latest[lg] == "APPROVED" and lg.lower() != me]
    return {"non_author_approvals": approvals, "bot_reviewers": bots}


def ci_outcome(check_runs: List[Dict[str, Any]], status: Dict[str, Any]) -> str:
    """green | failed | none | unknown from the head commit's check-runs and its combined status. green: every
    check-run completed as success/neutral/skipped and the combined status is success or has no statuses.
    A check still running, or a conclusion outside those sets, is unknown, never assumed green."""
    statuses = status.get("statuses") or []
    n_status = int(status.get("total_count") or len(statuses))
    state = str(status.get("state") or "").lower()
    if not check_runs and n_status == 0:
        return "none"
    conclusions = [str(c.get("conclusion") or "").lower() for c in check_runs]
    if any(c in CI_FAILED for c in conclusions) or (n_status and state in ("failure", "error")):
        return "failed"
    runs_ok = all(
        str(c.get("status") or "").lower() == "completed" and str(c.get("conclusion") or "").lower() in CI_OK
        for c in check_runs
    )
    status_ok = n_status == 0 or state == "success"
    return "green" if runs_ok and status_ok else UNKNOWN


def iso_time(v: Any) -> Optional[str]:
    """``v`` as ``YYYY-MM-DDTHH:MM:SS[.ffffff]+HH:MM`` when it is an ISO 8601 time with a time zone (``Z``,
    ``+00:00`` or Jira's ``+0000``; the same instant, only reformatted), else None."""
    if not isinstance(v, str) or not v.strip():
        return None
    t = v.strip()
    s = t[:-1] + "+00:00" if t.endswith("Z") else t
    m = re.match(r"^(.*[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)([+-])(\d{2}):?(\d{2})$", s)
    if not m:
        return None
    base = re.sub(r"\.(\d{1,6})\d*$", lambda x: "." + x.group(1).ljust(6, "0"), m.group(1))
    out = f"{base}{m.group(2)}{m.group(3)}:{m.group(4)}"
    try:
        datetime.fromisoformat(out)
    except ValueError:
        return None
    return out


def bundle_item(
    pr: Dict[str, Any],
    key: Optional[str],
    story: Dict[str, str],
    filtered: Dict[str, Any],
    passed: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One item in the upload shape (core-api ``POST …/pr-audits/upload``)."""
    text, _ = story_text(story.get("summary", ""), story.get("description", ""))
    item = {
        "pr": int(pr["number"]),
        "story_key": key,
        "story_text": text,
        "diff": filtered["diff"],
        "merged": True,
        "pr_url": pr.get("html_url") or None,
        "story_url": story.get("url") or None,
        "diff_truncated": bool(filtered["truncated"]),
    }
    # Cycle time inputs: only real ISO times from the sources; a missing or unreadable one is left out.
    for field, value in (
        ("story_created_at", story.get("created")),
        ("pr_created_at", pr.get("created_at")),
        ("pr_merged_at", pr.get("merged_at")),
    ):
        t = iso_time(value)
        if t:
            item[field] = t
    if passed is not None:
        item["passed"] = passed
    return item


def passed_line(passed: Optional[Dict[str, Any]]) -> str:
    """'approved by N (bots: ...), CI: green', with 'unknown' wherever a read failed."""
    if not isinstance(passed, dict):
        return "not recorded by the exporter"
    appr = passed.get("non_author_approvals")
    bots = passed.get("bot_reviewers")
    a = f"approved by {len(appr)}" if isinstance(appr, list) else "approvals unknown"
    if isinstance(bots, list):
        b = f" (bots: {', '.join(bots) if bots else 'none'})"
    else:
        b = " (bots: unknown)"
    return f"{a}{b}, CI: {passed.get('ci') or UNKNOWN}"


def build_bundle(repo: str, title: Optional[str], items: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not items:
        raise ValueError("no pull request could be included; see the preview")
    if len(items) > MAX_PRS:
        raise ValueError(f"an audit takes at most {MAX_PRS} pull requests")
    return {"repo": repo, "title": title, "items": items}


def preview(bundle: Optional[Dict[str, Any]], report: List[Dict[str, Any]]) -> str:
    lines = []
    total = 0
    for r in report:
        if r.get("skipped"):
            lines.append(f"  #{r['pr']}: SKIPPED - {r['skipped']}")
            continue
        chars = r["diff_chars"] + r["story_chars"]
        total += chars
        lines.append(
            f"  #{r['pr']}  story {r['story_key'] or '-'}  diff {r['diff_chars']:,} chars"
            f"  story {r['story_chars']:,} chars{'  (story cut to 8,000)' if r['story_cut'] else ''}"
        )
        if "passed" in r:
            lines.append(f"      already passed: {passed_line(r['passed'])}")
        for p in r["included"]:
            lines.append(f"      + {p}")
        for e in r["excluded"]:
            lines.append(f"      - {e['path']}   (excluded: {e['pattern']})")
        for p in r["left_out_for_size"]:
            lines.append(f"      - {p}   (left out: over --max-diff)")
    n = len(bundle["items"]) if bundle else 0
    head = [
        f"Pull requests in the bundle: {n} of {len(report)}",
        f"Total characters that would be sent: {total:,}",
        "",
    ]
    tail = ["", "Nothing has been sent."]
    if bundle:
        tail += [
            "Review the bundle file (redact anything you want), then upload it.",
            "The diffs and story text in it leave your environment when you upload it.",
        ]
    return "\n".join(head + lines + tail)


# ── network (GitHub REST + Jira REST, reads only) ─────────────────────────────────────────────────


class Http:
    def __init__(self, base: str, headers: Dict[str, str]):
        self.base = base.rstrip("/")
        self.headers = headers

    def get(self, path: str, accept: str = "application/vnd.github+json", raw: bool = False):
        req = urllib.request.Request(self.base + path, headers={**self.headers, "Accept": accept})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:  # noqa: S310 (https base given by the user)
                data = r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"GET {path} answered {e.code}") from None
        return data if raw else json.loads(data)


def github(api: str) -> Http:
    h = {"User-Agent": "pr-audit-export", "X-GitHub-Api-Version": "2022-11-28"}
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    else:
        print("note: GITHUB_TOKEN is not set; public repositories only, 60 requests an hour", file=sys.stderr)
    return Http(api, h)


def jira(url: str, anonymous: bool = False) -> Http:
    """Jira with your token, or with ``anonymous`` no Authorization header at all: a public Jira such as
    https://issues.apache.org/jira serves public issues without a login. A JIRA_TOKEN that is set is
    ignored (with a warning) when ``anonymous`` is asked for, never sent."""
    tok = os.environ.get("JIRA_TOKEN", "").strip()
    if anonymous:
        if tok:
            print("warning: --jira-anonymous ignores JIRA_TOKEN; no token is sent", file=sys.stderr)
        print("note: anonymous Jira: public issues only", file=sys.stderr)
        return Http(url, {"User-Agent": "pr-audit-export"})
    if not tok:
        raise SystemExit(
            "--jira-url needs JIRA_TOKEN in the environment (and JIRA_EMAIL on Jira Cloud), "
            "or --jira-anonymous for a public Jira"
        )
    email = os.environ.get("JIRA_EMAIL", "").strip()
    auth = (
        "Basic " + base64.b64encode(f"{email}:{tok}".encode()).decode()
        if email
        else f"Bearer {tok}"  # Jira Server / Data Center personal access token
    )
    return Http(url, {"User-Agent": "pr-audit-export", "Authorization": auth})


def _get_all(gh: Http, path: str, key: Optional[str] = None, pages: int = 10) -> List[Dict[str, Any]]:
    """Every row of a paged GitHub list (per_page=100). ``key`` names the list inside an object answer
    (check-runs answers ``{total_count, check_runs}``)."""
    out: List[Dict[str, Any]] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, pages + 1):
        data = gh.get(f"{path}{sep}per_page=100&page={page}")
        rows = data.get(key) if key else data
        if not isinstance(rows, list):
            raise RuntimeError(f"GET {path} answered an unexpected shape")
        out.extend(rows)
        if len(rows) < 100:
            return out
    raise RuntimeError(f"GET {path} has more than {pages * 100} rows")


def read_passed(gh: Http, repo: str, pr: Dict[str, Any]) -> Dict[str, Any]:
    """What the pull request already passed. Each part that cannot be read is "unknown", never guessed."""
    n = int(pr["number"])
    author = ((pr.get("user") or {}).get("login")) or None
    out: Dict[str, Any] = {}
    try:
        out.update(review_summary(_get_all(gh, f"/repos/{repo}/pulls/{n}/reviews"), author))
    except (RuntimeError, urllib.error.URLError, ValueError, OSError):
        out.update(non_author_approvals=UNKNOWN, bot_reviewers=UNKNOWN)
    sha = (pr.get("head") or {}).get("sha")
    try:
        if not sha:
            raise RuntimeError("no head commit")
        runs = _get_all(gh, f"/repos/{repo}/commits/{sha}/check-runs", key="check_runs")
        status = gh.get(f"/repos/{repo}/commits/{sha}/status")
        if not isinstance(status, dict):
            raise RuntimeError("unexpected status answer")
        out["ci"] = ci_outcome(runs, status)
    except (RuntimeError, urllib.error.URLError, ValueError, OSError):
        out["ci"] = UNKNOWN
    return out


def merged_since(gh: Http, repo: str, since: str, limit: int) -> List[int]:
    cutoff = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)
    found: List[int] = []
    for page in range(1, 11):
        rows = gh.get(
            f"/repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page=100&page={page}"
        )
        if not rows:
            break
        for r in rows:
            m = r.get("merged_at")
            if m and datetime.fromisoformat(m.replace("Z", "+00:00")) >= cutoff:
                found.append(int(r["number"]))
        last = rows[-1].get("updated_at") or ""
        if last and datetime.fromisoformat(last.replace("Z", "+00:00")) < cutoff:
            break
    return sorted(set(found), reverse=True)[:limit]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, help="owner/name")
    sel = ap.add_mutually_exclusive_group(required=True)
    sel.add_argument("--prs", help="comma-separated merged pull request numbers")
    sel.add_argument("--since", help="every pull request merged on or after this date (YYYY-MM-DD)")
    ap.add_argument("--limit", type=int, default=MAX_PRS, help=f"at most this many (max {MAX_PRS})")
    ap.add_argument("--key-regex", default=DEFAULT_KEY_REGEX, help="story key in the PR title or branch")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--jira-url", help="https://your-site.atlassian.net (JIRA_TOKEN, JIRA_EMAIL in the env)")
    src.add_argument("--stories-csv", help="a CSV of stories: Issue key, Summary, Description")
    src.add_argument("--github-issues", action="store_true", help="the story is the issue the PR closes")
    ap.add_argument(
        "--jira-anonymous",
        action="store_true",
        help="with --jira-url: send no token (a public Jira such as issues.apache.org; public issues only)",
    )
    ap.add_argument("--exclude", action="append", default=[], help="extra glob to leave out (repeatable)")
    ap.add_argument("--max-diff", type=int, default=MAX_DIFF, help=f"per pull request (max {MAX_DIFF})")
    ap.add_argument("--github-api", default=os.environ.get("GITHUB_API_URL", "https://api.github.com"))
    ap.add_argument("--title", default=None)
    ap.add_argument("--out", default="pr_audit_bundle.json")
    a = ap.parse_args(argv)

    if a.jira_anonymous and not a.jira_url:
        raise SystemExit("--jira-anonymous needs --jira-url")
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", a.repo):
        raise SystemExit("--repo must be owner/name")
    max_diff = min(max(a.max_diff, 1000), MAX_DIFF)
    limit = min(max(a.limit, 1), MAX_PRS)
    patterns = DEFAULT_EXCLUDES + list(a.exclude)
    gh = github(a.github_api)
    numbers = (
        [int(x) for x in a.prs.split(",") if x.strip()][:limit]
        if a.prs
        else merged_since(gh, a.repo, a.since, limit)
    )
    csv_stories = stories_from_csv(a.stories_csv) if a.stories_csv else {}
    jr = jira(a.jira_url, anonymous=a.jira_anonymous) if a.jira_url else None

    items: List[Dict[str, Any]] = []
    report: List[Dict[str, Any]] = []
    for n in numbers:
        try:
            pr = gh.get(f"/repos/{a.repo}/pulls/{n}")
            if not pr.get("merged"):
                report.append({"pr": n, "skipped": "not merged"})
                continue
            if a.github_issues:
                issue = closed_issue(pr.get("body") or "", a.repo)
                if issue is None:
                    report.append({"pr": n, "skipped": "the body names no issue it closes"})
                    continue
                key = f"#{issue}"
                iss = gh.get(f"/repos/{a.repo}/issues/{issue}")
                story = {"summary": iss.get("title") or "", "description": iss.get("body") or "",
                         "url": iss.get("html_url") or "", "created": iss.get("created_at") or ""}
            else:
                key = story_key(f"{pr.get('title') or ''} {(pr.get('head') or {}).get('ref') or ''}", a.key_regex)
                if not key:
                    report.append({"pr": n, "skipped": "no story key in the title or branch"})
                    continue
                if jr is not None:
                    f = jr.get(f"/rest/api/2/issue/{urllib.parse.quote(key)}?fields=summary,description,created",
                               accept="application/json")
                    fields = f.get("fields") or {}
                    story = {"summary": fields.get("summary") or "",
                             "description": fields.get("description") or "",
                             "url": f"{a.jira_url.rstrip('/')}/browse/{key}",
                             "created": fields.get("created") or ""}
                else:
                    story = csv_stories.get(key)
                    if story is None:
                        report.append({"pr": n, "skipped": f"story {key} is not in the CSV"})
                        continue
            base = (pr.get("base") or {}).get("sha")
            head = (pr.get("head") or {}).get("sha")
            diff = gh.get(f"/repos/{a.repo}/compare/{base}...{head}", accept="application/vnd.github.diff",
                          raw=True)
        except RuntimeError as e:
            report.append({"pr": n, "skipped": str(e)})
            continue
        filtered = filter_diff(diff, patterns, max_diff)
        if not filtered["diff"].strip():
            report.append({"pr": n, "skipped": "nothing left after the exclusions and size cap"})
            continue
        text, cut = story_text(story.get("summary", ""), story.get("description", ""))
        if not text.strip():
            report.append({"pr": n, "skipped": f"story {key} has no text"})
            continue
        item = bundle_item(pr, key, story, filtered, read_passed(gh, a.repo, pr))
        items.append(item)
        report.append({"pr": n, "story_key": key, "diff_chars": len(item["diff"]), "story_chars": len(text),
                       "story_cut": cut, "included": filtered["included"], "excluded": filtered["excluded"],
                       "left_out_for_size": filtered["left_out_for_size"], "passed": item["passed"]})

    try:
        bundle = build_bundle(a.repo, a.title, items)
    except ValueError as e:
        print(preview(None, report))
        print(f"\nNo bundle written: {e}", file=sys.stderr)
        return 1
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(bundle, f, indent=2)
    print(preview(bundle, report))
    print(f"\nWrote {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
