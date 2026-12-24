import { test, expect, type Page } from '@playwright/test';
import { ANCHOR } from './helpers/values';

// The dashboards are a fixed-size display: they must neither scroll nor
// clip. toBeVisible() can't catch a clip — it ignores overflow: hidden
// ancestors, which is how clipped rain rows passed in #562 — so this
// checks geometry instead.

const PERSONAS = ['everyday', 'agriculture', 'weather_nerd'] as const;
const THEMES = ['glaisher', 'mammoth', 'dark'] as const;
// 1280x800 and 1333x800: Fire HD 10 / Fire Max 11 landscape (tablet shell).
// The rest exercise the desktop shell's wide-and-short failure mode.
const VIEWPORTS = [
  [1280, 800], [1333, 800], [1440, 900], [1920, 1080], [2560, 1235], [2560, 1440],
] as const;
// The tablet shells are scrolling compositions; a fixed one needs design (#565).
const KNOWN_SCROLLING_WIDTHS = new Set([1280, 1333]);

async function overflowReport(page: Page) {
  return page.evaluate(() => {
    const root = document.querySelector('[data-dashboard]');
    if (!root) return { error: 'no [data-dashboard]' };
    // The shell ancestors clip too, so they count alongside the dashboard.
    const ancestors: Element[] = [];
    for (let a = root.parentElement; a && a !== document.documentElement; a = a.parentElement) ancestors.push(a);
    const clipped: string[] = [];
    for (const el of [...ancestors, root, ...root.querySelectorAll('*')] as HTMLElement[]) {
      const cs = getComputedStyle(el);
      const tag = el.getAttribute('data-band') ?? el.getAttribute('data-tile-id') ?? el.tagName;
      const overY = el.scrollHeight - el.clientHeight;
      const overX = el.scrollWidth - el.clientWidth;
      if (cs.overflowY !== 'visible' && el.clientHeight > 0 && overY > 1) clipped.push(`${tag} (y ${cs.overflowY}) over by ${overY}px`);
      if (cs.overflowX !== 'visible' && el.clientWidth > 0 && overX > 1) clipped.push(`${tag} (x ${cs.overflowX}) over by ${overX}px`);
    }
    const doc = document.documentElement;
    return {
      clipped,
      pageScrollY: doc.scrollHeight - window.innerHeight,
      pageScrollX: doc.scrollWidth - window.innerWidth,
    };
  });
}

const FITS = { clipped: [], pageScrollY: 0, pageScrollX: 0 };

// A live value each persona prints once /api/current has rendered. Weather
// Nerd leads with pressure and doesn't show the outside temperature.
const READY_TEXT: Record<(typeof PERSONAS)[number], string> = {
  everyday: ANCHOR.outsideTemp,
  agriculture: ANCHOR.outsideTemp,
  weather_nerd: ANCHOR.barometer,
};

for (const persona of PERSONAS) {
  for (const theme of THEMES) {
    for (const [width, height] of VIEWPORTS) {
      test(`${persona} / ${theme} fits ${width}x${height} without scroll or clip`, async ({ page }) => {
        test.fixme(KNOWN_SCROLLING_WIDTHS.has(width), 'tablet shell scrolls — #565');
        await page.setViewportSize({ width, height });
        await page.addInitScript(([p, t]) => {
          localStorage.setItem('ui_persona', p);
          localStorage.setItem('ui_theme', t);
        }, [persona, theme]);
        const currentReady = page.waitForResponse(
          (r) => r.url().includes('/api/current') && r.status() === 200,
        );
        await page.goto('/');
        await currentReady;
        await expect(page.locator('[data-dashboard]')).toContainText(READY_TEXT[persona]);
        // Late layout-affecting inputs: history/forecast fetches and web fonts.
        await page.waitForLoadState('networkidle');
        await page.evaluate(() => document.fonts.ready);
        // The fit re-measures a frame after each resize, so poll for the first
        // passing frame, then require it to still hold once things are quiet.
        await expect.poll(() => overflowReport(page), { timeout: 5_000 }).toEqual(FITS);
        await page.waitForTimeout(1_500);
        expect(await overflowReport(page)).toEqual(FITS);
      });
    }
  }
}

async function readFit(page: Page): Promise<number> {
  return page.evaluate(() => {
    const k = document.querySelector('[data-fit-region]')!.parentElement!.style.getPropertyValue('--k');
    return Number(k.match(/\* ([\d.]+)\)$/)![1]);
  });
}

// A descendant spilling out of a short parent scales with the fit, so
// shrinking clears the overflow while the parent's own extent shows slack:
// a measure that reads the two separately oscillates between them.
test('fit settles under a scaling descendant spill and recovers when it is removed', async ({ page }) => {
  await page.setViewportSize({ width: 2560, height: 1440 });
  await page.addInitScript(() => {
    localStorage.setItem('ui_persona', 'everyday');
    localStorage.setItem('ui_theme', 'glaisher');
  });
  await page.goto('/');
  await expect(page.locator('[data-dashboard]')).toContainText(ANCHOR.outsideTemp);
  await page.waitForLoadState('networkidle');
  await page.waitForTimeout(500);
  const baseline = await readFit(page);

  await page.evaluate(() => {
    const wrapper = document.createElement('div');
    wrapper.id = 'spill';
    wrapper.style.height = '0';
    const spill = document.createElement('div');
    spill.style.height = 'calc(700 * var(--k))';
    wrapper.appendChild(spill);
    document.querySelector('[data-band="a"]')!.appendChild(wrapper);
  });
  await expect.poll(() => readFit(page)).toBeLessThan(baseline);
  await page.waitForTimeout(500);
  const samples: number[] = [];
  for (let i = 0; i < 20; i++) {
    samples.push(await readFit(page));
    await page.waitForTimeout(100);
  }
  expect(new Set(samples).size, `fit kept changing: ${samples.join(', ')}`).toBe(1);
  expect(await overflowReport(page)).toEqual(FITS);

  await page.evaluate(() => document.getElementById('spill')!.remove());
  // Growth stops inside the hook's 2% slack band, so "recovered" is within it.
  await expect.poll(() => readFit(page)).toBeGreaterThan(baseline * 0.97);
});
