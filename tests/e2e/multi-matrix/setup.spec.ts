import AxeBuilder from '@axe-core/playwright';
import type { Page } from '@playwright/test';
import { type Bench, expect, HUB_URL, MATRICES, PORT, test } from './support';

const EMPTY = {
  time_zone: 'UTC', devices: [], connections: [], clients: [],
  policy: { private_sources: [], capture_inputs: [], protected_inputs: [] },
};

/** Open Setup. */
async function open(page: Page) {
  await page.goto('/ui/multi-matrix#setup');
  await expect(page.getByRole('heading', { name: 'Cables', exact: true })).toBeVisible();
}

const said = (page: Page) => page.locator('.mm-save').getByRole('status');
const save = (page: Page) => page.getByRole('button', { name: 'Save', exact: true }).click();
const part = (page: Page, name: string) => page.getByRole('region', { name, exact: true });
const card = (page: Page, device: string) => page.locator(`[data-device="${device}"]`);
const saved = async (bench: Bench) => (await bench.api('get', '/setup')).setup;

async function empty(bench: Bench) {
  for (const { revision, scene } of await bench.api('get', '/scenes')) {
    await bench.api('delete', `/scenes/${scene.scene_id}?revision=${revision}`);
  }
  const { revision } = await bench.api('get', '/setup');
  await bench.api('put', '/setup', { revision, setup: EMPTY });
}

async function find(page: Page, index: number, login = ['', '']) {
  await page.getByLabel('Address', { exact: true }).fill('127.0.0.1');
  await page.getByLabel('Port', { exact: true }).fill(String(PORT + 1 + index));
  await page.getByLabel('User', { exact: true }).fill(login[0]);
  await page.getByLabel('Password', { exact: true }).fill(login[1]);
  await page.getByRole('button', { name: 'Find', exact: true }).click();
}

async function addDevice(page: Page, name: string, kind: RegExp) {
  const form = page.getByRole('form', { name: 'Add a source, a display or another device' });
  await form.getByLabel('Name').fill(name);
  const choice = form.getByLabel('What it is');
  await choice.selectOption(await choice.locator('option', { hasText: kind }).getAttribute('value'));
  await form.getByRole('button', { name: 'Add this device' }).click();
  await expect(said(page)).toContainText(`Added ${name}.`);
}

async function addCable(page: Page, from: string, to: string) {
  await page.getByLabel('From the output').selectOption({ label: from });
  await page.getByLabel('To the input').selectOption({ label: to });
  await page.getByRole('button', { name: 'Add this cable' }).click();
  await expect(said(page)).toContainText(`Added the cable ${from} → ${to}.`);
}

test('an empty hub becomes a working setup of three matrices', async ({ page, bench }) => {
  test.setTimeout(90_000);
  await empty(bench);
  await open(page);
  await expect(page.getByLabel('Time zone for schedules')).toHaveValue('UTC'); // the browser of the tests is in UTC
  await page.getByLabel('Time zone for schedules').selectOption('Europe/Paris');

  for (const [index, name] of ['Consoles', 'PC matrix', 'Rooms'].entries()) {
    await find(page, index);
    const form = page.getByRole('form', { name: 'Add a matrix' });
    await expect(form.locator('dd')).toHaveText(['BK-808', /^V?\d/, new RegExp(`0${'ABC'[index]}$`, 'i')]);
    await form.getByLabel('Name').fill(name);
    await form.getByRole('button', { name: 'Add this matrix' }).click();
    await expect(said(page)).toContainText(`Added ${name}.`);
  }
  await addDevice(page, 'Desk PC', /^Source/);
  await addDevice(page, 'Télé du salon', /^Display/);
  await addDevice(page, 'Capture card', /^Capture/);
  await addCable(page, 'Desk PC, HDMI', 'PC matrix, Input 1');
  await addCable(page, 'PC matrix, Output 1', 'Rooms, Input 1');
  await addCable(page, 'Rooms, Output 2', 'Télé du salon, HDMI');
  await addCable(page, 'PC matrix, Output 2', 'Capture card, HDMI');
  await page.getByRole('group', { name: 'Private sources' }).getByLabel('Desk PC, HDMI').check();
  expect((await saved(bench)).devices).toEqual([]); // nothing counts before Save
  await save(page);
  await expect(said(page)).toContainText('Saved.');

  const setup = await saved(bench);
  expect(setup.time_zone).toBe('Europe/Paris');
  expect(setup.devices.map((device: any) => device.device_id))
    .toEqual(['consoles', 'pc-matrix', 'rooms', 'desk-pc', 'tele-du-salon', 'capture-card']);
  expect(setup.devices[0].ports).toHaveLength(16);
  expect(setup.policy.private_sources).toEqual([{ device_id: 'desk-pc', port_id: 'out1' }]);
  expect(setup.policy.capture_inputs).toEqual([{ device_id: 'capture-card', port_id: 'in1' }]);
  await expect.poll(async () => (await bench.api('get', '/devices')).map((device: any) => device.state), { timeout: 20_000 })
    .toEqual(['ready', 'ready', 'ready']);

  // It works: the picture gets from the PC to the TV through two matrices, and never to the capture card.
  const show = (sink: string) => ({
    scene_id: 'tv', name: 'TV', scope: 'global', device_ids: ['pc-matrix', 'rooms'],
    steps: [{ kind: 'show_source', source: { device_id: 'desk-pc', port_id: 'out1' }, destination: { device_id: sink, port_id: 'in1' }, via: [] }],
  });
  await bench.api('put', '/scenes/tv', { revision: null, scene: show('tele-du-salon') });
  await bench.api('post', '/scenes/tv/run', { idempotency_key: `setup-${Date.now()}` });
  await expect.poll(async () => (await bench.routes('bk-rooms'))[1]).toBe(1);
  const refused = await page.request.post(`${HUB_URL}/api/multi-matrix/preview`, { data: { scene: show('capture-card') } });
  expect((await refused.json()).code).toBe('policy_rejected');
});

