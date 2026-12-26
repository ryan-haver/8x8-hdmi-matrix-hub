/**
 * OREI Matrix Control - REST API Client
 * Handles all communication with the matrix REST API
 */

/**
 * Error thrown by MatrixAPI for a failed request (UI-01).
 * - status: HTTP status; 0 when no answer arrived (timeout, network error)
 * - code:   the hub's error code, e.g. "passcode_required" or "invalid_passcode"
 *           (from data.error or error), "timeout", "network", or null
 * - body:   the parsed JSON body of the answer, if any
 */
class ApiError extends Error {
    constructor(message, { status = 0, code = null, level = undefined, body = null, method = null, path = null } = {}) {
        super(message);
        this.name = 'ApiError';
        this.status = status;
        this.code = code;
        const resolvedLevel = level !== undefined ? level : ApiError.levelFrom(code, body);
        if (resolvedLevel !== undefined && resolvedLevel !== null) {
            this.level = resolvedLevel;
        }
        this.body = body;
        this.method = method;
        this.path = path;
    }

    /** The hub's machine-readable error code in an error body, if there is one. */
    static codeFrom(body, rawText = '') {
        const isCode = (v) => typeof v === 'string' && /^[a-z][a-z0-9_]*$/.test(v);
        if (isCode(body?.code)) return body.code;
        if (isCode(body?.data?.error)) return body.data.error;
        if (isCode(body?.error)) return body.error;
        const text = `${typeof body?.error === 'string' ? body.error : ''} ${typeof body?.message === 'string' ? body.message : ''} ${rawText || ''}`.trim();
        if (/admin unlock required|admin pin required|current admin pin required/i.test(text)) {
            return 'admin_pin_required';
        }
        if (/control unlock|control pin required/i.test(text)) {
            return 'control_pin_required';
        }
        if (/incorrect pin|invalid pin/i.test(text)) {
            return 'invalid_pin';
        }
        return null;
    }

    /** The required access level ('admin' or 'control') for an auth error, if applicable. */
    static levelFrom(code, body) {
        if (body?.level === 'admin' || body?.level === 'control') return body.level;
        if (code === 'admin_pin_required') return 'admin';
        if (code === 'control_pin_required') return 'control';
        return undefined;
    }
}

class MatrixAPI {
    /** Default request timeout (UI-04): no request may leave the UI waiting forever. */
    static DEFAULT_TIMEOUT_MS = 30000;
    /** Timeout for running a profile, scene, macro or shortcut (CEC macros can include delays). */
    static RUN_TIMEOUT_MS = 120000;

    constructor(baseUrl = '') {
        // Always use same origin - the frontend talks to the backend REST API,
        // and the backend handles connecting to the physical matrix device.
        // Matrix host configuration is done via /api/settings/matrix-host
        this.baseUrl = baseUrl || window.location.origin;
    }

    /**
     * Get the API base URL (always same origin)
     * 
     * The frontend should always talk to the same origin (REST API server).
     * Matrix host configuration for the backend is done via /api/settings endpoints.
     */
    static getMatrixHost() {
        // Always use same origin - backend handles the matrix connection
        return window.location.origin;
    }

    /**
     * Set the matrix host URL - DEPRECATED
     * Matrix host is now configured via backend /api/settings/matrix-host
     * This method is kept for backward compatibility but clears any old localStorage values
     */
    static setMatrixHost(host) {
        // Clear any old localStorage value - frontend always uses same origin now
        const storageKey = Constants?.CONNECTION?.STORAGE_KEY || 'orei_matrix_host';
        localStorage.removeItem(storageKey);
        console.info('MatrixAPI.setMatrixHost is deprecated. Use /api/settings/matrix-host endpoint instead.');
        return window.location.origin;
    }

    /**
     * Clear the stored matrix host - DEPRECATED
     * Matrix host is now configured via backend /api/settings/matrix-host
     */
    static clearMatrixHost() {
        // Clear any old localStorage value
        const storageKey = Constants?.CONNECTION?.STORAGE_KEY || 'orei_matrix_host';
        localStorage.removeItem(storageKey);
    }

