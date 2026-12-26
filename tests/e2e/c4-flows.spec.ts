// WP-C4: saved profile conflicts and wait-step editing through the shipped UI.
import type { Page } from '@playwright/test';
import { expect, openUi, preparePage, test } from './support/ui';
import { hubApi } from './support/stack';

test('WP-C4: edit a scene, reject an invalid wait, save a valid wait', async ({ page }) => {
  const hub = await hubApi('10.250.0.42');
  const before = (await (await hub.get('/api/v2/scenes/scene_goodnight01')).json()).data.scene;
  try {
    await preparePage(page);
    await openUi(page);
    await page.evaluate(() => { window.location.hash = '#settings/scenes'; });
    await page.locator('#settings-drawer .edit-scene-btn[data-id="scene_goodnight01"]').click();
    await expect(page.locator('#scene-editor-modal')).toHaveClass(/open/);
    await expect(page.locator('#settings-drawer')).not.toHaveClass(/open/);
    await page.locator('#scene-editor-name').fill('Good Night with wait');
    await page.locator('#add-wait-step-btn').click();
    const waitEditor = page.locator('.editor-shell');
    await page.getByLabel('Wait duration in seconds').fill('31');
    await waitEditor.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(waitEditor.getByRole('alert')).toContainText('Wait must be between 0.5 and 30 seconds');
    await expect(page.locator('#scene-steps-list .step-item')).toHaveCount(2);
    await page.getByLabel('Wait duration in seconds').fill('0.5');
    await waitEditor.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(waitEditor).toHaveCount(0);
    await expect(page.locator('#scene-steps-list')).toContainText('0.5 seconds');
    await expect(page.locator('#scene-editor-name')).toHaveValue('Good Night with wait');
    const saved = page.waitForResponse((r) => r.request().method() === 'PUT' && r.url().endsWith('/api/v2/scenes/scene_goodnight01'));
    await page.locator('#scene-editor-save').click();
    expect((await saved).status()).toBe(200);
    const scene = (await (await hub.get('/api/v2/scenes/scene_goodnight01')).json()).data.scene;
    expect(scene.name).toBe('Good Night with wait');
    expect(scene.steps[2]).toEqual({ type: 'wait', id: '', params: { seconds: 0.5 } });
  } finally {
    await hub.put('/api/v2/scenes/scene_goodnight01', { data: before });
    await hub.dispose();
  }
});

test('WP-C4: removing a wait removes exactly one step after repeated editor renders', async ({ page }) => {
  await preparePage(page);
  await openUi(page);
  await page.evaluate(() => { window.location.hash = '#settings/scenes'; });
  await page.locator('#settings-drawer .edit-scene-btn[data-id="scene_goodnight01"]').click();
  await page.locator('#scene-editor-modal.open').waitFor();
  await page.locator('#add-wait-step-btn').click();
  await page.getByLabel('Wait duration in seconds').fill('0.5');
  await page.locator('.editor-shell').getByRole('button', { name: 'Save', exact: true }).click();
  await page.locator('#add-macro-step-btn').click();
  await page.getByRole('combobox').fill('macro_volume_up');
  await page.getByRole('combobox').press('Enter');
  await expect(page.locator('#scene-steps-list .step-item')).toHaveCount(4);
  await page.locator('.remove-step-btn[data-index="2"]').click();
  await expect(page.locator('#scene-steps-list .step-item')).toHaveCount(3);
  await expect(page.locator('#scene-steps-list')).toContainText('Soundbar Volume +3');
});

const settingsScenes = async (page: Page) => {
  await page.evaluate(() => { window.location.hash = '#settings/scenes'; });
  await page.locator('#settings-drawer.open').waitFor();
};
const addProfile = async (page: Page, id: string, count: number) => {
  await page.locator('#add-profile-step-btn').click();
  await page.getByRole('combobox').fill(id);
  await page.getByRole('combobox').press('Enter');
  await expect(page.locator('#scene-steps-list .step-item')).toHaveCount(count);
};
/** Requests that change a scene; checking a draft for conflicts does not. */
const sceneWrites = (page: Page) => {
  const writes: string[] = [];
  page.on('request', (r) => {
    const path = new URL(r.url()).pathname;
    if (path.startsWith('/api/v2/scenes') && r.method() !== 'GET' && !path.endsWith('/validate')) writes.push(`${r.method()} ${path}`);
  });
  return writes;
};

