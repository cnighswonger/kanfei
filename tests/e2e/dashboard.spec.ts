import { test, expect } from '@playwright/test';
import { ANCHOR, DAILY_EXTREMES } from './helpers/values';
import { injectAuthCookie } from './helpers/auth';

test.describe('Dashboard', () => {
  test.beforeEach(async ({ page }) => {
    const currentReady = page.waitForResponse(
      (resp) => resp.url().includes('/api/current') && resp.status() === 200,
    );
    await page.goto('/');
    await currentReady;
    // Wait for React to fully render gauges with data
    await expect(page.getByText(`${ANCHOR.outsideTemp}°F`).first()).toBeVisible();
  });

  test('page loads with dashboard grid', async ({ page }) => {
    await expect(page.locator('[data-dashboard-grid]')).toBeVisible();
  });

  test('outside temperature shows 75.2', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.getByText(`${ANCHOR.outsideTemp}°F`).first()).toBeVisible();
  });

  // Skipped: PR #373 fixed persona layouts drop the inside-temp tile
  // from the Everyday composition (per Design's TILE-CONTRACT).
  test.skip('inside temperature shows 70.0', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.getByText(`${ANCHOR.insideTemp}°F`).first()).toBeVisible();
  });

  test('barometer shows 30.02 inHg', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.getByText(ANCHOR.barometer).first()).toBeVisible();
    await expect(grid.getByText(ANCHOR.barometerUnit).first()).toBeVisible();
  });

  test('barometer shows rising trend arrow', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.getByText(ANCHOR.trendArrowUp).first()).toBeVisible();
  });

  // Skipped: fixed wind tile renders "8 MPH SW" (mono caps, space-
  // separated) rather than the compass legend ``SW 225°`` this test
  // was asserting.  Reinstate with the new selector against the
  // wind readout when the Agriculture / Weather Nerd e2e lands.
  test.skip('wind compass shows 8 mph SW', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.getByText(ANCHOR.windSpeed, { exact: true }).first()).toBeVisible();
    await expect(grid.getByText(`${ANCHOR.windCardinal} ${ANCHOR.windDirection}°`).first()).toBeVisible();
  });

  // Skipped: outside-humidity / inside-humidity tiles are not in the
  // Everyday composition — humidity now lives inside CurrentConditions
  // and the Wind footer's ``inside 44%``.
  test.skip('outside humidity shows 62%', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.getByText(`${ANCHOR.outsideHumidity}%`).first()).toBeVisible();
  });

  test.skip('inside humidity shows 45%', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.getByText(`${ANCHOR.insideHumidity}%`).first()).toBeVisible();
  });

  test('rain gauge shows correct values', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.getByText(ANCHOR.rainRate).first()).toBeVisible();
    await expect(grid.getByText(ANCHOR.rainYearly).first()).toBeVisible();
    await expect(grid.getByText(ANCHOR.rainYesterday).first()).toBeVisible();
  });

  test('rain ledger detail shows console month and storm totals', async ({ page }) => {
    const rain = page.locator('[data-tile-id="rain"]').first();
    await expect(rain.getByText('Month')).toHaveCount(0);
    await rain.getByRole('button', { name: /All totals/ }).click();
    const detail = page.getByRole('dialog', { name: /all totals/ });
    await expect(detail.getByText('Month')).toBeVisible();
    await expect(detail.getByText(ANCHOR.rainMonth)).toBeVisible();
    await expect(detail.getByText('Storm')).toBeVisible();
    await expect(detail.getByText(ANCHOR.rainStorm)).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(detail).toHaveCount(0);
  });

  // Skipped: hero-tile chips render "High 81.0° · 3:48 PM" (full word
  // + decimal + timestamp) rather than the short "H 81°" from the old
  // whisker labels.  Reinstate with the new chip selector.
  test.skip('daily extremes show high and low on outside temp', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.getByText(new RegExp(`H ${DAILY_EXTREMES.outsideTempHigh}°`)).first()).toBeVisible();
    await expect(grid.getByText(new RegExp(`L ${DAILY_EXTREMES.outsideTempLow}°`)).first()).toBeVisible();
  });

  // Skipped: solar-uv is always in the Everyday composition regardless
  // of whether the station has a solar sensor; the tile handles the
  // null case internally.  This test's premise (tile absent when data
  // is null) no longer applies to the fixed layout.
  test.skip('solar-UV gauge does not render when data is null', async ({ page }) => {
    const grid = page.locator('[data-dashboard-grid]');
    await expect(grid.locator('text=W/m²')).toHaveCount(0);
  });
});

