import AxeBuilder from '@axe-core/playwright';
import { type APIRequestContext, type Page } from '@playwright/test';
import { type Bench, expect, MATRICES, type MatrixName, PORT, test } from './support';

test.beforeEach(async ({ page }) => {
  // On a plain http address, as most hubs have, the browser has no randomUUID.
  await page.addInitScript(() => Object.defineProperty(crypto, 'randomUUID', { value: undefined }));
});

const control = (name: MatrixName) => `http://127.0.0.1:${PORT + 4 + MATRICES.indexOf(name)}/_sim`;

/** Every output of every matrix shows this input, so that a scene has something to change. */
async function allShow(http: APIRequestContext, input: number) {
  const outputs = Object.fromEntries(Array.from({ length: 8 }, (_, n) => [n, { source: input }]));
  for (const name of MATRICES) {
    expect((await http.patch(`${control(name)}/state`, { data: { outputs } })).ok()).toBeTruthy();
    await http.delete(`${control(name)}/log`);
  }
}

/** How many switch commands the matrices got since `allShow`. */
async function switches(http: APIRequestContext) {
  const logs = await Promise.all(MATRICES.map(async (name) => (await http.get(`${control(name)}/log`)).json()));
  return logs.flat().filter((entry: any) => entry.command === 'video switch').length;
}

const end = (device: string, port: string) => ({ device_id: device, port_id: port });
const show = (source: string, display: string, via: string[] = []) =>
  ({ kind: 'show_source', source: end(source, 'out'), destination: end(display, 'in'), via });
const wait = (milliseconds: number) => ({ kind: 'wait', milliseconds });

async function save(bench: Bench, scene_id: string, name: string, steps: unknown[], device_ids: string[] = [...MATRICES]) {
  return bench.api('put', `/scenes/${scene_id}`, { revision: null, scene: { scene_id, name, scope: 'global', device_ids, steps } });
}

const card = (page: Page, name: string) => page.locator('.mm-card').filter({ has: page.getByRole('heading', { name, exact: true }) });
const step = (page: Page, number: number) => page.getByRole('group', { name: `Step ${number}`, exact: true });
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
const headline = (page: Page) => page.locator('.mm-headline');

async function open(page: Page) {
  await page.goto('/ui/multi-matrix#scenes');
  await expect(page.getByRole('heading', { name: 'Shared scenes' })).toBeVisible();
}

async function run(page: Page, name: string) {
  await button(page, `Run ${name}`).click();
  await button(page, 'Run now').click();
}

async function checkAccess(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
  const { violations } = await new AxeBuilder({ page }).analyze();
  expect(violations.map((item) => `${item.id}: ${item.nodes[0].target}`)).toEqual([]);
}

test('four consoles, built from nothing by names alone, arrive in the four rooms', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await open(page);
  await button(page, 'New scene').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('Games night');
  for (let n = 1; n <= 4; n += 1) {
    await button(page, 'Add a picture').click();
    await step(page, n).getByLabel('Show').selectOption(`Console ${n}`);
    await step(page, n).getByLabel('on', { exact: true }).selectOption(`Room ${n} TV`);
    // Four cables lead from the one matrix to the other, so the user has to choose.
    await step(page, n).getByLabel('By way of').selectOption(`Console matrix, Output ${n} → Room matrix, Output ${n}`);
  }
  await expect(page.locator('#mm-uses')).toContainText('This scene uses: Console matrix, Room matrix.');

  await expect(button(page, 'Save')).toHaveCount(0);
  await button(page, 'Preview').click();
  await expect(page.getByRole('heading', { name: 'What this scene will do' })).toBeFocused();
  for (let n = 1; n <= 4; n += 1) {
    await expect(page.locator(`[data-display="room-${n}/in"] td`)).toHaveText(['No picture', `Console ${n}`]);
  }
  await expect(page.locator('.mm-plan li')).toHaveCount(8);
  await expect(page.locator('.mm-plan li').first()).toContainText('Console matrix: Console 1 from Input 1 on Output 1');
  await expect(page.locator('.mm-plan li').first()).toContainText('The cable from there goes to Room matrix, Input 1.');
  await expect(button(page, 'Run now')).toHaveCount(0);
  await page.screenshot({ path: 'test-results/mm-scene-editor-wide.png', fullPage: true });
  expect(await switches(request)).toBe(0);

  await button(page, 'Save').click();
  await expect(page.locator('.mm-status')).toHaveText('“Games night” is saved.');
  const saved = (await bench.api('get', '/scenes')).find(({ scene }: any) => scene.name === 'Games night').scene;
  expect(saved).toMatchObject({ scope: 'global', device_ids: ['bk-console', 'bk-rooms'] });

  await run(page, 'Games night');
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
  expect((await bench.routes('bk-console')).slice(0, 4)).toEqual([1, 2, 3, 4]);
  expect((await bench.routes('bk-rooms')).slice(0, 4)).toEqual([1, 2, 3, 4]);
  expect(await bench.routes('bk-pc')).toEqual(Array(8).fill(8));
});

