import AxeBuilder from '@axe-core/playwright';
import { type Page } from '@playwright/test';
import { type Bench, expect, test } from './support';

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => Object.defineProperty(crypto, 'randomUUID', { value: undefined }));
});

const ZONE = 'America/New_York'; // of the example; the browser of the tests is in UTC
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
const card = (page: Page, name: string) => page.locator('.mm-card').filter({ has: page.getByRole('heading', { name, exact: true }) });

async function open(page: Page) {
  await page.goto('/ui/multi-matrix#schedules');
  await expect(page.getByRole('heading', { name: 'What starts a scene' })).toBeVisible();
}

async function save(bench: Bench, trigger_id: string, name: string, when: unknown = { kind: 'button' }, scene_id = 'desk', enabled = true) {
  return bench.api('put', `/triggers/${trigger_id}`, { revision: null, trigger: { trigger_id, name, scene_id, enabled, when } });
}

/** Date and time in the hub's time zone, as the two fields of the form want them. */
function hubClock(moment: Date) {
  const [date, time] = moment.toLocaleString('sv-SE', { timeZone: ZONE }).split(' ');
  return { date, time: time.slice(0, 5) };
}

test('a button is created, pressed, and shows how it ended', async ({ page, bench }) => {
  await open(page);
  await expect(page.getByText('Nothing starts a scene by itself yet.')).toBeVisible();
  await button(page, 'New button or schedule').click();
  await button(page, 'Save').click();
  await expect(page.getByRole('alert').filter({ hasText: 'Give it a name.' })).toBeVisible();
  await page.getByRole('textbox', { name: 'Name' }).fill('Desk button');
  await page.getByLabel('Scene to start').selectOption('PC on the desk monitor');
  await button(page, 'Save').click();
  await expect(card(page, 'Desk button')).toContainText('Starts “PC on the desk monitor”');
  await expect(card(page, 'Desk button')).toContainText('It has not started anything yet.');

  await button(page, 'Press now Desk button').click();
  await expect(page.locator('.mm-status')).toHaveText('“Desk button”: Done. Every step is confirmed.');
  await expect(card(page, 'Desk button').locator('.mm-last')).toContainText('Done. Every step is confirmed.');
  expect((await bench.routes('bk-pc'))[0]).toBe(1);
  await button(page, 'History of Desk button').click();
  await expect(page.locator('.mm-history tbody tr')).toHaveCount(1);
});

test('a double click and a lost answer press only once', async ({ page, bench }) => {
  await save(bench, 'twice', 'Twice');
  const events: string[] = [];
  await page.route('**/press', async (route) => {
    events.push(route.request().postDataJSON().event_id);
    if (events.length > 1) return route.continue();
    await route.fetch(); // the hub gets it, but the answer is lost
    return route.abort();
  });
  await open(page);
  await button(page, 'Press now Twice').dblclick();
  await expect(page.locator('.mm-status')).toHaveText('“Twice”: Done. Every step is confirmed.');
  expect(events).toHaveLength(2);
  expect(new Set(events).size).toBe(1);
  expect(await bench.api('get', '/triggers/twice/history')).toHaveLength(1);
});

test('a press without any answer is asked about, also after a reload, and not pressed anew', async ({ page, bench }) => {
  await save(bench, 'lost', 'Lost');
  const events: string[] = [];
  let lose = true;
  await page.route('**/press', async (route) => {
    events.push(route.request().postDataJSON().event_id);
    if (!lose) return route.continue();
    await route.fetch();
    return route.abort();
  });
  await open(page);
  await button(page, 'Press now Lost').click();
  await expect(page.locator('.mm-status')).toContainText('It is unknown whether the scene started.');
  await expect(button(page, 'Ask again about the last press Lost')).toBeVisible();
  await page.reload();
  lose = false;
  await button(page, 'Ask again about the last press Lost').click();
  await expect(page.locator('.mm-status')).toHaveText('“Lost”: Done. Every step is confirmed.');
  expect(new Set(events).size).toBe(1);
  expect(await bench.api('get', '/triggers/lost/history')).toHaveLength(1);
  // Now it is a new wish.
  await button(page, 'Press now Lost').click();
  await expect.poll(async () => (await bench.api('get', '/triggers/lost/history')).length).toBe(2);
});

