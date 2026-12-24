import type { StrainZoneId } from '../api/types'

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
