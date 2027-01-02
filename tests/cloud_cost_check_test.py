#!/usr/bin/env python3
"""Tests for the daily cloud cost check (no network, no secrets)."""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "adapters" / "cloud_cost_check.py"
SPEC = importlib.util.spec_from_file_location("cloud_cost_check", MODULE_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"Unable to load {MODULE_PATH}")
ccc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ccc)

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def secrets(name: str) -> str:
    return {"CLOUDFLARE_ACCOUNT_ID": "acc123"}.get(name, f"token-{name}")


def r2_ok(**_: object) -> dict:
    return {"status": "healthy", "storage_cost_estimate": {"estimated_usd": 0.96}}


def _usage(measurement: str, value: float, project: str) -> dict:
    return {"measurement": measurement, "value": value, "tags": {"projectId": project}}


def make_fetch(
    *,
    railway_usage: float = 15.0,
    over_limit: bool = False,
    cf_price: float = 0,
    vercel_plan: str = "pro",
    vercel_charged: bool | str | list[dict] = False,
    neon_plan: str = "free",
    railway_breakdown_error: bool = False,
    volume_used_mb: float = 3361,
    neon_cu_hours: float = 20.0,
    neon_listed: bool = True,
    neon_broken: int = 0,
):
    def fetch(url: str, *, token: str, body: dict | None = None, jsonl: bool = False):
        assert token.startswith("token-")
        query = (body or {}).get("query", "")
        if "railway" in url and "usage(" in query:
            if railway_breakdown_error:
                return {"errors": [{"message": "Not Authorized"}]}
            return {
                "data": {
                    "usage": [
                        # 10,000 vCPU-min + 20,000 GB-min memory = $4.63 + $4.62
                        _usage("CPU_USAGE", 10000, "p1"),
                        _usage("MEMORY_USAGE_GB", 20000, "p1"),
                        # 2 GB egress = $0.10
                        _usage("NETWORK_TX_GB", 2, "p2"),
                        # tiny: summed into other_projects_usd
                        _usage("NETWORK_TX_GB", 0.1, "p3"),
                        _usage("BACKUP_USAGE_GB", 5, "p2"),
                    ]
                }
            }
        if "railway" in url and "volumes" in query:
            inst = {"node": {"currentSizeMB": volume_used_mb, "sizeMB": 5000}}
            vol = {
                "node": {"name": "awesome-data", "volumeInstances": {"edges": [inst]}}
            }
            proj = {
                "node": {"name": "devtools-awesome-atlas", "volumes": {"edges": [vol]}}
            }
            return {"data": {"projects": {"edges": [proj]}}}
        if "railway" in url and "projects(" in query:
            return {
                "data": {
                    "projects": {
                        "edges": [
                            {"node": {"id": "p1", "name": "book-job-data"}},
                            {"node": {"id": "p2", "name": "ci-runners"}},
                        ]
                    }
                }
            }
        if "railway" in url:
            return {
                "data": {
                    "workspace": {
                        "plan": "PRO",
                        "customer": {
                            "currentUsage": railway_usage,
                            "billingPeriod": {
                                "start": "2026-11-16T00:00:00.000Z",
                                "end": "2026-12-16T00:00:00.000Z",
                            },
                            "usageLimit": {"hardLimit": 50, "isOverLimit": over_limit},
                        },
                    }
                }
            }
        if "cloudflare" in url:
            assert "/accounts/acc123/" in url
            return {
                "result": [
                    {
                        "rate_plan": {"public_name": "R2 Paid"},
                        "price": cf_price,
                        "currency": "USD",
                    }
                ]
            }
        if "billing/charges" in url:
            assert jsonl
            if vercel_charged == "empty":
                return []
            if isinstance(vercel_charged, list):
                return vercel_charged
            if vercel_charged == "big":
                return [
                    {"BilledCost": 20.0, "ServiceName": "Pro"},
                    {"BilledCost": 30.0, "ServiceName": "Bandwidth"},
                ]
            if vercel_charged:
                return [
                    {"BilledCost": 19.0, "ServiceName": "Pro"},
                    {"BilledCost": 1.0, "ServiceName": "Bandwidth"},
                ]
            raise ccc.HttpError(404, "costs_not_found")
        if "vercel" in url:
            return {"billing": {"plan": vercel_plan}}
        if url.endswith("/projects/quiet-sea-1"):
            return {
                "project": {
                    "id": "quiet-sea-1",
                    "name": "tasks",
                    "compute_time_seconds": neon_cu_hours * 3600,
                    "consumption_period_start": "2026-12-01T00:00:00Z",
                    "consumption_period_end": "2027-01-01T00:00:00Z",
                }
            }
        if "/projects?org_id=org-1" in url:
            if not neon_listed:
                return {"projects": [], "unavailable_project_ids": ["quiet-sea-1"]}
            extra = [{"id": "broken-1"}] if neon_broken else []
            return {"projects": [*extra, {"id": "quiet-sea-1"}]}
        if url.endswith("/projects/broken-1"):
            raise ccc.HttpError(neon_broken, "")
        if "neon" in url:
            return {
                "organizations": [
                    {"id": "org-1", "name": "Chaowalit", "plan": neon_plan}
                ]
            }
        raise AssertionError(url)

    return fetch


