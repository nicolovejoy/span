// On cold days the classifier can't tell space heating from hot water (both are
// the one compressor), so those days show the two as one number. Pure.

/** Same limit as HEATING_WEATHER_MAX_F in pi/report_baseline.py (tested). */
export const HEATING_WEATHER_MAX_F = 58;

/** `day` is any per-day key, as long as rows and temperatures share it. */
export type DailyValue = { day: string; value: number };
export type DailyModeSum = DailyValue & { key: string };

const MERGED = new Set(["energy_heat_kwh", "energy_hot_water_kwh"]);

const isCold = (day: string, temps: Map<string, number>) => {
  const t = temps.get(day);
  return t !== undefined && t <= HEATING_WEATHER_MAX_F;
};

/** Daily hvac_mode sums → period sums by field, with cold days' heat and hot
 *  water under `energy_heat_hot_water_kwh`. No temperature → split kept. */
export function mergeColdDays(rows: DailyModeSum[], temps: Map<string, number>): Record<string, number> {
  const out: Record<string, number> = {};
  for (const r of rows) {
    const key = MERGED.has(r.key) && isCold(r.day, temps) ? "energy_heat_hot_water_kwh" : r.key;
    out[key] = (out[key] ?? 0) + r.value;
  }
  return out;
}

/** Sum over the days where the split is shown. */
export function warmDaysSum(rows: DailyValue[], temps: Map<string, number>): number {
  return rows.reduce((s, r) => (isCold(r.day, temps) ? s : s + r.value), 0);
}
