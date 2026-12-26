/**
 * Agriculture dashboard — mock 3c (The Mammoth's Log).
 *
 * Measured from the mock DOM. Same primitives, same theme tokens, same scale
 * mechanism as Everyday — only the tile set and the composition differ.
 *
 * Geometry (frame 1600×990, header 60, main padding 22px 28px 20px, gap 16):
 *   title row              46
 *   band A   694 / 604    287     gap 24
 *   band B   3 × 425      478     gap 24
 *   footer                 27
 *   ────────────────────────────
 *   main content          928     ← the scale divisor, NOT 1120
 *
 * ⚠ The Agriculture frame is shorter than Everyday's, so it passes 928 to
 * `scaleVar()`. Reusing Everyday's 1120 would render this layout ~17% small.
 */
import React from 'react';
import {
  v, type, s, st, scaleVar, CONTENT_CAP, SectionLabel, TileHeading, Row, Tile,
  tnum, fmt, fmtInt, fmtTime, fmtHour, fs, mType,
} from './primitives';
import type { DashboardData } from './types';
import { useIsMobile } from '../hooks/useIsMobile';
import { useIsTablet } from '../hooks/useIsTablet';
import { COMPASS_NAME } from './tiles';
import { PersonaFooter } from './PersonaFooter';
import { FullReadoutDivider } from './FullReadoutDivider';
import WindRoseDial from '../components/charts/WindRoseDial';

export const AgricultureDashboard: React.FC<{ d: DashboardData; themeLabel: string }> = ({
  d,
  themeLabel,
}) => {
  // v54 phase 3a: gate the top-half plate at phone width (§6).
  const isMobile = useIsMobile();
  const isTablet = useIsTablet();

  // v54 phase 3c: the phone composition is not a re-scaled desktop.
  // "Can I spray?" is the question you ask holding the phone in the
  // field, so the verdict + a 24 h forecast strip + a drift/water
  // paired row are ALL that's above the divider. The detail tables
  // (water balance, drift 4 h, field & schedule) live below.
  if (isMobile) {
    return <AgricultureMobileShell d={d} themeLabel={themeLabel} />;
  }

  // v54 phase 4a: the 768-1213 middle tier composes the existing
  // tiles into two columns at natural type sizes (§8).  Same "can I
  // spray?" reading order as mobile — verdict, forecast, water,
  // drift, field/schedule — but no divider, no reduced-set/detail
  // split.  Reuses the same desktop tile bodies, just rearranged.
  if (isTablet) {
    return <AgricultureTabletShell d={d} themeLabel={themeLabel} />;
  }

  return (
  <main
    data-dashboard="agriculture"
    style={{
      minWidth: 0,
      overflow: 'hidden',
      // Fill the shell's main area — see EverydayDashboard.
      flex: 1,
      display: 'flex',
      flexDirection: 'column',
    }}
  >
    <div
      style={{
        ...scaleVar(928),
        // Bottom + side paddings in ``st()`` so the footer's
        // left, right and bottom edges match across personas.
        padding: `${s(22)} ${st(30)} ${st(20)}`,
        display: 'flex',
        flexDirection: 'column',
        gap: s(16),
        position: 'relative',
        isolation: 'isolate',
        minWidth: 0,
        boxSizing: 'border-box',
        // Fill the shell main area — see EverydayDashboard.
        flex: 1,
        minHeight: 0,
      }}
    >
      {/* Agriculture's plate — the consent engraving sits behind the
          advisory.  Design v49 §4: clip to the upper band and drop
          opacity to Everyday's 0.09.  Previously the plate ran the
          full height at 0.13 and washed the drift-risk, water-balance
          and field-schedule readouts (v46/v45 removed the tile fills
          that used to hide it).  ``bottom: 50%`` cuts the plate off
          above the lower band; ``contain`` at ``50% 15%`` keeps it
          anchored near the top of that remaining strip. */}
      {/* v54 §6: plate off at phone width. */}
      {!isMobile && (
        <div
          aria-hidden
          style={{
            position: 'absolute',
            top: 0,
            left: 0,
            right: 0,
            bottom: '50%',
            zIndex: -2,
            backgroundImage: 'var(--surface-plate-wide, var(--surface-plate))',
            backgroundSize: 'contain',
            backgroundPosition: '50% 15%',
            backgroundRepeat: 'no-repeat',
            opacity: 0.09,
            filter: 'sepia(0.55) contrast(1.05) saturate(0.9)',
            mixBlendMode: 'multiply',
          }}
        />
      )}

      {/* Content region — see EverydayDashboard for the rationale. */}
      <div
        style={{
          flex: 1,
          minHeight: 0,
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          gap: s(16),
        }}
      >
      {/* ── title row, 46 ─────────────────────────────────────────────────── */}
      <div
        style={{
          display: 'flex',
          alignItems: 'baseline',
          justifyContent: 'space-between',
          gap: s(24),
          paddingBottom: s(8),
          borderBottom: `${v.ruleWidth} solid ${v.rule}`,
          ...CONTENT_CAP,
        }}
      >
        <h2 style={{ ...type('heading'), color: v.text, margin: 0 }}>Spray Advisory</h2>
        <SectionLabel>
          {d.station.name ?? '—'}
          {d.station.elevationFt != null && ` · ${Math.round(d.station.elevationFt)} ft`}
          {' · Open-Meteo hourly'}
        </SectionLabel>
      </div>

      {/* ── band A, 287 ───────────────────────────────────────────────────── */}
      {/* stretch, not start: band A tiles are BORDERED, and a row of boxes at
          unequal heights reads as sloppy — sharing a height lets the tallest
          content set it. Band B below is borderless and uses 'start'.
          flexShrink 0: the explicit minHeight replaces flex's content-size
          floor, so on a short viewport the row shrank under its tiles and
          they overran the band gap into band B. */}
      <div style={{ display: 'grid', gridTemplateColumns: '694fr 604fr', gap: s(24), minHeight: s(287), flexShrink: 0, alignItems: 'stretch', ...CONTENT_CAP }}>
        <SprayVerdictTile d={d} />
        <SprayWindowTile d={d} />
      </div>

      {/* ── band B, 478 ───────────────────────────────────────────────────── */}
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: s(24), minHeight: s(478), alignItems: 'start', ...CONTENT_CAP }}>
        <DriftRiskTile d={d} />
        <WaterBalanceTile d={d} />
        <FieldScheduleTile d={d} />
      </div>
      </div>

      {/* Shared provenance strip — see ``PersonaFooter.tsx``. */}
      <PersonaFooter d={d} themeLabel={themeLabel} />
    </div>
  </main>
  );
};

