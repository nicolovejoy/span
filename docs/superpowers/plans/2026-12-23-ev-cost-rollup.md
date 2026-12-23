# EV month and year cost line in the weekly email

**Goal:** under the weekly briefing's car line, one more line says what the car has used and cost
this calendar month and this calendar year.

**Spec:** none separate. This plan is the spec (approved by Nico 2026-12-23, weekly email only).

**Files:** `pi/daily_report.py`, `pi/test_weekly_report.py`. Nothing else.

**Run the tests** from `pi/`:
`uv run --python 3.11 --with pytest --with httpx --with influxdb-client --with tzdata --with matplotlib pytest -q test_weekly_report.py`

## Global Constraints

- Source is `car_daily` (the `CHARGE_CIRCUIT` daily counter kWh already built in
  `build_weekly_context`). No new Influx query, never `charge_event`.
- Cost is energy-only: `round(kwh * ENERGY_RATE, 2)`, as `car_stats()` does.
- Periods are Pacific calendar periods and the line spells the period out (`range_label`).
- `as_of` is the target week's Sunday (`week_start + timedelta(days=6)`).
- Existing behaviour is frozen: `car_stats()`, `render_car_line()` and every existing test stay
  unchanged and passing.
- Follow the file's existing style: pure helpers with docstrings, `unittest` test classes,
  inline HTML strings like the neighbouring `render_*` functions.
- No new dependencies. No changes to `email_kit.py`, the Dockerfile, or any other file.

## Task 1: pure `car_period_stats`

Add to `pi/daily_report.py`, directly after `car_stats()`:

```python
CAR_DATA_START = date(2026, 1, 3)   # first Pacific day with charger-circuit data


def car_period_stats(car_daily: dict[date, float], as_of: date) -> dict:
    """The briefing's car month/year line: charger-circuit kWh and energy-only
    cost for the calendar month to `as_of` (inclusive), the same days of the
    previous month, and the calendar year to `as_of`. Sums are floored at zero.
    The year starts at CAR_DATA_START when that falls in as_of's year."""
```

Returned dict, exact keys:

- `month_lo`: `date(as_of.year, as_of.month, 1)`; `month_hi`: `as_of`
- `month_kwh`: `max(0.0, _sum_days(car_daily, month_lo, as_of + 1 day))`
- `month_cost`: `round(month_kwh * ENERGY_RATE, 2)`
- `prev_lo`: first day of the previous month (use `add_months`)
- `prev_hi`: `date(prev_y, prev_m, min(as_of.day, days in that month))`
- `prev_kwh`: floored sum over `prev_lo..prev_hi` inclusive
- `year_lo`: `max(date(as_of.year, 1, 1), CAR_DATA_START)`; `year_hi`: `as_of`
- `year_kwh`: floored sum over `year_lo..as_of` inclusive
- `year_cost`: `round(year_kwh * ENERGY_RATE, 2)`
- `year_partial`: `True` when `year_lo != date(as_of.year, 1, 1)`, else `False`

Tests, in a new class `CarPeriodStatsTest` in `pi/test_weekly_report.py`:

1. Mid-month: 10.0 kWh on every day of November and December 2026; `as_of` 2026-12-20 gives
   `month_kwh` 200.0, `month_cost` `round(200.0 * dr.ENERGY_RATE, 2)`, `prev_lo` 2026-11-01,
   `prev_hi` 2026-11-20, `prev_kwh` 200.0.
2. Previous month shorter than `as_of.day`: `as_of` 2027-03-31 gives `prev_lo` 2027-02-01 and
   `prev_hi` 2027-02-28.
3. January rollover: `as_of` 2027-01-10 gives `prev_lo` 2026-12-01, `prev_hi` 2026-12-10,
   `year_lo` 2027-01-01, `year_partial` False, and `year_kwh` counts only January 2027 days.
4. 2026 is partial: `as_of` 2026-12-20 gives `year_lo` 2026-01-03 and `year_partial` True; a
   value on 2026-01-02 is not counted, a value on 2026-01-03 is.
5. Empty `car_daily`: every kWh and cost is 0.0 and no exception.
6. Floor: a month whose days sum negative gives `month_kwh` 0.0.

Commit: `feat: car month and year stats for the weekly briefing`.

## Task 2: context field and the rendered line

In `pi/daily_report.py`:

1. `WeeklyContext`: add `car_periods: dict = field(default_factory=dict)` directly after `car`,
   with a comment in the style of the one above `car`.
2. `build_weekly_context`: pass `car_periods=car_period_stats(car_daily, week_end)` next to
   `car=car_stats(...)`. `week_end` already exists there. The fetch window already reaches
   January 1 of the target year (12 months before the target month), so no query changes.
