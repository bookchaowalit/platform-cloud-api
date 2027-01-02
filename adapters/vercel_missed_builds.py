#!/usr/bin/env python3
"""Read-only report of Vercel projects whose production build is behind their Git branch.

Production builds are paused through 2027-01-13, so commits reach the production branch without
being deployed. For each project of the Vercel team this compares the date of the latest commit on
its production branch (GitHub) with the creation date of its latest READY production deployment:

* ``stale``: the commit is newer than the deployment.
* ``up_to_date``: the deployment was built from that commit, or is newer than it.
* ``unknown``: a date is missing or could not be read, or the deployment is newer but was built
  from another commit (a redeploy of an older one, for example). Never counted as stale.

A commit counts even when Vercel would have skipped its build, for example a change in another
directory of a monorepo. Only projects linked to github.com can be compared.

Every request to Vercel and GitHub is a GET; the report cannot start a build or a deployment.
Credentials come from ``auth_resolver`` and are never printed.

Usage:
    SECRETS_PROVIDER=infisical INFISICAL_CLI_ENABLED=1 python3 adapters/vercel_missed_builds.py
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from auth_resolver import resolve_provider_auth  # noqa: E402 (sibling import after sys.path setup)
from cloud_cost_check import VERCEL_TEAM_ID  # noqa: E402 (sibling import)
from cloud_providers import get_provider  # noqa: E402 (sibling import)

BUILD_PAUSE_THROUGH = date(2027, 1, 13)
VERCEL_API = "https://api.vercel.com"
GITHUB_API = "https://api.github.com"
USER_AGENT = "solo-empire-vercel-missed-builds-readonly/1"
PAGE_SIZE = 100
MAX_PAGES = 50
STATUSES = ("stale", "unknown", "up_to_date")  # also the order of the report

Getter = Callable[[str, str], Any]


class ReadError(RuntimeError):
    """A provider could not be read; the message is safe to print."""


def get_json(url: str, token: str) -> Any:
    """One GET request. There is no way to pass a body or another method."""
    if not url.startswith((f"{VERCEL_API}/", f"{GITHUB_API}/")):
        raise ValueError("only the Vercel and GitHub APIs are read")
    request = urllib.request.Request(  # nosemgrep
        url,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
        },
        method="GET",
    )
    # https-only, fixed provider URLs (checked above).
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # nosemgrep
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise ReadError(f"HTTP {exc.code}") from None
    except OSError:
        raise ReadError("unreachable") from None
    except ValueError:
        raise ReadError("unreadable response") from None


def list_projects(token: str, get: Getter) -> list[dict[str, Any]]:
    """Every project of the team. An incomplete list raises: it would hide stale projects."""
    projects: list[dict[str, Any]] = []
    query = {"teamId": VERCEL_TEAM_ID, "limit": str(PAGE_SIZE)}
    for _ in range(MAX_PAGES):
        page = get(f"{VERCEL_API}/v10/projects?{urlencode(query)}", token)
        if not isinstance(page, dict) or not isinstance(page.get("projects"), list):
            raise ReadError("unreadable project list")
        projects += page["projects"]
        following = (page.get("pagination") or {}).get("next")
        if not following:
            return projects
        query["from"] = str(following)
    raise ReadError(f"project list longer than {MAX_PAGES} pages")


def latest_deployment(
    project_id: str, token: str, get: Getter
) -> tuple[datetime, str | None] | None:
    """Creation date and commit of the latest READY production deployment.

    The creation date, not the date the build ended: a commit pushed during a build is not in it.
    """
    query = urlencode(
        {
            "teamId": VERCEL_TEAM_ID,
            "projectId": project_id,
            "target": "production",
            "state": "READY",
            "limit": "20",
        }
    )
    page = get(f"{VERCEL_API}/v7/deployments?{query}", token)
    if not isinstance(page, dict) or not isinstance(page.get("deployments"), list):
        raise ReadError("unreadable deployment list")
    ready = [
        d
        for d in page["deployments"]
        if d.get("target") == "production"
        and (d.get("readyState") or d.get("state")) == "READY"
    ]
    if not ready:
        return None
    try:
        latest = max(ready, key=lambda d: d["created"])
        created = datetime.fromtimestamp(latest["created"] / 1000, UTC)
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ReadError("deployment without a readable date") from None
    return created, (latest.get("meta") or {}).get("githubCommitSha")


def latest_commit(
    link: dict[str, Any], token: str | None, get: Getter
) -> tuple[datetime, str]:
    """Commit date and SHA of the head of the production branch."""
    if not link:
        raise ReadError("no Git repository linked")
    if link.get("type") not in ("github", "github-limited"):
        raise ReadError(f"{link.get('type')} repositories are not read")
    org, repo, branch = (link.get(k) for k in ("org", "repo", "productionBranch"))
    if not (org and repo and branch):
        raise ReadError("repository or production branch not given by Vercel")
    if not token:
        raise ReadError("no GitHub credential")
    commit = get(
        f"{GITHUB_API}/repos/{quote(org, safe='')}/{quote(repo, safe='')}"
        f"/commits/heads/{quote(branch)}",
        token,
    )
    try:
        # The committer date: a rebase or a merge keeps an older author date.
        moment = datetime.fromisoformat(commit["commit"]["committer"]["date"])
        return moment.astimezone(UTC), str(commit["sha"])
    except (KeyError, TypeError, ValueError):
        raise ReadError("commit without a readable date") from None


def check_project(
    project: dict[str, Any], vercel_token: str, github_token: str | None, get: Getter
) -> dict[str, Any]:
    """One row of the report. What cannot be read is named in ``notes``."""
    commit = deployment = None
    notes = []
    try:
        commit = latest_commit(project.get("link") or {}, github_token, get)
    except ReadError as exc:
        notes.append(f"commit: {exc}")
    try:
        deployment = latest_deployment(project["id"], vercel_token, get)
        if deployment is None:
            notes.append("deployment: no READY production deployment")
    except ReadError as exc:
        notes.append(f"deployment: {exc}")

    status = "unknown"
    if commit and deployment:
        same_commit = commit[1] == deployment[1]
        if commit[0] > deployment[0] and not same_commit:
            status = "stale"
        elif same_commit or not deployment[1]:
            status = "up_to_date"
        else:
            notes.append("deployment is newer, but built from another commit")
    return {
        "project": project["name"],
        "status": status,
        "latest_commit": commit[0] if commit else None,
        "last_ready_deployment": deployment[0] if deployment else None,
        "notes": notes,
    }


def build_report(
    vercel_token: str, github_token: str | None, get: Getter = get_json
) -> list[dict[str, Any]]:
    """All projects: stale first, then unknown, then up to date."""
    rows = [
        check_project(project, vercel_token, github_token, get)
        for project in list_projects(vercel_token, get)
    ]
    return sorted(rows, key=lambda r: (STATUSES.index(r["status"]), r["project"]))


def format_report(rows: list[dict[str, Any]]) -> str:
    def shown(moment: datetime | None) -> str:
        return f"{moment:%Y-%m-%d %H:%M}" if moment else "unavailable"

    width = max([len("PROJECT"), *(len(r["project"]) for r in rows)])
    lines = [
        f"Vercel production builds are paused through {BUILD_PAUSE_THROUGH}. Read-only report, dates in UTC.",
        f"{'STATUS':10}  {'PROJECT':{width}}  {'LATEST COMMIT':16}  LAST READY DEPLOYMENT",
    ]
    for r in rows:
        line = (
            f"{r['status']:10}  {r['project']:{width}}  {shown(r['latest_commit']):16}"
            f"  {shown(r['last_ready_deployment']):16}"
        )
        if r["notes"]:
            line += f"  ({'; '.join(r['notes'])})"
        lines.append(line.rstrip())
    counts = Counter(r["status"] for r in rows)
    lines.append(" ".join(f"{s}={counts[s]}" for s in STATUSES))
    return "\n".join(lines)


def main() -> int:
    vercel_token = resolve_provider_auth(get_provider("vercel")).credential
    if not vercel_token:
        print("no report: no Vercel credential", file=sys.stderr)
        return 1
    github_token = resolve_provider_auth(get_provider("github")).credential
    try:
        rows = build_report(vercel_token, github_token)
    except ReadError as exc:
        print(f"no report: Vercel projects: {exc}", file=sys.stderr)
        return 1
    print(format_report(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
