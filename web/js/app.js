/**
 * OREI Matrix Control - Main Application
 * Initializes all components and handles app-level logic
 */

class MatrixApp {
    constructor() {
        this.components = {};
        this.ws = null;
        this._wsRouteSeq = 0;
        this._wsStatusSeq = 0;
        this._wsPowerSeq = 0;
        this._wsPortSeq = new Map();
        this._wsRouteAt = new Map();
        this._statusLoadId = 0;
        this._appliedStatusLoadId = 0;
    }

    /**
     * Initialize the application
     */
    async init() {
        Logger.info('OREI Matrix Control initializing...');

        // Load shared editor behavior without changing the baseline HTML shells.
        await import('./components/editor-shell.js');
        window.EditorShell.installSceneEditor(window.sceneEditor, state);

        // Importing old favorites changes the server, so offer it as a separate action.
        if (!localStorage.getItem('orei_phase7_migration_done') && localStorage.getItem('orei_favorites')) {
            const offer = document.getElementById('import-favorites-action');
            offer.hidden = false;
            const button = document.getElementById('import-favorites');
            button.addEventListener('click', async () => {
                button.disabled = true;
                try {
                    await this.migrateLocalStorageToServer();
                    offer.hidden = true;
                    await state.loadAllFavorites();
                    toast.success('Favorites imported');
                } catch {
                    toast.error('Import incomplete. Your local favorites are saved for another try.');
                } finally {
                    button.disabled = false;
                }
            });
        } else {
            this.finishLocalMigration();
        }

        // Initialize components first - renders UI immediately with default/cached state
        this.initComponents();

        // Setup event handlers
        this.setupEventHandlers();

        // Load UI Preferences & side navigation drawer
        if (window.sideNavDrawer) {
            await window.sideNavDrawer.init();
            this.applyUiPreferences(window.sideNavDrawer.preferences);
        }

        // Connect WebSocket for real-time updates
        this.connectWebSocket();

        // Load initial data in background - don't block UI rendering
        // Components will update automatically via state events when data arrives
        this.loadInitialData();

        Logger.info('OREI Matrix Control ready');
    }

    /**
     * Explicit, repeatable import. A partial failure must leave the original
     * intact and a retry must never toggle an existing favorite off.
     */
    async migrateLocalStorageToServer() {
        const raw = localStorage.getItem('orei_favorites');
        if (!raw) return;
        const favorites = JSON.parse(raw);
        const presets = favorites.presets ?? [];
        const profiles = favorites.scenes ?? [];
        if ((!Array.isArray(favorites.presets) && !Array.isArray(favorites.scenes))
            || !Array.isArray(presets) || !Array.isArray(profiles)
            || !presets.every(n => ['number', 'string'].includes(typeof n) && /^[1-8]$/.test(String(n)))
            || !profiles.every(id => typeof id === 'string' && id.length)) {
            throw new Error('Unrecognized favorites');
        }
        if (presets.length) {
            const result = await api.put('/api/device-settings/favorite-presets', {
                favorite_presets: presets.map(Number), merge: true,
            });
            if (!result?.success || !presets.every(n => result.data.favorite_presets.includes(Number(n)))) {
                throw new Error('Preset import unconfirmed');
            }
        }
        for (const id of new Set(profiles)) {
            const result = await api.setProfileFavorite(encodeURIComponent(id), true);
            if (!result?.success || result.data?.favorite !== true) throw new Error('Profile import unconfirmed');
        }
        if (localStorage.getItem('orei_favorites') !== raw) throw new Error('Favorites changed during import');
        localStorage.removeItem('orei_favorites');
        this.finishLocalMigration();
    }

    finishLocalMigration() {
        const migrationKey = 'orei_phase7_migration_done';
        if (localStorage.getItem(migrationKey)) return;
        // The server already has the default layout.
        localStorage.removeItem('orei_dashboard_config');
        localStorage.setItem(migrationKey, 'true');
    }

