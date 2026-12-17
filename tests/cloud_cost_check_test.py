#!/usr/bin/env python3
"""Tests for the daily cloud cost check (no network, no secrets)."""

from __future__ import annotations

import importlib.util
import os
import unittest
from datetime import UTC, datetime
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
    vercel_charged: bool | str = False,
    neon_plan: str = "free",
    railway_breakdown_error: bool = False,
    volume_used_mb: float = 3361,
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
            if vercel_charged:
                return [
                    {"BilledCost": 20.0, "ServiceName": "Pro"},
                    {"BilledCost": 1.0, "ServiceName": "Bandwidth"},
                ]
            raise ccc.HttpError(404, "costs_not_found")
        if "vercel" in url:
            return {"billing": {"plan": vercel_plan}}
        if "neon" in url:
            return {"organizations": [{"name": "Chaowalit", "plan": neon_plan}]}
        raise AssertionError(url)

    return fetch


class CloudCostCheckTest(unittest.TestCase):
    def run_with(self, **kw):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RAILWAY_BUDGET_USD", None)
            os.environ.pop("R2_BUDGET_USD", None)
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
        self.assertAlmostEqual(result["projected_month_usd"], 30.96, places=1)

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

    def test_vercel_and_neon_leaving_free_alert(self):
        result = self.run_with(
            vercel_plan="enterprise", vercel_charged=True, neon_plan="launch"
        )
        joined = " ".join(result["failed"])
        self.assertIn("vercel:plan is enterprise, not pro", joined)
        self.assertIn("neon:Chaowalit is on plan launch", joined)

    def test_vercel_pro_within_budget_is_ok(self):
        result = self.run_with(vercel_charged=True)  # $20 seat + $1 usage
        self.assertEqual(result["failed"], [])
        vercel = next(p for p in result["providers"] if p["provider"] == "vercel")
        self.assertEqual(vercel["billed_30d_usd"], 21.0)
        self.assertEqual(vercel["budget_usd"], 25.0)

    def test_vercel_over_budget_alerts(self):
        with mock.patch.dict(os.environ, {"VERCEL_BUDGET_USD": "20"}):
            result = ccc.run_checks(
                secrets, make_fetch(vercel_charged=True), NOW, r2_ok
            )
        self.assertIn(
            "vercel:billed $21.00 in the last 30 days > budget $20.00", result["failed"]
        )

    def test_vercel_plan_can_be_pinned_back_to_hobby(self):
        with mock.patch.dict(
            os.environ, {"VERCEL_PLAN": "hobby", "VERCEL_BUDGET_USD": "0"}
        ):
            result = ccc.run_checks(
                secrets, make_fetch(vercel_charged=True), NOW, r2_ok
            )
        joined = " ".join(result["failed"])
        self.assertIn("vercel:plan is pro, not hobby", joined)
        self.assertIn("vercel:billed $21.00", joined)

    def test_vercel_charge_without_readable_amount_fails_the_lookup(self):
        for bad in (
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
            "vercel:billed $0.004 in the last 30 days > budget $0.00",
            result["failed"],
        )

    def test_vercel_tiny_overrun_shows_every_digit(self):
        with mock.patch.dict(os.environ, {"VERCEL_BUDGET_USD": "0"}):
            result = ccc.run_checks(
                secrets, make_fetch(vercel_charged=[{"BilledCost": 1e-05}]), NOW, r2_ok
            )
        self.assertIn(
            "vercel:billed $0.00001 in the last 30 days > budget $0.00",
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

    def test_vercel_empty_charges_body_is_not_a_charge(self):
        result = self.run_with(vercel_charged="empty")
        self.assertNotIn("vercel:billing charges in the last 30 days", result["failed"])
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
