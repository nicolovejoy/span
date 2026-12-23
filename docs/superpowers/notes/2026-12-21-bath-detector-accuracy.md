# Bath detector accuracy: what we know (2026-12-21)

Status: plan steps 1-4 (section 7) merged and deployed 2026-12-21; results in section 9. Step 5
(sections 10-11) is built on branch `bath-cold-rule`, not deployed.
Sections 1-6 describe the detector before that change. After they were written the
five confirmed false `bath_event` points in section 2 were deleted (2026-12-21, Nico's OK; 208 remain),
so counts below are from before that. Export of all originals:
`~/.cache/span/bath-removal/` (laptop), `~/span-exports/` (Pi). Branch `bath-accuracy` holds this note. Written for an independent review: section 5
separates what was measured from what is inferred.

All times Pacific.

## 1. How a bath was detected before this branch

`pi/bath_detector.py` runs every 10 min, reads the last **90 min** of `hvac_mode`, and calls
`attribution.bath_events`. A run of consecutive `hot_water` intervals is a bath when its core lasts
>= 25 min, averages >= 2400 W and uses >= 1.5 kWh. An event is skipped if a `bath_event` already
exists within +-2 h. It sees only the heat pump and aux circuits: no washer, no recirc, no
temperature, and the same rule at every hour.

`hot_water` comes from `hvac_modes.py`, which labels by shape (mean >= 2100 W, few on/off
changes, 10-120 min). At <= 58F it labels much space heating as hot water, because both are the same
compressor (already known; see CLAUDE.md, cold-weather alert).

## 2. Known answers (reported by Nico, 2026-12-21)

1. Wed 12-16 02:45, stored as a bath: **not a bath**, likely heating.
2. Thu 12-17 03:00, stored: **not a bath**, likely heating.
3. Sat 12-19 10:20 and 12:30, both stored: **no baths that day**.
4. Sun 12-20: **one bath around 19:00**, while the car was charging (17:29-20:32). Stored: 17:50 only.
5. Mon 12-21 11:40, stored: **not a bath, a washing machine**.

Baths between midnight and 06:00 are very unlikely in this house. 12 of 212 stored baths start then.

## 3. What the data shows for each

1. **12-16 02:45** (38.5F). Runs 02:45-03:35 on the settled timeline, 2140 rising to 3257 W, straight
   after 25 min of similar power labelled `heat`.
2. **12-17 03:00** (44F). Really 02:45-03:40, 2100-2770 W. The whole run averages under 2400 W, so it
   fails the rule; the detector passed a piece of it.
3. **12-19** (38-39F). Near-continuous flat running 09:10-14:25 and beyond, 2000-2600 W, with short
   dips at 11:40 and 13:25. The detector stored pieces starting 10:20 and 12:30.
4. **12-20** (33F). Hot-water-shaped from 17:50, brief drop at 18:35, then 18:40-19:00 at
   2300-5050 W (5-min means), peak ~5.1 kW. The stored 17:50 event (30 min, 1.84 kWh) was written at
   18:28 while the run was still going. The 18:40-19:00 surge, the likely bath, is 20 min, under the
   25-min floor. The detector log never mentions it, so the +-2 h rule did not block it.
5. **12-21 11:40**. Sub-panel steady at 780-990 W from 11:40 to 12:05 (first rise 11:20) over a
   ~35 W background, then a dryer load at 13:04. Heat pump 30 min, 3532 W mean, 5.4 kW peak: by heat
   pump alone it looks like a bath.

## 4. Separate defects

1. **Clipped start.** A run already going when the 90-min lookback begins is judged on what is left.
   Its start moves 10 min every pass. The log for 12-19 shows this.
2. **Written before it ends.** A run is stored the first time it passes the rule, so duration and
   energy are understated and never updated.
   `charge_detector.py` had both; see its `seen_below` fix.
3. **No washer check.** Washer signature: 5-min median of `|panel.feedthrough_power_w|` between 800 and
   1300 W for >= 15 min. 48 this year; 43 followed by a dryer run within 4 h (a random moment: 5.8%).
   Precise but partial: only 29 of 105 dryer loads had one in the 4 h before. Only 2 of 212 stored
   baths overlap one: 12-21 11:40 and Mon 10-26 13:30.
4. **Cold-weather heating looks like a bath.** 80 of 212 stored baths started at <= 45F.

## 5. The fix for 4.1 and 4.2 is not enough

Replaying the *current* rule on whole runs over the year's settled timeline (100,979 intervals from
2026-01-04): 201 baths against 212 stored; 184 stored ones overlap a whole-run bath; overnight starts
fall from 12 to 5.