    /**
     * Initialize all UI components
     */
    initComponents() {
        // Dashboard Manager (must be early so widgets can register)
        if (window.dashboardManager) {
            window.dashboardManager.init();
        }

        
        // Quick Actions Drawer (deprecated - replaced by Settings Drawer in Phase 8)
        // this.components.quickActionsDrawer = new QuickActionsDrawer();
        // this.components.quickActionsDrawer.init();

        // Settings Drawer (Phase 8)
        this.components.settingsDrawer = window.settingsDrawer;
        
        // Route All Drawer
        this.components.routeAllDrawer = new RouteAllDrawer();
        this.components.routeAllDrawer.init();
        
        // Matrix grid
        this.components.matrixGrid = new MatrixGrid('matrix-grid');
        this.components.matrixGrid.init();
        
        // Input panel
        this.components.inputPanel = new InputPanel('inputs-list');
        this.components.inputPanel.init();
        
        // Output panel
        this.components.outputPanel = new OutputPanel('outputs-list');
        this.components.outputPanel.init();
        
        // Output settings modal
        window.outputSettingsModal = new OutputSettingsModal();
        
        // Input settings modal
        window.inputSettingsModal = new InputSettingsModal();
        
        // Scenes panel
        this.components.scenesPanel = new ScenesPanel('scenes-list');
        this.components.scenesPanel.init();
        
        // Settings panel
        this.components.settingsPanel = new SettingsPanel();
        this.components.settingsPanel.init();
    }

    /**
     * Setup global event handlers
     */
    setupEventHandlers() {
        // Triple 3-finger tap to enter kiosk mode
        this.setupKioskGesture();

        // Listen for UI Preference changes
        window.addEventListener('uiPreferencesChanged', (e) => {
            this.applyUiPreferences(e.detail);
        });
        
        // Connection status: the hub's WebSocket and the matrix link it reports
        state.on('wsConnection', () => this.updateConnectionStatus());
        state.on('matrixLink', () => this.updateConnectionStatus());
        state.on('connection', () => this.updateConnectionStatus());
        document.getElementById('matrix-wake').addEventListener('click', async (event) => {
            const button = event.currentTarget;
            button.disabled = true;
            try {
                const answer = await api.powerOn();
                if (answer?.success !== true) throw new Error('Wake not confirmed');
                await this.refresh();
            } catch {
                toast.error('Wake not confirmed. Check matrix power.');
            } finally {
                button.disabled = false;
            }
        });

        // Dynamic header title update
        state.on('info', (info) => {
            this.updateHeaderTitle(info);
        });

        // Horizontal swipe navigation setup
        this.setupSwipeGestures();

        // Recalculate slider translation position on window resize with dynamic slide centering
        window.addEventListener('resize', () => {
            const activeTab = state.ui.activeTab || 'matrix';
            const slider = document.querySelector('.sections-slider');
            const activeSection = document.getElementById(`${activeTab}-section`);
            if (slider && activeSection) {
                slider.style.transition = 'none'; // Prevent animation bounce during resize
                
                let translation = -activeSection.offsetLeft;
                const viewportWidth = slider.parentElement.clientWidth;
                const sectionWidth = activeSection.clientWidth;
                if (viewportWidth > sectionWidth) {
                    translation += (viewportWidth - sectionWidth) / 2;
                }
                slider.style.transform = `translateX(${translation}px)`;
                
                // Force a layout reflow before restoring CSS transition
                slider.offsetHeight;
                slider.style.transition = '';
            }
        });
    }

    /**
     * Setup double 2-finger tap gesture to enter kiosk mode
     * Uses 2 fingers with double tap to avoid conflict with debug panel's single 3-finger tap
     */
    setupKioskGesture() {
        const gesture = {
            tapCount: 0,
            lastTapTime: 0,
            TAP_TIMEOUT: 400,      // Max time between taps (ms)
            REQUIRED_FINGERS: 2,
            REQUIRED_TAPS: 2
        };

        document.addEventListener('touchstart', (e) => {
            // Only trigger on 2-finger touch
            if (e.touches.length !== gesture.REQUIRED_FINGERS) {
                return;
            }

            const now = Date.now();
            
            // Reset if too much time passed since last tap
            if (now - gesture.lastTapTime > gesture.TAP_TIMEOUT) {
                gesture.tapCount = 0;
            }

            gesture.tapCount++;
            gesture.lastTapTime = now;

            if (gesture.tapCount >= gesture.REQUIRED_TAPS) {
                gesture.tapCount = 0;
                toast.info('Entering kiosk mode...');
                setTimeout(() => {
                    window.location.href = '/kiosk';
                }, 300);
            }
        }, { passive: true });
    }

