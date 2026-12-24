/**
 * The ten dashboard tiles, finished. Drop in as-is.
 *
 * Rules these encode, so they can't drift again:
 *  - Content is TOP-LEFT aligned. Nothing is centred. Centring is what made the
 *    last three renders look like a settings form instead of an instrument panel.
 *  - Labels are <SectionLabel> (mono caps). Values are mono, tabular. Prose and
 *    the one hero numeral are serif italic via their type roles.
 *  - Every colour is a token from `v`. No literal hex anywhere in this file.
 *  - Heights come from the parent layout (TILE-CONTRACT.md), never from content.
 */
import React from 'react';
import { createPortal } from 'react-dom';
import { Tile, TileHeading, SectionLabel, Row, Rule, v, type, tnum, fmt, fmtInt, fmtTime, fmtHour, s, fs, decimate } from './primitives';
import type { DashboardData } from './types';
import { pathFor, ledgerGrid } from '../utils/gauges';
import WheelBarometer, { ZONE_BANDS, MIN_INHG, MAX_INHG, activeZone } from '../components/charts/WheelBarometer';
import WindRoseDial from '../components/charts/WindRoseDial';

/* ───────────────────────────────────────────────────── 1. hero temperature */

export const HeroTemperatureTile: React.FC<{ d: DashboardData; style?: React.CSSProperties }> = ({ d, style }) => (
  <Tile id="outside-temp" style={style}>
    <SectionLabel>Outside air</SectionLabel>
    {/* baseline-aligned value + unit; unit is the display role at 36px, not a caption */}
    <div style={{ display: 'flex', alignItems: 'baseline', gap: s(6), marginTop: s(-6) }}>
      <span style={{ ...type('display'), ...tnum, color: v.text, lineHeight: 0.88 }}>
        {fmt(d.outside.tempF)}
      </span>
      <span style={{ ...type('display', fs(36)), color: v.accent }}>
        °F
      </span>
    </div>

    {/* Humidity sits with the temperature — both are primary sensor
        readings, and the pair states what the outside air is doing
        without borrowing space from the derived block (Design v44). */}
    {d.outside.humidityPct != null && (
      <div style={{ display: 'flex', alignItems: 'baseline', gap: s(8), paddingTop: s(11), marginTop: s(4), borderTop: `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}` }}>
        <span style={{ ...type('mono', fs(27)), ...tnum, color: v.text, lineHeight: 1, letterSpacing: '-0.5px' }}>
          {fmt(d.outside.humidityPct, 0)}
        </span>
        <SectionLabel>% RH</SectionLabel>
      </div>
    )}

    {/* Verdict + Zambretti label + H/L chips anchor to the column
        foot with margin-top: auto so the space between humidity and
        the verdict absorbs any leftover column height. */}
    <div style={{ display: 'flex', flexDirection: 'column', gap: s(5), marginTop: 'auto' }}>
      {d.forecast.zambretti && (
        <div style={{ ...type('title'), color: v.text, lineHeight: 1.25, textWrap: 'pretty' }}>
          {d.forecast.zambretti}
        </div>
      )}
      <SectionLabel>
        Zambretti{d.forecast.confidencePct != null && ` · ${Math.round(d.forecast.confidencePct)}% confidence`}
      </SectionLabel>

      {/* high/low chips sit directly under the confidence label. flexShrink:0 and
          NO overflow clip — an earlier overflow:hidden here sliced the chips in
          half rather than fitting them. Each chip truncates its own timestamp
          instead. */}
      <div style={{ display: 'flex', gap: s(8), marginTop: s(2), minWidth: 0, flexShrink: 0 }}>
        <Chip label="High" value={fmt(d.outside.highF, 1, '°')} at={d.outside.highAt} tone={v.danger} />
        <Chip label="Low" value={fmt(d.outside.lowF, 1, '°')} at={d.outside.lowAt} tone={v.sky} />
      </div>
    </div>
  </Tile>
);

const Chip: React.FC<{ label: string; value: string; at?: string | null; tone: string }> = ({ label, value, at, tone }) => (
  <span
    style={{
      ...type('mono'),
      ...tnum,
      display: 'inline-flex',
      alignItems: 'baseline',
      gap: s(6),
      padding: `${s(3)} ${s(8)}`,
      color: tone,
      border: `1px solid ${v.ruleHair}`,
      borderRadius: 'var(--radius-control, 0px)',
      whiteSpace: 'nowrap',
      minWidth: 0,
      textOverflow: 'ellipsis',
    }}
  >
    <span style={{ ...type('sectionLabel'), color: v.textSecondary }}>{label}</span>
    {value}
    {at && <span style={{ color: v.textMuted }}>{fmtTime(at)}</span>}
  </span>
);

