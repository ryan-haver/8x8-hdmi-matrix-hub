"""WP-E2 Track 3: exercise the classic browser components using the pinned npm Playwright.

No server or matrix is needed. Install the UI dev dependencies with ``npm ci``
and the matching Chromium with ``npx playwright install chromium``.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = ROOT / "web" / "js" / "components"


def require_ui_dependencies() -> None:
    """The Python-only CI job omits npm tooling; the UI job runs these checks."""
    if not shutil.which("node") or not (ROOT / "node_modules" / "@playwright" / "test").is_dir():
        pytest.skip("UI checks need npm ci; they run in the UI CI job")


def browser_check(body: str, *, scripts: tuple[str, ...] = ("editor-shell.js", "cec-remote.js")) -> None:
    """Run real DOM, focus, keyboard and pointer assertions; surface JS failures in pytest."""
    require_ui_dependencies()
    paths = [str(COMPONENTS / name) for name in scripts]
    source = """
        import { chromium, expect } from '@playwright/test';
        const browser = await chromium.launch();
        const page = await browser.newPage();
        page.setDefaultTimeout(5000);
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        try {
            await page.setContent('<button id="launcher">Launch</button><div id="mount"></div>');
            // Match the app's authored display rule, which overrides the UA hidden rule.
            await page.addStyleTag({ content: '.btn { display: inline-flex; }' });
            await page.evaluate(() => {
                window.prompt = () => { throw new Error('Native prompt must never be used'); };
                window.calls = [];
                window.api = { sendCecCommand: async (...args) => {
                    calls.push(args); return { success: true };
                } };
            });
    """
    source += f"for (const path of {json.dumps(paths)}) await page.addScriptTag({{ path }});\n"
    source += body
    source += "\nexpect(errors).toEqual([]);\n} finally { await browser.close(); }\n"
    result = subprocess.run(
        [shutil.which("node") or "node", "--input-type=module"],
        input=source,
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_shell_validation_actions_and_nested_focus() -> None:
    browser_check("""
        await page.locator('#launcher').focus();
        await page.evaluate(() => {
            window.shell = new EditorShell({ title: 'Profile', icon: '★', drawer: true,
                onSave: () => { calls.push('save'); shell.showValidationErrors(['Name required']); return false; },
                onDelete: () => { calls.push('delete'); }
            }).open();
            shell.showValidationErrors(['<img src=x onerror=alert(1)>', { message: 'Choose a target' }]);
        });
        await expect(page.getByRole('dialog')).toHaveAccessibleName('Profile');
        await expect(page.getByRole('alert')).toContainText('<img src=x onerror=alert(1)>');
        expect(await page.locator('.editor-shell-validation img').count()).toBe(0);
        await expect(page.getByRole('alert').locator('li')).toHaveCount(2);
        expect(await page.locator('.editor-shell-body').evaluate(el => getComputedStyle(el).overflow)).toBe('auto');
        expect(await page.locator('.editor-shell-footer').evaluate(el => getComputedStyle(el).position)).toBe('sticky');
        await page.evaluate(() => shell.clearValidationErrors());
        await expect(page.getByRole('alert')).toBeHidden();
        await page.getByRole('button', { name: 'Save', exact: true }).click();
        await expect(page.getByRole('alert')).toHaveText('Name required');
        await expect(page.getByRole('dialog')).toBeVisible();
        await page.evaluate(() => EditorShell.openPicker({ items: ['Play'] }));
        await page.keyboard.press('Escape');
        await expect(page.getByRole('dialog')).toHaveCount(1);
        expect(await page.evaluate(() => document.body.style.overflow)).toBe('hidden');
        await page.getByRole('button', { name: 'Delete', exact: true }).click();
        await expect(page.getByRole('dialog')).toHaveCount(0);
        await expect(page.locator('#launcher')).toBeFocused();
        expect(await page.evaluate(() => document.body.style.overflow)).toBe('');
        expect(await page.evaluate(() => calls)).toEqual(['save', 'delete']);
        await page.evaluate(() => new EditorShell({ onCancel: () => calls.push('cancel') }).open());
        await page.getByRole('button', { name: 'Cancel', exact: true }).click();
        expect(await page.evaluate(() => calls.at(-1))).toBe('cancel');
    """)


def test_searchable_picker_keyboard_filter_empty_and_click() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.items = [{ id: 'play', name: 'Play', keywords: 'media' },
                { id: 'pause', label: 'Pause', description: 'media' }, { id: 'up', name: 'Up' }];
            EditorShell.openPicker({ title: 'Step', items, placeholder: 'Find command',
                onSelect: item => calls.push({ id: item.id, same: item === items[1] }) });
        });
        const search = page.getByRole('combobox');
        await expect(search).toBeFocused();
        await search.fill('MEDIA');
        await expect(page.getByRole('option')).toHaveCount(2);
        await search.press('ArrowUp');
        await expect(page.getByRole('option', { name: 'Pause' })).toHaveAttribute('aria-selected', 'true');
        await search.press('ArrowDown');
        await expect(page.getByRole('option', { name: 'Play', exact: true })).toHaveAttribute('aria-selected', 'true');
        await search.press('ArrowDown');
        await search.press('Enter');
        expect(await page.evaluate(() => calls)).toEqual([{ id: 'pause', same: true }]);
        await expect(page.getByRole('dialog')).toHaveCount(0);
        await page.evaluate(() => EditorShell.openPicker({ items: ['Play', '<svg onload=alert(1)>'], onSelect: item => calls.push(item) }));
        await search.fill('missing');
        await expect(page.getByText('No matches')).toBeVisible();
        await search.press('ArrowDown');
        await search.press('Enter');
        expect(await page.evaluate(() => calls.length)).toBe(1);
        await search.fill('svg');
        expect(await page.locator('.editor-picker-list svg').count()).toBe(0);
        await page.getByRole('option').click();
        expect(await page.evaluate(() => calls.at(-1))).toBe('<svg onload=alert(1)>');
        await page.evaluate(() => EditorShell.openPicker({ items: [] }));
        await page.keyboard.press('Escape');
        await expect(page.getByRole('dialog')).toHaveCount(0);
    """)


