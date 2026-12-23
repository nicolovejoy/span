# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Local observability tool for SPAN Smart Panel. Polls panel API, stores data in InfluxDB, visualizes in Grafana.

**Panel IP:** 192.168.4.72 (static)

## Quick Start

```bash
# One-shot health check of the whole stack (panel, Pi services, freshness, backup)
./status.sh

# Full stack lives on the Pi (ssh nico@phrpi.local); manage it there:
cd pi && docker compose up -d
```

## Machine roles (decided 2026-08-13)

- **Pi (`phrpi.local` → 192.168.4.53 on eth0; 192.168.5.50 is its wlan0 out-of-band backup,
  which `status.sh` uses as a fallback)** — single source of truth. Runs the whole Docker
  stack (dashboard itself is Vercel-hosted) + nightly restic backup. Stays this way deliberately: low blast radius,
  rebuilds from git.
- **Mini** (closet, ethernet to Pi, always-on) — no SPAN services. Observer/backup
  roles only (uptime monitoring is external — UptimeRobot via prompt-lab's
  declarative config; candidate second backup target). Revisit only if #18
  (TimescaleDB) lands, which would make it the storage box.
- **Laptop** — dev only. `status.sh` works from here; nothing
  runs in steady state. Checkout is `~/src/span`.

**Repo renamed `SPAN` → `span` on 2026-08-27** (GitHub `nicolovejoy/span`; the old URL still
redirects). The **Pi's checkout stays `/home/nico/SPAN`, capital-S, deliberately** —
`/etc/systemd/system/span-backup.service` hardcodes
`ExecStart=/home/nico/SPAN/pi/backup/backup.sh`, and backup guards the only unrecoverable state.
Its git remote was updated in place. Compose is unaffected either way: the project name derives
from the `pi/` directory, so volumes are `pi_influxdb-data`, never `SPAN_*`. Renaming that
directory later means editing the unit and `systemctl daemon-reload` first.

## Architecture

