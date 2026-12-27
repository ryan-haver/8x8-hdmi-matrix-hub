/** What a scene will do, and what a run of it did: the preview, the progress and the end. */
const multiMatrixRuns = (() => {
    const { el } = MultiMatrix;
    const { UNBLOCK, button, explain, fill, lost, newKey, note, pause, seconds, untilAnswered, why } = multiMatrixWords;

    const STATES = {
        pending: 'Waiting', attempting: 'Being sent', confirmed: 'Confirmed', failed: 'Failed',
        skipped: 'Skipped', cancelled: 'Cancelled', unknown: 'Unknown',
    };

    const saved = note('mm-run');
    /**
     * The run started last from this page. It goes on while the user looks at another section, and it is found again
     * after a reload. `basis` has the cables and scenes of its preview, because they may be different by then.
     */
    let going = saved.read();
    if (!going?.basis) going = null; // from another version of this page

    function keep(run) {
        going = run;
        const { scene, basis, plan, states, key, receipt } = run;
        saved.write({ scene, basis, plan, states, key, receipt });
    }

    /** The answer may come late, when another run was started from this page. That one stays. */
    const isGoing = (run) => going?.key === run.key;

    function forget(run) {
        if (!isGoing(run)) return;
        going = null;
        saved.write(null);
    }

    const wiringOf = ({ setup, scenes }) => multiMatrixWiring(setup, MultiMatrix.models, scenes);

    function lastRun() {
        if (going) going.wiring ??= wiringOf(going.basis);
        return going;
    }

    // --------------------------------------------------------- preview

    function stepText(step, { wiring, plan, states }) {
        if (!step.command) return `Wait ${seconds(step.wait_ms)}`;
        const [output, input] = [wiring.outputOf(step.command), wiring.inputOf(step.command)];
        const matrix = wiring.deviceName(output.device_id);
        if (input === 'all') return `${matrix}: all inputs at once on ${wiring.portLabel(output)}`;
        const { name } = wiring.picture(input, wiring.showsAfter(plan, states));
        return `${matrix}: ${name} from ${wiring.portLabel(input)} on ${wiring.portLabel(output)}`;
    }

    function stepNotes(step, { wiring }) {
        const numbers = step.after.map((id) => id.replace('step-', ''));
        const order = numbers.length ? `After step ${numbers.join(' and ')}.` : 'At once.';
        if (!step.command) return order;
        const ends = wiring.cablesFrom(wiring.outputOf(step.command)).map((cable) => wiring.portName(cable.to));
        return `${order} ${ends.length ? `The cable from there goes to ${ends.join(' and ')}.` : 'No cable is saved there.'}`;
    }

    function warnings({ wiring, plan, states }) {
        const found = [];
        const ports = [...plan.changes, ...plan.depends_on];
        for (const deviceId of new Set(ports.map((port) => port.device_id))) {
            if (states.find((item) => item.device_id === deviceId)?.state === 'ready') continue;
            found.push(`${wiring.deviceName(deviceId)} is not connected. What it shows now is unknown, and its steps will fail until it is connected again.`);
        }
        for (const port of ports) {
            const state = states.find((item) => item.device_id === port.device_id);
            if (!state?.fences.some((fence) => fence.port_id === port.port_id)) continue;
            found.push(`${wiring.portName(port)} is blocked, because an earlier command may still arrive. Until it is allowed again, nothing of this scene is sent. ${UNBLOCK}`);
        }
        return found;
    }

    /** `about` is `{ wiring, plan, states }`: the preview with the devices as they were at the same time. */
    function preview(about) {
        const { wiring, plan, states } = about;
        const displays = wiring.displaysOf(plan, states);
        const now = wiring.showsNow(states);
        return el('div', { class: 'mm-preview' },
            warnings(about).map((text) => el('p', { class: 'mm-warning' }, text)),
            el('h3', {}, 'Displays'),
            displays.length
                ? el('table', {},
                    el('thead', {}, el('tr', {}, ['Display', 'Now', 'Afterwards'].map((text) => el('th', { scope: 'col' }, text)))),
                    el('tbody', {}, displays.map((item) => el('tr', { 'data-display': wiring.key(item.display) },
                        el('th', { scope: 'row' }, wiring.portName(item.display)),
                        el('td', {}, item.now),
                        el('td', {}, item.now === item.then && item.now !== 'Unknown' ? `${item.then} (no change)` : item.then)))))
                : el('p', {}, 'No display is behind the outputs that change.'),
            el('h3', {}, 'Steps of the hub'),
            el('ol', { class: 'mm-plan' }, plan.steps.map((step) =>
                el('li', {}, stepText(step, about), el('span', { class: 'mm-note' }, stepNotes(step, about))))),
            plan.depends_on.length > 0 && [
                el('h3', {}, 'Must stay as it is'),
                el('p', {}, 'The scene does not change these outputs, but its pictures pass through them:'),
                el('ul', {}, plan.depends_on.map((output) => {
                    const input = now(output);
                    const shown = input && input !== 'all' ? wiring.picture(input, now).name : 'Unknown';
                    return el('li', {}, `${wiring.portName(output)}, which shows now: ${shown}`);
                })),
            ]);
    }

    // ------------------------------------------------------------- run

    function headline(receipt) {
        if (receipt.steps.every((step) => step.state === 'confirmed')) return 'Done. Every step is confirmed.';
        return receipt.cancel_requested ? 'Cancelled. Not every step was done.' : 'Not everything worked.';
    }

    function progress(run) {
        return el('ol', { class: 'mm-plan' }, run.receipt.steps.map((item, index) =>
            el('li', { 'data-step': item.step_id, 'data-state': item.state },
                stepText(run.plan.steps[index], run), el('strong', { class: 'mm-badge' }, STATES[item.state] ?? item.state))));
    }

    /** The end of a run, the bad news first, with the steps that share a reason under it. */
    function result(run) {
        const { wiring, plan, states, receipt } = run;
        const lookAt = (steps) => {
            const outputs = steps.map((step) => wiring.key(wiring.outputOf(step.command)));
            return wiring.displaysOf(plan, states)
                .filter(({ passed }) => passed.some((output) => outputs.includes(output)))
                .map(({ display }) => wiring.portName(display));
        };
        return ['failed', 'unknown', 'skipped', 'cancelled', 'confirmed'].map((state) => {
            const reasons = new Map();
            receipt.steps.forEach((item, index) => {
                if (item.state !== state) return;
                const step = plan.steps[index];
                const name = step.command && wiring.portName(wiring.outputOf(step.command));
                const reason = ['failed', 'unknown', 'skipped'].includes(state) ? why(item.outcome, item.detail, name) : '';
                reasons.set(reason, [...(reasons.get(reason) ?? []), step]);
            });
            if (!reasons.size) return null;
            const steps = [...reasons.values()].flat();
            const displays = state === 'unknown' ? lookAt(steps) : [];
            return el('section', { 'data-result': state },
                el('h3', {}, STATES[state]),
                state === 'unknown' && el('p', { class: 'mm-warning' },
                    `Look at ${displays.join(' and ') || 'the outputs below'}: nobody knows whether the picture changed. `,
                    `The command may even arrive later, so the hub blocks these outputs. ${UNBLOCK}`),
                [...reasons].flatMap(([reason, some]) => [
                    reason && el('p', {}, reason),
                    el('ul', {}, some.map((step) => el('li', {}, stepText(step, run)))),
                ]));
        });
    }

    /**
     * The screen of one scene from the preview to the end. `edit` and `back` lead to the other screens.
     * With `resume` it shows the run that is going on.
     */
    function screen({ scene, wiring: known, stage, back, edit, resume = false }) {
        return async (body, { signal }) => {
            let wiring = known;
            const heading = el('h2', { tabindex: '-1' }, `Run “${scene.name}”`);
            const area = el('div', { id: 'mm-run' });
            const backButton = () => button('Back to all scenes', back);
            body.append(heading, area);

            function refused(text) {
                fill(area,
                    el('p', { class: 'mm-warning', role: 'alert' }, `The hub refuses this scene now. Nothing was sent. ${text}`),
                    el('div', { class: 'mm-actions' },
                        button('Look again', () => prepare()), button('Edit the scene', () => edit(scene.scene_id)), backButton()));
            }

            /** The preview, and the button that runs exactly this one. */
            async function prepare(seen = null) {
                fill(area,el('p', {}, 'Asking the hub what the scene will do…'));
                let about;
                try {
                    const plan = await multiMatrixApi.preview(scene.scene_id);
                    // All of it after the preview: `states` because that reads the matrices, and the cables because the
                    // digest stands for those of the preview. If they change after it, the hub refuses the run.
                    const [{ setup }, scenes, states] = await Promise.all(
                        [multiMatrixApi.setup(), multiMatrixApi.scenes(), multiMatrixApi.devices()]);
                    const basis = { setup, scenes };
                    wiring = wiringOf(basis);
                    about = { basis, wiring, plan, states };
                } catch (error) {
                    if (!signal.aborted) refused(explain(error, wiring));
                    return;
                }
                if (signal.aborted) return;
                const { digest } = about.plan;
                if (seen && seen.digest === digest) {
                    refused(seen.reason);
                    return;
                }
                fill(area,
                    seen && el('p', { class: 'mm-warning', role: 'alert' },
                        'Something changed after the preview, so nothing was sent. This is what the scene would do now. Do you still want to run it?'),
                    preview(about),
                    el('div', { class: 'mm-actions' },
                        button('Run now', () => { keep({ ...about, scene, key: newKey(), receipt: null }); send(going, false); },
                            { kind: 'primary', single: true, id: 'mm-run-now' }),
                        backButton()));
            }

            /** `again`: an earlier try of this run got no answer. A refusal does not say what became of that one. */
            async function send(run, again) {
                let unsure = again;
                fill(area,el('p', {}, 'Starting…'));
                heading.focus(); // the pressed button is gone
                try {
                    run.receipt = await untilAnswered(
                        () => multiMatrixApi.run(scene.scene_id, run.key, run.plan.digest), signal,
                        () => { unsure = true; stage.say('The hub did not answer. Asking again. The scene will not start twice.'); });
                } catch (error) {
                    if (signal.aborted) return; // `going` still has the key, so the user can come back to it
                    if (lost(error)) {
                        unanswered(run);
                        return;
                    }
                    if (unsure) {
                        unanswered(run, `An answer of the hub was lost, and now it says: ${explain(error, wiring)}`);
                        return;
                    }
                    forget(run);
                    stage.say('');
                    if (error.status === 409) await prepare({ digest: run.plan.digest, reason: explain(error, wiring) });
                    else refused(explain(error, wiring));
                    return;
                }
                if (isGoing(run)) keep(run);
                if (signal.aborted) return;
                stage.say('');
                await follow(run);
            }

            function unanswered(run, reason = 'The hub does not answer.') {
                stage.say('');
                fill(area,
                    el('p', { class: 'mm-warning', role: 'alert' },
                        `${reason} It is unknown whether the scene started. You can ask again: if it did start, you will see that run, and it will not start twice. Otherwise it starts then.`),
                    el('div', { class: 'mm-actions' },
                        button('Ask again', () => send(run, true), { kind: 'primary', single: true }),
                        button('Do not ask again', () => { forget(run); back(); }), backButton()));
            }

            async function follow(run) {
                const list = el('div', {});
                const note = el('p', { role: 'status' });
                const actions = el('div', { class: 'mm-actions' });
                const cancel = button('Cancel the run', async () => {
                    note.textContent = 'Cancelling…';
                    try {
                        run.receipt = await multiMatrixApi.cancel(run.receipt.run_id);
                        note.textContent = 'The run stops before its next step. A step that has begun still goes to its end.';
                    } catch (error) {
                        note.textContent = `${explain(error, wiring)} It is unknown whether the run was cancelled. Press again.`;
                    }
                }, { single: true, id: 'mm-cancel' });
                actions.append(cancel, backButton());
                fill(area,list, el('p', { class: 'mm-note' },
                    'Cancelling undoes nothing. What was sent before stays as it is.'), note, actions);

                while (!run.receipt.finished) {
                    list.replaceChildren(progress(run));
                    const done = run.receipt.steps.filter((step) => step.state === 'confirmed').length;
                    stage.say(`Running. ${done} of ${run.receipt.steps.length} steps are confirmed.`);
                    await pause(1000, signal);
                    if (signal.aborted) return;
                    try {
                        run.receipt = await multiMatrixApi.runState(run.receipt.run_id);
                        if (signal.aborted) return;
                        MultiMatrix.showProblem(null);
                    } catch (error) {
                        if (signal.aborted) return;
                        MultiMatrix.showProblem(new Error(`${explain(error, wiring)} The run may be going on. Trying again.`));
                    }
                }
                finish(run);
            }

            function finish(run) {
                forget(run);
                const text = headline(run.receipt);
                const hadFocus = area.contains(document.activeElement);
                stage.say(text);
                fill(area,
                    el('p', { class: 'mm-headline', 'data-done': text.startsWith('Done') }, text),
                    run.receipt.cancel_requested && el('p', {}, 'Cancelling undid nothing: every step under “Confirmed” stays as it is.'),
                    result(run),
                    el('div', { class: 'mm-actions' }, button('Run it again', () => prepare(), { single: true }), backButton()));
                if (hadFocus) heading.focus();
            }

            if (!resume) await prepare();
            else if (lastRun().receipt) follow(going);
            else unanswered(going, 'You left before the hub had answered.');
        };
    }

    return { preview, screen, going: lastRun };
})();
window.multiMatrixRuns = multiMatrixRuns;