def test_scene_step_bridge_replaces_all_prompt_paths_without_changing_markup() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.state = { profiles: [{ id: 'movie', name: 'Movie Night' }],
                systemActions: [{ key: 'wake', name: 'Wake up' }], cecMacros: [{ id: 'tv', name: 'TV On' }] };
            window.Helpers = { escapeHtml: value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('"', '&quot;') };
        });
        await page.addScriptTag({ path: 'web/js/components/scene-editor.js' });
        const before = await page.locator('#scene-editor-modal').innerHTML();
        await page.evaluate(() => {
            EditorShell.installSceneEditor(sceneEditor, state);
            sceneEditor.validateScene = () => calls.push('validate');
        });
        expect(await page.locator('#scene-editor-modal').innerHTML()).toBe(before);
        await page.evaluate(() => sceneEditor.open());
        await page.locator('#scene-editor-name').fill('Unsaved scene');
        await page.locator('#scene-desc').fill('Keep my description');
        for (const [type, label] of [['profile', 'Movie Night'], ['system_action', 'Wake up'], ['macro', 'TV On']]) {
            await page.evaluate(type => sceneEditor.addStep(type), type);
            await page.getByRole('combobox').fill(label);
            await page.getByRole('combobox').press('Enter');
        }
        await page.evaluate(() => sceneEditor.addStep('wait'));
        await page.getByLabel('Wait duration in seconds').fill('31');
        await page.locator('.editor-shell').getByRole('button', { name: 'Save', exact: true }).click();
        await expect(page.getByRole('alert')).toContainText('0.5 and 30');
        await page.getByLabel('Wait duration in seconds').fill('0.75');
        await page.locator('.editor-shell').getByRole('button', { name: 'Save', exact: true }).click();
        await expect(page.locator('.editor-shell')).toHaveCount(0);
        expect(await page.evaluate(() => sceneEditor.sceneData.steps)).toEqual([
            { type: 'profile', id: 'movie' }, { type: 'system_action', id: 'wake' },
            { type: 'macro', id: 'tv' }, { type: 'wait', id: '', params: { seconds: 0.75 } }
        ]);
        await expect(page.locator('#scene-editor-name')).toHaveValue('Unsaved scene');
        await expect(page.locator('#scene-desc')).toHaveValue('Keep my description');
        expect(await page.evaluate(() => calls)).toEqual(['validate']);
        await page.evaluate(() => sceneEditor.addStep('macro'));
        await expect(page.getByRole('option')).toHaveText(['TV On']);  // a macro may be used again
        await page.keyboard.press('Escape');
        expect(await page.evaluate(() => sceneEditor.sceneData.steps.length)).toBe(4);

        // The hub refuses a profile that is in the scene twice, so it is not offered again.
        await page.evaluate(() => {
            window.toast = { info: message => calls.push(message) };
            state.profiles.push({ id: 'music', name: 'Music' });
            sceneEditor.addStep('profile');
        });
        await expect(page.getByRole('option')).toHaveText(['Music']);
        await page.getByRole('combobox').press('Enter');
        await page.evaluate(() => sceneEditor.addStep('profile'));
        await expect(page.locator('.editor-shell')).toHaveCount(0);
        expect(await page.evaluate(() => calls)).toEqual(['validate', 'validate', 'Every profile is already in this scene']);
        await page.evaluate(() => { sceneEditor.sceneData.steps.shift(); sceneEditor.addStep('profile'); });
        await expect(page.getByRole('option')).toHaveText(['Movie Night']);

        // Without any profile the list is empty, even if the scene still has a deleted one.
        await page.keyboard.press('Escape');
        await page.evaluate(() => { state.profiles = []; calls.length = 0; sceneEditor.addStep('profile'); });
        await expect(page.locator('.editor-picker-list')).toHaveText('No matches');
        expect(await page.evaluate(() => calls)).toEqual([]);
    """)


def test_scene_editor_draft_survives_slow_answers_and_leaves_nothing_behind() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.state = { profiles: [], loadPhase8Scenes: () => {} };
            window.toast = { success: () => {}, error: message => calls.push(message) };
            window.Helpers = { escapeHtml: value => String(value) };
            window.answers = [];
            api.validateSceneDraft = () => new Promise((resolve, reject) => answers.push({ resolve, reject }));
            const scene = { name: 'Saved', steps: [{ type: 'profile', id: 'a' }, { type: 'profile', id: 'b' }],
                overrides: { b: { 1: { arc: true } } } };
            api.getScene = async () => ({ data: { scene: structuredClone(scene) } });
            window.conflicts = { data: { conflicts: [{ output: 2, setting: 'input',
                profiles: [{ id: 'a', value: 1 }, { id: 'b', value: 2 }] }] } };
        });
        await page.addScriptTag({ path: 'web/js/components/scene-editor.js' });
        const opened = () => page.waitForFunction(() => sceneEditor.modal.classList.contains('open'));
        const draft = () => page.evaluate(() => sceneEditor.sceneData);
        const answer = index => page.evaluate(async i => { answers[i].resolve(conflicts); await new Promise(r => setTimeout(r)); }, index);

        // An answer that arrives while someone types keeps the text, the focus and the caret.
        await page.evaluate(() => { sceneEditor.open('s'); });
        await opened();
        await page.locator('#scene-desc').fill('long text');
        await page.locator('#scene-desc').press('Home');
        await answer(0);
        await expect(page.locator('.conflict-choice')).toHaveCount(2);
        await page.keyboard.type('A ');
        await expect(page.locator('#scene-desc')).toHaveValue('A long text');

        // Ticking and unticking an exclusion leaves the draft as it was.
        await page.locator('.conflict-choice input').first().check();
        expect((await draft()).overrides).toEqual({ a: { 2: { input: true } }, b: { 1: { arc: true } } });
        await page.locator('.conflict-choice input').first().uncheck();
        expect((await draft()).overrides).toEqual({ b: { 1: { arc: true } } });

        // Removing a profile removes its exclusions, and a failed check does not keep the old conflicts.
        await page.locator('.remove-step-btn').nth(1).click();
        expect((await draft()).overrides).toEqual({});
        await page.evaluate(() => answers[1].reject(new Error('offline')));
        await expect(page.locator('.conflict-choice')).toHaveCount(0);

        // A passcode goes when protection is switched off and when the editor closes.
        const passcode = () => page.evaluate(() => document.getElementById('scene-passcode').value);
        await page.locator('#scene-password-protected').check();
        await page.locator('#scene-passcode').fill('2468');
        await page.locator('#scene-password-protected').uncheck();
        expect(await passcode()).toBe('');
        await page.locator('#scene-password-protected').check();
        await page.locator('#scene-passcode').fill('2468');
        await page.evaluate(() => sceneEditor.close());
        expect(await passcode()).toBe('');
        await page.evaluate(async () => { await sceneEditor.validateScene(); await sceneEditor.save(); });

        // Late answers for a closed editor, and for an older question, change nothing.
        await page.evaluate(() => { sceneEditor.open('s'); });
        await opened();
        await page.evaluate(() => sceneEditor.close());
        await answer(2);
        expect(await draft()).toBe(null);
        await page.evaluate(() => { sceneEditor.open('s'); });
        await opened();
        await page.evaluate(() => { sceneEditor.validateScene(); });
        await page.evaluate(async () => { answers[4].resolve({ data: { conflicts: [] } }); await new Promise(r => setTimeout(r)); });
        await answer(3);
        await expect(page.locator('.conflict-choice')).toHaveCount(0);

        // Escape closes the editor, and a scene that cannot be loaded says so and opens nothing.
        await page.keyboard.press('Escape');
        await expect(page.locator('#scene-editor-modal')).not.toHaveClass(/open/);
        expect(await page.evaluate(async () => {
            const load = api.getScene;
            api.getScene = async () => { throw new Error('offline'); };
            await sceneEditor.open('s');
            api.getScene = load;
            return [calls.splice(0), sceneEditor.modal.classList.contains('open')];
        })).toEqual([['Failed to open scene: offline'], false]);

        // Of two scenes opened quickly, the last one stays, whichever loads first.
        await page.evaluate(async () => {
            sceneEditor.close();
            const loads = [];
            api.getScene = id => new Promise(resolve => loads.push(() => resolve({ data: { scene: { name: id, steps: [] } } })));
            const first = sceneEditor.open('first'), second = sceneEditor.open('second');
            loads[1](); await second; loads[0](); await first;
        });
        await expect(page.locator('#scene-editor-name')).toHaveValue('second');
        expect(await page.evaluate(() => calls)).toEqual([]);
    """)