/* ────────────────────────────────────────────────── 2. derived conditions */

export const DerivedConditionsTile: React.FC<{ d: DashboardData; style?: React.CSSProperties; compact?: boolean }> = ({ d, style, compact }) => (
  <Tile id="derived-conditions" style={style}>
    {/* Heading and provenance stack in compact so the heading gets
        its own line and the FROM line sits below at left-align — the
        two-column row wrapped into two four-line ladders at 328 px. */}
    <TileHeading style={{ display: 'flex', flexDirection: compact ? 'column' : 'row', alignItems: compact ? 'flex-start' : 'baseline', justifyContent: 'space-between', gap: compact ? s(4) : s(12), minWidth: 0 }}>
      <span>Derived conditions</span>
      <span style={{ ...type('sectionLabel'), ...tnum, color: v.textSecondary, minWidth: 0, textAlign: compact ? 'left' : 'right' }}>
        FROM {fmt(d.outside.tempF, 1)} °F / {fmt(d.outside.humidityPct, 0)} %
      </span>
    </TileHeading>
    <div>
      <Row label="Feels like" value={fmt(d.outside.feelsLikeF, 1, ' °F')} />
      <Row label="Heat index" value={fmt(d.outside.heatIndexF, 1, ' °F')} />
      <Row label="Dew point" value={fmt(d.outside.dewPointF, 1, ' °F')} valueColor={v.sky} />
      <Row label="Wind chill" value={fmt(d.outside.windChillF, 1, ' °F')} />
      <Row label="Theta-e" value={fmt(d.outside.thetaEK, 1, ' K')} last />
    </div>
  </Tile>
);

/* ─────────────────────────────────────────────────────── 3. history chart */

const CHART_W = 700;
const CHART_H = 196;

