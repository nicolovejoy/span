# History

Settled narrative moved out of `CLAUDE.md`: how things came to be, incident timelines, rejected alternatives. Newest first. Text is verbatim from the brief on the date it moved, so statements like "not merged" describe that day.

## Build log

### /trends: the 2026-11-13 Unclassified HVAC, recirc and Control-circuit investigation (moved 2026-12-21)

**Investigated 2026-11-13:** the old "counter > hvac_mode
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
  not to pursue it or contact the contractor; don't re-raise unless it changes. 

### daily_report.py: email overhaul, weekly accuracy pass, car split (moved 2026-12-21)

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

### #26 collector v2 cutover, and the Trends view build (moved 2026-12-21)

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

### Pi test suite (moved 2026-12-21)

- **Pi test suite:** all green, 339 pass (2026-11-13). The 5 `test_weekly_report.py` failures were
  a stub-order bug, fixed by the shared matplotlib stub in `pi/conftest.py` (f00cba8). Run with
  `cd pi && uv run --python 3.11 --with pytest --with httpx --with influxdb-client --with tzdata
  --with matplotlib pytest -q`.

### #14 sub-project 2, heat/cool/hot-water split (moved 2026-12-21)

- **#14 sub-project 2 — heat/cool/hot-water split — SHIPPED 2026-08-28.** Deployed to the Pi,
  `hvac_mode` backfilled to 2026-01-04 (67,608 intervals), merged to `main`, smoke-tested live.
  Spec/plan/findings under `docs/superpowers/` (the ≥95% bath-parity gate was waived at 83.3% —
  structural, see `notes/2026-08-26-hvac-phase0-findings.md`). Follow-ups now unblocked (pointers,
  not new scope): shower/laundry predicates as small additions to `attribution.py` (the shower
  population is measured, per the findings note); #3 cold-weather aux suppression; a recirc-pump
  analysis: the pump is run on demand (home-assistant's `switch.hot_water_pump` /
  `input_boolean.hot_water_cycle`, a 55-min burst cycle 2026-09-23 → 2026-11-29, since then 90 min by default and longer on heating
  days, started on every arrival home, so far more pump time per day: never compare recirc across
  2026-11-29 without allowing for it; it is not unplugged
  any more); its runs land in the `recirc` measurement from 2026-11-13 (earlier history: the
  10-day CSV in `~/src/.handoff/home-assistant-span.md`).

### #17 part 2, dryer then washer detection (moved 2026-12-21)

- **#17 part 2 — dryer (then washer) detection**, off `panel.feedthrough_power_w`. Part 1
  ("Unmonitored" breakdown row) shipped 2026-08-23 (commit d3bb6a0) and reconciles live at ~11%
  share; part 2 is the next Phase 2 item and *does* need the sign/`abs()` handling part 1 deliberately
  deferred (`feedthrough_power_w` swings negative). Detail: `docs/roadmap.md` Phase 2, issue #17.

### weather_poller / hvac_classifier dead-service detection (moved 2026-12-21)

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

