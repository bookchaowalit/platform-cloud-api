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
* Vercel: the team stays on the expected plan (``VERCEL_EXPECTED_PLAN``, default ``pro``:
  owner decision 2026-12-21; ``VERCEL_PLAN`` is read when it is not set)
  and its billed cost in the running billing period stays within
  ``VERCEL_BUDGET_USD`` (default 20, the Pro seat alone: owner decision 2027-01-01). The usage the plan's
  credit pays for (``VERCEL_CREDIT_USD``, default 20) is not billed, so it is read at list price
  and carried on to the end of the period: a bill over budget is seen before the credit is gone.
* Neon: every organization must stay on the free plan, and no project may be on
  the way to use more than ``NEON_FREE_CU_HOURS`` (100) before its period ends:
  the database then stops until the next period (empire-platform, 2026-12).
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
NEON_API = "https://console.neon.tech/api/v2"
NEON_RATE_DAYS = 3  # a project's recent pace is measured over this many days
RAILWAY_PROJECT_MIN_USD = 0.01  # smaller projects are summed, not listed
VERCEL_TEAM_ID = "team_APNFvAx5YstCawatQ1MBneND"
VERCEL_PLAN_USD = 20.0  # one Pro seat, as billed (more seats: set VERCEL_PLAN_USD); the plan's credit covers the first $20 of usage (vercel.com/docs/plans/pro-plan)
VERCEL_RATE_DAYS = 3
VERCEL_CHARGE_LAG = timedelta(days=2)
VERCEL_TOP_PROJECTS = 5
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
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    # "nan" and "inf" parse as numbers but would switch the comparison off without a word.
    return value if math.isfinite(value) else default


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
        "incomplete": estimate is None,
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


def _in_last_30_days(record: dict[str, Any], now: datetime) -> bool:
    at = record.get("ChargePeriodStart")
    return not at or str(at) >= f"{now - timedelta(days=30):%Y-%m-%dT00:00:00.000Z}"


def _in_running_period(record: dict[str, Any], now: datetime) -> bool:
    """Whether a charge belongs to the billing period that runs now: a closed bill is not counted
    again in the next period. A line that names no period counts for 30 days."""
    end = record.get("BillingPeriodEnd")
    return (
        datetime.fromisoformat(str(end)) > now if end else _in_last_30_days(record, now)
    )


def _shown(total: Decimal, limit: Decimal) -> tuple[str, str]:
    """Both amounts with two decimals, or every digit when two would hide the overrun."""
    over = f"{limit:.2f}" if Decimal(f"{limit:.2f}") == limit else f"{limit:f}"
    short = f"{total:.2f}"
    exact = Decimal(short) <= limit or Decimal(over) != Decimal(f"{limit:.2f}")
    return f"{total:f}" if exact else short, over


def _just_closed(record: dict[str, Any], now: datetime) -> bool:
    """A charge of the period that closed in the last days: its last charges come after the close."""
    end = record.get("BillingPeriodEnd")
    return (
        bool(end)
        and now - 2 * VERCEL_CHARGE_LAG < datetime.fromisoformat(str(end)) <= now
    )


def vercel_forecast(
    lines: list[dict[str, Any]], now: datetime
) -> dict[str, Any] | None:
    """Usage of the running billing period at list price, carried on to its end at the rate of its
    last ``VERCEL_RATE_DAYS`` days. None in the first days of a period: one busy day says little."""
    usage = [
        r
        for r in lines
        if r.get("ChargeCategory") == "Usage" and r.get("BillingPeriodStart")
    ]
    if not usage:
        return None

    def when(record: dict[str, Any], key: str) -> datetime:
        return datetime.fromisoformat(str(record[key]))

    start = max(when(r, "BillingPeriodStart") for r in usage)
    usage = [r for r in usage if when(r, "BillingPeriodStart") == start]
    end = max(when(r, "BillingPeriodEnd") for r in usage)
    if end <= now:  # the running period has no usage yet
        return None

    def day_of(moment: datetime) -> int:
        # rounded: Vercel's days follow Pacific time, so a clock change moves them by an hour
        return round((moment - start) / timedelta(days=1))

    per_day: dict[int, float] = {}
    projects: dict[str, float] = {}
    for r in usage:
        cost = float(r.get("ListCost") or 0)
        day = day_of(when(r, "ChargePeriodStart"))
        per_day[day] = per_day.get(day, 0.0) + cost
        name = (r.get("Tags") or {}).get("ProjectName") or "-"
        projects[name] = projects.get(name, 0.0) + cost
    # Whole days seen. The charges lag by about a day; but a day without usage has no line at all, so
    # an old last line means idle days, not a longer lag.
    seen = max(max(per_day) + 1, (now - VERCEL_CHARGE_LAG - start).days)
    if seen < VERCEL_RATE_DAYS:
        return None
    rate = (
        sum(per_day.get(d, 0.0) for d in range(seen - VERCEL_RATE_DAYS, seen))
        / VERCEL_RATE_DAYS
    )
    used = sum(per_day.values())
    top = sorted(projects.items(), key=lambda x: -x[1])[:VERCEL_TOP_PROJECTS]
    return {
        "usage_usd": round(used, 2),
        "usage_per_day_usd": round(rate, 2),
        "projected_usage_usd": round(used + rate * max(day_of(end) - seen, 0), 2),
        "period_end": end.isoformat(),
        "top_projects": [{"project": n, "usage_usd": round(c, 2)} for n, c in top],
    }