test('suggests the time zone of the browser for an empty hub only', async ({ browser, bench }) => {
  const context = await browser.newContext({ baseURL: HUB_URL, timezoneId: 'America/Denver' });
  const page = await context.newPage();
  await open(page);
  await expect(page.getByLabel('Time zone for schedules')).toHaveValue('America/New_York');
  await empty(bench);
  await page.reload();
  await expect(page.getByLabel('Time zone for schedules')).toHaveValue('America/Denver');
  await page.getByRole('link', { name: 'Matrices' }).click(); // a suggestion is no change of the user
  await expect(page.getByText('No matrix is set up yet')).toBeVisible();
  await context.close();
});

test('says why no matrix was found', async ({ page, bench }) => {
  test.setTimeout(60_000);
  await open(page);
  const problem = page.locator('#mm-find-problem');
  await find(page, 2, ['Admin', 'wrong-one']);
  await expect(problem).toContainText('did not accept the login');
  await expect(page.getByLabel('User', { exact: true })).toBeFocused();
  await bench.faults('bk-rooms', { drop_http: true });
  await find(page, 2);
  await expect(problem).toContainText('refused or broken off');
  await bench.faults('bk-rooms', { drop_http: false, hang_http: true });
  await find(page, 2);
  await expect(problem).toContainText('No answer from 127.0.0.1', { timeout: 20_000 });
  await bench.faults('bk-rooms', { hang_http: false });
  await find(page, 2);
  await expect(problem).toContainText('already set up as “Room matrix”');

  // These cannot be made with a simulator without asking a name server or another device.
  const answers: Array<[object, string]> = [
    [{ found: false, problem: 'not_found' }, 'does not know the name'],
    [{ found: false, problem: 'other' }, 'does not know why'],
    [{ found: true, model_id: 'uhd-808', firmware: '1', hardware_address: '02:00:00:00:00:99' }, 'cannot control this model'],
  ];
  for (const [data, text] of answers) {
    await page.route('**/devices/identify', (route) => route.fulfill({ json: { success: true, data, error: null } }), { times: 1 });
    await find(page, 2);
    await expect(problem).toContainText(text);
  }
  await page.getByLabel('Address', { exact: true }).fill('http://192.0.2.10');
  await page.getByRole('button', { name: 'Find', exact: true }).click();
  await expect(problem).toContainText('without http://');
});