def test_scene_editor_asks_for_the_current_passcode_when_the_hub_needs_it() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.state = { loadPhase8Scenes: () => {} };
            window.toast = { success: message => calls.push(message), error: message => calls.push(message) };
            window.Helpers = { escapeHtml: value => String(value) };
            window.answers = [];
            window.confirmDialog = { promptPasscode: async () => answers.shift() };
            const refuse = code => { throw Object.assign(new Error(code), { status: 403, code }); };
            api.getScene = async () => ({ data: { scene: { name: 'Kids', password_protected: true, steps: [] } } });
            api.updateScene = async (id, data) => {
                calls.push(data.current_passcode ?? null);
                if (!data.current_passcode) refuse('passcode_required');
                if (data.current_passcode !== '2468') refuse('invalid_passcode');
                return { success: true };
            };
        });
        await page.addScriptTag({ path: 'web/js/utils/run-action.js' });
        await page.addScriptTag({ path: 'web/js/components/scene-editor.js' });
        await page.evaluate(() => sceneEditor.open('s'));
        await page.locator('#scene-passcode').fill('1357');
        const save = answer => page.evaluate(async value => {
            calls.length = 0; answers.push(value); await sceneEditor.save(); return calls;
        }, answer);

        // Cancelled or wrong: the draft stays open with the new passcode still typed.
        expect(await save(null)).toEqual([null]);
        expect(await save('0000')).toEqual([null, '0000', 'Failed to save scene: the current passcode is wrong']);
        await expect(page.locator('#scene-editor-modal')).toHaveClass(/open/);
        await expect(page.locator('#scene-passcode')).toHaveValue('1357');

        // Closed while the question is open: the cancelled draft is not sent.
        expect(await page.evaluate(async () => {
            calls.length = 0;
            let answer;
            const ask = confirmDialog.promptPasscode;
            confirmDialog.promptPasscode = () => new Promise(resolve => { answer = resolve; });
            const saving = sceneEditor.save();
            await new Promise(resolve => setTimeout(resolve));
            sceneEditor.close(); answer('2468'); await saving;
            confirmDialog.promptPasscode = ask;
            return calls;
        })).toEqual([null, 'Failed to save scene: it needs the current passcode, but the editor was closed']);
        await page.evaluate(() => sceneEditor.open('s'));
        await page.locator('#scene-passcode').fill('1357');
        expect(await save('2468')).toEqual([null, '2468', 'Scene updated']);
        await expect(page.locator('#scene-editor-modal')).not.toHaveClass(/open/);
    """)


def test_profile_editor_keeps_passcodes_and_late_answers_to_their_own_profile() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.state = { updateProfile: id => calls.push('state ' + id), removeScene: id => calls.push('removed ' + id) };
            window.toast = { success: message => calls.push(message), error: message => calls.push(message) };
            window.Helpers = { escapeHtml: value => String(value) };
            window.confirm = () => true;
            window.waiting = [];
            window.prompts = [];
            window.confirmDialog = { promptPasscode: () => new Promise(resolve => prompts.push(resolve)) };
            const wait = (...sent) => new Promise((resolve, reject) => waiting.push({ sent, resolve, reject }));
            api.updateProfile = wait;
            api.deleteProfile = wait;
        });
        await page.addScriptTag({ path: 'web/js/utils/run-action.js' });
        await page.addScriptTag({ path: 'web/js/components/profile-editor.js' });
        await page.evaluate(() => {
            window.editor = window.profileEditor || new ProfileEditor();
            for (const name of ['loadMacros', 'loadExecutionLog', 'renderRoutingPreview', 'renderMacroList',
                'selectPowerMacros', 'refreshProfilesList']) editor[name] = async () => {};
            editor.validate = () => true;
            editor.getFormValues = () => ({ name: editor.currentProfile?.name, icon: 'x', outputs: {}, macros: [] });
            window.open_ = id => editor.openEdit({ id, name: id, password_protected: true });
            window.settle = () => new Promise(resolve => setTimeout(resolve));
            window.refuse = (i, code) => waiting[i].reject(Object.assign(new Error(code), { status: 403, code }));
        });
        const modal = page.locator('#profile-editor-modal');
        const typed = () => page.evaluate(() => ['#profile-passcode', '#profile-passcode-confirm']
            .map(id => editor.modal.querySelector(id).value).join());
        const type = () => page.evaluate(() => ['#profile-passcode', '#profile-passcode-confirm']
            .forEach(id => { editor.modal.querySelector(id).value = '2468'; }));
        const took = () => page.evaluate(() => calls.splice(0));

        // Typed passcodes go when protection is switched off and when another profile opens without closing.
        await page.evaluate(() => open_('a'));
        await type();
        await page.evaluate(() => { const box = editor.modal.querySelector('#profile-password-protected');
            box.checked = false; box.dispatchEvent(new Event('change')); });
        expect(await typed()).toBe(',');
        await type();
        await page.evaluate(() => editor.openNew());
        expect(await typed()).toBe(',');
        await type();
        await page.evaluate(() => open_('a'));
        expect(await typed()).toBe(',');

        // Cancelled or wrong: the editor stays open with the new passcode still typed.
        await type();
        for (const answer of [null, '0000']) {
            await page.evaluate(async value => {
                waiting.length = prompts.length = 0;
                const saving = editor.save();
                refuse(0, 'passcode_required'); await settle();
                prompts[0](value); await settle();
                if (value) refuse(1, 'invalid_passcode');
                await saving;
            }, answer);
            expect(await took()).toEqual(answer ? ['Failed to save profile: the current passcode is wrong'] : []);
            await expect(modal).toHaveClass(/visible/);
            expect(await typed()).toBe('2468,2468');
        }

        // A save or deletion that ends after another profile was opened belongs to the first one.
        for (const [method, expected] of [['save', ['Profile "a" updated', 'state a']], ['delete', ['Profile "a" deleted', 'removed a']]]) {
            await page.evaluate(async name => {
                waiting.length = 0;
                await open_('a');
                const running = editor[name]();
                await open_('b');
                waiting[0].resolve({ success: true });
                await running;
            }, method);
            expect(await took()).toEqual(expected);
            await expect(modal).toHaveClass(/visible/);
            expect(await page.evaluate(() => editor.currentProfile.id)).toBe('b');
        }

        // Closed while saving: a finished save is reported once, without an error.
        await page.evaluate(async () => {
            waiting.length = 0;
            const saving = editor.save();
            editor.close();
            waiting[0].resolve({ success: true });
            await saving;
        });
        expect(await took()).toEqual(['Profile "b" updated', 'state b']);

        // Closed before the passcode was asked for, or before it was given: nothing more is sent.
        for (const early of [true, false]) {
            const counts = await page.evaluate(async closeFirst => {
                waiting.length = prompts.length = 0;
                await open_('a');
                const saving = editor.save();
                if (closeFirst) editor.close();
                refuse(0, 'passcode_required'); await settle();
                if (!closeFirst) { editor.close(); prompts[0]('2468'); }
                await saving;
                return [waiting.length, prompts.length];
            }, early);
            expect(counts).toEqual([1, early ? 0 : 1]);
            expect(await took()).toEqual(['Failed to save profile: it needs the current passcode, but the editor was closed']);
        }
    """, scripts=())


