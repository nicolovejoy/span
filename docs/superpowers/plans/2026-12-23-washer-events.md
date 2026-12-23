# Heated-Wash Events Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Heated washes are stored as `wash_event` points and appear on the explorer's events lane and list, as dryer runs do.

**Architecture:** A new pure function in `pi/laundry.py` joins the heat phases that `find_heated_washes()` already finds into one event per wash and prices the heating above idle. `pi/laundry_detector.py` writes those events in its existing loop and backfill. The web app learns a fourth event kind, `wash`.

**Tech Stack:** Python 3.11 (`influxdb-client`, `unittest` under pytest), InfluxDB Flux, Next.js 16 / TypeScript, vitest.

**Spec:** There is no separate spec. The "Background" section below is the binding statement of what was measured and decided (Nico approved the approach on 2026-12-23).

## Background (measured 2026-12-23, read-only replay over 2026-01-04 to 2026-12-23)

1. `find_heated_washes()` gave 48 detections. All are wash-shaped: 15 to 40 min, median 876 to 1,175 W, starting 07:00 to 18:59 Pacific. Nothing else on the sub-panel is mistaken for a wash.
2. One wash is commonly two 15-min heat phases about 25 min apart (14 pairs or triples). The 48 detections are about 34 washes. One event per detection would double-count.
3. 19 in-band stretches last only 10 min, under the 15-min floor. Some are whole heated washes that are missed. They stay missed: thresholds are frozen.
4. Only heated washes are detectable at all. A cold wash is jitter on the feed.

## Global Constraints

- `find_heated_washes()` in `pi/laundry.py` keeps its signature and returns identical results. Do not edit it or its tests.
- `WASH_MIN_W = 800`, `WASH_MAX_W = 1300`, `WASH_MIN_MINUTES = 15`, `WASH_BUCKET_MIN = 5` do not change.
- Do not edit `pi/bath_detector.py`, `pi/attribution.py` or `pi/daily_report.py`. The weekly email does not mention washes.
- No new Pi service and no new `COPY` line in `pi/Dockerfile`.
- Reader-facing label is exactly `Heated wash`, never `Wash`.
- Times are stored in UTC. The event's point time is its start, and that start is its key.
- Pi tests: `cd pi && uv run --python 3.11 --with pytest --with httpx --with influxdb-client --with tzdata --with matplotlib pytest -q`
- Web tests: `cd web && npm test`
- Commit messages end with the line `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.

## Review Focus

1. A wash whose second heat phase has not happened yet: no event may be written until no later phase can join it, or its duration and energy would change after it is stored. Pinned in Task 1 (settle tests) and Task 2 (unfinished wash).
2. A wash and a dryer run with the same start second: the exists-check must look at its own measurement only. Pinned in Task 2.
3. A dryer or other large load on both sides of a wash, so no idle bucket exists: the event is still returned, with idle taken as 0. Pinned in Task 1.
4. A wash that straddles a backfill chunk boundary: counted and written once. Pinned in Task 2.
5. The lane text for a wash: it must read `Heated wash`, not the raw kind `wash`. Pinned in Task 3.

---

### Task 1: Pure `find_wash_events` in `pi/laundry.py`

**Files:**
- Modify: `pi/laundry.py` (add constants after `WASH_BUCKET_MIN`, add the function after `find_heated_washes`)
- Test: `pi/test_laundry.py` (new class `WashEventTest` after `HeatedWashTest`; reuse the existing `levels()` helper and `T0`)

**Interfaces:**
- Consumes: `find_heated_washes(levels) -> list[{"start", "end"}]`, unchanged.
- Produces: `find_wash_events(levels: list[dict]) -> list[dict]`, where `levels` is `{"start": datetime, "power": float}` per 5-min bucket in time order. Each event: `{"start": datetime, "end": datetime, "duration_min": float, "mean_power_w": float, "max_power_w": float, "energy_kwh": float, "heat_phases": int}`.
- Produces constants: `WASH_JOIN_GAP_MIN = 45`, `WASH_BASELINE_MIN = 30`, `WASH_SETTLE_MIN = 60`.

Rules the function implements:

1. **Join:** consecutive phases from `find_heated_washes` belong to one event when the next phase starts at most `WASH_JOIN_GAP_MIN` minutes after the previous one ends. `start` is the first phase's start, `end` the last phase's end, `heat_phases` the count, `duration_min` is `end - start` in minutes rounded to 1 place.
2. **Settle:** an event is returned only if `start - 60 min >= levels[0]["start"]` and `end + 60 min <= levels[-1]["start"] + 5 min`. Otherwise it is left for a pass that sees it whole. (60 = join gap + minimum phase length, so no clipped or future phase can still join.)
3. **Idle:** the median of the buckets with `power < WASH_MIN_W` in `[start - 30 min, start)`, and likewise in `[end, end + 30 min)`. Idle is the lower of the two medians; if only one side has such buckets, that side; if neither, `0.0`. (The washer's motor runs after the heat, so the after side reads high.)
4. **Energy:** over the buckets inside the phases only (not the gaps between them), `net = max(0, power - idle)`. `energy_kwh = sum(net) * 5 / 60 / 1000` rounded to 3 places; `mean_power_w` and `max_power_w` are the mean and max of `net`, rounded to 1 place.

- [ ] **Step 1: Write the failing tests**

```python
IDLE12 = [150] * 12     # 60 min of idle, the settle margin