/**
 * A window is a range of two times. The API hands back
 * '2026-08-16T19:00:00-04:00 – 2026-08-16T20:00:00-04:00' (60 characters), which
 * wraps to two lines and dwarfs its own label. Reduce each end to clock time.
 * Formatting belongs in the adapter; this is the guard.
 */
const fmtRange = (r: string | null | undefined): string => {
  if (!r) return '—';
  const parts = r.split(/\s*[–—-]\s*(?=\d{4}-)/);
  return parts.length === 2 ? `${fmtTime(parts[0])} – ${fmtTime(parts[1])}` : fmtTime(r);
};

/* ──────────────────────────────────────────────────── 1. verdict + checks */

/** Check names from spray_engine.py, in the order the mock lists them. */
const CHECK_ORDER: [string, string][] = [
  ['wind', 'Wind'],
  ['temperature', 'Temperature'],
  ['humidity', 'Humidity'],
  ['rain_free', 'Rain-free'],
];

/**
 * Pass/fail indicator for a check row.
 *
 * ✓ and ✕ set inline at row-value size are thin, light strokes on a paper ground
 * with an engraving behind it — legible in the mock's flat 1600px frame, not on a
 * real display. Set them a size up, at weight 700, in a fixed-width slot so all
 * four align down the column regardless of how long each limit string is.
 */
const CheckMark: React.FC<{ pass: boolean }> = ({ pass }) => (
  <span
    aria-label={pass ? 'passes' : 'fails'}
    style={{
      display: 'inline-block',
      width: s(20),
      marginLeft: s(4),
      textAlign: 'right',
      fontSize: st(17.5),
      fontWeight: 700,
      lineHeight: 1,
      color: pass ? v.success : v.danger,
    }}
  >
    {pass ? '✓' : '✕'}
  </span>
);

const VERDICT_TONE = (verdict: string | null | undefined) =>
  verdict === 'go' ? 'success' : verdict === 'marginal' ? 'warning' : 'danger';

export const SprayVerdictTile: React.FC<{ d: DashboardData }> = ({ d }) => {
  const sp = d.spray;
  // Boxed: band A tiles carry a solid 0.8px rule and 18/20 padding in
  // the mock.  Transparent fill — the rule alone is the container.
  // Band B tiles are open sections with no border, divided by their
  // heading underlines.
  return (
    <Tile
      id="spray-verdict"
      style={{
        border: `${v.ruleHairWidth} solid ${v.ruleHair}`,
        padding: `${s(18)} ${s(20)}`,
        gap: s(12),
      }}
    >
      {/* Product name floats right on the same baseline as the
          verdict kicker below.  Old ``PRODUCT`` label removed —
          Design v49's ``PRODUCT · STATION NOW`` kicker names the
          basis of the verdict; a second bare ``PRODUCT`` label
          just prints the word twice (Design v50 §2). */}
      <div style={{ display: 'flex', alignItems: 'baseline', justifyContent: 'flex-end', gap: s(12) }}>
        <span style={{ ...type('body', fs(12.5)), color: v.text }}>
          {/* The em-dash clause only appears when there IS a category — otherwise
              the line reads 'Fungicide (Protectant) — null'. */}
          {sp?.product
            ? [sp.product.name, sp.product.category].filter(Boolean).join(' — ')
            : '—'}
        </span>
      </div>

      {/* Verdict: serif italic 54px in the semantic colour.
          MARGINAL is the widest state at eight glyphs; the slot is
          pinned to that width so shorter states (GO, NO-GO) don't
          reflow the sentence beside them.  A layout that moves when
          the answer changes reads worse than one that runs slightly
          loose (Design v45 q1). */}
      <div style={{ display: 'flex', alignItems: 'center', gap: s(18) }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: s(4), minWidth: st(240) }}>
          {/* State the basis in the kicker so the reader knows this
              verdict scores live station values — the forecast strip
              on the right carries its own kicker for Open-Meteo
              hourly.  Two labelled instruments that can differ
              honestly, not one screen contradicting itself
              (Design v49 §2). */}
          <SectionLabel>Product · Station now</SectionLabel>
          <span
            style={{
              ...type('display', fs(54)),
              color: v[VERDICT_TONE(sp?.verdict) as 'success' | 'warning' | 'danger'],
              lineHeight: 1,
              display: 'inline-block',
            }}
          >
            {sp?.verdict ? sp.verdict.toUpperCase().replace('NOGO', 'NO-GO') : '—'}
          </span>
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: s(4), minWidth: 0 }}>
          {/* Verdict sentence — italic serif ~17 px, same voice as
              the hero Zambretti sentence (Design v45 q3). */}
          <span style={{ ...type('title', fs(17)), color: v.text, lineHeight: 1.2 }}>
            {sp?.verdictNote ?? 'No product selected'}
          </span>
          {/* Caution — an actionable constraint read immediately
              before deciding to spray.  Mono ~11 px, sentence case,
              copper marker at line head.  Not tracked caps (those
              are reserved for fixed metadata like model or window). */}
          {sp?.caution && (
            <span style={{ ...type('mono', fs(11)), color: v.text, letterSpacing: '0.2px', lineHeight: 1.4 }}>
              <span style={{ color: v.accent, marginRight: s(4) }}>▲</span>
              {sp.caution}
            </span>
          )}
        </div>
      </div>

      {/* All FOUR checks, always — see CHECK_ORDER. A product with no humidity
          constraint still gets its row, marked 'no limit'. Omitting it is
          ambiguous (did it pass, or was it not evaluated?) and it makes the tile
          change height from one product to the next. */}
      <div>
        {CHECK_ORDER.map(([name, label], i) => {
          const c = sp?.checks.find((x) => x.name === name);
          return (
            <Row
              key={name}
              label={label}
              value={
                c ? (
                  <>
                    {c.value} <span style={{ color: v.textMuted }}>{c.limit}</span>
                    <CheckMark pass={c.pass} />
                  </>
                ) : (
                  <span style={{ color: v.textMuted }}>no limit</span>
                )
              }
              last={i === CHECK_ORDER.length - 1}
            />
          );
        })}
      </div>
    </Tile>
  );
};

