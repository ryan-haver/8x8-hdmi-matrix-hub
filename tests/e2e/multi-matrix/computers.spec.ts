import AxeBuilder from '@axe-core/playwright';
import { type Page } from '@playwright/test';
import { type Bench, expect, test } from './support';

const endpoint = '**/api/multi-matrix/computers/admin';
const computer = (client_id: string, name: string, device_id: string | null, scene_ids: string[]) => ({
  client_id, name, source: device_id ? { device_id, port_id: 'out' } : null, scene_ids,
  control_only: !device_id, paired: true, online: true, stale: false,
});
type Computer = ReturnType<typeof computer>;
type Session = {
  session_id: string, scene_id: string, state: string,
  participants: { client_id: string, name: string, status: string }[],
};
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
const refresh = (page: Page) => button(page, 'Refresh status').click();
const code = 'example-one-use-code';

/** Simulate only the desktop clients and their admin endpoint. Read wiring and scenes from the running stack. */
async function clients(page: Page, computers: Computer[] = []) {
  const hub = {
    session: null as Session | null, computers, offline: false, version: undefined as number | undefined,
    calls: [] as Record<string, unknown>[], expiry: 180,
  };
  await page.route(endpoint, async (route) => {
    const request = route.request();
    expect(request.method()).toBe('POST');
    expect(new URL(request.url()).search).toBe('');
    const body = request.postDataJSON();
    hub.calls.push(body);
    if (hub.offline) return route.abort();
    let data: unknown = {};
    switch (body.action) {
      case 'list':
        data = { installation_id: 'bench', computers: hub.computers, session: hub.session,
          capabilities_version: hub.version };
        break;
      case 'issue':
        hub.computers.push({ ...computer('new', body.name, body.source?.device_id ?? null, body.scene_ids),
          paired: false, online: false });
        data = { code, client_id: 'new', expires_in: hub.expiry };
        break;
      case 'grant':
        hub.computers.find((pc) => pc.client_id === body.client_id)!.scene_ids = body.scene_ids;
        break;
      case 'revoke':
        hub.computers = hub.computers.filter((pc) => pc.client_id !== body.client_id);
        break;
      case 'request':
        hub.session = {
          session_id: 'group', scene_id: body.scene_id, state: 'invited',
          participants: hub.computers.filter((pc) => pc.source)
            .map(({ client_id, name }) => ({ client_id, name, status: 'invited' })),
        };
        data = hub.session;
        break;
      case 'stop':
        hub.session!.state = 'stopping';
        break;
      case 'clear':
        hub.session = null;
        break;
      default: throw new Error('Unexpected admin request');
    }
    await route.fulfill({ json: { success: true, data } });
  });
  return hub;
}

async function save(bench: Bench, scene_id: string, steps: unknown[]) {
  const scene = { scene_id, name: scene_id, scope: 'global', device_ids: ['bk-console', 'bk-pc', 'bk-rooms'], steps };
  await bench.api('put', `/scenes/${scene_id}`, { revision: null, scene });
}

test('only the Computers tab asks for admin access and a cancelled PIN can be retried', async ({ page }) => {
  const hub = await clients(page);
  await page.route(endpoint, (route) => route.fulfill({
    status: 403, json: { code: 'admin_pin_required', error: 'Admin PIN required' },
  }), { times: 1 });
  let prompts = 0;
  page.on('dialog', async (dialog) => {
    expect(dialog.message()).toContain('Admin PIN');
    prompts++;
    await dialog.dismiss();
  });
  await page.goto('/ui/multi-matrix');
  await expect(page.locator('[data-device="bk-pc"]')).toBeVisible();
  expect(prompts).toBe(0);
  expect(hub.calls).toEqual([]);
  await page.getByRole('link', { name: 'Computers' }).click();
  await expect(page.locator('#mm-problem')).toContainText('Admin PIN required');
  expect(prompts).toBe(1);
  await refresh(page);
  await expect(button(page, 'Pair a computer')).toBeVisible();
  expect(hub.calls).toEqual([{ action: 'list' }]);
});