test('scene editor: exclusions stay in the draft until Save, and Cancel discards them', async ({ page }) => {
  const hub = await hubApi('10.250.0.43');
  const url = '/api/v2/scenes/scene_goodnight01';
  const read = async () => (await (await hub.get(url)).json()).data.scene;
  const before = await read();
  try {
    const kept = { movie_night: { 1: { hdcp: true } } };
    const put = await hub.put(url, {
      data: { steps: [{ type: 'profile', id: 'movie_night' }, { type: 'profile', id: 'game_day' }], overrides: kept },
    });
    expect(put.status(), await put.text()).toBe(200);
    const saved = await read();
    await preparePage(page);
    await openUi(page);
    const writes = sceneWrites(page);
    const edit = async () => {
      await settingsScenes(page);
      await page.locator('#settings-drawer .edit-scene-btn[data-id="scene_goodnight01"]').click();
      await page.locator('#scene-editor-modal.open .conflict-warnings').waitFor();
      await expect(page.locator('#scene-editor-modal .override-item')).toHaveCount(1);
    };

    await edit();
    await page.locator('.conflict-choice input').first().check();
    await expect(page.locator('#scene-editor-modal .override-item')).toHaveCount(2);
    await page.locator('.clear-override-btn[data-setting="hdcp"]').click();
    await expect(page.locator('#scene-editor-modal .override-item')).toHaveCount(1);
    await page.locator('#scene-editor-cancel').click();
    await expect(page.locator('#scene-editor-modal')).not.toHaveClass(/open/);
    expect(writes).toEqual([]);
    expect(await read()).toEqual(saved);

    // Reopened, the editor shows the saved scene, and Save stores a cleared last exclusion.
    await edit();
    await page.locator('.clear-override-btn').click();
    await expect(page.locator('#scene-editor-modal .override-item')).toHaveCount(0);
    await page.locator('#scene-editor-save').click();
    await expect(page.locator('#scene-editor-modal')).not.toHaveClass(/open/);
    expect(writes).toEqual([`PUT ${url}`]);
    expect((await read()).overrides).toEqual({});
  } finally {
    await hub.put(url, { data: before });
    await hub.dispose();
  }
});

test('scene editor: a new scene offers exclusions, keeps typed fields and is created once', async ({ page }) => {
  const hub = await hubApi('10.250.0.44');
  let id: string | undefined;
  try {
    await preparePage(page);
    await openUi(page);
    const writes = sceneWrites(page);
    await settingsScenes(page);
    await page.locator('#settings-drawer .create-scene-btn').first().click();
    await page.locator('#scene-editor-modal.open').waitFor();
    await addProfile(page, 'movie_night', 1);
    await addProfile(page, 'game_day', 2);
    await page.locator('#scene-editor-modal .conflict-warnings').waitFor();

    await page.locator('#scene-editor-name').fill('Draft scene');
    await page.locator('label:has(#scene-password-protected)').click();
    await page.locator('#scene-passcode').fill('2468');
    await page.locator('.remove-step-btn[data-index="1"]').click();
    await expect(page.locator('#scene-editor-modal .conflict-warnings')).toHaveCount(0);
    await expect(page.locator('#scene-editor-name')).toHaveValue('Draft scene');
    await expect(page.locator('#scene-passcode')).toHaveValue('2468');

    await addProfile(page, 'game_day', 2);
    const choice = page.locator('.conflict-choice input').first();
    const { pid, output, setting } = await choice.evaluate((el) => ({ ...(el as HTMLElement).dataset })) as Record<string, string>;
    await choice.check();
    expect(writes).toEqual([]);

    const created = page.waitForResponse((r) => r.request().method() === 'POST' && r.url().endsWith('/api/v2/scenes'));
    await page.locator('#scene-editor-save').evaluate((el) => { (el as HTMLElement).click(); (el as HTMLElement).click(); });
    const res = await created;
    expect(res.status(), await res.text()).toBe(201);
    id = (await res.json()).data.scene.id;
    await expect(page.locator('#scene-editor-modal')).not.toHaveClass(/open/);
    expect(writes).toEqual(['POST /api/v2/scenes']);
    const scene = (await (await hub.get(`/api/v2/scenes/${id}`)).json()).data.scene;
    expect(scene).toMatchObject({ name: 'Draft scene', password_protected: true });
    expect(scene.overrides).toEqual({ [pid]: { [output]: { [setting]: true } } });
  } finally {
    if (id) await hub.delete(`/api/v2/scenes/${id}`, { headers: { 'X-Passcode': '2468' } });
    await hub.dispose();
  }
});

/** Answer the next passcode prompt; resolves with its text. */
const answerPrompt = (page: Page, value: string) => new Promise<string>((resolve) => {
  page.once('dialog', async (dialog) => {
    const message = dialog.message();
    await dialog.accept(value);
    resolve(message);
  });
});