/* ───────────────────────────────────────────────────── 2. 24 h window strip */

export const SprayWindowTile: React.FC<{ d: DashboardData }> = ({ d }) => {
  const cells = d.spray?.window ?? [];
  const W = 640, H = 84;
  const tone = { go: v.success, marginal: v.warning, nogo: v.danger };

  return (
    <Tile
      id="spray-window"
      style={{
        border: `${v.ruleHairWidth} solid ${v.ruleHair}`,
        padding: `${s(18)} ${s(20)}`,
        gap: s(10),
      }}
    >
      {/* When the forecast API returns rows starting at tomorrow's
          00:00 (no rows for tonight's remaining hours), the strip
          begins mid-day rather than at now.  Own it in the label
          instead of silently starting at midnight — a strip that
          begins in 3.5 hours with no visual break reads as beginning
          now (Design v50 §3). */}
      <SectionLabel>
        Forecast · {(() => {
          const first = cells[0]?.at;
          if (!first) return 'Next 24 hours';
          const firstDay = new Date(first);
          const today = new Date();
          return firstDay.getDate() !== today.getDate() || firstDay.getMonth() !== today.getMonth()
            ? 'Tomorrow'
            : 'Next 24 hours';
        })()}
      </SectionLabel>

      {/* Cells at FULL opacity — any wash puts the scale out of step with its own
          legend swatches below. */}
      <svg viewBox={`0 0 ${W} ${H}`} style={{ display: 'block', width: '100%', height: s(84) }}>
        {cells.map((c, i) => (
          <rect key={i} x={i * 26.5} y={8} width={23} height={42} rx={1} fill={tone[c.state]} />
        ))}
        <line x1={0} y1={54} x2={W - 4} y2={54} stroke={v.ruleHair} strokeWidth={1} />
        {/* Zone the cell instant HERE, not in the adapter — Design
            v51 traced the UTC axis to ``c.label`` being pre-formatted
            (from the row's UTC hour) before it ever reached the
            renderer.  ``fmtHour`` runs
            ``toLocaleTimeString`` on the ISO ``at`` so the axis
            follows the browser's locale for the same reason every
            other display time on the page does. */}
        {cells.map((c, i) =>
          i % 3 === 0 ? (
            <text key={`t${i}`} x={i * 26.5 + 11} y={74} textAnchor="middle" style={type('sectionLabel')} fill={v.chart.axis}>
              {fmtHour(c.at)}
            </text>
          ) : null,
        )}
      </svg>

      <div style={{ display: 'flex', gap: s(16) }}>
        {([['Go', 'success'], ['Marginal', 'warning'], ['Blocked', 'danger']] as const).map(([label, key]) => (
          <span key={label} style={{ ...type('sectionLabel'), color: v.textSecondary, display: 'inline-flex', alignItems: 'center', gap: s(6) }}>
            <span style={{ width: s(9), height: s(9), background: v[key], display: 'inline-block' }} />
            {label}
          </span>
        ))}
      </div>

      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: s(14), marginTop: 'auto', paddingTop: s(10), borderTop: `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}` }}>
        <div>
          <SectionLabel>Best window today</SectionLabel>
          {/* Green only for a real, still-usable window.  A past
              state ("None left today") stays in secondary ink so
              the page's most confident element isn't advice you
              can no longer act on (Design v49 §1). */}
          <div
            style={{
              ...type('mono', fs(17)),
              ...tnum,
              color: d.spray?.bestWindowToday && d.spray.bestWindowToday !== 'None left today'
                ? v.success
                : v.textSecondary,
            }}
          >
            {fmtRange(d.spray?.bestWindowToday)}
          </div>
        </div>
        <div>
          <SectionLabel>Next window</SectionLabel>
          {/* Day prefix on its own line so the time range never wraps
              mid-value.  ``Tomorrow 12:00 AM – 1:00 AM`` is the widest
              string this readout can produce and it wraps whenever
              the window is tomorrow — i.e. every evening.  Splitting
              lets Best window today and Next window keep the same
              value typography (Design v50 §5). */}
          {(() => {
            const raw = d.spray?.nextWindow;
            if (!raw) return <div style={{ ...type('mono', fs(17)), ...tnum, color: v.text }}>—</div>;
            const m = /^([A-Za-z]+)\s+(\d.*)$/.exec(raw);
            return m ? (
              <>
                <SectionLabel>{m[1]}</SectionLabel>
                <div style={{ ...type('mono', fs(17)), ...tnum, color: v.text, whiteSpace: 'nowrap' }}>{m[2]}</div>
              </>
            ) : (
              <div style={{ ...type('mono', fs(17)), ...tnum, color: v.text, whiteSpace: 'nowrap' }}>{raw}</div>
            );
          })()}
        </div>
      </div>
    </Tile>
  );
};