def wash_events(*powers):
    return laundry.find_wash_events(levels(*powers))


class WashEventTest(unittest.TestCase):
    def test_two_heat_phases_are_one_wash(self):
        found = wash_events(*IDLE12, 1000, 1000, 1000, *[150] * 5, 1100, 1100, 1100, *IDLE12)
        self.assertEqual(found, [{
            "start": T0 + timedelta(minutes=60), "end": T0 + timedelta(minutes=115),
            "duration_min": 55.0, "mean_power_w": 900.0, "max_power_w": 950.0,
            "energy_kwh": 0.45, "heat_phases": 2,
        }])

    def test_a_45_min_gap_joins_and_a_50_min_gap_does_not(self):
        phase = [1000] * 3
        self.assertEqual(len(wash_events(*IDLE12, *phase, *[150] * 9, *phase, *IDLE12)), 1)
        self.assertEqual(len(wash_events(*IDLE12, *phase, *[150] * 10, *phase, *IDLE12)), 2)

    def test_single_phase(self):
        (e,) = wash_events(*IDLE12, 950, 950, 950, *IDLE12)
        self.assertEqual((e["heat_phases"], e["duration_min"], e["energy_kwh"]), (1, 15.0, 0.2))

    def test_not_returned_until_60_min_of_levels_follow_it(self):
        self.assertEqual(wash_events(*IDLE12, 1000, 1000, 1000, *[150] * 11), [])
        self.assertEqual(len(wash_events(*IDLE12, 1000, 1000, 1000, *[150] * 12)), 1)

    def test_not_returned_without_60_min_of_levels_before_it(self):
        self.assertEqual(wash_events(*[150] * 11, 1000, 1000, 1000, *IDLE12), [])

    def test_idle_is_the_lower_side(self):
        (e,) = wash_events(*IDLE12, 1000, 1000, 1000, *[400] * 12)
        self.assertEqual(e["mean_power_w"], 850.0)

    def test_no_idle_bucket_on_either_side_means_idle_zero(self):
        (e,) = wash_events(*[5000] * 12, 1000, 1000, 1000, *[5000] * 12)
        self.assertEqual((e["mean_power_w"], e["energy_kwh"]), (1000.0, 0.25))

    def test_no_data(self):
        self.assertEqual(laundry.find_wash_events([]), [])
