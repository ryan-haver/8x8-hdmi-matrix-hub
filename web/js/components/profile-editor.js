/**
 * OREI Matrix Control - Profile Editor Component
 * 
 * Provides a modal interface for creating and editing profiles:
 * - Create new profiles from current routing
 * - Edit existing profiles (name, icon, macros)
 * - Assign macros to profiles
 * - Configure power-on/power-off macros
 * - Quick access to CEC configuration
 */

class ProfileEditor {
    constructor() {
        this.modal = null;
        this.currentProfile = null;
        this.isEditing = false;
        this.availableMacros = null;
        this.createModal();
    }

    /**
     * Icon options for profiles
     */
    static get ICONS() {
        return [
            '📺', '🎬', '🎮', '🎵', '🏠', '💼', '🌙', '☀️', 
            '📽️', '🕹️', '🎧', '📻', '🖥️', '💡', '🔊', '⚡'
        ];
    }

    /**
     * Create the modal DOM
     */
    createModal() {
        this.modal = document.createElement('div');
        this.modal.id = 'profile-editor-modal';
        this.modal.className = 'settings-modal-overlay';
        this.modal.setAttribute('aria-hidden', 'true');
        
        this.modal.innerHTML = `
            <div class="settings-modal profile-editor-modal">
                <div class="settings-modal-header">
                    <h3>
                        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <polygon points="23 7 16 12 23 17 23 7"/>
                            <rect x="1" y="5" width="15" height="14" rx="2" ry="2"/>
                        </svg>
                        <span id="profile-editor-title">New Profile</span>
                    </h3>
                    <button class="modal-close-btn" title="Close">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <line x1="18" y1="6" x2="6" y2="18"/>
                            <line x1="6" y1="6" x2="18" y2="18"/>
                        </svg>
                    </button>
                </div>
                <div class="settings-modal-body profile-editor-body">
                    <div class="profile-form">
                        <!-- Basic Info Section -->
                        <div class="form-section">
                            <label class="section-label">
                                <span class="section-icon">1</span>
                                Profile Details
                            </label>
                            <p class="section-help">Give your profile a name and icon for easy identification.</p>
                            <div class="form-row icon-name-row">
                                <div class="form-group icon-picker">
                                    <label>Icon</label>
                                    <div class="icon-options" id="profile-icon-options"></div>
                                </div>
                                <div class="form-group flex-grow">
                                    <label for="profile-name">Name <span class="required">*</span></label>
                                    <input type="text" id="profile-name" class="input" placeholder="e.g., Movie Night, Gaming, Work" maxlength="50">
                                </div>
                            </div>
                        </div>
                        
                        <!-- Routing Summary Section -->
                        <div class="form-section">
                            <label class="section-label">
                                <span class="section-icon">2</span>
                                Quick Access
                            </label>
                            <p class="section-help">Control where this profile appears for quick access.</p>
                            <div class="quick-access-toggles">
                                <label class="toggle-label">
                                    <input type="checkbox" id="profile-quick-actions" />
                                    <span class="toggle-label-text">Show in Quick Actions</span>
                                </label>
                                <label class="toggle-label">
                                    <input type="checkbox" id="profile-dashboard" />
                                    <span class="toggle-label-text">Show on Dashboard</span>
                                </label>
                            </div>
                        </div>

                        <!-- Routing Summary Section -->
                        <div class="form-section">
                            <label class="section-label">
                                <span class="section-icon">3</span>
                                Routing Configuration
                            </label>
                            <div class="routing-summary" id="profile-routing-summary">
                                <p class="section-help">
                                    <strong>The current matrix routing will be saved with this profile.</strong><br>
                                    Set up your desired input→output routing on the Matrix page first, then create the profile.
                                </p>
                            </div>
                            <div class="routing-preview" id="profile-routing-preview">
                                <!-- Routing preview will be rendered here -->
                            </div>
                        </div>
                        
                        <!-- Macro Assignment Section -->
                        <div class="form-section">
                            <label class="section-label">
                                <span class="section-icon">4</span>
                                Quick-Action Macros
                                <span class="optional-badge">Optional</span>
                            </label>
                            <p class="section-help">Select macros to show as quick-action buttons when this profile is active. These provide one-tap access to common CEC commands.</p>
                            <div class="macro-assignment" id="profile-macro-list">
                                <p class="empty-message">Loading macros...</p>
                            </div>
                        </div>
                        
                        <!-- Power Macros Section -->
                        <div class="form-section">
                            <label class="section-label">
                                <span class="section-icon">5</span>
                                Automation
                                <span class="optional-badge">Optional</span>
                            </label>
                            <p class="section-help">Automatically run a macro when activating or switching away from this profile. Useful for powering on/off devices.</p>
                            <div class="power-macros">
                                <div class="form-group">
                                    <label for="profile-power-on-macro">
                                        <span class="macro-label-icon">▶</span> On Activate
                                    </label>
                                    <select id="profile-power-on-macro" class="input">
                                        <option value="">None</option>
                                    </select>
                                    <span class="help-text">Runs automatically when this profile is recalled</span>
                                </div>
                                <div class="form-group">
                                    <label for="profile-power-off-macro">
                                        <span class="macro-label-icon">⏹</span> On Deactivate
                                    </label>
                                    <select id="profile-power-off-macro" class="input">
                                        <option value="">None</option>
                                    </select>
                                    <span class="help-text">Runs when switching to another profile</span>
                                </div>
                                <!-- UI-45 (owner decision 2026-09-27): the CEC targets of this profile; hidden for a new profile -->
                                <div class="form-group" id="cec-config-section">
                                    <label for="open-cec-config-btn">
                                        <span class="macro-label-icon">📺</span> CEC Targets
                                    </label>
                                    <button type="button" class="btn btn-sm btn-secondary" id="open-cec-config-btn">CEC</button>
                                    <span class="help-text">Which devices the CEC remote controls while this profile is active</span>
                                </div>
                            </div>
                        </div>

                        <!-- Password Protection Section (Phase 8) -->
                        <div class="form-section" id="password-protection-section">
                            <label class="section-label">
                                <span class="section-icon">6</span>
                                Password Protection
                                <span class="optional-badge">Optional</span>
                            </label>
                            <p class="section-help">Require a passcode to execute this profile.</p>
                            <div class="password-protection-toggle">
                                <label class="toggle-label">
                                    <input type="checkbox" id="profile-password-protected" />
                                    <span class="toggle-label-text">Password Protect</span>
                                </label>
                            </div>
                            <div class="password-fields" id="profile-password-fields" style="display:none;">
                                <div class="form-group">
                                    <label for="profile-passcode">Passcode (4-8 digits)</label>
                                    <input type="password" id="profile-passcode" class="input" maxlength="8" placeholder="1234">
                                </div>
                                <div class="form-group">
                                    <label for="profile-passcode-confirm">Confirm Passcode</label>
                                    <input type="password" id="profile-passcode-confirm" class="input" maxlength="8" placeholder="1234">
                                </div>
                            </div>
                        </div>

                        <!-- Execution Log Section (Phase 8) -->
                        <div class="form-section" id="execution-log-section">
                            <label class="section-label">
                                <span class="section-icon">7</span>
                                Execution History
                                <span class="optional-badge">Last 7 days</span>
                            </label>
                            <p class="section-help">Recent executions of this profile (including from Scenes).</p>
                            <div class="execution-log-list" id="profile-execution-log">
                                <p class="empty-hint">Loading execution history...</p>
                            </div>
                        </div>
                    </div>
                </div>
                <div class="settings-modal-footer profile-editor-footer">
                    <button class="btn btn-danger" id="delete-profile-btn" style="display: none;">
                        <svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <polyline points="3 6 5 6 21 6"/>
                            <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>
                        </svg>
                        Delete
                    </button>
                    <div class="action-spacer"></div>
                    <button class="btn btn-secondary" id="cancel-profile-btn">Cancel</button>
                    <button class="btn btn-primary" id="save-profile-btn">Save Profile</button>
                </div>
            </div>
        `;
        
        document.body.appendChild(this.modal);
        this.attachEventListeners();
        this.renderIconPicker();
    }