test('a refusal after a lost answer does not say that nothing was started', async ({ page, bench }) => {
  await save(bench, 'busy', 'Busy');
  const events: string[] = [];
  let refuse = true;
  await page.route('**/press', async (route) => {
    events.push(route.request().postDataJSON().event_id);
    if (events.length === 1) {
      await route.fetch(); // it is done, but the answer is lost
      return route.abort();
    }
    return refuse ? route.fulfill({ status: 429, json: { success: false, data: null, error: 'slow down' } }) : route.continue();
  });
  await open(page);
  await button(page, 'Press now Busy').click();
  await expect(page.locator('.mm-status')).toContainText('Too many requests at once.');
  await expect(page.locator('.mm-status')).toContainText('It is unknown whether the scene started.');
  await button(page, 'Ask again about the last press Busy').click(); // refused once more, and still not forgotten
  await expect.poll(() => events.length).toBe(3);
  refuse = false;
  await button(page, 'Ask again about the last press Busy').click();
  await expect(page.locator('.mm-status')).toHaveText('“Busy”: Done. Every step is confirmed.');
  expect(new Set(events).size).toBe(1);
  expect(await bench.api('get', '/triggers/busy/history')).toHaveLength(1);
});

test('a late answer to an old press does not hide the press after it', async ({ page, bench }) => {
  await save(bench, 'late', 'Late');
  let answerOld = () => {};
  const old = new Promise<void>((resolve) => { answerOld = resolve; });
  const events: string[] = [];
  let losing = false;
  await page.route('**/press', async (route) => {
    events.push(route.request().postDataJSON().event_id);
    if (losing) return route.abort();
    if (events.length > 1) return route.continue();
    const response = await route.fetch();
    await old;
    return route.fulfill({ response });
  });
  await open(page);
  await button(page, 'Press now Late').click();
  await expect.poll(() => events.length).toBe(1);
  await page.getByRole('link', { name: 'Matrices', exact: true }).click();
  await page.getByRole('link', { name: 'Buttons and schedules', exact: true }).click();
  await button(page, 'Ask again about the last press Late').click();
  await expect(page.locator('.mm-status')).toHaveText('“Late”: Done. Every step is confirmed.');
  losing = true;
  await button(page, 'Press now Late').click();
  await expect.poll(() => new Set(events).size).toBe(2);
  const late = page.waitForEvent('requestfinished', (request) => request.url().endsWith('/press'));
  answerOld();
  await late;
  await page.waitForTimeout(200);
  await page.reload();
  await expect(button(page, 'Ask again about the last press Late')).toBeVisible();
});

test('the second click of a slow double click does not press again', async ({ page, bench }) => {
  await save(bench, 'quick', 'Quick');
  await open(page);
  await button(page, 'Press now Quick').click();
  await expect(page.locator('.mm-status')).toHaveText('“Quick”: Done. Every step is confirmed.');
  await button(page, 'Press now Quick').dispatchEvent('click', { detail: 2 });
  await page.waitForTimeout(300);
  expect(await bench.api('get', '/triggers/quick/history')).toHaveLength(1);
});

test('a time is not saved in another time zone than the form shows', async ({ page, bench }) => {
  await open(page);
  await button(page, 'New button or schedule').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('Morning');
  await page.getByLabel('Scene to start').selectOption('PC on the desk monitor');
  await page.getByLabel('Chosen weekdays').check();
  await page.getByLabel('Monday').check();
  await page.getByLabel(`Time in ${ZONE}`).fill('07:00');
  const { revision, setup } = await bench.api('get', '/setup');
  await bench.api('put', '/setup', { revision, setup: { ...setup, time_zone: 'America/Denver' } });
  await button(page, 'Save').click();
  await expect(page.getByRole('alert')).toContainText(`changed from ${ZONE} to America/Denver meanwhile`);
  expect(await bench.api('get', '/triggers')).toEqual([]);
  await expect(page.getByLabel('Time in America/Denver')).toHaveValue('07:00');
  await button(page, 'Save').click();
  await expect(card(page, 'Morning')).toContainText('Every Monday at 07:00 (America/Denver)');
});

test('a refused press says why', async ({ page, bench }) => {
  const steps = [{
    kind: 'show_source', via: [], source: { device_id: 'pc', port_id: 'out' }, destination: { device_id: 'capture', port_id: 'in' },
  }];
  await bench.api('put', '/scenes/stream', {
    revision: null, scene: { scene_id: 'stream', name: 'Stream', scope: 'local', device_ids: ['bk-pc'], steps },
  });
  await save(bench, 'stream-now', 'Stream now', { kind: 'event' }, 'stream');
  await open(page);
  await expect(card(page, 'Stream now').locator('code')).toHaveText('stream-now');
  await button(page, 'Press now Stream now').click();
  await expect(page.locator('.mm-status')).toContainText('Refused. Nothing was sent. A private picture would reach a device that records or streams');
});

