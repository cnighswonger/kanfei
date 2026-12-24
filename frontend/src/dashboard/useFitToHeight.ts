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
 * Attach `ref` to the overflow-hidden content region.  The region's direct
 * children are observed once, at mount: they must be stable nodes (the persona
 * bands are), not conditionally rendered.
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
        const avail = el.clientHeight;
        // Collapse the region for one synchronous layout so scrollHeight reports
        // the content's own extent — including descendants spilling out of
        // fixed-height tiles and slack inside flex: 1 bands — instead of being
        // floored at the region's height.  The children are flex items with a
        // min-height, so they're pinned too or they'd shrink to it.  Restored
        // before the frame paints.
        const children = [...el.children] as HTMLElement[];
        const shrinks = children.map(c => c.style.flexShrink);
        const { flex, height } = el.style;
        children.forEach(c => { c.style.flexShrink = '0'; });
        el.style.flex = '0 0 0px';
        el.style.height = '0px';
        const natural = el.scrollHeight;
        el.style.flex = flex;
        el.style.height = height;
        children.forEach((c, i) => { c.style.flexShrink = shrinks[i]; });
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
    return () => {
      cancelAnimationFrame(frame);
      ro.disconnect();
    };
  }, [el]);

  return { ref: setEl, fit };
}
