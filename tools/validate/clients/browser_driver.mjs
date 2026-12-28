#!/usr/bin/env node
// Browser side of the `browser` validation client (tools/validate/clients/browser.py).
//
// Reads one JSON command per line on stdin, answers one JSON line on stdout:
//   {"id":1,"op":"start","baseURL":"http://127.0.0.1:18080","forwardedFor":"10.9.0.1","artifacts":"/abs/dir"}
//   {"id":2,"op":"perform","intent":"route","params":{"input":3,"output":1},"label":"routing.switch_one"}
//   {"id":3,"op":"observe","key":"ui.route.1"}
//   {"id":4,"op":"stop"}
// -> {"id":N,"ok":true,"result":{...}} | {"id":N,"ok":false,"error":"..."}
//
// Every action gets a fresh browser context, the same deterministic page setup
// as the Playwright suites (tests/e2e/support/ui.ts: seeded localStorage, Tron
// background off, transitions disabled) and drives the UI the way a user does
// (Control Deck -> drawer -> button). The Python side then checks the
// simulator: a UI action is proven by the device state, not by the screenshot.
// Functions passed to page.evaluate/addInitScript/waitForFunction run in the page.
/* global window, document */
import { chromium } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';

// Mirrors BASE_STORAGE in tests/e2e/support/ui.ts (first visit, no migration
// race, Tron background off).
const BASE_STORAGE = {
  orei_phase7_migration_done: 'true',
  orei_dashboard_config: JSON.stringify({
    pinnedWidgets: ['routing-dashboard'],
    hiddenMobileWidgets: [],
    widgetOrder: ['routing-dashboard'],
  }),
  tron_background_enabled: 'false',
};
const FREEZE_CSS = `*, *::before, *::after { transition-duration: 0s !important; transition-delay: 0s !important;
  animation-delay: 0s !important; caret-color: transparent !important; scroll-behavior: auto !important; }`;

let browser = null;
let cfg = null;