def test_deleting_something_protected_asks_for_its_passcode() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.answers = [];
            window.confirmDialog = { promptPasscode: async options => { calls.push(options.message); return answers.shift(); } };
            window.remove = async body => {
                calls.push(body ?? null);
                const code = !body ? 'passcode_required' : body.current_passcode !== '2468' && 'invalid_passcode';
                if (code) throw Object.assign(new Error(code), { status: 403, code });
                return { success: true };
            };
        });
        await page.addScriptTag({ path: 'web/js/utils/run-action.js' });
        const remove = answer => page.evaluate(async value => {
            calls.length = 0; answers.push(value);
            const result = await RunAction.deleteWithPasscode('Kids', remove).catch(error => error.message);
            return [...calls, result];
        }, answer);
        const asked = [null, 'Enter the current passcode of "Kids" to delete it:'];
        expect(await remove(null)).toEqual([...asked, null]);
        expect(await remove('0000')).toEqual([...asked, { current_passcode: '0000' }, 'the current passcode is wrong']);
        expect(await remove('2468')).toEqual([...asked, { current_passcode: '2468' }, { success: true }]);
    """, scripts=())


def test_the_general_drawer_forgets_typed_pins_and_a_new_key_when_it_closes() -> None:
    browser_check("""
        await page.evaluate(() => { window.state = { on: () => {}, info: {} }; });
        for (const path of ['constants.js', 'utils/helpers.js', 'components/general-drawer.js']) await page.addScriptTag({ path: `web/js/${path}` });
        const left = await page.evaluate(() => {
            const drawer = window.generalDrawer || new GeneralDrawer();
            const pins = ['#general-admin-current-pin', '#general-admin-pin-input', '#general-control-pin-input']
                .map(id => drawer.container.querySelector(id));
            pins.forEach(input => { input.value = '2468'; });
            const banner = drawer.container.querySelector('#general-api-key-created-banner');
            banner.innerHTML = 'New key: abc';
            drawer.lastCreatedApiKey = { id: '1', key: 'abc' };
            drawer.close();
            return [pins.map(input => input.value).join(), banner.innerHTML, drawer.lastCreatedApiKey];
        });
        expect(left).toEqual([',,', '', null]);

        // A key that arrives after closing is not kept, even if the drawer is open again.
        expect(await page.evaluate(async () => {
            const drawer = window.generalDrawer, results = [];
            window.toast = { success: message => results.push(message), error: message => results.push(message) };
            drawer.loadAuthStatus = async () => {};
            drawer.refreshContent = () => {};
            for (const then of ['stay', 'close', 'reopen', 'closed before']) {
                let answer;
                api.createApiKey = () => new Promise(resolve => { answer = resolve; });
                drawer.open();
                if (then === 'closed before') drawer.close();
                const creating = drawer.handleCreateApiKey();
                if (then !== 'stay') drawer.close();
                if (then === 'reopen') drawer.open();
                answer({ id: '2', key: 'late' });
                await creating;
                results.push(drawer.lastCreatedApiKey);
                drawer.close();
            }
            return results;
        })).toEqual(['API key created', { id: '2', key: 'late' }, expect.stringContaining('Revoke it'), null, expect.stringContaining('Revoke it'), null,
            expect.stringContaining('Revoke it'), null]);
    """, scripts=())


def test_page_shortcuts_wait_while_an_editor_is_open() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.ContextMenu = { closeAll: () => {} };
            window.profileEditor = { openNew: () => calls.push('new profile') };
            document.body.insertAdjacentHTML('beforeend', '<div id="scene-editor-modal"></div><div id="macros" class="settings-modal-overlay"></div>');
        });
        await page.addScriptTag({ path: 'web/js/components/keyboard-shortcuts.js' });
        await page.evaluate(() => {
            KeyboardShortcuts.init();
            KeyboardShortcuts.register('Escape', 'Close', () => calls.push('escape'));
        });
        const press = () => page.evaluate(() => {
            calls.length = 0;
            for (const key of ['n', '?', 'Escape']) document.dispatchEvent(new KeyboardEvent('keydown', { key }));
            const help = KeyboardShortcuts.helpVisible;
            KeyboardShortcuts.hideHelp();
            return [...calls, help];
        });
        const show = (id, name, on) => page.evaluate(([i, n, o]) => document.getElementById(i).classList.toggle(n, o), [id, name, on]);
        expect(await press()).toEqual(['new profile', 'escape', true]);
        for (const [id, name] of [['scene-editor-modal', 'open'], ['macros', 'visible']]) {
            await show(id, name, true);
            expect(await press()).toEqual(['escape', false]);
            await show(id, name, false);
        }
        expect(await press()).toEqual(['new profile', 'escape', true]);
    """, scripts=())


