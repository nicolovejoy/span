# Bath detector accuracy, steps 1-4

**Spec:** `docs/superpowers/notes/2026-12-21-bath-detector-accuracy.md` sections 7 and 8 (steps 1-4 of
section 7). Steps 5 (cold-weather rule) and 6 (deploy) are out of scope.

## Global Constraints

- Tests first (watch them fail). Suite, from `pi/`: `uv run --python 3.11 --with pytest --with httpx --with influxdb-client --with tzdata --with matplotlib pytest -q`.
- No deploy, no ssh to the Pi, no write to any real InfluxDB, no read of any `.env` file.
- Pure logic in `pi/attribution.py` / `pi/laundry.py` (no I/O); Influx I/O in `pi/bath_detector.py`.
- The bath thresholds do not change: core >= 25 min, >= 2400 W mean, >= 1.5 kWh. No cold-weather, time-of-day, peak-power or maximum-duration rule.
- The `bath_event` point keeps its fields, has no tags, and its timestamp is the exact run start.
- Store UTC; display days and times in `America/Los_Angeles`.
- `pi/Dockerfile` copies modules one by one: a new runtime module needs a COPY line. None is planned.
- Commit messages end with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`. Do not push.

## Task 1: Judge whole, settled runs

Files: `pi/attribution.py`, `pi/bath_detector.py`, `pi/test_attribution.py`, `pi/test_bath_detector.py`.

`attribution.bath_events(intervals)` keeps its signature and event dict, and now returns only runs that are:

- **Whole at the start:** the run's first interval is not the first interval of `intervals`. Such a run may
  have lost its real start to the lookback, and its apparent start moves on every pass.
- **Finished and settled:** the last interval of `intervals` ends at least `SETTLE_MINUTES = 20` after the
  run's end (interval end = start + `INTERVAL_MINUTES`). This uses the timeline's own clock, not the wall
  clock, so a stalled classifier delays judgement instead of passing provisional labels. 20 min is two
  classifier passes (`hvac_classifier.py --loop` runs every 10 min); the newest labels change on the next
  pass (spec 8.3). A run still going at the end is excluded by the same test.

A run bounded by a timeline gap still counts (a gap breaks a run, as today), if intervals exist on the far
side of the gap.

`bath_detector.py`:

- `LOOKBACK_MINUTES = 360`, with a comment saying why: runs reach 105 min in 2026 data, classifier cap 120, and a
  run needs an interval before it and 20 min after it inside the window.
- `normal_run(client, now=None)`: `now` defaults to the current UTC time; query an explicit RFC3339 start and
  stop derived from it, so a replay can drive it.
- Replace `event_already_exists(query_api, event_start)` (+-2 h) with `event_already_stored(query_api, event)`:
  true when a stored `bath_event` belongs to the *same run*. Range: start `event["start"]` minus
  `attribution.BATH_MIN_MINUTES` (exclusive: add 1 s), stop `event["end"]` (Flux stop is exclusive). Why it is not
  only an exact-start match: stored events have clipped starts that lie inside the run, and the nightly
  re-classification can move a run's first interval by 5 min; both would otherwise add a second event for one
  run. No other whole bath can start in that range, because it would last at least 25 min and runs do not touch.
  So the new rule adds nothing for runs already stored, with no cutoff date. Put this reasoning, briefly, in the docstring.
- An already stored event is logged at debug level (it stays in the lookback for ~30 passes).
- Update docstrings and comments that mention 90 min or the +-2 h rule (also in `attribution.py`).
  `hvac_classifier.BATH_MATCH_TOLERANCE` stays; correct its comment if it now misdescribes this file.

Tests must cover: run touching the window start skipped; run still going skipped; run ended 15 min before the
timeline's end skipped, 20 min accepted; the same run judged on successive passes gives one identical start; a
105-min run is found through `normal_run`; two baths starting 55 min apart are both written; a stored clipped
start inside the run blocks a rewrite; a stored bath that ended before this run began does not block it. Existing
tests that use a lone run get idle intervals around it; do not weaken what they assert.

## Task 2: Backfill and backtest over one continuous timeline

Files: `pi/bath_detector.py`, `pi/test_bath_detector.py`.

`backtest()` cuts 24 h slices from `now`, so a run across a slice edge is split or lost. Read the timeline in
chunks of `BACKFILL_CHUNK_DAYS = 7` (as `charge_detector.py` does), join them into one list, and call the same
detection once. Chunks are contiguous and half-open, so no interval is read twice. Print times in
`America/Los_Angeles`. `--backfill` still skips runs already stored. `backtest(client, days, write=False, now=None)`.

Tests: a bath across a 7-day chunk edge is found once with full duration; a bath across a 24 h edge likewise;
`write=False` never writes; `write=True` skips a stored run.

## Task 3: Washer check

Files: `pi/laundry.py`, `pi/attribution.py`, `pi/bath_detector.py` and their tests.

A heated wash holds the sub-panel (`|panel.feedthrough_power_w|`) between 800 and 1300 W, by 5-min median, for at
least 15 min (spec 4.3). A run that overlaps one is a washing machine, not a bath.

- `laundry.find_heated_washes(levels) -> list[dict]`, pure. `levels` is `[{"start", "power"}]`, one 5-min median
  per bucket in time order. Returns `{"start", "end"}` for each group of consecutive buckets (exactly 5 min apart)
  with 800 <= power <= 1300 lasting >= 15 min. Named constants, with the evidence in a comment: 48 in 2026, 43
  followed by a dryer run within 4 h; precise but partial (29 of 105 dryer loads had one in the 4 h before).
  Update the module docstring, which speaks only of the dryer.
- `attribution.overlaps(event, spans) -> bool`, pure, half-open.
- `bath_detector.query_sub_panel_levels(query_api, start, stop)`: 5-min medians of the absolute value, stamped with
  the bucket start (`aggregateWindow(... fn: median, createEmpty: false, timeSrc: "_start")`), buckets aligned to 5 min.
- The check runs in the one detection function that both `normal_run` and `backtest` use, per candidate bath, over
  the run widened by 15 min on each side. No candidates, no query. No sub-panel data: the bath stands.
  Log a rejected candidate at info level; it recurs each pass while in the lookback, which is acceptable.

Tests: band edges, 10 min vs 15 min, gap between buckets; a wash that starts before the run and overlaps it rejects
it; a wash that ends as the run starts does not; missing data keeps the bath; the backtest path applies it too.

## Task 4: Replay through the live code path

Files: create `pi/tools/bath_replay.py`, `pi/test_bath_replay.py`; append "Section 9: replay results" to the spec note.

Input: `~/.cache/span/bath-replay-2026-12-21/` (format at the end of the spec note; path is an argument with that
default). Read-only; needs no InfluxDB and no token. Drives the real `bath_detector.normal_run(client, now=...)`
every 10 min across the whole export, replacing only the I/O functions of `bath_detector` (timeline query,
sub-panel query, stored-event check, write) with in-memory versions. An interval is visible to a pass only once it
has ended. The stored-event check honours the same range as the real one. Start with an empty store.

Report on stdout, times Pacific:

1. Counts: baths found, stored baths in the export, found with a stored match, added, removed, changed. Match a
   stored event to a found run when its start lies in the run's [start - 25 min, end); several stored events can
   match one run. *Changed* = matched with a different start, or duration differing by >= 5 min.
2. A per-event list: added, removed, changed (old and new start, minutes, kWh when present, mean W).
3. Baths starting 00:00-06:00, and washer rejections.
4. The section 2 cases, pass or fail: 12-16 02:45, 12-17 03:00, 12-19 all day, 12-21 11:40 must give no bath;
   12-20 must give one bath starting between 17:50 and 19:00.

Expected, not a target to tune towards: about 200 before the washer check, since section 5 found 201. A clearly
different number means a bug in the replay or the detector: find out which and say so. Failing cases (12-16, 12-19)
are expected and are reported as failures.

Tests use small synthetic data: visibility of intervals, matching, changed, scoring.
Section 9 states the command, the counts, the score per case, and the added/removed list summarised (full list only
if under 40 lines). Mark what is measured and what is inferred.