    /**
     * Switch active tab (mobile view)
     */
    switchTab(tab) {
        // Update tab buttons
        document.querySelectorAll('.tab-btn').forEach(btn => {
            const isActive = btn.dataset.tab === tab;
            btn.classList.toggle('active', isActive);
            btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
        });
        
        // Update sections active state and out-of-focus styling (adjacent cover flow)
        document.querySelectorAll('.section').forEach(section => {
            const isActive = section.id === `${tab}-section`;
            section.classList.toggle('active', isActive);
            section.classList.toggle('out-of-focus', !isActive);
        });

        // Scroll sections slider horizontally with dynamic slide centering on desktop
        const slider = document.querySelector('.sections-slider');
        const activeSection = document.getElementById(`${tab}-section`);
        if (slider && activeSection) {
            let translation = -activeSection.offsetLeft;
            const viewportWidth = slider.parentElement.clientWidth;
            const sectionWidth = activeSection.clientWidth;
            if (viewportWidth > sectionWidth) {
                translation += (viewportWidth - sectionWidth) / 2;
            }
            slider.style.transform = `translate3d(${translation}px, 0, 0)`;
        }
        
        state.setActiveTab(tab);
    }

    /**
     * Dynamically build tab buttons and reorder section elements in DOM based on UI preferences
     */
    applyUiPreferences(prefs) {
        this.preferences = prefs;
        
        const mobileContainer = document.querySelector('.mobile-tabs');
        const desktopContainer = document.querySelector('.desktop-tab-container');
        const slider = document.querySelector('.sections-slider');
        
        if (!prefs || !prefs.pinnedTabs || !prefs.tabOrder || !slider) return;

        // 1. Re-order standard section panel elements in DOM to match tabOrder
        prefs.tabOrder.forEach(tabId => {
            const sec = document.getElementById(`${tabId}-section`);
            if (sec) {
                slider.appendChild(sec);
            }
        });

        // Make sure the mobile widget container is always appended at the end
        const mobileWidgetSec = document.getElementById('mobile-widget-content');
        if (mobileWidgetSec) {
            slider.appendChild(mobileWidgetSec);
        }

        // 2. Render top (desktop) and bottom (mobile) tab buttons
        const specs = window.sideNavDrawer ? window.sideNavDrawer.getTabSpecs() : [];
        
        // Sort tab specs according to user's tabOrder
        const sortedSpecs = [...specs].sort((a, b) => {
            let idxA = prefs.tabOrder.indexOf(a.id);
            let idxB = prefs.tabOrder.indexOf(b.id);
            if (idxA === -1) idxA = 99;
            if (idxB === -1) idxB = 99;
            return idxA - idxB;
        });

        const activeTab = state.ui.activeTab || 'matrix';
        
        let mobileHtml = "";
        let desktopHtml = "";

        sortedSpecs.forEach(tab => {
            const isPinned = prefs.pinnedTabs.includes(tab.id);
            
            // Set hidden class in DOM on sections
            const sec = document.getElementById(`${tab.id}-section`);
            if (sec) {
                sec.classList.toggle('hidden', !isPinned);
            }

            if (!isPinned) return;

            const isActive = tab.id === activeTab;
            
            // Hide dashboard tab button dynamically if it is pinned but contains no widgets
            const isDashboardHidden = tab.id === 'dashboard' && window.dashboardManager && !window.dashboardManager.hasPinnedWidgets();
            const hideClass = isDashboardHidden ? 'hidden' : '';

            const btnMarkup = `
                <button class="tab-btn ${isActive ? 'active' : ''} ${hideClass}" data-tab="${tab.id}" role="tab" aria-selected="${isActive ? 'true' : 'false'}">
                    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        ${tab.icon}
                    </svg>
                    <span>${tab.name.split(' ')[0]}</span>
                </button>
            `;

            mobileHtml += btnMarkup;
            desktopHtml += btnMarkup;
        });

        if (mobileContainer) mobileContainer.innerHTML = mobileHtml;
        if (desktopContainer) desktopContainer.innerHTML = desktopHtml;

        // Re-attach click listeners to new tab buttons
        document.querySelectorAll('.tab-btn').forEach(btn => {
            btn.addEventListener('click', (e) => {
                const tab = e.currentTarget.dataset.tab;
                this.switchTab(tab);
            });
        });

        // Ensure we switch to a pinned tab if the active one was unpinned
        if (!prefs.pinnedTabs.includes(activeTab)) {
            const firstPinned = prefs.pinnedTabs.find(id => {
                if (id === 'dashboard') {
                    return window.dashboardManager && window.dashboardManager.hasPinnedWidgets();
                }
                return true;
            }) || 'matrix';
            this.switchTab(firstPinned);
        } else {
            this.switchTab(activeTab);
        }
    }

