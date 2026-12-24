import { describe, expect, it } from 'vitest'
import { strainZoneRanges } from './strain'

describe('strainZoneRanges', () => {
  it('rounds strain bounds to integers and shares them between zones', () => {
    expect(strainZoneRanges(694.2, 949.6, 0)).toEqual({
      calm: '< 694',
      building: '694 – 950',
      overload: '950+',
    })
  })

  it('keeps one decimal for monotony bounds', () => {
    expect(strainZoneRanges(1.5, 2.0, 1)).toEqual({
      calm: '< 1.5',
      building: '1.5 – 2.0',
      overload: '2.0+',
    })
  })
})
