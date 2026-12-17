#!/usr/bin/env python3
"""Daily cloud cost check with budget alerts.

Reads what the paid cloud accounts will cost this month and posts the result to
heartbeat ``cloud-costs`` of the uptime monitor (platform-uptime-worker).
``ok`` is false when a budget is (projected to be) exceeded, a free account
starts charging, or a provider cannot be read, so the monitor alerts at once.

Providers (read-only; credentials come from ``secret_resolver``, normally the
workstation's Infisical login with ``SECRETS_PROVIDER=infisical``):

* Railway: month-to-date usage of the workspace, projected to the end of the
  billing period, against ``RAILWAY_BUDGET_USD`` and the workspace usage limit.
  Also the cost of each project (usage per project times Railway's resource
  prices; informational, it never alerts).
* Cloudflare: paid subscriptions (any price above 0 alerts) and the R2 storage
  estimate from ``cloudflare_r2_usage`` against ``R2_BUDGET_USD``.
* Vercel: the team plan must be ``VERCEL_PLAN`` (default ``pro``, the owner's
  upgrade of 2026-12-13) and the charges billed in the last 30 days must stay
  within ``VERCEL_BUDGET_USD`` (default 25: the $20 seat plus a margin).
* Neon: every organization must stay on the free plan.
* Railway volumes: any volume over ``RAILWAY_VOLUME_MAX_PCT`` (default 80) percent full
  alerts, so a filling volume (awesome-atlas grows ~60 MB a day) is seen weeks ahead.

Render is not read: no Render API key is stored; its paid services are
suspended. Secret values stay in memory and are never printed.

Usage:
    python3 adapters/cloud_cost_check.py            # check, print, post heartbeat
    python3 adapters/cloud_cost_check.py --dry-run  # check and print only
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from secret_resolver import get_secret  # noqa: E402 (sibling import after sys.path setup)
from cloudflare_r2_usage import run_metrics as run_r2_metrics  # noqa: E402 (sibling import)

SCHEMA = "solo-empire.cloud-cost-check.v1"
USER_AGENT = "solo-empire-cloud-cost-check/1"
RAILWAY_API = "https://backboard.railway.com/graphql/v2"
RAILWAY_WORKSPACE_ID = "b98db09f-4d8f-4cb5-a4cc-2340f8381662"
# USD per unit of each usage measurement, from docs.railway.com/pricing/plans
# ("Resource usage pricing", read 2026-12-08). The API reports usage, not money.
# Builds are free. Checked against the workspace total: 99.8 % on 2026-12-08.
RAILWAY_PRICES = {
    "CPU_USAGE": 0.000463,  # vCPU-minute ($20 / vCPU / month)
    "MEMORY_USAGE_GB": 0.000231,  # GB-minute ($10 / GB / month)
    "NETWORK_TX_GB": 0.05,  # GB of egress
    "DISK_USAGE_GB": 0.000003472222222,  # volume GB-minute ($0.15 / GB / month)
}
RAILWAY_PROJECT_MIN_USD = 0.01  # smaller projects are summed, not listed
VERCEL_TEAM_ID = "team_APNFvAx5YstCawatQ1MBneND"
HEARTBEAT_URL = "https://monitor.bookchaowalit.com/heartbeat/cloud-costs"
HEARTBEAT_SECRET_PATH = "/monitoring"
STATE_DIR = Path(
    os.environ.get(
        "CLOUD_COST_STATE_DIR", Path.home() / ".local/state/cloud-cost-check"
    )
)

Fetcher = Callable[..., Any]
SecretGetter = Callable[[str], str | None]


class HttpError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.body = body[:300]


def _http(
    url: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
    jsonl: bool = False,
) -> Any:
    """One bounded HTTPS request with a bearer token; JSON in and out.

    With ``jsonl`` the body is JSON Lines and a list of records comes back.
    """
    if not url.startswith("https://"):
        raise ValueError("only https URLs are allowed")
    request = urllib.request.Request(  # nosemgrep
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST" if body is not None else "GET",
    )
    # https-only, fixed provider URLs (checked above).
    try:
        response = urllib.request.urlopen(request, timeout=30)  # nosemgrep
        with response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise HttpError(exc.code, exc.read().decode("utf-8", "replace")) from None
    if jsonl:
        return [json.loads(line) for line in raw.splitlines() if line.strip()]
    return json.loads(raw) if raw.strip() else {}


def _require(getter: SecretGetter, name: str) -> str:
    value = getter(name)
    if not value:
        raise RuntimeError(f"{name} not available")
    return value


def _budget(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def railway_projects(
    token: str, fetch: Fetcher, start: str, end: str, share: float
) -> dict[str, Any]:
    """Cost of each Railway project this billing period (usage times RAILWAY_PRICES).

    ``share`` is the elapsed part of the period, used to project each project to its end.
    """
    usage = fetch(
        RAILWAY_API,
        token=token,
        body={
            "query": """query($w:String!,$s:DateTime!,$e:DateTime!,$m:[MetricMeasurement!]!){
              usage(workspaceId:$w,startDate:$s,endDate:$e,measurements:$m,groupBy:[PROJECT_ID]){
              measurement value tags { projectId } } }""",
            "variables": {
                "w": RAILWAY_WORKSPACE_ID,
                "s": start,
                "e": end,
                "m": list(RAILWAY_PRICES),
            },
        },
    )
    if usage.get("errors"):
        raise RuntimeError(f"Railway usage: {usage['errors'][0].get('message', '?')}")
    cost: dict[str, float] = {}
    for row in usage["data"]["usage"]:
        pid = (row.get("tags") or {}).get("projectId") or "?"
        price = RAILWAY_PRICES.get(row.get("measurement"), 0.0)
        cost[pid] = cost.get(pid, 0.0) + float(row.get("value") or 0) * price
    names_data = fetch(
        RAILWAY_API,
        token=token,
        body={
            "query": """query($w:String!){ projects(workspaceId:$w,includeDeleted:true){
              edges { node { id name } } } }""",
            "variables": {"w": RAILWAY_WORKSPACE_ID},
        },
    )
    names = {
        e["node"]["id"]: e["node"]["name"]
        for e in ((names_data.get("data") or {}).get("projects") or {}).get("edges", [])
    }
    listed, other = [], 0.0
    for pid, usd in sorted(cost.items(), key=lambda kv: -kv[1]):
        if usd < RAILWAY_PROJECT_MIN_USD:
            other += usd
            continue
        listed.append(
            {
                "project": names.get(pid, pid),
                "spent_usd": round(usd, 2),
                "projected_usd": round(usd / share, 2),
            }
        )
    return {
        "projects": listed,
        "other_projects_usd": round(other, 2),
        "computed_usd": round(sum(cost.values()), 2),
    }


def check_railway(
    getter: SecretGetter, fetch: Fetcher, now: datetime
) -> dict[str, Any]:
    token = _require(getter, "RAILWAY_API_TOKEN")
    query = """query($w:String!){ workspace(workspaceId:$w){ plan customer {
      currentUsage billingPeriod { start end } usageLimit { hardLimit isOverLimit } } } }"""
    data = fetch(
        RAILWAY_API,
        token=token,
        body={"query": query, "variables": {"w": RAILWAY_WORKSPACE_ID}},
    )
    if data.get("errors"):
        raise RuntimeError(f"Railway API: {data['errors'][0].get('message', '?')}")
    ws = data["data"]["workspace"]
    customer = ws["customer"]
    start = datetime.fromisoformat(customer["billingPeriod"]["start"])
    end = datetime.fromisoformat(customer["billingPeriod"]["end"])
    spent = float(customer["currentUsage"])
    elapsed = max((now - start) / (end - start), 1 / 30)
    projected = spent / min(elapsed, 1.0)
    try:
        by_project = railway_projects(
            token,
            fetch,
            customer["billingPeriod"]["start"],
            customer["billingPeriod"]["end"],
            min(elapsed, 1.0),
        )
    except Exception as exc:  # the breakdown is informational; the totals still count
        by_project = {"projects_error": str(exc)[:200]}
    limit = (customer.get("usageLimit") or {}).get("hardLimit")
    budget = _budget("RAILWAY_BUDGET_USD", 35.0)
    problems = []
    if projected > budget:
        problems.append(f"projected ${projected:.2f} > budget ${budget:.2f}")
    if limit and spent >= 0.8 * float(limit):
        problems.append(f"spent ${spent:.2f} >= 80% of usage limit ${limit}")
    if (customer.get("usageLimit") or {}).get("isOverLimit"):
        problems.append("over the usage limit: services may be stopped")
    return {
        "provider": "railway",
        "plan": ws.get("plan"),
        "spent_usd": round(spent, 2),
        "projected_usd": round(projected, 2),
        "budget_usd": budget,
        "usage_limit_usd": limit,
        "period_end": end.date().isoformat(),
        **by_project,
        "problems": problems,
    }


def check_railway_volumes(getter: SecretGetter, fetch: Fetcher) -> dict[str, Any]:
    """Fill level of every Railway volume; over RAILWAY_VOLUME_MAX_PCT % is a problem."""
    token = _require(getter, "RAILWAY_API_TOKEN")
    query = """query($w:String!){ projects(workspaceId:$w){ edges { node { name
      volumes { edges { node { name volumeInstances { edges { node {
      currentSizeMB sizeMB } } } } } } } } } }"""
    data = fetch(
        RAILWAY_API,
        token=token,
        body={"query": query, "variables": {"w": RAILWAY_WORKSPACE_ID}},
    )
    if data.get("errors"):
        raise RuntimeError(f"Railway volumes: {data['errors'][0].get('message', '?')}")
    limit = _budget("RAILWAY_VOLUME_MAX_PCT", 80.0)
    volumes, problems = [], []
    for p_edge in data["data"]["projects"]["edges"]:
        project = p_edge["node"]["name"]
        for v_edge in (p_edge["node"].get("volumes") or {}).get("edges", []):
            name = v_edge["node"]["name"]
            for i_edge in (v_edge["node"].get("volumeInstances") or {}).get(
                "edges", []
            ):
                used = float(i_edge["node"].get("currentSizeMB") or 0)
                size = float(i_edge["node"].get("sizeMB") or 0)
                pct = round(100 * used / size, 1) if size else 0.0
                volumes.append(
                    {
                        "project": project,
                        "volume": name,
                        "used_mb": round(used),
                        "size_mb": round(size),
                        "pct": pct,
                    }
                )
                if pct >= limit:
                    problems.append(f"{project}/{name} {pct:.0f}% full")
    return {
        "provider": "railway-volumes",
        "max_pct": limit,
        "volumes": volumes,
        "problems": problems,
    }


def check_cloudflare(
    getter: SecretGetter,
    fetch: Fetcher,
    r2: Callable[..., dict[str, Any]] = run_r2_metrics,
) -> dict[str, Any]:
    token = _require(getter, "CLOUDFLARE_API_TOKEN")
    account = _require(getter, "CLOUDFLARE_ACCOUNT_ID")
    subs = fetch(
        f"https://api.cloudflare.com/client/v4/accounts/{account}/subscriptions",
        token=token,
    ).get("result", [])
    paid = [
        f"{(s.get('rate_plan') or {}).get('public_name', '?')} {s.get('price')} {s.get('currency')}"
        for s in subs
        if float(s.get("price") or 0) > 0
    ]
    r2_result = r2(live=True, secret_getter=getter)
    estimate = (r2_result.get("storage_cost_estimate") or {}).get("estimated_usd")
    budget = _budget("R2_BUDGET_USD", 3.0)
    problems = [f"paid subscription: {p}" for p in paid]
    if estimate is None:
        problems.append(f"R2 estimate unavailable ({r2_result.get('status')})")
    elif estimate > budget:
        problems.append(f"R2 storage ${estimate:.2f}/month > budget ${budget:.2f}")
    return {
        "provider": "cloudflare",
        "subscriptions": len(subs),
        "paid_subscriptions": paid,
        "r2_estimate_usd": estimate,
        "budget_usd": budget,
        "problems": problems,
    }


def _billed_cost(record: dict[str, Any]) -> Decimal:
    """BilledCost of one charge line; a missing or unreadable amount raises.

    Decimal from the amount's text, so cents add up exactly (0.1 + 0.2 == 0.3).
    """
    raw = record.get("BilledCost")
    amount = Decimal("NaN")
    if isinstance(raw, (int, float, str)) and not isinstance(raw, bool):
        with contextlib.suppress(InvalidOperation):
            amount = Decimal(str(raw).strip())
    if not amount.is_finite():
        raise ValueError(f"Vercel charge line without a readable BilledCost: {raw!r}")
    return amount


def check_vercel(getter: SecretGetter, fetch: Fetcher, now: datetime) -> dict[str, Any]:
    token = _require(getter, "VERCEL_TOKEN")
    team = fetch(f"https://api.vercel.com/v2/teams/{VERCEL_TEAM_ID}", token=token)
    plan = (team.get("billing") or {}).get("plan")
    since = (now - timedelta(days=30)).strftime("%Y-%m-%dT00:00:00.000Z")
    until = now.strftime("%Y-%m-%dT00:00:00.000Z")
    try:
        # JSONL: one record per charge line; no records means nothing billed.
        # A line that does not parse raises, so the lookup fails loudly.
        records = fetch(
            f"https://api.vercel.com/v1/billing/charges?teamId={VERCEL_TEAM_ID}&from={since}&to={until}",
            token=token,
            jsonl=True,
        )
        charges = [r for r in records if isinstance(r, dict) and r]
    except HttpError as exc:
        if exc.status != 404:  # 404 costs_not_found: nothing billed
            raise
        charges = []
    charged = bool(charges)
    # FOCUS records: BilledCost is what the invoice charges. A charge line
    # without a readable amount raises, so the lookup fails loudly.
    total = sum((_billed_cost(r) for r in charges), Decimal(0))
    billed = float(round(total, 2))
    expected = (os.environ.get("VERCEL_PLAN") or "pro").strip().lower()
    budget = _budget("VERCEL_BUDGET_USD", 25.0)
    problems = []
    if plan != expected:
        problems.append(f"plan is {plan}, not {expected}")
    # Unrounded and exact: a fraction of a cent over is still over.
    if math.isfinite(budget) and total > Decimal(str(budget)):
        # Two decimals, or every digit when two would hide the overrun.
        shown = f"{total:.2f}" if billed > budget else f"{total:f}"
        problems.append(f"billed ${shown} in the last 30 days > budget ${budget:.2f}")
    return {
        "provider": "vercel",
        "plan": plan,
        "charged": charged,
        "billed_30d_usd": billed,
        "budget_usd": budget,
        "problems": problems,
    }


def check_neon(getter: SecretGetter, fetch: Fetcher) -> dict[str, Any]:
    token = _require(getter, "NEON_API_KEY")
    orgs = fetch(
        "https://console.neon.tech/api/v2/users/me/organizations", token=token
    ).get("organizations", [])
    plans = {o.get("name", "?"): o.get("plan") for o in orgs}
    problems = [f"{n} is on plan {p}" for n, p in plans.items() if p != "free"]
    return {"provider": "neon", "plans": plans, "problems": problems}


def run_checks(
    getter: SecretGetter = get_secret,
    fetch: Fetcher = _http,
    now: datetime | None = None,
    r2: Callable[..., dict[str, Any]] = run_r2_metrics,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    checks: list[tuple[str, Callable[[], dict[str, Any]]]] = [
        ("railway", lambda: check_railway(getter, fetch, now)),
        ("cloudflare", lambda: check_cloudflare(getter, fetch, r2)),
        ("vercel", lambda: check_vercel(getter, fetch, now)),
        ("neon", lambda: check_neon(getter, fetch)),
        ("railway-volumes", lambda: check_railway_volumes(getter, fetch)),
    ]
    providers, failed = [], []
    for name, check in checks:
        try:
            result = check()
        except Exception as exc:  # one provider must not hide the others
            result = {"provider": name, "error": str(exc)[:200], "problems": []}
            failed.append(f"lookup:{name}")
        else:
            failed.extend(f"{name}:{p}" for p in result["problems"])
        providers.append(result)
    monthly = sum(
        p.get(k) or 0 for p in providers for k in ("projected_usd", "r2_estimate_usd")
    )
    return {
        "schema_version": SCHEMA,
        "checked_at": now.isoformat(),
        "ok": not failed,
        "failed": failed,
        "projected_month_usd": round(monthly, 2),
        "providers": providers,
        "not_checked": ["render (no API key stored; paid services suspended)"],
    }


def post_heartbeat(result: dict[str, Any], getter: SecretGetter = get_secret) -> None:
    previous = os.environ.get("INFISICAL_SECRET_PATH")
    os.environ["INFISICAL_SECRET_PATH"] = HEARTBEAT_SECRET_PATH
    try:
        token = _require(getter, "HEARTBEAT_TOKEN")
    finally:
        if previous is None:
            os.environ.pop("INFISICAL_SECRET_PATH", None)
        else:
            os.environ["INFISICAL_SECRET_PATH"] = previous
    body = {
        "ok": result["ok"],
        "failed": result["failed"],
        "projected_month_usd": result["projected_month_usd"],
    }
    _http(
        os.environ.get("CLOUD_COST_HEARTBEAT_URL", HEARTBEAT_URL),
        token=token,
        body=body,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="do not post the heartbeat"
    )
    args = parser.parse_args(argv)
    result = run_checks()
    for p in result["providers"]:
        summary = {
            k: v for k, v in p.items() if k not in ("provider", "problems", "projects")
        }
        print(f"{p['provider']:10} {json.dumps(summary, ensure_ascii=False)}")
        for proj in (p.get("projects") or [])[:10]:
            print(
                f"{'':10} {proj['project']:32} ${proj['spent_usd']:.2f}"
                f" (projected ${proj['projected_usd']:.2f})"
            )
        for problem in p["problems"]:
            print(f"{'':10} PROBLEM {problem}")
    print(
        f"ok={str(result['ok']).lower()} projected_month_usd={result['projected_month_usd']} failed={result['failed']}"
    )
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    day = result["checked_at"][:10]
    (STATE_DIR / f"{day}.json").write_text(json.dumps(result, indent=1) + "\n")
    if not args.dry_run:
        try:
            post_heartbeat(result)
        except Exception as exc:
            print(f"heartbeat NOT recorded: {str(exc)[:200]}", file=sys.stderr)
            return 1
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
