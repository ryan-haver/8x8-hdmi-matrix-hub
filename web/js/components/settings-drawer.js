/**
 * OREI Matrix Control - Settings Drawer Component (Phase 8)
 * Unified tabbed drawer replacing Quick Actions drawer.
 * Tabs: Profiles | Scenes | System
 */

class SettingsDrawer {
    constructor() {
        this.isOpen = false;
        this.container = null;
        this.backdrop = null;
        this.activeTab = 'profiles';

        // Subscribe to state changes
        state.on('profiles', () => this.render());
        state.on('phase8Scenes', () => this.render());
        state.on('systemActions', () => this.render());
        state.on('favorites', () => this.render());

        // Create drawer elements
        this.createDrawer();
        this.registerWithOverlayManager();
    }

    registerWithOverlayManager() {
        if (window.overlayManager) {
            window.overlayManager.register('settings-drawer', {
                open: (tab) => this.open(tab),
                close: () => this.close(),
                isOpen: () => this.isOpen
            });
        }
    }

    createDrawer() {
        // Create backdrop
        this.backdrop = document.createElement('div');
        this.backdrop.className = 'drawer-backdrop';
        this.backdrop.addEventListener('click', () => this.close());
        document.body.appendChild(this.backdrop);

        // Create drawer container
        this.container = document.createElement('div');
        this.container.className = 'settings-drawer';
        this.container.id = 'settings-drawer';
        this.container.innerHTML = `
            <div class="drawer-header">
                <h2 class="drawer-title">
                    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/>
                    </svg>
                    Settings
                </h2>
                <button class="btn-icon drawer-close-btn" aria-label="Close" title="Close">
                    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
                    </svg>
                </button>
            </div>
            <div class="drawer-tabs">
                <button class="drawer-tab-btn active" data-tab="profiles">
                    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <circle cx="12" cy="12" r="10"/><polygon points="10 8 16 12 10 16 10 8"/>
                    </svg>
                    Profiles
                </button>
                <button class="drawer-tab-btn" data-tab="scenes">
                    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <rect x="3" y="3" width="18" height="18" rx="2"/><line x1="9" y1="3" x2="9" y2="21"/><line x1="15" y1="3" x2="15" y2="21"/>
                    </svg>
                    Scenes
                </button>
                <button class="drawer-tab-btn" data-tab="system">
                    <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>
                    </svg>
                    System
                </button>
            </div>
            <div class="drawer-content" id="settings-drawer-content">
                <!-- Tab content rendered dynamically -->
            </div>
        `;

        // Tab switching
        this.container.querySelectorAll('.drawer-tab-btn').forEach(btn => {
            btn.addEventListener('click', () => {
                this.activeTab = btn.dataset.tab;
                this.container.querySelectorAll('.drawer-tab-btn').forEach(b => b.classList.toggle('active', b === btn));
                // Sync hash
                window.history.replaceState(null, '', `#settings/${this.activeTab}`);
                this.render();
            });
        });

        // Close button
        this.container.querySelector('.drawer-close-btn').addEventListener('click', () => this.close());

        document.body.appendChild(this.container);
    }