for (const order of [['PC on the desk monitor', 'Four consoles in the rooms'], ['Four consoles in the rooms', 'PC on the desk monitor']]) {
  test(`${order[0]}, then ${order[1]}: neither disturbs the other`, async ({ page, bench, request }) => {
    await allShow(request, 8);
    await open(page);
    for (const name of order) {
      await run(page, name);
      await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
      await button(page, 'Back to all scenes').click();
    }
    expect(await bench.routes('bk-pc')).toEqual([1, 8, 8, 8, 8, 8, 8, 8]);
    expect(await bench.routes('bk-console')).toEqual([1, 2, 3, 4, 8, 8, 8, 8]);
    expect(await bench.routes('bk-rooms')).toEqual([1, 2, 3, 4, 8, 8, 8, 8]);
  });
}

test('the private PC is refused on the capture card, and says why', async ({ page, request }) => {
  await allShow(request, 8);
  await open(page);
  await button(page, 'New scene').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('Stream the PC');
  await button(page, 'Add a picture').click();
  await step(page, 1).getByLabel('Show').selectOption('Desk PC');
  await step(page, 1).getByLabel('on', { exact: true }).selectOption('Capture card');
  await expect(page.locator('#mm-uses')).toContainText('This scene uses: PC matrix.');
  await button(page, 'Preview').click();
  const reason = 'A private picture would reach Capture card, and the protection rules forbid that.';
  await expect(page.locator('#mm-draft-preview')).toContainText(reason);
  await button(page, 'Save').click();
  await button(page, 'Run Stream the PC').click();
  await expect(page.getByRole('alert').filter({ hasText: reason })).toContainText('Nothing was sent.');
  await expect(button(page, 'Run now')).toHaveCount(0);
  expect(await switches(request)).toBe(0);
});

test('an out-of-date preview sends nothing and asks again', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await open(page);
  await button(page, 'Run PC on the desk monitor').click();
  await expect(page.locator('[data-display="monitor/in"] td').last()).toHaveText('Desk PC');
  const { revision, scene } = (await bench.api('get', '/scenes')).find((item: any) => item.scene.scene_id === 'desk');
  await bench.api('put', '/scenes/desk', { revision, scene: { ...scene, steps: [show('console-1', 'monitor')] } });

  await button(page, 'Run now').click();
  await expect(page.getByRole('alert').filter({ hasText: 'Something changed after the preview' })).toBeVisible();
  await expect(page.locator('[data-display="monitor/in"] td').last()).toHaveText('Console 1');
  expect(await switches(request)).toBe(0);
  await button(page, 'Run now').click();
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
  expect((await bench.routes('bk-pc'))[0]).toBe(8);
  expect((await bench.routes('bk-console'))[7]).toBe(1);
});

test('cancelling stops before the next step and undoes nothing', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await save(bench, 'slow', 'Slow', [show('pc', 'monitor'), wait(20_000), show('console-1', 'room-1', ['cable-8'])]);
  await open(page);
  await run(page, 'Slow');
  await expect(page.locator('[data-step="step-1"]')).toHaveAttribute('data-state', 'confirmed');
  await expect(page.locator('#mm-run')).toContainText('Cancelling undoes nothing.');
  // The run goes on while the user looks at something else, and is found again.
  await page.getByRole('link', { name: 'Matrices', exact: true }).click();
  await expect(page.locator('.mm-card').first()).toBeVisible();
  await page.getByRole('link', { name: 'Scenes', exact: true }).click();
  await button(page, 'Cancel the run').click();
  await expect(headline(page)).toHaveText('Cancelled. Not every step was done.');
  await expect(page.locator('[data-result="confirmed"] li')).toHaveText(['PC matrix: Desk PC from Input 1 on Output 1']);
  await expect(page.locator('[data-result="cancelled"] li')).toHaveCount(3);
  await expect(page.locator('#mm-run')).toContainText('Cancelling undid nothing');
  expect((await bench.routes('bk-pc'))[0]).toBe(1);
  expect((await bench.routes('bk-console'))[0]).toBe(8);
});

