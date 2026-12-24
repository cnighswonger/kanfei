import React from 'react';

/** Below this the type is no longer legible at arm's length; clip instead. */
const MIN_FIT = 0.5;
/** Shrink a hair past exact so non-scaling px borders can't leave a 1 px overflow. */
const SHRINK_MARGIN = 0.995;
/** Grow only past this much slack, or the shrink margin would oscillate. */
const GROW_SLACK = 0.02;

/**
 * Fit a persona's content region to its fixed height by scaling `--k`/`--kt`.
 *
 * The dashboards are fixed-size (a standalone wall display) and never scroll,
 * so the content region clips.  Its natural height is not a constant: type
 * scales by width while the layout budget scales by height, theme fonts differ,
 * and rows appear with the station's data.  A static design height drifted
 * every time a tile changed shape, so this measures instead and returns the
 * factor to pass to `scaleVar(designHeight, fit)`.
 *
 * Attach `ref` to the overflow-hidden content region.  Overflow is read from
 * `scrollHeight`, which also sees descendants spilling out of fixed-height
 * tiles; slack is read from the children's extent, because `scrollHeight`
 * never reports less than the region's own height.  A child that absorbs
 * slack with `flex: 1` hides it all the same, so a window resize also resets
 * to 1.
 * The region's direct children are observed once, at mount: they must be
 * stable nodes (the persona bands are), not conditionally rendered.
 */
export function useFitToHeight(): { ref: (el: HTMLElement | null) => void; fit: number } {
  const [el, setEl] = React.useState<HTMLElement | null>(null);
  const [fit, setFit] = React.useState(1);

  React.useLayoutEffect(() => {
    if (!el) return;
    let frame = 0;
    const measure = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const top = el.getBoundingClientRect().top;
        let bottom = top;
        for (const child of el.children) bottom = Math.max(bottom, child.getBoundingClientRect().bottom);
        const avail = el.clientHeight;
        const natural = el.scrollHeight > avail + 1 ? el.scrollHeight : bottom - top;
        if (natural <= 0 || avail <= 0) return;
        setFit(f => {
          const ratio = avail / natural;
          if (ratio < 1) return Math.max(MIN_FIT, f * ratio * SHRINK_MARGIN);
          if (ratio > 1 + GROW_SLACK && f < 1) return Math.min(1, f * ratio * SHRINK_MARGIN);
          return f;
        });
      });
    };
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    for (const child of el.children) ro.observe(child);
    const reset = () => setFit(1);
    window.addEventListener('resize', reset);
    return () => {
      cancelAnimationFrame(frame);
      ro.disconnect();
      window.removeEventListener('resize', reset);
    };
  }, [el]);

  return { ref: setEl, fit };
}