    /**
     * Clean up any legacy localStorage values on class load
     */
    static cleanupLegacyStorage() {
        const storageKey = Constants?.CONNECTION?.STORAGE_KEY || 'orei_matrix_host';
        if (localStorage.getItem(storageKey)) {
            console.info('Cleaning up legacy orei_matrix_host localStorage value');
            localStorage.removeItem(storageKey);
        }
    }

    // ===== Helper Methods =====
    
    /**
     * Retry helper for network operations.
     * @param {Function} operation - Async function to retry
     * @param {number} maxRetries - Maximum number of retry attempts
     * @param {number} delayMs - Initial delay between retries (doubles each retry)
     */
    async _retryOperation(operation, maxRetries = 3, delayMs = 500) {
        let lastError;
        for (let attempt = 0; attempt <= maxRetries; attempt++) {
            try {
                return await operation();
            } catch (error) {
                lastError = error;
                if (attempt < maxRetries) {
                    // Don't retry on 4xx client errors (except 408, 429)
                    const status = error.status || 0;
                    if (status >= 400 && status < 500 && status !== 408 && status !== 429) {
                        throw error;
                    }
                    const backoff = delayMs * Math.pow(2, attempt);
                    await new Promise((resolve) => setTimeout(resolve, backoff));
                }
            }
        }
        throw lastError;
    }

    /**
     * One HTTP exchange with a timeout (UI-04). Resolves with the parsed JSON
     * body of any 2xx answer (a 207 partial result included); rejects with an
     * ApiError carrying the HTTP status (0 when no answer arrived), the hub's
     * error code and the body (UI-01).
     * @param {string} method - HTTP method
     * @param {string} path - API path
     * @param {Object} options
     * @param {*} [options.body] - JSON body (none when undefined)
     * @param {number} [options.timeout] - Milliseconds before the request is aborted
     * @param {Function} [options.message] - (response, body) => message for a non-2xx answer
     */
    async _request(method, path, { body, timeout = MatrixAPI.DEFAULT_TIMEOUT_MS, message, _authRetried = false } = {}) {
        const suppressAuthPrompt = Boolean(typeof window !== 'undefined' && window._suppressNextAuthPrompt);
        if (typeof window !== 'undefined' && window._suppressNextAuthPrompt) {
            window._suppressNextAuthPrompt = false;
        }
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeout);
        const init = { method, signal: controller.signal };
        if (body !== undefined) {
            init.headers = { 'Content-Type': 'application/json' };
            init.body = JSON.stringify(body);
        }
        let apiErrorToRetry;
        try {
            let response;
            try {
                response = await fetch(`${this.baseUrl}${path}`, init);
            } catch (error) {
                throw MatrixAPI._transportError(error, timeout, method, path);
            }
            if (!response.ok) {
                const rawText = await response.text().catch(() => '');
                let data = null;
                if (rawText) {
                    try {
                        data = JSON.parse(rawText);
                    } catch {
                        data = { error: rawText.trim() };
                    }
                }
                const code = ApiError.codeFrom(data, rawText);
                const level = ApiError.levelFrom(code, data);
                const apiErr = new ApiError(message ? message(response, data) : `HTTP ${response.status}`, {
                    status: response.status,
                    code,
                    level,
                    body: data,
                    method,
                    path,
                });
                const isAuthRequired =
                    (response.status === 401 || response.status === 403) &&
                    (code === 'admin_pin_required' || code === 'control_pin_required');
                const canAutoPrompt =
                    isAuthRequired &&
                    !_authRetried &&
                    !suppressAuthPrompt &&
                    !path.startsWith('/api/auth/') &&
                    method !== 'GET' &&
                    typeof window !== 'undefined' &&
                    typeof window.RunAction?.promptAndUnlock === 'function';
                if (canAutoPrompt) {
                    apiErrorToRetry = apiErr;
                } else {
                    throw apiErr;
                }
            } else {
                try {
                    return await response.json();
                } catch (error) {
                    throw MatrixAPI._transportError(error, timeout, method, path);
                }
            }
        } finally {
            clearTimeout(timer);
        }