    /**
     * Setup touch swipe gesture handlers to navigate tabs
     */
    setupSwipeGestures() {
        const slider = document.querySelector('.sections-slider');
        if (!slider) return;

        let startX = 0;
        let startY = 0;
        let isSwiping = false;

        slider.addEventListener('touchstart', (e) => {
            // Ignore if multi-touch or initiated inside a horizontal scroll container
            if (e.touches.length !== 1 || e.target.closest('.matrix-container, .cec-actions, .presets-panel')) {
                return;
            }
            startX = e.touches[0].clientX;
            startY = e.touches[0].clientY;
            isSwiping = true;
        }, { passive: true });

        slider.addEventListener('touchend', (e) => {
            if (!isSwiping) return;
            isSwiping = false;

            const diffX = startX - e.changedTouches[0].clientX;
            const diffY = startY - e.changedTouches[0].clientY;

            // Verify swipe horizontal intent and minimum pixel travel (80px)
            if (Math.abs(diffX) > Math.abs(diffY) * 1.8 && Math.abs(diffX) > 80) {
                const tabButtons = Array.from(document.querySelectorAll('.tab-btn:not(.hidden)'));
                const currentActiveIndex = tabButtons.findIndex(btn => btn.classList.contains('active'));
                
                if (currentActiveIndex === -1) return;

                if (diffX > 0 && currentActiveIndex < tabButtons.length - 1) {
                    // Swiped left -> Switch to next tab
                    const nextTab = tabButtons[currentActiveIndex + 1].dataset.tab;
                    this.switchTab(nextTab);
                } else if (diffX < 0 && currentActiveIndex > 0) {
                    // Swiped right -> Switch to previous tab
                    const prevTab = tabButtons[currentActiveIndex - 1].dataset.tab;
                    this.switchTab(prevTab);
                }
            }
        }, { passive: true });
    }

    /**
     * Open modal
     */
    openModal(modal) {
        if (modal) {
            modal.setAttribute('aria-hidden', 'false');
        }
    }

    /**
     * Close modal
     */
    closeModal(modal) {
        if (modal) {
            modal.setAttribute('aria-hidden', 'true');
        }
    }

    /**
     * Connect to the hub's live event stream (docs/api/WEBSOCKET.md)
     */
    connectWebSocket() {
        this.ws = new MatrixWebSocket({
            onMessage: (msg) => this.handleWebSocketMessage(msg),
            onStatusChange: (connected) => state.setWsConnected(connected),
            onMatrixStatus: (link) => {
                const recovered = state.matrixLink?.connected === false && link?.connected === true;
                state.setMatrixLink(link);
                if (recovered && (!state.connected || state.ui.statusError)) this.ws.requestStatus();
            },
            // UI-03: the header shows the retry as its own state
            onReconnecting: () => this.updateConnectionStatus(),
            onError: (error) => console.error('WebSocket error:', error)
        });

        this.ws.connect();
    }

