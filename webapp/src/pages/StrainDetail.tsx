// Training Strain — full-screen detail. Tap from the Wellness home card.
//
// Single-column stack: summary (state word + band gauge + chips) → daily-load
// bar chart (the 7 bars that *explain* the monotony number) → trend with zone
// bands and a forecast from the planned workouts → zone legend with the range of
// each zone. The trend and the legend use strain with personal percentile bands,
// or monotony with the literature thresholds (1.5 / 2.0) while there is not enough
// history for percentiles.
//
// Backend: GET /api/training-strain?period=. See data/training_strain.py.
import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import Layout from '../components/Layout'
import LoadingSpinner from '../components/LoadingSpinner'
import ErrorMessage from '../components/ErrorMessage'
import {
  Card,
  ChartScrubLine,
  fmtScrubDate,
  InfoIcon,
  InfoPanel,
  PeriodFilter,
  useChartScrubber,
  type PeriodRange,
  type ScrubItem,
} from '../components/halo'
import {
  STRAIN_ZONE_COLOR,
  ACWR_STATUS_COLOR,
  BandGauge,
  MONOTONY_CAUTION,
  MONOTONY_DANGER,
  MONOTONY_MAX,
} from '../components/halo/TrainingStrain'
import { useApi } from '../hooks/useApi'
import { useMeasuredWidth } from '../hooks/useMeasuredWidth'
import { strainLineRuns, strainZoneRanges } from '../utils/strain'
import type { StrainZoneId, TrainingStrainResponse } from '../api/types'

const ZONE_ORDER: StrainZoneId[] = ['overload', 'building', 'calm']

// Local-TZ short date from `YYYY-MM-DD` (avoids the UTC-midnight day shift).
function fmtMD(iso: string, lang: string): string {
  const [y, m, d] = iso.split('-').map(Number)
  if (!y || !m || !d) return iso
  const date = new Date(y, m - 1, d)
  return new Intl.DateTimeFormat(lang === 'ru' ? 'ru-RU' : 'en-US', { day: '2-digit', month: '2-digit' }).format(date)
}

// Weekday letter (S M T W…) for the daily-load bars.
function fmtDow(iso: string, lang: string): string {
  const [y, m, d] = iso.split('-').map(Number)
  if (!y || !m || !d) return ''
  const date = new Date(y, m - 1, d)
  return new Intl.DateTimeFormat(lang === 'ru' ? 'ru-RU' : 'en-US', { weekday: 'short' }).format(date)
}

export default function StrainDetail() {
  const { t } = useTranslation()
  // Default 1M — the most actionable window (current mesocycle); 3M+ is a
  // drill-down for trend questions, matching LoadDetail's default.
  const [range, setRange] = useState<PeriodRange>('1m')
  const { data, loading, error } = useApi<TrainingStrainResponse>(`/api/training-strain?period=${range}`)

  return (
    <Layout>
      <div className="-mx-4 -mt-4 md:-mb-8 min-h-screen bg-halo-bg px-4 md:px-9 font-sans text-halo-ink">
        <header className="flex items-center justify-between gap-3 px-1 pt-[18px] pb-3.5">
          <Link
            to="/wellness"
            className="inline-flex items-center gap-1.5 py-1.5 pl-1 pr-2.5 text-sm font-medium text-halo-ink-dim no-underline"
          >
            <span className="text-lg leading-none">‹</span> {t('nav.today')}
          </Link>
          <div className="min-w-0 flex-1 text-right md:text-left">
            <div className="truncate text-[15px] font-semibold tracking-[-0.2px] md:text-[20px]">{t('load.strain.title')}</div>
            <div className="hidden text-[13px] text-halo-ink-dim md:block">{t('load.strain.subtitle')}</div>
          </div>
        </header>

        {loading && !data && <LoadingSpinner />}
        {error && !data && <ErrorMessage message={error} />}
        {data && <DetailBody data={data} loading={loading} range={range} onRangeChange={setRange} />}
      </div>
    </Layout>
  )
}

