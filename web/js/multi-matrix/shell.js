/**
 * The frame of the "All matrices" page: the sections, the current one, and errors.
 *
 * A section registers itself: MultiMatrix.section('scenes', 'Scenes', async (view, page) => leave).
 * `view` is its empty element, `page.signal` aborts when the user leaves, and the returned function,
 * if there is one, may return false to stay, for example with unsaved changes.
 */
const MultiMatrix = (() => {
    const sections = new Map();
    let current = null;
    let page = null;
    let leave = null;
    let problemRevision = 0;

    /** Build an element. Text always goes in as text, so a name can never become markup. */
    function el(tag, attributes = {}, ...children) {
        const made = document.createElement(tag);
        for (const [name, value] of Object.entries(attributes)) {
            if (name.startsWith('on')) made.addEventListener(name.slice(2), value);
            else if (name in made && typeof value !== 'string') made[name] = value;
            else if (value !== null && value !== undefined) made.setAttribute(name, value);
        }
        made.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
        return made;
    }

    function showProblem(error) {
        problemRevision++;
        const box = document.getElementById('mm-problem');
        box.textContent = error ? error.message || String(error) : '';
        box.hidden = !error;
    }

    /** Release the listener as soon as each wait ends, even on a screen left open for days. */
    function pause(milliseconds, signal) {
        if (signal.aborted) return Promise.resolve();
        return new Promise((resolve) => {
            const finish = () => {
                clearTimeout(timer);
                signal.removeEventListener('abort', finish);
                resolve();
            };
            const timer = setTimeout(finish, milliseconds);
            signal.addEventListener('abort', finish, { once: true });
        });
    }

    /** Run `work` now and every `seconds` until the user leaves the section. Never twice at a time. */
    async function repeat(seconds, signal, work) {
        while (!signal.aborted) {
            const revision = problemRevision;
            try {
                await work();
                // A slower poll cannot dismiss an error reported while it was pending.
                if (!signal.aborted && revision === problemRevision) showProblem(null);
            } catch (error) {
                if (!signal.aborted) showProblem(error);
            }
            await pause(seconds * 1000, signal);
        }
    }

    async function open(name) {
        if (name === current) return;
        if (leave && (await leave()) === false) {
            window.history.replaceState(null, '', `#${current}`);
            return;
        }
        page?.abort();
        page = new AbortController();
        const { signal } = page;
        current = name;
        leave = null;
        showProblem(null);
        for (const link of document.querySelectorAll('#mm-tabs a')) {
            if (link.hash === `#${name}`) link.setAttribute('aria-current', 'page');
            else link.removeAttribute('aria-current');
        }
        const view = el('section', { 'aria-label': sections.get(name).title });
        document.getElementById('mm-view').replaceChildren(view);
        try {
            const left = await sections.get(name).show(view, { signal });
            if (!signal.aborted) leave = left || null;
        } catch (error) {
            if (!signal.aborted) showProblem(error);
        }
    }

    const wanted = () => {
        const name = window.location.hash.slice(1);
        return sections.has(name) ? name : 'devices';
    };

    function skipToView(event) {
        event.preventDefault();
        document.getElementById('mm-view').focus();
    }

    async function start() {
        // theme-drawer.js applies the user's colours, but this page has no button for its drawer.
        for (const part of document.querySelectorAll('.theme-drawer, .theme-drawer-backdrop')) part.remove();
        const view = document.getElementById('mm-view');
        // Preserve the requested section during connection and retries, too.
        document.querySelector('a[href="#mm-view"]').addEventListener('click', skipToView);
        view.replaceChildren(el('p', { role: 'status' }, 'Connecting to the hub…'));
        showProblem(null);
        try {
            const state = await multiMatrixApi.state();
            view.replaceChildren();
            if (!state.running) {
                showProblem(new Error(state.enabled
                    ? 'Control of several matrices did not start. The log of the hub says why.'
                    : 'Control of several matrices is off. Set MULTI_MATRIX_ENABLED to true and restart the hub.'));
                return;
            }
            MultiMatrix.models = state.models;
        } catch (error) {
            showProblem(error);
            view.replaceChildren(el('button', { type: 'button', class: 'btn btn-secondary', onclick: start }, 'Try again'));
            return;
        }
        document.getElementById('mm-tabs').replaceChildren(
            ...[...sections].map(([name, { title }]) => el('li', {}, el('a', { href: `#${name}` }, title))),
        );
        window.addEventListener('hashchange', () => open(wanted()));
        await open(wanted());
    }

    return {
        models: {},
        el,
        pause,
        repeat,
        showProblem,
        start,
        section: (name, title, show) => sections.set(name, { title, show }),
    };
})();
window.MultiMatrix = MultiMatrix;
