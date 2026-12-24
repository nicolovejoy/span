# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Local observability for a SPAN Smart Panel: a collector on a Raspberry Pi reads the panel into
InfluxDB; detectors derive events; Grafana and a Vercel-hosted Next.js explorer show it; emails
report on it. **Panel IP:** 192.168.4.72 (static).

This file is the brief: rules, traps, open work, pointers. How things came to be is in
`docs/history.md` (verbatim, newest first; the fuller pre-2026-12-22 text of every section here is
there). Ordering of future work: `docs/roadmap.md`.

## Quick Start

```bash
# One-shot health check of the whole stack (panel, Pi services, freshness, backup)
./status.sh

# Full stack lives on the Pi (ssh nico@phrpi.local); manage it there:
cd pi && docker compose up -d
```

Pi tests (matplotlib is stubbed in `pi/conftest.py`):
`cd pi && uv run --python 3.11 --with pytest --with httpx --with influxdb-client --with tzdata --with matplotlib pytest -q`

Web tests: `cd web && npm test` (vitest; chart/React wiring is manual-verify).

## Machines (decided 2026-08-13)

- **Pi** (`phrpi.local` → 192.168.4.53 eth0; 192.168.5.50 is its wlan0 backup, which `status.sh`
  falls back to): single source of truth. Runs the whole Docker stack and the nightly backup.
- **Mini**: no SPAN services. Revisit only if #18 (TimescaleDB) lands.
- **Laptop**: dev only, checkout `~/src/span`.
- **The Pi's checkout is `/home/nico/SPAN`, capital S, on purpose.** `span-backup.service`
  hardcodes that path and backup guards the only unrecoverable state. To rename: edit the unit and
  `systemctl daemon-reload` first. Compose volumes are `pi_*` (named after the `pi/` directory).
- **Before any Pi rebuild:** the checkout is on `main` at the merge commit, and any new `pi/*.py`
  has its own `COPY` line in `pi/Dockerfile` (a missing one crash-loops the containers).

## Pi stack (`pi/`, `docker-compose.yml`)

- **Collector:** `collector_v2.py` + pure `span_v2.py` (service `collector`, container
  `span-collector`). Subscribes to the panel's MQTT broker, snapshots every 30 s into `panel` /
  `circuit` / `collector_poll` / `panel_lifecycle`. Secrets are compose file secrets, no `env_file`.
  Exits after 10 min without an ok snapshot so it restarts and re-fetches the panel CA.
  `collector_health.py` is the pure gap/coverage math. `*_v2` measurements are shadow-run leftovers.
- **Circuit loads are negative `power_w`;** consumers take `abs()`. `feedthrough_power_w` (the
  sub-panel: washer, dryer, garage, recirc pump) swings negative too.
- **`hvac_classifier.py` + pure `hvac_modes.py`:** 5-min `hvac_mode` intervals
  (heat/cool/hot_water/idle/ambiguous); `--loop` / `--backfill` / `--backtest`, plus a 02:00 Pacific
  sweep re-doing the last 2 days. Needs `weather_poller.py` (hourly Open-Meteo into `weather`); with
  no weather, intervals degrade to `ambiguous`. Both self-heal only ~2 days: a longer outage needs a
  manual `--backfill`. `ambiguous` is the 58–68°F outdoor band, not a metering gap.
- **On days averaging ≤58°F the classifier labels space heating as hot water.** Alerts, emails and
  `/trends` therefore show "Heat + hot water" as one number on those days; the explorer's breakdown
  rows and events lane still show raw labels.
- **`bath_detector.py` + pure `attribution.py`:** baths from the `hvac_mode` timeline. 6 h lookback,
  judges only whole runs ended ≥20 min ago, rejects runs overlapping a heated wash and cold-weather
  heating runs (peak 5-min power too low for hot water at the outdoor temperature; deployed
  2026-12-22). **Never run `--backfill`:** it only adds, and can restore deleted false baths.
  Replay: `pi/tools/bath_replay.py`. Notes: `docs/superpowers/notes/2026-12-21-bath-detector-accuracy.md`.