def check_vercel(getter: SecretGetter, fetch: Fetcher, now: datetime) -> dict[str, Any]:
    token = _require(getter, "VERCEL_TOKEN")
    team = fetch(f"https://api.vercel.com/v2/teams/{VERCEL_TEAM_ID}", token=token)
    plan = (team.get("billing") or {}).get("plan")
    # a billing period has up to 31 days, and the forecast needs all of it
    # a whole period of 31 days, until four days after its close (see _just_closed)
    since = (now - timedelta(days=36)).strftime("%Y-%m-%dT00:00:00.000Z")
    until = now.strftime("%Y-%m-%dT00:00:00.000Z")
    try:
        # JSONL: one record per charge line; no records means nothing billed.
        # A line that does not parse raises, so the lookup fails loudly.
        records = fetch(
            f"https://api.vercel.com/v1/billing/charges?teamId={VERCEL_TEAM_ID}&from={since}&to={until}",
            token=token,
            jsonl=True,
        )
        lines = list(records)
        if not all(isinstance(r, dict) for r in lines):
            raise ValueError("Vercel charge line that is not an object")
    except HttpError as exc:
        if exc.status != 404:  # 404 costs_not_found: nothing billed
            raise
        lines = []
    charged = bool(lines)
    # FOCUS records: BilledCost is what the invoice charges. A charge line
    # without a readable amount raises, so the lookup fails loudly.
    amounts = [(r, _billed_cost(r)) for r in lines]
    total = sum((c for r, c in amounts if _in_running_period(r, now)), Decimal(0))
    last_30_days = sum((c for r, c in amounts if _in_last_30_days(r, now)), Decimal(0))
    billed = float(round(total, 2))
    expected = (
        os.environ.get("VERCEL_EXPECTED_PLAN", "").strip()
        or os.environ.get("VERCEL_PLAN", "").strip()
        or "pro"
    ).lower()
    budget = _budget("VERCEL_BUDGET_USD", 20.0)
    plan_usd = _budget("VERCEL_PLAN_USD", VERCEL_PLAN_USD)
    problems = []
    if plan != expected:
        problems.append(f"plan is {plan}, not {expected}")
    # Unrounded and exact: a fraction of a cent over is still over.
    limit = Decimal(str(budget))
    if total > limit:
        shown, over_limit = _shown(total, limit)
        problems.append(f"billed ${shown} in this billing period, over ${over_limit}")
    closed = sum((c for r, c in amounts if _just_closed(r, now)), Decimal(0))
    if closed > limit:
        shown, over_limit = _shown(closed, limit)
        problems.append(
            f"the period that just closed was billed ${shown}, over ${over_limit}"
        )
    forecast = vercel_forecast(lines, now)
    if forecast:
        over = max(
            forecast["projected_usage_usd"] - _budget("VERCEL_CREDIT_USD", 20.0), 0.0
        )
        forecast["projected_bill_usd"] = round(plan_usd + over, 2)
        if forecast["projected_bill_usd"] > budget:
            top = ", ".join(p["project"] for p in forecast["top_projects"][:3])
            problems.append(
                f"usage ${forecast['usage_usd']:.2f} so far, ${forecast['usage_per_day_usd']:.2f} a day: "
                f"on the way to a bill of ${forecast['projected_bill_usd']:.2f}, over ${budget:.2f} (most: {top})"
            )
    return {
        "provider": "vercel",
        "plan": plan,
        "charged": charged,
        "billed_usd": billed,
        "billed_30d_usd": float(round(last_30_days, 2)),
        "forecast": forecast,
        "projected_usd": forecast["projected_bill_usd"]
        if forecast
        else plan_usd
        if plan == "pro"
        else 0.0,
        "budget_usd": budget,
        "problems": problems,
    }


def neon_sample(now: datetime) -> tuple[float, dict[str, dict[str, Any]]]:
    """Age in days and Neon usage by project of a saved result, about ``NEON_RATE_DAYS`` old."""
    for days in (NEON_RATE_DAYS, NEON_RATE_DAYS - 1, NEON_RATE_DAYS + 1):
        path = STATE_DIR / f"{now - timedelta(days=days):%Y-%m-%d}.json"
        try:
            saved = json.loads(path.read_text())
            checked = datetime.fromisoformat(saved["checked_at"])
            neon = next(p for p in saved["providers"] if p["provider"] == "neon")
            sample = {u["id"]: u for u in neon["usage"]}
        except (OSError, ValueError, KeyError, StopIteration):
            continue  # no run that day, or it could not read Neon
        return (now - checked) / timedelta(days=1), sample
    return 0.0, {}


