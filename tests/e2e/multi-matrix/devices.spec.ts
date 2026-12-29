import AxeBuilder from '@axe-core/playwright';
import { expect, test } from './support';

test('a startup retry recovers the requested section after a lost answer', async ({ page }) => {
  await page.route('**/api/multi-matrix', (route) => route.abort(), { times: 1 });
  await page.goto('/ui/multi-matrix#setup');
  await expect(page.getByRole('button', { name: 'Try again' })).toBeVisible();
  await page.locator('a[href="#mm-view"]').focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('#mm-view')).toBeFocused();
  await expect(page).toHaveURL(/#setup$/);
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(page.locator('#mm-problem')).toBeHidden();
  await expect(page.getByRole('heading', { name: 'Cables', exact: true })).toBeVisible();
  await expect(page.locator('#mm-tabs a[aria-current]')).toHaveText('Setup');
});

test('live cards drop stale state on failure and recover with edits made elsewhere', async ({ page, bench }) => {
  let offline = false;
  await page.route('**/api/multi-matrix/setup', (route) => offline ? route.abort() : route.continue());
  await page.goto('/ui/multi-matrix');
  const pc = page.locator('[data-device="bk-pc"]');
  await expect(pc.getByRole('heading')).toHaveText('PC matrix');
  offline = true;
  await expect(page.getByText('Matrix status is unavailable.', { exact: false })).toBeVisible({ timeout: 15_000 });
  await expect(page.locator('.mm-card')).toHaveCount(0);
  const { revision, setup } = await bench.api('get', '/setup');
  const device = setup.devices.find((d: { device_id: string }) => d.device_id === 'bk-pc');
  device.name = 'Renamed desk';
  device.ports.find((p: { port_id: string }) => p.port_id === 'out3').name = 'Projector';
  await bench.api('put', '/setup', { revision, setup });
  offline = false;
  await expect(pc.getByRole('heading')).toHaveText('Renamed desk', { timeout: 15_000 });
  await expect(pc.locator('[data-port="out3"] th')).toHaveText('Projector');
  await expect(page.locator('#mm-problem')).toBeHidden();
});

test('a pending poll preserves a newer error until a fresh poll succeeds', async ({ page }) => {
  await page.goto('/ui/multi-matrix');
  await expect(page.locator('.mm-card')).toHaveCount(3);
  const visible = await page.evaluate(async () => {
    const { repeat, showProblem } = (window as any).MultiMatrix;
    const controller = new AbortController();
    const messages: string[] = [];
    await repeat(0, controller.signal, async () => {
      const box = document.getElementById('mm-problem')!;
      messages.push(box.hidden ? '' : box.textContent!);
      if (messages.length === 1) showProblem(new Error('Release failed'));
      if (messages.length === 3) controller.abort();
    });
    return messages;
  });
  expect(visible).toEqual(['', 'Release failed', '']);
});

test('polling releases completed timers and stops immediately on leaving', async ({ page }) => {
  await page.goto('/ui/multi-matrix');
  const counts = await page.evaluate(async () => {
    const { pause, repeat } = (window as any).MultiMatrix;
    const controller = new AbortController();
    const signal = controller.signal;
    const listeners = new Set();
    const add = signal.addEventListener.bind(signal);
    const remove = signal.removeEventListener.bind(signal);
    signal.addEventListener = (type, listener, options) => {
      listeners.add(listener);
      add(type, listener, options);
    };
    signal.removeEventListener = (type, listener, options) => {
      listeners.delete(listener);
      remove(type, listener, options);
    };
    let polls = 0;
    let peak = 0;
    await repeat(0, signal, async () => {
      peak = Math.max(peak, listeners.size);
      if (++polls === 25) controller.abort();
    });
    const next = new AbortController();
    const pending = pause(60_000, next.signal);
    next.abort();
    await pending;
    await pause(60_000, next.signal);
    return { polls, peak, remaining: listeners.size };
  });
  expect(counts).toEqual({ polls: 25, peak: 0, remaining: 0 });
});

