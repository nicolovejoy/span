# Bath cold-weather rule Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop cold-weather space heating from being stored as baths, by requiring a run's peak 5-minute power to be high enough for the outdoor temperature.

**Architecture:** A pure predicate in `pi/attribution.py` compares a run's peak 5-minute mean with a straight line in outdoor temperature. `pi/bath_detector.py` reads the temperature from the `weather` measurement and applies the predicate in `run_detection`, after the washer check. The offline replay serves temperature from its export and reports the rejections.

**Tech Stack:** Python 3.11, influxdb-client, pytest. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-22-bath-cold-rule-design.md`

## Global Constraints

- Branch `bath-cold-rule`. Work from `pi/`.
- Test command (one line): `uv run --python 3.11 --with pytest --with httpx --with influxdb-client --with tzdata --with matplotlib pytest -q`
- Rule, verbatim from the spec: expected peak (W) = `6600 - 53 x T`, `T` in F capped at 60; a bath only if `peak >= expected - 900`.
- `peak` = largest `hp_mean_w` among the run's 5-minute intervals, the whole run, not the core.
- `T` = latest `weather.temp_f` at or before the run's start, no older than 3 hours. None found: skip the rule, keep the bath, log it.
- No new field is written to `bath_event`. Stored points are never updated or deleted.
- Nothing about who was home or away goes in code, comments, tests, docs or commit messages (public repo).
- `pi/Dockerfile` already copies every file touched; no new file under `pi/` outside `tools/`.
- Do not run anything against the Pi or the real InfluxDB.

## Review Focus

1. Weather poller down (no `temp_f` in the last 3 h): the run is still stored as a bath, with a log line. Test in Task 2.
2. `temp_f` exists but only from after the run's start (poller caught up late): it is not used. Test in Task 2.
3. A warm day (T above 60): the floor stays at 2,520 W, it does not keep falling. Test in Task 1.
4. A run rejected as heating stays in the 6 h lookback for about 30 passes: it is never written on a later pass, and the log line is not an error. Test in Task 2.
5. Peak exactly on the floor is a bath (`>=`). Test in Task 1.

---

### Task 1: The pure rule

**Files:**
- Modify: `pi/attribution.py`
- Test: `pi/test_attribution.py`

**Interfaces:**
- Produces:
  - `attribution.HOT_WATER_PEAK_AT_0F_W = 6600.0`, `HOT_WATER_PEAK_SLOPE_W_PER_F = 53.0`, `HOT_WATER_PEAK_TEMP_CAP_F = 60.0`, `HEATING_MARGIN_W = 900.0`
  - `attribution.bath_peak_floor_w(temp_f: float) -> float`
  - `attribution.is_space_heating(peak_w: float, temp_f: float | None) -> bool` (False when `temp_f` is None)
  - every dict from `bath_events` gains `"hp_peak_5min_w": float`, the max `hp_mean_w` over the whole run, rounded to 1 decimal

- [ ] **Step 1: Write the failing tests** in `pi/test_attribution.py`, using its `iv` / `series` / `framed` helpers:

```python
def test_floor_follows_the_line_and_is_flat_above_60f():
    assert attribution.bath_peak_floor_w(38.0) == 6600 - 53 * 38 - 900     # 3686
    assert attribution.bath_peak_floor_w(60.0) == 2520
    assert attribution.bath_peak_floor_w(85.0) == 2520

def test_peak_on_the_floor_is_a_bath_and_one_watt_under_is_heating():
    assert not attribution.is_space_heating(3686.0, 38.0)
    assert attribution.is_space_heating(3685.0, 38.0)

def test_no_temperature_is_never_heating():
    assert not attribution.is_space_heating(100.0, None)

def test_known_2026_runs_fall_on_the_right_side():
    # (peak 5-min W, outdoor F) from the notes, section 10
    assert attribution.is_space_heating(3257.0, 38.5)      # 12-16 02:45
    assert attribution.is_space_heating(2575.0, 38.8)      # 12-19 11:50
    assert attribution.is_space_heating(3438.0, 39.4)      # 12-19 13:35
    assert not attribution.is_space_heating(4455.0, 32.8)  # 12-20 17:50
    assert not attribution.is_space_heating(4432.0, 41.2)  # 12-12 21:15
    assert not attribution.is_space_heating(3868.0, 38.0)  # 01-25 12:05, nearest kept

def test_bath_event_carries_the_peak_5min_mean_of_the_whole_run():
    # a 30-min hot_water run whose third interval averages 4100 W, the rest 3200 W
    # -> the one event has hp_peak_5min_w == 4100.0