test('a matrix lost during a run is named, and what depends on it is skipped', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await save(bench, 'evening', 'Evening', [show('pc', 'monitor'), wait(3000), show('console-1', 'room-1', ['cable-8'])]);
  await open(page);
  await run(page, 'Evening');
  await expect(page.locator('[data-step="step-1"]')).toHaveAttribute('data-state', 'confirmed');
  await bench.faults('bk-console', { drop_http: true });
  await expect(headline(page)).toHaveText('Not everything worked.', { timeout: 25_000 });
  await expect(page.locator('[data-result="confirmed"]')).toContainText('PC matrix: Desk PC');
  await expect(page.locator('[data-result="failed"], [data-result="unknown"]')).toContainText('Console matrix: Console 1');
  await expect(page.locator('[data-result="skipped"]')).toContainText('Room matrix');
  await expect(page.locator('[data-result="skipped"]')).toContainText('Step 3 before it was not confirmed.');
  await button(page, 'Run it again').click();
  await expect(page.locator('.mm-warning').filter({ hasText: 'Console matrix is not connected.' })).toBeVisible();
});

test('an unknown result is never called done, and says which display to look at', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await bench.faults('bk-pc', { drop_http: true, comheads: ['video switch'] });
  await open(page);
  await run(page, 'PC on the desk monitor');
  await expect(headline(page)).toHaveText('Not everything worked.', { timeout: 25_000 });
  await expect(page.locator('[data-result="unknown"]')).toContainText('Look at Desk monitor: nobody knows whether the picture changed.');
  await expect(page.locator('[data-result="confirmed"]')).toHaveCount(0);
  // The picture is no proof, so nobody is told to look at it and then to release the output.
  await expect(page.locator('[data-result="unknown"]')).toContainText('Make sure first that the last command can no longer arrive');
  await bench.faults('bk-pc', { drop_http: false, comheads: null });
  await button(page, 'Run it again').click();
  await expect(page.locator('.mm-warning').filter({ hasText: 'PC matrix, Output 1 is blocked' })).toBeVisible({ timeout: 20_000 });
  await page.evaluate(async () => {
    const api = (window as any).multiMatrixApi;
    for (const { device_id, fences } of await api.devices()) {
      for (const fence of fences) await api.release(device_id, fence, 'end of the test');
    }
  });
});

test('double clicks start one run', async ({ page, request }) => {
  await allShow(request, 8);
  const keys: string[] = [];
  page.on('request', (sent) => { if (sent.url().endsWith('/run')) keys.push(sent.postDataJSON().idempotency_key); });
  await open(page);
  await button(page, 'Run PC on the desk monitor').dblclick();
  await expect(button(page, 'Run now')).toBeVisible();
  expect(keys).toHaveLength(0);
  await button(page, 'Run now').dblclick();
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
  expect(keys).toHaveLength(1);
  // A new press is a new wish, so it has a new key.
  await button(page, 'Run it again').click();
  await button(page, 'Run now').click();
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
  expect(new Set(keys).size).toBe(2);
});

test('the second click of a slow double click does not press the button that just appeared', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await save(bench, 'slow', 'Slow', [show('pc', 'monitor'), wait(1500)]);
  let runs = 0;
  let cancels = 0;
  page.on('request', (sent) => {
    if (sent.url().endsWith('/run')) runs += 1;
    if (sent.url().endsWith('/cancel')) cancels += 1;
  });
  await open(page);
  await button(page, 'Run Slow').click();
  await button(page, 'Run now').dispatchEvent('click', { detail: 2 });
  expect(runs).toBe(0);
  await button(page, 'Run now').click();
  await button(page, 'Cancel the run').dispatchEvent('click', { detail: 2 });
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
  expect([runs, cancels]).toEqual([1, 0]);
});