/* ─────────────────────────────────────────────────────────── 3. drift risk */

export const DriftRiskTile: React.FC<{ d: DashboardData; compact?: boolean }> = ({ d, compact }) => {
  const bins = d.spray?.gustBins ?? [];
  const max = Math.max(1, ...bins);
  // The mock drew 9 bins at a 47-unit pitch; the bucketer emits 12, so
  // a fixed pitch ran the last three past the viewBox and out of the tile.
  const pitch = 425 / Math.max(1, bins.length);

  return (
    <Tile id="drift-risk" style={{ gap: s(8) }}>
      <TileHeading>Drift risk</TileHeading>

      <div style={{ display: 'flex', alignItems: 'center', gap: s(10), minHeight: compact ? undefined : s(180) }}>
        {/* Rose off at phone: the paired drift/wind row above the
            divider already carries the compass reading, and at 328 px
            content the 250 px dial + text column overruns.  Detail
            below the numeric readout — peak, gust, histogram — is
            what earns this tile a place below the divider. */}
        {!compact && (
          <div style={{ flexShrink: 0 }}>
            <WindRoseDial
              roseWeights={d.wind.roseWeights}
              directionDeg={d.wind.directionDeg}
              speedMph={d.wind.speedMph}
              size={250}
            />
          </div>
        )}
        <div style={{ display: 'flex', flexDirection: 'column', gap: s(5), minWidth: 0 }}>
          {!compact && (
            <div style={{ display: 'flex', alignItems: 'baseline', gap: s(6) }}>
              <span style={{ ...type('mono', fs(24)), ...tnum, color: v.text }}>{fmt(d.wind.speedMph, 0)}</span>
              <SectionLabel>mph {d.wind.directionLabel ?? ''}</SectionLabel>
            </div>
          )}
          {/* Direction detail + peak/gust — same shape as the
              Everyday wind tile.  Mono sub-line in secondary for
              context, mono value line with primary values and
              secondary times. */}
          <div style={{ paddingTop: compact ? 0 : s(9), borderTop: compact ? 'none' : `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}`, display: 'flex', flexDirection: 'column', gap: s(7) }}>
            {(d.wind.directionLabel || d.wind.directionDeg != null) && (
              <div style={{ ...type('mono', fs(11)), ...tnum, color: v.textSecondary, letterSpacing: '0.4px' }}>
                {d.wind.directionLabel && (COMPASS_NAME[d.wind.directionLabel] ?? d.wind.directionLabel)}
                {d.wind.directionLabel && d.wind.directionDeg != null && ' · '}
                {d.wind.directionDeg != null && `${Math.round(d.wind.directionDeg)}°`}
              </div>
            )}
            {/* Narrow readout column — stack Peak and Gust as two
                lines rather than forcing them onto one row with
                nowrap.  Value primary, time secondary; matches the
                Everyday wind tile's ink discipline without its
                width assumption. */}
            {d.wind.peakMph != null && (
              <div style={{ ...type('mono', fs(11)), ...tnum, color: v.text, letterSpacing: '0.6px' }}>
                Peak {fmt(d.wind.peakMph, 0)}{' '}
                {d.wind.peakAt && (
                  <span style={{ color: v.textSecondary }}>{fmtTime(d.wind.peakAt)}</span>
                )}
              </div>
            )}
            {d.wind.gustMph != null && (
              <div style={{ ...type('mono', fs(11)), ...tnum, color: v.text, letterSpacing: '0.6px' }}>
                Gust {fmt(d.wind.gustMph, 0)}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* viewBox matches the tile's own width (425 in the mock) so the bars span
          it. A 270-wide viewBox letterboxed into a wide column, leaving the
          histogram floating small and off-centre. */}
      <svg viewBox="0 0 425 100" style={{ display: 'block', width: '100%', height: s(82), marginTop: 'auto' }}>
        {bins.map((n, i) => {
          const h = (n / max) * 74;
          return <rect key={i} x={i * pitch + pitch * 0.085} y={80 - h} width={pitch * 0.83} height={h} rx={1} fill={v.warning} opacity={0.75} />;
        })}
        <line x1={0} y1={80} x2={425} y2={80} stroke={v.ruleHair} strokeWidth={1} />
        {bins.map((_, i) => (
          <text key={`x${i}`} x={(i + 0.5) * pitch} y={94} textAnchor="middle" style={type('sectionLabel')} fill={v.chart.axis}>
            {i * 2 + 2}
          </text>
        ))}
      </svg>
      <SectionLabel style={{ textAlign: 'center' }}>wind frequency, mph, last 4 h</SectionLabel>
    </Tile>
  );
};

/* ────────────────────────────────────────────────────── 4. water balance */

export const WaterBalanceTile: React.FC<{ d: DashboardData; compact?: boolean }> = ({ d, compact }) => {
  const w = d.spray?.water;
  const bal = w?.balanceIn ?? null;
  const bars = d.rain.hourlyIn ?? [];
  // Keep the SVG's divide-by-zero floor separate from the value the
  // peak label reads — a shared ``max`` pinned dry days to a hard
  // 0.05 in.
  const rawMax = Math.max(0, ...bars.map((b) => b?.in ?? 0));
  const scaleMax = Math.max(0.05, rawMax);

  return (
    <Tile id="water-balance" style={{ gap: s(8) }}>
      <TileHeading>Water balance</TileHeading>

      {/* Hero figure off at phone: the drift/water paired row above
          the divider already prints ``+/-0.14 in, rain − ET`` — the
          detail row table and the rain histogram are what this tile
          uniquely offers below. */}
      {!compact && (
        <div style={{ display: 'flex', alignItems: 'baseline', gap: s(8), minHeight: s(44) }}>
          <span style={{ ...type('display', fs(44)), color: bal != null && bal < 0 ? v.danger : v.success, lineHeight: 1 }}>
            {bal == null ? '—' : `${bal < 0 ? '−' : '+'}${Math.abs(bal).toFixed(2)}`}
          </span>
          <SectionLabel>in, rain − ET, 7 days</SectionLabel>
        </div>
      )}

      <div>
        <Row label="Rain today / week" value={`${fmt(w?.rainTodayIn, 2)} / ${fmt(w?.rainWeekIn, 2)} in`} valueColor={v.sky} />
        <Row label="ET today / week" value={`${fmt(w?.etTodayIn, 3)} / ${fmt(w?.etWeekIn, 2)} in`} />
        <Row label="ET month / year" value={`${fmt(w?.etMonthIn, 3)} / ${fmt(w?.etYearIn, 3)} in`} />
        <Row label="Season rain" value={fmt(w?.seasonRainIn, 2, ' in')} last />
      </div>

      <svg viewBox="0 0 620 76" preserveAspectRatio="none" style={{ display: 'block', width: '100%', height: s(60), marginTop: 'auto' }}>
        {Array.from({ length: 24 }, (_, i) => {
          const val = bars[i]?.in ?? 0;
          const h = val > 0 ? Math.max(2, (val / scaleMax) * 56) : 0;
          return <rect key={i} x={i * 25.8 + 2} y={58 - h} width={18} height={h} rx={1} fill={v.chart.rain} />;
        })}
        <line x1={0} y1={58} x2={620} y2={58} stroke={v.ruleHair} strokeWidth={1} />
      </svg>
      {/* Each label anchored in its own flex column so a widish
          middle ("0.05 in peak") can't overrun the ``now`` on the
          right at phone width. */}
      <div style={{ display: 'flex', ...type('sectionLabel'), color: v.chart.axis }}>
        <span style={{ flex: 1, textAlign: 'left' }}>24h ago</span>
        <span style={{ flex: 2, textAlign: 'center' }}>
          {rawMax > 0.001 ? `${fmt(rawMax, 2)} in peak` : 'no rain recorded'}
        </span>
        <span style={{ flex: 1, textAlign: 'right' }}>now</span>
      </div>
    </Tile>
  );
};

/* ─────────────────────────────────────────────────── 5. field & schedule */

const STATUS_TONE = { go: 'success', pending: 'textSecondary', nogo: 'danger' } as const;

export const FieldScheduleTile: React.FC<{ d: DashboardData; compact?: boolean }> = ({ d, compact }) => {
  const sp = d.spray;
  const cells: [string, React.ReactNode, string?][] = [
    ['Air', fmt(d.outside.tempF, 1, '°'), undefined],
    ['Humidity', fmt(d.outside.humidityPct, 0, '%'), undefined],
    ['Dew point', fmt(d.outside.dewPointF, 1, '°'), v.sky],
    ['Solar', fmtInt(d.solar.wm2), v.warning],
  ];

  return (
    <Tile id="field-schedule" style={{ gap: s(8) }}>
      <TileHeading>Field &amp; schedule</TileHeading>

      {/* Flat scan grid, four across — vertical hairlines separate the
          cells on their inner edges; no outer box, no fill.  Bordered
          boxes read as clickable, which these are not.  ``align-items:
          start`` so a borderless row starts at its content rather than
          stretching and opening voids inside cells (Design v45 q2). */}
      {/* 4×1 at desktop; 2×2 at phone — the four labels
          (Air, Humidity, Dew point, Solar) don't fit horizontally
          at 328 px content, "Humidity" clips to "Humidit" and
          "Dew point" wraps against a cramped value. */}
      <div style={{ display: 'grid', gridTemplateColumns: compact ? 'repeat(2, 1fr)' : 'repeat(4, 1fr)', alignItems: 'start' }}>
        {cells.map(([label, value, tone], i) => (
          <div
            key={label}
            style={{
              padding: `${s(2)} ${s(10)}`,
              minHeight: s(48),
              borderLeft: (compact ? i % 2 === 0 : i === 0) ? 'none' : `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}`,
              borderTop: compact && i >= 2 ? `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}` : undefined,
              paddingTop: compact && i >= 2 ? s(8) : s(2),
            }}
          >
            <SectionLabel>{label}</SectionLabel>
            <div style={{ ...type('mono', fs(20)), ...tnum, color: tone ?? v.text }}>{value}</div>
          </div>
        ))}
      </div>

      <div>
        <SectionLabel style={{ marginBottom: s(6) }}>Scheduled</SectionLabel>
        {(sp?.schedule ?? []).map((r, i) => (
          <Row
            key={`${r.product}${i}`}
            label={`${r.product} · ${r.when}`}
            value={
              <span style={{ color: v[STATUS_TONE[r.status]] }}>
                {r.status === 'nogo' ? 'No-go' : r.status === 'go' ? 'Go' : 'Pending'}
              </span>
            }
            last={i === (sp?.schedule.length ?? 0) - 1}
          />
        ))}
      </div>

      <div style={{ marginTop: 'auto' }}>
        <SectionLabel style={{ marginBottom: s(6) }}>
          Last applications{sp?.driftRatePct != null && ` · ${Math.round(sp.driftRatePct)}% drift rate`}
        </SectionLabel>
        {/* Explicit empty state — an unlabeled section reads as a
            failed fetch (Design v52 §3).  ``None recorded`` in
            secondary ink is the honest "no history yet" affordance
            the rows would otherwise carry. */}
        {(sp?.applications?.length ?? 0) === 0 ? (
          <div style={{ ...type('body', fs(12)), color: v.textSecondary, paddingTop: s(2) }}>
            None recorded
          </div>
        ) : (
          (sp?.applications ?? []).map((a, i) => (
            <Row
              key={`${a.product}${i}`}
              label={`${a.product} · ${a.date}`}
              value={
                <span style={{ color: a.note ? v.danger : v.success }}>
                  {'★'.repeat(Math.max(0, Math.min(5, a.stars)))}
                  {a.note && ` ${a.note}`}
                </span>
              }
              last={i === (sp?.applications.length ?? 0) - 1}
            />
          ))
        )}
      </div>
    </Tile>
  );
};

/* ─────────────────────────────────────────────── phone composition (v54 §2) */

/**
 * Agriculture at ≤768 px. Rebuilt for the outdoor-with-phone question
 * ("can I spray?") rather than reflowed from the desktop grid — the
 * verdict + a 24 h strip + drift/water paired row sit above the
 * FULL READOUT divider, and the detail tables (water balance, drift
 * 4 h, field & schedule) stack below in natural px.
 *
 * The verdict tile is the tight constraint at 316 px of the 705 px
 * above-divider budget, defending 7 px of margin on a 360×760 S10
 * (v54 §1). It caps at ``maxHeight: 320``, the note clamps to two
 * lines, and the constraint list shows at most four rows — the same
 * rule the spec calls out.
 */
const AgricultureMobileShell: React.FC<{ d: DashboardData; themeLabel: string }> = ({
  d,
  themeLabel,
}) => {
  const sp = d.spray;

  // Kicker: AUG 26, 2026 · 266 FT · OPEN-METEO. Date leads per v54 §7.
  const kicker = [
    _agriKickerDate(new Date()),
    d.station.elevationFt != null ? `${Math.round(d.station.elevationFt)} ft` : null,
    'Open-Meteo',
  ].filter(Boolean).join(' · ');

  return (
    <main
      data-dashboard="agriculture"
      data-mobile
      style={{
        // Same natural-px hoist as Everyday — every child ``s(n)`` /
        // ``st(n)`` resolves to ``n px`` so the below-divider tile
        // stream renders at its designed 1× proportions.
        ['--k' as string]: '1px',
        ['--kt' as string]: '1px',
        display: 'flex',
        flexDirection: 'column',
        minWidth: 0,
        flex: 1,
        minHeight: 0,
        overflowY: 'auto',
        // v55 §1 belt-and-braces: any residual fixed pixel width
        // inside a reused tile clips to the viewport rather than
        // shifting the whole document horizontally.
        overflowX: 'hidden',
        // Any scroll-into-view or hash-anchor jump inside this shell
        // leaves the top row clear of the fixed AppShell header.
        scrollPaddingTop: '60px',
        // 12 px horizontal (down from 16) buys 8 px of content width
        // where the tiles need it — 328 → 336 at 360-viewport phones.
        padding: '16px 12px',
        boxSizing: 'border-box',
        gap: '20px',
      }}
    >
      {/* Title + kicker (v54 §7). */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
        <h2 style={{ ...mType('pageTitle'), color: v.text, margin: 0 }}>Spray Advisory</h2>
        <div style={{ ...mType('sectionLabel'), color: v.textSecondary }}>{kicker}</div>
      </div>

      {/* Verdict tile — the answer to "can I spray?"  Bordered, capped
          at 320 so a two-line note plus four checks fits in the 7 px
          margin the spec's height budget defends. */}
      <section
        style={{
          border: `${v.ruleHairWidth} solid ${v.ruleHair}`,
          padding: '14px 14px 12px',
          display: 'flex',
          flexDirection: 'column',
          alignItems: sp?.verdict ? 'stretch' : 'center',
          justifyContent: sp?.verdict ? 'flex-start' : 'center',
          gap: '10px',
          maxHeight: 320,
          overflow: 'hidden',
        }}
      >
        {/* Product line — centered when it's the only visible content.
            On the droplet the spray engine isn't running, so verdict,
            note and checks come back empty; without gates the box
            still reserves ~200 px for an invisible em-dash + placeholder
            note + zero-row check block, and the Product label ended up
            marooned in the top-left of a mostly-empty box. */}
        <div style={{ ...mType('sectionLabel'), color: v.textSecondary, textAlign: sp?.verdict ? 'left' : 'center' }}>
          {sp?.product
            ? `Product · ${sp.product.name}${sp.product.category ? ` — ${sp.product.category}` : ''}`
            : 'Product · —'}
        </div>
        {sp?.verdict && (
          <div
            style={{
              ...mType('verdictFigure'),
              color: v[VERDICT_TONE(sp?.verdict) as 'success' | 'warning' | 'danger'],
              lineHeight: 1,
            }}
          >
            {sp.verdict.toUpperCase().replace('NOGO', 'NO-GO')}
          </div>
        )}
        {sp?.verdictNote && (
          <div
            style={{
              ...mType('noteTitle'),
              color: v.text,
              display: '-webkit-box',
              WebkitLineClamp: 2,
              WebkitBoxOrient: 'vertical',
              overflow: 'hidden',
            }}
          >
            {sp.verdictNote}
          </div>
        )}
        {sp?.checks && sp.checks.length > 0 && (
        <div>
          {CHECK_ORDER.map(([name, label], i) => {
            const c = sp?.checks.find((x) => x.name === name);
            return (
              <div
                key={name}
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'baseline',
                  padding: '6px 0',
                  borderBottom:
                    i < CHECK_ORDER.length - 1
                      ? `${v.ruleHairWidth} ${v.ruleStyle} ${v.ruleHair}`
                      : 'none',
                }}
              >
                <span style={{ ...mType('body'), color: v.text }}>{label}</span>
                <span style={{ ...mType('monoRow'), color: v.text }}>
                  {c ? (
                    <>
                      {c.value} <span style={{ color: v.textMuted }}>{c.limit}</span>{' '}
                      <span style={{ color: c.pass ? v.success : v.danger, fontWeight: 700 }}>
                        {c.pass ? '✓' : '✕'}
                      </span>
                    </>
                  ) : (
                    <span style={{ color: v.textMuted }}>no limit</span>
                  )}
                </span>
              </div>
            );
          })}
        </div>
        )}
      </section>

      {/* 24 h forecast strip + best/next window (v54 §2 keeps this
          above the divider — it's the answer to "when"). */}
      <section style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
        <div style={{ ...mType('sectionLabel'), color: v.textSecondary }}>Forecast · Next 24 hours</div>
        <_MobileForecastStrip cells={sp?.window ?? []} />
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '12px', paddingTop: '4px' }}>
          {/* Best today + Next window wrap freely at phone width — an
              ellipsis or a nowrap-clipped ``Tomorrow 1:0`` costs the
              reader the exact information the value carries. */}
          <div style={{ minWidth: 0 }}>
            <div style={{ ...mType('sectionLabel'), color: v.textSecondary }}>Best today</div>
            <div
              style={{
                ...mType('monoRow'),
                color:
                  sp?.bestWindowToday && sp.bestWindowToday !== 'None left today'
                    ? v.success
                    : v.textSecondary,
              }}
            >
              {fmtRange(sp?.bestWindowToday)}
            </div>
          </div>
          <div style={{ minWidth: 0 }}>
            <div style={{ ...mType('sectionLabel'), color: v.textSecondary }}>Next window</div>
            <div style={{ ...mType('monoRow'), color: v.text }}>
              {sp?.nextWindow ?? '—'}
            </div>
          </div>
        </div>
      </section>

      {/* Drift wind | Water balance paired row (v54 §5: dial → number). */}
      <section style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '12px' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
          <div style={{ ...mType('sectionLabel'), color: v.textSecondary }}>Drift · Wind</div>
          <div style={{ ...mType('secondaryFigure'), color: v.text, lineHeight: 1 }}>
            {fmtInt(d.wind.speedMph)}{' '}
            <span style={{ ...mType('sectionLabel'), color: v.textSecondary }}>
              MPH {d.wind.directionLabel ?? ''}
            </span>
          </div>
          {d.wind.peakMph != null && (
            <div style={{ ...mType('sectionLabel'), color: v.textSecondary }}>
              Peak {fmtInt(d.wind.peakMph)}
              {d.wind.peakAt && ` · ${fmtTime(d.wind.peakAt)}`}
            </div>
          )}
        </div>
        <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
          <div style={{ ...mType('sectionLabel'), color: v.textSecondary }}>Water · 7 d</div>
          <div
            style={{
              ...mType('secondaryFigure'),
              color:
                sp?.water?.balanceIn != null && sp.water.balanceIn < 0 ? v.danger : v.success,
              lineHeight: 1,
            }}
          >
            {sp?.water?.balanceIn == null
              ? '—'
              : `${sp.water.balanceIn < 0 ? '−' : '+'}${Math.abs(sp.water.balanceIn).toFixed(2)}`}
          </div>
          <div style={{ ...mType('sectionLabel'), color: v.textSecondary }}>in, rain − ET</div>
        </div>
      </section>

      <FullReadoutDivider />

      {/* Below-divider: existing desktop tiles stack single-column at
          their designed 1× scale (the same --k/--kt hoist as Everyday).
          Order matches mock-agriculture-360: water balance detail
          table, drift risk 4 h histogram/table, then field & schedule.
          The mock is measured not described, so the sequence is part
          of the spec. */}
      <div style={{ display: 'flex', flexDirection: 'column', gap: '20px', minWidth: 0 }}>
        <WaterBalanceTile d={d} compact />
        <DriftRiskTile d={d} compact />
        <FieldScheduleTile d={d} compact />
      </div>

      <PersonaFooter d={d} themeLabel={themeLabel} />
    </main>
  );
};