- **`charge_detector.py`:** EV sessions, written only once *ended*, keyed by exact start;
  `--backfill --days N` rebuilds from raw. EV accounting is pinned to `CHARGE_CIRCUIT` in
  `pi/ev_circuit.py`, not the `Car` regex. The car is an Ioniq 5; "Tesla Car Charger" is only
  SPAN's circuit label.
- **`laundry_detector.py` + pure `laundry.py`:** dryer runs from the sub-panel feed into
  `dryer_event` (same loop and backfill pattern). Runs under 1 kWh are top-ups: stored and shown,
  not counted as loads in the weekly email. Heated washes go to
  `wash_event`: heat phases 45 min or less apart are one wash (`find_wash_events`), and the energy
  is the heating above idle only. A cold wash is invisible, and a heated one whose phases stay
  under 15 min is missed.
- **`wall_connector_poller.py`:** the charger's own cumulative kWh (192.168.7.124, every 60 s) into
  `wall_connector`. Its absolute value is unverified, so compare windows by differencing. Not in
  `/api/health`. Reconciled 2026-12-23: `charge_event` misses no charging, and SPAN reads about
  1.5% above the charger (`docs/history.md`).
- **`influx_tasks/*.flux`:** the `circuit_5m` / `circuit_1h` rollups. The counter branch sums only
  plausible steps of SPAN's cumulative meter, because a panel restart reads 0 and returns at a lower
  baseline. SPAN lands energy in ~15-min batches, so never bound a step by implied power alone.
  After editing a `.flux`: `./provision_influx_tasks.sh`, `docker compose build daily-report`, then
  backfill with `docker compose run --rm --no-deps …` (without `--no-deps` compose recreates
  `influxdb`). Detail: `pi/influx_tasks/README.md`.
