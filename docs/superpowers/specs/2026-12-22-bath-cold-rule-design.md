# Bath detector: cold-weather rule (design, 2026-12-22)

Status: design approved by Nico 2026-12-22. Built on branch `bath-cold-rule`, not deployed.
Background and the known cases: `docs/superpowers/notes/2026-12-21-bath-detector-accuracy.md`
(this is its plan step 5; the measurements are in its section 10).

## Why

On cold days the heat pump's space heating is labelled `hot_water`, and long heating runs pass the
bath rule. Two of the five known cases still fail for this reason (12-16 02:45, and 12-19 11:50 and
13:35). Baths show in the explorer, `/trends` and the weekly email, so a false one is visible.

## What separates them

When the heat pump heats the hot-water tank it runs harder the colder it is outside. Space heating
at the same outdoor temperature peaks 1,000 to 2,000 W lower. The highest 5-minute mean power in a
run, compared with what a hot-water run reaches at that temperature, splits the year's 199 rule-baths
into two groups with nothing in between (section 10 of the notes).

## The rule

A run that passes today's bath rule and the washer check is also required to pass this:

    expected peak (W) = 6600 - 53 x T        T = outdoor temp in F, capped at 60
    bath only if  peak >= expected - 900

- `peak` is the largest `hp_mean_w` among the run's 5-minute intervals (the whole run, not the core).
- `T` is the latest `weather.temp_f` at or before the run's start, no older than 3 hours.
- At 60F and above the floor is 2,520 W, which every run that passes today's rule clears in 2026, so
  the rule changes nothing in warm weather.
- No temperature within 3 hours (weather poller down): skip this rule, keep the run as a bath, log it.
  Today's behaviour is the fallback, not silence.

A rejected run is logged like a washer rejection ("Not a bath, heating: ...") and nothing is stored.

## Result on 2026 (replayed on settled labels)

- 199 baths become 188. The 11 rejected: 12-16 02:45, 12-19 11:50 and 13:35 (the known false ones),
  all 5 that start between 00:00 and 06:00, 01-20 06:55, 01-21 07:05, 01-23 17:50, 12-12 20:20.
- Known cases: 5 of 5 pass (was 3 of 5). 12-20 17:50 stays a bath; the confirmed 12-12 21:15 stays.
- Nearest rejected run: 1,056 W under the line. Nearest kept run: 715 W under (01-25 12:05,
  unconfirmed). The 900 W margin sits in that gap.

## Approaches considered

1. **Peak 5-minute power against a temperature line (chosen).** Uses only the `hvac_mode` timeline
   the detector already reads, plus one small weather query. Pure function, easy to test.
2. **Power in the last 3 minutes before the run ends, from 30-second data.** The research started
   here. Slightly tighter on hot-water runs, but needs a new raw-data query per run and logic to find
   the true end of a run. It rejects the same runs, so the extra query buys nothing.
3. **Join runs across defrost pauses before judging.** Planned last session so that 12-20 would
   pass. Not needed: 12-20 passes unjoined (410 W under the line, margin 900). Joining at 5-minute
   detail also merges the 12-12 heating run into the confirmed bath after it, giving one 110-minute
   bath with too much energy. Dropped. The cost: 12-20 is stored as 45 minutes and misses its last
   20 minutes.
4. **An "unsure" label on cold days.** No run falls between the two groups this year, so there is
   nothing to put in it. Revisit if a run lands between 715 and 1,056 W under the line.

## Where it goes

- `pi/attribution.py`: constants and a pure `is_heating_not_bath(peak_w, temp_f)` (name is the
  builder's call). `bath_events` adds the run's peak 5-minute mean to each event dict (not written to
  InfluxDB).
- `pi/bath_detector.py`: `query_outdoor_temp(query_api, at)` and the check in `run_detection`, after
  the washer check. So `--backtest` and `--backfill` apply it too.
- `pi/tools/bath_replay.py`: serve temperature from the export's `wx` rows; print heating rejections
  alongside washer rejections; expected totals become 188 baths, 11 heating, 2 washer.
- Tests first, in the existing test files for these modules.

## Not in this change

- Stored `bath_event` points are untouched. Some of the 11 are stored today; deleting them needs its
  own go from Nico.
- The classifier still labels cold-weather heating as `hot_water`. Fixing that at the source is a
  separate, later project.
- `--backfill` stays add-only. With this rule it would no longer restore the deleted 12-16 and 12-19
  events, but the warning stays until that is checked on the Pi.

## Risks

- The line is fitted on one year, and on evening runs only. Below 36F it is extrapolated from few
  runs (12-20 at 33F is the coldest known bath).
- Every "bath" behind the line except the known cases is unconfirmed.
- A short, hard-running heating burst on a very cold day could reach the floor. None did in 2026.
- A bath drawn while the tank is already warm might peak low. Not seen in 2026 above the 1.5 kWh floor.

## Before deploying

1. `--backtest --days 14` in the new image on the Pi: it should list no bath on 12-16 or 12-19 and
   still list 12-12 21:15 and 12-20 17:50. This is the first run of the weather query on real InfluxDB.
2. Deploy when no hot-water run is going or ended in the last hour.