    /**
     * Handle one hub event ({type, data}; payloads in docs/api/WEBSOCKET.md).
     * Every change reaches every open page once, whoever made it (this page,
     * another client, the Remote, Home Assistant or the matrix's front panel).
     */
    handleWebSocketMessage(msg) {
        const { type, data } = msg;

        switch (type) {
            case 'status': {
                // Snapshot: sent after every (re)connect and in answer to get_status
                const seq = ++this._wsRouteSeq;
                this._wsStatusSeq = seq;
                const payload = data?.data || data || {};
                if (['on', 'off'].includes(payload.power)) this._wsPowerSeq = seq;
                if (Array.isArray(payload.inputs)) {
                    for (const input of payload.inputs) {
                        if (!state.inputs[input.number]) continue;
                        if (input.edid != null) this._wsPortSeq.set('edid:' + input.number, seq);
                        this._wsPortSeq.set('signal:' + input.number, seq);
                        this._wsPortSeq.set('input:' + input.number, seq);
                    }
                }
                if (Array.isArray(payload.outputs_detail)) {
                    for (const output of payload.outputs_detail) {
                        if (!state.outputs[output.number]) continue;
                        for (const field of ['muted', 'enabled', 'hdr', 'hdcp', 'scaler', 'arc']) {
                            if (output[field] !== undefined) this._wsPortSeq.set(field + ':' + output.number, seq);
                        }
                        if (output.connected !== undefined) this._wsPortSeq.set('display:' + output.number, seq);
                        if (output.connected !== undefined || output.cableConnected !== undefined) {
                            this._wsPortSeq.set('output:' + output.number, seq);
                        }
                    }
                }
                if (payload.routing && typeof payload.routing === 'object') {
                    Object.entries(payload.routing).forEach(([output, input]) => {
                        this._wsRouteAt.set(Number(output), { input, seq });
                    });
                }
                if (Array.isArray(payload.outputs)) {
                    payload.outputs.forEach((input, index) => {
                        this._wsRouteAt.set(index + 1, { input, seq });
                    });
                }
                state.applyStatus(data);
                break;
            }

            case 'routing_change':
                if (data?.output !== undefined && data?.input !== undefined) {
                    const seq = ++this._wsRouteSeq;
                    this._wsRouteAt.set(Number(data.output), { input: data.input, seq });
                }
                state.setRoute(data.output, data.input);
                break;

            case 'signal_change':
                if (state.inputs[data.input]) {
                    this._wsPortSeq.set('signal:' + data.input, ++this._wsRouteSeq);
                    state.inputs[data.input].signalActive = data.has_signal;
                    state.updateOutputSignals();
                    state.emit('inputs', state.inputs);
                }
                break;

            case 'connection_change':
                if (state.outputs[data.output]) this._wsPortSeq.set('display:' + data.output, ++this._wsRouteSeq);
                state.setOutputConnected(data.output, data.connected);
                break;

            case 'cable_change':
                if (data.type === 'input' && state.inputs[data.port]) {
                    this._wsPortSeq.set('input:' + data.port, ++this._wsRouteSeq);
                    state.inputs[data.port].cableConnected = data.connected;
                    state.emit('inputs', state.inputs);
                } else if (data.type === 'output' && state.outputs[data.port]) {
                    this._wsPortSeq.set('output:' + data.port, ++this._wsRouteSeq);
                    state.outputs[data.port].cableConnected = data.connected;
                    state.updateOutputSignals();
                }
                break;

            case 'audio_mute':
                this._wsPortSeq.set('muted:' + data.output, ++this._wsRouteSeq);
                state.setOutputMute(data.output, data.muted);
                break;

            case 'input_name_change':
                state.setInputName(data.input, data.name);
                break;

            case 'output_name_change':
                state.setOutputName(data.output, data.name);
                break;

            case 'device_settings':
            case 'device_settings_full':
                // Names, icons or colours saved on the hub
                state.loadDeviceSettings().catch(() => {});
                break;

            case 'preset_recall':
                // UI-04: the routing it changed arrives as routing_change events. No
                // refresh (it toasted "Refreshing..." / "Refreshed" on every open page);
                // the page that recalled the preset shows its own toast.
                break;

            case 'switch_failed':
            case 'switch_all_failed':
            case 'preset_recall_failed':
                // Nothing changed on the matrix; make sure this page shows what it has
                this.ws.requestStatus();
                break;

            case 'cec_command':
                this.handleCecCommand(data);
                break;

            // matrix_connection: handled by MatrixWebSocket (onMatrixStatus).
            case 'power_change':
                if (['on', 'off'].includes(data?.power)) {
                    this._wsPowerSeq = ++this._wsRouteSeq;
                    state.power = data.power;
                    this.updateConnectionStatus();
                }
                break;
        }
    }

    /**
     * Begin a REST status load scope (shared by loadInitialData and refresh).
     */
    beginStatusLoad() {
        return {
            loadId: ++this._statusLoadId,
            startSeq: this._wsRouteSeq
        };
    }

