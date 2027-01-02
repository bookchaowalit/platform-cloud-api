# cloud-api

Moved out of solo-empire `services/cloud-api` on 2026-10-11 with its history (subtree split).
**Standalone:** the sanitized provider adapters (`cloud_usage`, `paas_action`, `paas_execute`,
`paas_inventory`, `render_preflight` and their helpers, including `secret_resolver`, `decision_store`,
`task_store`) are vendored in `adapters/` (copied from solo-empire `infra/scripts/{platform,utils}`), and the
registries they read live in `registry/` (`cloud-providers.yaml`, `paas-action-policy.json`,
`free-resource-index.json`). No other checkout is needed.
Optional: `SOLO_ACCOUNTS_ROOT` (a `bookchaowalit/platform-accounts-api` checkout) enables the account-metadata section;
a git-ignored `.env` at the repository root is loaded without overriding the shell.
Tests: `python3 -m unittest discover -s tests -p '*test*.py'`.

---

# Solo Empire Cloud API

`cloud-api` is the independently runnable backend for the Cloud/PaaS
extraction pilot. It exposes the existing sanitized usage and inventory
projections through a versioned `cloud.v1` contract; it does not read provider
credentials in the browser and it never returns provider payloads.

The legacy `infra/dashboard` facade was removed from solo-empire on 2026-10-11; `owner-web`
(`bookchaowalit/life-dashboard-web`) is the web surface.

## Run

From this repository root:

```bash
python3 server.py
```

The default listener is `http://127.0.0.1:3440`. Configure `CLOUD_API_HOST`,
`CLOUD_API_PORT`, and `CLOUD_API_CORS_ORIGINS` as needed. A non-loopback bind
fails closed unless `CLOUD_API_TOKEN` is set; use TLS and an authenticated
reverse proxy before exposing it beyond the local machine.

Read-only routes default to offline/credential-only mode. Add `?live=true`
only when an explicit provider read is wanted:

```text
GET /health
GET /api/v1/cloud/usage?live=false
GET /api/v1/paas/inventory?live=false
GET /api/v1/paas/actions
GET /api/v1/paas/render/discovery?live=false
GET /api/v1/paas/render/action-preflight?...  # read-only preflight
POST /api/v1/paas/commands                     # local-owner boundary
```

The command route is intentionally not a general browser mutation API. It
requires a loopback peer, an allowed local `Origin`,
`X-Solo-PaaS-Command: 1`, JSON content, and (when configured) the bearer
token. `paas_execute.dispatch` remains the authority for proposal binding,
approval freshness, confirmation, provider preflight, atomic claim, and
ambiguous-result handling.

See the machine-readable [Cloud API v1 envelope contract](contracts/cloud.v1.json)
for the shared `contract` and `route` fields returned by each projection.

Run the deterministic backend tests with:

```bash
python3 -m unittest discover -s tests -p '*test*.py'
```

Dependencies are pinned in `uv.lock` (`pyproject.toml` lists them; the repository is not an
installable package). The same checks CI runs:

```bash
uv sync --frozen --all-extras
uvx ruff@0.17.1 check . && uvx ruff@0.17.1 format --check . && uv run mypy . && uv run python -m pytest -q
```

Sentry error reporting is opt-in: it stays off unless `SENTRY_DSN` is set (then `sentry-sdk` from
the lock must be installed).

## Daily cloud cost check

`adapters/cloud_cost_check.py` runs every morning on the WSL workstation
(systemd user timer, 08:30 Asia/Bangkok, `Persistent=true` so a day missed
while Windows sleeps runs at wake-up). It reads, with the workstation's
Infisical login (`SECRETS_PROVIDER=infisical`):

| Provider | Checked | Alerts when |
|---|---|---|
| Railway | month-to-date usage of the workspace, projected to the end of the billing period | projected above `RAILWAY_BUDGET_USD` (35), spent at 80% of the workspace usage limit, or over the limit |
| Cloudflare | account subscriptions, R2 storage estimate (`cloudflare_r2_usage`) | any subscription with a price above 0, R2 above `R2_BUDGET_USD` (3) |
| Vercel | team plan, billed cost of the running billing period, and the usage of this billing period at list price carried on to its end at the rate of the last 3 days | plan other than `VERCEL_EXPECTED_PLAN` (pro; `VERCEL_PLAN` is read when it is not set), billed above `VERCEL_BUDGET_USD` (20, the Pro seat alone; the period that just closed is still checked for four days, as its last charges come late), or on the way to a bill above it once the plan's credit (`VERCEL_CREDIT_USD`, 20) is used up (not in the first 3 days of a period) |
| Neon | plan of every organization; compute used by each project, projected to the end of the billing period at its average pace or that of the last 3 days, whichever is faster | any plan other than free; a project projected above `NEON_FREE_CU_HOURS` (100, the free plan), where the database stops until the next period (not in the first 3 days of a month) |

Render is not read (no API key stored; its paid services are suspended).
It posts `{"ok", "failed", "projected_month_usd"}` to heartbeat `cloud-costs`
of `platform-uptime-worker`: `ok:false` alerts at once, and no report for 3 days
alerts too. The job itself fails only when a provider could not be read or the heartbeat was not
recorded, not for a budget finding. Each run keeps the full result in
`~/.local/state/cloud-cost-check/<date>.json`. Secret values stay in memory.

The Railway result also lists the cost of each project this billing period
(`projects`, largest first, with its projection; projects under $0.01 are
summed in `other_projects_usd`). Railway's API reports usage, not money, so
the check multiplies CPU, memory, egress and volume usage by the prices in
`RAILWAY_PRICES` (docs.railway.com/pricing/plans). `computed_usd` is that
sum; it matched the workspace total to 99.8% on 2026-12-08. If Railway changes
its prices, update `RAILWAY_PRICES`. The breakdown never alerts, and a failed
breakdown (`projects_error`) does not fail the check.

```bash
# by hand, without the heartbeat
SECRETS_PROVIDER=infisical INFISICAL_CLI_ENABLED=1 python3 adapters/cloud_cost_check.py --dry-run
# install the timer (WSL, as the owner)
install -m 644 ops/systemd/cloud-cost-check.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now cloud-cost-check.timer
```

When it alerts: open the provider dashboard named in `failed`. For Railway,
`projected` means the current pace would pass the budget by the end of the
period; look at the project usage page for the service that grew.

## Vercel missed builds report

Production builds on Vercel are paused through 2027-01-13. To see which projects have fallen behind, run
`SECRETS_PROVIDER=infisical INFISICAL_CLI_ENABLED=1 python3 adapters/vercel_missed_builds.py`. For each
project of the team it prints the date of the latest commit on the production branch and the date of the
last READY production deployment (both UTC), with the `stale` projects, whose commit is newer, first. A
date that is missing or cannot be read shows as `unavailable` and makes the project `unknown`, not
`stale`; so does a newer deployment that was built from another commit. Only projects linked to
github.com can be compared, and a commit counts even if Vercel would have skipped its build. The report
sends only GET requests to Vercel and GitHub: it never starts a build or a deployment, so the pause stays
in place.
