# Bath detector accuracy: what we know (2026-12-21)

Status: investigation only. No detector code changed, nothing deployed. After this was written the
five confirmed false `bath_event` points in section 2 were deleted (2026-12-21, Nico's OK; 208 remain),
so counts below are from before that. Export of all originals:
`~/.cache/span/bath-removal/` (laptop), `~/span-exports/` (Pi). Branch `bath-accuracy` holds this note. Written for an independent review: section 5
separates what was measured from what is inferred.

All times Pacific.

## 1. How a bath is detected today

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