for (const sameAddress of [false, true]) {
  test(`a login is saved and never shown again (replacement at ${sameAddress ? 'same' : 'new'} address)`, async ({ page, bench }) => {
    await empty(bench);
    await open(page);
    await find(page, 0, ['Admin', 'admin']);
    const inPage = () => page.evaluate(() => [document.documentElement.outerHTML,
      ...[...document.querySelectorAll('input')].map((item) => item.value)].join('\n').toLowerCase());
    await page.getByRole('form', { name: 'Add a matrix' }).getByLabel('Name').fill('Consoles'); // there once it is found
    expect(await inPage()).not.toContain('admin');
    await page.getByRole('button', { name: 'Add this matrix' }).click();
    await expect(card(page, 'consoles')).toContainText('A new login is ready to be saved.');
    const request = page.waitForRequest((item) => item.method() === 'PUT');
    await save(page);
    expect((await request).postDataJSON().logins).toEqual({ consoles: { user: 'Admin', password: 'admin' } });
    await expect(card(page, 'consoles')).toContainText('A login is saved.');
    expect(await inPage()).not.toContain('admin');
    await page.reload();
    await expect(card(page, 'consoles')).toContainText('A login is saved.');
    expect(await inPage()).not.toContain('admin');

    // The next save must not send it again, and a new address says beforehand that the login stays behind.
    await card(page, 'consoles').getByRole('button', { name: /Change address/ }).click();
    await expect(page.locator('#mm-find-login')).toContainText('the hub drops it when the address changes');
    if (sameAddress) {
      const data = { found: true, model_id: 'bk-808', firmware: '1', hardware_address: '02:00:00:00:00:99' };
      await page.route('**/devices/identify', (route) => route.fulfill({ json: { success: true, data, error: null } }), { times: 1 });
    }
    await find(page, sameAddress ? 0 : 1);
    await expect(page.getByText('This is not the matrix that was here before.')).toBeVisible();
    await page.getByRole('button', { name: 'Use it as the replacement' }).click();
    await expect(card(page, 'consoles')).toContainText(sameAddress
      ? 'The saved login does not move to the replacement matrix.'
      : 'The saved login does not move to the new address.');
    const second = page.waitForRequest((item) => item.method() === 'PUT');
    await save(page);
    expect((await second).postDataJSON().logins).toEqual({});
    await expect(card(page, 'consoles')).toContainText('It uses the normal login of the hub.');
    expect((await bench.api('get', '/setup')).logins).toEqual([]);
  });
}

test('shows the cables like the back of a matrix, and an input takes only one', async ({ page, bench }) => {
  await open(page);
  const back = part(page, 'Cables').getByRole('article', { name: 'PC matrix' });
  const inputs = back.getByRole('table', { name: /Inputs/ }).locator('tbody tr');
  await expect(inputs).toHaveCount(8);
  await expect(inputs.nth(0)).toContainText('Desk PC, HDMI');
  await expect(inputs.nth(1)).toContainText('No cable');
  await expect(inputs.nth(7)).toContainText('Console matrix, Output 8');
  const taken = page.getByLabel('To the input').locator('option', { hasText: 'PC matrix, Input 1' });
  await expect(taken).toHaveText('PC matrix, Input 1 (has a cable)');
  await expect(taken).toBeDisabled();
  await addCable(page, 'Room matrix, Output 5', 'PC matrix, Input 2');
  await expect(inputs.nth(1)).toContainText('Room matrix, Output 5');
  await expect(page.getByLabel('To the input').locator('option', { hasText: 'PC matrix, Input 2' })).toBeDisabled();
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  const ids = (await saved(bench)).connections.map((cable: any) => cable.connection_id);
  expect(new Set(ids).size).toBe(17);
});

test('a new name shows everywhere and changes no ID', async ({ page, bench }) => {
  await open(page);
  await card(page, 'console-1').getByLabel('Name', { exact: true }).fill('Blue <b>box</b>');
  await expect(part(page, 'Cables').getByRole('article', { name: 'Console matrix' })).toContainText('Blue <b>box</b>, HDMI');
  await expect(page.getByRole('group', { name: 'Private sources' }).getByLabel('Blue <b>box</b>, HDMI')).toBeVisible();
  await card(page, 'bk-pc').getByText('Ports and their names').click();
  await card(page, 'bk-pc').getByLabel('Input 1', { exact: true }).fill('Desk');
  await expect(page.locator('[data-port="bk-pc/in1"]')).toContainText('Desk');
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  const setup = await saved(bench);
  expect(setup.devices.find((device: any) => device.device_id === 'console-1').name).toBe('Blue <b>box</b>');
  expect(setup.devices.find((device: any) => device.device_id === 'bk-pc').ports[0]).toMatchObject({ port_id: 'in1', name: 'Desk' });
});