export const HistoryChartTile: React.FC<{ d: DashboardData; style?: React.CSSProperties; compact?: boolean }> = ({ d, style, compact }) => {
  // Bin to ~600 points before drawing.  Over-plotting a ~2000px trace
  // with 8,000+ raw samples of 0.1 °F resolution renders as a
  // staircase; averaging into pixel-width bins keeps the shape and
  // removes the artefact.  See ``decimate`` in primitives.tsx.
  const temps = decimate(d.history.tempF).filter((n): n is number => n != null);
  const dews = decimate(d.history.dewPointF).filter((n): n is number => n != null);
  if (!temps.length) {
    return (
      <Tile id="history-chart" style={style}>
        <TileHeading>Temperature &amp; dew point, 24 hours</TileHeading>
        <Empty>No history yet</Empty>
      </Tile>
    );
  }

  // ⚠ Domain spans BOTH series, then pads. Computing it from temperature alone is
  // what pushed the dew-point line off the bottom of the plot.
  const all = [...temps, ...dews];
  const pad = Math.max(2, (Math.max(...all) - Math.min(...all)) * 0.12);
  const lo = Math.min(...all) - pad;
  const hi = Math.max(...all) + pad;

  const t = pathFor(temps, 0, CHART_W, 6, CHART_H - 6, lo, hi);
  const dew = dews.length ? pathFor(dews, 0, CHART_W, 6, CHART_H - 6, lo, hi) : null;
  const grid = ledgerGrid(CHART_W, CHART_H);

  return (
    <Tile id="history-chart" style={style}>
      {/* Heading serif italic; range line mono.  Stack in compact so
          the four-line ladder wrap at 328 px goes flat instead. */}
      <TileHeading style={{ display: 'flex', flexDirection: compact ? 'column' : 'row', alignItems: compact ? 'flex-start' : 'baseline', justifyContent: 'space-between', gap: compact ? s(4) : s(16) }}>
        <span>Temperature &amp; dew point, 24 hours</span>
        <span style={{ ...type('mono'), ...tnum, color: v.textSecondary }}>
          {fmt(Math.min(...temps))}–{fmt(Math.max(...temps))} °F
          {d.history.avgTempF != null && ` · avg ${fmt(d.history.avgTempF)}°`}
          {d.history.sampleCount != null && ` · ${fmtInt(d.history.sampleCount)} samples`}
        </span>
      </TileHeading>

      <div style={{ background: v.chart.surface, flex: 1, minHeight: 0 }}>
        <svg
          viewBox={`0 0 ${CHART_W} ${CHART_H}`}
          preserveAspectRatio="none"
          style={{ display: 'block', width: '100%', height: '100%' }}
        >
          {grid.hRules.map((g, i) => (
            <line key={`h${i}`} x1={0} y1={g.y} x2={CHART_W} y2={g.y}
                  stroke={g.op > 0.25 ? v.chart.gridMajor : v.chart.gridMinor} strokeWidth={0.6} />
          ))}
          {grid.vRules.map((g, i) => (
            <line key={`v${i}`} x1={g.x} y1={0} x2={g.x} y2={CHART_H}
                  stroke={g.op > 0.1 ? v.chart.gridMajor : v.chart.gridMinor} strokeWidth={0.4} />
          ))}

          {/* dew point: solid, secondary trace colour. Not dashed, not saturated.
              ``vectorEffect="non-scaling-stroke"`` on every path here — the SVG
              uses ``preserveAspectRatio="none"`` and scales x ~3× more than y, so
              without it a stroke draws ~3× thicker horizontally than vertically. */}
          {dew && <path d={dew.line} fill="none" stroke={v.chart.traceSecondary} strokeWidth={1.6} strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" />}

          {/* temperature drawn twice — ink shadow under accent. This doubling is
              what makes it read as ink on paper rather than a line on a screen. */}
          <path d={t.line} fill="none" stroke={v.chart.traceShadow} strokeWidth={2.4} strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" />
          <path d={t.line} fill="none" stroke={v.chart.trace} strokeWidth={1.8} strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" />

          <circle cx={t.last.x} cy={t.last.y} r={3.5} fill={v.chart.surface} stroke={v.chart.trace} strokeWidth={1.8} />
        </svg>
      </div>

      {/* Five relative labels. Not eleven absolute datetimes. */}
      <div style={{ display: 'flex', justifyContent: 'space-between', ...type('sectionLabel'), color: v.chart.axis }}>
        <span>−24h</span><span>−18</span><span>−12</span><span>−6</span><span>now</span>
      </div>
    </Tile>
  );
};

/* ─────────────────────────────────────────────────────────── 4. barometer */

export const BarometerTile: React.FC<{ d: DashboardData; style?: React.CSSProperties; compact?: boolean }> = ({ d, style, compact }) => {
  // Dial size dropped 260 → 210 in Design v43 to make room for the
  // zone strip below.  Numerals + zone words no longer share the
  // plate — words leave for the strip; three numerals remain on
  // the dial in pockets the needle sweep cannot reach.
  //
  // ``compact`` (v55 §5, applied below the divider on phone): drop
  // the wheel, drop the zone strip word band.  A 210 px dial and a
  // 5-cell strip both overflow the 328 px content column; §5's
  // replacement is a large mono figure + a mono `H / L / zone`
  // line, matching the above-divider treatment.
  const size = 210;
  const trend = d.barometer.trendInHgPer3h;
  const arrow = trend == null ? '' : trend > 0.005 ? '↑ rising' : trend < -0.005 ? '↓ falling' : '→ steady';
  const zone = activeZone(d.barometer.inHg);
  // Honor the user's unit choice from station_config.  Values on
  // ``d.barometer`` are always both ``inHg`` and ``hPa``; the choice
  // decides which one leads the readout.  Trend gets unit-converted
  // via 33.8639 hPa/inHg so the "in / 3h" annotation matches.
  const pu = d.units.pressure;
  const main = pu === 'hPa' ? d.barometer.hPa : d.barometer.inHg;
  const mainDigits = pu === 'hPa' ? 1 : 2;
  const trendConverted = trend == null ? null : pu === 'hPa' ? trend * 33.8639 : trend;
  const trendDigits = pu === 'hPa' ? 1 : 3;
  const trendUnit = pu === 'hPa' ? 'hPa' : 'in';
  const trendEpsilon = pu === 'hPa' ? 0.5 : 0.005;

  return (
    <Tile id="barometer" style={style}>
      <div style={{ display: 'flex', alignItems: 'center', gap: s(10), flex: 1, minHeight: 0 }}>
        {/* Container-fill wrapper (Design v43 step 6): tile owns
            physical size in ``s()`` units (viewport-scaled); the
            instrument fills 100 % of the slot and rebuilds via
            ResizeObserver when the wrapper changes size.  Kills the
            raw-pixel gap that made the dial drift from the tile at
            other viewport heights.  Suppressed in ``compact``
            (v55 §5): no radial instrument at phone width. */}
        {!compact && (
          <div style={{ width: s(size), aspectRatio: '1', flexShrink: 0 }}>
            <WheelBarometer
              inHg={d.barometer.inHg}
              trendInHgPer3h={d.barometer.trendInHgPer3h}
              size={size}
            />
          </div>
        )}

        <div style={{ display: 'flex', flexDirection: 'column', gap: s(5), minWidth: 0, flex: 1 }}>
          <div style={{ ...type('title'), color: v.text }}>Barometer</div>
          <div style={{ display: 'flex', alignItems: 'baseline', gap: s(6) }}>
            <span style={{ ...type('mono', fs(34)), ...tnum, color: v.text, lineHeight: 1 }}>
              {fmt(main, mainDigits)}
            </span>
            <SectionLabel>{pu}</SectionLabel>
          </div>
          <SectionLabel color={v.accent}>
            {arrow}
            {trendConverted != null &&
              Math.abs(trendConverted) >= trendEpsilon &&
              ` · ${trendConverted > 0 ? '+' : ''}${trendConverted.toFixed(trendDigits)} ${trendUnit} / 3h`}
          </SectionLabel>
          {/* Sub-line + today's H/L, Design v43.  Zone name lives on
              the dial + strip; the readout drops it to avoid
              triplicating the same word.  Sub-line shows the OTHER
              unit as context (``hPa · sea-level`` when inHg leads,
              ``inHg · station`` when hPa leads).  H / L values track
              the user's unit choice; conversion uses 33.8639
              hPa/inHg since the raw fields are inHg. */}
          <div style={{ marginTop: 'auto', paddingTop: s(9), borderTop: `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}`, display: 'flex', flexDirection: 'column', gap: s(7) }}>
            {/* No "other unit" sub-line — the user picked their unit
                in Settings, and printing the alternate is exactly the
                mixing-units complaint that motivated the pressure
                switch.  Main figure + H/L already carry the reading;
                anyone who wants both toggles ``pressure_unit``. */}
            <div style={{ ...type('mono', fs(11)), ...tnum, color: v.text, whiteSpace: 'nowrap', letterSpacing: '0.6px' }}>
              H {fmt(
                pu === 'hPa' && d.barometer.todayHigh != null
                  ? d.barometer.todayHigh * 33.8639
                  : d.barometer.todayHigh,
                mainDigits,
              )}{' '}
              <span style={{ color: v.textSecondary }}>{fmtTime(d.barometer.todayHighAt)}</span>
              {'  '}L {fmt(
                pu === 'hPa' && d.barometer.todayLow != null
                  ? d.barometer.todayLow * 33.8639
                  : d.barometer.todayLow,
                mainDigits,
              )}{' '}
              <span style={{ color: v.textSecondary }}>{fmtTime(d.barometer.todayLowAt)}</span>
            </div>
          </div>
        </div>
      </div>

      {/* Zone strip — full tile width, five cells, columns weighted
          by each zone's share of the 2.5-inHg range so the strip is
          a legend AND an unrolled scale.  Active cell picks up the
          copper wash + a 2 px copper rule on its top edge
          overlapping the strip's 1 px separator.  Design v43.
          Suppressed in ``compact``: the strip's 5 words overflow a
          328 px column (v55 shot 5: ``FAIR`` and ``SET FAIR``
          collide).  Compact prints the active zone name on the H/L
          line beneath the number instead. */}
      {!compact && (
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: ZONE_BANDS.map(
              (b) => `${((b.to - b.from) / (MAX_INHG - MIN_INHG)).toFixed(3)}fr`,
            ).join(' '),
            borderTop: `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}`,
            marginTop: s(8),
          }}
        >
          {ZONE_BANDS.map((b, i) => {
            const isActive = zone?.label === b.label;
            return (
              <div
                key={b.label}
                style={{
                  ...type('sectionLabel'),
                  padding: `${s(6)} 0`,
                  textAlign: 'center',
                  color: isActive ? v.accent : v.textSecondary,
                  opacity: isActive ? 1 : 0.55,
                  background: isActive
                    ? `color-mix(in oklab, var(--color-accent) 8%, transparent)`
                    : 'transparent',
                  borderTop: isActive
                    ? `2px solid var(--color-accent)`
                    : 'none',
                  marginTop: isActive ? '-2px' : 0,
                  borderLeft: i === 0 ? 'none' : `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}`,
                }}
              >
                {b.label}
              </div>
            );
          })}
        </div>
      )}
      {compact && zone && (
        <div
          style={{
            ...type('sectionLabel'),
            color: v.accent,
            paddingTop: s(6),
          }}
        >
          {zone.label}
        </div>
      )}
    </Tile>
  );
};