function DetailBody({
  data,
  loading,
  range,
  onRangeChange,
}: {
  data: TrainingStrainResponse
  loading: boolean
  range: PeriodRange
  onRangeChange: (p: PeriodRange) => void
}) {
  const { t, i18n } = useTranslation()
  const lang = i18n.language.startsWith('ru') ? 'ru' : 'en'
  const { current } = data
  // One metric tooltip open at a time (LoadDetail pattern). Panel renders
  // full-width under the 3-col metric grid so it doesn't break the columns.
  const [openTip, setOpenTip] = useState<TipId | null>(null)
  const toggleTip = (k: TipId) => setOpenTip(v => (v === k ? null : k))

  const noLoad = current.insufficient_data
  const noLoadCard = (
    <Card>
      <div className="text-[11px] font-semibold uppercase tracking-[0.6px] text-halo-ink-dim">{t('load.strain.title')}</div>
      <div className="mt-4 px-2 py-8 text-center text-[13px] text-halo-ink-dim">{t('load.strain.insufficient')}</div>
    </Card>
  )
  // Without load in the last week there are no current values, but a plan still
  // has a forecast: then only the summary and the daily bars are left out.
  if (noLoad && data.forecast.length === 0) return <div className="flex flex-col gap-3.5 pb-6">{noLoadCard}</div>

  const zoneColor = STRAIN_ZONE_COLOR[current.zone]
  const percentile = current.bands.source === 'percentile'
  const gauge = percentile
    ? { value: current.strain, lo: current.bands.calm_max, hi: current.bands.hard_min, max: Math.max(current.bands.hard_min * 1.25, current.strain * 1.1, 1) }
    : { value: current.monotony, lo: MONOTONY_CAUTION, hi: MONOTONY_DANGER, max: MONOTONY_MAX }
  const zoneRanges = strainZoneRanges(gauge.lo, gauge.hi, percentile ? 0 : 1)
  const deltaSign = current.weekly_load_delta >= 0 ? '+' : ''
  const acwrColor = current.acwr_status ? ACWR_STATUS_COLOR[current.acwr_status] : 'var(--color-ink-dim)'

  return (
    <div className="flex flex-col gap-3.5 pb-6 md:gap-[18px]">
      {noLoad ? noLoadCard : (
        <>
          {/* Summary */}
          <Card>
            <div className="flex items-baseline justify-between">
              <span className="text-[26px] font-semibold leading-none" style={{ color: zoneColor }}>
                {t(`load.strain.zone.${current.zone}`)}
              </span>
              <span className="text-[14px] text-halo-ink-dim">
                {t('load.strain.strain_label')} <span className="font-semibold text-halo-ink">{Math.round(current.strain)}</span>
              </span>
            </div>
            <BandGauge {...gauge} tickColor={zoneColor} />
            {!percentile && <div className="mt-0.5 text-[10px] text-halo-ink-dimmer">{t('load.strain.baseline_note')}</div>}
            {/* Mobile: content-sized columns, so that a long label («Монотонность»)
                does not run into the next one. Below 360px three do not fit, so ACWR
                goes to the second row. */}
            <div className="mt-4 grid grid-cols-[auto_auto_auto] gap-3 border-t border-halo-border pt-[14px] max-[359px]:grid-cols-[auto_auto] md:grid-cols-3">
              <Metric label={t('load.strain.week_load')} value={String(Math.round(current.weekly_load))}
                sub={t('load.strain.week_delta', { sign: deltaSign, delta: Math.round(current.weekly_load_delta) })}
                tipOpen={openTip === 'week_load'} onTip={() => toggleTip('week_load')} />
              <Metric label={t('load.strain.monotony')} value={current.monotony.toFixed(2)}
                tipOpen={openTip === 'monotony'} onTip={() => toggleTip('monotony')} />
              {current.acwr != null && (
                <Metric label={t('load.strain.acwr')} value={current.acwr.toFixed(2)} valueColor={acwrColor}
                  sub={current.acwr_status ? t(`load.strain.acwr_status.${current.acwr_status}`) : undefined}
                  tipOpen={openTip === 'acwr'} onTip={() => toggleTip('acwr')} />
              )}
            </div>
            {openTip && <InfoPanel>{t(`load.strain.tip.${openTip}`)}</InfoPanel>}
          </Card>

          {/* Daily load bars — the shape that explains monotony. */}
          <Card>
            <div className="text-[15px] font-semibold tracking-[-0.2px]">{t('load.strain.daily_load_title')}</div>
            <DailyLoadBars data={data} lang={lang} />
          </Card>
        </>
      )}

      {/* Trend with zone bands: strain, or monotony in baseline mode. */}
      <Card>
        <div className="text-[15px] font-semibold tracking-[-0.2px]">
          {t(percentile ? 'load.strain.trend_title' : 'load.strain.trend_title_monotony')}
        </div>
        {data.forecast.length > 0 && (
          <div className="mt-0.5 text-[12px] text-halo-ink-dim">
            {t('load.strain.forecast_note', { date: fmtMD(data.forecast[data.forecast.length - 1].date, lang) })}
          </div>
        )}
        <div className="mt-2.5"><PeriodFilter value={range} onChange={onRangeChange} /></div>
        {loading ? (
          <div className="mt-3 flex h-[240px] items-center justify-center"><LoadingSpinner /></div>
        ) : (
          <StrainTrendChart data={data} lang={lang} />
        )}
      </Card>

      {/* Zone legend. Mobile: dot + name + range. Desktop adds the description,
          but not in baseline mode: the texts compare strain with «your usual». */}
      <Card>
        <div className="flex items-baseline justify-between">
          <div className="text-[15px] font-semibold tracking-[-0.2px]">{t('load.strain.zones_title')}</div>
          {!percentile && <span className="text-[12px] font-medium text-halo-ink-dim">{t('load.strain.zones_by_monotony')}</span>}
        </div>
        <div className="mt-3 flex flex-col gap-1.5">
          {ZONE_ORDER.map(zid => {
            const isCurrent = !noLoad && zid === current.zone
            const color = STRAIN_ZONE_COLOR[zid]
            return (
              <div
                key={zid}
                className="grid grid-cols-[14px_1fr_auto] items-center gap-3 rounded-chip px-3 py-2.5 md:grid-cols-[14px_110px_100px_1fr] lg:grid-cols-[14px_160px_110px_1fr] lg:gap-5"
                style={{ background: isCurrent ? `${color}14` : 'transparent', border: `1px solid ${isCurrent ? `${color}40` : 'transparent'}` }}
              >
                <span className="h-2.5 w-2.5 rounded-full" style={{ background: color }} />
                <span className="text-[13px] md:text-[14px]" style={{ fontWeight: isCurrent ? 700 : 600, color: isCurrent ? 'var(--color-ink)' : 'var(--color-ink-dim)' }}>
                  {t(`load.strain.zone.${zid}`)}
                </span>
                <span className="font-mono text-[12px] font-medium text-halo-ink-dim">{zoneRanges[zid]}</span>
                {percentile && <span className="hidden text-[13px] text-halo-ink-dim md:block">{t(`load.strain.zone_desc.${zid}`)}</span>}
              </div>
            )
          })}
        </div>
      </Card>
    </div>
  )
}

