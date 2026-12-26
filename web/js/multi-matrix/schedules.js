/** Buttons, external events and schedules that start a shared scene, and what became of each start. */
MultiMatrix.section('schedules', 'Buttons and schedules', async (view, page) => {
    const { el } = MultiMatrix;
    const {
        UNBLOCK, ask, button, conflict, explain, field, fill, keep, keepFocus, lost, newKey, note, select, stage: makeStage, untilAnswered, why,
    } = multiMatrixWords;
    const stage = makeStage(view, page);
    const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
    const KINDS = {
        button: 'A button', event: 'An event from another system', once: 'One date and time', weekly: 'Chosen weekdays',
    };
    const waits = (trigger) => ['button', 'event'].includes(trigger.when.kind);
    /** Triggers whose press is on its way, so that a second click does not press again. */
    const pressing = new Set();
    /** Per trigger the event ID of a press whose answer is missing. Only with the same one can it be asked about. */
    const unanswered = note('mm-presses');

    // ----------------------------------------------------------- times

    const TIME = { weekday: 'short', year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' };

    /** A moment in the hub's time zone, and in the viewer's own time when that differs. */
    function moment(iso, zone) {
        const own = new Date(iso).toLocaleString(undefined, TIME);
        try {
            const there = new Date(iso).toLocaleString(undefined, { ...TIME, timeZone: zone });
            return there === own ? `${there} (${zone})` : `${there} (${zone}), which is ${own} in your time`;
        } catch {
            return `${own} in your time`; // this browser does not know the hub's time zone
        }
    }

    /** The hub's clock now as "2026-12-24T19:30", to compare with what the user enters. Empty when unknown. */
    function nowAt(zone) {
        try {
            return new Date().toLocaleString('sv-SE', { timeZone: zone }).slice(0, 16).replace(' ', 'T');
        } catch {
            return '';
        }
    }

    function whenText({ when }, zone) {
        if (when.kind === 'once') {
            const day = new Date(`${when.date}T00:00Z`).toLocaleDateString(undefined, { dateStyle: 'full', timeZone: 'UTC' });
            return `Once: ${day} at ${when.time} (${zone})`;
        }
        if (when.kind === 'weekly') {
            const days = when.days.length === 7 ? 'day' : [...when.days].sort().map((day) => DAYS[day]).join(', ');
            return `Every ${days} at ${when.time} (${zone})`;
        }
        return KINDS[when.kind];
    }

    // --------------------------------------------------------- history

    /** How one start ended: `{ good, text }`. Only a run whose every step is confirmed is good. */
    function ending(item) {
        const reason = item.detail || item.outcome ? ` ${why(item.outcome, item.detail)}` : '';
        switch (item.state) {
            case 'claimed': return { good: true, text: 'Running now.' };
            case 'refused': return { good: false, text: `Refused. Nothing was sent.${reason}` };
            case 'missed': return { good: false, text: 'Missed. The hub could not start it in time, for example because it was off. It is not run late.' };
            case 'interrupted': return { good: false, text: 'Broken off before the end, for example because the hub stopped. It is unknown what still happened, so look at the displays.' };
            default: return finished(item.run);
        }
    }

    function finished(run) {
        // The hub hides the runs of others from a client that is limited to some matrices.
        if (!run) return { good: false, text: 'It ran, but you are not allowed to see how it ended.' };
        const count = (state) => run.steps.filter((step) => step.state === state).length;
        const all = run.steps.length;
        if (count('confirmed') === all) return { good: true, text: 'Done. Every step is confirmed.' };
        const parts = [['failed', 'failed'], ['unknown', 'unknown'], ['skipped', 'skipped'], ['cancelled', 'cancelled']]
            .filter(([state]) => count(state)).map(([state, word]) => `${count(state)} ${word}`);
        const reasons = new Set(run.steps.filter((step) => ['failed', 'unknown'].includes(step.state))
            .map((step) => why(step.outcome, step.detail)));
        const look = count('unknown') ? ` Look at the displays. The hub blocks the unknown outputs. ${UNBLOCK}` : '';
        return {
            good: false,
            text: `Not everything worked. Of ${all} steps ${count('confirmed')} confirmed, ${parts.join(', ')}. ${[...reasons].join(' ')}${look}`,
        };
    }

    const endingView = (item) => {
        const { good, text } = ending(item);
        return el('span', { class: good ? null : 'mm-warning' }, text);
    };

    // ------------------------------------------------------------ list

    async function load() {
        const [{ setup }, scenes, triggers] = await Promise.all(
            [multiMatrixApi.setup(), multiMatrixApi.scenes(), multiMatrixApi.triggers()]);
        return { zone: setup.time_zone, scenes, triggers };
    }

    const showList = async (text = '') => {
        await stage.show(list);
        if (text) stage.say(text);
    };

    let refresh = async () => {};

    async function list(body, { signal }) {
        const cards = el('div', { class: 'mm-cards' });
        body.append(
            el('div', { class: 'mm-title' },
                el('h2', { tabindex: '-1' }, 'What starts a scene'),
                button('New button or schedule', () => act(() => openEditor(null)), { kind: 'primary', id: 'mm-new' })),
            cards);
        let drawn = null;
        refresh = async (always = false) => {
            const { zone, scenes, triggers } = await load();
            const histories = await Promise.all(triggers.map(({ trigger }) => multiMatrixApi.history(trigger.trigger_id)));
            if (signal.aborted) return;
            const items = triggers.map((item, index) => ({ ...item, last: histories[index][0], pressed: pressing.has(item.trigger.trigger_id), open: item.trigger.trigger_id in (unanswered.read() ?? {}) }));
            const state = JSON.stringify([zone, scenes, items]);
            if (state === drawn && !always) return; // a screen reader starts again when the page changes, so only when it must
            drawn = state;
            keepFocus(() => fill(cards, items.length
                ? items.map((item) => card(item, scenes, zone))
                : el('p', {}, scenes.length
                    ? 'Nothing starts a scene by itself yet. Add a button or a schedule.'
                    : 'First create a scene under Scenes. Then a button or a schedule can start it.')));
        };
        MultiMatrix.repeat(10, signal, () => refresh());
    }

    function card({ revision, trigger, next_run_at: next, last, pressed, open }, scenes, zone) {
        const id = trigger.trigger_id;
        const pressText = pressed ? 'Running…' : open ? 'Ask again about the last press' : 'Press now';
        const scene = scenes.find((item) => item.scene.scene_id === trigger.scene_id)?.scene.name ?? trigger.scene_id;
        const toggle = el('input', {
            id: `mm-on-${id}`, type: 'checkbox', checked: trigger.enabled,
            onchange: () => {
                if (acting) toggle.checked = trigger.enabled;
                else act(() => switchTo(revision, { ...trigger, enabled: toggle.checked }, zone));
            },
        });
        let coming = next && `Next run: ${moment(next, zone)}`;
        if (!waits(trigger) && !next) coming = trigger.enabled ? 'This time is over. It does not run again.' : 'It does not run while it is switched off.';
        if (waits(trigger) && !trigger.enabled) coming = 'It does nothing while it is switched off.';
        return el('article', { class: 'mm-card', 'data-trigger': id },
            el('h3', {}, trigger.name),
            el('p', {}, `Starts “${scene}”`),
            el('p', { class: 'mm-note' }, whenText(trigger, zone)),
            coming && el('p', { class: 'mm-next' }, coming),
            el('p', { class: 'mm-last' }, 'Last time: ', last
                ? [`${moment(last.due_at ?? last.recorded_at, zone)}. `, endingView(last)] : 'It has not started anything yet.'),
            trigger.when.kind === 'event' && el('p', { class: 'mm-note' }, 'Name for the other system: ', el('code', {}, id)),
            el('div', { class: 'mm-switch' }, toggle, el('label', { for: toggle.id }, 'Switched on')),
            el('div', { class: 'mm-actions' },
                waits(trigger) && trigger.enabled && button(pressText, () => press(trigger),
                    { kind: 'primary', single: true, id: `mm-press-${id}`, name: `${pressText} ${trigger.name}` }),
                button('Edit', () => act(() => openEditor(id)), { id: `mm-edit-${id}`, name: `Edit ${trigger.name}` }),
                button('History', () => stage.show((body, screen) => history(body, screen, trigger, zone)),
                    { id: `mm-history-${id}`, name: `History of ${trigger.name}` }),
                button('Delete', () => act(() => remove(revision, trigger)), { id: `mm-delete-${id}`, name: `Delete ${trigger.name}` })));
    }

    /** One press is one event ID, also when it has to be sent again. The hub answers when the run is over. */
    async function press(trigger) {
        const id = trigger.trigger_id;
        if (pressing.has(id)) return;
        pressing.add(id);
        const before = unanswered.read()?.[id];
        const event = before ?? newKey();
        unanswered.write({ ...unanswered.read(), [id]: event });
        stage.say(before ? `Asking about the last press of “${trigger.name}”.` : `“${trigger.name}” is pressed. Waiting for the end of the run.`);
        const look = () => refresh().catch(() => {}); // the regular look at the list reports a problem
        look();
        let text;
        let answered = true;
        let unsure = Boolean(before); // an earlier try got no answer, and a refusal does not say what became of that one
        try {
            const item = await untilAnswered(() => multiMatrixApi.press(id, event), page.signal,
                () => { unsure = true; stage.say('The hub did not answer. Asking again. The scene will not start twice.'); });
            text = ending(item).text;
        } catch (error) {
            answered = !unsure && !lost(error) && error.status < 500;
            text = answered ? `Nothing was started. ${explain(error)}`
                : `${lost(error) ? 'The hub does not answer.' : `An answer of the hub was lost, and now it says: ${explain(error)}`} It is unknown whether the scene started. Ask again: if it did start, you will see how it ended, and it will not start twice. Otherwise it starts then.`;
        }
        pressing.delete(id);
        // The answer may come late, when the button was already pressed again. That press stays.
        if (answered && unanswered.read()?.[id] === event) {
            const others = { ...unanswered.read() };
            delete others[id];
            unanswered.write(others);
        }
        if (page.signal.aborted) return;
        stage.say(`“${trigger.name}”: ${text}`);
        look();
    }

    async function switchTo(revision, trigger, zone) {
        let text;
        try {
            const { item } = await keep('trigger', trigger, () => multiMatrixApi.saveTrigger(revision, trigger, zone), multiMatrixApi.triggers);
            text = item
                ? `“${trigger.name}” is switched ${trigger.enabled ? 'on' : 'off'}.`
                : `“${trigger.name}” was changed by somebody else meanwhile, so nothing was switched. This is how it is now.`;
        } catch (error) {
            text = `“${trigger.name}”: ${explain(error)} The switch shows what is saved.`;
        }
        await refresh(true); // also when nothing was saved, because the browser has moved the switch already
        stage.say(text);
    }

    async function remove(revision, trigger) {
        const yes = await ask({
            title: `Delete “${trigger.name}”?`, text: 'It will not start the scene any more. The scene itself stays.',
            yes: 'Delete it', no: 'Keep it',
        });
        if (!yes) return;
        try {
            await multiMatrixApi.deleteTrigger(trigger.trigger_id, revision);
        } catch (error) {
            await showList(error.code === 'conflict'
                ? `“${trigger.name}” is not deleted, because somebody changed it meanwhile. Look at it again first.`
                : `“${trigger.name}” may still exist. ${explain(error)} This is the list as it is now.`);
            return;
        }
        await showList(`“${trigger.name}” is deleted.`);
    }

    async function history(body, { signal }, trigger, zone) {
        const area = el('div', {}, 'Loading…');
        body.append(el('h2', { tabindex: '-1' }, `History of “${trigger.name}”`), area,
            el('div', { class: 'mm-actions' }, button('Back to the list', () => showList())));
        MultiMatrix.repeat(10, signal, async () => {
            const items = await multiMatrixApi.history(trigger.trigger_id);
            if (signal.aborted) return;
            fill(area, items.length
                ? el('table', { class: 'mm-history' },
                    el('thead', {}, el('tr', {}, el('th', { scope: 'col' }, 'When'), el('th', { scope: 'col' }, 'What happened'))),
                    el('tbody', {}, items.map((item) => el('tr', { 'data-state': item.state },
                        el('td', {}, moment(item.due_at ?? item.recorded_at, zone)), el('td', {}, endingView(item))))))
                : el('p', {}, 'It has not started anything yet.'));
        });
    }

    // ---------------------------------------------------------- editor

    /** `triggerId` is null for a new one. `theirs` is the version of somebody else that the user took over. */
    async function openEditor(triggerId, theirs = null) {
        const { zone, scenes, triggers } = await load();
        const item = theirs ?? triggers.find(({ trigger }) => trigger.trigger_id === triggerId) ?? null;
        if (triggerId && !item) await showList('It no longer exists. Somebody deleted it.');
        else if (!scenes.length) await showList('First create a scene under Scenes. Then a button or a schedule can start it.');
        else await stage.show((body, screen) => editor(body, screen, { item, zone, scenes }));
    }

    function editor(body, screen, { item, zone: shownZone, scenes }) {
        let zone = shownZone;
        const old = item?.trigger;
        let revision = item?.revision ?? null;
        let triggerId = old?.trigger_id;
        let busy = false;
        const draft = {
            name: old?.name ?? '', scene_id: old?.scene_id ?? '', enabled: old?.enabled ?? true, kind: old?.when.kind ?? 'button',
            date: old?.when.date ?? '', time: old?.when.time ?? '', days: [...(old?.when.days ?? [])].sort(),
        };
        const untouched = JSON.stringify(draft);
        screen.dirty = () => JSON.stringify(draft) !== untouched;

        const input = (id, type, key, more = {}) => {
            const made = el('input', { id, type, class: 'input', value: draft[key], oninput: () => { draft[key] = made.value; }, ...more });
            return made;
        };
        const check = (id, label, checked, onchange, more = {}) => {
            const box = el('input', { id, type: 'checkbox', checked, onchange: () => onchange(box.checked), ...more });
            return el('div', { class: 'mm-switch' }, box, el('label', { for: id }, label));
        };
        const message = el('div', { id: 'mm-message' });
        const time = el('div', {});
        const hint = () => el('p', { class: 'mm-note' },
            `This is the time of the hub: ${zone}. If the hub is off at that time, the run is listed as missed and is not run late.`);

        function drawTime() {
            fill(time,
                draft.kind === 'button' && el('p', { class: 'mm-note' }, 'You press it in this list. A remote or a smart button can press it too.'),
                draft.kind === 'event' && el('p', { class: 'mm-note' }, 'After saving, the list shows the name that the other system needs.'),
                draft.kind === 'once' && field('Date', input('mm-date', 'date', 'date')),
                draft.kind === 'weekly' && el('fieldset', { class: 'mm-choices' }, el('legend', {}, 'Days'),
                    DAYS.map((day, index) => check(`mm-day-${index}`, day, draft.days.includes(index), (on) => {
                        draft.days = DAYS.map((_, one) => one).filter((one) => (one === index ? on : draft.days.includes(one)));
                    }))),
                ['once', 'weekly'].includes(draft.kind) && [field(`Time in ${zone}`, input('mm-time', 'time', 'time')), hint()]);
        }

        /** What is missing, with the control to go to, or null. */
        function missing() {
            if (!draft.name.trim()) return ['Give it a name.', 'mm-name'];
            if (!draft.scene_id) return ['Choose the scene to start.', 'mm-scene'];
            if (draft.kind === 'once' && !draft.date) return ['Choose a date.', 'mm-date'];
            if (draft.kind === 'weekly' && !draft.days.length) return ['Choose at least one day.', 'mm-day-0'];
            if (['once', 'weekly'].includes(draft.kind) && !draft.time) return ['Enter a time.', 'mm-time'];
            if (draft.kind === 'once' && draft.enabled && `${draft.date}T${draft.time}` <= nowAt(zone)) {
                return [`This time is over already in ${zone}. Choose a later one.`, 'mm-date'];
            }
            return null;
        }

        const warn = (text) => fill(message, el('p', { class: 'mm-warning', role: 'alert' }, text));

        async function save() {
            if (busy) return;
            message.replaceChildren();
            const wrong = missing();
            if (wrong) {
                warn(wrong[0]);
                document.getElementById(wrong[1]).focus();
                return;
            }
            const when = {
                button: { kind: 'button' }, event: { kind: 'event' },
                once: { kind: 'once', date: draft.date, time: draft.time },
                weekly: { kind: 'weekly', days: draft.days, time: draft.time },
            }[draft.kind];
            triggerId ??= multiMatrixSceneEditor.newId(draft.name, 'start'); // the same one again if the answer gets lost
            const trigger = { trigger_id: triggerId, name: draft.name.trim(), scene_id: draft.scene_id, enabled: draft.enabled, when };
            const sent = JSON.stringify(draft);
            busy = true;
            let result;
            try {
                result = await keep('trigger', trigger, () => multiMatrixApi.saveTrigger(revision, trigger, zone), multiMatrixApi.triggers);
            } catch (error) {
                const { reason, time_zone: newZone } = error.body?.details ?? {};
                if (reason === 'time_zone') {
                    warn(`This is not saved. The time zone of the hub was changed from ${zone} to ${newZone} meanwhile. Look at the time again, then press Save.`);
                    zone = newZone;
                    drawTime();
                    return;
                }
                warn(lost(error)
                    ? 'The hub did not answer, so it is unknown whether this is saved. Your version is still here. Press Save again.'
                    : `This is not saved. ${explain(error)}`);
                return;
            } finally {
                busy = false;
            }
            if (screen.signal.aborted) return;
            if (result.item) {
                revision = result.item.revision;
                if (sent !== JSON.stringify(draft)) { // typed on while the request was on its way
                    warn('It was saved without your last change. Press Save again.');
                    return;
                }
                screen.dirty = () => false;
                await showList(`“${trigger.name}” is saved.`);
                return;
            }
            const { theirs } = result;
            fill(message, conflict({
                what: 'entry',
                theirs: theirs && [
                    `Name: ${theirs.trigger.name}`,
                    `Starts “${scenes.find((one) => one.scene.scene_id === theirs.trigger.scene_id)?.scene.name ?? theirs.trigger.scene_id}”`,
                    whenText(theirs.trigger, zone), theirs.trigger.enabled ? 'Switched on' : 'Switched off',
                ],
                onMine: () => { revision = theirs?.revision ?? null; document.getElementById('mm-save').focus(); save(); },
                onTheirs: () => { screen.dirty = () => false; act(() => openEditor(triggerId, theirs)); },
            }));
        }

        body.append(
            el('h2', { tabindex: '-1' }, old ? `Edit “${old.name}”` : 'New button or schedule'),
            field('Name', input('mm-name', 'text', 'name', { maxlength: '80', autocomplete: 'off' })),
            field('Scene to start', select('mm-scene', scenes.map(({ scene }) => [scene.scene_id, scene.name]), draft.scene_id, 'Choose…',
                (value) => { draft.scene_id = value; })),
            el('fieldset', { class: 'mm-choices' }, el('legend', {}, 'What starts it'),
                Object.entries(KINDS).map(([kind, label]) => el('div', { class: 'mm-switch' },
                    el('input', {
                        id: `mm-kind-${kind}`, type: 'radio', name: 'mm-kind', value: kind, checked: draft.kind === kind,
                        onchange: () => { draft.kind = kind; drawTime(); },
                    }),
                    el('label', { for: `mm-kind-${kind}` }, label)))),
            time,
            check('mm-enabled', 'Switched on', draft.enabled, (on) => { draft.enabled = on; }),
            message,
            el('div', { class: 'mm-actions' },
                button('Save', save, { kind: 'primary', id: 'mm-save' }), button('Back to the list', () => showList())));
        drawTime();
    }

    /** One action of the list at a time, and its error where the user sees it. */
    let acting = false;
    async function act(work) {
        if (acting) return;
        acting = true;
        try {
            await work();
        } catch (error) {
            if (!page.signal.aborted) MultiMatrix.showProblem(new Error(explain(error)));
        } finally {
            acting = false;
        }
    }

    await showList();
    return stage.mayLeave;
});
