/** Administrator controls for desktop clients. No invitations are sent on page load. */
MultiMatrix.section('computers', 'Computers', (view, { signal }) => {
    const { el, showProblem } = MultiMatrix;
    const { ask, button, field, newKey, select } = multiMatrixWords;
    const { keyOf, refOf, deviceOf } = SetupModel;
    view.className = 'mm-computers';
    view.append(el('h2', {}, 'Computers'));
    const requirements = el('p', { class: 'mm-note' },
        'Set both the Admin and Control PINs on the hub. Use trusted HTTPS or open the hub on its own computer over loopback.');
    const local = ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);
    if (!window.isSecureContext || (location.protocol !== 'https:' && !local)) {
        view.append(requirements);
        return;
    }

    const message = el('p', { role: 'status', class: 'mm-status', tabindex: '-1' });
    const invitation = el('div', { class: 'mm-pair-code', tabindex: '-1', hidden: true });
    const details = el('div');
    const refresh = button('Refresh status', () => run(), { single: true });
    const timestamp = el('span', { class: 'mm-note' });
    view.append(requirements, el('div', { class: 'mm-actions' }, refresh, timestamp), message, invitation, details);
    let session = null;
    let catalog = null;
    let pendingClient = null;
    let expiryTimer;
    let busy = false;

    async function admin(body) {
        const reply = await window.api._request('POST', '/api/multi-matrix/computers/admin', {
            body, message: (response, error) => error?.error || `HTTP ${response.status}`,
        });
        return reply.data;
    }

    function hideCode() {
        clearTimeout(expiryTimer);
        pendingClient = null;
        invitation.replaceChildren();
        invitation.hidden = true;
    }
    signal.addEventListener('abort', hideCode, { once: true });
    window.addEventListener('pagehide', hideCode, { signal });

    function showCode({ code, client_id, expires_in }, name, controlOnly) {
        hideCode();
        pendingClient = client_id;
        const until = new Date(Date.now() + expires_in * 1000);
        invitation.replaceChildren(
            el('h3', {}, `Pair ${name}`),
            el('p', {}, controlOnly
                ? 'Verify the installation ID and choose control only on the computer. Enter this code there once. Keep it private.'
                : 'Verify the installation ID and cable on the computer. Enter this code there once. Keep it private.'),
            el('code', {}, code),
            el('p', {}, `Expires at ${until.toLocaleTimeString()}. Refresh status after pairing.`),
            button('Hide code', () => { hideCode(); refresh.focus(); }));
        invitation.hidden = false;
        expiryTimer = setTimeout(hideCode, expires_in * 1000);
    }

    // Use the saved topology for labels. The hub rechecks each grant and decides who must send.
    function choices({ setup, revision }, items) {
        const wiring = multiMatrixWiring(setup, MultiMatrix.models, items);
        const sources = new Map();
        for (const source of wiring.sources) {
            const device = deviceOf(setup, source.device_id);
            if (device.model_id !== 'hdmi-source' || device.ports.some((p) => p.direction === 'input')) continue;
            const cables = wiring.cablesFrom(source);
            if (!cables.length || !cables.every(({ to }) => wiring.isMatrix(to.device_id))) continue;
            const label = `${wiring.deviceName(source.device_id)}, ${wiring.portLabel(source)}`;
            sources.set(keyOf(source), `${label} → ${cables.map(({ to }) => wiring.portName(to)).join(', ')}`);
        }
        const scenes = items.map(({ scene }) => scene).filter(({ steps }) =>
            steps.some((step) => step.kind === 'show_source') &&
            steps.every((step) => ['show_source', 'wait'].includes(step.kind)));
        const path = ({ source, destination }) => {
            const records = deviceOf(setup, destination.device_id)?.model_id === 'hdmi-capture' ||
                setup.policy.capture_inputs.some((port) => keyOf(port) === keyOf(destination));
            return `${wiring.portName(source)} → ${wiring.portName(destination)}${records ? ' (recording input)' : ''}`;
        };
        const revisions = new Map(items.map((item) => [item.scene.scene_id, item.revision]));
        return { sources, scenes, path, sceneName: wiring.sceneName, revision, revisions };
    }

    function connection(pc) {
        if (!pc.source) return 'Control only · No HDMI output';
        return catalog?.sources.get(keyOf(pc.source)) ?? keyOf(pc.source);
    }

    function editAccess(available, computer, controlOnly = false) {
        const reviewed = catalog;
        const name = el('input', { id: 'mm-pc-name', class: 'input', required: true, autocomplete: 'off' });
        const path = el('span', { class: 'mm-note' });
        const cable = select('mm-pc-source', available, '', 'Choose a cable', (value) => {
            path.textContent = catalog.sources.get(value) ?? '';
        });
        cable.required = true;
        const granted = computer?.scene_ids ?? [];
        const boxes = catalog.scenes.map((scene) => el('input', {
            type: 'checkbox', value: scene.scene_id, checked: granted.includes(scene.scene_id),
        }));
        const unavailable = granted.filter((id) => !catalog.scenes.some((scene) => scene.scene_id === id));
        const dialog = el('dialog', { class: 'mm-dialog', 'aria-labelledby': 'mm-access-title',
            onclose: () => dialog.remove() });
        const save = (event) => {
            event.preventDefault();
            if (!computer && !name.value.trim()) {
                name.setCustomValidity('Enter a computer name.');
                name.reportValidity();
                return;
            }
            const scene_ids = boxes.filter((box) => box.checked).map((box) => box.value);
            const permissions = { scene_ids, setup_revision: reviewed.revision,
                scene_revisions: Object.fromEntries(scene_ids.map((id) => [id, reviewed.revisions.get(id)])) };
            dialog.close();
            if (computer) {
                run({ action: 'grant', client_id: computer.client_id, ...permissions }, 'Scene access updated.');
            } else {
                const enrollment = controlOnly ? { control_only: true } : { source: refOf(cable.value) };
                run({ action: 'issue', name: name.value.trim(), ...enrollment, ...permissions },
                    'Pairing code issued.');
            }
        };
        name.addEventListener('input', () => name.setCustomValidity(''));
        dialog.append(el('h2', { id: 'mm-access-title' }, computer ? `Scene access for ${computer.name}` : 'Pair a computer'),
            el('form', { onsubmit: save },
                !computer && field('Computer name', name),
                !computer && !controlOnly && field('HDMI output and matrix input', cable, path),
                controlOnly && el('p', {}, 'Control only. This computer can request shared scenes. It cannot send HDMI.'),
                computer && el('p', {}, connection(computer)),
                el('fieldset', { class: 'mm-choices' },
                    el('legend', {}, 'Shared scenes'),
                    el('p', { class: 'mm-note' }, 'Only scenes that show sources, with optional waits, are eligible. Clear all to remove scene access.'),
                    catalog.scenes.map((scene, index) => el('label', { class: 'mm-switch' }, boxes[index],
                        el('span', {}, scene.name, el('small', {}, scene.scene_id)))),
                    unavailable.length > 0 && el('p', { class: 'mm-warning' },
                        `Saving also removes unavailable scenes: ${unavailable.join(', ')}.`)),
                el('div', { class: 'mm-actions' },
                    button('Cancel', () => dialog.close()),
                    el('button', { type: 'submit', class: 'btn btn-primary' }, computer ? 'Save access' : 'Create code'))));
        view.append(dialog);
        dialog.showModal();
    }

    async function revoke(pc) {
        if (await ask({ title: `Revoke access for ${pc.name}?`,
            text: 'This removes the pairing and all scene access. To reconnect, create a new code.',
            no: 'Keep access', yes: 'Revoke access' })) {
            run({ action: 'revoke', client_id: pc.client_id }, 'Access revoked.');
        }
    }

    function card(pc) {
        const state = !pc.paired ? 'Waiting for pairing' : pc.stale ? 'Status out of date' : pc.online ? 'Online' : 'Offline';
        return el('article', { class: 'mm-card', 'data-client': pc.client_id },
            el('h3', {}, pc.name),
            el('strong', { class: pc.stale || !pc.online ? 'mm-warning' : '' }, state),
            el('p', {}, connection(pc)),
            pc.source && pc.capabilities_version && el('p', { class: 'mm-note' },
                !pc.capabilities ? 'Waiting for a current capability report.'
                    : !pc.capabilities.available ? 'The desktop session is unavailable.'
                        : !pc.capabilities.output_verified ? 'HDMI output control is unverified.'
                            : pc.modes.length ? `Available modes: ${pc.modes.join(', ')}` : 'No sending modes available.',
                pc.capabilities?.permissions.length ? ` Permissions needed: ${pc.capabilities.permissions.join(', ')}.` : ''),
            el('p', { class: 'mm-note' }, pc.scene_ids.length
                ? pc.scene_ids.map((id) => catalog?.sceneName(id) ?? id).join(', ') : 'No shared scenes'),
            el('div', { class: 'mm-actions' },
                catalog && button('Edit access', () => editAccess([], pc), { name: `Edit access for ${pc.name}` }),
                button('Revoke', () => revoke(pc), { name: `Revoke access for ${pc.name}` })));
    }

    function requestForm(computers) {
        const shared = catalog.scenes.filter((scene) => computers.some((pc) => pc.paired && pc.scene_ids.includes(scene.scene_id)));
        if (!shared.length) return el('p', {}, 'Share a scene with a paired computer to request it here.');
        const plan = el('div');
        const request = button('Request scene', () => run({
            action: 'request', scene_id: picker.value, request_id: newKey(),
            setup_revision: catalog.revision, revision: catalog.revisions.get(picker.value),
        }, 'Scene requested. Refresh status to check the responses.'), { kind: 'primary', single: true, disabled: true });
        const picker = select('mm-pc-scene', shared.map((scene) => [scene.scene_id, `${scene.name} (${scene.scene_id})`]),
            '', 'Choose a scene', (id) => {
                const scene = shared.find((item) => item.scene_id === id);
                request.disabled = !scene;
                plan.replaceChildren();
                if (!scene) return;
                const pictures = scene.steps.filter((step) => step.kind === 'show_source');
                plan.append(el('ul', {}, pictures.map((step) => {
                    const pc = computers.find((item) => item.source && keyOf(item.source) === keyOf(step.source));
                    if (!pc?.paired || pc.stale || !pc.scene_ids.includes(id) || pc.modes?.length === 0) {
                        request.disabled = true;
                    }
                    return el('li', {}, catalog.path(step), pc && el('span', { class: 'mm-badge' }, pc.name));
                })),
                    request.disabled
                        ? el('p', { class: 'mm-warning' }, 'Check each sender’s pairing, scene access and available modes.')
                        : el('p', { class: 'mm-note' },
                            'The hub invites each computer mapped to a source. A computer with prior approval may start automatically.'));
            });
        return el('div', {}, field('Shared scene', picker), plan, request);
    }

    async function clearSession(session_id) {
        if (await ask({
            title: 'Have you physically disconnected every source?',
            text: 'Check every participating HDMI cable in person. Clearing this session releases the block on new requests. It cannot turn off a display.',
            no: 'Keep blocked', yes: 'Yes, all disconnected',
        })) run({ action: 'clear', session_id, verified_off: true }, 'Session cleared after physical verification.');
    }

    function sessionCard(current, outdated = false) {
        const { session_id, scene_id, state, participants } = current;
        const blocked = ['uncertain', 'stopping'].includes(state);
        return el('article', { class: 'mm-card', 'data-session': outdated ? 'unknown' : state },
            el('h3', {}, catalog?.sceneName(scene_id) ?? scene_id),
            el('strong', { class: blocked ? 'mm-warning' : '' }, `Last reported state: ${state}`),
            current.reason && el('p', { class: 'mm-warning' }, current.reason),
            el('ul', {}, participants.map((pc) => el('li', {},
                `${pc.name}${pc.source ? ' (' + keyOf(pc.source) + ')' : ''} — ${pc.status}`))),
            blocked && el('p', { class: 'mm-warning' }, 'Output may still be active. Stop sharing on every computer and check each connection.'),
            el('div', { class: 'mm-actions' },
                button('Stop session', () => run({ action: 'stop', session_id }, 'Stop requested. Check each computer.'),
                    { kind: 'primary', single: true }),
                blocked && !outdated && button('Clear after physical check', () => clearSession(session_id))));
    }

    function draw({ installation_id, computers, capabilities_version }) {
        const used = new Set(computers.filter((pc) => pc.source).map((pc) => keyOf(pc.source)));
        const available = catalog ? [...catalog.sources].filter(([key]) => !used.has(key)) : [];
        details.replaceChildren(
            el('p', { class: 'mm-note' }, `Installation ID: ${installation_id}`),
            el('div', { class: 'mm-pc-session' },
                el('h3', {}, 'Scene session'),
                session ? sessionCard(session) : catalog ? requestForm(computers) : el('p', {}, 'No session reported.')),
            el('div', { class: 'mm-title' }, el('h3', {}, 'Registered computers'),
                catalog && capabilities_version === 1 && button('Pair for control only', () => editAccess([], null, true)),
                available.length > 0 && button('Pair a computer', () => editAccess(available), { kind: 'primary' })),
            catalog && !available.length && el('p', {}, 'To pair another sender, connect an unused HDMI source to a matrix in ',
                el('a', { href: '#setup' }, 'Setup'), '.'),
            computers.length ? el('div', { class: 'mm-cards' }, computers.map(card)) : el('p', {}, 'No computers registered.'));
    }

    // Refresh only on entry, on demand, or after a change. Never repeat an unanswered mutation.
    async function run(body = null, success = '') {
        if (busy || signal.aborted) return;
        busy = true;
        showProblem(null);
        refresh.disabled = true;
        details.inert = true;
        message.textContent = body ? 'Waiting for the hub…' : 'Reading status…';
        try {
            if (body) {
                const result = await admin(body);
                if (signal.aborted) return;
                if (body.action === 'issue') showCode(result, body.name, body.control_only);
                if (body.action === 'request') session = result;
            }
            const latest = await admin({ action: 'list' });
            if (signal.aborted) return;
            session = latest.session;
            timestamp.textContent = `Last checked at ${new Date().toLocaleTimeString()}. Refresh for changes.`;
            if (!latest.computers.some((pc) => pc.client_id === pendingClient && !pc.paired)) hideCode();
            try {
                const [setup, items] = await Promise.all([multiMatrixApi.setup(), multiMatrixApi.scenes()]);
                catalog = choices(setup, items);
            } catch {
                catalog = null;
                if (!signal.aborted) showProblem('Setup or scenes unavailable. Refresh to edit access.');
            }
            if (signal.aborted) return;
            draw(latest);
            message.textContent = success || 'Status updated.';
        } catch (error) {
            if (signal.aborted) return;
            hideCode();
            timestamp.textContent = '';
            message.textContent = 'Current status unknown. Refresh before making further changes.';
            details.replaceChildren();
            if (session) details.append(sessionCard(session, true));
            showProblem(error.status === 0 ? 'The hub did not answer. Check each computer before retrying.' : error);
        } finally {
            busy = false;
            refresh.disabled = false;
            details.inert = false;
            if (body && !signal.aborted) (invitation.hidden ? message : invitation).focus();
        }
    }
    run();
});