test('chosen weekdays name the time zone of the hub and the time of the viewer', async ({ page, bench }) => {
  await open(page);
  await button(page, 'New button or schedule').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('School days');
  await page.getByLabel('Scene to start').selectOption('Four consoles in the rooms');
  await page.getByLabel('Chosen weekdays').check();
  await expect(page.getByText('is listed as missed and is not run late')).toBeVisible();
  await page.getByLabel(`Time in ${ZONE}`).fill('07:00');
  await button(page, 'Save').click();
  await expect(page.getByRole('alert').filter({ hasText: 'Choose at least one day.' })).toBeVisible();
  await page.getByLabel('Friday').check();
  await page.getByLabel('Monday').check();
  await button(page, 'Save').click();
  const shown = card(page, 'School days');
  await expect(shown).toContainText(`Every Monday, Friday at 07:00 (${ZONE})`);
  const [{ trigger, next_run_at: next }] = await bench.api('get', '/triggers');
  expect(trigger.when).toEqual({ kind: 'weekly', days: [0, 4], time: '07:00' });
  const hour = new Date(next).toLocaleString('en-US', { timeZone: 'UTC', hour: '2-digit', minute: '2-digit' });
  await expect(shown.locator('.mm-next')).toContainText(`07:00 AM (${ZONE})`);
  await expect(shown.locator('.mm-next')).toContainText(`${hour} in your time`);

  // Off and on again, without opening it.
  await shown.getByLabel('Switched on').uncheck();
  await expect(page.locator('.mm-status')).toHaveText('“School days” is switched off.');
  await expect(shown.locator('.mm-next')).toHaveText('It does not run while it is switched off.');
  await expect(shown.getByLabel('Switched on')).toBeFocused();
  expect((await bench.api('get', '/triggers'))[0].trigger.enabled).toBe(false);
});

test('the viewer in the time zone of the hub sees one time only', async ({ browser, bench, baseURL }) => {
  await save(bench, 'daily', 'Daily', { kind: 'weekly', days: [0, 1, 2, 3, 4, 5, 6], time: '07:00' });
  const context = await browser.newContext({ baseURL, timezoneId: ZONE, locale: 'en-US' });
  const page = await context.newPage();
  await open(page);
  await expect(card(page, 'Daily').locator('.mm-next')).toContainText(`(${ZONE})`);
  await expect(card(page, 'Daily').locator('.mm-next')).not.toContainText('in your time');
  await context.close();
});

test('one date and time runs by itself and is in the history', async ({ page, bench }) => {
  test.setTimeout(150_000); // times are whole minutes, and the hub looks every 30 seconds
  await open(page);
  await button(page, 'New button or schedule').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('Tonight');
  await page.getByLabel('Scene to start').selectOption('PC on the desk monitor');
  await page.getByLabel('One date and time').check();
  const past = hubClock(new Date(Date.now() - 120_000));
  await page.getByLabel('Date', { exact: true }).fill(past.date);
  await page.getByLabel(`Time in ${ZONE}`).fill(past.time);
  await button(page, 'Save').click();
  await expect(page.getByRole('alert').filter({ hasText: 'This time is over already' })).toBeVisible();
  const soon = hubClock(new Date(Date.now() + 70_000));
  await page.getByLabel('Date', { exact: true }).fill(soon.date);
  await page.getByLabel(`Time in ${ZONE}`).fill(soon.time);
  await button(page, 'Save').click();
  await expect(card(page, 'Tonight').locator('.mm-next')).toContainText('Next run:');

  await expect(card(page, 'Tonight').locator('.mm-last')).toContainText('Done. Every step is confirmed.', { timeout: 120_000 });
  await expect(card(page, 'Tonight').locator('.mm-next')).toHaveText('This time is over. It does not run again.');
  expect((await bench.routes('bk-pc'))[0]).toBe(1);
  await button(page, 'History of Tonight').click();
  await expect(page.locator('.mm-history tbody tr')).toHaveAttribute('data-state', 'finished');
});

