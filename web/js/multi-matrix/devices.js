/** Every matrix with its connection, what each output shows, and outputs that are blocked. */
MultiMatrix.section('devices', 'Matrices', async (view, page) => {
    const { el } = MultiMatrix;
    const STATES = {
        ready: 'Connected', connecting: 'Connecting', offline: 'Not reachable', not_connected: 'No address saved',
    };
    const { setup } = await multiMatrixApi.setup();
    const devices = new Map(setup.devices.map((device) => [device.device_id, device]));
    const portName = (device, portId) => device.ports.find((port) => port.port_id === portId)?.name ?? portId;

    async function release(device, fence) {
        const reason = window.prompt(
            `The last command to ${portName(device, fence.port_id)} may still arrive and change the picture later. ` +
                `Looking at the picture is not enough. Switch ${device.name} off and on, and wait until it is ` +
                'connected again. Then write here what you did:',
        );
        if (!reason?.trim()) return;
        await multiMatrixApi.release(device.device_id, fence, reason.trim());
        await refresh();
    }

    function card(state) {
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
                                el('button', {
                                    type: 'button', class: 'btn btn-sm btn-secondary',
                                    onclick: () => release(device, fence).catch(MultiMatrix.showProblem),
                                }, 'Allow again'))));
                }))));
    }

    async function refresh() {
        const states = await multiMatrixApi.devices();
        if (page.signal.aborted) return;
        view.replaceChildren(states.length
            ? el('div', { class: 'mm-cards' }, states.map(card))
            : el('p', {}, 'No matrix is set up yet. Add one under ', el('a', { href: '#setup' }, 'Setup'), '.'));
    }

    MultiMatrix.repeat(5, page.signal, refresh);
});
