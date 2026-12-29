import type { StrainTrendPoint, StrainZoneId } from '../api/types'

/**
 * Zone ranges for the strain legend. Neighbouring zones share a boundary
 * (`694 – 950` / `950+`): strain is fractional, so an integer `949` upper bound
 * would contradict a 949.6 that the page rounds to 950 but classifies as
 * `building`.
 */
export function strainZoneRanges(lo: number, hi: number, digits: 0 | 1): Record<StrainZoneId, string> {
  const fmt = (v: number) => (digits === 0 ? String(Math.round(v)) : v.toFixed(digits))
  return {
    overload: `${fmt(hi)}+`,
    building: `${fmt(lo)} – ${fmt(hi)}`,
    calm: `< ${fmt(lo)}`,
  }
}

export interface StrainLineRun {
  zone: StrainZoneId
  forecast: boolean
  from: number
  to: number
}

/**
 * Splits the trend line into runs of one colour and one style (actual or
 * forecast). A run starts on the last point of the previous one, so that the
 * segments join. Points after `todayIdx` are the forecast.
 */
export function strainLineRuns(points: Pick<StrainTrendPoint, 'zone'>[], todayIdx: number): StrainLineRun[] {
  const runs: StrainLineRun[] = []
  points.forEach(({ zone }, i) => {
    const forecast = i > todayIdx
    const last = runs[runs.length - 1]
    if (last && last.zone === zone && last.forecast === forecast) last.to = i
    else runs.push({ zone, forecast, from: Math.max(0, i - 1), to: i })
  })
  return runs
}