type TipId = 'week_load' | 'monotony' | 'acwr'

function Metric({
  label,
  value,
  sub,
  valueColor,
  tipOpen,
  onTip,
}: {
  label: string
  value: string
  sub?: string
  valueColor?: string
  tipOpen?: boolean
  onTip?: () => void
}) {
  return (
    <div>
      <div className="flex items-center">
        <span className="text-[10px] font-semibold uppercase tracking-[0.4px] text-halo-ink-dim">{label}</span>
        {onTip && <InfoIcon open={!!tipOpen} onClick={onTip} />}
      </div>
      <div className="mt-1 text-[20px] font-semibold tracking-[-0.4px]" style={valueColor ? { color: valueColor } : undefined}>{value}</div>
      {sub && <div className="mt-0.5 text-[10px] text-halo-ink-dimmer">{sub}</div>}
    </div>
  )
}

// 7 daily-TSS SVG bars + weekday labels + value above each bar. Rest days draw
// no bar (just the weekday label) so the recovery «valleys» (what lowers
// monotony) read as gaps. Hover/touch → crosshair + that day's TSS callout.
function DailyLoadBars({ data, lang }: { data: TrainingStrainResponse; lang: string }) {
  const bars = data.daily_load_7d
  const [wrapRef, W] = useMeasuredWidth<HTMLDivElement>(320)
  const H = 150
  const pad = { l: 8, r: 8, t: 18, b: 20 }
  const innerW = Math.max(40, W - pad.l - pad.r)
  const innerH = H - pad.t - pad.b
  const M = bars.length
  const max = Math.max(1, ...bars.map(b => b.tss))
  const slotW = innerW / M
  const barW = Math.max(6, slotW * 0.56)
  const xOf = (i: number) => pad.l + i * slotW + (slotW - barW) / 2
  const yOf = (v: number) => pad.t + innerH - (v / max) * innerH

  const { svgRef, idx: scrubIdx, handlers } = useChartScrubber(M, pad.l, innerW)
  const scrubBar = scrubIdx == null ? null : bars[scrubIdx]
  const scrubItems: ScrubItem[] =
    scrubBar == null ? [] : [{ label: 'TSS', value: Math.round(scrubBar.tss), color: 'var(--color-brand)' }]

  return (
    <div ref={wrapRef} className="mt-3 w-full">
      <svg ref={svgRef} viewBox={`0 0 ${W} ${H}`} width="100%" height={H} className="block overflow-visible" preserveAspectRatio="none" {...handlers}>
        <line x1={pad.l} y1={yOf(0)} x2={pad.l + innerW} y2={yOf(0)} stroke="var(--color-border)" strokeWidth="1" opacity="0.6" />
        {bars.map((b, i) =>
          b.tss > 0 ? (
            <rect
              key={`b${i}`}
              x={xOf(i)}
              y={yOf(b.tss)}
              width={barW}
              height={Math.max(2, yOf(0) - yOf(b.tss))}
              rx="2"
              fill="var(--color-brand)"
              opacity={i === M - 1 ? 1 : 0.8}
            />
          ) : null,
        )}
        {bars.map((b, i) =>
          b.tss > 0 ? (
            <text key={`v${i}`} x={xOf(i) + barW / 2} y={yOf(b.tss) - 5} fontSize="10" fill="var(--color-ink-dim)" textAnchor="middle" fontWeight="600">
              {Math.round(b.tss)}
            </text>
          ) : null,
        )}
        {bars.map((b, i) => (
          <text key={`d${i}`} x={xOf(i) + barW / 2} y={H - pad.b + 13} fontSize="9" fill="var(--color-ink-dimmer)" textAnchor="middle">
            {fmtDow(b.date, lang)}
          </text>
        ))}
        <rect x={pad.l} y={pad.t} width={innerW} height={innerH} fill="transparent" style={{ cursor: 'crosshair' }} />
        <ChartScrubLine
          idx={scrubIdx}
          dateLabel={fmtScrubDate(scrubBar?.date)}
          items={scrubItems}
          x={i => xOf(i) + barW / 2}
          padT={pad.t}
          innerH={innerH}
          W={W}
          padR={pad.r}
        />
      </svg>
    </div>
  )
}

