#!/usr/bin/env python3
"""Tests for the Vercel missed builds report (synthetic data, no network, no secrets)."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from email.message import Message
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "adapters"))

import vercel_missed_builds as vmb  # noqa: E402 (sibling import after sys.path setup)
from auth_resolver import AuthResolution  # noqa: E402 (sibling import)

OLD = "2027-01-01T08:00:00Z"
NEW = "2027-01-02T09:30:00Z"


def project(name: str, **link: Any) -> dict[str, Any]:
    base = {"type": "github", "org": "acme", "repo": name, "productionBranch": "main"}
    return {"id": f"prj_{name}", "name": name, "link": {**base, **link}}


def deployment(at: str, sha: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "created": int(datetime.fromisoformat(at).timestamp() * 1000),
        "target": "production",
        "readyState": "READY",
        "meta": {"githubCommitSha": sha} if sha else {},
        **extra,
    }


class FakeApis:
    """Answers urlopen from synthetic data and records every request."""

    def __init__(
        self,
        projects: list[dict[str, Any]],
        commits: dict[str, Any],
        deployments: dict[str, Any],
        page_size: int = 100,
    ) -> None:
        self.projects = projects
        self.commits = commits  # repository -> (date, sha) or an HTTP status
        self.deployments = deployments  # project name -> list or an HTTP status
        self.page_size = page_size
        self.requests: list[urllib.request.Request] = []

    def answer(self, url: str) -> Any:
        parts = urlsplit(url)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        if parts.netloc == "api.github.com":
            found = self.commits[parts.path.split("/")[3]]
            if isinstance(found, tuple):
                return {"sha": found[1], "commit": {"committer": {"date": found[0]}}}
            return found
        if parts.path == "/v10/projects":
            start = int(query.get("from", 0))
            end = start + self.page_size
            following = str(end) if end < len(self.projects) else None
            return {
                "projects": self.projects[start:end],
                "pagination": {"next": following},
            }
        if parts.path == "/v7/deployments":
            found = self.deployments[query["projectId"].removeprefix("prj_")]
            return {"deployments": found} if isinstance(found, list) else found
        raise AssertionError(f"unexpected request: {url}")

    def urlopen(self, request: urllib.request.Request, timeout: int) -> io.BytesIO:
        self.requests.append(request)
        found = self.answer(request.full_url)
        if isinstance(found, int):
            raise urllib.error.HTTPError(
                request.full_url, found, "no", Message(), io.BytesIO(b"secret body")
            )
        return io.BytesIO(json.dumps(found).encode())


class MissedBuildsTest(unittest.TestCase):
    def run_main(self, apis: FakeApis, github: str | None = "gh-token") -> Any:
        def auth(provider: dict[str, Any]) -> AuthResolution:
            token = {"vercel": "vc-token", "github": github}[provider["id"]]
            return AuthResolution(
                status="configured" if token else "not_configured", credential=token
            )

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(urllib.request, "urlopen", apis.urlopen),
            mock.patch.object(vmb, "resolve_provider_auth", auth),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = vmb.main()
        return code, out.getvalue(), err.getvalue()

    def row(
        self, commit: Any, deployments: Any, github: str | None = "gh", **link: Any
    ) -> dict[str, Any]:
        apis = FakeApis([project("site", **link)], {"site": commit}, {})
        apis.deployments["site"] = deployments
        with mock.patch.object(urllib.request, "urlopen", apis.urlopen):
            rows = vmb.build_report("vc", github)
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_report_lists_stale_first_with_both_dates(self):
        apis = FakeApis(
            [project("fresh"), project("behind"), project("empty")],
            {"fresh": (OLD, "a1"), "behind": (NEW, "b2"), "empty": (NEW, "c3")},
            {
                "fresh": [deployment(NEW, "a1")],
                "behind": [deployment(OLD, "b1")],
                "empty": [],
            },
        )
        code, out, err = self.run_main(apis)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertIn("paused through 2027-01-13", lines[0])
        self.assertEqual(
            lines[2].split(),
            ["stale", "behind", "2027-01-02", "09:30", "2027-01-01", "08:00"],
        )
        self.assertRegex(
            lines[3],
            r"^unknown +empty +2027-01-02 09:30 +unavailable +\(.*no READY production",
        )
        self.assertEqual(
            lines[4].split(),
            ["up_to_date", "fresh", "2027-01-01", "08:00", "2027-01-02", "09:30"],
        )
        self.assertEqual(lines[5], "stale=1 unknown=1 up_to_date=1")

    def test_only_get_requests_without_a_body_to_read_endpoints(self):
        apis = FakeApis(
            [project("behind"), project("fresh")],
            {"behind": (NEW, "b2"), "fresh": (OLD, "a1")},
            {"behind": [deployment(OLD, "b1")], "fresh": [deployment(NEW, "a1")]},
        )
        self.run_main(apis)
        self.assertEqual(len(apis.requests), 5)
        for request in apis.requests:
            self.assertEqual(request.get_method(), "GET")
            self.assertIsNone(request.data)
            parts = urlsplit(request.full_url)
            token = request.get_header("Authorization")
            if parts.netloc == "api.github.com":
                self.assertRegex(parts.path, r"^/repos/acme/\w+/commits/heads/main$")
                self.assertEqual(token, "Bearer gh-token")
            else:
                self.assertEqual(parts.netloc, "api.vercel.com")
                self.assertIn(parts.path, ("/v10/projects", "/v7/deployments"))
                self.assertEqual(token, "Bearer vc-token")

    def test_other_hosts_are_refused(self):
        with (
            mock.patch.object(urllib.request, "urlopen") as urlopen,
            self.assertRaises(ValueError),
        ):
            vmb.get_json("https://api.vercel.com.example.org/v10/projects", "t")
        urlopen.assert_not_called()

    def test_the_built_commit_is_up_to_date_whatever_its_date(self):
        self.assertEqual(
            self.row((NEW, "a1"), [deployment(OLD, "a1")])["status"], "up_to_date"
        )

    def test_deployment_without_a_commit_is_compared_by_date(self):
        self.assertEqual(
            self.row((OLD, "a1"), [deployment(NEW)])["status"], "up_to_date"
        )
        self.assertEqual(self.row((NEW, "a1"), [deployment(OLD)])["status"], "stale")

    def test_newer_deployment_of_another_commit_is_unknown(self):
        row = self.row((OLD, "a2"), [deployment(NEW, "a1")])
        self.assertEqual(row["status"], "unknown")
        self.assertIn("another commit", row["notes"][0])

    def test_only_ready_production_deployments_count_in_any_order(self):
        row = self.row(
            (NEW, "a2"),
            [
                deployment("2026-12-01T00:00:00Z", "a0"),
                deployment(OLD, "a1"),
                deployment("2027-01-03T00:00:00Z", "a2", readyState="BLOCKED"),
                deployment("2027-01-03T00:00:00Z", "a2", target=None),
            ],
        )
        self.assertEqual(row["status"], "stale")
        self.assertEqual(
            row["last_ready_deployment"],
            datetime.fromisoformat(OLD),
        )

    def test_missing_data_is_unknown_and_named(self):
        ready = [deployment(OLD, "a1")]
        cases = [
            ("commit: HTTP 404", self.row(404, ready)),
            ("commit: commit without", self.row({"sha": "a"}, ready)),
            ("commit: no GitHub credential", self.row((NEW, "a"), ready, github=None)),
            ("commit: gitlab", self.row((NEW, "a"), ready, type="gitlab")),
            (
                "production branch not given",
                self.row((NEW, "a"), ready, productionBranch=None),
            ),
            ("deployment: HTTP 500", self.row((NEW, "a"), 500)),
            ("deployment: unreadable", self.row((NEW, "a"), {"deployments": None})),
            (
                "deployment without a readable date",
                self.row((NEW, "a"), [deployment(OLD, created=None)]),
            ),
        ]
        for note, row in cases:
            with self.subTest(note):
                self.assertEqual(row["status"], "unknown")
                self.assertIn(note, row["notes"][0])

    def test_project_without_a_repository_is_unknown(self):
        apis = FakeApis(
            [{"id": "prj_cli", "name": "cli"}], {}, {"cli": [deployment(OLD)]}
        )
        _, out, _ = self.run_main(apis)
        self.assertRegex(out, r"unknown +cli +unavailable +2027-01-01 08:00 .*no Git")

    def test_branch_with_a_slash_keeps_its_path(self):
        apis = FakeApis(
            [project("site", productionBranch="release/v 1")],
            {"site": (OLD, "a1")},
            {"site": []},
        )
        self.run_main(apis)
        self.assertTrue(
            any(
                r.full_url.endswith("/commits/heads/release/v%201")
                for r in apis.requests
            )
        )

    def test_every_page_of_projects_is_read(self):
        names = ["a", "b", "c"]
        apis = FakeApis(
            [project(n) for n in names],
            dict.fromkeys(names, (NEW, "x2")),
            {n: [deployment(OLD, "x1")] for n in names},
            page_size=2,
        )
        _, out, _ = self.run_main(apis)
        self.assertIn("stale=3 unknown=0 up_to_date=0", out)

    def test_unreadable_project_list_gives_no_report(self):
        apis = FakeApis([], {}, {})
        with mock.patch.object(apis, "answer", return_value=403):
            code, out, err = self.run_main(apis)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, "no report: Vercel projects: HTTP 403\n")


if __name__ == "__main__":
    unittest.main()