def test_delayed_editor_visibility_retries_only_while_the_opener_still_has_focus() -> None:
    browser_check("""
        await page.addScriptTag({ path: 'web/js/utils/focus-trap.js' });
        await page.evaluate(() => {
            const modal = document.getElementById('mount');
            modal.setAttribute('aria-hidden', 'false');
            modal.style.visibility = 'hidden';
            window.modalFocus = new ModalFocus(modal);
            document.getElementById('launcher').focus();
            modalFocus.enter();
            setTimeout(() => { modal.style.visibility = 'visible'; }, 150);
        });
        await expect(page.locator('#mount')).toBeFocused();
        await page.evaluate(async () => {
            const modal = document.getElementById('mount');
            modalFocus.leave();
            modal.style.visibility = 'hidden';
            modalFocus.enter();
            await new Promise(resolve => setTimeout(resolve, 100));
            window.shell = new EditorShell({ title: 'Wait' }).open();
            modal.style.visibility = 'visible';
            await new Promise(resolve => setTimeout(resolve, 150));
        });
        expect(await page.evaluate(() => shell.dialog.contains(document.activeElement))).toBe(true);
    """, scripts=("editor-shell.js",))


def test_tab_stays_in_an_open_editor_but_not_below_another_dialog() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.Helpers = { escapeHtml: value => value };
            document.body.insertAdjacentHTML('beforeend', '<button id="behind">Behind</button>');
        });
        await page.addStyleTag({ content: '.modal { visibility: hidden; transition: visibility .2s; } .modal.open { visibility: visible; }' });
        for (const path of ['utils/focus-trap.js', 'components/scene-editor.js']) await page.addScriptTag({ path: `web/js/${path}` });
        const focused = () => page.evaluate(() => document.activeElement.id || document.activeElement.className);
        await page.locator('#launcher').focus();
        await page.evaluate(() => window.sceneEditor.open());
        await expect.poll(focused).toBe('scene-editor-modal');
        await page.keyboard.press('Shift+Tab');
        expect(await focused()).toBe('scene-editor-save');
        await page.keyboard.press('Tab');
        expect(await focused()).toBe('btn-icon modal-close');
        await page.keyboard.press('Tab');
        expect(await focused()).toBe('scene-editor-name');

        // A dialog above the editor keeps the focus, whether or not it handles Tab itself.
        await page.evaluate(() => { window.shell = new EditorShell({ title: 'Wait' }).open(); });
        for (let i = 0; i < 6; i++) {
            await page.keyboard.press('Tab');
            expect(await page.evaluate(() => shell.dialog.contains(document.activeElement))).toBe(true);
        }
        await page.evaluate(() => {
            shell.close();
            document.body.insertAdjacentHTML('beforeend', '<div id="confirm"><button id="no">No</button><button id="yes">Yes</button></div>');
            document.getElementById('no').focus();
        });
        await page.keyboard.press('Tab');
        expect(await focused()).toBe('yes');

        await page.locator('#scene-editor-name').focus();
        await page.keyboard.press('Escape');
        expect(await focused()).toBe('launcher');
    """, scripts=("editor-shell.js",))


def test_the_cec_windows_and_a_new_profile_handle_the_focus() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.Helpers = { escapeHtml: value => value };
            window.state = { on: () => {}, inputs: {}, outputs: {}, info: {}, routing: {}, getInputName: () => '', getOutputName: () => '' };
            window.toast = { error: () => {}, success: () => {} };
            api.getMacros = async () => ({ success: true, data: { macros: [] } });
            api.getProfileCecConfig = async () => ({ data: {} });
        });
        await page.addStyleTag({ content: `.settings-modal-overlay { visibility: hidden; transition: visibility .2s; }
            .settings-modal-overlay.visible { visibility: visible; }` });
        for (const path of ['utils/focus-trap.js', 'components/cec-macro-editor.js', 'components/scene-cec-modal.js', 'components/profile-editor.js']) {
            await page.addScriptTag({ path: `web/js/${path}` });
        }
        const focused = () => page.evaluate(() => document.activeElement.id);
        const inside = id => page.evaluate(i => document.getElementById(i).contains(document.activeElement), id);
        await page.evaluate(() => { window.cecMacroEditor ??= new CecMacroEditor(); window.sceneCecModal ??= new SceneCecModal(); });
        for (const [id, open] of [['cec-macro-modal', () => cecMacroEditor.open()], ['scene-cec-modal', () => sceneCecModal.open({ id: 'p', name: 'P' })]]) {
            await page.locator('#launcher').focus();
            await page.evaluate(open);
            await expect.poll(focused).toBe(id);
            await page.keyboard.press('Shift+Tab');
            await page.keyboard.press('Tab');
            expect(await inside(id)).toBe(true);
            if (id === 'scene-cec-modal') {
                const add = page.locator('#scene-cec-modal .add-target-btn').first();
                const listed = () => page.locator('#target-picker').count();
                const onAdd = () => add.evaluate(button => button === document.activeElement);
                await page.evaluate(() => { sceneCecModal.cecConfig.auto_resolved = false; sceneCecModal.updateCategoriesState(); });

                // Escape closes only the list, and Tab from its ends stays in the window.
                await add.press('Enter');
                expect(await inside('target-picker')).toBe(true);
                await page.keyboard.press('Shift+Tab');
                expect(await inside(id)).toBe(true);
                await page.locator('#target-picker .picker-option').last().focus();
                await page.keyboard.press('Tab');
                expect(await inside(id)).toBe(true);
                await page.locator('#target-picker .picker-option').first().focus();
                await page.keyboard.press('Escape');
                expect([await listed(), await onAdd(), await page.evaluate(() => sceneCecModal.isOpen())]).toEqual([0, true, true]);

                // Choosing returns to the button, and closing the window takes an open list with it.
                await add.press('Enter');
                await page.keyboard.press('Enter');
                await expect(page.locator('#scene-cec-modal .target-chip')).toHaveCount(1);
                expect([await listed(), await onAdd()]).toEqual([0, true]);
                await add.press('Enter');
                await page.evaluate(() => sceneCecModal.close());
                expect([await listed(), await focused()]).toEqual([0, 'launcher']);
                continue;
            }
            await page.keyboard.press('Escape');
            expect(await focused()).toBe('launcher');
        }

        // An earlier opening must not end the wait of a later one.
        expect(await page.evaluate(async () => {
            const { focus } = cecMacroEditor;
            cecMacroEditor.open();
            cecMacroEditor.close();
            await new Promise(resolve => setTimeout(resolve, 30));
            cecMacroEditor.open();
            const ended = [];
            let entering = focus.entering;
            Object.defineProperty(focus, 'entering', { configurable: true, get: () => entering, set: value => { entering = value; ended.push(performance.now() - start); } });
            const start = performance.now();
            await new Promise(resolve => setTimeout(resolve, 120));
            Object.defineProperty(focus, 'entering', { value: entering, writable: true, configurable: true, enumerable: true });
            cecMacroEditor.close();
            return ended.length;
        })).toBe(1);

        // Tab before the window has the focus must not move on in the page behind it.
        expect(await page.evaluate(() => {
            cecMacroEditor.open();
            const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
            document.activeElement.dispatchEvent(tab);
            return tab.defaultPrevented;
        })).toBe(true);
        await expect.poll(() => inside('cec-macro-modal')).toBe(true);
        await page.evaluate(() => cecMacroEditor.close());

        // A profile editor closed at once must not take the focus back later.
        const kept = await page.evaluate(async () => {
            const editor = window.profileEditor instanceof ProfileEditor ? window.profileEditor : new ProfileEditor();
            const asked = [], name = editor.modal.querySelector('#profile-name');
            name.focus = () => asked.push('name');
            await editor.openNew();
            editor.close();
            await new Promise(resolve => setTimeout(resolve, 150));
            const closed = asked.length;
            await editor.openNew();
            await new Promise(resolve => setTimeout(resolve, 150));
            return [closed, asked.length];
        });
        expect(kept).toEqual([0, 1]);
    """, scripts=())