test('after a lost answer the same request goes out again and nothing is sent twice', async ({ page, request }) => {
  await allShow(request, 8);
  const keys: string[] = [];
  let broken = true;
  await page.route('**/run', async (route) => {
    keys.push(route.request().postDataJSON().idempotency_key);
    if (keys.length === 1) await route.fetch(); // the hub gets it, but the answer is lost
    if (broken) await route.abort();
    else await route.continue();
  });
  await open(page);
  await run(page, 'PC on the desk monitor');
  await expect(page.getByRole('alert').filter({ hasText: 'It is unknown whether the scene started.' })).toBeVisible();
  // The user can look elsewhere and still ask about that very run.
  await button(page, 'Back to all scenes').click();
  await expect(page.getByText('It is unknown whether “PC on the desk monitor” started.')).toBeVisible();
  await button(page, 'Show this run').click();
  broken = false;
  await button(page, 'Ask again').click();
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
  expect(keys.length).toBeGreaterThan(2);
  expect(new Set(keys).size).toBe(1);
  expect(await switches(request)).toBe(1);
});

/** The first two consoles change places at the console matrix. */
async function swapConsoles(bench: Bench) {
  const { revision, setup } = await bench.api('get', '/setup');
  const [one, two] = ['in1', 'in2'].map((name) =>
    setup.connections.find((cable: any) => cable.to.device_id === 'bk-console' && cable.to.port_id === name));
  [one.from, two.from] = [two.from, one.from];
  await bench.api('put', '/setup', { revision, setup });
}

test('the preview shows the cables that it was made with, not those of the open list', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await save(bench, 'plain', 'Plain', [
    { kind: 'route', device_id: 'bk-console', source_port_id: 'in1', destination_port_id: 'out1' }], ['bk-console']);
  await open(page);
  await swapConsoles(bench);
  await button(page, 'Run Plain').click();
  await expect(page.locator('.mm-plan li').first()).toContainText('Console 2 from Input 1 on Output 1');
  await button(page, 'Run now').click();
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
});

test('a run is found again after a reload, also when its answer never came', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await save(bench, 'slow', 'Slow', [show('pc', 'monitor'), wait(3000)]);
  const keys: string[] = [];
  let lose = true;
  await page.route('**/run', async (route) => {
    keys.push(route.request().postDataJSON().idempotency_key);
    if (!lose) return route.continue();
    await route.fetch(); // the hub gets it, but the answer is lost
    return route.abort();
  });
  await open(page);
  await run(page, 'Slow');
  await expect.poll(() => keys.length).toBeGreaterThan(0);
  await page.reload();
  await expect(page.getByRole('alert').filter({ hasText: 'It is unknown whether the scene started.' })).toBeVisible();
  lose = false;
  await button(page, 'Ask again').click();
  await expect(button(page, 'Cancel the run')).toBeVisible();
  await page.reload(); // now the answer is known, so it goes on by itself
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
  expect(new Set(keys).size).toBe(1);
  expect(await switches(request)).toBe(1);
  await page.reload();
  await expect(card(page, 'Slow')).toBeVisible();
});

test('a run that is found again shows the cables of that run, not those of now', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await save(bench, 'before', 'Before', [
    { kind: 'route', device_id: 'bk-console', source_port_id: 'in1', destination_port_id: 'out1' }, wait(1500)], ['bk-console']);
  await open(page);
  await run(page, 'Before');
  await expect(button(page, 'Cancel the run')).toBeVisible();
  await page.getByRole('link', { name: 'Matrices', exact: true }).click();
  await page.waitForTimeout(2500); // the run ends meanwhile
  await swapConsoles(bench);
  await page.reload();
  await page.getByRole('link', { name: 'Scenes', exact: true }).click();
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
  await expect(page.locator('[data-result=confirmed] li').first()).toContainText('Console 1 from Input 1 on Output 1');
});