class CloudCostCheckTest(unittest.TestCase):
    def setUp(self):
        # The machine's own plan settings must not change these results.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("VERCEL_EXPECTED_PLAN", "VERCEL_PLAN"):
            os.environ.pop(name, None)

    def run_with(self, **kw):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RAILWAY_BUDGET_USD", None)
            os.environ.pop("R2_BUDGET_USD", None)
            os.environ.pop("VERCEL_EXPECTED_PLAN", None)
            os.environ.pop("VERCEL_PLAN", None)
            os.environ.pop("VERCEL_BUDGET_USD", None)
            return ccc.run_checks(secrets, make_fetch(**kw), NOW, r2_ok)

    def test_railway_cost_by_project(self):
        railway = self.run_with()["providers"][0]
        # NOW is half-way through the period, so projected = 2 x spent.
        self.assertEqual(
            railway["projects"],
            [
                {"project": "book-job-data", "spent_usd": 9.25, "projected_usd": 18.5},
                {"project": "ci-runners", "spent_usd": 0.1, "projected_usd": 0.2},
            ],
        )
        self.assertEqual(railway["other_projects_usd"], 0.01)
        self.assertEqual(railway["computed_usd"], 9.36)

    def test_railway_breakdown_error_does_not_fail_the_check(self):
        result = self.run_with(railway_breakdown_error=True)
        railway = result["providers"][0]
        self.assertTrue(result["ok"])
        self.assertIn("Not Authorized", railway["projects_error"])
        self.assertEqual(railway["spent_usd"], 15.0)

    def test_all_within_budget(self):
        result = self.run_with()
        self.assertTrue(result["ok"])
        self.assertEqual(result["failed"], [])
        railway = result["providers"][0]
        # 15 USD after half the period projects to 30 USD.
        self.assertAlmostEqual(railway["projected_usd"], 30.0, places=1)
        self.assertAlmostEqual(
            result["projected_month_usd"], 50.96, places=1
        )  # + the Vercel seat

    def test_railway_projection_over_budget(self):
        result = self.run_with(railway_usage=20.0)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any(f.startswith("railway:projected") for f in result["failed"])
        )

    def test_railway_near_limit_and_over_limit(self):
        result = self.run_with(railway_usage=45.0, over_limit=True)
        joined = " ".join(result["failed"])
        self.assertIn("80% of usage limit", joined)
        self.assertIn("over the usage limit", joined)

    def test_paid_cloudflare_subscription_alerts(self):
        result = self.run_with(cf_price=5)
        self.assertIn("cloudflare:paid subscription: R2 Paid 5 USD", result["failed"])

    def neon_on(
        self,
        day: int,
        cu_hours: float,
        before: float | None = None,
        hours_ago: int = 72,
        saved_days: int = 3,
        **kw,
    ):
        """The Neon result on a December day; ``before`` was used ``hours_ago`` earlier."""
        now = datetime(2026, 12, day, 2, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            if before is not None:
                usage = {
                    "id": "quiet-sea-1",
                    "cu_hours": before,
                    "period_start": "2026-12-01T00:00:00Z",
                }
                saved = {
                    "checked_at": (now - timedelta(hours=hours_ago)).isoformat(),
                    "providers": [{"provider": "neon", "usage": [usage]}],
                }
                (Path(tmp) / f"2026-12-{day - saved_days:02}.json").write_text(
                    json.dumps(saved)
                )
            with (
                mock.patch.object(ccc, "STATE_DIR", Path(tmp)),
                mock.patch.dict(os.environ),
            ):
                os.environ.pop("NEON_FREE_CU_HOURS", None)
                fetch = make_fetch(neon_cu_hours=cu_hours, **kw)
                return ccc.check_neon(secrets, fetch, now)

    def test_neon_project_within_the_free_hours_is_ok(self):
        result = self.neon_on(16, 45.0)
        self.assertEqual(result["problems"], [])
        self.assertEqual(result["usage"][0]["projected_cu_hours"], 92.49)

    def test_neon_project_that_will_run_out_alerts_with_the_day(self):
        result = self.neon_on(16, 60.0)
        self.assertEqual(
            result["problems"],
            ["tasks used 60 of 100 CU-hours and stops around 2026-12-26"],
        )

    def test_neon_database_that_stopped_sleeping_is_seen_within_days(self):
        # 6 CU-hours a day is a 0.25 CU compute that never sleeps.
        self.assertEqual(self.neon_on(16, 48.0)["problems"], [])
        self.assertEqual(
            self.neon_on(16, 48.0, before=30.0)["problems"],
            ["tasks used 48 of 100 CU-hours and stops around 2026-12-24"],
        )

    def test_neon_pace_counts_the_real_time_since_the_saved_result(self):
        # Saved late, 56 hours ago: 8.5 CU-hours is then 3.6 a day, not 2.8.
        self.assertTrue(self.neon_on(16, 48.0, before=39.5, hours_ago=56)["problems"])
        self.assertEqual(self.neon_on(16, 48.0, before=39.5)["problems"], [])

    def test_neon_project_left_out_of_the_list_is_still_read(self):
        self.assertTrue(self.neon_on(16, 60.0, neon_listed=False)["problems"])

    def test_neon_uses_the_day_beside_a_missing_result(self):
        result = self.neon_on(16, 48.0, before=36.0, hours_ago=48, saved_days=2)
        self.assertTrue(result["problems"])

    def test_neon_one_unreadable_project_does_not_hide_the_others(self):
        broken = self.neon_on(16, 60.0, neon_broken=500)["problems"]
        self.assertEqual(broken[0], "project broken-1 could not be read: HTTP 500")
        self.assertIn("tasks used 60 of 100", broken[1])
        self.assertEqual(len(self.neon_on(16, 60.0, neon_broken=404)["problems"]), 1)

    def test_neon_used_up_alerts_from_the_first_day(self):
        self.assertEqual(
            self.neon_on(3, 100.0)["problems"],
            ["tasks used all 100 CU-hours and is stopped"],
        )

    def test_neon_first_days_of_a_month_do_not_alert(self):
        self.assertEqual(self.neon_on(2, 9.0)["problems"], [])

    def test_a_reported_finding_is_not_a_failed_job(self):
        def ends_with(failed: list[str], *argv: str, incomplete: bool = False) -> int:
            result = {
                "ok": not failed,
                "incomplete": incomplete,
                "failed": failed,
                "providers": [],
                "projected_month_usd": 1,
                "checked_at": "2026-12-25T01:00:00+00:00",
            }
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch.object(ccc, "run_checks", return_value=result),
                mock.patch.object(ccc, "post_heartbeat"),
                mock.patch.object(ccc, "STATE_DIR", Path(tmp)),
            ):
                return ccc.main(list(argv))

        self.assertEqual(ends_with([]), 0)
        self.assertEqual(ends_with(["vercel:over budget"]), 0)
        self.assertEqual(ends_with(["neon:lookup: warehouse used all"]), 0)
        self.assertEqual(ends_with(["lookup:neon"], incomplete=True), 1)
        self.assertEqual(ends_with(["vercel:over budget"], "--dry-run"), 1)

    def test_a_run_that_could_not_read_something_is_incomplete(self):
        def lost(**_: object) -> dict:
            return {"status": "error"}

        def broken(name: str) -> str | None:
            return None if name == "VERCEL_TOKEN" else secrets(name)

        self.assertFalse(self.run_with(vercel_charged="big")["incomplete"])
        self.assertTrue(self.run_with(neon_broken=1)["incomplete"])
        for getter, r2 in ((broken, r2_ok), (secrets, lost)):
            result = ccc.run_checks(getter=getter, fetch=make_fetch(), now=NOW, r2=r2)
            self.assertTrue(result["incomplete"])

    def test_vercel_and_neon_leaving_free_alert(self):
        result = self.run_with(
            vercel_plan="hobby", vercel_charged=True, neon_plan="launch"
        )
        joined = " ".join(result["failed"])
        self.assertIn("vercel:plan is hobby, not pro", joined)
        self.assertIn("neon:Chaowalit is on plan launch", joined)

    def test_vercel_plan_can_be_pinned_back_to_hobby(self):
        with mock.patch.dict(
            os.environ,
            {
                "VERCEL_EXPECTED_PLAN": "",
                "VERCEL_PLAN": "hobby",
                "VERCEL_BUDGET_USD": "0",
            },
        ):
            result = ccc.run_checks(
                secrets, make_fetch(vercel_charged=True), NOW, r2_ok
            )
        joined = " ".join(result["failed"])
        self.assertIn("vercel:plan is pro, not hobby", joined)
        self.assertIn("vercel:billed $20.00", joined)

    def test_a_budget_that_is_no_real_number_falls_back_to_the_default(self):
        for bad in ("nan", "inf", "-inf", "x"):
            with mock.patch.dict(os.environ, {"VERCEL_BUDGET_USD": bad}):
                self.assertEqual(ccc._budget("VERCEL_BUDGET_USD", 25.0), 25.0, bad)

    def test_vercel_charge_without_readable_amount_fails_the_lookup(self):
        for bad in (
            {},
            {"ServiceName": "Pro"},
            {"BilledCost": None},
            {"BilledCost": ""},
            {"BilledCost": "n/a"},
            {"BilledCost": "nan"},
            {"BilledCost": True},
        ):
            with self.subTest(bad=bad):
                result = self.run_with(vercel_charged=[{"BilledCost": 20.0}, bad])
                self.assertIn("lookup:vercel", result["failed"])

    def test_vercel_zero_and_string_amounts_are_read(self):
        result = self.run_with(
            vercel_charged=[{"BilledCost": 0}, {"BilledCost": "12.50"}]
        )
        self.assertEqual(result["failed"], [])
        vercel = next(p for p in result["providers"] if p["provider"] == "vercel")
        self.assertEqual(vercel["billed_30d_usd"], 12.5)

    def test_vercel_fraction_of_a_cent_over_a_zero_budget_alerts(self):
        with mock.patch.dict(os.environ, {"VERCEL_BUDGET_USD": "0"}):
            result = ccc.run_checks(
                secrets, make_fetch(vercel_charged=[{"BilledCost": 0.004}]), NOW, r2_ok
            )
        self.assertIn(
            "vercel:billed $0.004 in this billing period, over $0.00",
            result["failed"],
        )

    def test_vercel_tiny_overrun_shows_every_digit(self):
        with mock.patch.dict(os.environ, {"VERCEL_BUDGET_USD": "0"}):
            result = ccc.run_checks(
                secrets, make_fetch(vercel_charged=[{"BilledCost": 1e-05}]), NOW, r2_ok
            )
        self.assertIn(
            "vercel:billed $0.00001 in this billing period, over $0.00",
            result["failed"],
        )

    def test_vercel_budget_with_a_fraction_of_a_cent_is_shown_in_full(self):
        with mock.patch.dict(os.environ, {"VERCEL_BUDGET_USD": "0.006"}):
            result = ccc.run_checks(
                secrets, make_fetch(vercel_charged=[{"BilledCost": 0.007}]), NOW, r2_ok
            )
        self.assertIn(
            "vercel:billed $0.007 in this billing period, over $0.006",
            result["failed"],
        )

    def test_vercel_cents_that_add_up_to_the_budget_do_not_alert(self):
        with mock.patch.dict(os.environ, {"VERCEL_BUDGET_USD": "0.3"}):
            result = ccc.run_checks(
                secrets,
                make_fetch(vercel_charged=[{"BilledCost": 0.1}, {"BilledCost": 0.2}]),
                NOW,
                r2_ok,
            )
        self.assertEqual(result["failed"], [])

    def test_vercel_charge_line_that_is_not_an_object_fails_the_lookup(self):
        for row in (None, [{"BilledCost": 30}], 5):
            with self.subTest(row=row):
                result = self.run_with(vercel_charged=[row])
                self.assertIn("lookup:vercel", result["failed"])

    def test_vercel_pro_within_budget_is_ok(self):
        result = self.run_with(vercel_charged=True)
        self.assertFalse([f for f in result["failed"] if f.startswith("vercel:")])
        vercel = next(p for p in result["providers"] if p["provider"] == "vercel")
        self.assertEqual(vercel["billed_usd"], 20.0)
        self.assertEqual(vercel["billed_30d_usd"], 20.0)
        self.assertEqual(vercel["budget_usd"], 20.0)

    def test_vercel_over_budget_alerts(self):
        result = self.run_with(vercel_charged="big")
        self.assertIn(
            "vercel:billed $50.00 in this billing period, over $20.00", result["failed"]
        )

    @staticmethod
    def vercel_days(costs: list[float]) -> list[dict]:
        """One day of usage each from Dec 13, paid by the credit (billed 0)."""
        return [
            {
                "ServiceName": "Build CPU Minutes",
                "ChargeCategory": "Usage",
                "BilledCost": 0,
                "ListCost": cost,
                "BillingPeriodStart": "2026-12-13T08:00:00.000Z",
                "BillingPeriodEnd": "2027-01-13T08:00:00.000Z",
                "ChargePeriodStart": f"2026-12-{13 + i}T08:00:00.000Z",
                "ChargePeriodEnd": f"2026-12-{14 + i}T08:00:00.000Z",
                "Tags": {"ProjectName": "site" if i % 2 else "shop"},
            }
            for i, cost in enumerate(costs)
        ]

    def vercel_with(self, charges: list[dict], day: int = 25) -> dict:
        def fetch(url: str, **_: object):
            return charges if "billing/charges" in url else {"billing": {"plan": "pro"}}

        return ccc.check_vercel(secrets, fetch, datetime(2026, 12, day, 2, tzinfo=UTC))

    def test_vercel_usage_under_the_credit_is_carried_to_the_end_of_the_period(self):
        # 9 quiet days, then 3 at $4: $13 of $20 used, nothing billed yet, 19 days to go
        result = self.vercel_with(self.vercel_days([1 / 9] * 9 + [4.0] * 3))
        self.assertEqual(result["billed_usd"], 0)
        self.assertEqual(result["forecast"]["usage_usd"], 13.0)
        self.assertEqual(result["forecast"]["usage_per_day_usd"], 4.0)
        self.assertEqual(result["forecast"]["projected_usage_usd"], 89.0)  # 13 + 19 x 4
        self.assertEqual(
            result["forecast"]["projected_bill_usd"], 89.0
        )  # 20 seat + 69 over the credit
        self.assertEqual(len(result["problems"]), 1)
        self.assertIn(
            "on the way to a bill of $89.00, over $20.00", result["problems"][0]
        )

    def test_vercel_idle_days_after_a_busy_start_bring_the_forecast_down(self):
        # $4 a day on Dec 13-15, then nothing: no lines at all for the idle days
        result = self.vercel_with(self.vercel_days([4.0] * 3))
        self.assertEqual(result["forecast"]["usage_per_day_usd"], 0)
        self.assertEqual(result["forecast"]["projected_bill_usd"], 20.0)
        self.assertEqual(result["problems"], [])

    def test_vercel_rate_counts_three_days_across_a_clock_change(self):
        days = self.vercel_days([0.1] * 9 + [2.5] * 3)
        for r in days[
            :-1
        ]:  # the last day is 25 hours long, so the days before start an hour earlier
            for key in ("ChargePeriodStart", "ChargePeriodEnd"):
                r[key] = r[key].replace("T08", "T07")
        days[-1]["ChargePeriodStart"] = "2026-12-24T07:00:00.000Z"
        self.assertEqual(self.vercel_with(days)["forecast"]["usage_per_day_usd"], 2.5)

    def test_vercel_rate_is_of_whole_days_when_the_last_ones_are_idle(self):
        # $4 on Dec 19, nothing on the 20th, $0.30 on the 21st, idle since: 9 whole days are seen
        days = self.vercel_days([0.0] * 6 + [4.0, 0.0, 0.3])
        result = self.vercel_with([days[6], days[8]])
        self.assertEqual(result["forecast"]["usage_per_day_usd"], 1.43)
        self.assertEqual(result["forecast"]["projected_bill_usd"], 35.83)

    def test_vercel_a_period_that_ended_gives_no_forecast(self):
        old = [
            {**r, "BillingPeriodEnd": "2026-12-20T08:00:00.000Z"}
            for r in self.vercel_days([9.0] * 6)
        ]
        result = self.vercel_with(old)
        self.assertIsNone(result["forecast"])
        self.assertEqual(result["projected_usd"], 20.0)
        self.assertEqual(result["problems"], [])

    def test_vercel_reads_the_whole_period_but_bills_30_days(self):
        seen = []

        def fetch(url: str, **_: object):
            seen.append(url)
            old = {"BilledCost": 40.0, "ChargePeriodStart": "2026-12-13T08:00:00.000Z"}
            new = {"BilledCost": 1.0, "ChargePeriodStart": "2027-01-10T08:00:00.000Z"}
            return [old, new] if "charges" in url else {"billing": {"plan": "pro"}}

        now = datetime(2027, 1, 13, 1, tzinfo=UTC)
        self.assertEqual(ccc.check_vercel(secrets, fetch, now)["billed_usd"], 1.0)
        self.assertIn("from=2026-12-11T", seen[-1])

    def test_vercel_a_closed_bill_is_not_counted_again_in_the_next_period(self):
        def line(cost: float, start: str, end: str) -> dict:
            return {
                "BilledCost": cost,
                "ChargePeriodStart": start,
                "BillingPeriodStart": start,
                "BillingPeriodEnd": end,
            }

        old = line(34.71, "2026-12-30T08:00:00.000Z", "2027-01-13T08:00:00.000Z")
        new = line(20.0, "2027-01-13T08:00:00.000Z", "2027-02-13T08:00:00.000Z")

        def check(now: datetime) -> dict:
            def fetch(url: str, **_: object):
                return [old, new] if "charges" in url else {"billing": {"plan": "pro"}}

            return ccc.check_vercel(secrets, fetch, now)

        # its last charges come a day or two late, so for four days an overrun of it is still told
        late = check(datetime(2027, 1, 14, 2, tzinfo=UTC))
        self.assertEqual(late["billed_usd"], 20.0)
        self.assertEqual(
            late["problems"],
            ["the period that just closed was billed $34.71, over $20.00"],
        )
        after = check(datetime(2027, 1, 18, 2, tzinfo=UTC))
        self.assertEqual((after["billed_usd"], after["problems"]), (20.0, []))
        self.assertEqual(after["billed_30d_usd"], 54.71)
        old["BillingPeriodEnd"] = "2027-02-13T08:00:00.000Z"
        self.assertIn(
            "billed $54.71 in this billing period, over $20.00",
            check(datetime(2027, 1, 14, 2, tzinfo=UTC))["problems"],
        )

    def test_vercel_forecast_is_part_of_the_monthly_total(self):
        without = self.run_with(vercel_charged="empty")["projected_month_usd"]
        with mock.patch.object(
            ccc,
            "vercel_forecast",
            return_value={
                "usage_usd": 1,
                "usage_per_day_usd": 1,
                "projected_usage_usd": 30.0,
                "top_projects": [],
            },
        ):
            total = self.run_with(vercel_charged=True)["projected_month_usd"]
        self.assertAlmostEqual(total - without, 10.0)  # 30 instead of the seat

    def test_vercel_more_seats_raise_the_projected_bill(self):
        with mock.patch.dict(os.environ, {"VERCEL_PLAN_USD": "40"}):
            result = self.vercel_with(self.vercel_days([1.0] * 12))
        self.assertEqual(result["projected_usd"], 51.0)  # 40 + 31 of usage - 20 credit

    def test_vercel_usage_inside_the_credit_does_not_alert(self):
        result = self.vercel_with(self.vercel_days([0.6] * 12))
        self.assertEqual(result["forecast"]["projected_bill_usd"], 20.0)
        self.assertEqual(result["problems"], [])

    def test_vercel_first_days_and_an_older_period_give_no_forecast(self):
        self.assertIsNone(
            self.vercel_with(self.vercel_days([9.0, 9.0]), day=15)["forecast"]
        )
        old = [
            {
                **r,
                "BillingPeriodStart": "2026-11-13T08:00:00.000Z",
                "BillingPeriodEnd": "2026-12-13T08:00:00.000Z",
            }
            for r in self.vercel_days([50.0])
        ]
        result = self.vercel_with(old + self.vercel_days([0.5] * 4))
        self.assertEqual(result["forecast"]["usage_usd"], 2.0)

    def test_vercel_empty_charges_body_is_not_a_charge(self):
        result = self.run_with(vercel_charged="empty")
        self.assertFalse([f for f in result["failed"] if f.startswith("vercel:")])
        vercel = next(p for p in result["providers"] if p["provider"] == "vercel")
        self.assertFalse(vercel["charged"])

    def test_failed_lookup_does_not_hide_others(self):
        def broken(name: str) -> str | None:
            return None if name == "NEON_API_KEY" else secrets(name)

        result = ccc.run_checks(broken, make_fetch(), NOW, r2_ok)
        self.assertEqual(result["failed"], ["lookup:neon"])
        self.assertEqual(len(result["providers"]), 5)
        self.assertNotIn("token-", str(result))

    def test_railway_volume_fill(self):
        result = self.run_with()
        vols = next(
            p for p in result["providers"] if p["provider"] == "railway-volumes"
        )
        self.assertEqual(vols["volumes"][0]["pct"], 67.2)
        self.assertFalse(
            any(f.startswith("railway-volumes:") for f in result["failed"])
        )
        result = self.run_with(volume_used_mb=4200)
        self.assertIn(
            "railway-volumes:devtools-awesome-atlas/awesome-data 84% full",
            result["failed"],
        )

    def test_http_jsonl_parses_records_and_rejects_bad_lines(self):
        def fake_open(text):
            response = mock.MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = text.encode()
            return mock.patch.object(
                ccc.urllib.request, "urlopen", return_value=response
            )

        url = "https://example.com"
        with fake_open('{"BilledCost": 1}\n{"BilledCost": 2}\n'):
            self.assertEqual(len(ccc._http(url, token="x", jsonl=True)), 2)
        with fake_open(""):
            self.assertEqual(ccc._http(url, token="x", jsonl=True), [])
        with fake_open('{"BilledCost": 1'), self.assertRaises(ValueError):
            ccc._http(url, token="x", jsonl=True)

    def test_http_refuses_plain_http(self):
        with self.assertRaises(ValueError):
            ccc._http("http://example.com", token="x")


if __name__ == "__main__":
    unittest.main()