def test_escape_closes_an_editor_before_the_cec_tray_below_it() -> None:
    browser_check("""
        // The tray imports a module, which needs a page with an address.
        await page.route('**/*', route => route.fulfill(route.request().url().endsWith('.js')
            ? { contentType: 'text/javascript', body: '' } : { contentType: 'text/html', body: '<body></body>' }));
        await page.goto('http://hub.test/');
        await page.evaluate(() => { window.calls = []; window.CecRemote = { attachEvents: () => {} }; });
        await page.evaluate(() => document.body.insertAdjacentHTML('beforeend', '<div id="editor" class="settings-modal-overlay visible"></div>'));
        await page.addScriptTag({ path: 'web/js/components/cec-tray.js' });
        const collapsed = await page.evaluate(() => {
            const node = () => document.createElement('div');
            const tray = Object.assign(Object.create(CECTray.prototype), {
                container: node(), panel: node(), fab: node(), isExpanded: true, collapse: () => calls.push('collapsed'),
            });
            // Only the document listeners count here: the rest of the tray is not built.
            try { tray.attachEventListeners(); } catch (error) { calls.push(error.message); }
            const press = () => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
            press();
            const above = [...calls];
            document.getElementById('editor').classList.remove('visible');
            press();
            return [above, calls];
        });
        expect(collapsed).toEqual([[], ['collapsed']]);
    """, scripts=())


def test_a_refused_deletion_shows_the_reason_of_the_hub() -> None:
    browser_check("""
        await page.route('**/*', route => route.fulfill({ contentType: 'text/html', body: '' }));
        await page.goto('http://hub.test/');  // the client reads localStorage, which a blank page has not
        for (const path of ['constants.js', 'utils/logger.js', 'api.js']) await page.addScriptTag({ path: `web/js/${path}` });
        const messages = await page.evaluate(async () => {
            const answers = ['{"success": false, "error": "Too many wrong passcodes"}', 'null'];
            window.fetch = async () => new Response(answers.shift(), { status: 429 });
            const client = new MatrixAPI('http://hub.test');
            const remove = () => client.deleteScene('s').catch(error => error.message);
            return [await remove(), await remove()];
        });
        expect(messages).toEqual(['Too many wrong passcodes', 'HTTP 429']);
    """, scripts=())