test('scene editor: saves the description and changes a passcode with the current one', async ({ page }) => {
  const hub = await hubApi('10.250.0.45');
  const created = await hub.post('/api/v2/scenes', {
    data: { name: 'Locked scene', description: 'First', password_protected: true, passcode: '2468' },
  });
  const { id } = (await created.json()).data.scene;
  const url = `/api/v2/scenes/${id}`;
  let pin = '2468';
  try {
    await preparePage(page);
    await openUi(page);
    await settingsScenes(page);
    await page.locator(`#settings-drawer .edit-scene-btn[data-id="${id}"]`).click();
    await page.locator('#scene-editor-modal.open').waitFor();
    await expect(page.locator('#scene-desc')).toHaveValue('First');
    await page.locator('#scene-desc').fill('Second');
    await page.locator('#scene-passcode').fill('1357');
    const prompt = answerPrompt(page, '2468');
    await page.locator('#scene-editor-save').click();
    expect(await prompt).toContain('current passcode of "Locked scene"');
    await expect(page.locator('#scene-editor-modal')).not.toHaveClass(/open/);
    pin = '1357';
    expect((await (await hub.get(url)).json()).data.scene.description).toBe('Second');
    expect((await hub.post(`${url}/execute`, { data: { passcode: '2468' } })).status()).toBe(403);
  } finally {
    expect((await hub.delete(url, { headers: { 'X-Passcode': pin } })).status()).toBe(200);
    await hub.dispose();
  }
});

test('a protected scene and profile are deleted with their passcode', async ({ page }) => {
  const hub = await hubApi('10.250.0.47');
  const profileId = 'e2e_delete_locked';
  const scene = await hub.post('/api/v2/scenes', {
    data: { name: 'Delete locked', password_protected: true, passcode: '2468' },
  });
  const { id } = (await scene.json()).data.scene;
  const profile = await hub.post('/api/profile', {
    data: { id: profileId, name: 'Delete locked', outputs: { 1: { input: 1 } }, password_protected: true, passcode: '2468' },
  });
  expect(profile.ok(), await profile.text()).toBe(true);
  /** Accept "Delete?" and then give the passcode; resolves with the text of the prompt. */
  const confirmAndAnswer = () => new Promise<string>((resolve) => {
    page.once('dialog', async (dialog) => {
      const prompt = answerPrompt(page, '2468');
      await dialog.accept();
      resolve(await prompt);
    });
  });
  try {
    await preparePage(page);
    await openUi(page);
    await page.locator('.tab-btn[data-tab="profiles"]:visible').first().click();
    await page.locator(`#scenes-list .edit-scene-btn[data-scene-id="${profileId}"]`).click();
    await page.locator('#profile-editor-modal.visible').waitFor();
    let prompt = confirmAndAnswer();
    await page.locator('#delete-profile-btn').click();
    expect(await prompt).toContain('to delete it');
    await expect(page.locator('#profile-editor-modal')).not.toHaveClass(/visible/);
    expect((await hub.get(`/api/profile/${profileId}`)).status()).toBe(404);

    await settingsScenes(page);
    prompt = confirmAndAnswer();
    await page.locator(`#settings-drawer .delete-scene-btn[data-id="${id}"]`).click();
    expect(await prompt).toContain('to delete it');
    await expect.poll(async () => (await hub.get(`/api/v2/scenes/${id}`)).status()).toBe(404);
  } finally {
    await hub.delete(`/api/v2/scenes/${id}`, { headers: { 'X-Passcode': '2468' } });
    await hub.delete(`/api/profile/${profileId}`, { headers: { 'X-Passcode': '2468' } });
    await hub.dispose();
  }
});

test('profile editor: removes a passcode with the current one and forgets a typed one', async ({ page }) => {
  const hub = await hubApi('10.250.0.46');
  const id = 'e2e_locked_profile';
  const created = await hub.post('/api/profile', {
    data: { id, name: 'Locked profile', outputs: { 1: { input: 1 } }, password_protected: true, passcode: '2468' },
  });
  expect(created.ok(), await created.text()).toBe(true);
  try {
    await preparePage(page);
    await openUi(page);
    await page.locator('.tab-btn[data-tab="profiles"]:visible').first().click();
    const edit = page.locator(`#scenes-list .edit-scene-btn[data-scene-id="${id}"]`);
    await edit.click();
    await page.locator('#profile-editor-modal.visible').waitFor();
    await page.locator('#profile-passcode').fill('9753');
    await page.locator('#cancel-profile-btn').click();
    await expect(page.locator('#profile-passcode')).toHaveValue('');

    await edit.click();
    await page.locator('#profile-editor-modal.visible').waitFor();
    await page.locator('label:has(#profile-password-protected)').click();
    const prompt = answerPrompt(page, '2468');
    await page.locator('#save-profile-btn').click();
    expect(await prompt).toContain('current passcode of "Locked profile"');
    await expect(page.locator('#profile-editor-modal')).not.toHaveClass(/visible/);
    const profiles = (await (await hub.get('/api/profiles')).json()).data.profiles as { id: string; password_protected: boolean }[];
    expect(profiles.find((p) => p.id === id)?.password_protected).toBe(false);
  } finally {
    await hub.delete(`/api/profile/${id}`, { headers: { 'X-Passcode': '2468' } });
    await hub.dispose();
  }
});