- `pi/` - Docker stack for Pi deployment (11 services)
  - `collector.py` (v1 REST) - **deleted 2026-11-13** after 8 clean days on v2; last in git at
    c98e7f4^. `SPAN_ACCESS_TOKEN` is gone from `pi/.env.tpl` too.
  - `collector_health.py` - Pure gap/coverage math + httpx error classification, no I/O (#16)
  - `hvac_modes.py` - Pure 5-min interval bucketing + two-stage heat/cool/hot-water/idle/ambiguous
    classification, no I/O (#14 sub-project 2)
  - `attribution.py` - Pure run-grouping + bath predicate over the `hvac_mode` timeline, no I/O
    (#14 sub-project 2); shower/laundry predicates are natural follow-on additions here
  - `bath_detector.py` - Detects bath events from the `hvac_mode` timeline: 6 h lookback, judges only
    whole runs that ended ≥20 min ago, and rejects runs overlapping a heated wash (sub-panel
    800-1300 W for ≥15 min, `laundry.py`); those 2026-12-21 changes are deployed. A cold-weather rule
    (peak 5-min power too low for hot water at the outdoor temperature) is built on branch
    `bath-cold-rule`, **not deployed**. **Don't run `--backfill`**: it only adds, and can restore deleted
    false baths. Offline replay `pi/tools/bath_replay.py`; spec
    `docs/superpowers/specs/2026-12-22-bath-cold-rule-design.md`; findings, results and pre-deploy
    checks: `docs/superpowers/notes/2026-12-21-bath-detector-accuracy.md` (§11).
  - `charge_detector.py` - Detects EV charging sessions (10min loop over a 12h lookback;
    writes a session only once it has *ended*, keyed by exact start time — until 2026-10-27 it
    wrote sessions at first sight and never updated them, so `charge_event` carried ~40% of the
    charger's energy. `--backfill --days N` rebuilds from raw.) The car is an Ioniq 5 (no app);
    "Tesla Car Charger" is just SPAN's circuit label.
  - `laundry_detector.py` + pure `laundry.py` - Dryer runs from `|panel.feedthrough_power_w|` into
    `dryer_event` (same loop / `--backfill --days N` pattern as the charge detector). Runs under
    1 kWh are short top-ups: stored, shown in the explorer, not counted as loads in the weekly email.
    Deployed and backfilled to January 2026-12-21.
  - `influx_tasks/*.flux` - the `circuit_5m` / `circuit_1h` rollup tasks. The counter branch
    sums only *plausible* steps of SPAN's cumulative meter (previous reading non-zero, step ≤
    10 kWh + 50 kW × elapsed): a panel restart on 2026-10-26 read 0 on every circuit for ~20 min
    and came back at a lower baseline, and the 0→baseline step was summed as +2,921 kWh of HVAC.
    SPAN's meter lands energy in ~15-min batches, so never bound a step by implied power alone.
    Details + probe table: `pi/influx_tasks/README.md`; findings:
    `docs/superpowers/notes/2026-10-27-ev-accuracy-findings.md`. After editing a `.flux`:
    `./provision_influx_tasks.sh`, `docker compose build daily-report`, backfill with
    `docker compose run --rm --no-deps …` (without `--no-deps` compose recreates `influxdb`).
  - `wall_connector_poller.py` - Polls the Tesla Wall Connector Gen 3's unauthenticated local API
    (192.168.7.124, DHCP-reserved) every 60s into a `wall_connector` measurement: the charger's own
    cumulative kWh, ground truth for `charge_event`. Not in `/api/health` yet.
  - `weather_poller.py` - Hourly outdoor temp/humidity/cloud-cover from Open-Meteo into a
    `weather` measurement (#14 Phase 1). Unblocks the heat/cool split and cold-weather
    aux-heat suppression (#3) — neither built yet.
  - `hvac_classifier.py` - Classifies heat-pump operation into 5-min `hvac_mode` intervals
    (heat/cool/hot_water/idle/ambiguous) via `hvac_modes.py`, writing to Influx; `--loop` /
    `--backfill` / `--backtest` modes plus a nightly 02:00 Pacific self-heal sweep re-backfilling
    the last 2 completed days (#14 sub-project 2). Depends on `weather_poller.py`'s output — no
    weather data degrades intervals to `ambiguous`. Writes no health point and isn't in
    `pi-health.json`; `/api/health` does check `hvac_mode` freshness (≤75 min, since 2026-09-05).
  - `daily_report.py` - Weekly energy briefing (Mondays) + daily anomaly-check email + daily
    data-gap alert via Resend, all at 7am; plus an opt-in daily heat-pump cooling alert
    (`HVAC_COOL_ALERT=1` in `pi/.env`, ≥15 min of `cool` intervals yesterday) — on for heating
    season, off for cooling season. Added 2026-09-10 after the Stiebel ran cooling on its own
    comfort setpoint (since raised 22.5→24°C) while the Honeywells sat on heat.
    Email overhaul (plan `docs/superpowers/plans/2026-11-05-email-overhaul.md`, code 2026-11-05):
    `email_kit.py` (inlined styles, plain-text part, dark-mode wrapper; needs its Dockerfile COPY,
    present) for all four emails, dashboard deep links, a heat/cool/hot-water split in the weekly
    briefing and HVAC anomaly email (from `hvac_mode`), and anomaly emails that say NEW today or
    Day N since …, backed by episode-start state. Deployed to the Pi 2026-11-13 (the `daily-report`
    container had not been rebuilt since 2026-09-10, so emails 11-06 → 11-13 went out in the old
    format); first new-format send is the 2026-11-14 7am run, weekly briefing 2026-11-16.
    Weekly briefing accuracy pass (2026-11-13): the long-run column is an average *week* over the
    trailing 52 weeks of days with data, labelled by the weeks behind it ("vs 43-wk avg") — it used
    to compare a week against an average *month*, so everything read about -70%. Chart legends sit
    in one row above the plot in stack order, and bars include Unmonitored so they sum to the
    headline. Year-over-year (same week last year + the five weeks centred on it) is built but
    dormant until the data exists (first week: January 2027). The HVAC block states outdoor
    temperature as context only: a weather-adjusted "expected kWh" was tested and rejected (weekly
    heat kWh vs heating degree days, R² 0.62; similar-weather weeks differ ~4x, and January's
    heat/hot-water split looks off — not investigated).
    Car split (deployed 2026-11-23): the weekly briefing is house-only
    (headline, deltas, year-over-year) with the car drawn below zero in the charts and on its own line,
    pinned to `CHARGE_CIRCUIT` in `pi/ev_circuit.py`; the car line is hidden on a week with no charging. Preview from fixtures:
    `pi/tools/render_sample_weekly.py OUT_DIR`.
  - `rates.py` - TOU rate schedule for cost calculations
  - `telegraf.conf` - Host + per-container metrics (CPU/mem/disk/load/temp/docker) into the
    `telemetry` bucket (#16)
  - `docker-compose.yml` - InfluxDB, Grafana, collector, bath-detector, charge-detector,
    weather, hvac-classifier, daily-report, telegraf, cloudflared
  - `cloudflared` — the `phrpi` tunnel is **shared beyond SPAN** and its routes are
    dashboard-managed (Zero Trust → Tunnels → phrpi → Published application routes, read
    2026-09-19): `grafana.` → `grafana:3000`, `influx.` → `influxdb:8086`, and `koma.` /
    `michael.` → `nudge-board:80` (the nudge project: its own compose project `deploy`, attached
    to this stack's `pi_default` network). **Restarting it blips all of them.** The `span.` →
    `web:3000` route is stale (web retired 2026-08-13; dashboard cleanup optional). The token is a
    compose secret read via `--token-file` (2026-09-19, prompt-lab #55) — never re-add `--token`
    or `env_file: .env` to this service; either puts secrets back in `docker inspect`. Source of
    truth for the token: 1Password `dev-secrets` → `phrpi-cloudflared-tunnel-token` (field
    `credential`); the Pi's `pi/.env` is rendered from it via `pi/.env.tpl` (see § Credentials;
    the Pi has no `op`). To rotate: Cloudflare dashboard → tunnel → Add a connector → Refresh
    token, update the 1Password item, run `pi/render_env.sh` from the laptop, then `docker compose
    up -d --force-recreate --no-deps cloudflared` (`--force-recreate` because compose doesn't
    notice a changed secret value alone). Never hand-edit the Pi's `.env`.
  - `collector_v2.py` + pure `span_v2.py` — **the collector** (compose service `collector`, container
    `span-collector`) since the 2026-11-05 cutover (#26): subscribes to the panel's MQTT broker
    (8883, Homie topics), snapshots every 30s into `panel` / `circuit` / `collector_poll` /
    `panel_lifecycle` — the same schema v1 wrote, so downstream is untouched. Also writes one
    `collector_poll` point per snapshot (result/error + `panel_age_ms`) for observability (#16).
    Secrets are compose file secrets (no `env_file`). Exits after 10 min without an ok snapshot so
    the container restarts and re-fetches the panel CA. The `*_v2` measurements are shadow-run
    history (2026-10-28 → 11-05), harmless; drop whenever.
  - `grafana/provisioning/` - Auto-configured datasource + dashboards, incl. `pi-health.json`
    (uid `pi-health`) — collector poll failure rate, host + container metrics (#16)
- `web/` - Next.js power-explorer dashboard (Vercel-hosted, see § web/)
- `pi/backup/` - nightly restic backup to Cloudflare R2 (systemd timer, 03:30). Covers the
  only unrecoverable state: InfluxDB, the lights project's TimescaleDB (shares the Pi; not span data), the Grafana volume, and the `.env` files —
  everything else rebuilds from git. Config at `/etc/span-backup.env` on the Pi (rendered from
  `span-backup.env.tpl` via `op inject`; the Pi has no 1Password). **Restore runbook and setup
  steps: `pi/backup/README.md`.** The repo password lives in 1Password as `phrpi-restic-backup`
  — without it every snapshot is unrecoverable ciphertext.

## web/ — power explorer

Next.js 16 app, **Vercel-hosted** (project `nico-lovejoys-projects/span`,
domain `span.pianohouseproject.org`) since 2026-08-13, auto-deployed from
GitHub pushes via the Vercel Git integration. Pi-hosted as a Docker service
2026-05-09 → 2026-08-13.

- **Client-driven state** (`ExplorerClient.tsx`, since #11 2026-06-19): a client reducer owns `{from,to,interval,off}`. Pan/zoom updates client state only — it never navigates. The URL is **intent-only** (`?range=7d&off=Car`), synced via `history.replaceState`; transient pan/zoom is *not* in the URL. `page.tsx` SSRs the initial breakdown + seeds the client cache for a fast first paint, then the client owns every switch. A full reload resets pan/zoom to the preset (by design).
- **Selection (merged 2026-11-23, PR #29):** stored as what is *off* (`off=Car,Lights`, `lib/selection.ts`), so a new category defaults on; legacy `show=` (email deep links) still parses into it. `lib/selectionSummary.ts` derives panel rows and the headline from the energy rows the page already fetches (the snapped Pacific period, no new requests); `lib/stack.ts` turns per-category kW into cumulative layers; reader-facing strings live in `lib/explorerCopy.ts`. The page title is **"Power Explorer"** (h1, `<title>`, PWA manifest, iOS `appleWebApp.title`). `CategoryPanel` (sidebar, disclosure on narrow screens) has per-category checkboxes with kWh and four presets (Everything / House (no car) / HVAC only / Car only); `SelectionHeadline` shows the selection's kWh, share and $ for the snapped period. `PowerChart` draws a stacked area band per ticked category with a zero floor. Plan: `docs/superpowers/plans/2026-11-23-power-explorer-categories.md`. Unmonitored (shown to readers as "Washer/dryer/sub-panel" since 2026-11-23: `categoryLabel` in `lib/explorerCopy.ts`, `display_name` in `pi/daily_report.py`; the data key and `off=Unmonitored` are unchanged) is the top band (built on branch `unmonitored-band`, not merged; plan `docs/superpowers/plans/2026-11-23-unmonitored-band.md`): per bucket, mean `panel.grid_power_w` minus the five category means, floored at 0 (`lib/unmonitoredSeries.ts`, served in `/api/power`), the same residual as its kWh row, so its area is ≥ that row only by the clamped buckets; Total (the sum of all six bands, = the stack top) shows only while nothing is off.
  **Circuits (built on branch `explorer-circuits`, not merged; plan `docs/superpowers/plans/2026-11-23-power-explorer-circuits.md`):** the off set also holds circuits, one `offc=` per circuit (each `encodeURIComponent`-encoded); a partly-off category shows an indeterminate box and draws as category minus its off circuits (`subtractOffCircuits`, `lib/stack.ts`). Circuit data is the drill endpoints (`?drill=<cat>`), fetched only for expanded or partly-off categories at the category bucket. Total hides while any circuit is off. The drill's circuit lines and narrow-to-one focus are retired: ⌄ expands the panel's circuit rows, and legacy `drill=` parses as expanded + narrowed. A renamed circuit drops out of `offc` the first time its category's rows load (once per page load; panning never prunes).
- **Caching:** in-memory `TtlLru` (`lib/clientCache`) fronts `/api/power` + `/api/energy` (`lib/clientFetch`) → back-and-forth between visited windows = 0-network. Server LRU (`lib/queryCache`, both power + energy) + HTTP cache are the cold-miss backstop. IndexedDB-across-reload persistence still open (#10).
- **Breakdown table** = real 30s `integral()` via `/api/energy` (`cachedQueryEnergyByCategory`), keyed by window only so changing the bucket doesn't refetch it.
- **Breakdown table snaps to Pacific calendar periods (2026-08-28, decided over two design rounds):** the chart shows the exact zoom window, but the table describes the calendar day/week(Mon-start)/month/year nearest the view (grain from window length: ≤2d/≤14d/≤62d/else), anchored at the window's end — full period vs full prior period when historical, period-to-date vs same-elapsed-of-prior ("pace", clamped to the prior period's end) when it contains now. Headers name the period (`kWh · Aug 2026 · so far` / `vs Jul`). All pure logic + labels in `web/lib/energyWindow.ts` (`snapPeriod`, `periodLabel`, `computeDelta`), tested incl. DST + short-month clamp. Percent deltas are suppressed under a 1 kWh prior base — small denominators screamed (+137% on 1.3 kWh).
- **Events layer (2026-09-05):** two SVG lanes under the chart (heat-pump `hvac_mode` runs; `bath_event` + `charge_event` spans) drawn inside `PowerChart` via lightweight-charts' `timeToCoordinate` plus a per-render affine time→x map from two resolved bucket anchors (`resolveAnchors` + `affineXOf`) so they track pan/zoom, plus an `EventList` under the breakdown table (rows follow the visible window, click zooms). Data from `/api/events?from&to` → `{ modes, events, modesTruncated }`; runs grouped server-side by `lib/eventRuns.ts` (pure, tested), layout in `lib/eventLanes.ts` (pure, tested). Mode runs are skipped beyond 62-day windows. `events=0` in the intent URL hides the layer; on by default. Spec: `docs/superpowers/specs/2026-09-05-explorer-events-layer-design.md`. Future de-clutter / drill-down pages: #25.
- **`/trends` (2026-11-13):** stacked bars of energy by purpose per Pacific calendar period
  (months default, weeks Monday-start, years) + a ranked "Where it went" panel; kWh/$ toggle. Since 2026-11-23 (option C, matching the weekly email) the house layers stack above zero and Car charging hangs below on the same axis (`lib/trendAxis.ts`: one tick step from the larger side, positive labels both sides); the Where-it-went total, shares and the tooltip total are house-only (`houseKwh`), the car is its own kWh + $ line, and the base charge stays with the house. Car is still the `categories.json` `Car` regex, which today matches only `Outdoor / Tesla Car Charger`, the circuit the email pins.
  Intent URL `/trends?grain=week&end=2026-10-19&sel=2026-10-12` (`grain` default month, `end` =
  anchor period, `sel` = clicked bar; an old `sel` moves `end` to it so email deep links never
  rot) — parse/build in `lib/trendsUrl.ts`. Periods in `lib/trends.ts` (13 bars ending at the
  anchor; data starts **2026-01-03 Pacific** — raw `circuit`/`panel` begin 2026-01-04T05:29Z, not
  the spec's 2025-12-26). `/api/trends` → `lib/trendsQuery.ts` reuses `cachedQueryEnergyByCategory`
  per period (split at 2026-01-04 so pre-split HVAC is "HVAC (not split)") + `hvac_mode` field sums
  + `bath_event` kWh; layers in `lib/trendLayers.ts`: HVAC controls & pumps = the HVAC-category circuits the
  classifier never reads (today only `Heat pump (HP) / Control`, from the HVAC drill query);
  Unclassified HVAC = HVAC counter − controls − (heat + cool + hot water + idle), clamped ≥0, so
  HVAC layers sum to the circuit total. **Investigated 2026-11-13:** the old "counter > hvac_mode
  by 10–25%" was that Control circuit (33–78 kWh/month), not a metering gap — for the two
  classified circuits counter, power integral and `hvac_mode` agree within 0.3% every month.
  What is left as Unclassified is the classifier's `ambiguous` label (58–68°F outdoor band,
  27–75 kWh/month Apr–Oct): ~53% short isolated runs (≤25 min, peak ≥1.5 kW), ~17% touching
  hot-water runs. Since 2026-11-13 `hvac_modes._extend_hot_water_edges` labels the one partial
  interval at each end of a reheat as hot water (only when the interval beyond is idle); the
  backfill moved ~104 kWh to hot water (72 from heat, 22 ambiguous, 11 cool) and
  `attribution.bath_events` judges a run's DHW-shaped core, so baths are unchanged (170). Recirc was tested against 10 days of home-assistant history (37 cycles, 11-03 → 11-13,
  `~/src/.handoff/home-assistant-span.md`): short runs are not recirc (26% near a cycle vs 18%
  by chance; they recur ~every 2h round the clock, which Nico reads as overnight space heating);
  longer runs may be (11 of 17). Untestable for the 58–68°F band until spring. The ongoing
  recirc feed has been live since 2026-11-13: HA's InfluxDB integration pushes every state change
  into `span` as measurement `recirc` (tags `domain`, `entity_id` = `hot_water_pump` |
  `hot_water_cycle`; fields `value` 1/0, `state` on/off), using the write-only token
  `home-assistant-recirc`. Nothing in span reads it yet. Dishwasher
  (own circuit, 81 runs since April, ~1.0 kWh each) shows no hot-water effect: heat-pump energy
  in the 3h after a start matches control days within 0.1 kWh. The washer is on the subpanel and
  shows in `feedthrough_power_w` only as jitter (30s samples swinging 0–750 W around an
  unchanged ~250 W mean, seen 2026-11-13 from 12:30 Pacific), not as a rise in the mean. The same runs below 58°F are labelled heat today. The Control circuit itself
  sits at ~45 W or ~107 W and has been at 107 W nearly continuously since late Sept 2026
  (was 45 W whenever the compressor idled through June); cause unknown. Not heating season (Feb–Mar
  were mostly at 45 W; Jan 14–22 was pinned for nine days) and not tied to the mechanical
  visit ~2026-10-05. About $5.60/month. Nico looked at the year view 2026-11-13 and chose
  not to pursue it or contact the contractor; don't re-raise unless it changes. An in-progress period's bar is drawn at its projected full-period size (energy × calendar
  length ÷ elapsed, `projectionFactor` in `lib/trends.ts`; none under 1 day elapsed): faded with a
  dashed outline, a solid line at actual-so-far, and a footnote; the Where-it-went panel stays
  actual (2026-11-13). Periods cache 24h only once 3h past their end. Spec
  `docs/superpowers/specs/2026-10-26-trends-view-design.md`.
- Auto-coarsen interval picks bucket size to stay ≤175 points across the range
- Tests: `cd web && npm test` (vitest) — unit tests for the cache + intent-URL logic. Chart/React wiring is manual-verify.
- Categories sourced from `pi/categories.json` (copied to `web/categories.generated.json` by `predev`/`prebuild` — Vercel builds use this normal `prebuild` sync; the Dockerfile's copy-in path is a Docker-era leftover, no longer used)
- Talks to Influx via `influx.pianohouseproject.org` with the `span-web` CF Access service token (`CF_ACCESS_CLIENT_ID/SECRET` in the Vercel env activate the service-token path in `web/lib/influx.ts`)
- Built with `output: "standalone"` — a leftover from the Docker era, harmless on Vercel
- **Cloudflare Bot Fight Mode must stay OFF on the `pianohouseproject.org` zone.** It challenges the
  Vercel→Influx path and breaks the dashboard. Outage 2026-08-21: 453 of 500 firewall events in 24h
  were `bot_fight_mode` / `managed_challenge` against `influx.pianohouseproject.org` `/api/v2/query`,
  UA `influxdb-client-js`, from Vercel's AWS egress — *all* of them our own traffic, zero real bots.
  Symptom: `/api/health` 503s and charts go blank while the Pi stays perfectly healthy.
  - **A WAF skip rule does NOT fix this on the free plan.** Plain Bot Fight Mode runs ahead of WAF
    custom rules and can't be exempted; that scoping needs Super Bot Fight Mode (paid). The zone-wide
    toggle in Security → Settings is the only lever. Don't burn time writing a skip rule.
  - Nothing else protects Influx via BFM — CF Access + the service token is the real gate, and Managed
    Rules / AI Crawl Control (which do catch real scanners on other hosts in the zone) are unaffected.
  - **It presents as a rate limit, not a hard block.** Vercel egresses from a rotating AWS IP pool and
    BFM scores each IP separately, so ~1 check in 20 slips through — long down-runs punctuated by a
    single success. Both agents on the 2026-08-21 incident initially misread this as a refilling
    rate-limit budget. Firewall-events export (Security → Analytics → Events) names the rule directly;
    read it before theorising.
- `/api/health` — observer endpoint (UptimeRobot + prompt-lab's daily health email): reads `HEALTH_CHECKS` in `web/lib/health.ts`, four checks — collector ≤300s, backup ≤30h, weather ≤5h, hvac_mode ≤75min. 503 on any failure.
- Deploy/auth setup: see `docs/web-deploy.md`

## Next Steps

**Start at `docs/roadmap.md`** — phased, dependency-ordered, each phase scoped to hand to a
subagent. The list below is near-term mechanics; the roadmap explains ordering and why.

- **Decided 2026-11-23 (item 2 deployed 2026-11-23; item 1 status below).** Mocks: https://claude.ai/artifact/YQj61hizkkU4AhJ7cg7TH5
  (A chips, B control panel, C trends with the car below zero; numbers from Nov 16–22 data).
  (1) **Power Explorer → option B**: a sidebar of category checkboxes with per-circuit boxes and kWh,
  presets (Everything / House (no car) / …), stacked chart rescaled to the selection (Total hidden
  while filtered), a headline of the selection's kWh / share / $. Build it in two steps: category level
  first, then circuits on top of the drill per-circuit fetch; store what is turned *off* in the URL. **Step 1 (category level) merged
  2026-11-23; step 2 (circuits) built on branch `explorer-circuits` (PR #33), not merged:
  chart stays bands only, no per-circuit lines (Nico, 2026-11-23).** Put the title **"Power Explorer"**
  prominently on the page (today the h1 reads "SPAN — power explorer"); Nico wants to recall the name.
  (2) **Emails → option C**: deployed to the Pi 2026-11-23. The weekly
  briefing's three charts stack the house above zero and the car below; headline + deltas
  house-only, car on its own line (hidden on a week with no charging).
  **Anomaly alerts (deployed 2026-11-23):** no alert unless
  |excess| x `ENERGY_RATE` >= $1.50, every category. HVAC = space (HVAC minus `hvac_mode` hot
  water) vs days within +-3F in the previous 60 (weekday fallback under 3) plus hot water vs the
  weekday baseline; summed signed, floor on the sum (`report_baseline.judge_hvac`). Backtest
  (`pi/tools/alert_backtest.py`) 09-24..11-22: 2 alerts, 10-26 and 11-19 (HVAC; old rule: 20 days).
  **Days averaging <=58F (deployed 2026-12-21):** the
  classifier labels space heating as hot water, so the alert judges total HVAC vs similar-temperature
  days (`judge_hvac_total`), and the emails and `/trends` show "Heat + hot water" as one number
  (`mode_kwh`, `web/lib/heatingWeather.ts`). Backtest 09-24..12-20: 0 alerts (was 5, all +6..11 kWh
  vs similar days; a cold day fires at about +12). The explorer's breakdown rows and events lane still
  show the raw labels.
  June: none; the 06-14 heat-pump fault was +6.3 kWh ($0.78), not unusual, so usage alerts miss it.
  Nico declined a separate fault rule (aux heat on a warm day) 2026-11-23; don't re-raise.
  Also merged 2026-11-23: the `/trends` car split and a one-retry-on-ECONNRESET in `web/lib/influx.ts`.

- **#26 — v1 REST API removed by SPAN on 2026-12-31. Collector CUT OVER to v2 MQTT 2026-11-05**
  (c98e7f4). Shadow-run compare (`pi/tools/compare_v2.sh`) was clean once its per-day energy check
  stopped false-failing on v1's ≤15-min batch lag at midnight (heat pump 11-02, 337 Wh shifted
  across the boundary). Verified at cutover: `/api/health` 200, `status.sh` green, 21 circuits per
  poll as before, heat pump counter stepped +368 Wh once at the switch (v1's held-back batch;
  matches the 5-min power integral, no double count). From 2026-11-06 the morning emails run on v2
  data. `collector.py`, the `pi/.env.tpl` line and the compose rollback note were
  deleted 2026-11-13. Remaining before 2026-12-31: (1) done 2026-11-23: `SPAN_ACCESS_TOKEN` removed from 1Password and the Pi's `.env`; (2) done 2026-11-13: the
  v1 laptop tools (`span_client.py`, `discover.py`, `run.sh`, `requirements.txt`) were retired, not
  ported; nothing in the repo speaks v1 any more. `pi/hvac_probe.py` was listed here by mistake: it
  reads Influx, not the panel, and needs nothing; (3) optional: surface
  `panel_lifecycle` as "panel restarted" in the anomaly email. Spike findings
  `docs/superpowers/notes/2026-10-27-span-v2-spike-findings.md`; plan
  `docs/superpowers/plans/2026-10-28-collector-v2.md`.
- **Trends view (`/trends`) — Part 1 (EV accuracy) SHIPPED 2026-10-27; Part 2 built 2026-11-13**
  (branch `trends-view`; email deep links now have URLs to target — see § web/). Spec `docs/superpowers/specs/2026-10-26-trends-view-design.md`, plan
  `docs/superpowers/plans/2026-10-26-trends-view.md` (Tasks 3–9 remain). Part 1 outcome: the
  "October EV split" and the 3,052 kWh anomaly email were one panel-restart counter rebase, fixed
  in the rollup tasks; `charge_event` now covers ~99% of charger energy (was ~44%). Unmonitored
  unaffected. Ground truth for the charger: `wall_connector_poller.py` (deployed 2026-10-29) reads the
  Gen 3 unit's `/api/1/lifetime` + `/vitals` into a `wall_connector` measurement; its absolute
  counter is unverified, so compare windows by differencing — reconciling it against
  `charge_event` is still to do. Open: a restart /
  firmware-change signal from the panel so the anomaly email says "panel restarted" instead of
  reporting usage (the v2 status endpoint has no uptime — fold into #26's spike).
- **Pi test suite:** all green, 339 pass (2026-11-13). The 5 `test_weekly_report.py` failures were
  a stub-order bug, fixed by the shared matplotlib stub in `pi/conftest.py` (f00cba8). Run with
  `cd pi && uv run --python 3.11 --with pytest --with httpx --with influxdb-client --with tzdata
  --with matplotlib pytest -q`.
- **#14 sub-project 2 — heat/cool/hot-water split — SHIPPED 2026-08-28.** Deployed to the Pi,
  `hvac_mode` backfilled to 2026-01-04 (67,608 intervals), merged to `main`, smoke-tested live.
  Spec/plan/findings under `docs/superpowers/` (the ≥95% bath-parity gate was waived at 83.3% —
  structural, see `notes/2026-08-26-hvac-phase0-findings.md`). Follow-ups now unblocked (pointers,
  not new scope): shower/laundry predicates as small additions to `attribution.py` (the shower
  population is measured, per the findings note); #3 cold-weather aux suppression; a recirc-pump
  analysis: the pump is run on demand (home-assistant's `switch.hot_water_pump` /
  `input_boolean.hot_water_cycle`, a 55-min burst cycle since 2026-09-23; it is not unplugged
  any more); its runs land in the `recirc` measurement from 2026-11-13 (earlier history: the
  10-day CSV in `~/src/.handoff/home-assistant-span.md`).
- **#17 part 2 — dryer (then washer) detection**, off `panel.feedthrough_power_w`. Part 1
  ("Unmonitored" breakdown row) shipped 2026-08-23 (commit d3bb6a0) and reconciles live at ~11%
  share; part 2 is the next Phase 2 item and *does* need the sign/`abs()` handling part 1 deliberately
  deferred (`feedthrough_power_w` swings negative). Detail: `docs/roadmap.md` Phase 2, issue #17.
- **#9 segment-router cleanup candidate** — `daily_report.py`'s `_run_segments` and friends,
  `query_total_kwh`, `_delta_arrow` are unreferenced by the shipped weekly report. Candidate for a
  future cleanup pass if nothing else picks them up first.
- **Events layer follow-ups** (from the 2026-09-05 final review, none blocking): mode-run `$` uses
  the flat `web/lib/rates.ts` rate while bath/charge rows use the Pi's TOU `cost_dollars` —
  `hvac_mode` already stores a per-interval `cost_dollars` that `queryHvacModeIntervals` could sum
  instead; `queryEvents` looks back only 24h for events overlapping the window start (fine for
  baths/charges, will truncate any future long-running `<kind>_event`); adjacent lane hit-targets
  (8px minimum) overlap at 7d+ so hover can pick a neighbour; no loading state distinct from
  "no events"; first paint shifts 44px when the lanes mount. UX de-clutter / drill-down pages: #25.
- **Heat-pump cooling alert (shipped 2026-09-10)** — `HVAC_COOL_ALERT=1` is set on the Pi for
  heating season; **set it to 0 next spring** or it emails every warm day. First real read is the
  2026-09-11 7am run (first day after the Stiebel comfort setpoint went 22.5→24°C). No thermostat
  ground truth exists: Honeywells aren't in HA and the Resideo developer application (2026-04-09,
  re-pinged 2026-09-10) is unanswered — if it lands, gate the classifier on `hvac_mode` from the
  API. Thread: `~/src/.handoff/home-assistant-span.md`.
- **Presence/occupancy signal from lights-circuit baseline deviation** — new idea, not yet built.
  `docs/superpowers/notes/2026-09-04-vacation-and-dhw-ground-truth.md` found the vacant-period baseline for "Lights /
  Downstairs" stable to ±2W night over night, and a real visitor broke it by 2–3x with bedroom
  circuits untouched — a much cleaner occupancy signal than anything HVAC- or grid-based (HVAC
  reacts to weather regardless of occupancy; grid blends EV/kitchen/everything together). Sketch:
  a rolling per-circuit, per-time-of-day baseline (trailing-N-day median at matching local time),
  flag sustained deviation as a presence event, surface either as its own event stream (like
  `bath_event`/`charge_event`) or a shaded band on the explorer chart. The Aug 31–Sep 2 vacant
  window in that note is a ready-made calibration case.
- **Dashboard access model** — decision pending (2026-08-13); candidate: signed-cookie unlock link in Next.js middleware. /api/health (observer endpoint, see prompt-lab uptime convention) must stay exempt.
- **EV monthly + annual cost rollup** in daily report (request #3 from 2026-05-23 batch — last unaddressed item). EV accounting is pinned to the exact `CHARGE_CIRCUIT` name shared with `charge_detector`, not the Car regex.
- **Power explorer chart E2E** (#13) — Playwright harness via a `MOCK_INFLUX` fixture mode. Plan in the issue.
- **`weather_poller.py` has no dead-service detection.** `normal_run`'s `past_days=2` self-heals a
  single missed poll, but an outage longer than ~2 days leaves a permanent hole only a manual
  `--backfill` re-run repairs. Unlike the collector, it writes no health point and isn't in
  `pi/grafana/provisioning`'s `pi-health.json`. No fix designed yet. The same blind spot exists for
  `hvac_classifier.py` (#14 sub-project 2): its nightly 02:00 Pacific sweep re-backfills the last 2
  completed days, so an outage under ~2 days self-heals, but a longer one still needs a manual
  `--backfill`, and it likewise writes no health point and isn't in `pi-health.json`. Both are now
  in `/api/health` (2026-09-05) so a dead container pages via UptimeRobot; the remaining gap is that
  an outage longer than the self-heal window still needs a manual `--backfill`. Because the
  classifier depends on `weather_poller.py`'s output (no weather data degrades intervals to
  `ambiguous`), an unfixed weather outage silently degrades the HVAC split too, even after
  `hvac_classifier` deploys.
- **Dashboard UX backlog** — open: polling cadence (#5), 1m smoothing (#7), custom PWA icon,
  zoom-in-loads-detail (#12 follow-up, low priority), in-email settings link (#8, needs persistent
  store + report-loop rework).
- **HVAC cooling watch** — cooling fault found 2026-06-14 (aux resistance firing + compressor short-cycling on a hot day); turning off the HRV apparently fixed it. Confirm with a 3–6h `pi/hvac_probe.py` run during active cooling. Cold-weather suppression at #3.

## SPAN API

**The collector uses v2 (since 2026-11-05):** `POST /api/v2/auth/register` (door-switch proximity or
the app's passphrase) → `accessToken` + `ebusBrokerPassword`; readings come from the panel's own MQTT
broker (8883, username = serial, Homie topics per circuit), LAN-only. `GET /api/v2/status` is
unauthenticated (what `status.sh` probes); `GET /api/v2/certificate/ca` serves the broker's CA.
Circuit loads are *negative* `power_w` in both APIs; consumers take `abs()`.

v1 (`http://192.168.4.72/api/v1`) is **removed by SPAN on 2026-12-31**; nothing in this repo uses it
since 2026-11-13.

## Credentials

The Pi's `pi/.env` (git-ignored) is generated, never hand-edited: `pi/.env.tpl` lists every key, with
secrets as 1Password references (vault `dev-secrets`; items `phrpi-span-env`, `span-panel-v2-client`,
`phrpi-cloudflared-tunnel-token`, `SPAN-resend-API-key`). To change a value, update 1Password (or a
plain line in the template), then run `pi/render_env.sh` from the laptop. It renders, shows key names
that would be dropped/added and same/DIFFERS per key, asks before swapping, keeps `.env.bak`, and
restarts nothing.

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
