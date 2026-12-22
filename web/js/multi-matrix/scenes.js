/** The shared scenes: the list, and from there the editor and the run. */
MultiMatrix.section('scenes', 'Scenes', async (view, page) => {
    const { el } = MultiMatrix;
    const { ask, button, explain, field, fill, select, stage: makeStage } = multiMatrixWords;
    const stage = makeStage(view, page);
    let filter = '';

    async function load() {
        const [{ setup }, scenes] = await Promise.all([multiMatrixApi.setup(), multiMatrixApi.scenes()]);
        return { scenes, wiring: multiMatrixWiring(setup, MultiMatrix.models, scenes) };
    }

    const showList = async (text = '') => {
        await stage.show(list);
        if (text) stage.say(text);
    };

    /** The editor always starts from what is saved now. `make` turns that into the version to edit. */
    async function openEditor(make, changed = false) {
        const { scenes, wiring } = await load();
        const item = make(scenes);
        if (!item) {
            await showList('This scene no longer exists. Somebody deleted it.');
            return;
        }
        await stage.show(multiMatrixSceneEditor.screen({
            item, changed, wiring, scenes, stage,
            saved: showList, back: () => showList(), reopen: (theirs) => act(() => openEditor(() => theirs)),
        }));
    }

    const edit = (sceneId) => openEditor((scenes) => scenes.find(({ scene }) => scene.scene_id === sceneId));
    const create = () => openEditor(() => ({ revision: null, scene: { name: '', steps: [] } }));
    const duplicate = (sceneId) => openEditor((scenes) => {
        const scene = scenes.find((item) => item.scene.scene_id === sceneId)?.scene;
        return scene && { revision: null, scene: { name: `${scene.name.slice(0, 75)} copy`, steps: scene.steps } };
    }, true);

    const run = (scene, wiring, resume = false) =>
        stage.show(multiMatrixRuns.screen({ scene, wiring, stage, resume, edit: (id) => act(() => edit(id)), back: () => showList() }));

    async function remove({ revision, scene }) {
        const [scenes, triggers] = await Promise.all([multiMatrixApi.scenes(), multiMatrixApi.triggers()]);
        const users = [
            ...scenes.filter((item) => item.scene.steps.some((step) => step.scene_id === scene.scene_id))
                .map((item) => `the scene “${item.scene.name}” runs it`),
            ...triggers.filter(({ trigger }) => trigger.scene_id === scene.scene_id)
                .map(({ trigger }) => `“${trigger.name}” under Buttons and schedules starts it`),
        ];
        if (users.length) {
            stage.say(`“${scene.name}” cannot be deleted: ${users.join(', and ')}. Change that first.`);
            return;
        }
        const yes = await ask({
            title: `Delete “${scene.name}”?`, text: 'It cannot be brought back.', yes: 'Delete it', no: 'Keep it',
        });
        if (!yes) return;
        try {
            await multiMatrixApi.deleteScene(scene.scene_id, revision);
        } catch (error) {
            await showList(error.body?.details?.reason === 'in_use'
                ? `“${scene.name}” is not deleted, because something started to use it meanwhile.`
                : error.code === 'conflict' ? `“${scene.name}” is not deleted, because somebody changed it meanwhile. Look at it again first.`
                : `“${scene.name}” may still exist. ${explain(error)} This is the list as it is now.`);
            return;
        }
        await showList(`“${scene.name}” is deleted.`);
    }

    async function list(body, { signal }) {
        body.append(el('div', { class: 'mm-title' },
            el('h2', { tabindex: '-1' }, 'Shared scenes'),
            button('New scene', () => act(create), { kind: 'primary' })));
        const { scenes, wiring } = await load();
        if (signal.aborted) return;

        const going = multiMatrixRuns.going();
        if (going) {
            body.append(el('div', { class: 'mm-conflict' },
                el('p', {}, going.receipt
                    ? `“${going.scene.name}” is running.` : `It is unknown whether “${going.scene.name}” started.`),
                button('Show this run', () => run(going.scene, going.wiring, true))));
        }
        if (!scenes.length) {
            body.append(el('p', {}, wiring.matrices.length
                ? 'There is no shared scene yet. A scene brings sources to displays, through as many matrices as it takes.'
                : 'No matrix is set up yet. Start under Setup.'));
            return;
        }
        const cards = el('div', { class: 'mm-cards' });
        const draw = () => {
            const shown = scenes.filter(({ scene }) => !filter || scene.device_ids.includes(filter));
            fill(cards, shown.map((item) => card(item, wiring)),
                !shown.length && el('p', {}, 'No scene uses this matrix.'));
        };
        body.append(
            field('Show scenes of', select('mm-filter', wiring.matrices.map(({ device_id: id }) => [id, wiring.deviceName(id)]),
                filter, 'All matrices', (value) => { filter = value; draw(); })),
            cards);
        draw();
    }

    function card(item, wiring) {
        const { scene } = item;
        return el('article', { class: 'mm-card', 'data-scene': scene.scene_id },
            el('h3', {}, scene.name),
            el('p', { class: 'mm-note' }, `Uses ${scene.device_ids.map(wiring.deviceName).join(', ')}`),
            el('ul', {}, scene.steps.map((step) => el('li', {}, multiMatrixSceneEditor.stepLine(step, wiring)))),
            el('div', { class: 'mm-actions' },
                button('Run', () => run(scene, wiring), { kind: 'primary', name: `Run ${scene.name}` }),
                button('Edit', () => act(() => edit(scene.scene_id)), { name: `Edit ${scene.name}` }),
                button('Duplicate', () => act(() => duplicate(scene.scene_id)), { name: `Duplicate ${scene.name}` }),
                button('Delete', () => act(() => remove(item)), { name: `Delete ${scene.name}` })));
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

    const left = multiMatrixRuns.going();
    if (left) left.wiring ??= (await load()).wiring;
    await (left ? run(left.scene, left.wiring, true) : showList());
    return stage.mayLeave;
});