test('a refusal after a lost answer keeps the run, until the user stops asking', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await save(bench, 'busy', 'Busy', [show('pc', 'monitor')]);
  const keys: string[] = [];
  let refuse = true;
  await page.route('**/run', async (route) => {
    keys.push(route.request().postDataJSON().idempotency_key);
    if (keys.length === 1) {
      await route.fetch();
      return route.abort();
    }
    return refuse ? route.fulfill({ status: 429, json: { success: false, data: null, error: 'slow down' } }) : route.continue();
  });
  const unknown = page.getByRole('alert').filter({ hasText: /Too many requests at once.*It is unknown whether the scene started/ });
  await open(page);
  await run(page, 'Busy');
  await expect(unknown).toBeVisible();
  await button(page, 'Ask again').click();
  await expect.poll(() => keys.length).toBe(3);
  await expect(unknown).toBeVisible();
  refuse = false;
  await button(page, 'Ask again').click();
  await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
  expect(new Set(keys).size).toBe(1);
  expect(await switches(request)).toBe(1);

  refuse = true;
  keys.length = 0;
  await button(page, 'Run it again').click();
  await button(page, 'Run now').click();
  await expect(unknown).toBeVisible();
  await button(page, 'Do not ask again').click();
  await expect(card(page, 'Busy')).toBeVisible();
  await page.reload();
  await expect(card(page, 'Busy')).toBeVisible();
});

test('what another version of the page left behind does not block the scenes', async ({ page }) => {
  await page.addInitScript(() => sessionStorage.setItem('mm-run', JSON.stringify({ scene: { name: 'Old' }, key: 'k', receipt: null })));
  await open(page);
  await expect(card(page, 'PC on the desk monitor')).toBeVisible();
});

test('a late answer to an old run does not hide the run after it', async ({ page, bench, request }) => {
  await allShow(request, 8);
  await save(bench, 'old', 'Old', [show('pc', 'monitor')]);
  await save(bench, 'newer', 'Newer', [show('pc', 'monitor')]);
  let answerOld = () => {};
  const old = new Promise<void>((resolve) => { answerOld = resolve; });
  const asked: string[] = [];
  await page.route('**/run', async (route) => {
    asked.push(route.request().url());
    if (asked.length > 1) return route.abort();
    const response = await route.fetch();
    await old;
    return route.fulfill({ response });
  });
  await open(page);
  await run(page, 'Old');
  await expect.poll(() => asked.length).toBe(1);
  await page.getByRole('link', { name: 'Matrices', exact: true }).click();
  await page.getByRole('link', { name: 'Scenes', exact: true }).click();
  await button(page, 'Back to all scenes').click();
  await run(page, 'Newer');
  await expect.poll(() => asked.length).toBeGreaterThan(1);
  const late = page.waitForEvent('requestfinished', (item) => item.url().endsWith('/old/run'));
  answerOld();
  await late;
  await page.waitForTimeout(200);
  await page.reload();
  await expect(page.getByRole('heading', { name: 'Run “Newer”' })).toBeVisible();
  await expect(page.getByRole('alert').filter({ hasText: 'It is unknown whether the scene started.' })).toBeVisible();
});

test('somebody else saved it meanwhile: the draft stays, and the user decides', async ({ page, bench }) => {
  await open(page);
  await button(page, 'Edit PC on the desk monitor').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('My name');
  const change = async (name: string) => {
    const { revision, scene } = (await bench.api('get', '/scenes')).find((item: any) => item.scene.scene_id === 'desk');
    await bench.api('put', '/scenes/desk', { revision, scene: { ...scene, name } });
  };
  await change('Their name');
  await button(page, 'Save').click();
  await expect(page.locator('.mm-conflict')).toContainText('Somebody else changed this scene meanwhile.');
  await expect(page.locator('.mm-conflict')).toContainText('Name: Their name');
  await expect(page.getByRole('textbox', { name: 'Name' })).toHaveValue('My name');
  await button(page, 'Replace it with mine').click();
  await expect(card(page, 'My name')).toBeVisible();

  await button(page, 'Edit My name').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('Mine again');
  await change('Their name again');
  await button(page, 'Save').click();
  await button(page, 'Drop mine and edit the saved one').click();
  await expect(page.getByRole('textbox', { name: 'Name' })).toHaveValue('Their name again');
});