test('the ID of a removed device is not used again', async ({ page, bench }) => {
  await open(page);
  await addDevice(page, 'Console 1', /^Source/);
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  await card(page, 'console-1-2').getByRole('button', { name: 'Remove Console 1' }).click();
  await expect(card(page, 'console-1-2')).toHaveCount(0);
  await addDevice(page, 'Console 1', /^Source/);
  await expect(card(page, 'console-1-3')).toBeVisible();
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  expect((await saved(bench)).devices.map((device: any) => device.device_id)).toContain('console-1-3');
  await page.reload();
  await addDevice(page, 'Console 1', /^Source/);
  await expect(card(page, 'console-1-4')).toBeVisible();
  await save(page);
  await expect(said(page)).toContainText('Saved.');
});

test('rules are saved with what they do and what they do not cover', async ({ page, bench }) => {
  await open(page);
  const rules = part(page, 'Rules');
  await expect(rules).toContainText('The rules cover shared scenes only.');
  await expect(rules).toContainText('The old screen for a single matrix');
  await rules.getByRole('group', { name: 'Protected displays' }).getByLabel('Room 1 TV, HDMI').check();
  await rules.getByRole('group', { name: 'Private sources' }).getByLabel('Desk PC, HDMI').uncheck();
  await rules.getByRole('group', { name: 'Inputs that record or stream' }).getByLabel('Desk monitor, HDMI').check();
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  expect((await saved(bench)).policy).toEqual({
    private_sources: [],
    capture_inputs: [{ device_id: 'capture', port_id: 'in' }, { device_id: 'monitor', port_id: 'in' }],
    protected_inputs: [{ device_id: 'room-1', port_id: 'in' }],
  });
});

test('new and previously unmarked capture ports stay protected across edits and reload', async ({ page, bench }) => {
  await empty(bench);
  await open(page);
  await addDevice(page, 'Recorder', /^Capture/);
  await card(page, 'recorder').getByText('Ports and their names').click();
  await card(page, 'recorder').getByRole('button', { name: 'Add an input to Recorder' }).click();
  const second = page.getByRole('group', { name: 'Inputs that record or stream' }).getByLabel('Recorder, HDMI 2');
  await expect(second).toBeChecked();
  await expect(second).toBeDisabled();
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  expect((await saved(bench)).policy.capture_inputs).toEqual([
    { device_id: 'recorder', port_id: 'in1' }, { device_id: 'recorder', port_id: 'in2' },
  ]);
  await page.reload();
  await expect(second).toBeChecked();

  // Simulate a legacy setup response even if this hub already normalizes old documents.
  await page.route('**/api/multi-matrix/setup', async (route) => {
    const response = await route.fetch();
    const json = await response.json();
    json.data.setup.policy.capture_inputs.pop();
    await route.fulfill({ response, json });
  }, { times: 1 });
  await page.reload();
  await expect(part(page, 'Rules')).toContainText('left out recording inputs: Recorder, HDMI 2');
  await expect(second).toBeChecked();
  await expect(second).toBeDisabled();
});

test('a capture card in a PC has to be a device of its own', async ({ page }) => {
  await open(page);
  await expect(part(page, 'Sources, displays and other devices')).toContainText('A capture card inside a PC is a device of its own.');
  await card(page, 'pc').getByText('Ports and their names').click();
  await card(page, 'pc').getByRole('button', { name: 'Add an input to Desk PC' }).click();
  await expect(card(page, 'pc')).toContainText('add the card as a device of its own');
});

test('removing a matrix takes its cables, rules and open forms along', async ({ page, bench }) => {
  await empty(bench);
  await open(page);
  await find(page, 0);
  await page.getByRole('form', { name: 'Add a matrix' }).getByLabel('Name').fill('Consoles');
  await page.getByRole('button', { name: 'Add this matrix' }).click();
  await addDevice(page, 'Desk PC', /^Source/);
  await addCable(page, 'Desk PC, HDMI', 'Consoles, Input 1');
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  await card(page, 'consoles').getByRole('button', { name: /Change address/ }).click();
  await page.getByLabel('From the output').selectOption({ label: 'Consoles, Output 1' });
  await card(page, 'consoles').getByRole('button', { name: 'Remove Consoles' }).click();
  await expect(said(page)).toContainText('Removed Consoles and 1 cable.');
  await expect(page.getByRole('form', { name: 'Add a matrix' })).toBeVisible();
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  expect(await saved(bench)).toMatchObject({ devices: [{ device_id: 'desk-pc' }], connections: [] });
});