/* ────────────────────────────────────────────────────────────────── 5. wind */

export const WindTile: React.FC<{ d: DashboardData; style?: React.CSSProperties; compact?: boolean }> = ({ d, style, compact }) => {
  const SIZE = 250;

  return (
    <Tile id="wind" style={style}>
      {/* Compass first, title inside the readout column — same pattern as the
          barometer.  Design v35 T3 swapped the SVG compass + rosePetals +
          needle for the Highcharts WindRoseDial; the readout column
          below is unchanged.
          ``compact`` (v55 §5): drop the rose dial.  Its 250 px width
          plus the rose N/E/S/W labels' external padding push past
          the 328 px content column, and the S label lands under the
          next tile's heading (v55 shot 4). */}
      <div style={{ display: 'flex', alignItems: 'center', gap: s(10), flex: 1, minHeight: 0 }}>
        {!compact && (
          <WindRoseDial
            roseWeights={d.wind.roseWeights}
            directionDeg={d.wind.directionDeg}
            speedMph={d.wind.speedMph}
            size={SIZE}
          />
        )}

        <div style={{ display: 'flex', flexDirection: 'column', gap: s(5), minWidth: 0, flex: 1 }}>
          <div style={{ ...type('title'), color: v.text }}>Wind</div>
          <div style={{ display: 'flex', alignItems: 'baseline', gap: s(6) }}>
            <span style={{ ...type('mono', fs(34)), ...tnum, color: v.text, lineHeight: 1 }}>
              {fmt(d.wind.speedMph, 0)}
            </span>
            <SectionLabel>mph {d.wind.directionLabel ?? ''}</SectionLabel>
          </div>
          {/* Direction detail + peak/gust, mirrors the barometer
              right column: one mono sub-line in secondary ink for
              context, one mono line with values in primary and
              times/units in secondary for hierarchy. */}
          <div style={{ marginTop: 'auto', paddingTop: s(9), borderTop: `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}`, display: 'flex', flexDirection: 'column', gap: s(7) }}>
            {(d.wind.directionLabel || d.wind.directionDeg != null) && (
              <div style={{ ...type('mono', fs(11)), ...tnum, color: v.textSecondary, letterSpacing: '0.4px' }}>
                {d.wind.directionLabel && (COMPASS_NAME[d.wind.directionLabel] ?? d.wind.directionLabel)}
                {d.wind.directionLabel && d.wind.directionDeg != null && ' · '}
                {d.wind.directionDeg != null && `${Math.round(d.wind.directionDeg)}°`}
              </div>
            )}
            {(d.wind.peakMph != null || d.wind.gustMph != null) && (
              <div style={{ ...type('mono', fs(11)), ...tnum, color: v.text, whiteSpace: 'nowrap', letterSpacing: '0.6px' }}>
                {d.wind.peakMph != null && (
                  <>
                    Peak {fmt(d.wind.peakMph, 0)}{' '}
                    {d.wind.peakAt && (
                      <span style={{ color: v.textSecondary }}>{fmtTime(d.wind.peakAt)}</span>
                    )}
                  </>
                )}
                {d.wind.peakMph != null && d.wind.gustMph != null && '  '}
                {d.wind.gustMph != null && <>Gust {fmt(d.wind.gustMph, 0)}</>}
              </div>
            )}
          </div>
        </div>
      </div>
    </Tile>
  );
};