Against the known answers, judging whole runs only:

- 12-17: fixed.
- 12-16: still a false bath (45 min, 2676 W).
- 12-19: **still two false baths**, now 11:50 (95 min, 2407 W) and 13:35 (75 min, 2525 W).
- 12-20: still 17:50 (45 min), still not the 18:40 surge.
- 12-21: still false, until the washer check is added.

So clipping explains the times stored for 12-19, not the false detection itself. An earlier message in
the session implied otherwise.

**Measured:** everything in sections 3 and 4, and the replay counts.
**Inferred:** that the overnight and Saturday runs are space heating; that 18:40-19:00 is the bath; that
the washer signature is the washer heating its own water (fits the partial coverage).
**Caveat:** the replay uses the settled timeline. The live detector reads labels before the nightly
re-classification, so live results can differ. "Matches a stored bath" is not accuracy: most stored
baths have never been confirmed.

## 6. Untested ideas

1. Peak power or rise. 12-19 was flat with a 2.6 kW peak on the 11:50 run; the Sunday surge peaked at
   5.1 kW. But the 12-21 wash peaked at 5.4 kW, heating on 12-20 reached 5.4 kW at 19:20-19:35, and
   some stored evening baths (unconfirmed) peak at only 3.0-3.6 kW (11-30 17:10, 12-08 20:00), so a
   peak floor alone will not do.
2. A maximum duration (12-19 runs were 75 and 95 min).
3. Time of day as evidence. 175 of 212 stored baths start 17:00-24:00.
4. Recirc state. `hot_water_cycle` was on 17:18-20:27 on 12-20 (around the bath), but also
   11:10-11:50 on 12-21 (the wash). The feed exists only since 2026-11-13.
5. An "unsure" label on cold days instead of a forced yes or no.

Six labelled cases are too few to tune thresholds on. More confirmed baths and non-baths would help most.

## 7. Plan (revised 2026-12-21 after review; section 8 says why)

1. **One change to the detector** (`pi/bath_detector.py`, pure logic in `pi/attribution.py`, tests first):
   - Lookback about 6 h (today 90 min). A whole run needs a non-`hot_water` interval on both sides
     inside the window, and `hot_water` runs reach 105 min in this year's data (classifier cap: 120).
   - Judge whole runs only: skip a run touching the start of the window (the `seen_below` idea in
     `charge_detector.find_sessions`) and a run still going at the end.
   - Settle delay: judge a run only once it ended at least two classifier passes ago (section 8.3).
   - Replace the +-2 h duplicate check with the exact run start as the key (same timestamp, no tags:
     a rewrite is idempotent). Stored events with clipped starts will not match new whole-run starts,
     so the first deploy must not re-add events for runs already stored: either start the new rule
     from a cutoff time or do the rebuild in step 6 at the same time.
2. **Fix `--backfill` / `--backtest` slicing.** `backtest()` cuts 24 h slices from `now`, so a run across
   a slice boundary is split. Use one continuous timeline, or pad slices and keep runs by start.
3. **Washer check** (4.3). Small: 2 of 212 events.
4. **Replay through the live code path**, not only `attribution.bath_events`, with a per-event list of
   added, removed and changed baths. Score on section 2, with 12-20 scored as "a bath between 17:50
   and 19:00" (section 8.6).
5. **Labels, then the cold-weather rule.** No rule is chosen on six cases. Either a forward-looking
   source of confirmed baths / non-baths, or ship "unsure" on cold days (6.5) as the default.