function send(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

async function newPage(storage = {}, forwardedFor = null) {
  const context = await browser.newContext({
    baseURL: cfg.baseURL,
    viewport: { width: 1440, height: 900 },
    locale: 'en-US',
    timezoneId: 'UTC',
    colorScheme: 'dark',
    serviceWorkers: 'block',
    // One client address per action (like the Playwright suites): the hub rate
    // limits per client (60 requests / 10 s) and one /ui load uses a third of that.
    extraHTTPHeaders: { 'X-Forwarded-For': forwardedFor ?? cfg.forwardedFor },
  });
  const page = await context.newPage();
  const problems = { pageErrors: [], consoleErrors: [], apiCalls: [], apiRequestCount: 0 };
  page.on('pageerror', (e) => problems.pageErrors.push(`${e.name}: ${e.message}`));
  page.on('console', (m) => {
    if (m.type() === 'error') problems.consoleErrors.push(m.text());
  });
  page.on('response', (r) => {
    const req = r.request();
    const url = new URL(r.url());
    if (url.pathname.startsWith('/api/')) problems.apiRequestCount++;
    if (url.pathname.startsWith('/api/') && req.method() !== 'GET') {
      problems.apiCalls.push({ method: req.method(), path: url.pathname, body: req.postData(), status: r.status() });
    }
  });
  await page.addInitScript(
    ({ storage, css }) => {
      try {
        if (!sessionStorage.getItem('__validate_seeded')) {
          localStorage.clear();
          for (const [k, v] of Object.entries(storage)) localStorage.setItem(k, v);
          sessionStorage.setItem('__validate_seeded', '1');
        }
      } catch {
        /* storage unavailable */
      }
      const inject = () => {
        const style = document.createElement('style');
        style.textContent = css;
        document.head.appendChild(style);
      };
      if (document.head) inject();
      else document.addEventListener('DOMContentLoaded', inject, { once: true });
    },
    { storage: { ...BASE_STORAGE, ...storage }, css: FREEZE_CSS },
  );
  return { context, page, problems };
}

// Same readiness condition as waitForUiReady() in tests/e2e/support/ui.ts.
async function openUi(page, steps) {
  await page.goto('/ui');
  await page.waitForFunction(
    () =>
      !!window.app &&
      !!document.querySelector('#drawer-tab-settings-list li.tab-settings-item') &&
      !!window.cecTray &&
      window.state?.ui?.dataLoaded === true,
    undefined,
    { timeout: 20_000 },
  );
  await page.waitForTimeout(600);
  steps.push('open /ui and wait until the app has loaded its data');
}

async function openDrawer(page, button, root, steps) {
  await page.locator('#menu-toggle').click();
  await page.locator('#side-nav-drawer.open').waitFor();
  await page.locator(`#${button}`).click();
  await page.locator(root).first().waitFor({ state: 'visible' });
  await page.waitForTimeout(300);
  steps.push(`open the Control Deck and the ${button.replace('drawer-', '').replace('-btn', '')} drawer`);
}

const waitForCall = (page, method, ...pathParts) =>
  page.waitForResponse(
    (r) => r.request().method() === method && pathParts.some((p) => new URL(r.url()).pathname.includes(p)),
    { timeout: 20_000 },
  );

const FLOWS = {
  async route(page, p, steps) {
    await openUi(page, steps);
    const cell = page.locator(`#matrix-grid .matrix-route[data-input="${p.input}"][data-output="${p.output}"]`);
    // The grid posts /api/output/{n}/source (matrix-grid.js handleCellClick).
    const call = waitForCall(page, 'POST', '/api/switch', `/api/output/${p.output}/source`);
    await cell.click();
    steps.push(`click the matrix grid cell input ${p.input} / output ${p.output}`);
    return call;
  },
  async route_all(page, p, steps) {
    await openUi(page, steps);
    await openDrawer(page, 'drawer-routing-btn', '#routing-drawer.open', steps);
    const call = waitForCall(page, 'POST', '/api/switch');
    await page.locator(`#routing-drawer .routing-btn[data-input="${p.input}"]`).click();
    steps.push(`click input ${p.input} in the Route To All drawer`);
    return call;
  },
  async preset_recall(page, p, steps) {
    await openUi(page, steps);
    await openDrawer(page, 'drawer-presets-btn', '#presets-drawer.open', steps);
    await page.locator(`#presets-drawer .preset-row[data-preset-number="${p.preset}"] .preset-expand-btn`).click();
    steps.push(`expand preset ${p.preset}`);
    const call = waitForCall(page, 'POST', `/api/preset/${p.preset}`);
    await page.locator(`#presets-drawer .btn-recall-preset[data-preset="${p.preset}"]`).click();
    steps.push(`click Recall on preset ${p.preset}`);
    return call;
  },
  async preset_rename(page, p, steps) {
    await openUi(page, steps);
    await openDrawer(page, 'drawer-presets-btn', '#presets-drawer.open', steps);
    await page.locator(`#presets-drawer .preset-row-edit-btn[data-preset="${p.preset}"]`).click();
    const input = page.locator(`#presets-drawer .preset-row[data-preset-number="${p.preset}"] .preset-rename-input`);
    await input.fill(p.name);
    steps.push(`click Rename on preset ${p.preset} and type "${p.name}"`);
    const call = waitForCall(page, 'POST', `/api/device-settings/preset/${p.preset}/name`);
    await page.locator(`#presets-drawer .preset-save-btn[data-preset="${p.preset}"]`).click();
    steps.push('click Save Name');
    return call;
  },
};

/** The response of the run request the flow is about: the one with the passcode, if there is one. */
const waitForRun = (page, pathPart, passcode) =>
  page.waitForResponse(
    (r) =>
      r.request().method() === 'POST' &&
      new URL(r.url()).pathname.endsWith(pathPart) &&
      (!passcode || (r.request().postData() ?? '').includes(passcode)),
    { timeout: 30_000 },
  );

async function openKiosk(page, steps) {
  await page.goto('/kiosk');
  await page.locator('#kioskGrid .kiosk-btn').nth(7).waitFor({ timeout: 20_000 });
  await page.locator('#statusText', { hasText: 'Connected' }).waitFor({ timeout: 20_000 });
  await page.waitForTimeout(600);
  steps.push('open /kiosk and wait until it shows the inputs');
}

Object.assign(FLOWS, {
  async macro_run(page, p, steps) {
    await openUi(page, steps);
    await page.locator('.tab-btn[data-tab="dashboard"]:visible').first().click();
    const card = page.locator(`#dashboard-cards-grid .dashboard-card-action[data-type="macro"][data-id="${p.macro_id}"]`);
    if (!(await card.count())) {
      await page.locator('#add-card-btn').click();
      await page.locator('#dashboard-card-picker.visible .picker-tab-btn[data-tab="macros"]').click();
      await Promise.all([
        waitForCall(page, 'POST', '/api/dashboard/cards'),
        page.locator(`#dashboard-card-picker .picker-add-btn[data-type="macro"][data-id="${p.macro_id}"]`).click(),
      ]);
      await card.waitFor({ state: 'attached' });
      await page.locator('#close-picker-btn').click();
      // Dismiss setup feedback before checking the macro's own success/error.
      await page.locator('#toast-container .toast.success .toast-close').click();
      await page.locator('#toast-container .toast.success').waitFor({ state: 'detached' });
      steps.push(`add macro ${p.macro_id} through the dashboard card picker and dismiss its setup toast`);
    }
    const [response] = await Promise.all([
      waitForRun(page, `/api/cec/macro/${p.macro_id}/execute`),
      card.click(),
    ]);
    steps.push(`click Run on the dashboard card for macro ${p.macro_id}`);
    return response;
  },
  async shortcut_run(page, p, steps) {
    await openUi(page, steps);
    await openDrawer(page, 'drawer-shortcuts-btn', '#shortcuts-drawer.open', steps);
    // The Phase 7 UI keeps the one_to_one alias for this legacy REST key.
    const id = `builtin.${p.key === 'route_one_to_one' ? 'one_to_one' : p.key}`;
    const [response] = await Promise.all([
      waitForRun(page, `/api/shortcuts/${id}/execute`),
      page.locator(`#shortcuts-drawer .shortcut-execute-btn[data-id="${id}"]`).click(),
    ]);
    steps.push(`click Execute on shortcut ${id}`);
    return response;
  },
  // Recall from the Profiles tab (web/js/components/scenes-panel.js), the way a
  // user does. A protected profile opens the passcode prompt, answered with
  // p.passcode or cancelled (see perform()).
  async profile_recall(page, p, steps) {
    if (p.via === 'kiosk') return kioskProfileRecall(page, p, steps);
    await openUi(page, steps);
    await page.locator('.tab-btn[data-tab="profiles"]:visible').first().click();
    await page.waitForTimeout(400);
    steps.push('open the Profiles tab');
    const call = p.passcode
      ? waitForRun(page, `/api/profile/${p.profile_id}/recall`, p.passcode)
      : waitForRun(page, `/api/profile/${p.profile_id}/recall`);
    await page.locator(`#scenes-list .recall-scene-btn[data-scene-id="${p.profile_id}"]`).click();
    steps.push(`click Activate on profile ${p.profile_id}`);
    return call;
  },
  // Run from its dashboard card when the layout has one, else from the Settings
  // drawer's Scenes tab (the drawer only opens through #settings/<tab>).
  async scene_run(page, p, steps) {
    await openUi(page, steps);
    await page.locator('.tab-btn[data-tab="dashboard"]:visible').first().click();
    await page.waitForTimeout(400);
    const card = page.locator(`#dashboard-cards-grid .dashboard-card-action[data-type="scene"][data-id="${p.scene_id}"]`);
    let button = card;
    if (await card.count()) {
      steps.push(`open the Dashboard tab; scene ${p.scene_id} has a card`);
    } else {
      await page.evaluate(() => {
        window.location.hash = '#settings/scenes';
      });
      await page.locator('#settings-drawer.open').waitFor();
      await page.waitForTimeout(300);
      button = page.locator(`#settings-drawer .execute-scene-btn[data-id="${p.scene_id}"]`);
      steps.push('open the Settings drawer on the Scenes tab (#settings/scenes)');
    }
    const call = waitForRun(page, `/api/v2/scenes/${p.scene_id}/execute`, p.passcode);
    await button.click();
    steps.push(`click Execute on scene ${p.scene_id}`);
    return call;
  },
  async scene_wait_edit(page, p, steps) {
    await openUi(page, steps);
    await page.evaluate(() => { window.location.hash = '#settings/scenes'; });
    await page.locator('#settings-drawer.open').waitFor();
    await page.locator(`#settings-drawer .edit-scene-btn[data-id="${p.scene_id}"]`).click();
    await page.locator('#scene-editor-modal.open').waitFor();
    await page.locator('#settings-drawer.open').waitFor({ state: 'hidden' });
    const addWaitStep = async () => {
      await page.locator('#add-wait-step-btn').click();
      const waitModal = page.locator('.editor-shell');
      if (await waitModal.count()) {
        await page.getByLabel('Wait duration in seconds').fill(String(p.seconds));
        await waitModal.getByRole('button', { name: 'Save', exact: true }).click();
      }
    };
    await addWaitStep();
    await page.locator('#scene-steps-list .step-item').filter({ hasText: `${p.seconds} seconds` }).waitFor();
    steps.push(`edit ${p.scene_id}, add a ${p.seconds}-second wait through the duration prompt`);
    await addWaitStep();
    await page.waitForFunction(() => document.querySelectorAll('#scene-steps-list .step-item').length === 2);
    await page.locator('.remove-step-btn[data-index="0"]').click();
    await page.waitForFunction(() => document.querySelectorAll('#scene-steps-list .step-item').length === 1);
    steps.push('add a second wait, remove the first, and verify exactly one step remains after rerendering');
    const call = waitForCall(page, 'PUT', `/api/v2/scenes/${p.scene_id}`);
    await page.locator('#scene-editor-save').click();
    steps.push('save the scene through the editor');
    return call;
  },
  async scene_conflicts(page, p, steps) {
    await openUi(page, steps);
    await page.evaluate(() => { window.location.hash = '#settings/scenes'; });
    await page.locator('#settings-drawer.open').waitFor();
    const call = waitForCall(page, 'POST', '/api/v2/scenes/validate');
    await page.locator(`#settings-drawer .edit-scene-btn[data-id="${p.scene_id}"]`).click();
    await page.locator('#scene-editor-modal.open .conflict-warnings').waitFor();
    steps.push('open the saved scene through Settings; read its actual profile conflicts');
    return call;
  },
  // Kiosk routing wizard (web/kiosk.html): tap an input, choose the output (or
  // "Route to All Outputs"), set the options, Apply. The flow ends when the last
  // output setting request has answered.
  async kiosk_route(page, p, steps) {
    await openKiosk(page, steps);
    const targets = p.output === 'all' ? 8 : 1;
    const settings = [];
    page.on('response', (r) => {
      if (/\/api\/output\/\d\/(hdcp|hdr|scaler|arc|mute)$/.test(new URL(r.url()).pathname)) settings.push(r);
    });
    await page.locator('#kioskGrid .kiosk-btn').nth(p.input - 1).click();
    await page.locator('#routingModal.show').waitFor();
    steps.push(`tap input ${p.input}`);
    if (p.output === 'all') await page.locator('#routeToAllBtn').click();
    else await page.locator(`#wizardOutputsList .wizard-option-btn[data-output="${p.output}"]`).click();
    await page.locator('#routingStep2').waitFor({ state: 'visible' });
    steps.push(p.output === 'all' ? 'choose "Route to All Outputs"' : `choose output ${p.output}`);
    // Leave omitted options untouched so the scenario checks the actual wizard defaults.
    if (p.mute !== undefined) {
      await page.locator('#routingMuteAudio').selectOption(String(p.mute));
      steps.push(`set output audio to ${p.mute ? 'Mute' : 'Unmute'}`);
    }
    if (p.arc !== undefined) {
      await page.locator('#toggleAdvancedRouting').click();
      await page.locator('#routingArc').selectOption(String(p.arc));
      steps.push(`set ARC to ${p.arc ? 'Enable' : 'Disable'}`);
    }
    const routed = waitForCall(page, 'POST', '/api/switch', p.output === 'all' ? '/api/switch' : `/api/output/${p.output}/source`);
    await page.locator('#routingApplyBtn').click();
    steps.push('click Apply Routing');
    const response = await routed;
    const deadline = Date.now() + 20_000;
    const expected = targets * [p.mute, p.arc].filter((value) => value !== undefined).length;
    while (settings.length < expected && Date.now() < deadline) await page.waitForTimeout(100);
    await page.waitForTimeout(500);
    const statuses = await Promise.all(settings.map(async (r) => `${new URL(r.url()).pathname} ${r.status()}`));
    steps.push(`the kiosk sent ${settings.length} output setting requests: ${statuses.filter((s) => !s.endsWith(' 200')).join(', ') || 'all 200'}`);
    return response;
  },
});

// Kiosk Profiles tab: tap the profile's slot; a PIN pad (UI-48) is answered with
// p.passcode digit by digit, or cancelled when there is none.
async function kioskProfileRecall(page, p, steps) {
  await openKiosk(page, steps);
  await page.locator('.kiosk-tab-btn[data-tab="profiles"]').click();
  await page.waitForTimeout(400);
  steps.push('open the kiosk Profiles tab');
  const call = waitForRun(page, `/api/profile/${p.profile_id}/recall`, p.passcode);
  await page.locator('#profilesGrid .kiosk-btn', { hasText: p.name }).click();
  steps.push(`tap the "${p.name}" slot`);
  const pad = page.locator('#passcodeModal.show');
  if (await pad.waitFor({ timeout: 3000 }).then(() => true, () => false)) {
    if (p.passcode) {
      for (const d of String(p.passcode)) await page.locator(`#passcodeModal [data-digit="${d}"]`).click();
      await page.locator('#passcodeOkBtn').click();
      steps.push('enter the passcode on the PIN pad and tap OK');
    } else {
      await page.locator('#passcodeCancelBtn').click();
      steps.push('tap Cancel on the PIN pad');
    }
  }
  return call;
}

const FLOW_STORAGE = { route: { 'matrix-view-mode': 'grid' } };

/** Toasts the page shows: main UI (#toast-container) and kiosk (#kioskToast). */
async function shownToasts(page) {
  return page
    .evaluate(() => {
      const main = [...document.querySelectorAll('#toast-container .toast')].map((t) => {
        const kind = ['success', 'error', 'warning', 'info'].find((k) => t.classList.contains(k)) ?? 'info';
        return `${kind}: ${t.querySelector('.toast-message')?.textContent ?? ''}`;
      });
      // The kiosk toast keeps its last message after it hides (2.5 s): report it as shown.
      const kiosk = document.getElementById('kioskToast');
      if (kiosk?.textContent.trim()) {
        const kind = ['success', 'error', 'warning', 'info'].find((k) => kiosk.classList.contains(k)) ?? 'info';
        main.push(`${kind}: ${kiosk.textContent.trim()}`);
      }
      return main;
    })
    .catch(() => []);
}

// ---------------------------------------------------------------------------
// Watchers: one /ui page and one /kiosk page that stay open for the whole run,
// like screens on the wall, and show what reached them live. After their first
// load, the status reads they make (the kiosk polls /api/status every 5 s) still
// reach the hub, but the answers are stripped of all matrix state: success and
// the HTTP status stay (so "matrix unreachable" still shows), routing, names and
// port details go. Anything a watcher shows later can only have arrived over the
// hub's WebSocket (docs/api/WEBSOCKET.md).
// ---------------------------------------------------------------------------

const watchers = {};
const STATE_READS = /\/api\/(status|inputs|outputs)(\/|$|\?)/;

async function stripStateReads(page) {
  await page.route(
    (url) => STATE_READS.test(url.pathname),
    async (route) => {
      if (route.request().method() !== 'GET') return route.fallback();
      let response;
      try {
        response = await route.fetch();
      } catch {
        return route.abort();
      }
      let body;
      try {
        body = await response.json();
      } catch {
        return route.fulfill({ response });
      }
      const link = body && typeof body.data === 'object' && body.data ? body.data : {};
      const stripped = { ...body, data: body.success ? { connected: link.connected, state: link.state } : body.data };
      return route.fulfill({ response, json: stripped });
    },
  );
}

async function watcher(kind) {
  if (watchers[kind]) return watchers[kind];
  const forwardedFor = `${cfg.forwardedFor.split('.').slice(0, 3).join('.')}.${kind === 'ui' ? 201 : 202}`;
  const { context, page } = await newPage(kind === 'ui' ? { 'matrix-view-mode': 'grid' } : {}, forwardedFor);
  if (kind === 'ui') {
    await openUi(page, []);
  } else {
    await page.goto('/kiosk');
    await page.locator('#kioskGrid .kiosk-btn').nth(7).waitFor({ timeout: 20_000 });
    await page.waitForFunction(() => document.querySelector('#statusText')?.textContent === 'Connected', undefined, {
      timeout: 20_000,
    });
    await page.waitForTimeout(600);
  }
  await stripStateReads(page);
  watchers[kind] = { context, page };
  return watchers[kind];
}

// What a person looking at the screen sees, read from the DOM.
const OBSERVERS = {
  ui: (page, parts) =>
    page.evaluate((parts) => {
      const statusOf = (el) => {
        if (!el) return null;
        const cls = [...el.classList].find((c) => c.startsWith('status-'));
        return cls ? cls.slice('status-'.length) : null;
      };
      const [what, n] = parts;
      if (what === 'route') {
        const cell = document.querySelector(`#matrix-grid .matrix-route.active[data-output="${n}"]`);
        return cell ? Number(cell.dataset.input) : null;
      }
      if (what === 'input') return statusOf(document.querySelectorAll('#matrix-grid .matrix-input-label')[n - 1]);
      if (what === 'output') return statusOf(document.querySelectorAll('#matrix-grid .matrix-header:not(.corner)')[n - 1]);
      if (what === 'input_name') return document.querySelectorAll('#matrix-grid .matrix-input-label')[n - 1]?.title ?? null;
      if (what === 'header') {
        const el = document.getElementById('header-title-text');
        return el?.classList.contains('connected') ? 'connected' : 'disconnected';
      }
      throw new Error(`unknown ui key ${parts.join('.')}`);
    }, parts),
  kiosk: (page, parts) =>
    page.evaluate((parts) => {
      const [what, n] = parts;
      if (what === 'route') {
        const text = document.querySelectorAll('#outputStatusGrid .output-tile')[n - 1]?.querySelector('.output-tile-input')?.textContent;
        return text && /^\d+$/.test(text.trim()) ? Number(text.trim()) : null;
      }
      if (what === 'input') {
        const btn = document.querySelectorAll('#kioskGrid .kiosk-btn')[n - 1];
        const cls = btn && [...btn.classList].find((c) => c.startsWith('status-'));
        return cls ? cls.slice('status-'.length) : null;
      }
      if (what === 'status') return document.querySelector('#statusText')?.textContent ?? null;
      throw new Error(`unknown kiosk key ${parts.join('.')}`);
    }, parts),
};

async function observe(key) {
  const [kind, ...rest] = key.split('.');
  if (!OBSERVERS[kind]) throw new Error(`unknown key ${key} (ui.* or kiosk.*)`);
  const { page } = await watcher(kind);
  const parts = rest.map((p) => (/^\d+$/.test(p) ? Number(p) : p));
  return OBSERVERS[kind](page, parts);
}

async function perform(msg) {
  const flow = FLOWS[msg.intent];
  if (!flow) return { unsupported: true };
  // The drawer executes saved parameters; it has no inputs for REST overrides.
  if (msg.intent === 'shortcut_run' && Object.keys(msg.params?.params ?? {}).length) return { unsupported: true };
  const { context, page, problems } = await newPage(FLOW_STORAGE[msg.intent] ?? {}, msg.forwardedFor);
  const steps = [];
  const screenshots = [];
  // window.prompt / confirm: a passcode prompt is answered with params.passcode,
  // or cancelled when the scenario gives none (UI-01).
  const dialogs = [];
  let promptValue = msg.intent === 'scene_wait_edit' ? msg.params?.seconds : msg.params?.passcode;
  page.on('dialog', async (dialog) => {
    dialogs.push(dialog.message());
    const passcode = promptValue;
    if (dialog.type() === 'prompt' && passcode) {
      steps.push(`answer the prompt "${dialog.message()}" with the passcode`);
      await dialog.accept(String(passcode));
    } else {
      steps.push(`cancel the ${dialog.type()} "${dialog.message()}"`);
      await dialog.dismiss();
    }
  });
  let toasts; // what the page shows at the end (set on success and on error)
  const shot = async (tag) => {
    // Per-action directory next to the evidence record, else the run's artifacts dir.
    const dir = msg.artifacts ?? cfg.artifacts;
    if (!dir) return;
    fs.mkdirSync(dir, { recursive: true });
    const file = msg.artifacts ? path.join(dir, `${tag}.png`) : path.join(dir, `${msg.label ?? msg.intent}-${tag}.png`);
    await page.screenshot({ path: file });
    screenshots.push(file);
  };
  let status = null;
  let shown = {};
  let pinProbe = null;
  let error = null;
  try {
    // A bounded real-UI sequence prepares lockout without failed API setup calls.
    // The final action may target a different item to prove per-item isolation.
    const probe = msg.params?.pin_lockout;
    if (probe) {
      if (!['profile_recall', 'scene_run'].includes(msg.intent) || msg.params?.via ||
          probe.attempts !== 5 || !/^\d{4,8}$/.test(probe.wrong_passcode ?? '')) {
        throw new Error('pin_lockout requires five numeric wrong-PIN attempts on a profile or scene UI flow');
      }
      const idKey = msg.intent === 'profile_recall' ? 'profile_id' : 'scene_id';
      const target = { ...msg.params, [idKey]: probe.item_id ?? msg.params[idKey] };
      pinProbe = { attempts: [], item_id: target[idKey] };
      for (let n = 1; n <= probe.attempts; n++) {
        promptValue = probe.wrong_passcode;
        const attempt = await flow(page, { ...target, passcode: promptValue }, steps);
        const body = await attempt.json();
        pinProbe.attempts.push({ status: attempt.status(), code: body?.data?.error });
        if (attempt.status() !== 403 || body?.data?.error !== 'invalid_passcode') {
          throw new Error(`wrong-PIN attempt ${n} did not return 403 invalid_passcode`);
        }
        await page.locator('#toast-container .toast.error .toast-message').filter({ hasText: 'Invalid passcode' }).waitFor();
        steps.push(`actual UI wrong-PIN attempt ${n}: HTTP 403 invalid_passcode; visible Invalid passcode`);
        await shot(`wrong-pin-${n}`);
      }
      promptValue = undefined;
      const locked = await flow(page, { ...target, passcode: undefined }, steps);
      const body = await locked.json();
      const retryAfter = locked.headers()['retry-after'];
      await page.locator('#toast-container .toast.error .toast-message')
        .filter({ hasText: /Too many wrong passcodes; try again in \d+ s/ }).waitFor();
      const visible = (await shownToasts(page)).some((t) => /^error: .*Too many wrong passcodes; try again in \d+ s/.test(t));
      pinProbe.locked = { status: locked.status(), code: body?.data?.error, retry_after: retryAfter,
        body_retry_after: body?.data?.retry_after, visible };
      shown['pin.wrong_attempts'] = pinProbe.attempts.length;
      shown['pin.lockout_visible'] = visible;
      shown['pin.retry_after_positive'] = locked.status() === 429 && body?.data?.error === 'passcode_locked' &&
        /^\d+$/.test(retryAfter ?? '') && Number(retryAfter) > 0 && Number(retryAfter) === body?.data?.retry_after;
      steps.push(`actual UI locked click: HTTP ${locked.status()} ${body?.data?.error}; Retry-After ${retryAfter}; visible lockout ${visible}`);
      await shot('locked');
      promptValue = msg.params?.passcode;
    }
    const response = await flow(page, msg.params ?? {}, steps);
    status = response.status();
    steps.push(`the page sent ${response.request().method()} ${new URL(response.url()).pathname} -> HTTP ${status}`);
    await page.waitForLoadState('networkidle', { timeout: 3000 }).catch(() => {});
    await page.waitForTimeout(500);
    toasts = await shownToasts(page);
    if (msg.intent === 'scene_conflicts') {
      shown = { 'scene.conflict_count': await page.locator('.conflict-group').count(),
        'scene.values': await page.locator('.conflict-choice .conflict-value').allTextContents() };
    }
    if (toasts.length) steps.push(`the page shows: ${toasts.join(' | ')}`);
    await shot('after');
  } catch (e) {
    error = `${e.name}: ${e.message.split('\n')[0]}`;
    toasts = await shownToasts(page);
    await shot('error').catch(() => {});
  } finally {
    await context.close();
  }
  return { status, error, steps, screenshots, toasts, dialogs, shown, pinProbe, ...problems };
}

const rl = readline.createInterface({ input: process.stdin });
rl.on('line', async (line) => {
  let msg;
  try {
    msg = JSON.parse(line);
  } catch {
    return;
  }
  try {
    if (msg.op === 'start') {
      cfg = msg;
      browser = await chromium.launch();
      send({ id: msg.id, ok: true, result: { browser: `chromium ${browser.version()}` } });
    } else if (msg.op === 'perform') {
      send({ id: msg.id, ok: true, result: await perform(msg) });
    } else if (msg.op === 'observe') {
      send({ id: msg.id, ok: true, result: { value: await observe(msg.key) } });
    } else if (msg.op === 'stop') {
      for (const w of Object.values(watchers)) await w.context.close().catch(() => {});
      if (browser) await browser.close();
      send({ id: msg.id, ok: true, result: {} });
      process.exit(0);
    }
  } catch (e) {
    send({ id: msg.id, ok: false, error: `${e.name}: ${e.message}` });
  }
});