```

- [ ] **Step 2: Run them, expect failures** (`AttributeError: bath_peak_floor_w`, `KeyError: hp_peak_5min_w`).
- [ ] **Step 3: Implement** the constants, the two functions and the new key. Comment on the constants: fitted on 2026 evening runs, source `docs/superpowers/notes/2026-12-21-bath-detector-accuracy.md` section 10.
- [ ] **Step 4: Run the whole suite, expect all pass.** `write_bath_event` names its fields, so the extra key is not written; confirm no existing test compares whole event dicts and breaks.
- [ ] **Step 5: Commit** `feat: bath rule for peak power against outdoor temperature`.

### Task 2: Apply it in the detector

**Files:**
- Modify: `pi/bath_detector.py`
- Test: `pi/test_bath_detector.py`

**Interfaces:**
- Consumes: `attribution.is_space_heating`, event key `hp_peak_5min_w` (Task 1).
- Produces:
  - `bath_detector.TEMP_MAX_AGE_MINUTES = 180`
  - `bath_detector.query_outdoor_temp(query_api, at: datetime) -> float | None`: the last `weather` / `temp_f` value in `[at - 180 min, at]` (inclusive of `at`; Flux `stop` is exclusive, so stop one second after), or None.
  - `bath_detector.is_heating_run(query_api, event: dict) -> bool`: reads the temperature at `event["start"]`; when it is None, logs at INFO `No outdoor temperature for <local start>, cold-weather rule skipped` and returns False; otherwise returns `attribution.is_space_heating(event["hp_peak_5min_w"], temp)`.
  - `run_detection` calls `is_heating_run` only for runs that passed the washer check; a hit logs at INFO `Not a bath, heating: <local start>-<end>, peak <W> W at <T>F` and drops the run.

- [ ] **Step 1: Extend `FakeInflux`** to hold weather points and answer the new query the way it answers the sub-panel one. With no weather points it returns none, so every existing test keeps its meaning (rule skipped).
- [ ] **Step 2: Write the failing tests**, a new `ColdRuleTest` class using `intervals` / `framed` / `run_at`:

```python
# hp_mean 3200 W run, 30 min, temperature 38F one hour before the start
def test_low_peak_run_on_a_cold_day_is_not_written(self): ...      # written == []
def test_same_run_on_a_warm_day_is_written(self): ...              # temp 62F -> 1 event
def test_high_peak_run_on_a_cold_day_is_written(self): ...         # hp_mean 4300 at 38F -> 1 event
def test_no_weather_keeps_the_bath_and_logs_it(self): ...          # 1 event; assertLogs has "rule skipped"
def test_temperature_older_than_3_hours_is_ignored(self): ...      # point at start - 181 min -> 1 event
def test_temperature_after_the_run_start_is_ignored(self): ...     # only point at start + 5 min, 38F -> 1 event
def test_latest_of_several_readings_is_used(self): ...             # 62F at -120 min, 38F at -30 min -> []
def test_rejected_run_is_not_written_on_later_passes(self): ...    # run_at for 5 passes 10 min apart -> []
def test_backtest_applies_the_rule(self): ...                      # bd.backtest prints no event line for it
def test_washer_rejection_does_not_read_the_temperature(self): ... # query_outdoor_temp patched, not called
```

- [ ] **Step 3: Run them, expect failures.**
- [ ] **Step 4: Implement** `query_outdoor_temp`, `is_heating_run` and the call in `run_detection`. Update the `backtest` docstring: with this rule it no longer re-adds the 12-16 and 12-19 runs, but it still only adds and never removes.
- [ ] **Step 5: Run the whole suite, expect all pass.**
- [ ] **Step 6: Commit** `feat: reject cold-weather heating runs as baths`.

### Task 3: Replay, then docs

**Files:**
- Modify: `pi/tools/bath_replay.py`, `pi/test_bath_replay.py`
- Modify: `docs/superpowers/notes/2026-12-21-bath-detector-accuracy.md`, `CLAUDE.md`

**Interfaces:**
- Consumes: `bd.query_outdoor_temp`, `bd.is_heating_run` (Task 2).
- Produces:
  - `br.load(export)` returns `(timeline, levels, baths, temps)`; `temps` is `[{"time": datetime, "temp_f": float}]` from `other.jsonl` rows `["wx", time, "temp_f", value]`, in time order.
  - `br.Memory(timeline, levels, temps)` with `query_outdoor_temp(_api, at)`: same contract as the real one, and never a reading later than `self.now`.
  - `br.Replay` becomes `found rejected heating passes`; `heating` lists runs `bd.is_heating_run` rejected, once each, in time order.
  - `main` prints a `heating rejections` count line and a `Heating rejections` section.

- [ ] **Step 1: Write the failing tests** in `pi/test_bath_replay.py`:

```python
def test_temperature_is_the_latest_at_or_before_and_within_3_hours(): ...
def test_temperature_from_the_future_is_hidden(): ...        # reading after memory.now -> None
def test_replay_reports_a_heating_rejection_once(): ...      # low-peak run at 38F: found == [], len(heating) == 1
def test_replay_without_temperatures_keeps_the_bath(): ...   # temps == [] -> found has it, heating == []
```

- [ ] **Step 2: Run them, expect failures. Implement. Run the whole suite, expect all pass.**
- [ ] **Step 3: Run the real replay** (one line, from `pi/`): `uv run --python 3.11 --with influxdb-client --with tzdata python tools/bath_replay.py`

  Expected: `baths found 188`, `heating rejections 11`, `washer rejections 2`, `starting 00:00-06:00 0 found`, and all five known cases `PASS`. The 11 must be exactly: 01-20 06:55, 01-21 07:05, 01-23 17:50, 01-24 00:40, 02-20 01:10, 11-21 02:20, 12-06 03:10, 12-12 20:20, 12-16 02:45, 12-19 11:50, 12-19 13:35. **If any number or run differs, stop and report it; do not adjust constants.**
- [ ] **Step 4: Docs.** Add a section 11 to the notes with the replay output counts (measured) and the two pre-deploy checks from the spec. In `CLAUDE.md`, rewrite the `bath_detector.py` bullet: the 12-21 changes are deployed; the cold-weather rule is built on branch `bath-cold-rule`, not deployed; drop "Cold-weather heating still passes as baths"; keep "Don't run `--backfill`"; point at the spec.
- [ ] **Step 5: Commit** `feat: replay reports heating rejections` and `docs: cold-weather bath rule results`.