def neon_usage(
    read: Callable[[str], Any], org: dict[str, Any], now: datetime
) -> tuple[list[dict[str, Any]], list[str]]:
    """Compute used by each project of one organization, projected to the period's end.

    The projection takes the faster of two paces: the average since the period began, and
    the last ``NEON_RATE_DAYS`` days, so a database that stops sleeping halfway through the
    month is seen within days. The second list names the projects that could not be read.
    """
    listing = read(f"/projects?org_id={org['id']}&limit=400")
    ids = [p["id"] for p in listing.get("projects", [])]
    # Neon answers 200 with these left out of the list when its own lookup times out.
    ids += [i for i in listing.get("unavailable_project_ids") or [] if i not in ids]
    age, sample = neon_sample(now)
    usage, unread = [], []
    for project_id in ids:
        try:
            project = read(f"/projects/{project_id}")["project"]
        except (HttpError, OSError) as exc:  # one project must not hide the others
            if getattr(exc, "status", None) != 404:  # 404: deleted since it was listed
                unread.append(f"project {project_id} could not be read: {exc}")
            continue
        period = project["consumption_period_start"]
        start = datetime.fromisoformat(period)
        end = datetime.fromisoformat(project["consumption_period_end"])
        used = float(project["compute_time_seconds"]) / 3600
        pace = used / max((now - start) / timedelta(days=1), 1.0)
        before = sample.get(project_id)
        if before and before["period_start"] == period and age >= 1:
            pace = max(pace, (used - float(before["cu_hours"])) / age)
        left = max((end - now) / timedelta(days=1), 0.0)
        usage.append(
            {
                "id": project_id,
                "project": project.get("name", project_id),
                "period_start": period,
                "cu_hours": used,
                "projected_cu_hours": used + pace * left,
                "cu_hours_per_day": pace,
            }
        )
    return sorted(usage, key=lambda u: -u["projected_cu_hours"]), unread


def check_neon(getter: SecretGetter, fetch: Fetcher, now: datetime) -> dict[str, Any]:
    token = _require(getter, "NEON_API_KEY")

    def read(path: str) -> Any:
        return fetch(NEON_API + path, token=token)

    orgs = read("/users/me/organizations").get("organizations", [])
    plans = {o.get("name", "?"): o.get("plan") for o in orgs}
    problems = [f"{n} is on plan {p}" for n, p in plans.items() if p != "free"]
    limit = _budget("NEON_FREE_CU_HOURS", 100.0)
    usage = []
    incomplete = False
    for org in orgs:
        if org.get("plan") == "free":  # a paid plan bills more hours, it does not stop
            read_ok, unread = neon_usage(read, org, now)
            usage += read_ok
            problems += unread
            incomplete = incomplete or bool(unread)
    for u in usage:
        if u["cu_hours"] >= limit:
            problems.append(
                f"{u['project']} used all {limit:.0f} CU-hours and is stopped"
            )
        elif u["projected_cu_hours"] > limit and now.day > NEON_RATE_DAYS:
            days = (limit - u["cu_hours"]) / u["cu_hours_per_day"]
            problems.append(
                f"{u['project']} used {u['cu_hours']:.0f} of {limit:.0f} CU-hours and stops"
                f" around {now + timedelta(days=days):%Y-%m-%d}"
            )
    shown = [
        {k: round(v, 2) if isinstance(v, float) else v for k, v in u.items()}
        for u in usage
    ]
    return {
        "provider": "neon",
        "plans": plans,
        "usage": shown,
        "incomplete": incomplete,
        "problems": problems,
    }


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
        ("neon", lambda: check_neon(getter, fetch, now)),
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
        "incomplete": any("error" in p or p.get("incomplete") for p in providers),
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
            k: v
            for k, v in p.items()
            if k not in ("provider", "problems", "projects", "usage")
        }
        print(f"{p['provider']:10} {json.dumps(summary, ensure_ascii=False)}")
        for proj in (p.get("projects") or [])[:10]:
            print(
                f"{'':10} {proj['project']:32} ${proj['spent_usd']:.2f}"
                f" (projected ${proj['projected_usd']:.2f})"
            )
        for u in (p.get("usage") or [])[:5]:
            print(
                f"{'':10} {u['project']:32} {u['cu_hours']:.1f} CU-hours"
                f" (projected {u['projected_cu_hours']:.0f})"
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
        # A budget finding is in the heartbeat, which alerts the owner. The job itself worked: a failed
        # unit would only make the auto-repair start an AI session on it every day.
        # What could not be read is still a failure.
        return 1 if result["incomplete"] else 0
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
