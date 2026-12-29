/** Every matrix with its connection, what each output shows, and outputs that are blocked. */
MultiMatrix.section('devices', 'Matrices', async (view, page) => {
    const { el } = MultiMatrix;
    const STATES = {
        ready: 'Connected', connecting: 'Connecting', offline: 'Not reachable', not_connected: 'No address saved',
    };
    let latest = 0;
    view.append(el('p', { role: 'status' }, 'Reading matrices…'));
    const portName = (device, portId) => device.ports.find((port) => port.port_id === portId)?.name ?? portId;

    async function release(device, fence) {
        const reason = window.prompt(
            `The last command to ${portName(device, fence.port_id)} may still arrive and change the picture later. ` +
                `Looking at the picture is not enough. Switch ${device.name} off and on, and wait until it is ` +
                'connected again. Then write here what you did:',
        );
        if (!reason?.trim()) return;
        await multiMatrixApi.release(device.device_id, fence, reason.trim());
        if (!page.signal.aborted) await refresh();
    }

    function card(state, devices) {
        const device = devices.get(state.device_id);
        if (!device) return null;
        const outputs = device.ports.filter((port) => port.direction === 'output');
        const fences = new Map(state.fences.map((fence) => [fence.port_id, fence]));
        return el('article', { class: 'mm-card', 'data-device': state.device_id, 'data-state': state.state },
            el('h2', {}, device.name),
            el('p', { class: 'mm-state' }, STATES[state.state] ?? state.state),
            state.observed_at && el('p', { class: 'mm-note' },
                `Last read at ${new Date(state.observed_at).toLocaleTimeString()}`),
            el('table', {},
                el('thead', {}, el('tr', {}, el('th', { scope: 'col' }, 'Output'), el('th', { scope: 'col' }, 'Shows'))),
                el('tbody', {}, outputs.map((port) => {
                    const fence = fences.get(port.port_id);
                    const shown = state.routes[port.port_id];
                    return el('tr', { 'data-port': port.port_id },
                        el('th', { scope: 'row' }, port.name),
                        el('td', {}, shown ? portName(device, shown) : 'Unknown',
                            fence && el('p', { class: 'mm-warning' },
                                'Blocked, because the result of the last command is unknown. ',
                                fence.recovery_required
                                    ? 'Check journal storage and restart the hub to recover this run.'
                                    : el('button', {
                                    type: 'button', class: 'btn btn-sm btn-secondary',
                                    'data-block': JSON.stringify([device.device_id, fence.port_id, fence.run_id, fence.step_id]),
                                    onclick: () => release(device, fence).catch((error) => {
                                        if (!page.signal.aborted) MultiMatrix.showProblem(error);
                                    }),
                                }, 'Allow again'))));
                }))));
    }

    async function refresh() {
        // A release may refresh while a slow poll is in flight. Discard the older reply.
        const request = ++latest;
        try {
            const [{ setup }, states] = await Promise.all([multiMatrixApi.setup(), multiMatrixApi.devices()]);
            if (page.signal.aborted || request !== latest) return;
            const devices = new Map(setup.devices.map((device) => [device.device_id, device]));
            if (states.some((state) => !devices.has(state.device_id))) {
                throw new Error('The setup changed during the update.');
            }
            const focused = document.activeElement?.dataset.block;
            const onSetup = view.querySelector('a[href="#setup"]:focus');
            view.replaceChildren(states.length
                ? el('div', { class: 'mm-cards' }, states.map((state) => card(state, devices)))
                : el('p', {}, 'No matrix is set up yet. Add one under ', el('a', { href: '#setup' }, 'Setup'), '.'));
            if (focused) {
                const same = [...view.querySelectorAll('button[data-block]')].find((button) => button.dataset.block === focused);
                same?.focus({ preventScroll: true });
            } else if (onSetup) {
                view.querySelector('a[href="#setup"]')?.focus({ preventScroll: true });
            }
        } catch (error) {
            if (page.signal.aborted || request !== latest) return;
            view.replaceChildren(el('p', { role: 'status' }, 'Matrix status is unavailable. Retrying in five seconds…'));
            throw error;
        }
    }

    MultiMatrix.repeat(5, page.signal, refresh);
});