/** Full compass names for the log's prose line.  Exported so the
 *  Agriculture drift-risk tile can render the same expanded label
 *  under the same style contract without duplicating the table. */
export const COMPASS_NAME: Record<string, string> = {
  N: 'North', NNE: 'North-northeast', NE: 'Northeast', ENE: 'East-northeast',
  E: 'East', ESE: 'East-southeast', SE: 'Southeast', SSE: 'South-southeast',
  S: 'South', SSW: 'South-southwest', SW: 'Southwest', WSW: 'West-southwest',
  W: 'West', WNW: 'West-northwest', NW: 'Northwest', NNW: 'North-northwest',
};

/* ────────────────────────────────────────────────────────────────── 6. rain */

/* Year figure carries provenance when it's an archive-derived
   recomputation — Design v41.  The banner in Settings explains the
   situation once; the inline label explains the number every time
   someone reads it, which is where ``0.21 in`` was suspicious for
   three rounds. */
const rainYearValue = (d: DashboardData): string =>
  fmt(d.rain.yearIn, 2, ' in') + (d.rain.yearSource === 'archive' ? ' (archive)' : '');

/* A wall display left with the detail open would hide the tile beneath
   it indefinitely; nobody is there to dismiss it. */
const RAIN_DETAIL_AUTO_CLOSE_MS = 30_000;

/**
 * The tile shows a fixed three rows so its height never depends on which
 * totals the station reports — the dashboards are fixed-size and do not
 * scroll.  Everything else lives in the "All totals" detail.
 */