/**
 * The 24 h colour band, sized for a 328 px content column.  Cells at
 * 12.2 px wide read as a scale, not a strip of buttons (v54 §2).
 * Axis labels are HTML in a flex row beneath the SVG so the SVG
 * never has to carry text — v54 §5's rule against absolutely
 * positioned annotations.
 */
const _MobileForecastStrip: React.FC<{ cells: NonNullable<DashboardData['spray']>['window'] }> = ({ cells }) => {
  const W = 328, H = 48;
  const cellW = cells.length > 0 ? W / cells.length : 0;
  const tone = { go: v.success, marginal: v.warning, nogo: v.danger };
  const labelEvery = 3;
  return (
    <div>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        style={{ display: 'block', width: '100%', height: H }}
      >
        {cells.map((c, i) => (
          <rect
            key={i}
            x={i * cellW + 0.5}
            y={0}
            width={Math.max(0, cellW - 1)}
            height={H}
            rx={1}
            fill={tone[c.state]}
          />
        ))}
      </svg>
      <div
        style={{
          display: 'grid',
          gridTemplateColumns: `repeat(${cells.length}, 1fr)`,
          marginTop: '2px',
          ...mType('axisLabel'),
          color: v.chart.axis,
        }}
      >
        {cells.map((c, i) => (
          <div key={i} style={{ textAlign: 'center' }}>
            {i % labelEvery === 0 ? fmtHour(c.at) : ''}
          </div>
        ))}
      </div>
    </div>
  );
};