// Wind display toggle + layout-persistence flows below assert on the
// edit-mode / drag-grid surface removed in PR #373 (fixed persona
// layouts).  Skipped en bloc; the fixed layout's wind tile always
// shows the compass + rose, and there is no per-user layout state to
// persist.  Reinstate as new specs against the fixed layout in the
// e2e follow-up.
test.describe.skip('Wind tile display toggle', () => {
  // Auth cookie so writeUIPref's PUT /api/config succeeds and layout
  // preferences round-trip through the backend rather than only sitting
  // in localStorage.
  async function resetLayout(page: import('@playwright/test').Page) {
    // Reset backend-persisted layout via a page-context fetch — the
    // browser attaches the injected knf_session cookie automatically,
    // whereas page.request runs in its own APIRequestContext where the
    // cookie handling is unreliable.
    const status = await page.evaluate(async () => {
      const resp = await fetch('/api/config', {
        method: 'PUT',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify([{ key: 'ui_dashboard_layout', value: '' }]),
      });
      try { localStorage.removeItem('ui_dashboard_layout'); } catch {}
      return { ok: resp.ok, status: resp.status };
    });
    if (!status.ok) {
      throw new Error(`resetLayout: PUT /api/config failed with ${status.status}`);
    }
  }

  test.beforeEach(async ({ page }) => {
    await injectAuthCookie(page);
    // First navigation is needed so page.evaluate has a document to run in.
    const currentReady = page.waitForResponse(
      (resp) => resp.url().includes('/api/current') && resp.status() === 200,
    );
    await page.goto('/');
    await currentReady;
    await expect(page.getByText(`${ANCHOR.outsideTemp}°F`).first()).toBeVisible();

    await resetLayout(page);

    // Reload so the reset takes effect — the initial load already synced
    // the pre-reset value from the backend into React state.
    await page.reload();
    await expect(page.getByText(`${ANCHOR.outsideTemp}°F`).first()).toBeVisible();
  });

  test.afterAll(async ({ browser }) => {
    const ctx = await browser.newContext();
    const page = await ctx.newPage();
    await injectAuthCookie(page);
    await page.goto('/');
    await resetLayout(page);
    await ctx.close();
  });

  async function enterEditMode(page: import('@playwright/test').Page) {
    await page.getByRole('button', { name: 'Edit dashboard layout' }).click();
    // The Compass/Rose toggle only renders in edit mode.
    await expect(page.getByRole('button', { name: 'Switch to Rose' })).toBeVisible();
  }

  async function exitEditMode(page: import('@playwright/test').Page) {
    await page.getByRole('button', { name: 'Done' }).click();
    await expect(page.getByRole('button', { name: /^Switch to (Rose|Compass)$/ })).toHaveCount(0);
  }

  test('toggle button is edit-mode only', async ({ page }) => {
    await expect(page.getByRole('button', { name: 'Switch to Rose' })).toHaveCount(0);
    await enterEditMode(page);
    await expect(page.getByRole('button', { name: 'Switch to Rose' })).toBeVisible();
  });

  test('toggling flips front face from compass to rose and back', async ({ page }) => {
    await enterEditMode(page);

    // Compass shown initially — its cardinal + direction text is a
    // stand-in for "the compass face is mounted".
    await expect(
      page.getByText(`${ANCHOR.windCardinal} ${ANCHOR.windDirection}°`).first(),
    ).toBeVisible();

    await page.getByRole('button', { name: 'Switch to Rose' }).click();

    // WindRose-specific footer text — stronger than .highcharts-container
    // (which would match any Highcharts consumer if one is added to the
    // dashboard front face later). Renders only after WindRose's first
    // fetch resolves, so it's evidence the component is functional, not
    // just mounted (per #128 out-of-scope: not what the chart drew).
    await expect(page.getByText(/3h distribution \(calm filtered\)/)).toBeVisible();
    await expect(page.getByRole('button', { name: 'Switch to Compass' })).toBeVisible();

    await page.getByRole('button', { name: 'Switch to Compass' }).click();
    await expect(
      page.getByText(`${ANCHOR.windCardinal} ${ANCHOR.windDirection}°`).first(),
    ).toBeVisible();
    await expect(page.getByRole('button', { name: 'Switch to Rose' })).toBeVisible();
  });

  test('rose selection persists across reload via backend', async ({ page }) => {
    await enterEditMode(page);

    const layoutWrite = page.waitForResponse(
      (resp) =>
        resp.url().includes('/api/config') &&
        resp.request().method() === 'PUT' &&
        resp.status() === 200,
    );
    await page.getByRole('button', { name: 'Switch to Rose' }).click();
    await layoutWrite;

    await exitEditMode(page);

    const currentReady = page.waitForResponse(
      (resp) => resp.url().includes('/api/current') && resp.status() === 200,
    );
    await page.reload();
    await currentReady;

    // Rose survives reload — use the WindRose-specific footer, not the
    // generic .highcharts-container wrapper.
    await expect(page.getByText(/3h distribution \(calm filtered\)/)).toBeVisible();

    // Poll on the persisted layout — .highcharts-container mounting only
    // proves React state is rose (populated by the async syncUIPrefs).
    // The localStorage reconcile happens in the same syncUIPrefs pass but
    // isn't necessarily observable in the same microtask.
    await expect.poll(() =>
      page.evaluate(() => {
        const raw = localStorage.getItem('ui_dashboard_layout');
        if (!raw) return null;
        try {
          const layout = JSON.parse(raw);
          return layout.tiles.find((t: { tileId: string }) => t.tileId === 'wind')?.windDisplay ?? null;
        } catch {
          return null;
        }
      }),
    ).toBe('rose');
  });

  test('compass state is stored as absent windDisplay, not "compass"', async ({ page }) => {
    // Round-trip: rose -> compass, then inspect what actually got saved.
    // Wait for the rose write to land before setting up the compass
    // waiter — otherwise the compass waiter can race with, and match,
    // the still-pending rose PUT.
    await enterEditMode(page);

    const roseWrite = page.waitForResponse(
      (resp) =>
        resp.url().includes('/api/config') &&
        resp.request().method() === 'PUT' &&
        resp.status() === 200,
    );
    await page.getByRole('button', { name: 'Switch to Rose' }).click();
    await roseWrite;

    const compassWrite = page.waitForResponse(
      (resp) =>
        resp.url().includes('/api/config') &&
        resp.request().method() === 'PUT' &&
        resp.status() === 200,
    );
    await page.getByRole('button', { name: 'Switch to Compass' }).click();
    await compassWrite;

    const stored = await page.evaluate(() =>
      localStorage.getItem('ui_dashboard_layout'),
    );
    expect(stored).not.toBeNull();
    const layout = JSON.parse(stored!);
    const wind = layout.tiles.find((t: { tileId: string }) => t.tileId === 'wind');
    expect(wind).toBeDefined();
    // Compass is stored as absence — asserting === "compass" would be wrong.
    expect(wind).not.toHaveProperty('windDisplay');
  });
});
