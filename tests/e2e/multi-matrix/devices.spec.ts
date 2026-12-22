import AxeBuilder from '@axe-core/playwright';
import { expect, test } from './support';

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
  page.once('dialog', async (dialog) => {
    expect(dialog.message()).toContain('Looking at the picture is not enough');
    await dialog.accept('switched off and on');
  });
  await warning.first().getByRole('button', { name: 'Allow again' }).click();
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