test('a typed login goes with its removed matrix and does not stop the next save', async ({ page, bench }) => {
  await empty(bench);
  await open(page);
  await find(page, 0, ['Admin', 'admin']);
  await page.getByRole('form', { name: 'Add a matrix' }).getByLabel('Name').fill('Consoles');
  await page.getByRole('button', { name: 'Add this matrix' }).click();
  await card(page, 'consoles').getByRole('button', { name: 'Remove Consoles' }).click();
  await expect(card(page, 'consoles')).toHaveCount(0);
  await addDevice(page, 'Desk PC', /^Source/);
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  expect(await saved(bench)).toMatchObject({ devices: [{ device_id: 'desk-pc' }] });
});

test('what a scene uses stays, and the scene is named', async ({ page, bench }) => {
  await open(page);
  await card(page, 'monitor').getByRole('button', { name: 'Remove Desk monitor' }).click();
  await expect(said(page)).toContainText('Not removed. The scene “PC on the desk monitor” uses Desk monitor, HDMI.');
  await expect(card(page, 'monitor')).toBeVisible();
  await part(page, 'Cables').getByRole('button', { name: /Remove the cable Console matrix, Output 1/ }).first().click();
  await expect(said(page)).toContainText('Not removed. The scene “Four consoles in the rooms” uses the cable');

  // Somebody makes the scene after the device left the draft: now the hub refuses.
  const { revision, scene } = (await bench.api('get', '/scenes')).find((item: any) => item.scene.scene_id === 'desk');
  await bench.api('delete', `/scenes/desk?revision=${revision}`);
  await card(page, 'monitor').getByRole('button', { name: 'Remove Desk monitor' }).click();
  await expect(said(page)).toContainText('Removed Desk monitor and 1 cable.');
  await bench.api('put', '/scenes/desk', { revision: null, scene });
  await save(page);
  await expect(said(page)).toContainText('Not saved. The scene “PC on the desk monitor” uses Desk monitor, HDMI.');
  expect((await saved(bench)).devices.some((device: any) => device.device_id === 'monitor')).toBe(true);
});

test('a refused save points at the field', async ({ page, bench }) => {
  await open(page);
  const name = card(page, 'room-3').getByLabel('Name', { exact: true });
  await name.fill('  ');
  await save(page);
  await expect(name).toBeFocused();
  await expect(name).toHaveAttribute('aria-invalid', 'true');
  await expect(name).toHaveAccessibleDescription('The name is a text of 1 to 80 characters.');
  await expect(said(page)).toContainText('Not saved. The name is a text of 1 to 80 characters.');
  await name.fill('Attic TV');
  const summary = card(page, 'bk-rooms').getByText('Ports and their names');
  await summary.click();
  await card(page, 'bk-rooms').getByLabel('Output 8', { exact: true }).fill('');
  await summary.click(); // closed again: the refusal has to open it
  await save(page);
  await expect(card(page, 'bk-rooms').getByLabel('Output 8', { exact: true })).toBeFocused();
  await card(page, 'bk-rooms').getByLabel('Output 8', { exact: true }).fill('Attic');
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  await expect(page.locator('.mm-field-error')).toHaveCount(0);
  expect((await saved(bench)).devices.find((device: any) => device.device_id === 'room-3').name).toBe('Attic TV');
});