test('a save whose answer got lost is not taken for a change by somebody else', async ({ page }) => {
  let first = true;
  await page.route('**/scenes/desk', async (route) => {
    if (!first) return route.continue();
    first = false;
    await route.fetch();
    return route.abort();
  });
  await open(page);
  await button(page, 'Edit PC on the desk monitor').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('Desk');
  await button(page, 'Save').click();
  await expect(page.getByRole('alert').filter({ hasText: 'it is unknown whether the scene is saved' })).toBeVisible();
  await button(page, 'Save').click();
  await expect(card(page, 'Desk')).toBeVisible();
});

test('leaving with unsaved changes asks first', async ({ page }) => {
  await open(page);
  await button(page, 'Edit PC on the desk monitor').click();
  await button(page, 'Back to all scenes').click(); // nothing changed, so nothing to ask
  await button(page, 'Edit PC on the desk monitor').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('Changed');
  await page.getByRole('link', { name: 'Setup', exact: true }).click();
  const question = page.getByRole('dialog', { name: 'Leave without saving?' });
  // "No" has the focus, and the keyboard answers for the button that has it.
  await expect(question.getByRole('button', { name: 'Keep editing' })).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(question).toHaveCount(0);
  await expect(page).toHaveURL(/#scenes$/);
  await expect(page.getByRole('textbox', { name: 'Name' })).toHaveValue('Changed');
  await button(page, 'Back to all scenes').click();
  await question.getByRole('button', { name: 'Leave without saving' }).click();
  await expect(card(page, 'PC on the desk monitor')).toBeVisible();
});

test('steps are added, moved and removed with the keyboard alone', async ({ page, bench }) => {
  await open(page);
  await button(page, 'New scene').focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('heading', { name: 'New scene' })).toBeFocused();
  await page.keyboard.press('Tab');
  await page.keyboard.type('By keyboard');
  await button(page, 'Add a picture').press('Enter');
  await expect(step(page, 1).getByLabel('Show')).toBeFocused();
  await page.keyboard.type('Desk PC');
  await expect(step(page, 1).getByLabel('Show')).toBeFocused(); // drawing it again kept the focus
  await page.keyboard.press('Tab');
  await page.keyboard.type('Desk monitor');
  await button(page, 'Add a wait').press('Enter');
  await expect(step(page, 2).getByLabel('Wait, in seconds')).toBeFocused();
  await page.keyboard.press('ControlOrMeta+a');
  await page.keyboard.type('1.5');
  await button(page, 'Add another scene').press('Enter');
  await page.keyboard.type('Four');
  await button(page, 'Move up step 3').press('Enter');
  await expect(button(page, 'Move up step 2')).toBeFocused();
  await expect(page.locator('.mm-status')).toHaveText('Step 3 is now step 2.');
  await page.keyboard.press('Enter');
  await expect(button(page, 'Move down step 1')).toBeFocused(); // it cannot go further up
  await button(page, 'Preview').press('Enter');
  await expect(page.locator('#mm-draft-preview')).toContainText('Wait 1.5 seconds');
  await button(page, 'Save').press('Enter');
  await expect(card(page, 'By keyboard')).toBeVisible();
  const { scene } = (await bench.api('get', '/scenes')).find((item: any) => item.scene.name === 'By keyboard');
  expect(scene.steps.map((item: any) => item.kind)).toEqual(['run_scene', 'show_source', 'wait']);
  expect(scene.steps[2].milliseconds).toBe(1500);
  expect(scene.device_ids).toEqual(['bk-console', 'bk-pc', 'bk-rooms']);
});