    /**
     * Overlay WebSocket routing updates received since scope.startSeq
     * onto both status.routing (map) and status.outputs (array) aliases.
     */
    mergeStatusWithWsRoutes(status, scope) {
        if (!status || !scope) {
            return status;
        }
        const wsOverrides = new Map();
        this._wsRouteAt.forEach((entry, output) => {
            if (entry.seq > scope.startSeq) {
                wsOverrides.set(output, entry.input);
            }
        });
        if (wsOverrides.size === 0) {
            return status;
        }
        const hasEnvelope = status.data && typeof status.data === 'object';
        const raw = hasEnvelope ? status.data : status;
        const mergedData = { ...raw };

        if (raw.routing && typeof raw.routing === 'object') {
            mergedData.routing = { ...raw.routing };
            wsOverrides.forEach((input, output) => {
                mergedData.routing[output] = input;
            });
        }

        if (Array.isArray(raw.outputs)) {
            mergedData.outputs = [...raw.outputs];
            wsOverrides.forEach((input, output) => {
                if (output >= 1 && output <= mergedData.outputs.length) {
                    mergedData.outputs[output - 1] = input;
                }
            });
        }

        return hasEnvelope ? { ...status, data: mergedData } : mergedData;
    }

    /**
     * Apply a resolved REST status payload unless superseded by a newer completed REST load,
     * preserving any WebSocket routing updates received while this load was in flight.
     */
    applyRestStatus(status, scope, inputStatus, outputStatus, info = null) {
        if (scope.loadId < this._appliedStatusLoadId) return;
        this._appliedStatusLoadId = scope.loadId;
        if (info) state.applyInfo(info);

        const merged = this.mergeStatusWithWsRoutes(status, scope);
        const data = merged?.data ?? merged;
        const hasRoutes = data?.outputs?.length || Object.keys(data?.routing ?? {}).length;
        if (!hasRoutes || merged.success === false || data.connected === false) {
            // A full WebSocket snapshot delivered during this load is still fresh.
            if (this._wsStatusSeq <= scope.startSeq) {
                state.markStatusUnavailable();
                toast.error(state.ui.statusError);
            }
            return;
        }
        const inputs = inputStatus?.success === false ? undefined : inputStatus?.data?.inputs ?? data.inputs;
        const outputs = outputStatus?.success === false ? undefined : outputStatus?.data?.outputs ?? data.outputs_detail;
        const partial = !Array.isArray(inputs) || !inputs.length || !Array.isArray(outputs) || !outputs.length;
        const power = this._wsPowerSeq > scope.startSeq ? state.power : data.power;
        const newer = key => this._wsPortSeq.get(key) > scope.startSeq;
        const currentInputs = Array.isArray(inputs) ? inputs.map(input => {
            const port = input.number;
            const current = state.inputs[port];
            if (!current) return input;
            const copy = { ...input };
            if (newer('edid:' + port)) copy.edid = current.edidMode;
            if (newer('signal:' + port)) copy.signalActive = current.signalActive;
            if (newer('input:' + port)) copy.cableConnected = current.cableConnected;
            return copy;
        }) : undefined;
        const currentOutputs = Array.isArray(outputs) ? outputs.map(output => {
            const port = output.number;
            const current = state.outputs[port];
            if (!current) return output;
            const copy = { ...output };
            const settings = { muted: 'audioMuted', enabled: 'enabled', hdr: 'hdrMode', hdcp: 'hdcpMode', scaler: 'scalerMode', arc: 'arcEnabled' };
            for (const [field, property] of Object.entries(settings)) {
                if (newer(field + ':' + port)) copy[field] = current[property];
            }
            if (newer('display:' + port)) copy.connected = current.displayConnected;
            if (newer('output:' + port)) copy.cableConnected = current.cableConnected;
            return copy;
        }) : undefined;
        state.applyStatus({ ...data, power, inputs: currentInputs, outputs_detail: currentOutputs }, { partial });
        if (partial) toast.error(state.ui.statusError);
        else if (state.power === 'off') toast.info('Matrix in standby');
        else if (state.ui.dataLoaded) toast.success('Refreshed');
    }

    /**
     * cec_command: the matrix accepted a CEC power command for a port
     * (docs/api/WEBSOCKET.md). UI-51: this is not the output's stream
     * (outputs[n].enabled, the matrix's own output on/off) and it is not
     * proof that the display or source changed power (CEC is one-way and the
     * device may ignore it), so it changes no port state. It is kept apart as
     * the last CEC power command per port (state.cecPowerCommands) and is not
     * shown yet: a visible indicator is an owner decision (D5).
     */
    handleCecCommand(data) {
        const { type, port, command } = data || {};
        if ((type !== 'input' && type !== 'output') || (command !== 'power_on' && command !== 'power_off')) return;
        state.recordCecPowerCommand(type, Number(port), command);
    }