```

- [ ] **Step 2: Run them and see them fail**

Run: `cd pi && uv run --python 3.11 --with pytest --with httpx --with influxdb-client --with tzdata --with matplotlib pytest -q test_laundry.py`
Expected: FAIL, `module 'laundry' has no attribute 'find_wash_events'`

- [ ] **Step 3: Implement the constants and `find_wash_events(levels: list[dict]) -> list[dict]`** per the four rules above. Update the module docstring's wash paragraph in one sentence to say that phases join into wash events.

- [ ] **Step 4: Run the whole Pi suite**

Run the Pi test command from Global Constraints. Expected: all pass, 8 more than before, and `HeatedWashTest` untouched and green.

- [ ] **Step 5: Commit**

```bash
git add pi/laundry.py pi/test_laundry.py
git commit -m "feat: join heated-wash phases into wash events"
```

---

### Task 2: `laundry_detector.py` writes `wash_event`

**Files:**
- Modify: `pi/laundry_detector.py`
- Test: `pi/test_laundry_detector.py`

**Interfaces:**
- Consumes: `laundry.find_wash_events(levels)` and `laundry.WASH_BUCKET_MIN` from Task 1.
- Produces: measurement `wash_event`, point time = event start, fields `duration_min`, `mean_power_w`, `max_power_w`, `energy_kwh`, `cost_dollars` (floats) and `heat_phases` (int). Task 3 reads the first five.

Changes:

1. `query_sub_panel_levels(query_api, start: str, stop: str = "now()") -> list[dict]`: returns `{"start", "power"}` 5-min medians of `|panel.feedthrough_power_w|`. Same Flux pipeline as `bath_detector.query_sub_panel_levels` (the `math.abs` map, then `aggregateWindow(every: 5m, fn: median, createEmpty: false, timeSrc: "_start")`), but taking Flux time strings like `query_sub_panel_power` does. The duplication is deliberate: `bath_detector.py` must not be touched or imported.
2. `find_washes(query_api, start: str, stop: str = "now()") -> list[dict]`: `find_wash_events` over those levels, each with `cost_dollars = round(cost_for_kwh(energy_kwh, start), 2)`.
3. `event_already_exists(query_api, event_start, measurement: str = "dryer_event") -> bool`: the measurement in the Flux filter comes from the parameter.
4. `write_wash_event(write_api, event: dict)`: writes the fields listed under Produces.
5. `normal_run`: after the dryer block, do the same for `find_washes(query_api, f"-{LOOKBACK_MINUTES}m")`, logging `Wrote wash_event: HH:MM-HH:MM (Nmin, N phases, N.NNkWh, $N.NN)`. The early `return` when no dryer run is found must not skip the wash pass.
6. `backtest`: in each chunk also run `find_washes` over the same widened range, apply the same `t <= start < t_next` ownership rule, print each wash on a line starting `  wash `, write under `--backfill` with the wash exists-check, and print `Total washes detected: N` (and `Washes written: N` when writing) after the dryer totals.

- [ ] **Step 1: Extend `FakeInflux` and write the failing tests**

`FakeInflux` changes: key stored events by `(measurement name, time)`, answer an exists-query by the measurement named in its Flux, and answer a query containing `aggregateWindow` with the 5-min medians of its samples (bucket start as the time, epoch-aligned, absolute values). Existing dryer tests must pass unchanged in meaning.

New tests, each built from `segments` of `(minutes, watts)` ending at `now`. Pick a `now` on a 5-minute boundary so the phases fill whole buckets and the energy is exact:

```python
WASH = [(90, 150), (15, 1000), (25, 150), (15, 1100), (90, 150)]

def test_a_finished_wash_is_written_once(self):
    # one wash_event at the first phase's start with duration_min 55.0, heat_phases 2,
    # energy_kwh 0.45, cost_dollars round(0.45 * rate, 2); a second normal_run writes nothing

def test_a_wash_whose_last_phase_ended_30_min_ago_is_not_written(self):
    # segments [(90, 150), (15, 1000), (30, 150)] -> no wash_event

def test_a_wash_is_written_when_no_dryer_ran(self):
    # WASH alone -> wash_event written, no dryer_event

def test_dryer_and_wash_with_the_same_start_are_both_written(self):
    # pre-store a dryer_event at the wash's start time; normal_run still writes the wash_event

def test_backfill_writes_a_wash_on_a_chunk_boundary_once(self):
    # backtest(client, days=14, write=True) with the wash straddling the 7-day chunk edge
    # -> exactly one wash_event
```

Write the bodies in the style of the existing dryer tests in this file (same clock patching, same assertions on `fake.events`).

- [ ] **Step 2: Run and see them fail**

Run: `cd pi && uv run --python 3.11 --with pytest --with httpx --with influxdb-client --with tzdata --with matplotlib pytest -q test_laundry_detector.py`
Expected: the five new tests FAIL; the existing ones pass.

- [ ] **Step 3: Implement changes 1 to 6.** Update the module docstring to `Detect dryer runs and heated washes from the sub-panel feed`.

- [ ] **Step 4: Run the whole Pi suite.** Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add pi/laundry_detector.py pi/test_laundry_detector.py
git commit -m "feat: laundry detector writes wash_event"
```

---

### Task 3: Explorer shows heated washes, and the docs say so

**Files:**
- Modify: `web/lib/eventRuns.ts` (`EventKind`, `MODE_LABEL`, and wherever `buildListRows` handles `dryer`)
- Modify: `web/lib/eventLanes.ts` (`EVENT_COLOR`)
- Modify: `web/lib/influx.ts` (`queryEvents`, about line 623)
- Modify: `web/components/EventList.tsx` (`Swatch`), `web/components/EventLanes.tsx` (lane text, about line 128; comment on row 2)
- Modify: `web/lib/explorerCopy.ts` (`eventsTitle`)
- Modify: `web/app/api/events/route.ts` (comment only)
- Modify: `CLAUDE.md`, `docs/history.md`
- Test: `web/lib/eventRuns.test.ts`, `web/lib/eventLanes.test.ts`, `web/lib/influx.retry.test.ts`, `web/lib/explorerCopy.test.ts`

