import { describe, expect, it } from 'vitest'
import type { StrainZoneId } from '../api/types'
import { strainLineRuns, strainZoneRanges } from './strain'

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

describe('strainLineRuns', () => {
  const points = (...zones: StrainZoneId[]) => zones.map(zone => ({ zone }))

  it('splits by zone only when there is no forecast', () => {
    expect(strainLineRuns(points('calm', 'calm', 'building', 'building', 'calm'), 4)).toEqual([
      { zone: 'calm', forecast: false, from: 0, to: 1 },
      { zone: 'building', forecast: false, from: 1, to: 3 },
      { zone: 'calm', forecast: false, from: 3, to: 4 },
    ])
  })

  it('splits one zone at today', () => {
    expect(strainLineRuns(points('calm', 'calm', 'calm', 'calm'), 1)).toEqual([
      { zone: 'calm', forecast: false, from: 0, to: 1 },
      { zone: 'calm', forecast: true, from: 1, to: 3 },
    ])
  })

  it('makes one split when the zone changes right after today', () => {
    expect(strainLineRuns(points('calm', 'calm', 'overload', 'overload'), 1)).toEqual([
      { zone: 'calm', forecast: false, from: 0, to: 1 },
      { zone: 'overload', forecast: true, from: 1, to: 3 },
    ])
  })

  it('draws a forecast of one point from today', () => {
    expect(strainLineRuns(points('calm', 'calm', 'calm'), 1)[1]).toEqual({ zone: 'calm', forecast: true, from: 1, to: 2 })
  })
})