test('two browsers that save at the same time', async ({ page, browser, bench }) => {
  const context = await browser.newContext({ baseURL: HUB_URL, extraHTTPHeaders: { 'X-Forwarded-For': '10.9.9.9' } });
  const other = await context.newPage();
  await open(page);
  await open(other);
  await card(page, 'room-1').getByLabel('Name', { exact: true }).fill('My name');
  await card(other, 'room-2').getByLabel('Name', { exact: true }).fill('Their name');
  await save(other);
  await expect(said(other)).toContainText('Saved.');
  await save(page);
  const conflict = part(page, 'Somebody else saved the setup meanwhile');
  await expect(conflict).toContainText('Renamed: Room 2 TV is now Their name');
  await expect(conflict).toContainText('Renamed: Room 1 TV is now My name');
  await expect(card(page, 'room-1').getByLabel('Name', { exact: true })).toHaveValue('My name');
  const names = async () => (await saved(bench)).devices.map((device: any) => device.name);
  expect(await names()).toContain('Their name');

  // Pressing Save once more is not a choice, and must not overwrite either.
  await save(page);
  await expect(said(page)).toContainText('somebody else saved');
  expect(await names()).toContain('Their name');
  await conflict.getByRole('button', { name: /Save my version/ }).click();
  await expect(said(page)).toContainText('Saved.');
  expect(await names()).toEqual(expect.arrayContaining(['My name', 'Room 2 TV']));

  // The other browser is behind now, and takes what is saved.
  await card(other, 'room-4').getByLabel('Name', { exact: true }).fill('Lost');
  await save(other);
  await other.getByRole('button', { name: /Use their version/ }).click();
  await expect(card(other, 'room-1').getByLabel('Name', { exact: true })).toHaveValue('My name');
  await expect(card(other, 'room-4').getByLabel('Name', { exact: true })).toHaveValue('Room 4 TV');
  expect(await names()).not.toContain('Lost');
  await context.close();
});

test('a lost answer is not called saved, and saving again settles it', async ({ page, bench }) => {
  await open(page);
  await card(page, 'room-1').getByLabel('Name', { exact: true }).fill('Kept');
  await page.route('**/api/multi-matrix/setup', async (route) => {
    await route.fetch(); // it arrives, but the answer gets lost
    await route.abort();
  }, { times: 1 });
  await save(page);
  await expect(said(page)).toContainText('it is unknown whether your changes are saved');
  await expect(card(page, 'room-1').getByLabel('Name', { exact: true })).toHaveValue('Kept');
  await save(page);
  await expect(said(page)).toHaveText('Saved.');
  expect((await saved(bench)).devices.some((device: any) => device.name === 'Kept')).toBe(true);
});

