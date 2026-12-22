/** Create or change a shared scene, in names only. The hub previews it before it is saved. */
const multiMatrixSceneEditor = (() => {
    const { el } = MultiMatrix;
    const { button, conflict, explain, field, fill, keep, keepFocus, newKey, seconds, select } = multiMatrixWords;

    /** One step of a scene in a line, for the list and for the saved version in a conflict. */
    function stepLine(step, wiring) {
        switch (step.kind) {
            case 'show_source': return `Show ${wiring.portName(step.source)} on ${wiring.portName(step.destination)}`;
            case 'wait': return `Wait ${seconds(step.milliseconds)}`;
            case 'run_scene': return `Run the scene “${wiring.sceneName(step.scene_id)}”`;
            default: { // route and set_layout, which only other clients create
                const input = wiring.inputOf(step);
                const shown = input === 'all' ? 'all inputs at once' : wiring.portLabel(input);
                return `${wiring.deviceName(step.device_id)}: ${shown} on ${wiring.portLabel(wiring.outputOf(step))}`;
            }
        }
    }

    /** An ID that says something in other systems, and that no other scene has. It never changes. */
    const newId = (name, fallback) => {
        const words = name.toLowerCase().normalize('NFKD').replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 40);
        return `${words || fallback}-${newKey().slice(0, 6)}`;
    };

    /**
     * `revision` is null for a scene that is not saved yet. `changed` marks a copy, which is unsaved from the start.
     * `saved(text)` and `back()` lead to the list, `reopen(item)` to the version of somebody else.
     */
    function screen({ item, changed = false, wiring, scenes, stage, saved, back, reopen }) {
        return (body, page) => {
            const draft = structuredClone(item.scene);
            let { revision } = item;
            const content = () => JSON.stringify([draft.name, draft.steps]);
            const actions = () => JSON.stringify(draft.steps);
            const untouched = changed ? null : content();
            // Only a scene that is saved as it stands needs no new preview, for example after a change of its name.
            let previewed = revision && !changed ? actions() : null;
            let busy = false;
            page.dirty = () => content() !== untouched;

            const steps = el('ol', { class: 'mm-steps' });
            const uses = el('p', { id: 'mm-uses' });
            const shown = el('div', { id: 'mm-draft-preview' });
            const message = el('div', { id: 'mm-message' });
            const main = button('', () => (previewed === actions() ? save() : preview()), { kind: 'primary', id: 'mm-save' });
            const again = button('Preview', () => preview(), { id: 'mm-preview-again' });

            const warn = (text) => fill(message, el('p', { class: 'mm-warning', role: 'alert' }, text));

            // ------------------------------------------------- steps

            /** What is still missing in a step, or null. */
            function missing(step) {
                if (step.kind === 'wait') return step.milliseconds > 0 ? null : 'Enter how many seconds to wait, for example 1.5.';
                if (step.kind === 'run_scene') return step.scene_id ? null : 'Choose a scene.';
                if (step.kind !== 'show_source') return null;
                if (!step.source) return 'Choose a source.';
                if (!step.destination) return 'Choose a display.';
                const { options, chosen } = wiring.waysOf(step);
                if (!options.length) return noCable(step);
                return chosen ? null : 'Choose the way of the cables.';
            }

            const noCable = (step) =>
                `No cables lead from ${wiring.portName(step.source)} to ${wiring.portName(step.destination)}. Choose another one, or check the cables under Setup.`;

            /** The other step that needs an output of this way for another input, as a number, or 0. */
            function takenBy(way, own) {
                const wanted = new Map(wiring.settings(way).map(({ output, input }) => [wiring.key(output), wiring.key(input)]));
                return draft.steps.findIndex((step, index) => index !== own && step.kind === 'show_source'
                    && wiring.settings(wiring.waysOf(step).chosen ?? []).some(({ output, input }) =>
                        wanted.has(wiring.key(output)) && wanted.get(wiring.key(output)) !== wiring.key(input))) + 1;
            }

            function wayField(step, index) {
                if (!step.source || !step.destination) return null;
                const { options, chosen } = wiring.waysOf(step);
                if (!options.length) return el('p', { class: 'mm-warning' }, noCable(step));
                const names = wiring.wayNames(options);
                if (options.length === 1) return el('p', { class: 'mm-note' }, `Way: ${names[0]}`);
                const choices = options.map((way, number) => {
                    const other = takenBy(way, index);
                    return [String(number), other ? `${names[number]} (step ${other} uses it for another picture)` : names[number]];
                });
                return field('By way of', select(`mm-way-${index}`, choices, String(options.indexOf(chosen)), 'Choose a way…', (number) => {
                    step.via = number === '' ? [] : options[Number(number)].map((cable) => cable.connection_id);
                    drawSteps();
                }), chosen && el('p', { class: 'mm-note mm-way' }, names[options.indexOf(chosen)]));
            }

            function portField(label, id, step, name, ports) {
                const options = ports.map((port) => [wiring.key(port), wiring.portName(port)]);
                return field(label, select(id, options, step[name] ? wiring.key(step[name]) : '', 'Choose…', (value) => {
                    step[name] = ports.find((port) => wiring.key(port) === value) ?? null;
                    step.via = []; // it named cables between two other ends
                    drawSteps();
                }));
            }

            function controls(step, index) {
                if (step.kind === 'show_source') {
                    return [
                        portField('Show', `mm-source-${index}`, step, 'source', wiring.sources),
                        portField('on', `mm-display-${index}`, step, 'destination', wiring.displays),
                        wayField(step, index),
                    ];
                }
                if (step.kind === 'wait') {
                    const input = el('input', {
                        id: `mm-wait-${index}`, class: 'input', type: 'number', min: '0.1', step: '0.1',
                        value: step.milliseconds ? String(step.milliseconds / 1000) : '',
                        oninput: () => { step.milliseconds = Math.round(Number(input.value) * 1000); refresh(); },
                    });
                    return field('Wait, in seconds', input);
                }
                if (step.kind === 'run_scene') {
                    const others = scenes.filter(({ scene }) => scene.scene_id !== draft.scene_id)
                        .map(({ scene }) => [scene.scene_id, scene.name]);
                    return field('Run the scene', select(`mm-scene-${index}`, others, step.scene_id, 'Choose…', (value) => {
                        step.scene_id = value;
                        drawSteps();
                    }));
                }
                return el('p', {}, `${stepLine(step, wiring)} (made in another program; it can be moved or removed here)`);
            }

            function move(index, by) {
                const [step] = draft.steps.splice(index, 1);
                draft.steps.splice(index + by, 0, step);
                drawSteps();
                const same = document.getElementById(`mm-${by < 0 ? 'up' : 'down'}-${index + by}`);
                const other = document.getElementById(`mm-${by < 0 ? 'down' : 'up'}-${index + by}`);
                (same.disabled ? other : same).focus();
                stage.say(`Step ${index + 1} is now step ${index + by + 1}.`);
            }

            function remove(index) {
                draft.steps.splice(index, 1);
                drawSteps();
                stage.say(`Step ${index + 1} is removed.`);
                (document.getElementById(`mm-remove-${Math.min(index, draft.steps.length - 1)}`)
                    ?? document.getElementById('mm-add-picture')).focus();
            }

            function drawSteps() {
                keepFocus(() => steps.replaceChildren(...draft.steps.map((step, index) => el('li', {},
                    el('fieldset', { class: 'mm-step' },
                        el('legend', {}, `Step ${index + 1}`),
                        controls(step, index),
                        el('div', { class: 'mm-actions' },
                            button('Move up', () => move(index, -1),
                                { id: `mm-up-${index}`, name: `Move up step ${index + 1}`, disabled: index === 0 }),
                            button('Move down', () => move(index, 1),
                                { id: `mm-down-${index}`, name: `Move down step ${index + 1}`, disabled: index === draft.steps.length - 1 }),
                            button('Remove', () => remove(index), { id: `mm-remove-${index}`, name: `Remove step ${index + 1}` })))))));
                refresh();
            }

            function add(step, firstControl) {
                draft.steps.push(step);
                drawSteps();
                document.getElementById(`${firstControl}-${draft.steps.length - 1}`).focus();
            }

            /** Everything below the steps that depends on them. */
            function refresh() {
                const names = wiring.matricesOf(draft.steps).map(wiring.deviceName);
                uses.textContent = names.length
                    ? `This scene uses: ${names.join(', ')}. The hub works that out from the ways of the cables.`
                    : 'This scene does not use any matrix yet.';
                const ready = previewed === actions();
                main.textContent = ready ? 'Save' : 'Preview';
                again.hidden = !ready;
                if (!ready) shown.replaceChildren(); // it was about other steps
            }

            // -------------------------------------- preview and save

            /** The scene as the hub wants it, or null after saying what is missing and going there. */
            function complete() {
                message.replaceChildren();
                if (!draft.name.trim()) {
                    warn('Give the scene a name.');
                    name.focus();
                    return null;
                }
                const index = draft.steps.findIndex(missing);
                if (index >= 0) {
                    warn(`Step ${index + 1}: ${missing(draft.steps[index])}`);
                    const empty = [...steps.children[index].querySelectorAll('select, input')];
                    (empty.find((control) => !control.value) ?? empty[0])?.focus();
                    return null;
                }
                const matrices = wiring.matricesOf(draft.steps);
                if (!matrices.length) {
                    warn('Add at least one picture. A scene that changes nothing cannot be saved.');
                    return null;
                }
                return {
                    scene_id: draft.scene_id ?? newId(draft.name, 'scene'), name: draft.name.trim(),
                    scope: matrices.length === 1 ? 'local' : 'global', device_ids: matrices, steps: draft.steps,
                };
            }

            /** One request at a time, however often the button is pressed. */
            async function once(work) {
                if (busy) return;
                busy = true;
                try {
                    await work();
                } finally {
                    busy = false;
                }
            }

            const preview = () => once(async () => {
                const scene = complete();
                if (!scene) return;
                const asked = actions();
                stage.say('Asking the hub what the scene will do…');
                let answer;
                try {
                    const plan = await multiMatrixApi.previewDraft(scene);
                    // After the preview, which reads the matrices and uses the cables as they are saved now.
                    const [{ setup }, states] = await Promise.all([multiMatrixApi.setup(), multiMatrixApi.devices()]);
                    answer = multiMatrixRuns.preview({ wiring: multiMatrixWiring(setup, MultiMatrix.models, scenes), plan, states });
                } catch (error) {
                    if (page.signal.aborted) return;
                    stage.say('');
                    if (error.status !== 409) { // no answer, or a mistake in the scene: not a preview
                        warn(explain(error, wiring));
                        return;
                    }
                    answer = el('p', { class: 'mm-warning' },
                        `The hub would refuse this scene now. ${explain(error, wiring)} You can save it, but it will not run like this.`);
                }
                if (page.signal.aborted || asked !== actions()) return;
                previewed = asked;
                refresh();
                stage.say('');
                const heading = el('h2', { tabindex: '-1' }, 'What this scene will do');
                fill(shown, heading, el('p', { class: 'mm-note' }, 'Nothing is saved or sent yet.'), answer);
                heading.focus();
            });

            const save = () => once(async () => {
                const scene = complete();
                if (!scene) return;
                draft.scene_id = scene.scene_id; // the same one again if the answer gets lost
                const sent = content();
                let result;
                try {
                    result = await keep('scene', scene, () => multiMatrixApi.saveScene(revision, scene), multiMatrixApi.scenes);
                } catch (error) {
                    if (page.signal.aborted) return;
                    warn(multiMatrixWords.lost(error)
                        ? 'The hub did not answer, so it is unknown whether the scene is saved. Your version is still here. Press Save again.'
                        : `The scene is not saved. ${explain(error, wiring)}`);
                    return;
                }
                if (page.signal.aborted) return;
                if (result.item) {
                    revision = result.item.revision;
                    if (sent !== content()) { // typed on while the request was on its way
                        warn('The scene was saved without your last change. Press Save again.');
                        return;
                    }
                    page.dirty = () => false;
                    saved(`“${scene.name}” is saved.`);
                    return;
                }
                const { theirs } = result;
                fill(message, conflict({
                    what: 'scene',
                    theirs: theirs && [`Name: ${theirs.scene.name}`, ...theirs.scene.steps.map((step) => stepLine(step, wiring))],
                    onMine: () => { revision = theirs?.revision ?? null; message.replaceChildren(); main.focus(); save(); },
                    onTheirs: () => { page.dirty = () => false; reopen(theirs); },
                }));
            });

            const name = el('input', {
                id: 'mm-name', class: 'input', type: 'text', maxlength: '80', value: draft.name, autocomplete: 'off',
                oninput: () => { draft.name = name.value; },
            });
            body.append(
                el('h2', { tabindex: '-1' }, revision ? `Edit “${draft.name}”` : 'New scene'),
                field('Name', name),
                el('h3', {}, 'Steps'),
                steps,
                el('div', { class: 'mm-actions' },
                    button('Add a picture', () => add({ kind: 'show_source', source: null, destination: null, via: [] }, 'mm-source'), { id: 'mm-add-picture' }),
                    button('Add a wait', () => add({ kind: 'wait', milliseconds: 1000 }, 'mm-wait')),
                    button('Add another scene', () => add({ kind: 'run_scene', scene_id: '' }, 'mm-scene'))),
                uses, shown, message,
                el('div', { class: 'mm-actions' }, main, again, button('Back to all scenes', back)));
            drawSteps();
        };
    }

    return { screen, stepLine, newId };
})();
window.multiMatrixSceneEditor = multiMatrixSceneEditor;