        if (apiErrorToRetry) {
            const outcome = await window.RunAction.promptAndUnlock(apiErrorToRetry);
            if (!outcome || outcome.status !== 'ok') {
                Object.defineProperty(apiErrorToRetry, '_authPromptHandled', { value: true, enumerable: false });
                Object.defineProperty(apiErrorToRetry, '_authOutcome', { value: outcome, enumerable: false });
                throw apiErrorToRetry;
            }
            return this._request(method, path, { body, timeout, message, _authRetried: true });
        }
        return null;
    }

    /** ApiError for a request that got no (usable) answer: timeout or network/parse error. */
    static _transportError(error, timeout, method, path) {
        if (error instanceof ApiError) return error;
        if (error?.name === 'AbortError') {
            return new ApiError(`Request timed out after ${timeout / 1000} s`, { status: 0, code: 'timeout', method, path });
        }
        return new ApiError(error?.message || 'Network error', { status: 0, code: 'network', method, path });
    }

    async get(path, options = {}) {
        const { retries = 0, timeout } = options;
        try {
            return await this._retryOperation(async () => {
                Logger.api('GET', path);
                const data = await this._request('GET', path, {
                    timeout,
                    message: (response) => `HTTP ${response.status}: ${response.statusText}`,
                });
                Logger.apiResponse(path, data);
                return data;
            }, retries);
        } catch (error) {
            console.error(`API GET ${path} failed:`, error);
            throw error;
        }
    }

    async post(path, body = {}, options = {}) {
        const { retries = 0, timeout } = options;
        try {
            return await this._retryOperation(async () => {
                Logger.api('POST', path, body);
                const data = await this._request('POST', path, {
                    body,
                    timeout,
                    message: (response, errorData) => errorData?.error || `HTTP ${response.status}`,
                });
                Logger.apiResponse(path, data);
                return data;
            }, retries);
        } catch (error) {
            console.error(`API POST ${path} failed:`, error);
            throw error;
        }
    }

    /**
     * DELETE request.
     * @param {string} path
     * @param {Object} [options]
     * @param {*} [options.body] - JSON body, for the few DELETE routes that take one
     * @param {number} [options.timeout]
     */
    async delete(path, options = {}) {
        const { timeout, body } = options;
        try {
            Logger.api('DELETE', path, body);
            const data = await this._request('DELETE', path, {
                body,
                timeout,
                message: (response, errorData) => errorData?.error || `HTTP ${response.status}`,
            });
            Logger.apiResponse(path, data);
            return data;
        } catch (error) {
            console.error(`API DELETE ${path} failed:`, error);
            throw error;
        }
    }

    async put(path, body = {}, options = {}) {
        const { timeout } = options;
        try {
            Logger.api('PUT', path, body);
            const data = await this._request('PUT', path, {
                body,
                timeout,
                message: (response, errorData) => errorData?.error || `HTTP ${response.status}`,
            });
            Logger.apiResponse(path, data);
            return data;
        } catch (error) {
            console.error(`API PUT ${path} failed:`, error);
            throw error;
        }
    }

    // ===== System Info =====
    
    async getInfo() {
        return this.get('/api/info');
    }

    async getApiDocs() {
        return this.get('/api');
    }

    // ===== Status =====
    
    async getStatus() {
        return this.get('/api/status');
    }

    async getInputStatus() {
        return this.get('/api/status/inputs');
    }

    async getOutputStatus() {
        return this.get('/api/status/outputs');
    }

    // ===== Routing =====
    
    async switchInput(output, input) {
        return this.post(`/api/output/${output}/source`, { input });
    }

    async switchAll(input) {
        Logger.api('POST', '/api/switch', { input });
        const result = await this.post('/api/switch', { input });
        Logger.log('switchAll result:', result);
        return result;
    }

    // ===== Input Names =====
    
    async setInputName(input, name) {
        return this.post(`/api/input/${input}/name`, { name });
    }

    // ===== Output Names =====

    async setOutputName(output, name) {
        return this.post(`/api/output/${output}/name`, { name });
    }

    // ===== Audio Control =====
    
    async setAudioMute(output, muted) {
        return this.post(`/api/output/${output}/mute`, { muted });
    }

    async setOutputArc(output, enabled) {
        return this.post(`/api/output/${output}/arc`, { enabled });
    }

    // ===== HDR/HDCP Control =====
    
    async setHdrMode(output, mode) {
        return this.post(`/api/output/${output}/hdr`, { mode });
    }

    async setHdcpMode(output, mode) {
        return this.post(`/api/output/${output}/hdcp`, { mode });
    }

    async setScalerMode(output, mode) {
        return this.post(`/api/output/${output}/scaler`, { mode });
    }

    async setOutputEnable(output, enabled) {
        return this.post(`/api/output/${output}/enable`, { enabled });
    }

    // ===== Presets =====
    
    async getPresets() {
        return this.get('/api/presets');
    }

    async recallPreset(preset) {
        return this.post(`/api/preset/${preset}`);
    }

    async savePreset(preset, routing = null) {
        return this.post(`/api/preset/${preset}/save`, routing ? { routing } : {});
    }

    // ===== Scenes/Profiles =====
    // Note: "scenes" are now called "profiles" — use profiles API directly
    // Legacy scene wrappers removed; use listProfiles(), getProfile(), etc.

    // ===== Profiles (Enhanced Scenes) =====
    
    async listProfiles() {
        return this.get('/api/profiles');
    }

    async getProfile(id) {
        return this.get(`/api/profile/${id}`);
    }

    async createProfile(profile) {
        return this.post('/api/profile', profile);
    }

    async updateProfile(id, updates) {
        return this.put(`/api/profile/${id}`, updates);
    }

    /** @param {{current_passcode: string}} [body] - needed for a protected profile */
    async deleteProfile(id, body) {
        return this.delete(`/api/profile/${id}`, { body });
    }

    async recallProfile(id, { passcode } = {}) {
        return this.post(`/api/profile/${id}/recall`, passcode ? { passcode } : {}, { timeout: MatrixAPI.RUN_TIMEOUT_MS });
    }

    async getProfileCecConfig(profileId) {
        return this.get(`/api/profile/${profileId}/cec`);
    }

    async updateProfileCecConfig(profileId, cecConfig) {
        return this.post(`/api/profile/${profileId}/cec`, { cec_config: cecConfig });
    }

    async autoResolveProfileCecConfig(profileId) {
        // Profile route under its legacy /api/scene alias (the only auto-resolve route).
        return this.post(`/api/scene/${profileId}/cec/auto-resolve`);
    }

    async getProfileMacros(profileId) {
        return this.get(`/api/profile/${profileId}/macros`);
    }

    async updateProfileMacros(profileId, macros, powerOnMacro = null, powerOffMacro = null) {
        const body = { macros };
        if (powerOnMacro !== null) body.power_on_macro = powerOnMacro;
        if (powerOffMacro !== null) body.power_off_macro = powerOffMacro;
        return this.post(`/api/profile/${profileId}/macros`, body);
    }

    async reorderProfiles(profiles) {
        // profiles: array of { id, pin_order } or { id, pinned, pin_order }
        return this.post('/api/profiles/reorder', { profiles });
    }

    // ===== EDID Management =====
    
    async getEdidModes() {
        return this.get('/api/edid/modes');
    }

    async setEdidMode(input, mode) {
        return this.post(`/api/input/${input}/edid`, { mode });
    }

    // ===== LCD Settings =====
    
    async getLcdTimeoutModes() {
        return this.get('/api/system/lcd/modes');
    }
    
    async setLcdTimeout(mode) {
        return this.post('/api/system/lcd', { mode });
    }

    // ===== Power Control =====
    
    /**
     * Power on the matrix (wake from standby)
     */
    async powerOn() {
        return this.post('/api/power/on');
    }

    /**
     * Power off the matrix (enter standby)
     */
    async powerOff() {
        return this.post('/api/power/off');
    }

    /**
     * Ensure the matrix is awake. Call this at app startup.
     * Returns true if matrix is responsive, false otherwise.
     */
    async ensureAwake() {
        try {
            // First try to get status - if it works, matrix is awake
            const status = await this.getStatus();
            if (status?.success) {
                console.log('[Matrix] Already awake');
                return true;
            }
        } catch (e) {
            console.log('[Matrix] Status check failed, attempting power on...');
        }

        // Try to power on
        try {
            const result = await this.powerOn();
            if (result?.success) {
                console.log('[Matrix] Wake command sent successfully');
                // Wait a moment for the matrix to fully wake
                await new Promise(resolve => setTimeout(resolve, 1000));
                return true;
            }
        } catch (e) {
            console.error('[Matrix] Power on failed:', e);
        }

        return false;
    }

    async powerCycle() {
        // This endpoint is not currently registered on the backend.
        // Use reboot() or powerOff()/powerOn() instead.
        console.warn('powerCycle() is not available. Use reboot() or powerOn()/powerOff().');
        return { success: false, error: 'Not implemented' };
    }

    async reboot() {
        return this.post('/api/system/reboot');
    }

    // ===== CEC Control =====
    
    async sendCecCommand(type, port, command) {
        return this.post(`/api/cec/${type}/${port}/${command}`);
    }

    async getInputCapabilities(input) {
        return this.get(`/api/cec/input/${input}/capabilities`);
    }

    async getOutputCapabilities(output) {
        return this.get(`/api/cec/output/${output}/capabilities`);
    }

    async setCecEnabled(type, port, enabled) {
        return this.post(`/api/cec/${type}/${port}/enable`, { enabled });
    }

    // ===== CEC Macros =====
    
    async getMacros() {
        return this.get('/api/cec/macros');
    }

    async getMacro(macroId) {
        return this.get(`/api/cec/macro/${macroId}`);
    }

    async createMacro(macro) {
        return this.post('/api/cec/macro', macro);
    }

    async updateMacro(macroId, updates) {
        return this.put(`/api/cec/macro/${macroId}`, updates);
    }

    async deleteMacro(macroId) {
        return this.delete(`/api/cec/macro/${macroId}`);
    }

    async executeMacro(macroId) {
        return this.post(`/api/cec/macro/${macroId}/execute`, {}, { timeout: MatrixAPI.RUN_TIMEOUT_MS });
    }

    async testMacro(macroId) {
        return this.post(`/api/cec/macro/${macroId}/test`, {}, { timeout: MatrixAPI.RUN_TIMEOUT_MS });
    }

    // ===== External Audio =====
    
    async getExtAudioStatus() {
        return this.get('/api/status/ext-audio');
    }

    async getExtAudioModes() {
        return this.get('/api/ext-audio/modes');
    }

    async setExtAudioMode(mode) {
        return this.post('/api/ext-audio/mode', { mode });
    }

    async setExtAudioEnable(output, enabled) {
        return this.post(`/api/ext-audio/${output}/enable`, { enabled });
    }

    async setExtAudioSource(output, source) {
        return this.post(`/api/ext-audio/${output}/source`, { source });
    }

    // ===== Device Settings (Persistent Names/Icons) =====
    
    async getDeviceSettings() {
        return this.get('/api/device-settings');
    }

    async updateDeviceSettings(settings) {
        return this.post('/api/device-settings', settings);
    }

    async getInputSettings(input) {
        return this.get(`/api/device-settings/input/${input}`);
    }

    async updateInputSettings(input, settings) {
        return this.post(`/api/device-settings/input/${input}`, settings);
    }

    async getOutputSettings(output) {
        return this.get(`/api/device-settings/output/${output}`);
    }

    async updateOutputSettings(output, settings) {
        return this.post(`/api/device-settings/output/${output}`, settings);
    }

    // ===== UI Preferences (Custom tabs, sorting, pinning) =====

    async getUiPreferences() {
        return this.get('/api/ui/preferences');
    }

    async updateUiPreferences(prefs) {
        return this.put('/api/ui/preferences', prefs);
    }

    // ===== System Shortcuts (Consolidated Phase 7 & 8) =====

    async listSystemShortcuts() {
        return this.get('/api/shortcuts');
    }

    async listFavoriteSystemShortcuts() {
        return this.get('/api/shortcuts/favorites');
    }

    async listDashboardSystemShortcuts() {
        return this.get('/api/shortcuts/dashboard');
    }

    async getSystemShortcut(id) {
        return this.get(`/api/shortcuts/${id}`);
    }

    async toggleSystemShortcutFavorite(id) {
        return this.post(`/api/shortcuts/${id}/favorite`);
    }

    async toggleSystemShortcutDashboard(id) {
        return this.post(`/api/shortcuts/${id}/dashboard`);
    }

    async updateSystemShortcut(id, updates) {
        return this.put(`/api/shortcuts/${id}`, updates);
    }

    async reorderSystemShortcuts(orderedIds) {
        return this.put('/api/shortcuts/reorder', { ordered_ids: orderedIds });
    }

    async executeSystemShortcut(id, { params } = {}) {
        return this.post(`/api/shortcuts/${id}/execute`, params ? { params } : {}, { timeout: MatrixAPI.RUN_TIMEOUT_MS });
    }

    async renamePreset(number, name) {
        return this.post(`/api/device-settings/preset/${number}/name`, { name });
    }

    // ===== Dashboard Layout (Phase 7) =====

    async getDashboardLayout() {
        return this.get('/api/dashboard/layout');
    }

    async replaceDashboardLayout(layout) {
        return this.put('/api/dashboard/layout', layout);
    }

    async addDashboardCard(type, id) {
        return this.post('/api/dashboard/cards', { type, id });
    }

    async removeDashboardCard(type, id) {
        return this.delete(`/api/dashboard/cards?type=${encodeURIComponent(type)}&id=${encodeURIComponent(id)}`);
    }

    // ===== Profile Favorites (Phase 7) =====

    async listFavoriteProfiles() {
        return this.get('/api/profiles/favorites');
    }

    async toggleProfileFavorite(id) {
        return this.post(`/api/profile/${id}/favorite`);
    }

    async setProfileFavorite(id, favorite) {
        return this.put(`/api/profile/${id}/favorite`, { favorite });
    }

    async toggleProfileDashboard(id) {
        return this.post(`/api/profile/${id}/dashboard`);
    }

    async setProfileDashboard(id, dashboard_visible) {
        return this.put(`/api/profile/${id}/dashboard`, { dashboard_visible });
    }

    async getProfileExecutionLog(id) {
        return this.get(`/api/profile/${id}/execution-log`);
    }

    // ===== Macro Favorites (Phase 7) =====

    async listFavoriteMacros() {
        return this.get('/api/cec/macros/favorites');
    }

    async toggleMacroFavorite(id) {
        return this.post(`/api/cec/macro/${id}/favorite`);
    }

    async toggleMacroDashboard(id) {
        return this.post(`/api/cec/macro/${id}/dashboard`);
    }

    // ===== Device-Settings Preset Favorites (Phase 7) =====

    async getFavoritePresets() {
        return this.get('/api/device-settings/favorite-presets');
    }

    async toggleFavoritePreset(presetNum) {
        return this.post(`/api/device-settings/favorite-presets/${presetNum}/toggle`);
    }

    async getDashboardPresets() {
        return this.get('/api/device-settings/dashboard-presets');
    }

    async toggleDashboardPreset(presetNum) {
        return this.post(`/api/device-settings/dashboard-presets/${presetNum}/toggle`);
    }

    // ===== Phase 8: Unified Scenes =====

    async listScenes() {
        return this.get('/api/v2/scenes');
    }

    async getScene(id) {
        return this.get(`/api/v2/scenes/${id}`);
    }

    async createScene(data) {
        return this.post('/api/v2/scenes', data);
    }

    async updateScene(id, data) {
        return this.put(`/api/v2/scenes/${id}`, data);
    }

    /** @param {{current_passcode: string}} [body] - needed for a protected scene */
    async deleteScene(id, body) {
        return this.delete(`/api/v2/scenes/${id}`, { body });
    }

    async executeScene(id, { passcode } = {}) {
        return this.post(`/api/v2/scenes/${id}/execute`, passcode ? { passcode } : {}, { timeout: MatrixAPI.RUN_TIMEOUT_MS });
    }

    async getSceneHistory(id) {
        return this.get(`/api/v2/scenes/${id}/history`);
    }

    async validateScene(id) {
        return this.post(`/api/v2/scenes/${id}/validate`);
    }

    /** Conflicts of an unsaved scene; the hub stores nothing. */
    async validateSceneDraft({ steps, overrides }) {
        return this.post('/api/v2/scenes/validate', { steps, overrides });
    }

    async setOverride(sceneId, { profile_id, output_num, setting_key, disabled = true }) {
        return this.put(`/api/v2/scenes/${sceneId}/override`, { profile_id, output_num, setting_key, disabled });
    }

    async clearOverride(sceneId, { profile_id, output_num, setting_key }) {
        // The route reads the override to clear from the JSON body.
        return this.delete(`/api/v2/scenes/${sceneId}/override`, { body: { profile_id, output_num, setting_key } });
    }

    async addStep(sceneId, step) {
        return this.post(`/api/v2/scenes/${sceneId}/steps`, step);
    }

    async removeStep(sceneId, index) {
        return this.delete(`/api/v2/scenes/${sceneId}/steps/${index}`);
    }

    // ===== Phase 8: System Actions (Routed through Shortcuts) =====

    async listSystemActions() {
        return this.listSystemShortcuts();
    }

    async updateSystemAction(key, data) {
        return this.updateSystemShortcut(key, data);
    }

    async executeSystemAction(key, { params } = {}) {
        return this.executeSystemShortcut(key, { params });
    }

    // ===== Access & Auth API (/api/auth/*) =====

    async getAuthStatus() {
        return this.get('/api/auth/status');
    }

    async unlockAuth({ pin, level = 'admin', remember_device = false, device_name } = {}) {
        const payload = { pin, level, remember_device: Boolean(remember_device) };
        if (device_name !== undefined) {
            payload.device_name = device_name;
        }
        return this.post('/api/auth/unlock', payload);
    }

    async lockAuth() {
        return this.post('/api/auth/lock', {});
    }

    async setAuthPin(data = {}) {
        if (data && (data.admin_pin !== undefined || data.control_pin !== undefined) && data.pin === undefined) {
            let lastRes = null;
            if (data.admin_pin !== undefined) {
                const payload = { level: 'admin', pin: data.admin_pin || '' };
                if (data.current_pin !== undefined) payload.current_pin = data.current_pin;
                lastRes = await this.post('/api/auth/pin', payload);
            }
            if (data.control_pin !== undefined) {
                const payload = { level: 'control', pin: data.control_pin || '' };
                if (data.current_pin !== undefined) payload.current_pin = data.current_pin;
                lastRes = await this.post('/api/auth/pin', payload);
            }
            return lastRes;
        }
        const payload = {
            level: data.level || 'admin',
            pin: data.pin ?? '',
        };
        if (data.current_pin !== undefined) {
            payload.current_pin = data.current_pin;
        }
        return this.post('/api/auth/pin', payload);
    }

    async updateAuthPin(data = {}) {
        return this.setAuthPin(data);
    }

    async getAuthDevices() {
        return this.get('/api/auth/devices');
    }

    async listAuthDevices() {
        return this.getAuthDevices();
    }

    async deleteAuthDevice(id) {
        return this.delete(`/api/auth/devices/${encodeURIComponent(id)}`);
    }

    async revokeAuthDevice(id) {
        return this.deleteAuthDevice(id);
    }

    async getApiKeys() {
        return this.get('/api/auth/api-keys');
    }

    async listApiKeys() {
        return this.getApiKeys();
    }

    async getAuthApiKeys() {
        return this.getApiKeys();
    }

    async listAuthApiKeys() {
        return this.getApiKeys();
    }

    async createApiKey(nameOrOptions = '') {
        const name = typeof nameOrOptions === 'string' ? nameOrOptions : (nameOrOptions?.name ?? '');
        return this.post('/api/auth/api-keys', { name });
    }

    async createAuthApiKey(nameOrOptions = '') {
        return this.createApiKey(nameOrOptions);
    }

    async deleteApiKey(id) {
        return this.delete(`/api/auth/api-keys/${encodeURIComponent(id)}`);
    }

    async revokeApiKey(id) {
        return this.deleteApiKey(id);
    }

    async deleteAuthApiKey(id) {
        return this.deleteApiKey(id);
    }

    async revokeAuthApiKey(id) {
        return this.deleteApiKey(id);
    }
}

// Clean up any legacy localStorage values before creating API instance
MatrixAPI.cleanupLegacyStorage();

// Create global API instance
window.ApiError = ApiError;
window.api = new MatrixAPI();