test('pair a wired source, edit explicit grants, then revoke access on a narrow screen', async ({ page, bench }) => {
  const hub = await clients(page);
  await save(bench, 'manual', [{ kind: 'route', device_id: 'bk-pc', source_port_id: 'in1', destination_port_id: 'out1' }]);
  await page.setViewportSize({ width: 360, height: 780 });
  await page.goto('/ui/multi-matrix#computers');
  await button(page, 'Pair a computer').click();
  const cable = page.getByLabel('HDMI output and matrix input');
  await expect(cable.locator('option')).toHaveCount(6); // placeholder and five source cables
  await expect(page.getByRole('checkbox', { name: /manual/ })).toHaveCount(0);
  await page.getByLabel('Computer name').fill('Desk <PC>');
  await cable.selectOption('pc/out');
  await page.getByRole('checkbox', { name: /PC on the desk monitor/ }).check();
  await button(page, 'Create code').click();
  await expect(page.locator('.mm-pair-code code')).toHaveText(code);
  await expect(page.getByText('Waiting for pairing')).toBeVisible();
  expect(hub.calls[1]).toEqual({ action: 'issue', name: 'Desk <PC>', source: { device_id: 'pc', port_id: 'out' },
    scene_ids: ['desk'], setup_revision: expect.any(String), scene_revisions: { desk: expect.any(String) } });
  expect(page.url()).not.toContain(code);
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain(code);
  hub.computers[0].paired = true;
  hub.computers[0].online = true;
  await refresh(page);
  await expect(page.getByText('Online', { exact: true })).toBeVisible();
  await expect(page.getByText(code)).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(360);
  expect((await new AxeBuilder({ page }).analyze()).violations.map(({ id }) => id)).toEqual([]);
  await button(page, 'Edit access for Desk <PC>').click();
  await page.getByRole('checkbox', { name: /PC on the desk monitor/ }).uncheck();
  await button(page, 'Save access').click();
  await expect(page.getByText('No shared scenes', { exact: true })).toBeVisible();
  expect(hub.calls).toContainEqual({ action: 'grant', client_id: 'new', scene_ids: [],
    setup_revision: expect.any(String), scene_revisions: {} });
  await button(page, 'Revoke access for Desk <PC>').click();
  await button(page, 'Revoke access').click();
  await expect(page.getByText('No computers registered.')).toBeVisible();
  expect(hub.calls).toContainEqual({ action: 'revoke', client_id: 'new' });
});

test('control-only enrollment needs hub support and leaves every cable free', async ({ page }) => {
  const hub = await clients(page);
  await page.goto('/ui/multi-matrix#computers');
  await expect(button(page, 'Pair a computer')).toBeVisible();
  await expect(button(page, 'Pair for control only')).toHaveCount(0);
  hub.version = 1;
  await refresh(page);
  await button(page, 'Pair for control only').click();
  await expect(page.getByLabel('HDMI output and matrix input')).toHaveCount(0);
  await page.getByLabel('Computer name').fill('Controller');
  await page.getByRole('checkbox', { name: /PC on the desk monitor/ }).check();
  await button(page, 'Create code').click();
  await expect(page.locator('.mm-pair-code code')).toHaveText(code);
  await expect(page.getByText('Control only · No HDMI output')).toBeVisible();
  expect(hub.calls).toContainEqual({ action: 'issue', name: 'Controller', control_only: true,
    scene_ids: ['desk'], setup_revision: expect.any(String), scene_revisions: { desk: expect.any(String) } });
  hub.computers[0].paired = true;
  await refresh(page);
  await page.getByLabel('Shared scene', { exact: true }).selectOption('desk');
  await expect(button(page, 'Request scene')).toBeDisabled();
  await button(page, 'Edit access for Controller').click();
  await expect(page.getByLabel('HDMI output and matrix input')).toHaveCount(0);
  await button(page, 'Cancel').click();
  await button(page, 'Pair a computer').click();
  await expect(page.getByLabel('HDMI output and matrix input').locator('option')).toHaveCount(6);
});