test('shows every matrix and what its outputs show', async ({ page }) => {
  await page.goto('/ui/multi-matrix');
  await expect(page.locator('.mm-card')).toHaveCount(3);
  await expect(page.locator('.mm-card[data-state="ready"]')).toHaveCount(3);
  const pc = page.locator('[data-device="bk-pc"]');
  await expect(pc.getByRole('heading')).toHaveText('PC matrix');
  await expect(pc.locator('[data-port="out3"] td')).toHaveText('Input 3');
  await page.screenshot({ path: 'test-results/mm-wide.png' });
});

test('says when a matrix is lost and comes back by itself', async ({ page, bench }) => {
  await page.goto('/ui/multi-matrix');
  const rooms = page.locator('[data-device="bk-rooms"]');
  await expect(rooms).toHaveAttribute('data-state', 'ready');
  await bench.faults('bk-rooms', { drop_http: true });
  await expect(rooms).not.toHaveAttribute('data-state', 'ready', { timeout: 20_000 });
  await expect(page.locator('[data-device="bk-pc"]')).toHaveAttribute('data-state', 'ready');
  await bench.faults('bk-rooms', { drop_http: false });
  await expect(rooms).toHaveAttribute('data-state', 'ready', { timeout: 20_000 });
});

test('a blocked output is allowed again only after the matrix was switched off and on', async ({ page, bench }) => {
  await bench.faults('bk-pc', { hang_http: true, comheads: ['video switch'] });
  await bench.show('bk-pc', 1, 7);
  await bench.api('post', '/scenes/desk/run', { idempotency_key: `block-${Date.now()}` });
  await page.goto('/ui/multi-matrix');
  const warning = page.locator('[data-device="bk-pc"] .mm-warning');
  await expect(warning.first()).toBeVisible({ timeout: 30_000 });
  await bench.faults('bk-pc', { hang_http: false });
  const blocked = await warning.count();
  const allow = warning.first().getByRole('button', { name: 'Allow again' });
  await allow.focus();
  const before = await allow.elementHandle();
  await page.waitForFunction((button) => !button.isConnected, before);
  await expect(allow).toBeFocused();
  page.once('dialog', async (dialog) => {
    expect(dialog.message()).toContain('Looking at the picture is not enough');
    await dialog.accept('switched off and on');
  });
  await page.keyboard.press('Enter');
  await expect(warning).toHaveCount(blocked - 1);
});

test('the plain requests of api.js work here, which the PIN prompt needs', async ({ page }) => {
  await page.goto('/ui/multi-matrix');
  expect(await page.evaluate(() => (window as any).api.get('/api/health'))).toBeTruthy();
});

test('works on a phone and for a screen reader', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  await page.goto('/ui/multi-matrix');
  await expect(page.locator('.mm-card')).toHaveCount(3);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
  await page.screenshot({ path: 'test-results/mm-narrow.png' });
  const { violations } = await new AxeBuilder({ page }).analyze();
  expect(violations.map((item) => `${item.id}: ${item.nodes[0].target}`)).toEqual([]);
});

test('a name is never read as markup', async ({ page, bench }) => {
  const { revision, setup } = await bench.api('get', '/setup');
  setup.devices.find((device: any) => device.device_id === 'bk-pc').name = '<img src=x onerror=alert(1)>';
  await bench.api('put', '/setup', { revision, setup });
  await page.goto('/ui/multi-matrix');
  await expect(page.locator('[data-device="bk-pc"] h2')).toHaveText('<img src=x onerror=alert(1)>');
  await expect(page.locator('.mm-card img')).toHaveCount(0);
});

test('the main screen links here', async ({ page }) => {
  await page.goto('/ui');
  await page.locator('#menu-toggle').click();
  await page.getByRole('link', { name: 'All matrices' }).click();
  await expect(page).toHaveURL(/\/ui\/multi-matrix/);
});


test('an unrecorded switch requires journal recovery before manual release', async ({ page }) => {
  await page.route('**/api/multi-matrix/devices', async route => {
    const response = await route.fetch();
    const json = await response.json();
    const pc = json.data.find((state: { device_id: string }) => state.device_id === 'bk-pc');
    pc.fences = [{ port_id: 'out3', run_id: null, step_id: null, recovery_required: true }];
    await route.fulfill({ response, json });
  });
  await page.goto('/ui/multi-matrix');
  const row = page.locator('[data-device="bk-pc"] [data-port="out3"]');
  await expect(row).toContainText('restart the hub');
  await expect(row.getByRole('button', { name: 'Allow again' })).toHaveCount(0);
});