    open(tab = null) {
        if (window.overlayManager) {
            window.overlayManager.onOpen('settings-drawer');
        }
        this.isOpen = true;
        this.container.classList.add('open');
        this.backdrop.classList.add('open');
        document.body.style.overflow = 'hidden';
        if (tab && ['profiles', 'scenes', 'system'].includes(tab)) {
            this.activeTab = tab;
        }
        // UI-30: highlight the tab that is shown (it stayed on Profiles)
        this.container.querySelectorAll('.drawer-tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === this.activeTab));
        // Sync hash with active tab
        if (window.location.hash !== `#settings/${this.activeTab}`) {
            window.history.replaceState(null, '', `#settings/${this.activeTab}`);
        }
        this.render();
    }

    close() {
        if (window.overlayManager) {
            window.overlayManager.onClose('settings-drawer');
        }
        this.isOpen = false;
        this.container.classList.remove('open');
        this.backdrop.classList.remove('open');
        document.body.style.overflow = '';
        // Clear hash when drawer closes (only if hash belongs to settings-drawer tabs)
        const currentTab = window.location.hash.replace('#settings/', '').trim().toLowerCase();
        if (window.location.hash.startsWith('#settings/') && ['profiles', 'scenes', 'system', ''].includes(currentTab)) {
            window.history.replaceState(null, '', window.location.pathname + window.location.search);
        }
    }

    toggle(tab = null) {
        if (this.isOpen) this.close();
        else this.open(tab);
    }

    /**
     * Initialize hash-based routing. Opens drawer when URL hash matches #settings/*.
     */
    initHashRouting() {
        const delegatedSections = ['general', 'hardware', 'interface', 'theme', 'integrations', 'shortcuts'];
        window.addEventListener('hashchange', () => {
            const hash = window.location.hash;
            if (hash.startsWith('#settings/')) {
                const tab = hash.replace('#settings/', '').trim().toLowerCase();
                if (delegatedSections.includes(tab)) {
                    if (window.unifiedSettings && typeof window.unifiedSettings.open === 'function') {
                        window.unifiedSettings.open(tab);
                    } else {
                        const overlayName = `${tab}-drawer`;
                        const reg = window.overlayManager?.overlays?.get(overlayName);
                        const globalDrawer = window[`${tab}Drawer`];
                        if (reg && typeof reg.open === 'function') {
                            reg.open();
                        } else if (globalDrawer && typeof globalDrawer.open === 'function') {
                            globalDrawer.open();
                        } else if (window.overlayManager) {
                            window.overlayManager.onOpen(overlayName);
                        }
                        if (window.location.hash !== `#settings/${tab}`) {
                            window.history.replaceState(null, '', `#settings/${tab}`);
                        }
                    }
                } else {
                    this.open(tab);
                }
            } else if (this.isOpen) {
                this.close();
            }
        });
        // Check initial hash
        const hash = window.location.hash;
        if (hash.startsWith('#settings/')) {
            const tab = hash.replace('#settings/', '').trim().toLowerCase();
            if (['profiles', 'scenes', 'system'].includes(tab)) {
                this.activeTab = tab;
            }
        }
    }

    render() {
        if (!this.isOpen) return;
        const content = this.container.querySelector('#settings-drawer-content');
        if (!content) return;

        switch (this.activeTab) {
            case 'profiles': content.innerHTML = this.renderProfilesTab(); break;
            case 'scenes': content.innerHTML = this.renderScenesTab(); break;
            case 'system': content.innerHTML = this.renderSystemTab(); break;
        }

        this.attachEventListeners(content);
    }

    // UI-49 (owner decision 2026-09-27): the lists had no CSS at all. Items use the
    // Profiles tab's card classes (scene-card, scene-icon, scene-info / scene-name /
    // scene-outputs, scene-actions) in a card-list, so each is one card row.
    renderProfilesTab() {
        const profiles = state.profiles || [];
        if (profiles.length === 0) {
            return `<div class="drawer-empty">
                <p>No profiles yet. Create one in the Profiles panel.</p>
            </div>`;
        }

        let html = `<div class="drawer-section-title">All Profiles</div>
            <div class="settings-list card-list">`;

        profiles.forEach(profile => {
            const isProtected = profile.password_protected;
            const isFavorite = state.favoriteProfiles?.some(p => p.id === profile.id);
            html += `
                <div class="settings-list-item scene-card" data-profile-id="${Helpers.escapeHtml(profile.id)}">
                    <div class="item-info scene-info">
                        ${isProtected ? `<svg class="icon item-lock" aria-label="Passcode protected" role="img" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>
                        </svg>` : ''}
                        <span class="item-name scene-name">${Helpers.escapeHtml(profile.name || profile.id)}</span>
                    </div>
                    <div class="item-actions scene-actions">
                        <button class="btn-icon execute-profile-btn" data-id="${Helpers.escapeHtml(profile.id)}" title="Execute">
                            <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <polygon points="5 3 19 12 5 21 5 3"/>
                            </svg>
                        </button>
                        <button class="btn-icon toggle-fav-btn ${isFavorite ? 'active' : ''}" data-id="${Helpers.escapeHtml(profile.id)}" title="${isFavorite ? 'Remove from favorites' : 'Add to favorites'}">
                            <svg class="icon" viewBox="0 0 24 24" fill="${isFavorite ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="2">
                                <polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/>
                            </svg>
                        </button>
                    </div>
                </div>`;
        });

        html += `</div>`;
        return html;
    }

    renderScenesTab() {
        const scenes = state.phase8Scenes || [];
        if (scenes.length === 0) {
            return `<div class="drawer-empty">
                <p>No scenes yet.</p>
                <button class="btn btn-primary create-scene-btn">Create Scene</button>
            </div>`;
        }

        let html = `<div class="drawer-section-title">All Scenes
            <button class="btn btn-sm btn-primary create-scene-btn">+ New</button>
        </div>
            <div class="settings-list card-list">`;

        scenes.forEach(scene => {
            const isProtected = scene.password_protected;
            const stepCount = scene.steps?.length || 0;
            html += `
                <div class="settings-list-item scene-card" data-scene-id="${Helpers.escapeHtml(scene.id)}">
                    <div class="item-info scene-info">
                        ${isProtected ? `<svg class="icon item-lock" aria-label="Passcode protected" role="img" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>
                        </svg>` : ''}
                        <span class="item-name scene-name">${Helpers.escapeHtml(scene.name)}</span>
                        <span class="item-meta scene-outputs">${stepCount} step${stepCount !== 1 ? 's' : ''}</span>
                    </div>
                    <div class="item-actions scene-actions">
                        <button class="btn-icon execute-scene-btn" data-id="${Helpers.escapeHtml(scene.id)}" title="Execute">
                            <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <polygon points="5 3 19 12 5 21 5 3"/>
                            </svg>
                        </button>
                        <button class="btn-icon edit-scene-btn" data-id="${Helpers.escapeHtml(scene.id)}" title="Edit">
                            <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>
                            </svg>
                        </button>
                        <button class="btn-icon delete-scene-btn" data-id="${Helpers.escapeHtml(scene.id)}" title="Delete">
                            <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                <polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>
                            </svg>
                        </button>
                    </div>
                </div>`;
        });

        html += `</div>`;
        return html;
    }

    renderSystemTab() {
        const actions = state.systemActions || [];
        if (actions.length === 0) {
            return `<div class="drawer-empty">
                <p>No system actions available.</p>
            </div>`;
        }

        // Group by category for better organization
        const groups = {
            routing: [],
            presets: [],
            system: [],
            other: [],
        };
        actions.forEach(action => {
            const cat = action.category || 'other';
            if (groups[cat]) groups[cat].push(action);
            else groups.other.push(action);
        });

        const categoryLabels = {
            routing: 'Routing Templates',
            presets: 'Hardware Presets',
            system: 'System Settings',
            other: 'Other',
        };

        let html = '';
        for (const [cat, items] of Object.entries(groups)) {
            if (items.length === 0) continue;
            html += `
                <div class="drawer-section">
                    <h4 class="drawer-section-title">${categoryLabels[cat]}</h4>
                    <div class="settings-list card-list">`;
            items.forEach(action => {
                html += `
                    <div class="settings-list-item scene-card" data-action-key="${Helpers.escapeHtml(action.key)}">
                        <div class="item-icon scene-icon">${Helpers.escapeHtml(action.icon || '⚡')}</div>
                        <div class="item-info scene-info">
                            <span class="item-name scene-name">${Helpers.escapeHtml(action.label || action.key)}</span>
                        </div>
                        <div class="item-actions scene-actions">
                            <button class="btn-icon execute-action-btn" data-key="${Helpers.escapeHtml(action.key)}" title="Execute">
                                <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                                    <polygon points="5 3 19 12 5 21 5 3"/>
                                </svg>
                            </button>
                        </div>
                    </div>`;
            });
            html += `</div></div>`;
        }

        // Help text at bottom
        html += `
            <div class="drawer-section">
                <p class="section-help">
                    System Actions can be added as steps inside Scenes.
                    Use the Scenes tab to create combined automations.
                </p>
            </div>`;
        return html;
    }

    attachEventListeners(content) {
        // Profile execute (UI-01 passcode prompt, VAL-11 partial result)
        content.querySelectorAll('.execute-profile-btn').forEach(btn => {
            btn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const id = btn.dataset.id;
                const profile = (state.profiles || []).find(p => p.id === id);
                await window.RunAction.runProfileOrScene('profile', id, {
                    name: profile?.name,
                    successMessage: 'Profile executed',
                });
            });
        });