// Trend line over the period: zone bands shaded behind across the full card
// width, the line recoloured per-zone run (Sleep-score pattern), and a
// hover/touch scrubber (crosshair + strain/monotony callout). There is no y-axis:
// the zone legend below shows the boundary values. In baseline mode the line and
// the bands use monotony, because the zones come from it. After today the line is
// dashed: the forecast from the planned workouts, in the LoadDetail style.
function StrainTrendChart({ data, lang }: { data: TrainingStrainResponse; lang: string }) {
  const { t } = useTranslation()
  const points = [...data.trend, ...data.forecast]
  const N = points.length
  const todayIdx = data.trend.length - 1
  const hasForecast = data.forecast.length > 0
  const [wrapRef, W] = useMeasuredWidth<HTMLDivElement>(360)
  const H = 240
  const pad = { t: 14, b: 26 }
  // The bands span the full width; the line is inset so that the last-point
  // marker stays inside them.
  const INSET = 6
  const MIN_LABEL_GAP = 48
  const lineW = Math.max(40, W - 2 * INSET)
  const innerH = H - pad.t - pad.b

  if (data.trend.length === 0) {
    return <div className="py-12 text-center text-[13px] text-halo-ink-dim">{t('load.strain.insufficient')}</div>
  }

  const { bands } = data.current
  // Without load the zone is formally «calm», which is not worth a highlight.
  const labelZone = data.current.insufficient_data ? null : data.current.zone
  const percentile = bands.source === 'percentile'
  const vals = points.map(p => (percentile ? p.strain : p.monotony))
  const lo = percentile ? bands.calm_max : MONOTONY_CAUTION
  const hi = percentile ? bands.hard_min : MONOTONY_DANGER
  // Monotony is capped at MONOTONY_MAX; 4% leaves room for the line width.
  const yMax = percentile ? Math.max(...vals, hi, 1) * 1.1 : MONOTONY_MAX * 1.04
  const yMin = 0
  const x = (i: number) => INSET + (N === 1 ? lineW / 2 : (i / (N - 1)) * lineW)
  const y = (v: number) => pad.t + innerH - ((v - yMin) / (yMax - yMin)) * innerH

  const runs = strainLineRuns(points, todayIdx)
  const pathOf = (from: number, to: number) => {
    let d = ''
    for (let i = from; i <= to; i++) d += (i === from ? 'M ' : ' L ') + x(i).toFixed(1) + ' ' + y(vals[i]).toFixed(1)
    return d
  }

  // Dates of both ends plus today (the middle without a forecast). Today is left
  // out when it would run into the date of an end.
  const midIdx = hasForecast ? todayIdx : Math.floor((N - 1) / 2)
  const midFits = N > 2 && x(midIdx) >= MIN_LABEL_GAP && W - x(midIdx) >= MIN_LABEL_GAP
  const labelIdx = N === 1 ? [0] : midFits ? [0, midIdx, N - 1] : [0, N - 1]
  // A short forecast has no room for the badge, so it goes to the left of the line.
  const badgeLeft = W - x(todayIdx) < 64

  // Hover/touch scrubber — vertical rule + strain + monotony callout. The plotted
  // metric goes first, in the zone colour.
  const { svgRef, idx: scrubIdx, handlers } = useChartScrubber(N, INSET, lineW)
  const sp = scrubIdx == null ? null : points[scrubIdx]
  const scrubDate = fmtScrubDate(sp?.date)
  let scrubItems: ScrubItem[] = []
  if (sp) {
    const zoneColor = STRAIN_ZONE_COLOR[sp.zone]
    const dim = 'var(--color-ink-dim)'
    const strain = { label: t('load.strain.strain_label'), value: Math.round(sp.strain) }
    const monotony = { label: t('load.strain.monotony'), value: sp.monotony.toFixed(2) }
    scrubItems = percentile
      ? [{ ...strain, color: zoneColor }, { ...monotony, color: dim }]
      : [{ ...monotony, color: zoneColor }, { ...strain, color: dim }]
  }

  return (
    <div ref={wrapRef} className="mt-3 w-full">
      <svg ref={svgRef} viewBox={`0 0 ${W} ${H}`} width="100%" height={H} className="block overflow-visible" preserveAspectRatio="none" {...handlers}>
        {/* Zone band shading (calm / building / overload). */}
        <rect x={0} y={y(lo)} width={W} height={Math.max(0, y(yMin) - y(lo))} fill={STRAIN_ZONE_COLOR.calm} opacity="0.07" />
        <rect x={0} y={y(hi)} width={W} height={Math.max(0, y(lo) - y(hi))} fill={STRAIN_ZONE_COLOR.building} opacity="0.08" />
        <rect x={0} y={y(yMax)} width={W} height={Math.max(0, y(hi) - y(yMax))} fill={STRAIN_ZONE_COLOR.overload} opacity="0.08" />
        <line x1={0} y1={y(lo)} x2={W} y2={y(lo)} stroke={STRAIN_ZONE_COLOR.building} strokeWidth="1" opacity="0.4" strokeDasharray="3 3" />
        <line x1={0} y1={y(hi)} x2={W} y2={y(hi)} stroke={STRAIN_ZONE_COLOR.overload} strokeWidth="1" opacity="0.4" strokeDasharray="3 3" />
        {/* In-band zone labels (Endurance-detail pattern) — current zone
            stronger. Skip a label if its band is too short to fit. */}
        {([
          { id: 'overload', top: y(yMax), bottom: y(hi) },
          { id: 'building', top: y(hi), bottom: y(lo) },
          { id: 'calm', top: y(lo), bottom: y(yMin) },
        ] as { id: StrainZoneId; top: number; bottom: number }[]).map(b =>
          b.bottom - b.top >= 16 ? (
            <text
              key={`zl${b.id}`}
              x={8}
              y={b.top + 12}
              fontSize="10"
              fontWeight={b.id === labelZone ? 700 : 600}
              fill={STRAIN_ZONE_COLOR[b.id]}
              opacity={b.id === labelZone ? 0.95 : 0.6}
            >
              {t(`load.strain.zone.${b.id}`)}
            </text>
          ) : null,
        )}
        {hasForecast && (
          <rect x={x(todayIdx)} y={pad.t} width={W - x(todayIdx)} height={innerH} fill="var(--color-ink)" opacity="0.04" />
        )}
        {runs.map((r, ri) => (
          <path
            key={`r${ri}`}
            d={pathOf(r.from, r.to)}
            fill="none"
            stroke={STRAIN_ZONE_COLOR[r.zone]}
            strokeWidth="2.2"
            strokeLinejoin="round"
            // Round caps at this width would fill the gaps between the dashes.
            strokeLinecap={r.forecast ? 'butt' : 'round'}
            strokeDasharray={r.forecast ? '4 3' : undefined}
            opacity={r.forecast ? 0.9 : 1}
          />
        ))}
        {hasForecast && (
          <>
            <line x1={x(todayIdx)} y1={pad.t} x2={x(todayIdx)} y2={H - pad.b} stroke="var(--color-ink-dim)" strokeWidth="1" strokeDasharray="3 3" opacity="0.55" />
            <text x={x(todayIdx) + (badgeLeft ? -4 : 4)} y={pad.t + 8} fontSize="9" fontWeight="600" letterSpacing="0.6" fill="var(--color-ink-dim)" textAnchor={badgeLeft ? 'end' : 'start'}>
              {t('common.today_badge')}
            </text>
          </>
        )}
        <circle cx={x(todayIdx)} cy={y(vals[todayIdx])} r="4" fill={STRAIN_ZONE_COLOR[data.current.zone]} stroke="#fff" strokeWidth="1.8" />
        {labelIdx.map(i => (
          <text key={`x${i}`} x={N === 1 ? x(i) : i === 0 ? 0 : i === N - 1 ? W : x(i)} y={H - 8} fontSize="10" fill="var(--color-ink-dim)" textAnchor={i === 0 ? 'start' : i === N - 1 ? 'end' : 'middle'} fontWeight="500">
            {fmtMD(points[i].date, lang)}
          </text>
        ))}
        <rect x={0} y={pad.t} width={W} height={innerH} fill="transparent" style={{ cursor: 'crosshair' }} />
        <ChartScrubLine
          idx={scrubIdx}
          dateLabel={scrubIdx != null && scrubIdx > todayIdx ? `${scrubDate} · ${t('load.strain.forecast_scrub')}` : scrubDate}
          items={scrubItems}
          x={x}
          padT={pad.t}
          innerH={innerH}
          W={W}
          padR={0}
        />
      </svg>
    </div>
  )
}