export const RainTile: React.FC<{ d: DashboardData; title?: string; style?: React.CSSProperties }> = ({ d, title = 'Rain', style }) => {
  const [anchor, setAnchor] = React.useState<{ tile: Element; rect: DOMRect; scale: React.CSSProperties } | null>(null);
  const tileRef = React.useRef<HTMLDivElement>(null);
  const detailRef = React.useRef<HTMLDivElement>(null);
  const detailId = React.useId();
  const open = anchor != null;

  React.useEffect(() => {
    if (!open) return;
    const close = () => setAnchor(null);
    // The tablet and phone shells scroll internally; follow the tile.
    const follow = () => setAnchor(a => a && { ...a, rect: a.tile.getBoundingClientRect() });
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') close(); };
    const onPointer = (e: PointerEvent) => {
      const t = e.target as Node;
      if (!detailRef.current?.contains(t) && !tileRef.current?.contains(t)) close();
    };
    const timer = setTimeout(close, RAIN_DETAIL_AUTO_CLOSE_MS);
    window.addEventListener('keydown', onKey);
    window.addEventListener('pointerdown', onPointer);
    window.addEventListener('resize', close);
    window.addEventListener('scroll', follow, true);
    return () => {
      clearTimeout(timer);
      window.removeEventListener('keydown', onKey);
      window.removeEventListener('pointerdown', onPointer);
      window.removeEventListener('resize', close);
      window.removeEventListener('scroll', follow, true);
    };
  }, [open]);

  const toggle = () => {
    const tile = tileRef.current?.closest('[data-tile-id]');
    if (anchor || !tile) { setAnchor(null); return; }
    // The detail is portalled to <body> (a themed tile's backdrop-filter
    // would otherwise become the containing block for position: fixed),
    // so it carries the persona's scale units over by value.
    const cs = getComputedStyle(tile);
    setAnchor({
      tile,
      rect: tile.getBoundingClientRect(),
      scale: {
        ['--k' as string]: cs.getPropertyValue('--k'),
        ['--kt' as string]: cs.getPropertyValue('--kt'),
      },
    });
  };

  return (
    <Tile id="rain" style={style}>
      <div ref={tileRef} style={{ display: 'contents' }}>
        <TileHeading style={{ display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', gap: s(8) }}>
          <span>{title}</span>
          <button
            type="button"
            onClick={toggle}
            aria-expanded={open}
            aria-controls={detailId}
            style={{
              ...type('sectionLabel'),
              color: v.accent,
              background: 'none',
              border: 'none',
              padding: 0,
              cursor: 'pointer',
            }}
          >
            All totals {open ? '▴' : '▾'}
          </button>
        </TileHeading>
        <div style={{ display: 'flex', alignItems: 'baseline', gap: s(8) }}>
          <span style={{ ...type('mono', fs(30)), ...tnum, color: v.sky, lineHeight: 1 }}>
            {fmt(d.rain.rateInPerHr, 2)}
          </span>
          <SectionLabel>in/hr</SectionLabel>
          <SectionLabel style={{ marginLeft: 'auto' }}>
            {(d.rain.rateInPerHr ?? 0) > 0 ? 'Raining' : 'Not raining'}
          </SectionLabel>
        </div>
        <div style={{ marginTop: 'auto' }}>
          <Row label="Today" value={fmt(d.rain.todayIn, 2, ' in')} />
          <Row label="Yesterday" value={fmt(d.rain.yesterdayIn, 2, ' in')} />
          <Row label="Year" value={rainYearValue(d)} last />
        </div>
      </div>
      {anchor && createPortal(
        <div
          ref={detailRef}
          id={detailId}
          role="dialog"
          aria-label={`${title}: all totals`}
          data-rain-detail
          style={{
            // Bottom-anchored to the tile and growing upward: the tile
            // sits low on every layout.
            ...anchor.scale,
            position: 'fixed',
            left: anchor.rect.left,
            width: anchor.rect.width,
            bottom: window.innerHeight - anchor.rect.bottom,
            zIndex: 20,
            boxSizing: 'border-box',
            padding: s(14),
            background: v.bg,
            border: `${v.ruleWidth} solid ${v.rule}`,
            borderRadius: v.radiusCard,
            boxShadow: '0 6px 24px rgba(0,0,0,0.25)',
          }}
        >
          <TileHeading>{title} · all totals</TileHeading>
          <Row label="Rate" value={fmt(d.rain.rateInPerHr, 2, ' in/hr')} />
          {d.rain.lastHourIn != null && <Row label="Last hour" value={fmt(d.rain.lastHourIn, 2, ' in')} />}
          {d.rain.last24hIn != null && <Row label="Last 24 h" value={fmt(d.rain.last24hIn, 2, ' in')} />}
          <Row label="Today" value={fmt(d.rain.todayIn, 2, ' in')} />
          <Row label="Yesterday" value={fmt(d.rain.yesterdayIn, 2, ' in')} />
          {d.rain.stormIn != null && <Row label="Storm" value={fmt(d.rain.stormIn, 2, ' in')} />}
          <Row label="Week" value={fmt(d.rain.weekIn, 2, ' in')} />
          {d.rain.monthIn != null && <Row label="Month" value={fmt(d.rain.monthIn, 2, ' in')} />}
          <Row label="Year" value={rainYearValue(d)} last />
        </div>,
        document.body,
      )}
    </Tile>
  );
};

/* ──────────────────────────────────────────────────────────── 7. solar & uv */

export const SolarUvTile: React.FC<{ d: DashboardData; style?: React.CSSProperties; compact?: boolean }> = ({ d, style, compact }) => (
  <Tile id="solar-uv" style={style}>
    <TileHeading>Sun &amp; water</TileHeading>
    <div style={{ display: 'flex', alignItems: 'baseline', gap: s(8) }}>
      {/* Solar irradiance is a stat, not a headline figure — §4 caps
          non-hero numbers at mono row size.  Desktop keeps 30 px for
          visual anchor of the tile; compact tucks to 15. */}
      <span style={{ ...type('mono', fs(compact ? 15 : 30)), ...tnum, color: v.warning, lineHeight: 1 }}>
        {fmtInt(d.solar.wm2)}
      </span>
      <SectionLabel>W/m²</SectionLabel>
      <span style={{ ...type('mono'), ...tnum, color: v.textSecondary, marginLeft: 'auto' }}>
        UV {fmt(d.solar.uvIndex)}
      </span>
    </div>
    <div style={{ marginTop: 'auto' }}>
      <Row label="Energy today" value={fmt(d.solar.energyMJ, 2, ' MJ/m²')} />
      <Row label="Evapotranspiration" value={fmt(d.solar.etIn, 3, ' in')} last />
    </div>
  </Tile>
);

/* ─────────────────────────────────────────────────────────────── 8. almanac */

export const AlmanacTile: React.FC<{ d: DashboardData; style?: React.CSSProperties }> = ({ d, style }) => (
  <Tile id="almanac" style={style}>
    <TileHeading>Almanac for today</TileHeading>
    {/* Three rows. Station diagnostics are their own tile — don't merge them here. */}
    <div>
      <Row label="Sunrise / sunset" value={`${d.almanac.sunrise ?? '—'} · ${d.almanac.sunset ?? '—'}`} />
      <Row
        label="Day length"
        value={
          <>
            {d.almanac.dayLength ?? '—'}
            {d.almanac.dayLengthDelta && (
              /* Neutral ink — days shortening in late August is the
                 calendar, not a fault.  Red on this page means
                 station health.  The ``-`` sign already carries
                 direction.  Design v50 §7. */
              <span style={{ color: v.textSecondary }}> {d.almanac.dayLengthDelta}</span>
            )}
          </>
        }
      />
      <Row
        label="Moon"
        value={`${d.almanac.moonPhase ?? '—'}${d.almanac.moonIlluminationPct != null ? ` ${Math.round(d.almanac.moonIlluminationPct)}%` : ''}`}
        last
      />
    </div>
  </Tile>
);

/* ────────────────────────────────────────────────────── 9. rainfall by hour */

/**
 * 1d labels this axis '24h ago · <peak> in peak, <time> · now' — three marks, not
 * six hour ticks. Set `relativeAxis` false for the 12a/4a/8a… form.
 */
export const RainfallByHourTile: React.FC<{ d: DashboardData; relativeAxis?: boolean; style?: React.CSSProperties; compact?: boolean }> = ({ d, relativeAxis = true, style, compact }) => {
  const bars = d.rain.hourlyIn ?? [];
  // rawMax is the actual peak-hour total, used for every label.
  // scaleMax carries a floor so the SVG never divides by zero — but
  // only the SVG sees it; earlier code shared one ``max`` between
  // both jobs, which pinned the peak label to a hard-coded 0.05 in
  // on any dry day.
  const rawMax = Math.max(0, ...bars.map((b) => b?.in ?? 0));
  const scaleMax = Math.max(0.05, rawMax);
  // Peak label reads from the bar's ISO ``at`` so it prints the
  // browser's local clock hour — the index-as-clock formula this
  // replaced was rotated four hours against its own axis in any
  // non-UTC zone (Design v51).
  const peakIdx = rawMax > 0 ? bars.findIndex((b) => (b?.in ?? 0) === rawMax) : -1;
  const peakLabel = peakIdx < 0 ? null : fmtHour(bars[peakIdx]?.at);
  const W = 700, H = 74;

  return (
    <Tile id="rainfall-hourly" style={style}>
      <TileHeading style={{ display: 'flex', flexDirection: compact ? 'column' : 'row', alignItems: compact ? 'flex-start' : 'baseline', justifyContent: 'space-between', gap: compact ? s(4) : undefined }}>
        <span>Rainfall by hour</span>
        <span style={{ ...type('mono'), ...tnum, color: v.textSecondary }}>
          {fmt(d.rain.todayIn, 2)} in today · peak {fmt(rawMax, 2)} in/hr
        </span>
      </TileHeading>
      {/* Always render the 24 slots. An empty axis reads as "no rain today";
          an empty tile reads as broken.

          ⚠ preserveAspectRatio="none" stretches EVERYTHING in the viewBox,
          including <text> — with the tile stretched, 10px hour labels rendered
          ~3x oversized and detached from the plot. The axis is therefore HTML
          below the svg, and the svg has a fixed height rather than flex:1. */}
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        style={{ display: 'block', width: '100%', height: H, flexShrink: 0 }}
      >
        {Array.from({ length: 24 }, (_, i) => {
          const val = bars[i]?.in ?? 0;
          const h = val > 0 ? Math.max(2, (val / scaleMax) * (H - 8)) : 0;
          const w = W / 24;
          return <rect key={i} x={i * w + 2} y={H - h} width={w - 4} height={h} fill={v.chart.rain} />;
        })}
        <line x1={0} y1={H - 0.4} x2={W} y2={H - 0.4} stroke={v.rule} strokeWidth={0.8} />
      </svg>
      <div style={{ display: 'flex', ...type('sectionLabel'), color: v.chart.axis }}>
        {relativeAxis ? (
          <>
            <span style={{ flex: 1, textAlign: 'left' }}>24h ago</span>
            <span style={{ flex: 2, textAlign: 'center' }}>
              {rawMax > 0.001 ? `${fmt(rawMax, 2)} in peak${peakLabel ? `, ${peakLabel}` : ''}` : 'no rain recorded'}
            </span>
            <span style={{ flex: 1, textAlign: 'right' }}>now</span>
          </>
        ) : (
          /* Ticks at every 4th bar, labelled from the bar's own
             ``at`` — Design v51.  The old ``k*4`` formula assumed
             index N meant local hour N, which was only ever true in
             UTC; here we let ``fmtHour`` zone the actual instant. */
          Array.from({ length: 6 }, (_, k) => (
            <span key={k} style={{ flex: 1, textAlign: k === 0 ? 'left' : 'center' }}>
              {fmtHour(bars[k * 4]?.at)}
            </span>
          ))
        )}
      </div>
    </Tile>
  );
};

/* ──────────────────────────────────────────────────────── 10. station status */

export const StationStatusTile: React.FC<{ d: DashboardData; style?: React.CSSProperties }> = ({ d, style }) => {
  // Named ``stn`` so it doesn't shadow the ``s(n)`` scale helper.
  const stn = d.station;
  const items: [string, React.ReactNode][] = [
    ['Console', `${stn.console} ${stn.model}`],
    ['Firmware', stn.firmware],
    ['Transmitters', <span style={{ color: stn.transmittersOk ? v.success : v.danger }}>{stn.transmittersOk ? 'ok' : 'fault'}</span>],
    ['Battery', fmt(stn.batteryVolts, 2, ' V')],
    ['CRC / timeouts', `${stn.crcErrors} / ${stn.timeouts}`],
    ['Archive', fmtInt(stn.archiveRecords, ' records')],
  ];

  return (
    <Tile id="station-status" style={style}>
      <SectionLabel>Station status</SectionLabel>
      <Rule strong />
      {/* A diagnostics STRIP: label + value pairs flowing on two lines, separated
          by rules. Not a 16-field form, and no Sync button — that lives in
          Settings › Station, which is sign-in gated. */}
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: `${s(6)} ${s(18)}`, alignItems: 'baseline' }}>
        {items.map(([label, value]) => (
          <span key={label} style={{ display: 'inline-flex', alignItems: 'baseline', gap: s(6), whiteSpace: 'nowrap' }}>
            <span style={{ ...type('sectionLabel'), color: v.textMuted }}>{label}</span>
            <span style={{ ...type('mono'), ...tnum, color: v.text }}>{value}</span>
          </span>
        ))}
      </div>
      {/* No clock line here — it's in the footer strip, and having both was the
          duplicated 'Clock … last poll …' pair at the foot of the page. */}
    </Tile>
  );
};

const Empty: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <div style={{ ...type('body'), color: v.textMuted, display: 'flex', alignItems: 'center', flex: 1 }}>{children}</div>
);