3. Add `render_car_period_line(ctx)` directly after `render_car_line`. Rules:
   - Returns `""` when `ctx.car_periods` is empty or `round(year_kwh, 1) == 0`.
   - Otherwise one `<p style="font-size:13px;color:#444;">` like its neighbours, containing
     exactly this text shape (example for `as_of` 2026-12-20):
     `Car so far this month (Dec 1–20): <strong>242.3 kWh</strong> ($30.07); Nov 1–20: 187.0 kWh. 2026 since Jan 3: <strong>3,410 kWh</strong> ($423.18).`
   - The month and previous-month labels are `range_label(lo, hi)` with the year dropped, the
     same way `mom_comparison`'s caller does it (`.rsplit(",", 1)[0]`).
   - Month and previous-month kWh use one decimal. Year kWh uses no decimals with a thousands
     separator (`f"{kwh:,.0f}"`). Costs use `${cost:,.2f}`.
   - Year label: `"2026 since Jan 3"` when `year_partial` (format the day from `year_lo`, no
     leading zero), else just the year, for example `"2027"`.
   - It does not depend on `ctx.car`: on a week with no charging the car line is hidden but
     this line still shows, which is why its wording stands alone.
4. `render_headline`: append `{render_car_period_line(ctx)}` directly after
   `{render_car_line(ctx)}`.

Tests in `pi/test_weekly_report.py`, in the class that holds the existing car line tests (reuse
its `make_ctx`):

1. The exact example string above, from a `car_periods` dict with those numbers
   (`as_of` 2026-12-20, `year_partial` True).
2. A non-partial year renders `2027: <strong>` and contains no `since`.
3. Hidden when `car_periods` is empty, and when `year_kwh` is 0.04.
4. Order in `render_headline`: `Car (EV charging` comes before `Car so far this month`.
5. Shown when the weekly car line is hidden (zero-charging week, non-zero year), in the HTML and
   in `html_to_text(dr.build_weekly_html(ctx))`.
6. In the existing end-to-end context test that asserts `ctx.car["kwh"]` on a built context, add
   one assertion that `ctx.car_periods["month_hi"]` equals the target week's Sunday and
   `ctx.car_periods["month_kwh"]` is the sum of that fixture's car days in the month to date.

Run the whole `pi/` suite before committing, not only this file.

Commit: `feat: car month and year line in the weekly briefing`.

## Amendment after the whole-branch review (2026-12-23)

The review found three period-boundary gaps in the plan above. This section overrides Task 1 and
Task 2 where they differ.

**A. Closing totals.** `as_of` is always a Sunday, so a month's final figure would only appear
when the month ends on a Sunday. When `as_of.day <= 6`, `car_period_stats` also returns:

- `closed_month`: `{"lo", "hi", "kwh", "cost"}` for the whole previous calendar month (first to
  last day), floored and costed like the others. `None` when `as_of.day >= 7`.
- `closed_year`: `{"lo", "hi", "kwh", "cost", "partial"}` for the whole previous calendar year,
  only when `as_of.month == 1` and `as_of.day <= 6`; `lo` is
  `max(date(year, 1, 1), CAR_DATA_START)` and `partial` is whether that differs from January 1.
  `None` otherwise.

**B. Wording.** The email is sent on Monday, so "so far this month" is wrong when Sunday was the
month's last day. The line names the month instead. Exact shape (`as_of` 2026-12-20):

`Car in December (Dec 1–20): <strong>242.3 kWh</strong> ($30.07); Nov 1–20: 187.0 kWh. 2026 since Jan 3: <strong>3,410 kWh</strong> ($423.18).`

The month name is `month_lo.strftime("%B")`. When `closed_month` is present, append in the same
`<p>`, after one space: `All of December: <strong>250.0 kWh</strong> ($31.03).` (month name from
`closed_month["lo"]`, kWh one decimal). When `closed_year` is present, append after one more
space: `All of 2026 since Jan 3: <strong>3,410 kWh</strong> ($423.18).`, or `All of 2027: …` when
not partial (same year-label rule and number formats as the year-to-date part).

**C. Hide rule.** Return `""` only when `car_periods` is empty or every kWh it holds rounds to
0.0 at one decimal: `month_kwh`, `prev_kwh`, `year_kwh`, and the `closed_month` and `closed_year`
kWh when present.

**D. Tests.** The exact-text test asserts literal strings (typed `Dec 1–20`, `Nov 1–20`), not
strings built with `range_label`. Add: `as_of` 2027-01-03 (both closing totals, December 2026 in
full including Dec 28–31, 2026 partial); `as_of` 2027-02-07 and 2027-03-07 (no closing totals);
`as_of` 2027-03-01..06 style case with a closed February and no closed year; a January line with
zero `year_kwh` and non-zero `prev_kwh` still renders; all-zero hides.