    /**
     * Header status: green only while the hub's WebSocket is up AND the hub
     * reports the matrix reachable. The tooltip says which one is missing.
     * UI-03 / UI-29: while the WebSocket is down and the client is retrying, the
     * pill shows a distinct "reconnecting" state (standby colour) instead of the
     * red "disconnected" one.
     */
    updateConnectionStatus() {
        const titleEl = document.getElementById('header-title-text');
        if (!titleEl) return;
        const matrix = state.matrixLink;
        const matrixUp = state.connected && matrix?.connected !== false && !state.ui.statusError;
        const standby = state.power === 'off' && state.connected && matrix?.connected !== false;
        const note = document.getElementById('matrix-status-note');
        note.textContent = state.ui.statusError || (standby ? 'Standby' : '');
        note.hidden = !note.textContent;
        document.getElementById('matrix-wake-action').hidden = !standby;
        const connected = state.wsConnected && matrixUp;
        const reconnecting = !state.wsConnected && this.ws?.status === 'reconnecting';
        titleEl.classList.toggle('connected', connected);
        titleEl.classList.toggle('reconnecting', reconnecting);
        titleEl.classList.toggle('disconnected', !connected && !reconnecting);
        if (!state.wsConnected) {
            titleEl.title = 'Disconnected from the hub (reconnecting)';
        } else if (!matrixUp) {
            titleEl.title = state.ui.statusError || `Matrix not reachable (${matrix?.state || 'unknown'})`;
        } else {
            titleEl.title = 'Connected';
        }
    }

    /**
     * Update header title based on matrix model name dynamically
     */
    updateHeaderTitle(info) {
        const titleEl = document.getElementById('header-title-text');
        if (titleEl && info) {
            if (info.connected && info.model) {
                titleEl.textContent = info.model;
            } else {
                titleEl.textContent = 'HDMI Matrix';
            }
        }
    }

    /**
     * Load initial data from API
     */
    async loadInitialData() {
        state.setLoading(true);
        
        try {
            // Load info and status in parallel
            // UI-27: profiles and CEC macros come from their own routes (the
            // Profiles tab read /api/v2/scenes with the wrong response path, and
            // nothing loaded state.profiles / state.cecMacros).
            const statusScope = this.beginStatusLoad();
            const [info, status, , inputStatus, outputStatus] = await Promise.all([
                api.getInfo().catch(() => null),
                api.getStatus().catch(() => null),
                state.loadProfiles().catch(() => []),
                api.getInputStatus().catch(() => null),
                api.getOutputStatus().catch(() => null),
                state.loadDeviceSettings().catch(() => false),
                state.loadSystemShortcuts().catch(() => []),
                state.loadCecMacros().catch(() => [])
            ]);

            this.applyRestStatus(status, statusScope, inputStatus, outputStatus, info);

            // Phase 7: Load server-backed favorites and dashboard
            await Promise.all([
                state.loadAllFavorites().catch(() => {}),
                state.loadDashboardLayout().catch(() => {}),
                state.loadDashboardPresets().catch(() => {})
            ]);

            // Phase 8: Load unified scenes and system actions
            await Promise.all([
                state.loadPhase8Scenes().catch(() => {}),
                state.loadSystemActions().catch(() => {})
            ]);

            state.ui.dataLoaded = true;
        } catch (error) {
            console.error('Failed to load initial data:', error);
            state.markStatusUnavailable();
            toast.error(state.ui.statusError);
        } finally {
            state.setLoading(false);
        }
    }
    
    /**
     * Refresh all data
     */
    async refresh() {
        toast.info('Refreshing...');
        const statusScope = this.beginStatusLoad();
        
        try {
            const [status, , inputStatus, outputStatus] = await Promise.all([
                api.getStatus().catch(e => {
                    console.warn('Status refresh failed:', e);
                    return null;
                }),
                state.loadProfiles().catch(() => []), // UI-27 (cleared the Profiles tab before)
                api.getInputStatus().catch(() => null),
                api.getOutputStatus().catch(() => null)
            ]);

            this.applyRestStatus(status, statusScope, inputStatus, outputStatus);
        } catch (error) {
            console.error('Refresh failed:', error);
            state.markStatusUnavailable();
            toast.error(state.ui.statusError);
        }
    }
}

// Initialize app when DOM is ready
document.addEventListener('DOMContentLoaded', () => {
    window.app = new MatrixApp();
    window.app.init();
});