test('says what is missing, and warns when two pictures need one cable or no cable leads there', async ({ page }) => {
  await open(page);
  await button(page, 'New scene').click();
  await button(page, 'Preview').click();
  await expect(page.getByRole('alert').filter({ hasText: 'Give the scene a name.' })).toBeVisible();
  await expect(page.getByRole('textbox', { name: 'Name' })).toBeFocused();
  await page.getByRole('textbox', { name: 'Name' }).fill('Two at once');
  for (const n of [1, 2]) {
    await button(page, 'Add a picture').click();
    await step(page, n).getByLabel('Show').selectOption(`Console ${n}`);
    await step(page, n).getByLabel('on', { exact: true }).selectOption(`Room ${n} TV`);
  }
  await button(page, 'Preview').click();
  await expect(page.getByRole('alert').filter({ hasText: 'Step 1: Choose the way of the cables.' })).toBeVisible();
  await expect(step(page, 1).getByLabel('By way of')).toBeFocused();
  await step(page, 1).getByLabel('By way of').selectOption({ index: 1 });
  await step(page, 2).getByLabel('By way of').selectOption('Console matrix, Output 1 → Room matrix, Output 2 (step 1 uses it for another picture)');
  await button(page, 'Preview').click();
  await expect(page.locator('#mm-draft-preview')).toContainText('Two steps need Console matrix, Output 1 for different pictures.');
  await button(page, 'Remove step 2').click();
  await button(page, 'Add a wait').click();
  await step(page, 2).getByLabel('Wait, in seconds').fill('61');
  await button(page, 'Add a picture').click();
  await step(page, 3).getByLabel('Show').selectOption('Desk PC');
  await step(page, 3).getByLabel('on', { exact: true }).selectOption('Desk monitor');
  await button(page, 'Preview').click();
  await expect(page.locator('#mm-draft-preview')).toContainText('Wait 61 seconds');
  await step(page, 3).getByLabel('on', { exact: true }).selectOption('Room 1 TV');
  await expect(step(page, 3)).toContainText('No cables lead from Desk PC to Room 1 TV.');
});

test('the list filters, copies and deletes, and keeps a scene that something still uses', async ({ page, bench }) => {
  await save(bench, 'only-pc', '<b>Only</b> the PC', [show('pc', 'monitor')], ['bk-pc']);
  await save(bench, 'both', 'Both', [{ kind: 'run_scene', scene_id: 'only-pc' }]);
  await open(page);
  await expect(card(page, 'Four consoles in the rooms')).toContainText('Uses Console matrix, PC matrix, Room matrix');
  await expect(card(page, 'Four consoles in the rooms')).toContainText('Show Console 1 on Room 1 TV');
  await expect(card(page, '<b>Only</b> the PC')).toBeVisible();
  await page.getByLabel('Show scenes of').selectOption('Room matrix');
  await expect(page.locator('.mm-card')).toHaveCount(3);
  await page.getByLabel('Show scenes of').selectOption('All matrices');

  await button(page, 'Delete <b>Only</b> the PC').click();
  await expect(page.locator('.mm-status')).toContainText('cannot be deleted: the scene “Both” runs it.');
  await button(page, 'Duplicate Both').click();
  await expect(page.getByRole('textbox', { name: 'Name' })).toHaveValue('Both copy');
  await button(page, 'Preview').click();
  await button(page, 'Save').click();
  await expect(card(page, 'Both copy')).toBeVisible();
  await expect(card(page, 'Both')).toBeVisible();
  await button(page, 'Delete Both copy').click();
  await expect(button(page, 'Keep it')).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(card(page, 'Both copy')).toBeVisible();
  await button(page, 'Delete Both copy').click();
  await button(page, 'Delete it').click();
  await expect(page.locator('.mm-status')).toHaveText('“Both copy” is deleted.');
  await expect(card(page, 'Both copy')).toHaveCount(0);
});

for (const width of [360, 1440]) {
  test(`works at ${width} px and for a screen reader`, async ({ page, request }) => {
    await allShow(request, 8);
    await page.setViewportSize({ width, height: 800 });
    await open(page);
    await expect(card(page, 'PC on the desk monitor')).toBeVisible();
    await checkAccess(page);
    await page.screenshot({ path: `test-results/mm-scenes-list-${width}.png`, fullPage: true });
    await button(page, 'Edit Four consoles in the rooms').click();
    await button(page, 'Preview').click();
    await expect(page.locator('.mm-plan li')).toHaveCount(8);
    await checkAccess(page);
    await page.screenshot({ path: `test-results/mm-scenes-editor-${width}.png`, fullPage: true });
    await button(page, 'Back to all scenes').click();
    await button(page, 'Run Four consoles in the rooms').click();
    await expect(button(page, 'Run now')).toBeVisible();
    await checkAccess(page);
    await page.screenshot({ path: `test-results/mm-scenes-preview-${width}.png`, fullPage: true });
    await button(page, 'Run now').click();
    await expect(headline(page)).toHaveText('Done. Every step is confirmed.');
    await checkAccess(page);
    await page.screenshot({ path: `test-results/mm-scenes-result-${width}.png`, fullPage: true });
  });
}