6. **Deploy.** Rewriting stored `bath_event` points needs its own go from Nico. Until then
   `duration_min` / `energy_kwh` mix whole-run values (new) and truncated ones (stored), and `/trends`
   bath kWh mixes them too.

## 8. Review of the first plan (2026-12-21, second session)

The first version of section 7 was: whole finished runs; washer check; replay; cold-weather rule;
deploy. Re-running the replay from the export with the real `attribution.bath_events` reproduced every
count in section 5 (201; 184 of 212; overnight 12 to 5; the per-case results). Section 1 matches the
code. What was wrong or missing:

1. **90-min lookback cannot hold a whole run.** Nothing longer than about 80 min could ever be judged.
   Of the 201 replayed baths, 19 are longer than 60 min, 4 longer than 80, 3 longer than 90. They would
   vanish silently (including the false 12-19 11:50 one, for the wrong reason).
2. **The +-2 h duplicate check is the wrong dedupe.** A false event blocks a real one (the stored
   12-20 17:50 would block anything found at 18:40), and it drops real second events: the replay has
   two pairs starting within 2 h (12-12 20:20 / 21:15, 12-19 11:50 / 13:35), so live would store 199.
3. **Newest labels are provisional.** `hvac_modes._extend_hot_water_edges` treats a missing next
   interval as not active, so the last interval of a run in progress can be absorbed as an edge and
   relabelled on the next pass; a run's label also depends on its final length (10-120 min). The
   classifier rewrites only the last 2 h each pass (3 h window, 1 h lead-in). Hence the settle delay.
   Not measured: how often live labels differ from the settled ones after the nightly sweep.
4. **Backfill slicing** (plan step 2).
5. **Order.** The first two steps fix two of the six known cases (12-17, 12-21). The main error,
   cold-weather heating (4.4), had no step producing the labels section 6 says are needed.
6. **12-20 is a shaky target.** Settled labels: `hot_water` 17:50-18:35 (45 min, 3837 W mean, 5.9 kW
   peak), one 5-min `heat` dip at 18:35 (1450 W), `hot_water` 18:40-19:00, then short-cycling `heat`
   to 19:35. One run with a blip is as good a reading as heating followed by a bath.
7. **Washer check affects 2 of 212**, and the second (10-26 13:30) is on the panel-restart day, so its
   sub-panel reading is suspect. Not checked against the restart time.
8. **Header count.** 212 minus five deletions is 207; the header says 208 remain. Probably one event
   written after the export. Not confirmed.

Replay data (read-only export, taken 2026-12-21 ~16:00): `~/.cache/span/bath-replay-2026-12-21/`.
`timeline.jsonl` is `hvac_classifier.query_timeline` output, one interval per line. `other.jsonl` rows
are `["bath", time, minutes, kWh, mean W]`, `["wx", time, field, value]` and `["sub", time, W]`
(5-min median of the sub-panel). Times are UTC.

## 9. Replay results (2026-12-21, plan step 4)

`pi/tools/bath_replay.py` calls the real `bath_detector.normal_run` every 10 min across the whole
export (50,638 passes), with only its InfluxDB reads and writes replaced by in-memory ones and no
stored baths at the start. From `pi/`:

    uv run --python 3.11 --with influxdb-client --with tzdata python tools/bath_replay.py

### Counts (measured)

- Baths found: **199**. Stored in the export: 212, including the five false ones deleted since.
- Found with a stored match: 182, each with exactly one. Added: 17. Removed: 30. Changed: 168.
- Washer rejections: 2 (10-26 13:20, 105 min; 12-21 11:40, 30 min).
- Starting 00:00-06:00: 5 found, 12 stored.

199 plus the 2 washer rejections is the 201 of section 5, and those 201 are the same events, field for
field in start, duration and energy, as `attribution.bath_events` gives on the whole timeline at once.
So the 6 h window, the settle delay and the same-run check lose nothing and add nothing on settled
labels. Shifting every pass by 5 min gives the same baths.
(Both checks were done with a scratch script, not the command above.)

### Known cases (measured)