def test_the_debug_log_masks_secrets() -> None:
    browser_check("""
        await page.addScriptTag({ path: 'web/js/utils/logger.js' });
        const logged = await page.evaluate(() => {
            const lines = [];
            window.debugPanel = { addLog: line => lines.push(line) };
            Object.defineProperty(Logger, 'debug', { value: false });  // this blank page has no localStorage
            const body = { name: 'Kids', passcode: '2468', current_passcode: '1357', pin: '8642', password_protected: true,
                setting_key: 'hdcp', nested: [{ password: 'hunter', token: 'abc', key: 'def' }], input: 3 };
            Logger.api('PUT', '/x', body);
            Logger.api('GET', '/y');
            Logger.apiResponse('/x', body);
            return { lines, untouched: body.passcode };
        });
        const masked = '{"name":"Kids","passcode":"***","current_passcode":"***","pin":"***","password_protected":true,'
            + '"setting_key":"hdcp","nested":[{"password":"***","token":"***","key":"***"}],"input":3}';
        expect(logged.lines).toEqual([`[Matrix API] PUT /x ${masked}`, '[Matrix API] GET /y', `[Matrix API] Response /x: ${masked}`]);
        expect(logged.untouched).toBe('2468');
    """, scripts=())


def test_standalone_macro_editor_validation_picker_create_update_and_delete() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.saved = null;
            api.createMacro = async macro => { saved = structuredClone(macro); calls.push('create'); return { success: true }; };
            api.getMacro = async id => { calls.push(['get', id]); return { success: true, data: saved }; };
            api.updateMacro = async (id, macro) => { calls.push(['update', id, macro.name]); return { success: true }; };
            api.deleteMacro = async id => { calls.push(['delete', id]); return { success: true }; };
            cecMacroEditor.open();
        });
        await expect(page.getByRole('dialog')).toHaveAccessibleName('New CEC Macro');
        await page.getByRole('button', { name: 'Save', exact: true }).click();
        await expect(page.getByRole('alert')).toContainText('macro name');
        await expect(page.getByRole('alert')).toContainText('at least one step');
        await page.getByLabel('Name', { exact: true }).fill('Movie');
        await page.getByRole('button', { name: 'Add Step', exact: true }).click();
        await page.getByRole('combobox').fill('POWER_ON');
        await page.getByRole('combobox').press('Enter');
        await page.getByRole('button', { name: 'Save', exact: true }).click();
        await expect(page.getByRole('alert')).toContainText('select at least one target');
        await page.getByLabel('Step 1 targets').selectOption(['input_2', 'output_1']);
        await page.getByLabel('Step 1 delay in milliseconds').fill('750');
        await page.getByRole('button', { name: 'Save', exact: true }).click();
        await expect(page.getByRole('dialog')).toHaveCount(0);
        expect(await page.evaluate(() => saved.steps)).toEqual([{ command: 'POWER_ON', targets: ['input_2', 'output_1'], delay_ms: 750 }]);
        await page.evaluate(() => cecMacroEditor.open('movie'));
        await expect(page.getByLabel('Name', { exact: true })).toHaveValue('Movie');
        await page.getByLabel('Name', { exact: true }).fill('Movie Updated');
        await page.getByRole('button', { name: 'Save', exact: true }).click();
        await expect(page.getByRole('dialog')).toHaveCount(0);
        await page.evaluate(() => cecMacroEditor.open('movie'));
        await page.getByRole('button', { name: 'Delete', exact: true }).click();
        await expect(page.getByRole('dialog')).toHaveCount(0);
        expect(await page.evaluate(() => calls)).toEqual(['create', ['get', 'movie'], ['update', 'movie', 'Movie Updated'], ['get', 'movie'], ['delete', 'movie']]);
    """)


def test_macro_bridge_settings_legacy_and_load_failure() -> None:
    browser_check("""
        await page.evaluate(async () => {
            window.cecSettings = { showMacroModal: id => calls.push(['settings', id]) };
            await cecMacroEditor.open('existing');
            delete window.cecSettings;
            const bridge = new window.CecMacroEditor({ legacy: { open: id => calls.push(['legacy', id]) } });
            await bridge.open('old');
            api.getMacro = async () => { throw new Error('Macro unavailable'); };
            await cecMacroEditor.open('missing');
        });
        expect(await page.evaluate(() => calls)).toEqual([['settings', 'existing'], ['legacy', 'old']]);
        await expect(page.getByRole('alert')).toHaveText('Macro unavailable');
        await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeDisabled();
        await page.keyboard.press('Escape');
        await expect(page.getByRole('dialog')).toHaveCount(0);
    """)


def test_legacy_macro_global_and_direct_edit_preserve_existing_shell() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.Helpers = { escapeHtml: value => String(value ?? '') };
            window.toast = { error: message => { throw new Error(message); } };
            window.state = {};
            api.getMacros = async () => ({ success: true, data: { macros: [] } });
            api.getMacro = async () => ({ success: true, data: { name: 'Existing', id: 'one', steps: [] } });
        });
        await page.addScriptTag({ path: 'web/js/components/cec-macro-editor.js' });
        const original = await page.locator('#cec-macro-modal').innerHTML();
        await page.addScriptTag({ path: 'web/js/components/editor-shell.js' });
        expect(await page.locator('#cec-macro-modal').innerHTML()).toBe(original);
        await page.evaluate(() => window.cecMacroEditor.open('one'));
        await expect(page.locator('#macro-name')).toHaveValue('Existing');
        await expect(page.locator('#cec-macro-modal')).toHaveClass(/visible/);
        expect(await page.locator('.editor-shell').count()).toBe(0);
        await page.evaluate(() => window.cecMacroEditor.close());
        await page.evaluate(() => cecMacroEditor.open());
        await expect(page.locator('.macro-list-view')).toBeVisible();
    """, scripts=())