        // Profile favorite toggle
        content.querySelectorAll('.toggle-fav-btn').forEach(btn => {
            btn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const id = btn.dataset.id;
                await window.api.toggleProfileFavorite(id);
                state.loadAllFavorites();
            });
        });

        // Scene execute (UI-01 passcode prompt, VAL-11 partial result)
        content.querySelectorAll('.execute-scene-btn').forEach(btn => {
            btn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const id = btn.dataset.id;
                const scene = (state.phase8Scenes || []).find(s => s.id === id);
                await window.RunAction.runProfileOrScene('scene', id, {
                    name: scene?.name,
                    successMessage: 'Scene executed',
                });
            });
        });

        // Scene edit
        content.querySelectorAll('.edit-scene-btn').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const id = btn.dataset.id;
                if (window.sceneEditor) {
                    window.sceneEditor.open(id);
                }
            });
        });

        // Scene delete
        content.querySelectorAll('.delete-scene-btn').forEach(btn => {
            btn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const id = btn.dataset.id;
                if (!confirm('Delete this scene?')) return;
                const name = (state.phase8Scenes || []).find(s => s.id === id)?.name || 'this scene';
                try {
                    const deleted = await RunAction.deleteWithPasscode(name, body => api.deleteScene(id, body));
                    if (!deleted) return;  // the passcode prompt was cancelled
                    state.loadPhase8Scenes();
                    toast.success('Scene deleted');
                } catch (error) {
                    toast.error(`Failed to delete scene: ${error.message}`);
                }
            });
        });

        // Create scene
        content.querySelectorAll('.create-scene-btn').forEach(btn => {
            btn.addEventListener('click', () => {
                if (window.sceneEditor) {
                    window.sceneEditor.open(null);
                }
            });
        });

        // System action execute
        content.querySelectorAll('.execute-action-btn').forEach(btn => {
            btn.addEventListener('click', async (e) => {
                e.stopPropagation();
                const key = btn.dataset.key;
                try {
                    await api.executeSystemAction(key);
                    toast.success('Action executed');
                } catch (err) {
                    toast.error('Failed to execute action');
                }
            });
        });
    }
}

// Create global instance
window.settingsDrawer = new SettingsDrawer();
window.settingsDrawer.initHashRouting();