test('leaving with unsaved changes asks first', async ({ page, bench }) => {
  await open(page);
  await card(page, 'room-1').getByLabel('Name', { exact: true }).fill('Draft');
  await page.getByRole('link', { name: 'Skip to main content' }).focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('#mm-view')).toBeFocused();
  await expect(page).toHaveURL(/#setup$/);
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await page.getByRole('link', { name: 'Matrices' }).click();
  const question = page.getByRole('dialog');
  await expect(question).toContainText('You have unsaved changes.');
  await page.keyboard.press('Escape');
  await expect(question).toHaveCount(0);
  await expect(page).toHaveURL(/#setup$/);
  await expect(card(page, 'room-1').getByLabel('Name', { exact: true })).toHaveValue('Draft');

  let asked = 0;
  page.on('dialog', async (dialog) => { asked += 1; await dialog.dismiss(); });
  await page.getByRole('link', { name: 'Back to the main screen' }).click();
  await expect.poll(() => asked).toBe(1);
  await expect(page).toHaveURL(/#setup$/);

  await page.getByRole('link', { name: 'Matrices' }).click();
  await question.getByRole('button', { name: 'Leave' }).click();
  await expect(page.locator('.mm-card[data-state]')).toHaveCount(3);
  expect((await saved(bench)).devices.some((device: any) => device.name === 'Draft')).toBe(false);
});

test('a form that is filled in but not added stops Save', async ({ page }) => {
  await open(page);
  await page.getByRole('form', { name: /Add a source/ }).getByLabel('Name').fill('Projector');
  await save(page);
  await expect(said(page)).toContainText('Not saved. You began to add or change the new device');
  await page.getByRole('button', { name: 'Drop changes' }).click();
  await page.getByRole('dialog').getByRole('button', { name: 'Drop them' }).click();
  await expect(page.getByRole('form', { name: /Add a source/ }).getByLabel('Name')).toHaveValue('');
});

test('limits an API key to chosen matrices and lifts the limit', async ({ page, bench }) => {
  const made = await (await page.request.post(`${HUB_URL}/api/auth/api-keys`, { data: { name: 'Kitchen buttons' } })).json();
  try {
    await open(page);
    const key = page.getByRole('group', { name: 'Kitchen buttons' });
    await expect(key).toContainText('It may use every matrix.');
    await key.getByLabel('Limit this key to chosen matrices').check();
    await expect(key).toContainText('this key may use none');
    await key.getByLabel('Room matrix').check();
    await save(page);
    await expect(said(page)).toContainText('Saved.');
    expect((await saved(bench)).clients).toEqual([{ client_id: made.id, device_ids: ['bk-rooms'] }]);

    // A limited key may not make buttons, so nothing holds on to the limit.
    const trigger = { trigger_id: 'kitchen', name: 'Kitchen button', scene_id: 'desk', enabled: true, when: { kind: 'button' } };
    const answer = await page.request.put(`${HUB_URL}/api/multi-matrix/triggers/kitchen`,
      { data: { revision: null, trigger }, headers: { 'X-API-Key': made.key } });
    expect(answer.status()).toBe(403);
    await key.getByLabel('Limit this key to chosen matrices').uncheck();
    await save(page);
    await expect(said(page)).toContainText('Saved.');
    expect((await saved(bench)).clients).toEqual([]);
  } finally {
    await page.request.delete(`${HUB_URL}/api/auth/api-keys/${made.id}`);
  }
});

test('says when the keys are not listed, and never lifts a limit because of it', async ({ page, bench }) => {
  const { revision, setup } = await bench.api('get', '/setup');
  setup.clients = [{ client_id: '0123456789abcdef', device_ids: ['bk-pc'] }];
  await bench.api('put', '/setup', { revision, setup });
  await page.route('**/api/auth/api-keys', (route) =>
    route.fulfill({ status: 403, json: { success: false, error: 'Admin unlock required', code: 'admin_pin_required' } }));
  await open(page);
  await expect(part(page, 'Apps and API keys')).toContainText('The list of the keys needs the admin PIN.');
  await expect(part(page, 'Apps and API keys')).not.toContainText('Deleted key');
  await card(page, 'room-1').getByLabel('Name', { exact: true }).fill('New');
  await save(page);
  await expect(said(page)).toContainText('Saved.');
  expect((await saved(bench)).clients).toEqual(setup.clients);
  await page.unroute('**/api/auth/api-keys');
  await page.getByRole('button', { name: 'Load the keys' }).click();
  await expect(page.getByRole('group', { name: 'Deleted key' })).toContainText('This key was deleted.');
});

test('works with the keyboard alone', async ({ page, bench }) => {
  await open(page);
  const form = page.getByRole('form', { name: /Add a source/ });
  await form.getByLabel('Name').focus();
  await page.keyboard.type('Projector');
  await page.keyboard.press('Tab');
  await page.keyboard.type('Display');
  await page.keyboard.press('Tab');
  await expect(form.getByLabel('HDMI inputs')).toBeFocused();
  await expect(form.getByLabel('HDMI inputs')).toHaveValue('1');
  await page.keyboard.press('Enter');
  await expect(card(page, 'projector')).toBeVisible();
  await expect(form.getByLabel('Name')).toBeFocused();
  await card(page, 'projector').getByRole('button', { name: 'Remove Projector' }).focus();
  await page.keyboard.press('Enter');
  await expect(card(page, 'projector')).toHaveCount(0);
  await expect(page.getByRole('heading', { name: 'Sources, displays and other devices' })).toBeFocused();
  await page.getByLabel('Room 2 TV, HDMI').last().focus();
  await page.keyboard.press('Space');
  await page.getByRole('button', { name: 'Save', exact: true }).focus();
  await page.keyboard.press('Enter');
  await expect(said(page)).toContainText('Saved.');
  await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeFocused();
  expect((await saved(bench)).policy.protected_inputs).toEqual([{ device_id: 'room-2', port_id: 'in' }]);
});

for (const width of [360, 1440]) {
  test(`fits ${width} px and passes the accessibility check`, async ({ page }) => {
    await page.setViewportSize({ width, height: width === 360 ? 740 : 900 });
    await open(page);
    await page.locator('#mm-ports-bk-pc summary').click();
    await card(page, 'bk-rooms').getByRole('button', { name: /Change address/ }).click();
    await page.getByLabel('Address', { exact: true }).fill('');
    await page.getByRole('button', { name: 'Find', exact: true }).click();
    await expect(page.locator('#mm-find-problem')).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await page.screenshot({ path: `test-results/mm-setup-${width}.png`, fullPage: true });
    const { violations } = await new AxeBuilder({ page }).analyze();
    expect(violations.map((item) => `${item.id}: ${item.nodes[0].target}`)).toEqual([]);
  });
}