def test_remote_buttons_targets_capabilities_rebind_and_api_errors() -> None:
    browser_check("""
        await page.evaluate(() => {
            window.remote = CecRemote.render(document.getElementById('mount'), {
                target: { type: 'input', port: 2 },
                quickTargets: [{ type: 'input', port: 3, name: '<img src=x>' }, { type: 'output', port: 8, name: 'TV' }]
            });
        });
        expect(await page.locator('.cec-quick-targets img').count()).toBe(0);
        for (const cmd of ['up', 'select', 'play', 'volume_up', 'power_on']) {
            await page.locator(`[data-cmd="${cmd}"]`).click();
        }
        expect(await page.evaluate(() => calls)).toEqual(['up', 'select', 'play', 'volume_up', 'power_on'].map(cmd => ['input', 2, cmd]));
        await page.getByRole('button', { name: '<img src=x>', exact: true }).click();
        await page.locator('[data-cmd="down"]').click();
        expect(await page.evaluate(() => calls.at(-1))).toEqual(['input', 3, 'down']);
        await page.getByLabel('CEC target').selectOption('output:8');
        await expect(page.locator('[data-cmd="up"]')).toBeHidden();
        await expect(page.locator('[data-cmd="play"]')).toBeHidden();
        await page.locator('[data-cmd="mute"]').click();
        expect(await page.evaluate(() => calls.at(-1))).toEqual(['output', 8, 'mute']);
        await page.evaluate(() => remote.dispatch('up'));
        await expect(page.getByRole('status')).toContainText('not supported');
        expect(await page.evaluate(() => calls.length)).toBe(7);
        await page.evaluate(() => { api.sendCecCommand = async () => { throw new Error('Network unavailable'); }; });
        await page.locator('[data-cmd="volume_down"]').click();
        await expect(page.getByRole('status')).toHaveText('Network unavailable');
        await page.evaluate(() => {
            const root = document.querySelector('.cec-remote');
            const options = { onCommand: (cmd, action) => calls.push([cmd, action]) };
            CecRemote.attachEvents(root, options);
            window.remote = CecRemote.attachEvents(root, options);
        });
        await page.locator('[data-cmd="power_off"]').click();
        expect(await page.evaluate(() => calls.at(-1))).toEqual(['power_off', 'power']);
        expect(await page.evaluate(() => calls.length)).toBe(8);
        await page.evaluate(() => remote.destroy());
        await page.locator('[data-cmd="power_off"]').click();
        expect(await page.evaluate(() => calls.length)).toBe(8);
    """)


@pytest.mark.parametrize("pointer_type", ["mouse", "touch", "pen"])
def test_remote_trackpad_thresholds_feedback_cancel_and_modes(pointer_type: str) -> None:
    browser_check("""
        await page.evaluate(() => { window.remote = CecRemote.render(document.getElementById('mount')); });
        await page.getByRole('button', { name: 'Trackpad', exact: true }).click();
        await expect(page.locator('.trackpad-surface')).toBeVisible();
        await expect(page.locator('[data-cec-buttons]')).toBeHidden();
        await page.evaluate(pointerType => {
            const surface = document.querySelector('.trackpad-surface');
            surface.setPointerCapture = () => {};
            window.gesture = (dx, dy, cancel = false) => {
                const data = { pointerId: 1, pointerType, isPrimary: true, button: 0, bubbles: true };
                surface.dispatchEvent(new PointerEvent('pointerdown', { ...data, clientX: 100, clientY: 100 }));
                surface.dispatchEvent(new PointerEvent(cancel ? 'pointercancel' : 'pointerup', { ...data, clientX: 100 + dx, clientY: 100 + dy }));
            };
        }, """ + json.dumps(pointer_type) + """);
        for (const [dx, dy, command] of [[0, 0, 'select'], [30, 0, 'right'], [-31, 0, 'left'], [0, -30, 'up'], [0, 40, 'down'], [23, 23, 'down']]) {
            await page.evaluate(([dx, dy]) => gesture(dx, dy), [dx, dy]);
            await expect.poll(() => page.evaluate(() => calls.at(-1))).toEqual(['input', 1, command]);
            await expect(page.locator('.trackpad-feedback')).toHaveClass(new RegExp(`active ${command === 'select' ? 'tap' : command}`));
        }
        await page.evaluate(() => { gesture(29, 0); gesture(0, 40, true); });
        expect(await page.evaluate(() => calls.length)).toBe(6);
        await expect(page.locator('.trackpad-surface')).not.toHaveClass(/touching/);
        await page.locator('.trackpad-surface').focus();
        await page.keyboard.press('ArrowLeft');
        await expect.poll(() => page.evaluate(() => calls.at(-1))).toEqual(['input', 1, 'left']);
        await page.getByRole('button', { name: 'output 1', exact: true }).click();
        await expect(page.locator('.trackpad-surface')).toBeHidden();
        await expect(page.locator('[data-cmd="power_on"]')).toBeVisible();
        await page.getByRole('button', { name: 'input 1', exact: true }).click();
        await page.getByRole('button', { name: 'Buttons', exact: true }).click();
        await expect(page.locator('[data-cmd="up"]')).toBeVisible();
        await expect(page.locator('.trackpad-surface')).toBeHidden();
    """)


def test_new_components_never_call_native_prompt_and_consumers_load_them() -> None:
    for name in ("editor-shell.js", "cec-remote.js"):
        assert "prompt(" not in (COMPONENTS / name).read_text(encoding="utf-8")
    assert "EditorShell.installSceneEditor" in (ROOT / "web/js/app.js").read_text(encoding="utf-8")
    assert "CecRemote.attachEvents" in (COMPONENTS / "cec-tray.js").read_text(encoding="utf-8")
    assert "CecRemote.attachEvents" in (ROOT / "web/kiosk.html").read_text(encoding="utf-8")


def test_javascript_lint() -> None:
    require_ui_dependencies()
    npm = shutil.which("npm")
    assert npm, "npm is required; install UI dependencies with npm ci"
    result = subprocess.run(
        [npm, "run", "lint:js"], cwd=ROOT, capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
