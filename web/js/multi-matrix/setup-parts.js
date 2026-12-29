/**
 * The parts of the setup screen, each built from the draft. `desk` is what setup.js gives them:
 * `state` with the draft, and what a button may do (`change`, `remove`, `find`, `say` and so on).
 */
const SetupParts = (() => {
    const { el } = MultiMatrix;
    const M = SetupModel;
    const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;
    const isMatrix = (device) => device.model_id in MultiMatrix.models;

    // ------------------------------------------------------------- small things

    const button = (text, onclick, attributes = {}) =>
        el('button', { type: 'button', class: 'btn btn-sm btn-secondary', onclick, ...attributes }, text);

    /** A name that follows while the user types a new one: setup.js writes it into every `data-label`. */
    const named = (desk, key) => el('span', { 'data-label': key }, M.label(desk.state.draft, key));
    const namedCable = (desk, cable) => [named(desk, M.keyOf(cable.from)), ' → ', named(desk, M.keyOf(cable.to))];
    const only = (...text) => el('span', { class: 'sr-only' }, ...text);

    /** The value goes in as a property and never as an attribute, so a password is not part of the page. */
    function input(desk, id, target, key, attributes = {}) {
        const made = el('input', {
            id, type: 'text', class: 'input', autocomplete: 'off',
            oninput: () => { target[key] = made.value; desk.edited(); },
            ...attributes,
        });
        made.value = target[key];
        return made;
    }

    function choice(desk, id, target, key, options, attributes = {}) {
        const made = el('select', {
            id, class: 'select', onchange: () => { target[key] = made.value; desk.edited(); }, ...attributes,
        }, options);
        made.value = target[key];
        return made;
    }

    const field = (text, control, note) => {
        const noteId = `${control.id}-note`;
        if (note) control.setAttribute('aria-describedby', noteId);
        return el('div', { class: 'mm-field' }, el('label', { for: control.id }, text), control,
            note && el('p', { id: noteId, class: 'mm-note' }, note));
    };

    const tick = (id, checked, onchange, ...text) =>
        el('label', { class: 'mm-tick' }, el('input', { id, type: 'checkbox', checked, onchange }), el('span', {}, ...text));

    const part = (id, title, path, ...children) =>
        el('section', { class: 'mm-part', 'aria-labelledby': id, 'data-path': path },
            el('h2', { id, tabindex: '-1' }, title), ...children);

    const form = (attributes, submit, ...children) => el('form', {
        class: 'mm-form', novalidate: '', onsubmit: (event) => { event.preventDefault(); submit(); }, ...attributes,
    }, ...children);

    // ---------------------------------------------------------------- matrices

    const PROBLEMS = {
        auth: ({ host }) => `Something at ${host} answered but did not accept the login. Check the user and the password and try again.`,
        timeout: ({ host }) => `No answer from ${host}. Check that the matrix is on, that the address is right and that it is in the same network as the hub.`,
        refused: ({ host, port }) => `The connection to ${host} was refused or broken off. Check the address, and that the matrix's web page uses port ${port}.`,
        not_found: ({ host }) => `The network does not know the name ${host}. Check the spelling, or type the IP address instead.`,
        other: ({ host }) => `The hub could not read a matrix at ${host} and does not know why. Check that this is the address of the matrix.`,
    };

    /** Ask an address who is there, show it, and let the user confirm. For a new matrix, or for one with a new address. */
    function finder(desk) {
        const { finder: asked, draft, saved } = desk.state;
        const device = asked.device_id && M.deviceOf(draft, asked.device_id);
        const title = el('h3', { id: 'mm-find-title', tabindex: '-1' },
            device ? ['Address and login of ', named(desk, device.device_id)] : 'Add a matrix');
        const cancel = button(device || !asked.found ? 'Cancel' : 'Start again', desk.stopFinding);
        if (!asked.found) {
            return form({ class: 'mm-form mm-finder', 'aria-labelledby': 'mm-find-title', 'aria-busy': String(asked.busy) }, desk.find,
                title,
                device && saved.logins.includes(device.device_id) && el('p', { class: 'mm-warning', id: 'mm-find-login' },
                    'Type the login again here. Find cannot use a saved login, and the hub drops it when the address changes or you replace the matrix.'),
                el('div', { class: 'mm-fields' },
                    field('Address', input(desk, 'mm-find-host', asked, 'host', { spellcheck: 'false', autocapitalize: 'none' }),
                        'The IP address or the name of the matrix in your network'),
                    field('Port', input(desk, 'mm-find-port', asked, 'port', { inputmode: 'numeric' }), '443 unless you changed it'),
                    field('User', input(desk, 'mm-find-user', asked, 'user', { autocapitalize: 'none', spellcheck: 'false' }),
                        'Leave user and password empty to use the normal login of the hub'),
                    field('Password', input(desk, 'mm-find-password', asked, 'password', { type: 'password', autocomplete: 'new-password' }))),
                asked.problem && el('p', { class: 'mm-refusal', id: 'mm-find-problem' }, asked.problem),
                el('div', { class: 'mm-actions' },
                    el('button', { id: 'mm-find', type: 'submit', class: 'btn btn-primary' }, asked.busy ? 'Looking …' : 'Find'),
                    (device || asked.host) && cancel));
        }
        const { found } = asked;
        const other = device && found.other;
        return form({ class: 'mm-form mm-finder', 'aria-labelledby': 'mm-find-title' }, desk.useFound,
            title,
            el('p', {}, `This matrix answered at ${asked.host}:`),
            el('dl', { class: 'mm-facts' },
                el('dt', {}, 'Model'), el('dd', {}, found.model_id.toUpperCase()),
                el('dt', {}, 'Firmware'), el('dd', {}, found.firmware || 'Unknown'),
                el('dt', {}, 'Hardware address'), el('dd', {}, found.hardware_address)),
            other && el('p', { class: 'mm-warning' },
                'This is not the matrix that was here before. Go on only if you replaced it: its cables and rules stay as they are.'),
            !device && field('Name', input(desk, 'mm-find-name', asked, 'name', { maxlength: '80' }),
                'For example the room it is in. You can change it later.'),
            asked.problem && el('p', { class: 'mm-refusal', id: 'mm-find-problem' }, asked.problem),
            el('div', { class: 'mm-actions' },
                el('button', { id: 'mm-find-use', type: 'submit', class: 'btn btn-primary' },
                    device ? (other ? 'Use it as the replacement' : 'Use this address') : 'Add this matrix'),
                cancel));
    }

    function loginText({ saved, logins }, device) {
        const id = device.device_id;
        if (logins.has(id)) return 'A new login is ready to be saved.';
        if (!saved.logins.includes(id)) return 'It uses the normal login of the hub.';
        const old = M.deviceOf(saved.setup, id).connection;
        if (M.same(old, device.connection)) return 'A login is saved.';
        const change = old.host === device.connection.host && old.port === device.connection.port
            ? 'The saved login does not move to the replacement matrix.'
            : 'The saved login does not move to the new address.';
        return change + ' After saving, the hub uses its normal login here. If the matrix needs another one, type it again before you save.';
    }

    function ports(desk, device, index) {
        const { draft, open } = desk.state;
        const id = `mm-ports-${device.device_id}`;
        const add = (direction) => desk.change(() => {
            const same = device.ports.filter((port) => port.direction === direction);
            const number = Math.max(0, ...same.map((port) => port.number)) + 1;
            const short = direction === 'input' ? 'in' : 'out';
            const taken = [desk.state.saved.setup, draft].flatMap(
                (setup) => M.deviceOf(setup, device.device_id)?.ports.map((port) => port.port_id) ?? []);
            device.ports.push({ port_id: M.newId(`${short}${number}`, short, taken), name: `HDMI ${number}`, direction, number });
        }, `Added an ${direction} to ${device.name}.`);
        return el('details', {
            id, open: open.has(id),
            ontoggle: (event) => { if (event.target.open) open.add(id); else open.delete(id); },
        },
            el('summary', {}, 'Ports and their names', only(' (', named(desk, device.device_id), ')')),
            el('ul', { class: 'mm-ports' }, device.ports.map((port, place) => el('li', {},
                field(`${port.direction === 'input' ? 'Input' : 'Output'} ${port.number}`,
                    input(desk, `mm-port-${device.device_id}-${port.port_id}`, port, 'name', {
                        maxlength: '80', 'data-path': `setup.devices[${index}].ports[${place}].name`, 'data-what': 'The name of this port',
                    })),
                !isMatrix(device) && device.ports.length > 1 && button(
                    ['Remove', only(' ', named(desk, `${device.device_id}/${port.port_id}`))],
                    () => desk.remove((setup) => M.without(setup, device.device_id, port.port_id),
                        `Removed ${port.name} of ${device.name} with its cables and rules.`, `mm-name-${device.device_id}`))))),
            !isMatrix(device) && el('div', { class: 'mm-actions' },
                button(['Add an input', only(' to ', named(desk, device.device_id))], () => add('input'), { id: `${id}-input` }),
                button(['Add an output', only(' to ', named(desk, device.device_id))], () => add('output'), { id: `${id}-output` })));
    }

    /** One device with its name, ports and what else is known. `details` stand between name and ports. */
    function card(desk, device, afterwards, ...details) {
        const { draft } = desk.state;
        const id = device.device_id;
        const index = draft.devices.indexOf(device);
        const cables = draft.connections.filter((cable) => [cable.from, cable.to].some((end) => end.device_id === id)).length;
        return el('article', {
            class: 'mm-card', 'data-device': id, 'data-path': `setup.devices[${index}]`, 'aria-labelledby': `mm-title-${id}`,
        },
            el('h3', { id: `mm-title-${id}`, tabindex: '-1' }, named(desk, id)),
            details,
            field('Name', input(desk, `mm-name-${id}`, device, 'name', {
                maxlength: '80', 'data-path': `setup.devices[${index}].name`, 'data-what': 'The name',
            })),
            ports(desk, device, index),
            el('div', { class: 'mm-actions' },
                isMatrix(device) && MultiMatrix.models[device.model_id].can_connect && button(
                    [device.connection ? 'Change address or login' : 'Add its address', only(' of ', named(desk, id))],
                    () => desk.startFinding(device), { id: `mm-address-${id}` }),
                button(['Remove', only(' ', named(desk, id))],
                    () => desk.remove((setup) => M.without(setup, id),
                        `Removed ${device.name}${cables ? ` and ${plural(cables, 'cable')}` : ''}.`, afterwards))));
    }

    function matrices(desk) {
        const { draft, finder: asked } = desk.state;
        const known = draft.devices.filter(isMatrix);
        return part('mm-part-matrices', 'Matrices', 'setup.devices',
            !known.length && el('p', {}, 'No matrix yet. Type the address of the first one below.'),
            el('div', { class: 'mm-cards' }, known.map((device) => {
                const { connection } = device;
                const path = `setup.devices[${draft.devices.indexOf(device)}].connection`;
                return el('div', {}, card(desk, device, 'mm-part-matrices',
                    el('p', { 'data-path': path }, `${device.model_id.toUpperCase()}, ${connection
                        ? `${connection.host}, port ${connection.port}` : 'no address, so the hub does not control it'}`),
                    connection && el('p', { class: 'mm-note' }, `Hardware address ${connection.hardware_address}. ${loginText(desk.state, device)}`)),
                    asked.device_id === device.device_id && finder(desk));
            })),
            !asked.device_id && finder(desk));
    }

    // ------------------------------------------------- sources, displays and more

    function others(desk) {
        const { draft, newDevice } = desk.state;
        const kinds = Object.entries(M.KINDS);
        const kind = choice(desk, 'mm-new-kind', newDevice, 'kind',
            kinds.map(([id, { title }]) => el('option', { value: id }, title)), {
                onchange: () => desk.change(() => {
                    const { inputs, outputs } = M.KINDS[kind.value];
                    Object.assign(newDevice, { kind: kind.value, inputs: String(inputs), outputs: String(outputs) });
                }),
            });
        const count = (id, what) => input(desk, id, newDevice, what, { type: 'number', min: '0', max: '64', inputmode: 'numeric' });
        return part('mm-part-devices', 'Sources, displays and other devices', null,
            el('div', { class: 'mm-cards' }, draft.devices.filter((device) => !isMatrix(device)).map((device) => {
                const both = ['input', 'output'].every((direction) => device.ports.some((port) => port.direction === direction));
                return card(desk, device, 'mm-part-devices',
                    el('p', { class: 'mm-note' }, M.KINDS[device.model_id]?.title ?? 'Other device'),
                    both && device.model_id !== 'hdmi-other' && el('p', { class: 'mm-warning' },
                        'It has inputs and outputs, so the hub takes it that every picture going in also comes out. If the input belongs to a capture card, remove the input here and add the card as a device of its own.'));
            })),
            form({ 'aria-labelledby': 'mm-new-title' }, desk.addDevice,
                el('h3', { id: 'mm-new-title' }, 'Add a source, a display or another device'),
                el('div', { class: 'mm-fields' },
                    field('Name', input(desk, 'mm-new-name', newDevice, 'name', { maxlength: '80' }), 'For example Living room TV'),
                    field('What it is', kind),
                    field('HDMI inputs', count('mm-new-inputs', 'inputs')),
                    field('HDMI outputs', count('mm-new-outputs', 'outputs'))),
                el('p', { class: 'mm-hint' },
                    el('strong', {}, 'A capture card inside a PC is a device of its own. '),
                    'Add the PC with its outputs, and the card with its input. Otherwise the hub takes it that the PC passes on the picture its card receives.'),
                el('div', { class: 'mm-actions' }, el('button', { type: 'submit', class: 'btn btn-primary' }, 'Add this device'))));
    }

    // ------------------------------------------------------------------ cables

    /** The ports of a matrix in the order of its back, each with its cable. */
    function back(desk, device, direction) {
        const { connections } = desk.state.draft;
        const [here, there] = direction === 'input' ? ['to', 'from'] : ['from', 'to'];
        const rows = device.ports.filter((port) => port.direction === direction).sort((a, b) => a.number - b.number);
        return rows.length > 0 && el('table', {},
            el('caption', {}, only(named(desk, device.device_id), ': '), direction === 'input' ? 'Inputs' : 'Outputs'),
            el('thead', {}, el('tr', {},
                el('th', { scope: 'col' }, 'No.'), el('th', { scope: 'col' }, 'Name'),
                el('th', { scope: 'col' }, direction === 'input' ? 'Cable from' : 'Cable to'))),
            el('tbody', {}, rows.map((port) => {
                const key = `${device.device_id}/${port.port_id}`;
                const cables = connections.filter((cable) => M.keyOf(cable[here]) === key);
                return el('tr', { 'data-port': key },
                    el('th', { scope: 'row' }, String(port.number)),
                    el('td', {}, el('span', { 'data-label': key, 'data-short': '' }, port.name)),
                    el('td', {}, cables.length
                        ? cables.map((cable) => el('div', { class: 'mm-cable' }, named(desk, M.keyOf(cable[there])), unplug(desk, cable)))
                        : el('span', { class: 'mm-note' }, 'No cable')));
            })));
    }

    const unplug = (desk, cable) => button(['Remove', only(' the cable ', namedCable(desk, cable))], () => desk.remove(
        (setup) => ({ ...setup, connections: setup.connections.filter((item) => item.connection_id !== cable.connection_id) }),
        `Removed the cable ${M.cableLabel(desk.state.draft, cable)}.`, 'mm-part-cables'));

    function cables(desk) {
        const { draft, newCable } = desk.state;
        const ends = (direction, side) => {
            const used = new Set(draft.connections.map((cable) => M.keyOf(cable[side])));
            return [el('option', { value: '' }, 'Choose …'), ...M.portsOf(draft, direction).map(({ key }) => {
                const suffix = used.has(key) ? ' (has a cable)' : '';
                // An input takes one cable. An output may feed several, for example HDMI and HDBaseT.
                return el('option', { value: key, 'data-label': key, 'data-suffix': suffix, disabled: side === 'to' && used.has(key) },
                    M.label(draft, key) + suffix);
            })];
        };
        const elsewhere = draft.connections.filter((cable) =>
            ![cable.from, cable.to].some((end) => isMatrix(M.deviceOf(draft, end.device_id))));
        return part('mm-part-cables', 'Cables', 'setup.connections',
            el('p', {}, 'Compare this with the back of each matrix. A cable goes from an output to an input, and an input takes only one.'),
            draft.devices.filter(isMatrix).map((device) => el('article', { class: 'mm-card', 'aria-labelledby': `mm-back-${device.device_id}` },
                el('h3', { id: `mm-back-${device.device_id}` }, named(desk, device.device_id)),
                el('div', { class: 'mm-back-of' }, back(desk, device, 'input'), back(desk, device, 'output')))),
            elsewhere.length > 0 && el('article', { class: 'mm-card', 'aria-labelledby': 'mm-back-none' },
                el('h3', { id: 'mm-back-none' }, 'Cables without a matrix'),
                el('ul', { class: 'mm-list' }, elsewhere.map((cable) =>
                    el('li', { class: 'mm-cable' }, el('span', {}, namedCable(desk, cable)), unplug(desk, cable))))),
            form({ 'aria-labelledby': 'mm-cable-title' }, desk.addCable,
                el('h3', { id: 'mm-cable-title' }, 'Add a cable'),
                el('div', { class: 'mm-fields' },
                    field('From the output', choice(desk, 'mm-cable-from', newCable, 'from', ends('output', 'from'))),
                    field('To the input', choice(desk, 'mm-cable-to', newCable, 'to', ends('input', 'to')))),
                el('div', { class: 'mm-actions' }, el('button', { type: 'submit', class: 'btn btn-primary' }, 'Add this cable'))));
    }

    // ------------------------------------------------------------------- rules

    const RULES = {
        private_sources: ['Private sources', 'output',
            'The picture of a private source never reaches an input that records or streams, not even for a moment.'],
        capture_inputs: ['Inputs that record or stream', 'input',
            'An input marked here never gets the picture of a private source.'],
        protected_inputs: ['Protected displays', 'input',
            'No shared scene changes the picture on a protected display.'],
    };

    function rules(desk) {
        const { draft, saved } = desk.state;
        const savedMarks = new Set(saved.setup.policy.capture_inputs.map(M.keyOf));
        const missing = M.portsOf(saved.setup, 'input').filter(({ device, key }) =>
            device.model_id === 'hdmi-capture' && !savedMarks.has(key));
        return part('mm-part-rules', 'Rules', 'setup.policy',
            el('p', { class: 'mm-hint' }, el('strong', {}, 'The rules cover shared scenes only. '),
                'The old screen for a single matrix, the buttons on a matrix and its own web page do not follow them.'),
            missing.length > 0 && el('p', { class: 'mm-refusal', role: 'status' },
                `The saved rules left out recording inputs: ${missing.map(({ key }) => M.label(saved.setup, key)).join(', ')}. `,
                'All capture inputs are protected. Save to update the rules.'),
            el('div', { class: 'mm-cards' }, Object.entries(RULES).map(([rule, [title, direction, does]]) => {
                const marked = new Set(draft.policy[rule].map(M.keyOf));
                // The ports of a matrix are not offered, but one that is marked must not be hidden.
                const offered = M.portsOf(draft, direction).filter(({ device, key }) => !isMatrix(device) || marked.has(key));
                return el('fieldset', { class: 'mm-card', 'data-path': `setup.policy.${rule}`, 'aria-describedby': `mm-${rule}` },
                    el('legend', { tabindex: '-1' }, title),
                    el('p', { id: `mm-${rule}`, class: 'mm-note' }, does),
                    offered.length ? offered.map(({ key, device }) => {
                        const id = `mm-${rule}-${key}`;
                        if (rule === 'capture_inputs' && device.model_id === 'hdmi-capture') {
                            return el('label', { class: 'mm-tick' },
                                el('input', { id, type: 'checkbox', checked: true, disabled: true }),
                                el('span', {}, named(desk, key), ' (always records)'));
                        }
                        return tick(id, marked.has(key), (event) => {
                            const rest = draft.policy[rule].filter((ref) => M.keyOf(ref) !== key);
                            draft.policy[rule] = event.target.checked ? [...rest, M.refOf(key)] : rest;
                            desk.edited();
                        }, named(desk, key));
                    }) : el('p', {}, `Add a ${direction === 'output' ? 'source' : 'display or a capture card'} first.`));
            })));
    }

    // -------------------------------------------------------- time zone and keys

    function clock(desk) {
        const { draft, saved } = desk.state;
        const here = Intl.DateTimeFormat().resolvedOptions().timeZone;
        // The browser's list has no UTC and may lack a name the hub knows.
        const zones = [...new Set([...Intl.supportedValuesOf('timeZone'), 'UTC', here, draft.time_zone])].sort();
        const note = here === draft.time_zone && here !== saved.setup.time_zone
            ? 'Suggested by this browser. It counts once you save.' : `The time zone of this browser is ${here}.`;
        return part('mm-part-clock', 'Time zone', null,
            field('Time zone for schedules', choice(desk, 'mm-zone', draft, 'time_zone',
                zones.map((zone) => el('option', { value: zone }, zone.replaceAll('_', ' '))),
                { 'data-path': 'setup.time_zone', 'data-what': 'The time zone' }), note));
    }

    function clients(desk) {
        const { draft, keys, keysProblem } = desk.state;
        const known = (keys ?? []).map((key) => key.id);
        // A limit stays in the setup when its key is deleted, so it is shown, too.
        const orphans = keys ? draft.clients.filter((client) => !known.includes(client.client_id)) : [];
        const controlled = draft.devices.filter(isMatrix);
        const limit = (id, name, gone) => {
            const client = draft.clients.find((item) => item.client_id === id);
            const index = draft.clients.indexOf(client);
            return el('fieldset', { class: 'mm-card', 'data-key': id, 'data-path': index >= 0 ? `setup.clients[${index}]` : null },
                el('legend', { tabindex: '-1' }, name),
                gone && el('p', { class: 'mm-note' }, 'This key was deleted. Its limit does nothing and can go.'),
                tick(`mm-key-${id}`, Boolean(client), (event) => desk.change(() => {
                    draft.clients = event.target.checked
                        ? [...draft.clients, { client_id: id, device_ids: [] }]
                        : draft.clients.filter((item) => item !== client);
                }), 'Limit this key to chosen matrices'),
                client ? el('div', { class: 'mm-inner' },
                    controlled.map((device) => tick(`mm-key-${id}-${device.device_id}`, client.device_ids.includes(device.device_id), (event) =>
                        desk.change(() => {
                            const rest = client.device_ids.filter((item) => item !== device.device_id);
                            client.device_ids = event.target.checked ? [...rest, device.device_id] : rest;
                        }), named(desk, device.device_id))),
                    !client.device_ids.length && el('p', { class: 'mm-warning' }, 'No matrix is chosen, so this key may use none.'))
                    : el('p', { class: 'mm-note' }, 'It may use every matrix.'));
        };
        return part('mm-part-keys', 'Apps and API keys', 'setup.clients',
            el('p', {}, 'Home Assistant, Flic and other apps use an API key. A limited key can run shared scenes only on the matrices you choose.'),
            el('p', { class: 'mm-hint' }, 'A limit covers shared scenes only, not the old screen for a single matrix. It protects only when the hub has a control PIN: without one, an app that leaves out its key may use every matrix.'),
            keysProblem && el('div', { class: 'mm-refusal' }, el('p', {}, keysProblem),
                button('Load the keys', desk.loadKeys, { id: 'mm-keys-load' })),
            keys && !known.length && !orphans.length && el('p', {}, 'There is no API key yet. Make one in the settings of the main screen.'),
            el('div', { class: 'mm-cards' },
                (keys ?? []).map((key) => limit(key.id, key.name, false)),
                orphans.map((client) => limit(client.client_id, 'Deleted key', true))));
    }

    // ---------------------------------------------------------------- conflict

    /** Somebody saved in between. Nothing is replaced before the user has seen what. */
    function conflict(desk) {
        const { theirs, saved, draft, keys, logins } = desk.state;
        if (!theirs) return null;
        const keyName = (id) => keys?.find((key) => key.id === id)?.name ?? 'with an unknown name';
        const list = (items) => (items.length
            ? el('ul', {}, items.map((item) => el('li', {}, item))) : el('p', {}, 'Only the order or something else that is not shown here.'));
        const mine = M.changes(saved.setup, draft, keyName);
        for (const id of logins.keys()) mine.push(`New login: ${M.label(draft, id)}`);
        return el('section', { class: 'mm-conflict', 'aria-labelledby': 'mm-conflict' },
            el('h2', { id: 'mm-conflict', tabindex: '-1' }, 'Somebody else saved the setup meanwhile'),
            el('p', {}, 'Your changes are not saved. They are still here, below. Compare both and choose which version counts.'),
            el('div', { class: 'mm-cards' },
                el('div', {}, el('h3', {}, 'What the others changed'), list(M.changes(saved.setup, theirs.setup, keyName))),
                el('div', {}, el('h3', {}, 'What you changed'), list(mine))),
            el('div', { class: 'mm-actions' },
                button('Use their version and drop my changes', desk.useTheirs),
                button('Save my version and undo their changes', desk.useMine)));
    }

    return { PROBLEMS, build: (desk) => [conflict, matrices, others, cables, rules, clock, clients].map((make) => make(desk)) };
})();
window.SetupParts = SetupParts;