- 12-16 02:45, no bath: **FAIL**. Found 02:45, 45 min, 2676 W.
- 12-17 03:00, no bath: PASS.
- 12-19, no bath all day: **FAIL**. Found 11:50 (95 min, 2407 W) and 13:35 (75 min, 2525 W).
- 12-21 11:40, no bath: PASS, by the washer check.
- 12-20, one bath starting 17:50-19:00: PASS, with 17:50 (45 min, 3837 W). The 18:40 surge is still not
  found, so this passes only under the wide window of section 8.6.

Three of five pass. Both failures were expected: they are cold-weather heating (4.4), which steps 1-4
do not address.

### Added, removed, changed

The lists are 47 lines together, so they are summarised; the tool prints them in full.

**Removed, 30 (measured).** By what the settled timeline holds at the stored time:

- 21: the core of the `hot_water` run there, the part the rule judges, is under 1.5 kWh. All are January to July, stored as 25-30 min.
- 4: no `hot_water` label there (03-13 08:58 and 12:33, 03-15 08:43, 12-12 18:05).
- 3: the whole run averages under 2400 W (11-26 12:30, 12-17 03:00, 12-19 10:20).
- 2: the washer rejections.

Four of the five deleted false baths are among the 30 or were moved: 12-17, 12-19 10:20 and 12-21 are
removed; 12-19 12:30 is matched to the run now starting 11:50. The fifth, 12-16 02:45, stays.

**Added, 17 (measured).** 15 are January to August evenings, 35-55 min, starting 20:10-22:10 except one at
17:50; nine of them are only just over the energy floor (1.51-1.59 kWh). The other two are in
December and start within 2 h of a stored bath: 12-12 21:15, and the false 12-19 13:35.

**Changed, 168 (measured).** The start differs by 5 min or more in 101, the duration in 139 (124 longer,
15 shorter). In the rest only the start differs, by under 5 min. Older stored starts carry seconds, so
almost any match counts as changed.

**Inferred:** that the added evening runs are baths, and that the removed ones are not. None has been
confirmed. Four removed ones start 21:00-22:30, when baths are usual (01-18 21:10, 01-19 22:20, 05-28
21:18, 07-04 21:14, the last at 1.49 kWh), so some may be real. Why the added runs were not stored at the
time was not investigated.

**Caveat:** the replay reads settled labels, sees every interval as soon as it ends, and never misses a
pass. It does not exercise the Flux queries themselves.

### Separate simulation: live labels (not done by this tool)

A throwaway simulation by the coordinating session, separate from `bath_replay.py`:

The replay reads settled labels. Live, the classifier sees a 3 h window and writes the last 2 h, so the
tail of a heating run longer than 2 h can be cut to under 120 min and relabelled hot water. Re-running
the classifier's shape rule over the export in 10-min passes (power only: duty and on/off counts are not
exported; 6 of 100,979 labels then disagree with the settled ones) gave all 201 settled baths plus 3
more: 10-31 20:50, 11-19 19:40, 12-12 19:20, all Pacific, 55-60 min. This predates the washer check. Inferred,
not tested: a 5 h window with 3 h of lead-in would remove the cause: a run cut by the window would then still be longer
than 120 min. Not changed.

The whole-branch review repeated this independently, with the 02:00 sweep and the real `normal_run`: 199
plus the same 3, no duplicates. A synthetic case (heating for 160 min ending 00:40) did store two
false events for one run, so duplicates are possible but did not occur in the year.

### Before deploying

Done 2026-12-21: deployed, and the 7-day backtest matched expectations.

1. Run `--backtest --days 7` in the new image against the real InfluxDB: the washer query has only run
   against a fake. It should reject 12-21 11:40 and still list 12-16 02:45, 12-19 11:50 and 13:35.
2. Do not run `--backfill`: it only adds, and would restore the deleted 12-16 and 12-19 events.
3. Deploy when no hot-water run is going or ended in the last hour.

## 10. Cold-weather research (2026-12-21 and 12-22, plan step 5)