test('the history tells finished, refused, missed and broken-off runs apart', async ({ page, bench }) => {
  await save(bench, 'past', 'Past', { kind: 'weekly', days: [0], time: '07:00' });
  const at = '2026-12-14T12:00:00+00:00';
  const item = (state: string, more = {}) =>
    ({ scene_id: 'desk', state, recorded_at: at, event_id: null, due_at: at, outcome: null, detail: '', run: null, ...more });
  const step = (state: string, outcome: string | null = null, detail = '') => ({ step_id: 'step-1', state, outcome, detail });
  const run = (...steps: unknown[]) => ({ run_id: 'r', scene_id: 'desk', finished: true, cancel_requested: false, steps });
  // The hub has to be off to miss a time or to break a run off, so these answers are made up.
  await page.route('**/triggers/past/history', (route) => route.fulfill({ json: { success: true, error: null, data: [
    item('finished', { run: run(step('confirmed')) }),
    item('finished', { run: run(
      step('confirmed'), step('unknown', 'delivery_unknown', 'no readback after the send shows the wanted state'),
      step('failed', 'unreachable_before_send', 'failed check: ready session'), step('skipped', null, 'step-2 was not confirmed')) }),
    item('refused', { outcome: 'policy_rejected', detail: 'the previous run of this trigger is not finished' }),
    item('finished'), item('missed'), item('interrupted', { detail: 'the hub stopped before the run finished' }),
  ] } }));
  await open(page);
  await button(page, 'History of Past').click();
  const rows = page.locator('.mm-history tbody tr');
  await expect(rows).toHaveCount(6);
  await expect(rows.nth(0)).toContainText('Done. Every step is confirmed.');
  await expect(rows.nth(1)).toContainText('Of 4 steps 1 confirmed, 1 failed, 1 unknown, 1 skipped.');
  await expect(rows.nth(1)).toContainText('The matrix was not connected.');
  await expect(rows.nth(1)).toContainText('Look at the displays');
  await expect(rows.nth(1)).toContainText('can no longer arrive');
  await expect(rows.nth(2)).toContainText('Refused. Nothing was sent. The run before it was not over yet.');
  await expect(rows.nth(3)).toContainText('you are not allowed to see how it ended'); // of another client
  await expect(rows.nth(4)).toContainText('It is not run late.');
  await expect(rows.nth(5)).toContainText('Broken off before the end');
});

test('a conflict keeps the draft, and leaving with changes asks first', async ({ page, bench }) => {
  const { revision, trigger } = await save(bench, 'shared', 'Shared');
  await open(page);
  await button(page, 'Edit Shared').click();
  await page.getByRole('textbox', { name: 'Name' }).fill('Mine');
  await bench.api('put', '/triggers/shared', { revision, trigger: { ...trigger, name: 'Theirs' } });
  await button(page, 'Save').click();
  await expect(page.locator('.mm-conflict')).toContainText('Name: Theirs');
  await expect(page.getByRole('textbox', { name: 'Name' })).toHaveValue('Mine');
  await button(page, 'Back to the list').click();
  await page.getByRole('dialog').getByRole('button', { name: 'Keep editing' }).click();
  await button(page, 'Replace it with mine').click();
  await expect(card(page, 'Mine')).toBeVisible();
  await button(page, 'Delete Mine').click();
  await button(page, 'Delete it').click();
  await expect(page.locator('.mm-status')).toHaveText('“Mine” is deleted.');
  expect(await bench.api('get', '/triggers')).toEqual([]);
});

for (const width of [360, 1440]) {
  test(`works at ${width} px and for a screen reader`, async ({ page, bench }) => {
    await save(bench, 'desk-button', 'Desk button');
    await save(bench, 'morning', 'Weekday mornings', { kind: 'weekly', days: [0, 1, 2, 3, 4], time: '07:00' }, 'consoles');
    await save(bench, 'doorbell', 'Doorbell', { kind: 'event' }, 'desk', false);
    await bench.api('post', '/triggers/desk-button/press', { event_id: `access-${width}-${Date.now()}` });
    await page.setViewportSize({ width, height: 800 });
    const check = async (name: string) => {
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.map((item) => `${item.id}: ${item.nodes[0].target}`)).toEqual([]);
      await page.screenshot({ path: `test-results/mm-schedules-${name}-${width}.png`, fullPage: true });
    };
    await open(page);
    await expect(page.locator('.mm-card')).toHaveCount(3);
    await check('list');
    await button(page, 'Edit Weekday mornings').click();
    await check('editor');
    await button(page, 'Back to the list').click();
    await button(page, 'History of Desk button').click();
    await expect(page.locator('.mm-history')).toBeVisible();
    await check('history');
  });
}
