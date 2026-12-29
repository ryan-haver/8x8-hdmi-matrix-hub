/**
 * What is connected to what, and what must never happen.
 *
 * There is one draft for the whole screen and one Save. A button changes the draft and builds the
 * screen again from it (`change`); typing only writes into the draft (`edited`), so it never takes the
 * focus away. setup-model.js knows the document, setup-parts.js builds the screen.
 */
MultiMatrix.section('setup', 'Setup', async (view, page) => {
    const { el } = MultiMatrix;
    const M = SetupModel;
    const newFinder = () => ({
        device_id: null, host: '', port: '443', user: '', password: '', name: '', busy: false, problem: '', found: null,
    });
    const newDevice = () => ({ name: '', kind: 'hdmi-source', inputs: '0', outputs: '1' });
    const newCable = () => ({ from: '', to: '' });

    const state = {
        saved: null, // {revision, setup, logins} as the hub gave it
        start: null, // the draft before the first change of the user
        draft: null,
        logins: new Map(), // typed and not saved yet; never shown again
        theirs: null, // what somebody else saved meanwhile, until the user has chosen
        keys: null, // null until the hub has listed them
        keysProblem: '',
        finder: newFinder(),
        newDevice: newDevice(),
        newCable: newCable(),
        open: new Set(), // the lists of port names that are open
    };
    let saving = null;

    const content = el('div', { class: 'mm-setup-parts' });
    const pending = el('p', { class: 'mm-pending' });
    const message = el('p', { class: 'mm-said', role: 'status' });
    view.classList.add('mm-setup');

    // ----------------------------------------------------- draft and screen

    const dirty = () => !M.same(state.draft, state.start) || state.logins.size > 0;
    /** A form that is filled in but not added. It is easy to take Save for the button of the form. */
    const unfinished = () => {
        if (state.finder.device_id || state.finder.host.trim()) return ['mm-find-title', 'the matrix'];
        if (state.newDevice.name.trim()) return ['mm-new-name', 'the new device'];
        if (state.newCable.from || state.newCable.to) return ['mm-cable-from', 'the new cable'];
        return null;
    };

    function say(text, refused = false) {
        message.textContent = text;
        message.classList.toggle('mm-refusal', refused);
    }

    function edited() {
        for (const part of content.querySelectorAll('[data-label]')) {
            const { label, suffix = '', short } = part.dataset;
            const name = short === undefined ? M.label(state.draft, label)
                : M.deviceOf(state.draft, M.refOf(label).device_id).ports.find((port) => port.port_id === M.refOf(label).port_id).name;
            part.textContent = name + suffix;
        }
        pending.textContent = dirty() ? 'You have unsaved changes.' : 'No unsaved changes.';
    }

    function render(focus) {
        const id = focus ?? document.activeElement?.id;
        content.replaceChildren(...SetupParts.build(desk).filter(Boolean));
        edited();
        if (id) document.getElementById(id)?.focus({ preventScroll: focus === undefined });
    }

    // Capture hardware always records. Keep explicit marks on other devices too.
    function markRecorderInputs() {
        const marked = new Set(state.draft.policy.capture_inputs.map(M.keyOf));
        for (const { device, key } of M.portsOf(state.draft, 'input')) {
            if (device.model_id === 'hdmi-capture' && !marked.has(key)) {
                state.draft.policy.capture_inputs.push(M.refOf(key));
            }
        }
    }

    function change(work, text = '', focus = undefined) {
        work();
        markRecorderInputs();
        // A typed login goes with its matrix. The hub would refuse everything because of it.
        for (const id of state.logins.keys()) if (!M.deviceOf(state.draft, id)?.connection) state.logins.delete(id);
        render(focus);
        say(text);
    }

    /** `cut` makes the smaller setup. Asked now, because a scene may be new since this screen was opened. */
    async function remove(cut, text, focus) {
        try {
            const scenes = await multiMatrixApi.scenes();
            await saving; // it ends with a new draft, and the removal belongs into that one
            if (page.signal.aborted) return;
            const inTheWay = M.scenesInTheWay(scenes, state.draft, cut(state.draft));
            if (inTheWay.length) {
                say(`Not removed. ${inTheWay.join(' ')} Change or delete it under Scenes first.`, true);
                return;
            }
            change(() => {
                state.draft = cut(state.draft);
                // A form that is open for something that is gone would stay behind unseen.
                state.newCable = newCable();
                if (state.finder.device_id && !M.deviceOf(state.draft, state.finder.device_id)) state.finder = newFinder();
            }, text, focus);
        } catch (error) {
            say(`Not removed, because the hub did not say which scenes use it: ${error.message}`, true);
        }
    }

    /** Take what the hub has as the new beginning, and forget the draft. */
    function adopt(answer) {
        state.saved = answer;
        state.draft = structuredClone(answer.setup);
        if (!answer.setup.devices.length) {
            state.draft.time_zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
        }
        state.start = structuredClone(state.draft);
        markRecorderInputs();
        state.logins.clear();
        state.theirs = null;
        Object.assign(state, { finder: newFinder(), newDevice: newDevice(), newCable: newCable() });
    }

    function ask(question, stay, go) {
        return new Promise((resolve) => {
            const close = () => dialog.close();
            const dialog = el('dialog', { class: 'mm-ask', 'aria-labelledby': 'mm-ask', onclose: () => {
                page.signal.removeEventListener('abort', close);
                dialog.remove();
                resolve(dialog.returnValue === 'go');
            } },
                el('form', { method: 'dialog' }, el('p', { id: 'mm-ask' }, question),
                    el('div', { class: 'mm-actions' },
                        el('button', { class: 'btn btn-primary', value: 'stay' }, stay),
                        el('button', { class: 'btn btn-secondary', value: 'go' }, go))));
            document.body.append(dialog);
            page.signal.addEventListener('abort', close, { once: true });
            dialog.showModal();
        });
    }

    // ------------------------------------------------------------- add things

    function startFinding(device) {
        const { host = '', port = 443 } = device.connection ?? {};
        change(() => {
            state.finder = { ...newFinder(), device_id: device.device_id, host, port: String(port) };
        }, '', 'mm-find-host');
    }

    function stopFinding() {
        const id = state.finder.device_id;
        change(() => { state.finder = newFinder(); }, '', id ? `mm-address-${id}` : 'mm-find-host');
    }

    async function find() {
        const asked = state.finder;
        if (asked.busy) return;
        const refuse = (text, focus) => {
            asked.busy = false;
            asked.problem = text;
            render(focus);
            say(text, true);
        };
        const host = asked.host.trim();
        const port = Number(asked.port);
        const { user, password } = asked;
        if (!host) return refuse('Type the address of the matrix first.', 'mm-find-host');
        if (!Number.isInteger(port) || port < 1 || port > 65535) {
            return refuse('The port is a number from 1 to 65535. It is 443 unless you changed it.', 'mm-find-port');
        }
        if (!user !== !password) {
            return refuse('Type both the user and the password, or leave both empty.', user ? 'mm-find-password' : 'mm-find-user');
        }
        Object.assign(asked, { host, busy: true, problem: '' });
        render();
        say(`Asking ${host} which matrix it is. This can take 15 seconds.`);
        let found;
        try {
            found = await multiMatrixApi.identify({ host, port, ...(user && { user, password }) });
        } catch (error) {
            if (page.signal.aborted || state.finder !== asked) return;
            refuse(error.code === 'bad_request'
                ? `The hub cannot use ${host} with port ${port} as the address of a matrix. Type an IP address of your own network or a name, without http://.`
                : `The hub could not look for the matrix: ${error.message}`, 'mm-find-host');
            return;
        }
        if (page.signal.aborted || state.finder !== asked) return;
        // What was typed while the hub was looking does not belong to this answer.
        Object.assign(asked, { host, port: String(port), user, password });
        if (!found.found) {
            const problem = SetupParts.PROBLEMS[found.problem] ?? SetupParts.PROBLEMS.other;
            refuse(problem({ host, port }), found.problem === 'auth' ? 'mm-find-user' : 'mm-find-host');
            return;
        }
        const plain = (address) => address.replace(/[:-]/g, '').toLowerCase();
        const twin = state.draft.devices.find((device) => device.device_id !== asked.device_id && device.connection
            && plain(device.connection.hardware_address) === plain(found.hardware_address));
        const device = M.deviceOf(state.draft, asked.device_id);
        if (twin) {
            refuse(`The matrix at ${host} is already set up as “${twin.name}”.`, 'mm-find-host');
        } else if (!MultiMatrix.models[found.model_id]?.can_connect) {
            refuse(`A device of the model “${found.model_id || 'unknown'}” answered at ${host}. The hub cannot control this model.`, 'mm-find-host');
        } else if (device && device.model_id !== found.model_id) {
            refuse(`A ${found.model_id.toUpperCase()} answered at ${host}, but “${device.name}” is a ${device.model_id.toUpperCase()}. Add it as a new matrix instead.`, 'mm-find-host');
        } else {
            asked.busy = false;
            const old = device?.connection;
            asked.found = { ...found, other: Boolean(old) && plain(old.hardware_address) !== plain(found.hardware_address) };
            render('mm-find-title');
            say(`Found a ${found.model_id.toUpperCase()} at ${host}. Check that it is the right one.`);
        }
    }

    function useFound() {
        const { found, host, port, user, password, name, device_id } = state.finder;
        let device = M.deviceOf(state.draft, device_id);
        if (!device && !name.trim()) {
            state.finder.problem = 'Give the matrix a name first.';
            render('mm-find-name');
            say(state.finder.problem, true);
            return;
        }
        change(() => {
            if (!device) {
                device = {
                    device_id: freeId(name), name: name.trim(), model_id: found.model_id,
                    ports: M.matrixPorts(MultiMatrix.models[found.model_id]),
                };
                state.draft.devices.push(device);
            }
            device.connection = { host, port: Number(port), hardware_address: found.hardware_address };
            // A login belongs to the address it was typed for.
            if (user) state.logins.set(device.device_id, { user, password });
            else state.logins.delete(device.device_id);
            state.finder = newFinder();
        }, `${device_id ? 'Changed the address of' : 'Added'} ${device?.name ?? name.trim()}. Save to use it.`,
        device_id ? `mm-address-${device_id}` : 'mm-find-host');
    }

    const freeId = (name) => M.newId(name, 'device', [
        ...(state.saved.retired_device_ids ?? []),
        ...[state.saved.setup, state.draft].flatMap((setup) => setup.devices.map((device) => device.device_id)),
    ]);

    function addDevice() {
        const { name, kind, inputs, outputs } = state.newDevice;
        const counts = [inputs, outputs].map(Number);
        const refuse = (text, focus) => { say(text, true); document.getElementById(focus).focus(); };
        if (!name.trim()) return refuse('Give the device a name first.', 'mm-new-name');
        if (counts.some((count) => !Number.isInteger(count) || count < 0 || count > 64) || !(counts[0] + counts[1])) {
            return refuse('A device has at least one HDMI input or output, and at most 64 of each.', 'mm-new-inputs');
        }
        const device = {
            device_id: freeId(name), name: name.trim(), model_id: kind, ports: M.newPorts(...counts), connection: null,
        };
        const records = kind === 'hdmi-capture';
        change(() => {
            state.draft.devices.push(device);
            state.newDevice = newDevice();
        }, `Added ${device.name}.${records ? ' Its input is marked as recording under Rules.' : ''} Not saved yet.`, 'mm-new-name');
    }

    function addCable() {
        const { from, to } = state.newCable;
        if (!from || !to) {
            say('Choose an output and an input first.', true);
            document.getElementById(from ? 'mm-cable-to' : 'mm-cable-from').focus();
            return;
        }
        const cable = {
            connection_id: M.newId('cable', 'cable',
                [state.saved.setup, state.draft].flatMap((setup) => setup.connections.map((item) => item.connection_id))),
            from: M.refOf(from), to: M.refOf(to),
        };
        change(() => {
            state.draft.connections.push(cable);
            state.newCable = newCable();
        }, `Added the cable ${M.label(state.draft, from)} → ${M.label(state.draft, to)}. Not saved yet.`, 'mm-cable-from');
    }

    // ------------------------------------------------------------ save and load

    async function save() {
        if (saving) return;
        const open = unfinished();
        if (open) {
            say(`Not saved. You began to add or change ${open[1]}, but did not finish. Finish it, or empty the form.`, true);
            document.getElementById(open[0])?.focus();
            return;
        }
        if (M.same(state.draft, state.saved.setup) && !state.logins.size) {
            say('There is nothing to save.');
            return;
        }
        for (const old of content.querySelectorAll('.mm-field-error')) old.remove();
        for (const old of content.querySelectorAll('[aria-invalid]')) old.removeAttribute('aria-invalid');
        say('Saving …');
        content.inert = true; // nothing may change under a save
        saving = send();
        try {
            const after = await saving;
            content.inert = false;
            if (!page.signal.aborted) after();
        } finally {
            content.inert = false;
            saving = null;
        }
    }

    /** Send the draft. Answers with what to show, once the screen can be used again. */
    async function send() {
        try {
            const answer = await multiMatrixApi.saveSetup(state.saved.revision, state.draft, Object.fromEntries(state.logins));
            return () => {
                adopt(answer);
                render();
                say('Saved. Under Matrices you see whether the hub reaches each one.');
            };
        } catch (error) {
            try {
                return await explain(error);
            } catch (second) {
                return () => say(`Not saved: ${error.message}. The hub did not say more: ${second.message}`, true);
            }
        }
    }

    async function explain(error) {
        if (error.status === 0) {
            return () => say('The hub did not answer, so it is unknown whether your changes are saved. They are still here. Save again.', true);
        }
        if (error.code === 'invalid') return () => showAt(error.body.details.path, error.message);
        if (error.code !== 'conflict') return () => say(`Not saved: ${error.message}`, true);

        // The hub has one code for "changed meanwhile" and "still used". The revision tells them apart.
        const now = await multiMatrixApi.setup();
        if (now.revision !== state.saved.revision) {
            if (M.same(now.setup, state.draft)) {
                // An earlier save whose answer got lost, or somebody did the same. Only the logins are uncertain.
                state.saved = now;
                if (state.logins.size) return send();
                return () => { adopt(now); render(); say('Saved.'); };
            }
            return () => {
                state.theirs = now;
                render('mm-conflict');
                say('Not saved, because somebody else saved the setup meanwhile. Your changes are still here. Choose at the top which version counts.', true);
            };
        }
        const inTheWay = M.scenesInTheWay(await multiMatrixApi.scenes(), state.saved.setup, state.draft);
        if (inTheWay.length) {
            return () => say(`Not saved. ${inTheWay.join(' ')} You removed that. Change or delete the scene under Scenes first, then save again.`, true);
        }
        return () => say(`Not saved: ${error.message}`, true);
    }

    /** Show a refusal at the field it is about, or at the nearest part around it. */
    function showAt(path, text) {
        const detail = text.replace(`${path}: `, '');
        let place = path;
        let target = null;
        while (place && !target) {
            target = content.querySelector(`[data-path="${CSS.escape(place)}"]`);
            place = place.replace(/(\.[^.[]*|\[\d+\]|^[^.[]*)$/, '');
        }
        const what = target?.dataset.what;
        const words = what ? `${what} ${detail}.` : `The hub says: ${detail}.`;
        say(`Not saved. ${words} Correct it and save again.`, true);
        if (!target) return;
        for (let around = target; around; around = around.parentElement) if (around.tagName === 'DETAILS') around.open = true;
        const note = el('p', { id: 'mm-field-error', class: 'mm-field-error' }, words);
        if (what) {
            target.after(note);
            target.setAttribute('aria-invalid', 'true');
            target.setAttribute('aria-describedby', `mm-field-error ${target.getAttribute('aria-describedby') ?? ''}`.trim());
            target.focus();
        } else {
            const heading = target.querySelector('h2, h3, legend');
            if (heading) heading.after(note); else target.append(note);
            heading?.focus();
        }
    }

    const listKeys = () => window.api._request('GET', '/api/auth/api-keys', {
        message: (response, failure) => failure?.error || `HTTP ${response.status}`,
    });

    async function loadKeys() {
        try {
            state.keys = await runWithAuth(listKeys);
            state.keysProblem = '';
        } catch (error) {
            state.keysProblem = `The keys are not shown, because the hub did not list them: ${error.message}`;
        }
        if (!page.signal.aborted) render(state.keys ? 'mm-part-keys' : 'mm-keys-load');
    }

    async function discard() {
        if (saving) return;
        if ((dirty() || unfinished()) && !(await ask('Drop all changes you have not saved?', 'Keep them', 'Drop them'))) return;
        try {
            const now = await multiMatrixApi.setup();
            if (page.signal.aborted) return;
            adopt(now);
            render();
            say('This is the setup as the hub has it.');
        } catch (error) {
            say(`Your changes are still here, because the hub did not send the saved setup: ${error.message}`, true);
        }
    }

    const desk = {
        state, change, edited, say, remove, find, startFinding, stopFinding, useFound, addDevice, addCable, loadKeys,
        useTheirs: () => change(() => adopt(state.theirs), 'Your changes are dropped. This is the version of the others.', 'mm-part-matrices'),
        useMine: () => {
            state.saved = state.theirs; // from here on the draft is a change of their version
            state.theirs = null;
            render('mm-part-matrices');
            return save();
        },
    };

    // -------------------------------------------------------------------- start

    adopt(await multiMatrixApi.setup());
    try {
        // Without a prompt: nobody has to type a PIN only to look at the cables.
        state.keys = await listKeys();
    } catch (error) {
        state.keysProblem = isAuthPinError(error) ? 'The list of the keys needs the admin PIN.'
            : `The hub did not list the keys: ${error.message}`;
    }
    if (page.signal.aborted) return undefined;

    view.append(content, el('div', { class: 'mm-save', role: 'group', 'aria-label': 'Save the setup' },
        el('div', { class: 'mm-save-text' }, pending, message),
        el('div', { class: 'mm-actions' },
            el('button', { type: 'button', class: 'btn btn-secondary', onclick: discard }, 'Drop changes'),
            el('button', { id: 'mm-save', type: 'button', class: 'btn btn-primary', onclick: save }, 'Save'))));
    render();
    window.addEventListener('beforeunload', (event) => { if (dirty() || unfinished()) event.preventDefault(); },
        { signal: page.signal });
    return async () => {
        await saving;
        return !(dirty() || unfinished()) || ask('You have unsaved changes. Leave and lose them?', 'Stay here', 'Leave');
    };
});