    /**
     * Attach event listeners
     */
    attachEventListeners() {
        // Close button
        this.modal.querySelector('.modal-close-btn').addEventListener('click', () => this.close());
        
        // Click outside to close
        this.modal.addEventListener('click', (e) => {
            if (e.target === this.modal) this.close();
        });
        
        // Cancel button
        this.modal.querySelector('#cancel-profile-btn').addEventListener('click', () => this.close());
        
        // Save button
        this.modal.querySelector('#save-profile-btn').addEventListener('click', () => this.save());
        
        // Delete button
        this.modal.querySelector('#delete-profile-btn').addEventListener('click', () => this.delete());

        // Quick access toggles (Phase 7) - call server on change
        const quickActionsToggle = this.modal.querySelector('#profile-quick-actions');
        if (quickActionsToggle) {
            quickActionsToggle.addEventListener('change', async () => {
                if (!this.currentProfile) return;
                try {
                    await window.api.toggleProfileFavorite(this.currentProfile.id);
                    toast.success(quickActionsToggle.checked ? 'Added to Quick Actions' : 'Removed from Quick Actions');
                } catch (error) {
                    // Revert on error
                    quickActionsToggle.checked = !quickActionsToggle.checked;
                    toast.error(`Failed to update: ${error.message}`);
                }
            });
        }

        const dashboardToggle = this.modal.querySelector('#profile-dashboard');
        if (dashboardToggle) {
            dashboardToggle.addEventListener('change', async () => {
                if (!this.currentProfile) return;
                try {
                    await window.api.toggleProfileDashboard(this.currentProfile.id);
                    toast.success(dashboardToggle.checked ? 'Pinned to Dashboard' : 'Unpinned from Dashboard');
                } catch (error) {
                    // Revert on error
                    dashboardToggle.checked = !dashboardToggle.checked;
                    toast.error(`Failed to update: ${error.message}`);
                }
            });
        }

        // Password protection toggle (Phase 8)
        const passwordToggle = this.modal.querySelector('#profile-password-protected');
        const passwordFields = this.modal.querySelector('#profile-password-fields');
        if (passwordToggle && passwordFields) {
            passwordToggle.addEventListener('change', () => {
                passwordFields.style.display = passwordToggle.checked ? 'block' : 'none';
                if (!passwordToggle.checked) this.clearPasscodes();
            });
        }

        // Open CEC config button (if present)
        const cecBtn = this.modal.querySelector('#open-cec-config-btn');
        if (cecBtn) cecBtn.addEventListener('click', () => this.openCecConfig());
        
        this.focus = window.ModalFocus && new window.ModalFocus(this.modal);

        // Escape to close
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && this.modal.getAttribute('aria-hidden') === 'false') {
                this.close();
            }
        });
    }

    /**
     * Render icon picker
     */
    renderIconPicker() {
        const container = this.modal.querySelector('#profile-icon-options');
        container.innerHTML = ProfileEditor.ICONS.map(icon => 
            `<button class="icon-option" data-icon="${icon}" title="${icon}">${icon}</button>`
        ).join('');
        
        // Add click handlers
        container.querySelectorAll('.icon-option').forEach(btn => {
            btn.addEventListener('click', () => {
                container.querySelectorAll('.icon-option').forEach(b => b.classList.remove('selected'));
                btn.classList.add('selected');
            });
        });
        
        // Select first by default
        container.querySelector('.icon-option')?.classList.add('selected');
    }

    /** A typed passcode must not stay in the page, or reach the next profile. */
    clearPasscodes() {
        this.modal.querySelectorAll('#profile-passcode, #profile-passcode-confirm').forEach(input => { input.value = ''; });
    }

    /**
     * Open modal for creating a new profile
     */
    async openNew() {
        const session = {};
        this.session = session;
        this.clearPasscodes();
        this.isEditing = false;
        this.currentProfile = null;
        this.modal.querySelector('#profile-password-protected').checked = false;
        this.modal.querySelector('#profile-password-fields').style.display = 'none';
        
        // Reset form
        this.modal.querySelector('#profile-editor-title').textContent = 'New Profile';
        this.modal.querySelector('#profile-name').value = '';
        this.modal.querySelector('#delete-profile-btn').style.display = 'none';
        const cecSection = this.modal.querySelector('#cec-config-section');
        if (cecSection) cecSection.style.display = 'none';
        
        // Reset icon selection
        const iconOptions = this.modal.querySelector('#profile-icon-options');
        iconOptions.querySelectorAll('.icon-option').forEach(b => b.classList.remove('selected'));
        iconOptions.querySelector('.icon-option')?.classList.add('selected');
        
        // Load macros and render
        await this.loadMacros();
        if (this.session !== session) return;
        this.renderRoutingPreview();
        
        // Show modal
        this.modal.setAttribute('aria-hidden', 'false');
        this.modal.classList.add('visible');
        document.body.style.overflow = 'hidden';
        this.focus?.enter();
        
        // Focus name input
        setTimeout(() => { if (this.session === session) this.modal.querySelector('#profile-name').focus(); }, 100);
    }

    /**
     * Open modal for editing an existing profile
     */
    async openEdit(profile) {
        const session = {};
        this.session = session;
        this.clearPasscodes();
        this.isEditing = true;
        this.currentProfile = profile;
        
        // Populate form
        this.modal.querySelector('#profile-editor-title').textContent = 'Edit Profile';
        this.modal.querySelector('#profile-name').value = profile.name || '';
        this.modal.querySelector('#delete-profile-btn').style.display = '';
        const cecSection = this.modal.querySelector('#cec-config-section');
        if (cecSection) cecSection.style.display = '';

        // Set Quick Access toggles (Phase 7)
        const quickActionsCheckbox = this.modal.querySelector('#profile-quick-actions');
        const dashboardCheckbox = this.modal.querySelector('#profile-dashboard');
        if (quickActionsCheckbox) quickActionsCheckbox.checked = profile.favorite === true;
        if (dashboardCheckbox) dashboardCheckbox.checked = profile.dashboard_visible === true;

        // Set Password Protection (Phase 8)
        const passwordToggle = this.modal.querySelector('#profile-password-protected');
        const passwordFields = this.modal.querySelector('#profile-password-fields');
        if (passwordToggle) {
            passwordToggle.checked = profile.password_protected === true;
            if (passwordFields) {
                passwordFields.style.display = profile.password_protected ? 'block' : 'none';
            }
        }

        // Select icon
        const iconOptions = this.modal.querySelector('#profile-icon-options');
        iconOptions.querySelectorAll('.icon-option').forEach(b => {
            b.classList.toggle('selected', b.dataset.icon === (profile.icon || '📺'));
        });
        
        // Load macros and render with current selections
        await this.loadMacros();
        if (this.session !== session) return;
        this.renderRoutingPreview(profile.outputs);

        // Load execution log (Phase 8)
        await this.loadExecutionLog();
        if (this.session !== session) return;

        // Show modal
        this.modal.setAttribute('aria-hidden', 'false');
        this.modal.classList.add('visible');
        document.body.style.overflow = 'hidden';
        this.focus?.enter();
    }

    /**
     * Close modal
     */
    close() {
        this.modal.setAttribute('aria-hidden', 'true');
        this.modal.classList.remove('visible');
        document.body.style.overflow = '';
        this.focus?.leave();
        this.currentProfile = null;
        this.session = null;
        this.clearPasscodes();
    }

    /**
     * Load available macros from API
     */
    async loadMacros() {
        const session = this.session;
        this.availableMacros = null;
        let macros;
        try {
            const response = await api.getMacros();
            if (response?.success) macros = response.data?.macros;
        } catch (error) {
            console.warn('Failed to load macros:', error);
        }
        if (this.session !== session) return;
        this.availableMacros = Array.isArray(macros) ? macros : null;
        this.renderMacroList(this.currentProfile?.macros || []);
        this.renderPowerMacroDropdowns();
        if (this.availableMacros) {
            this.selectPowerMacros(this.currentProfile?.power_on_macro, this.currentProfile?.power_off_macro);
        }
    }

    /**
     * Render macro assignment checkboxes
     */
    renderMacroList(selectedMacros = []) {
        const container = this.modal.querySelector('#profile-macro-list');
        if (!this.availableMacros) {
            container.textContent = 'Macros unavailable. Saving will leave any existing assignments unchanged.';
            return;
        }
        
        if (this.availableMacros.length === 0) {
            container.innerHTML = `
                <p class="empty-message">
                    No macros created yet. 
                    <a href="#" id="create-macro-link">Create a macro</a> to add quick-action buttons.
                </p>
            `;
            container.querySelector('#create-macro-link')?.addEventListener('click', (e) => {
                e.preventDefault();
                this.close();
                if (window.cecMacroEditor) {
                    window.cecMacroEditor.open();
                }
            });
            return;
        }
        
        container.innerHTML = this.availableMacros.map(macro => {
            const isChecked = selectedMacros.includes(macro.id);
            return `
                <label class="macro-checkbox">
                    <input type="checkbox" name="profile-macros" value="${Helpers.escapeHtml(macro.id)}" ${isChecked ? 'checked' : ''}>
                    <span class="macro-icon">${Helpers.escapeHtml(macro.icon || '⚡')}</span>
                    <span class="macro-name">${Helpers.escapeHtml(macro.name)}</span>
                </label>
            `;
        }).join('');
    }

    /**
     * Render power macro dropdowns
     */
    renderPowerMacroDropdowns() {
        const powerOnSelect = this.modal.querySelector('#profile-power-on-macro');
        const powerOffSelect = this.modal.querySelector('#profile-power-off-macro');
        powerOnSelect.disabled = powerOffSelect.disabled = !this.availableMacros;
        if (!this.availableMacros) {
            powerOnSelect.innerHTML = powerOffSelect.innerHTML = '<option value="">Unavailable</option>';
            return;
        }
        
        const options = '<option value="">None</option>' + 
            this.availableMacros.map(macro => 
                `<option value="${macro.id}">${macro.icon || '⚡'} ${Helpers.escapeHtml(macro.name)}</option>`
            ).join('');
        
        powerOnSelect.innerHTML = options;
        powerOffSelect.innerHTML = options;
    }

    /**
     * Select power macros in dropdowns
     */
    selectPowerMacros(powerOnMacro, powerOffMacro) {
        const powerOnSelect = this.modal.querySelector('#profile-power-on-macro');
        const powerOffSelect = this.modal.querySelector('#profile-power-off-macro');
        
        if (powerOnMacro) powerOnSelect.value = powerOnMacro;
        if (powerOffMacro) powerOffSelect.value = powerOffMacro;
    }

    /**
     * Render routing preview
     */
    renderRoutingPreview(outputs = null) {
        const container = this.modal.querySelector('#profile-routing-preview');
        
        // Get current routing from state if not provided
        if (!outputs) {
            outputs = {};
            for (let i = 1; i <= 8; i++) {
                const output = state.outputs[i];
                // Use output.input which is set by state.setRouting()
                // Also check state.routing as a fallback
                const inputNum = output?.input || state.routing[i];
                if (inputNum) {
                    outputs[i] = {
                        input: inputNum,
                        enabled: output?.enabled !== false,
                        audio_mute: output?.audioMuted || false
                    };
                }
            }
        }
        
        const outputEntries = Object.entries(outputs);
        if (outputEntries.length === 0) {
            container.innerHTML = `
                <div class="routing-empty-message">
                    <p class="empty-message">⚠️ No routing information available</p>
                    <p class="help-text">Please ensure the matrix is connected and status is loaded.</p>
                </div>
            `;
            return;
        }
        
        container.innerHTML = `
            <div class="routing-grid">
                ${outputEntries.map(([outNum, config]) => {
                    const inputName = state.inputs[config.input]?.name || `Input ${config.input}`;
                    const outputName = state.outputs[outNum]?.name || `Output ${outNum}`;
                    return `
                        <div class="routing-item ${config.enabled === false ? 'disabled' : ''}">
                            <span class="output-name">${Helpers.escapeHtml(outputName)}</span>
                            <span class="routing-arrow">←</span>
                            <span class="input-name">${Helpers.escapeHtml(inputName)}</span>
                            ${config.audio_mute ? '<span class="mute-badge" title="Audio muted">🔇</span>' : ''}
                        </div>
                    `;
                }).join('')}
            </div>
        `;
    }

    /**
     * Get form values
     */
    getFormValues() {
        const name = this.modal.querySelector('#profile-name').value.trim();
        const selectedIcon = this.modal.querySelector('#profile-icon-options .icon-option.selected');
        const icon = selectedIcon?.dataset.icon || '📺';
        
        // Get selected macros
        const macros = [];
        this.modal.querySelectorAll('input[name="profile-macros"]:checked').forEach(checkbox => {
            macros.push(checkbox.value);
        });
        
        const powerOnMacro = this.modal.querySelector('#profile-power-on-macro').value || null;
        const powerOffMacro = this.modal.querySelector('#profile-power-off-macro').value || null;
        
        // Get current routing from state
        const outputs = {};
        for (let i = 1; i <= 8; i++) {
            const output = state.outputs[i];
            const inputNum = output?.input || state.routing[i];
            if (inputNum) {
                outputs[i] = {
                    input: inputNum,
                    enabled: output?.enabled !== false,
                    audio_mute: output?.audioMuted || false
                };
            }
        }
        
        return { name, icon, outputs, macros, powerOnMacro, powerOffMacro };
    }

    /**
     * Validate form
     */
    validate() {
        const { name } = this.getFormValues();
        
        if (!name) {
            toast.warning('Please enter a profile name');
            this.modal.querySelector('#profile-name').focus();
            return false;
        }
        
        return true;
    }

    /**
     * Generate profile ID from name
     */
    generateId(name) {
        return name.toLowerCase()
            .replace(/[^a-z0-9]+/g, '_')
            .replace(/^_+|_+$/g, '')
            .substring(0, 32) + '_' + Date.now().toString(36);
    }

    /**
     * Save profile
     */
    async save() {
        if (!this.validate()) return;
        
        const { name, icon, outputs, macros, powerOnMacro, powerOffMacro } = this.getFormValues();
        // Empty arrays and null explicitly clear assignments. Omit them if the catalog failed.
        const assignments = this.availableMacros
            ? { macros, power_on_macro: powerOnMacro, power_off_macro: powerOffMacro }
            : {};

        // Password protection (Phase 8)
        const passwordProtected = this.modal.querySelector('#profile-password-protected')?.checked || false;
        const passcode = this.modal.querySelector('#profile-passcode')?.value || '';
        const passcodeConfirm = this.modal.querySelector('#profile-passcode-confirm')?.value || '';
        if (passwordProtected && passcode && passcode !== passcodeConfirm) {
            toast.error('Passcodes do not match');
            return;
        }

        const session = this.session;
        try {
            const saveBtn = this.modal.querySelector('#save-profile-btn');
            saveBtn.disabled = true;
            saveBtn.textContent = 'Saving...';

            if (this.isEditing && this.currentProfile) {
                // Update existing profile
                const updateData = {
                    name,
                    icon,
                    ...assignments,
                    password_protected: passwordProtected
                };
                if (passwordProtected && passcode) updateData.passcode = passcode;
                const id = this.currentProfile.id;
                const result = await RunAction.saveWithCurrentPasscode(name, current => api.updateProfile(id, { ...updateData, ...current }), () => this.session === session);
                if (!result) return;  // the passcode prompt was cancelled; keep the editor open

                if (result?.success) {
                    toast.success(`Profile "${name}" updated`);
                    state.updateProfile(id, result.data || result);
                } else {
                    throw new Error(result?.error || 'Failed to update profile');
                }
            } else {
                // Create new profile
                const id = this.generateId(name);
                const createData = {
                    id,
                    name,
                    icon,
                    outputs,
                    ...assignments,
                    password_protected: passwordProtected
                };
                if (passwordProtected && passcode) createData.passcode = passcode;
                const result = await api.createProfile(createData);
                
                if (result?.success) {
                    toast.success(`Profile "${name}" created`);
                    state.addScene(result.data || result);
                } else {
                    throw new Error(result?.error || 'Failed to create profile');
                }
            }
            
            // Refresh scenes list
            this.refreshProfilesList();
            if (this.session === session) this.close();
            
        } catch (error) {
            toast.error(`Failed to save profile: ${error.message}`);
        } finally {
            const saveBtn = this.modal.querySelector('#save-profile-btn');
            saveBtn.disabled = false;
            saveBtn.textContent = 'Save Profile';
        }
    }

    /**
     * Delete profile
     */
    async delete() {
        if (!this.currentProfile) return;
        
        const name = this.currentProfile.name || 'this profile';
        if (!confirm(`Delete "${name}"? This cannot be undone.`)) {
            return;
        }
        
        const { session, currentProfile: { id } } = this;
        try {
            const result = await RunAction.deleteWithPasscode(name, body => api.deleteProfile(id, body));
            if (!result) return;  // the passcode prompt was cancelled
            if (result.success) {
                toast.success(`Profile "${name}" deleted`);
                state.removeScene(id);
                this.refreshProfilesList();
                if (this.session === session) this.close();
            } else {
                throw new Error(result?.error || 'Failed to delete profile');
            }
        } catch (error) {
            toast.error(`Failed to delete profile: ${error.message}`);
        }
    }

    /**
     * Open CEC configuration modal
     */
    async openCecConfig() {
        if (!this.currentProfile) return;
        const profileId = this.currentProfile.id; // close() clears currentProfile

        // Close this modal first
        this.close();

        // Open CEC config modal
        if (window.sceneCecModal) {
            try {
                const fullProfile = await api.getProfile(profileId); // UI-30: was /api/v2/scenes/{id}
                if (fullProfile?.success) {
                    window.sceneCecModal.open(fullProfile.data || fullProfile);
                } else {
                    toast.error('Failed to load profile details');
                }
            } catch (error) {
                toast.error(`Failed to open CEC config: ${error.message}`);
            }
        } else {
            toast.error('CEC configuration modal not available');
        }
    }

    /**
     * Refresh profiles list
     */
    async refreshProfilesList() {
        try {
            await state.loadProfiles(); // UI-27: /api/profiles, not /api/v2/scenes
        } catch (error) {
            console.error('Failed to refresh profiles:', error);
        }
    }

    /**
     * Load execution log from backend (Phase 8).
     * Falls back to log embedded in profile object if API endpoint unavailable.
     */
    async loadExecutionLog() {
        const session = this.session;
        const container = this.modal.querySelector('#profile-execution-log');
        if (!container) return;

        if (!this.currentProfile) {
            container.innerHTML = '<p class="empty-hint">Execution history is only available for existing profiles.</p>';
            return;
        }

        try {
            let log = [];
            // Try the dedicated endpoint first
            if (window.api.getProfileExecutionLog) {
                const result = await window.api.getProfileExecutionLog(this.currentProfile.id);
                log = result.data?.log || result.log || [];
            } else if (this.currentProfile.execution_log) {
                // Fall back to embedded log
                log = this.currentProfile.execution_log;
            }
            if (this.session === session) this.renderExecutionLog(log);
        } catch (err) {
            if (this.session !== session) return;
            // Endpoint may not exist yet — try embedded log
            const log = this.currentProfile.execution_log || [];
            this.renderExecutionLog(log);
        }
    }

    /**
     * Render execution log entries.
     */
    renderExecutionLog(log) {
        const container = this.modal.querySelector('#profile-execution-log');
        if (!container) return;

        if (!log || log.length === 0) {
            container.innerHTML = '<p class="empty-hint">No executions yet. This profile has not been run.</p>';
            return;
        }

        // Sort newest first; show last 20
        const sorted = [...log].sort((a, b) => {
            const ta = new Date(a.timestamp || 0).getTime();
            const tb = new Date(b.timestamp || 0).getTime();
            return tb - ta;
        }).slice(0, 20);

        const html = sorted.map(entry => {
            const status = entry.status || 'unknown';
            const ts = entry.timestamp ? new Date(entry.timestamp).toLocaleString() : '';
            const sceneLabel = entry.scene_name ? ` from <strong>${Helpers.escapeHtml(entry.scene_name)}</strong>` : '';
            const errorMsg = entry.error ? ` — <span class="error-text">${Helpers.escapeHtml(entry.error)}</span>` : '';

            return `
                <div class="log-entry log-${status}">
                    <span class="log-status-badge log-${status}">${status}</span>
                    <span class="log-time">${ts}</span>
                    <span class="log-detail">${sceneLabel}${errorMsg}</span>
                </div>
            `;
        }).join('');

        container.innerHTML = html;
    }
}

// Create global instance
window.profileEditor = new ProfileEditor();