- **`daily_report.py`** (7am, via Resend, rendered by `email_kit.py`): Monday weekly briefing, daily
  anomaly check, daily data-gap alert, and an opt-in heat-pump cooling alert (`HVAC_COOL_ALERT=1` in
  `pi/.env`). Weekly briefing: house-only headline and deltas, car below zero on its own line,
  then a car month and year line (`car_period_stats`; the first email of a month adds the
  finished month's total);
  long-run column is an average week over the trailing 52; year-over-year is dormant until January
  2027. Preview: `pi/tools/render_sample_weekly.py OUT_DIR`.
- **Anomaly alerts** (`report_baseline.py`): nothing fires unless |excess| × `ENERGY_RATE` ≥ $1.50.
  HVAC is judged against days within ±3°F in the previous 60. Backtest: `pi/tools/alert_backtest.py`.
- **`cloudflared`:** the `phrpi` tunnel is shared with the nudge project, so **restarting it blips
  other sites.** Routes are dashboard-managed. The token is a compose secret read via
  `--token-file`: never re-add `--token` or `env_file: .env` to this service (either puts secrets in
  `docker inspect`). Rotation steps: `docs/history.md`.
- Also: `rates.py` (TOU schedule), `telegraf.conf` (host and container metrics into `telemetry`),
  `grafana/provisioning/` (incl. dashboard `pi-health`), `categories.json` (shared with `web/`).
- **Backup** (`pi/backup/`): nightly restic to Cloudflare R2 at 03:30, covering InfluxDB, the lights
  project's TimescaleDB, the Grafana volume and the `.env` files. Restore runbook:
  `pi/backup/README.md`. The repo password is 1Password `phrpi-restic-backup`; without it every
  snapshot is unrecoverable.

## Credentials

The Pi's `pi/.env` is generated, never hand-edited. `pi/.env.tpl` lists every key, secrets as
1Password references (vault `dev-secrets`). To change a value: update 1Password or the template,
then run `pi/render_env.sh` from the laptop (it diffs key names, asks before swapping, keeps
`.env.bak`, restarts nothing). The Pi has no `op`. A changed compose secret needs
`docker compose up -d --force-recreate --no-deps <service>`.

## SPAN API

v2 only: `POST /api/v2/auth/register` → `accessToken` + `ebusBrokerPassword`; readings come from the
panel's MQTT broker (8883, username = serial, Homie topics), LAN-only. `GET /api/v2/status` is
unauthenticated (what `status.sh` probes). v1 is removed by SPAN on 2026-12-31; nothing here uses it.

## web/ (Power Explorer)

Next.js 16 on Vercel (project `nico-lovejoys-projects/span`, `span.pianohouseproject.org`),
auto-deployed from GitHub pushes. Deploy and auth setup: `docs/web-deploy.md`.

- **Cloudflare Bot Fight Mode must stay OFF on the `pianohouseproject.org` zone.** It challenges
  Vercel's own Influx queries: `/api/health` 503s and charts go blank while the Pi is healthy, and
  it looks like a rate limit. A WAF skip rule does not fix it on the free plan. Read the firewall
  events export before theorising.
- **Influx access:** `influx.pianohouseproject.org` behind CF Access, with the `span-web` service
  token (`CF_ACCESS_CLIENT_ID/SECRET` in the Vercel env; `web/lib/influx.ts`).
- **`/api/health`** (UptimeRobot and prompt-lab's health email): `HEALTH_CHECKS` in
  `web/lib/health.ts`: collector ≤300 s, backup ≤30 h, weather ≤5 h, hvac_mode ≤75 min. 503 on any.
- **State is client-driven** (`ExplorerClient.tsx`): pan/zoom never navigates. The URL is intent
  only (`?range=7d&off=Car`); a reload resets pan/zoom by design.
- **Selection is stored as what is off** (`off=`, one `offc=` per circuit; `lib/selection.ts`), so
  a new category defaults on. Legacy `show=` and `drill=` still parse (email deep links).
  Reader-facing strings: `lib/explorerCopy.ts`. The chart is stacked bands only, no per-circuit
  lines (Nico, 2026-11-23). Total shows only while nothing is off.
- **Unmonitored** (shown as "Washer/dryer/sub-panel"; data key and `off=Unmonitored` unchanged) is
  mean `panel.grid_power_w` minus the five category means, floored at 0 (`lib/unmonitoredSeries.ts`).
- **The breakdown table snaps to Pacific calendar periods** (day / Monday-start week / month /
  year, by window length) while the chart shows the exact window. Logic: `web/lib/energyWindow.ts`.
  Percent deltas are suppressed under a 1 kWh prior base.
- **Events layer:** lanes under the chart plus an `EventList`, from `/api/events`
  (`lib/eventRuns.ts`, `lib/eventLanes.ts`). `events=0` hides it.
- **`/trends`:** stacked bars by purpose per Pacific period (`lib/trends.ts`, `lib/trendsQuery.ts`,
  `lib/trendLayers.ts`, `lib/trendsUrl.ts`). House stacks above zero, car hangs below; totals and
  shares are house-only. Data starts **2026-01-03 Pacific**. An in-progress bar is drawn at its
  projected size; the Where-it-went panel stays actual.
- **Caching:** client `TtlLru` (`lib/clientCache`) in front of a server LRU (`lib/queryCache`).
- Categories come from `pi/categories.json`, copied in by `predev` / `prebuild`.
- Specs and plans for all of the above: `docs/superpowers/specs/`, `docs/superpowers/plans/`.

## Decided, don't re-raise

- The Control circuit sitting at ~107 W (about $5.60/month): Nico chose not to pursue it, 2026-11-13.
- A separate heat-pump fault rule (aux heat on a warm day): declined 2026-11-23.
- A weather-adjusted "expected kWh" in the weekly email: tested and rejected.
- The dashboard is publicly reachable on purpose.
- A "panel restarted" note in the anomaly email: dropped 2026-12-23. The rollups already keep a
  restart out of the totals, and `panel_lifecycle` is not a restart signal (it logs MQTT
  reconnects and missed the one real counter reset since the v2 cutover). If ever wanted, detect
  every circuit's counter stepping down in one snapshot. Evidence: `docs/history.md`.

## Next Steps

Start at `docs/roadmap.md`. Near-term:

- **Set `HVAC_COOL_ALERT=0` in spring 2027**, or it emails every warm day.
- **Shower predicates** in `attribution.py`; **#3** cold-weather aux suppression; a **recirc-pump
  analysis** (runs land in `recirc` from 2026-11-13, pushed by home-assistant; nothing reads it
  yet). The pump's schedule changed on 2026-11-29, so never compare recirc across that date without
  allowing for it. Thread: `~/src/.handoff/home-assistant-span.md`.
- **Thermostat ground truth:** none exists; the Resideo developer application (2026-04-09) is
  unanswered. If it lands, gate the classifier on the API's mode.
- **Presence signal from lights-circuit baseline deviation:** idea, not built. Calibration case
  and sketch: `docs/superpowers/notes/2026-09-04-vacation-and-dhw-ground-truth.md`.
- **Dashboard access model:** decision pending; candidate is a signed-cookie unlock link in
  middleware. `/api/health` must stay exempt.
- **Events layer follow-ups** (none blocking): mode-run `$` uses the flat rate while bath/charge
  rows use TOU; `queryEvents` looks back only 24 h for events overlapping the window start; lane
  hit-targets overlap at 7d+; no loading state; 44px first-paint shift. De-clutter pages: #25.
- **Explorer backlog:** chart E2E via a `MOCK_INFLUX` fixture mode (#13); IndexedDB cache across
  reloads (#10); polling cadence (#5); 1m smoothing (#7); PWA icon; in-email settings link (#8).
- **Cleanup candidates:** `daily_report.py`'s `query_total_kwh` and `_delta_arrow` are
  unreferenced, and `_run_segments` is called only by a test; the stale `span.` tunnel route; the `*_v2` measurements.
- **HVAC cooling watch:** the 2026-06-14 cooling fault apparently went away with the HRV off.
  Confirm with a 3–6 h `pi/hvac_probe.py` run during active cooling.

<!-- SHARED-CONVENTIONS:BEGIN v=ca40cc916ccf — auto-managed, do not edit here; source: prompt-lab/workflow/claude-md-shared.md (edit + re-sync) -->
## Shared conventions

<!-- These are Nico's cross-repo output rules. They're materialized into each repo's
CLAUDE.md so every agent (local, cloud, headless) sees them as plain text. Source of
truth: prompt-lab/workflow/claude-md-shared.md — edit there and re-sync, never here. -->

Reasons and incidents: `prompt-lab/docs/shared-conventions-detail.md`.

- **Bare URLs.** Print the full `https://…` or `http://localhost:…` URL. Never a page name alone, never a markdown `[label](url)` link.

- **Number multiple questions** (1., 2., 3.). A single question needs no number. Ask no more than 3 to 5 at a time when they are complicated.

- **Never ask Nico to recall a past event.** Look it up (history DB, git, logs), then propose something concrete. This overrides the brainstorming skill's "walk me through the last time" questions.

- **Recaps carry no issue numbers, PR numbers or commit hashes.** Lead with the change, then what is live, in flight and owed. If he needs one to act, give one full URL. Numbers belong in CLAUDE.md, PR bodies, handoff notes and the session record.

- **Smoke-test instructions stand alone.** Restate the full URL, the steps in order, and what pass and fail look like.

- **Store UTC; bucket and display days in `America/Los_Angeles`.** Implementation: `prompt-lab/web/day_helper.py`.

- **Above a command block, a plain-text label ending in a colon.** Never a bullet, dash, asterisk or number. For anything Nico pastes elsewhere, put a `================` ruler above the label and below the closing fence, outside the fence, each with a blank line before it. Loud copy targets lead the label with `📋` and bold `COPY THE BELOW`.

- **No backslash in a command block.** Write `';'` for `\;`, and one long line in place of a trailing `\`.

- **Reader-facing text lives in content or copy files, not components.** Where a repo ships French (selected-projects, ibuild4you), every string gets its translation and every English edit updates it. Glossary: `prompt-lab/workflow/localization/fr-glossary.md`.

- **A review another agent must act on is a PR comment** (`gh pr comment`). In-session reviews stay in chat. There is no devlog.md; the history DB is the session record.

- **Browser tests run headless, on Edge** (`channel: 'msedge'`). Never `headless: false`, `--headed`, `--debug`, `--ui` or `PWDEBUG` unless Nico asks in this session. For a visual check, take a screenshot or a trace. Only the Claude-in-Chrome extension drives his real Chrome.

- **WebKit on a Mac records no frames.** For local runs set `trace: { mode: 'retain-on-failure', screenshots: false }` (any mode) and leave video off. CI on Linux may keep them. `page.screenshot` is fine. Never `caffeinate -d` for this.
<!-- SHARED-CONVENTIONS:END -->