Question: what separates a bath from space heating that the classifier labels `hot_water`?
Data: the section 8 export plus 30-second heat-pump power for the year. Scripts and data are on the
laptop in `~/.cache/span/cold-rule-2026-12-21/` (`feats.py`, `baths.py`, `final.py`), not in the repo.

### Measured

1. **Hot-water runs peak higher the colder it is.** Among the 201 runs that pass the bath rule
   (section 5), evening runs peak (highest 5-min mean) at about 3,500 W at 60F and 4,600 W at 38F.
   A straight line fitted to evening runs at 60F or below, low outliers dropped: 6609 - 53.2 x T.
2. **A second group sits far below that line.** 11 runs are 1,056 to 1,970 W under it: 12-19 11:50,
   12-06 03:10, 01-24 00:40, 12-12 20:20, 01-23 17:50, 02-20 01:10, 01-20 06:55, 12-16 02:45,
   01-21 07:05, 12-19 13:35, 11-21 02:20. All are at 42F or colder. They include every run starting
   00:00-06:00 and all three known false baths.
3. **The gap.** The next runs are 715 W under (01-25 12:05), 585 W (10-26 13:20, already a washer
   rejection), 430 W (02-20 12:20) and 410 W (12-20 17:50, the known bath). Everything else is within
   350 W. Nothing lies between 715 and 1,056.
4. **Power just before the run ends, from 30-second data,** gives the same two groups (hot-water
   runs within about 400 W of its own line, the rest 1,000 to 3,000 W below). It puts 12-20 1,044 W
   under, on the wrong side, unless the run is followed through its 18:35 pause to 19:00.
5. **Joining runs across short low-power pauses** (1-2 intervals at 250-1,600 W) on the 5-minute
   timeline joins 12-20 17:50 to its 18:40 surge (peak 5,047 W, on the line). It also joins 12-12 20:20
   (heating) to the confirmed 12-12 21:15 bath, and the two 12-19 runs to each other.

### Inferred

- The low group is space heating. Supported by the known cases and the hours, not confirmed run by run.
- The 18:35 pause on 12-20 is a defrost.

### Not tested

- Runs under the bath rule's size (showers). Below 36F the line rests on very few runs.
- Whether a bath drawn from an already-warm tank can peak low.

Design that follows from this: `docs/superpowers/specs/2026-12-22-bath-cold-rule-design.md`.

## 11. Replay with the cold-weather rule (2026-12-22)

The command of section 9, with the rule of
`docs/superpowers/specs/2026-12-22-bath-cold-rule-design.md`. The replay now also serves outdoor
temperature from the export's `wx` rows.

### Counts (measured)

- Baths found: **188** (199 in section 9). Stored in the export: 212.
- Found with a stored match: 173. Added: 15. Removed: 39. Changed: 161.
- Heating rejections: 11. Washer rejections: 2 (10-26 13:20, 105 min; 12-21 11:40, 30 min).
- Starting 00:00-06:00: 0 found (5 in section 9), 12 stored.

The 11 heating rejections: 01-20 06:55, 01-21 07:05, 01-23 17:50, 01-24 00:40, 02-20 01:10,
11-21 02:20, 12-06 03:10, 12-12 20:20, 12-16 02:45, 12-19 11:50 and 12-19 13:35.

### Known cases (measured)

All five pass. 12-20 is found as one bath at 17:50 (45 min, 2.88 kWh, 3837 W). 12-12 21:15
(55 min, 2.96 kWh) is still found.

As in section 9, the replay reads settled labels and does not exercise the Flux queries, including the
new weather query.

Live and replay can read different temperatures for the same run: the poller writes the HH:00 reading
at its next hourly poll, while a short run is first judged about 45-50 min after it starts. A first
pass on a warmer previous-hour reading can store a marginal heating run, which is never removed. This
should be rare, and it degrades to the behaviour before this rule.

### Before deploying

1. Run `--backtest --days 14` in the new image on the Pi. It should list no bath on 12-16 or 12-19 and
   still list 12-12 21:15 and 12-20 17:50. This is the first run of the weather query on real InfluxDB.
2. Deploy when no hot-water run is going or ended in the last hour.
