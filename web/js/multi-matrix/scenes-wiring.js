/**
 * The saved setup as a user speaks of it: names, the ways of the cables, and which picture arrives where.
 *
 * The hub plans and decides. This follows the cables only to offer the ways by name, to fill in the
 * matrices of a scene, and to say which displays a preview is about.
 */
function multiMatrixWiring(setup, models, sceneItems) {
    const MAX_CABLES_FOLLOWED = 10_000; // as in the hub, which refuses such a scene
    const key = (port) => `${port.device_id}/${port.port_id}`;
    const byId = new Map(setup.devices.map((device) => [device.device_id, device]));
    const scenes = new Map(sceneItems.map(({ scene }) => [scene.scene_id, scene]));
    const cableInto = new Map(setup.connections.map((cable) => [key(cable.to), cable]));
    const cablesFrom = (output) => setup.connections.filter((cable) => key(cable.from) === key(output));

    /** Whether a step can set the outputs of this device. */
    const isMatrix = (deviceId) => Boolean(models[byId.get(deviceId)?.model_id]?.capabilities.length);
    const ports = (device, direction) => device.ports
        .filter((port) => port.direction === direction)
        .sort((one, other) => one.number - other.number)
        .map((port) => ({ device_id: device.device_id, port_id: port.port_id }));
    const inputs = (deviceId) => ports(byId.get(deviceId), 'input');
    const matrices = setup.devices.filter((device) => isMatrix(device.device_id));
    const others = setup.devices.filter((device) => !isMatrix(device.device_id));
    const sources = others.flatMap((device) => ports(device, 'output'));
    const displays = others.flatMap((device) => ports(device, 'input'));

    // ------------------------------------------------------------ names

    function deviceName(deviceId) {
        const name = byId.get(deviceId)?.name;
        if (!name) return deviceId;
        const twice = setup.devices.filter((device) => device.name === name).length > 1;
        return twice ? `${name} (${deviceId})` : name;
    }

    /** "Room matrix, Output 1". A source or display with one such port is just "Room 1 TV". */
    function portName(ref) {
        const port = byId.get(ref.device_id)?.ports.find((item) => item.port_id === ref.port_id);
        const alone = port && !isMatrix(ref.device_id) && ports(byId.get(ref.device_id), port.direction).length === 1;
        return alone ? deviceName(ref.device_id) : `${deviceName(ref.device_id)}, ${port?.name ?? ref.port_id}`;
    }

    /** Only "Output 1", where the matrix is named already. */
    const portLabel = (ref) =>
        byId.get(ref.device_id)?.ports.find((item) => item.port_id === ref.port_id)?.name ?? ref.port_id;

    const sceneName = (sceneId) => scenes.get(sceneId)?.name ?? sceneId;

    /** What a refusal names: a port, a device or a scene. Undefined when it names nothing. */
    function subjectName(subject) {
        if (!subject) return undefined;
        const [deviceId, portId] = subject.split('/');
        if (portId) return portName({ device_id: deviceId, port_id: portId });
        return byId.has(subject) ? deviceName(subject) : `“${sceneName(subject)}”`;
    }

    // ------------------------------------------------------------- ways

    /** Every output that can feed this one, whatever the matrices show now. */
    function upstream(output) {
        const found = new Set();
        const todo = [output];
        while (todo.length) {
            const next = todo.pop();
            if (found.has(key(next))) continue;
            found.add(key(next));
            for (const input of byId.has(next.device_id) ? inputs(next.device_id) : []) {
                const cable = cableInto.get(key(input));
                if (cable) todo.push(cable.from);
            }
        }
        return found;
    }

    /** All ways from a source to a display, each a list of cables, by the rules of the hub's planner. */
    function ways(source, destination) {
        const last = cableInto.get(key(destination));
        if (!last) return [];
        const leading = upstream(last.from);
        const found = [];
        const todo = cablesFrom(source).map((cable) => [cable]);
        for (let followed = 0; todo.length && followed < MAX_CABLES_FOLLOWED; followed += 1) {
            const way = todo.shift();
            const end = way.at(-1).to;
            if (key(end) === key(destination)) {
                found.push(way);
            } else if (isMatrix(end.device_id) || inputs(end.device_id).length === 1) {
                const passed = new Set(way.map((cable) => key(cable.from)));
                for (const output of ports(byId.get(end.device_id), 'output')) {
                    if (!leading.has(key(output)) || passed.has(key(output))) continue;
                    todo.push(...cablesFrom(output).map((cable) => [...way, cable]));
                }
            }
        }
        return found;
    }

    /** The ways of a step, and the one that its `via` decides on, if it does. */
    function waysOf(step) {
        const options = step.source && step.destination ? ways(step.source, step.destination) : [];
        const fitting = options.filter((way) => step.via.every((id) => way.some((cable) => cable.connection_id === id)));
        const exact = fitting.filter((way) => way.length === step.via.length);
        const left = exact.length ? exact : fitting;
        return { options, chosen: left.length === 1 ? left[0] : null };
    }

    /** The outputs a way sets, each with the input it needs there. */
    const settings = (way) => way.slice(1)
        .map((cable, index) => ({ output: cable.from, input: way[index].to }))
        .filter(({ output }) => isMatrix(output.device_id));

    /** Each way by the devices along it, and by their outputs where the devices alone do not tell two ways apart. */
    function wayNames(options) {
        const name = (way, one) => way.slice(1).map((cable) => one(cable.from)).join(' → ') || 'One cable, straight there';
        const short = options.map((way) => name(way, (output) => deviceName(output.device_id)));
        return options.map((way, index) =>
            short.indexOf(short[index]) === short.lastIndexOf(short[index]) ? short[index] : name(way, portName));
    }

    /** The matrices that these steps may change. The hub wants those of the scenes they run as well. */
    function matricesOf(steps) {
        const found = new Set();
        for (const step of steps) {
            if (step.kind === 'show_source') {
                for (const { output } of settings(waysOf(step).chosen ?? [])) found.add(output.device_id);
            } else if (step.kind === 'run_scene') {
                for (const deviceId of scenes.get(step.scene_id)?.device_ids ?? []) found.add(deviceId);
            } else if (step.device_id) {
                found.add(step.device_id);
            }
        }
        return [...found].filter(isMatrix).sort();
    }

    // --------------------------------------------------------- pictures

    /**
     * What an output shows: an input, null for nothing, 'all' for all inputs at once, undefined for unknown.
     * A matrix that is not connected and a blocked output are unknown, whatever was read before.
     */
    const showsNow = (states) => (output) => {
        const state = states.find((item) => item.device_id === output.device_id);
        if (state?.state !== 'ready' || state.fences.some((fence) => fence.port_id === output.port_id)) return undefined;
        const shown = state.routes[output.port_id];
        return shown ? { device_id: output.device_id, port_id: shown } : shown;
    };

    const outputOf = (command) => ({
        device_id: command.device_id, port_id: command.destination_port_id ?? command.output_port_id,
    });
    const inputOf = (command) => {
        const portId = command.source_port_id ?? command.input_port_id;
        return portId ? { device_id: command.device_id, port_id: portId } : 'all';
    };

    /** The name of the picture at an input, and the outputs that it passes on its way there. */
    function picture(input, shows) {
        const passed = [];
        let at = input;
        for (;;) {
            const from = cableInto.get(key(at))?.from;
            if (!from || passed.includes(key(from))) return { name: 'No picture', passed };
            passed.push(key(from));
            let shown;
            if (isMatrix(from.device_id)) {
                shown = shows(from);
                if (shown === undefined) return { name: 'Unknown', passed, unknownAt: from };
                if (shown === null) return { name: 'No picture', passed };
                if (shown === 'all') return { name: `All pictures of ${deviceName(from.device_id)}`, passed };
            } else {
                const through = inputs(from.device_id);
                if (through.length !== 1) return { name: portName(from), passed };
                shown = through[0]; // a splitter passes on what comes in
            }
            at = shown;
        }
    }

    /** As `showsNow`, once every step of the plan is done. */
    function showsAfter(plan, states) {
        const before = showsNow(states);
        const commands = plan.steps.filter((step) => step.command).map((step) => step.command);
        const wanted = new Map(commands.map((command) => [key(outputOf(command)), inputOf(command)]));
        return (output) => wanted.has(key(output)) ? wanted.get(key(output)) : before(output);
    }

    /** Every display that a planned scene can change, with its picture now and afterwards. */
    function displaysOf(plan, states) {
        const [before, after] = [showsNow(states), showsAfter(plan, states)];
        const changed = new Set(plan.changes.map(key));
        return displays.map((display) => {
            const [now, then] = [picture(display, before), picture(display, after)];
            const passed = [...now.passed, ...then.passed];
            // Behind an unknown output nobody can tell, so it is on the list when a changed one can feed it.
            if (then.unknownAt) passed.push(...upstream(then.unknownAt));
            return { display, now: now.name, then: then.name, passed };
        }).filter(({ passed }) => passed.some((output) => changed.has(output)));
    }

    return {
        key, matrices, sources, displays, isMatrix, deviceName, portName, portLabel, sceneName, subjectName,
        cablesFrom, waysOf, wayNames, settings, matricesOf, showsNow, showsAfter, picture, displaysOf, outputOf, inputOf,
    };
}
window.multiMatrixWiring = multiMatrixWiring;
