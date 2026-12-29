/** What the setup screen has to know about a setup document. No page and no requests in here. */
const SetupModel = (() => {
    const RULES = ['private_sources', 'capture_inputs', 'protected_inputs'];
    const KINDS = {
        'hdmi-source': { title: 'Source, such as a PC, a console or a player', inputs: 0, outputs: 1 },
        'hdmi-display': { title: 'Display, such as a TV, a monitor or a projector', inputs: 1, outputs: 0 },
        'hdmi-capture': { title: 'Capture card or streaming box', inputs: 1, outputs: 0 },
        'hdmi-other': { title: 'Splitter, receiver or anything else that passes the picture on', inputs: 1, outputs: 2 },
    };

    const sorted = (value) => {
        if (Array.isArray(value)) return value.map(sorted);
        if (value === null || typeof value !== 'object') return value;
        return Object.fromEntries(Object.keys(value).sort().map((key) => [key, sorted(value[key])]));
    };
    const same = (one, other) => JSON.stringify(sorted(one)) === JSON.stringify(sorted(other));

    /** A port as one text, for the value of a choice. IDs have no slash. */
    const keyOf = (ref) => `${ref.device_id}/${ref.port_id}`;
    const refOf = (key) => {
        const [device_id, port_id] = key.split('/');
        return { device_id, port_id };
    };

    const deviceOf = (setup, deviceId) => setup.devices.find((device) => device.device_id === deviceId);
    const portOf = (setup, ref) => deviceOf(setup, ref.device_id)?.ports.find((port) => port.port_id === ref.port_id);
    const portsOf = (setup, direction) => setup.devices.flatMap((device) => device.ports
        .filter((port) => port.direction === direction)
        .map((port) => ({ device, port, key: `${device.device_id}/${port.port_id}` })));

    /** The name of "device" or "device/port", as the user knows it. */
    function label(setup, key) {
        const ref = refOf(key);
        const name = deviceOf(setup, ref.device_id)?.name ?? ref.device_id;
        return ref.port_id === undefined ? name : `${name}, ${portOf(setup, ref)?.name ?? ref.port_id}`;
    }
    const cableLabel = (setup, cable) => `${label(setup, keyOf(cable.from))} → ${label(setup, keyOf(cable.to))}`;

    /**
     * An ID made from a name. `taken` includes the IDs of the saved setup: a new cable or device with the ID
     * of a removed one would silently take its place in a scene.
     */
    function newId(name, fallback, taken) {
        const plain = name.normalize('NFKD').toLowerCase()
            .replace(/[\u0300-\u036f]/g, '').replace(/[^a-z0-9]+/g, '-').slice(0, 50).replace(/^-|-$/g, '');
        const base = plain || fallback;
        let made = base;
        for (let number = 2; taken.includes(made); number += 1) made = `${base}-${number}`;
        return made;
    }

    /** New ports of a device. One alone is "HDMI", several are numbered. */
    const newPorts = (inputs, outputs) => [['input', 'in', inputs], ['output', 'out', outputs]]
        .flatMap(([direction, short, count]) => Array.from({ length: count }, (_, index) => ({
            port_id: `${short}${index + 1}`,
            name: count === 1 ? 'HDMI' : `HDMI ${index + 1}`,
            direction,
            number: index + 1,
        })));
    const matrixPorts = (model) => newPorts(model.inputs, model.outputs).map((port) => ({
        ...port, name: `${port.direction === 'input' ? 'Input' : 'Output'} ${port.number}`,
    }));

    /** The setup without a device, or without one port of it, and without everything that names it. */
    function without(setup, deviceId, portId = null) {
        const stays = (ref) => ref.device_id !== deviceId || (portId !== null && ref.port_id !== portId);
        return {
            ...setup,
            devices: setup.devices
                .filter((device) => portId !== null || device.device_id !== deviceId)
                .map((device) => ({ ...device, ports: device.ports.filter(
                    (port) => stays({ device_id: device.device_id, port_id: port.port_id })) })),
            connections: setup.connections.filter((cable) => stays(cable.from) && stays(cable.to)),
            policy: Object.fromEntries(RULES.map((rule) => [rule, setup.policy[rule].filter(stays)])),
            // A key that loses its last matrix may use none. It never gets back the right to use all.
            clients: setup.clients.map((client) => ({ ...client, device_ids: client.device_ids.filter(
                (id) => portId !== null || id !== deviceId) })),
        };
    }

    /** What of `before` a scene names and `after` no longer has. */
    function lostBy(scene, before, after) {
        const lost = new Set();
        const port = (device_id, port_id) => {
            const ref = { device_id, port_id };
            if (port_id && portOf(before, ref) && !portOf(after, ref)) lost.add(label(before, keyOf(ref)));
        };
        for (const id of scene.device_ids) if (deviceOf(before, id) && !deviceOf(after, id)) lost.add(label(before, id));
        for (const step of scene.steps) {
            for (const end of [step.source, step.destination]) if (end) port(end.device_id, end.port_id);
            for (const field of ['source_port_id', 'destination_port_id', 'output_port_id', 'input_port_id']) {
                port(step.device_id, step[field]);
            }
            for (const id of step.via ?? []) {
                const cable = before.connections.find((item) => item.connection_id === id);
                if (cable && !after.connections.some((item) => item.connection_id === id)) {
                    lost.add(`the cable ${cableLabel(before, cable)}`);
                }
            }
        }
        return [...lost];
    }

    /** One sentence for each scene that uses something `after` no longer has. */
    const scenesInTheWay = (scenes, before, after) => scenes
        .map(({ scene }) => ({ scene, lost: lostBy(scene, before, after) }))
        .filter(({ lost }) => lost.length)
        .map(({ scene, lost }) => `The scene “${scene.name}” uses ${lost.join(' and ')}.`);

    /** What was changed between two setups, one short sentence each. */
    function changes(before, after, keyName) {
        const found = [];
        const compare = (list, id, name, differs) => {
            const old = new Map(list(before).map((item) => [id(item), item]));
            for (const item of list(after)) {
                const known = old.get(id(item));
                if (!known) found.push(`Added: ${name(after, item)}`);
                else if (differs) found.push(...differs(known, item));
                old.delete(id(item));
            }
            for (const item of old.values()) found.push(`Removed: ${name(before, item)}`);
        };
        if (before.time_zone !== after.time_zone) found.push(`Time zone: ${after.time_zone}`);
        compare((setup) => setup.devices, (device) => device.device_id, (_, device) => device.name, (old, device) => [
            old.name !== device.name && `Renamed: ${old.name} is now ${device.name}`,
            !same(old.connection, device.connection) && `New address: ${device.name}`,
            !same(old.ports, device.ports) && `Changed ports: ${device.name}`,
        ].filter(Boolean));
        compare((setup) => setup.connections, (cable) => cable.connection_id,
            (setup, cable) => `cable ${cableLabel(setup, cable)}`,
            (old, cable) => (same(old, cable) ? [] : [`Moved: cable ${cableLabel(after, cable)}`]));
        const names = { private_sources: 'private', capture_inputs: 'records or streams', protected_inputs: 'protected' };
        for (const rule of RULES) {
            compare((setup) => setup.policy[rule], keyOf,
                (setup, ref) => `rule “${names[rule]}” for ${label(setup, keyOf(ref))}`);
        }
        compare((setup) => setup.clients, (client) => client.client_id,
            (_, client) => `limit of the key ${keyName(client.client_id)}`,
            (old, client) => (same(old, client) ? [] : [`Changed: limit of the key ${keyName(client.client_id)}`]));
        return found;
    }

    return {
        RULES, KINDS, same, keyOf, refOf, deviceOf, portsOf, label, cableLabel, newId, newPorts, matrixPorts,
        without, scenesInTheWay, changes,
    };
})();
window.SetupModel = SetupModel;
