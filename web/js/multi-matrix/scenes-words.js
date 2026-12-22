/**
 * What the scene and schedule sections share: the hub's answers in plain words, one screen at a time,
 * questions to the user, and requests that must not be carried out twice.
 */
const multiMatrixWords = (() => {
    const { el } = MultiMatrix;

    // ---------------------------------------------------------- reasons

    /** What to do about a blocked output. The picture is no proof: the last command can still arrive after a look. */
    const UNBLOCK = 'Make sure first that the last command can no longer arrive, for example by switching the matrix off and on. Then allow the output again under Matrices.';

    /** The hub's reasons, by its own text. A text that is not here is shown as the hub wrote it. */
    const REASONS = {
        'a private picture reaches a capture input': (name = 'a device that records or streams') =>
            `A private picture would reach ${name}, and the protection rules forbid that. Choose another source or another display.`,
        'an output between a private source and a capture input is unknown': (name = 'an output') =>
            `Nobody knows what ${name} shows now. A private picture could reach a device that records or streams, so the hub does not start. If its matrix is not connected, connect it first. If the output is blocked: ${UNBLOCK}`,
        'no order of the steps keeps this sink safe': (name = 'a protected display') =>
            `In any order of the steps, ${name} would show a picture that the protection rules forbid, at least for a moment. Choose another way of the cables, or make two scenes of it.`,
        'a protected picture changes': (name = 'a protected display') =>
            `The picture on ${name} is protected, and this scene would change it. Remove the step that does, or change the protection rules under Setup.`,
        'more than one path leads to the sink': (name = 'a display') =>
            `More than one way of cables leads to ${name}. Edit the scene and choose one.`,
        'no such path leads to the sink': (name = 'a display') =>
            `The cables no longer lead to ${name} this way. Edit the scene and choose another way, or check the cables under Setup.`,
        'there are too many paths to the sink': (name = 'a display') =>
            `There are too many ways of cables to ${name}. Check the cables under Setup.`,
        'two steps give one output different content': (name = 'one output') =>
            `Two steps need ${name} for different pictures. Choose another way for one of them, or remove it.`,
        'a step is on a device that the scene does not name': (name = 'another matrix') =>
            `The scene now needs ${name} as well, because the cables or another scene changed. Edit it and save it again.`,
        'a scene does not exist': () => 'It runs another scene that no longer exists. Edit it and remove that step.',
        'the scene runs itself again': () => 'It would run itself again without end. Edit it and remove the step that does.',
        'the caller may not run this scene': (name = 'one of the matrices') => `You are not allowed to control ${name} from here.`,
        'the preview is out of date': () => 'Something changed after the preview.',
        'an earlier send to an output of this scene may still land': () =>
            `An earlier command to one of these outputs may still arrive, so the hub blocks it. ${UNBLOCK}`,
        'the devices changed and the scene now needs another plan': () =>
            'Something else switched a matrix at the same moment. Look at the new preview and run it again.',
        'the scene could not be checked again': () => 'The hub could not check the matrices once more before sending. Try again.',
        'the hub is stopping': () => 'The hub is being stopped or restarted. Try again in a minute.',
        'the previous run of this trigger is not finished': () => 'The run before it was not over yet.',
        'the trigger was changed or deleted': () => 'It was changed or deleted at the same moment.',
        'no such button or event': () => 'It is switched off or was deleted.',
        'the device refused the command': () => 'The matrix refused the command.',
        'failed check: plan expiry': () =>
            'The scene took much longer than planned, so the hub sends nothing more. Run it again.',
        'failed check: fence': () =>
            `The output is blocked, because an earlier command may still arrive. ${UNBLOCK}`,
        'failed check: scene revision': () => 'The scene was changed during the run.',
        'failed check: dependency revisions': () => 'A scene that this one runs was changed during the run.',
        'failed check: policy revision': () => 'The protection rules were changed during the run.',
    };
    const OUTCOMES = {
        unreachable_before_send: 'The matrix was not connected. Nothing was sent to it.',
        delivery_unknown: 'The command was sent, but the matrix did not show the result. It may have worked.',
        converged_unattributed: 'The matrix shows what was wanted, but it did not confirm the command.',
        binding_unverified: 'It is not certain that the right matrix answers at this address. Check it under Setup.',
        topology_conflict: 'The devices or cables were changed under Setup at the same moment. Try again.',
        idempotency_conflict: 'The hub handled this request before and does not do it twice.',
    };

    function why(outcome, detail, name) {
        const after = /^step-(\d+) was not confirmed$/.exec(detail);
        if (after) return `Step ${after[1]} before it was not confirmed.`;
        return REASONS[detail]?.(name) ?? OUTCOMES[outcome] ?? (detail ? `The hub says: ${detail}.` : 'The hub gave no reason.');
    }

    /** Whether nobody knows if the hub got the request. An error with a code of the hub is an answer. */
    const lost = (error) => error.status === 0 || (error.status >= 500 && !error.code);

    /** A failed request in plain words. `wiring` turns what the hub names into names. */
    function explain(error, wiring) {
        const details = error.body?.details ?? {};
        if (lost(error)) return 'The hub did not answer.';
        if (error.status === 429) return 'Too many requests at once. Wait a few seconds and try again.';
        if (error.code === 'invalid') {
            const step = /^scene\.steps\[(\d+)\]/.exec(details.path ?? '');
            return `${step ? `Step ${Number(step[1]) + 1} is` : 'Something is'} not right: ${error.message}.`;
        }
        if (error.code === 'not_found') return 'It no longer exists. Somebody deleted it.';
        if (error.status === 409) return why(error.code, error.message, wiring?.subjectName(details.subject));
        return error.message;
    }

    // --------------------------------------------------- one time only

    /** A new key for each press of the user. `crypto.randomUUID` does not exist on a plain http address. */
    const newKey = () => [...crypto.getRandomValues(new Uint8Array(16))]
        .map((byte) => byte.toString(16).padStart(2, '0')).join('');

    const notes = new Map();
    /**
     * What this tab still has to know after a reload: a request whose answer is missing, with its key.
     * Without the storage of the browser it is forgotten at a reload.
     */
    function note(name) {
        if (notes.has(name)) return notes.get(name); // a page that was left and the one after it must see the same
        let value = null;
        try {
            value = JSON.parse(sessionStorage.getItem(name));
        } catch { /* nothing is known from before */ }
        const made = {
            read: () => value,
            write(next) {
                value = next;
                try {
                    if (next === null) sessionStorage.removeItem(name);
                    else sessionStorage.setItem(name, JSON.stringify(next));
                } catch { /* it still lasts until the page is loaded again */ }
            },
        };
        notes.set(name, made);
        return made;
    }

    const pause = (milliseconds, signal) => new Promise((resolve) => {
        const timer = setTimeout(resolve, milliseconds);
        signal.addEventListener('abort', () => { clearTimeout(timer); resolve(); }, { once: true });
    });

    /**
     * Send again when the answer got lost. `send` must carry the same key each time.
     * It gives up soon: a scene that starts minutes after the press would surprise whoever is in the room.
     */
    async function untilAnswered(send, signal, onLost) {
        for (const wait of [1000, 3000, null]) {
            try {
                return await send();
            } catch (error) {
                if (!lost(error) || wait === null || signal.aborted) throw error;
                onLost();
                await pause(wait, signal);
                if (signal.aborted) throw error;
            }
        }
        return null;
    }

    /**
     * Save a document with its revision. Returns `{ item }` when it is saved. When somebody else was
     * faster it returns `{ theirs }`, the version saved now or null when it was deleted.
     */
    async function keep(kind, document, save, loadAll) {
        try {
            return { item: await save() };
        } catch (error) {
            const { reason = 'changed' } = error.body?.details ?? {};
            if (error.code !== 'conflict' || reason !== 'changed') throw error;
            const theirs = (await loadAll()).find((item) => item[kind][`${kind}_id`] === document[`${kind}_id`]) ?? null;
            // The same content: our own change was saved before, and only its answer got lost.
            return theirs && JSON.stringify(theirs[kind]) === JSON.stringify(document) ? { item: theirs } : { theirs };
        }
    }

    // ---------------------------------------------------------- screen

    /**
     * `single` ignores the second click of a double click. It belongs on every button that can appear
     * under the pointer where another one just was, so that a double click never presses both.
     */
    const button = (text, onclick, { kind = 'secondary', name = null, single = false, ...more } = {}) =>
        el('button', {
            type: 'button', class: `btn btn-${kind}`, 'aria-label': name,
            onclick: (event) => { if (!single || event.detail < 2) onclick(); }, ...more,
        }, text);

    /** Replace what is in `parent`. Like the children of `el`, a missing one is left out. */
    const fill = (parent, ...children) => parent.replaceChildren(...children.flat().filter(Boolean));

    const field = (label, control, ...more) =>
        el('div', { class: 'mm-field' }, el('label', { for: control.id }, label), control, ...more);

    /** A list to choose from. `options` are [value, text]; without a value yet it says `prompt`. */
    function select(id, options, value, prompt, onchange) {
        const made = el('select', { id, class: 'select', onchange: () => onchange(made.value) },
            prompt && el('option', { value: '' }, prompt),
            options.map(([key, text]) => el('option', { value: key }, text)));
        made.value = value;
        if (made.selectedIndex < 0) made.value = '';
        return made;
    }

    /** Draw something anew and leave the keyboard where it was. Needs an ID on everything that can have the focus. */
    function keepFocus(draw) {
        const { id } = document.activeElement ?? {};
        draw();
        if (id && document.activeElement?.id !== id) document.getElementById(id)?.focus();
    }

    /** Ask a yes-or-no question. Escape and the focused button mean no. */
    function ask({ title, text, yes, no }) {
        return new Promise((resolve) => {
            const dialog = el('dialog', {
                class: 'mm-dialog', 'aria-labelledby': 'mm-dialog-title', 'aria-describedby': 'mm-dialog-text',
                onclose: () => { dialog.remove(); resolve(dialog.returnValue === 'yes'); },
            },
            el('h2', { id: 'mm-dialog-title' }, title),
            el('p', { id: 'mm-dialog-text' }, text),
            el('div', { class: 'mm-actions' },
                button(no, () => dialog.close('no'), { autofocus: true }),
                button(yes, () => dialog.close('yes'), { kind: 'primary' })));
            document.body.append(dialog);
            dialog.showModal();
        });
    }

    /**
     * One screen of a section at a time: the list, an editor, a run. `draw(body, screen)` fills it.
     * `screen.signal` aborts when it goes, and `screen.dirty` says whether it has unsaved changes.
     */
    function stage(view, page) {
        const status = el('p', { class: 'mm-status', role: 'status' });
        const body = el('div');
        view.append(status, body);
        let screen = null;
        let leaving = null;
        page.signal.addEventListener('abort', () => screen?.abort.abort());
        window.addEventListener('beforeunload', (event) => {
            if (screen?.dirty()) event.preventDefault();
        }, { signal: page.signal });

        /** False when the user wants to stay with the unsaved changes. */
        async function mayLeave() {
            if (!screen?.dirty()) return true;
            leaving ??= ask({
                title: 'Leave without saving?',
                text: 'Your changes are not saved. If you leave now, they are lost.',
                yes: 'Leave without saving', no: 'Keep editing',
            }).finally(() => { leaving = null; });
            return leaving;
        }

        async function show(draw) {
            if (!(await mayLeave())) return;
            const first = screen === null;
            screen?.abort.abort();
            const abort = new AbortController();
            screen = { abort, signal: abort.signal, dirty: () => false };
            const mine = screen;
            MultiMatrix.showProblem(null);
            status.textContent = '';
            body.replaceChildren();
            const drawn = draw(body, mine);
            // The button that led here is gone, so the keyboard and the screen reader start at the new heading.
            if (!first) body.querySelector('h2')?.focus();
            try {
                await drawn;
            } catch (error) {
                if (!mine.signal.aborted) MultiMatrix.showProblem(error);
            }
        }

        return { show, mayLeave, say: (text) => { status.textContent = text; } };
    }

    /** Two versions side by side: somebody else saved one while the user worked on the other. */
    const conflict = ({ what, theirs, onMine, onTheirs }) =>
        el('div', { class: 'mm-conflict', role: 'alert' },
            el('p', {}, theirs
                ? `Somebody else changed this ${what} meanwhile. Your version is still here, but it is not saved.`
                : `Somebody else deleted this ${what} meanwhile. Your version is still here, but it is not saved.`),
            theirs && el('p', {}, 'The saved version is now:'),
            theirs && el('ul', {}, theirs.map((line) => el('li', {}, line))),
            el('div', { class: 'mm-actions' },
                button(theirs ? 'Replace it with mine' : 'Save mine again', onMine, { id: 'mm-keep-mine' }),
                theirs && button('Drop mine and edit the saved one', onTheirs, { id: 'mm-take-theirs' })));

    const seconds = (milliseconds) => `${milliseconds / 1000} ${milliseconds === 1000 ? 'second' : 'seconds'}`;

    return {
        UNBLOCK, ask, button, conflict, explain, field, fill, keep, keepFocus, lost, newKey, note, pause, seconds, select, stage, untilAnswered, why,
    };
})();
window.multiMatrixWords = multiMatrixWords;