**Interfaces:**
- Consumes: measurement `wash_event` with `duration_min`, `mean_power_w`, `max_power_w`, `energy_kwh`, `cost_dollars` from Task 2.
- Produces: `EventKind = "bath" | "charge" | "dryer" | "wash"`.

Decisions:

1. `MODE_LABEL.wash = "Heated wash"`.
2. `EVENT_COLOR.wash = "#84cc16"` (lime; first planned as violet, which is the Appliances band).
3. `queryEvents` adds `or r._measurement == "wash_event"` to its filter and maps that measurement to kind `"wash"`, reading `mean_power_w` / `max_power_w` as dryer does.
4. A wash is treated exactly like a dryer run everywhere a kind is switched on: filled swatch in `EventList`, the same list-row detail (`"0.9 kW peak"` for `maxW: 900`), the same tooltip.
5. Lane text: a wash block shows `MODE_LABEL.wash`. Other kinds keep what they show today.
6. `eventsTitle` becomes `"Heat-pump mode strip + bath/EV/dryer/heated-wash events under the chart"`.

- [ ] **Step 1: Write the failing tests**

```ts
// eventRuns.test.ts
const wash: EventItem = { kind: "wash", fromMs: T0 + 8 * 3600_000, toMs: T0 + 8 * 3600_000 + 55 * 60_000, kwh: 0.45, costDollars: 0.06, meanW: 900, maxW: 900 };

it("lists a heated wash like a dryer run, under its own label", () => {
  const { rows } = buildListRows({ ...payload, events: [wash] }, cost);
  expect(rows.at(-1)).toMatchObject({ kind: "wash", kwh: 0.45, costDollars: 0.06, detail: "0.9 kW peak" });
  expect(MODE_LABEL.wash).toBe("Heated wash");
});

// eventLanes.test.ts
it("gives a heated wash its own colour", () => {
  expect(EVENT_COLOR.wash).toBe("#8b5cf6");
  expect(new Set(Object.values(EVENT_COLOR)).size).toBe(4);
});

// influx.retry.test.ts: add row("wash_event", { max_power_w: 950 }) to the existing
// "reads bath, charge and dryer events" test, expect a fourth entry ["wash", 950],
// and expect some flux to include '"wash_event"'. Rename the test to include washes.

// explorerCopy.test.ts
it("names heated washes in the events title", () => {
  expect(COPY.eventsTitle).toContain("heated-wash");
});
```

Use the copy object's real export name in `explorerCopy.test.ts` (read the file's existing imports).

- [ ] **Step 2: Run and see them fail**

Run: `cd web && npm test`
Expected: the new assertions FAIL (TypeScript rejects `kind: "wash"`).

- [ ] **Step 3: Implement decisions 1 to 6.** Update the two comments that list the event kinds.

- [ ] **Step 4: Run web tests and the type check**

Run: `cd web && npm test && npx tsc --noEmit`
Expected: all pass, no type errors.

- [ ] **Step 5: Update the docs**

`CLAUDE.md`:
1. Delete the Next Steps item that starts `**Washer runs as their own event**`.
2. In the `laundry_detector.py` bullet, replace the last sentence (`` `laundry.py` also recognises a heated wash. ``) with: `` Heated washes go to `wash_event`: heat phases 45 min or less apart are one wash (`find_wash_events`), and the energy is the heating above idle only. A cold wash is invisible, and a heated one whose phases stay under 15 min is missed. ``
3. In the web section's Events layer bullet, nothing changes.

`docs/history.md`: add an entry at the top of `## Build log` headed `### Heated-wash events (2026-12-23)` holding the four Background points from this plan and one line: thresholds were left as they are because the bath detector depends on them.

- [ ] **Step 6: Commit**

```bash
git add web CLAUDE.md docs/history.md
git commit -m "feat: heated washes on the explorer events lane"
```

---

## After merge (done by the session, not by a task)

1. Vercel deploys the web change on its own. Until the Pi has written events, the lane simply shows none.
2. On the Pi: confirm `/home/nico/SPAN` is on `main` at the merge commit, then in `pi/` run `docker compose build laundry-detector`. Do not restart the service yet.
3. Dry run on the new image first: `docker compose run --rm --no-deps laundry-detector python laundry_detector.py --backtest --days 355`. Expect about 34 washes and no change to the dryer count.
4. If the count is in that range, `docker compose up -d --no-deps laundry-detector`, then the same command with `--backfill` in place of `--backtest`. It is safe to repeat: both kinds are skipped when already stored.
5. Smoke test: open https://span.pianohouseproject.org/?range=7d and look at Monday 21 December 2026. Pass: two lime-green blocks on the Events lane, about 11:40 and 14:05, labelled or listed as "Heated wash". Fail: no lime-green blocks, or a block labelled "wash".