test('the one-time code disappears at expiry without polling or reissuing it', async ({ page }) => {
  const hub = await clients(page);
  hub.expiry = 2;
  await page.goto('/ui/multi-matrix#computers');
  await button(page, 'Pair a computer').click();
  await page.getByLabel('Computer name').fill('Temporary');
  await page.getByLabel('HDMI output and matrix input').selectOption('pc/out');
  await button(page, 'Create code').click();
  await expect(page.getByText(code)).toBeVisible();
  await expect(page.getByText(code)).toHaveCount(0);
  expect(hub.calls.map((call) => call.action)).toEqual(['list', 'issue', 'list']);
});

test('two senders can decline or report ready, live and stopping. Recovery requires physical verification', async ({ page, bench }) => {
  const show = (device_id: string, screen: string, via: string[]) => ({
    kind: 'show_source', source: { device_id, port_id: 'out' }, destination: { device_id: screen, port_id: 'in' }, via,
  });
  await save(bench, 'group-show', [
    show('pc', 'monitor', []), { kind: 'wait', milliseconds: 500 }, show('console-1', 'room-1', ['cable-8']),
  ]);
  const hub = await clients(page, [
    computer('one', 'Desk', 'pc', ['group-show']), computer('two', 'Studio', 'console-1', ['group-show']),
  ]);
  await page.goto('/ui/multi-matrix#computers');
  const request = async () => {
    await page.getByLabel('Shared scene', { exact: true }).selectOption('group-show');
    await expect(page.getByText('Desk PC → Desk monitor')).toBeVisible();
    await button(page, 'Request scene').click();
    await expect(page.getByText('Studio — invited')).toBeVisible();
    await expect(button(page, 'Request scene')).toHaveCount(0);
  };
  await request();
  hub.session!.participants[1].status = 'declined';
  hub.session!.state = 'stopping';
  await refresh(page);
  await expect(page.getByText('Studio — declined')).toBeVisible();
  hub.session = null;
  await refresh(page);
  await request();
  const sent = hub.calls.filter((call) => call.action === 'request');
  expect(sent).toHaveLength(2);
  expect(sent[0]).toEqual({ action: 'request', scene_id: 'group-show', request_id: expect.stringMatching(/^[a-z0-9]+$/),
    revision: expect.any(String), setup_revision: expect.any(String) });
  expect(sent[0].request_id).not.toBe(sent[1].request_id);
  hub.session!.state = 'preparing';
  hub.session!.participants[0].status = 'ready';
  await refresh(page);
  await expect(page.getByText('Desk — ready')).toBeVisible();
  hub.session!.state = 'live';
  await refresh(page);
  await expect(page.locator('[data-session="live"]')).toBeVisible();
  await button(page, 'Stop session').click();
  await expect(page.locator('[data-session="stopping"]')).toBeVisible();
  expect(hub.calls).toContainEqual({ action: 'stop', session_id: 'group' });
  hub.session!.state = 'uncertain';
  hub.computers[0].stale = true;
  await page.reload();
  await expect(page.getByText('Status out of date')).toBeVisible();
  await expect(page.locator('[data-session="uncertain"]')).toContainText('Output may still be active');
  await button(page, 'Clear after physical check').click();
  await button(page, 'Keep blocked').click();
  expect(hub.calls.some((call) => call.action === 'clear')).toBe(false);
  await button(page, 'Clear after physical check').click();
  await button(page, 'Yes, all disconnected').click();
  await expect(button(page, 'Request scene')).toBeDisabled();
  expect(hub.calls).toContainEqual({ action: 'clear', session_id: 'group', verified_off: true });
  hub.offline = true;
  await refresh(page);
  await expect(page.getByText(/Current status unknown/)).toBeVisible();
  await expect(button(page, 'Request scene')).toHaveCount(0);
});