/* ─────────────────────────────────────────────── tablet composition (v54 §8) */

/**
 * Agriculture at 769–1213 px.  Rebuilt for the middle tier where the
 * ``--kt`` width term is below its floor and the desktop's three-up
 * band wouldn't fit even if it re-tuned.  Same tile bodies as
 * desktop, arranged two columns per v54 §8 and
 * ``mock-agriculture-768.png``:
 *
 *   header (title | kicker)   — full width
 *   verdict     | forecast    — band A pair
 *   water       | drift       — band B pair
 *   field & schedule          — full width
 *
 * Type at natural scale via the same ``--k`` / ``--kt`` = ``1px``
 * hoist Everyday/Agriculture/Nerd already publish for their phone
 * shells; the tiles' own ``s(n)`` / ``st(n)`` render at their
 * designed proportions rather than the vh-clamped floor the desktop
 * grid falls to when width < 1214.  Plate off at this tier — the
 * mock shows a flat ground and the plate's positioning is tied to
 * ``scaleVar(928)``, which the shell bypasses.
 */
const AgricultureTabletShell: React.FC<{ d: DashboardData; themeLabel: string }> = ({
  d,
  themeLabel,
}) => {
  const kicker = [
    d.station.elevationFt != null ? `${Math.round(d.station.elevationFt)} ft` : null,
    'Open-Meteo hourly',
  ].filter(Boolean).join(' · ');

  return (
    <main
      data-dashboard="agriculture"
      data-tablet
      style={{
        ['--k' as string]: '1px',
        ['--kt' as string]: '1px',
        display: 'flex',
        flexDirection: 'column',
        minWidth: 0,
        flex: 1,
        minHeight: 0,
        overflowY: 'auto',
        padding: '20px 24px 24px',
        boxSizing: 'border-box',
        gap: '20px',
      }}
    >
      {/* Header row — full width, title left, kicker right, hairline
          under, matching the desktop title row's ink discipline but
          at natural px. */}
      <div
        style={{
          display: 'flex',
          alignItems: 'baseline',
          justifyContent: 'space-between',
          gap: '24px',
          paddingBottom: '8px',
          borderBottom: `${v.ruleWidth} solid ${v.rule}`,
        }}
      >
        <h2 style={{ ...type('heading'), color: v.text, margin: 0 }}>Spray Advisory</h2>
        <SectionLabel>{kicker}</SectionLabel>
      </div>

      {/* Band A — verdict | forecast. */}
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '20px', alignItems: 'stretch' }}>
        <SprayVerdictTile d={d} />
        <SprayWindowTile d={d} />
      </div>

      {/* Band B — water | drift. */}
      <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '20px', alignItems: 'start' }}>
        <WaterBalanceTile d={d} />
        <DriftRiskTile d={d} />
      </div>

      {/* Field & schedule — full-width row per the mock. */}
      <div>
        <FieldScheduleTile d={d} />
      </div>

      <PersonaFooter d={d} themeLabel={themeLabel} />
    </main>
  );
};

function _agriKickerDate(d: Date): string {
  // "Aug 26, 2026" → sectionLabel CSS uppercases to "AUG 26, 2026"
  return d.toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
  });
}

export default AgricultureDashboard;
