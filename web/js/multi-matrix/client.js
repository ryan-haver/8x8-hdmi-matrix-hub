/**
 * The multi-matrix requests of docs/api/MULTI_MATRIX_API_V1.md, one method each.
 * They go through api.js, so a missing PIN is asked for there and the request is repeated.
 * Every method returns the `data` of the answer. A failure is an ApiError: `code` is the hub's
 * code, `message` its text, and `body.details` says where the mistake is.
 */
const multiMatrixApi = (() => {
    const call = async (method, path, body) => {
        const answer = await window.api._request(method, `/api/multi-matrix${path}`, {
            body,
            message: (response, failure) => failure?.error || `HTTP ${response.status}`,
        });
        return answer.data;
    };
    const id = encodeURIComponent;
    return {
        state: () => call('GET', ''),
        setup: () => call('GET', '/setup'),
        saveSetup: (revision, setup, logins = {}) => call('PUT', '/setup', { revision, setup, logins }),
        devices: () => call('GET', '/devices'),
        identify: (address) => call('POST', '/devices/identify', address),
        /** Only after a person has made sure that the last command can no longer arrive. */
        release: (deviceId, fence, reason) =>
            call('POST', `/devices/${id(deviceId)}/release`, { ...fence, reason, command_cannot_arrive: true }),
        scenes: () => call('GET', '/scenes'),
        saveScene: (revision, scene) => call('PUT', `/scenes/${id(scene.scene_id)}`, { revision, scene }),
        deleteScene: (sceneId, revision) => call('DELETE', `/scenes/${id(sceneId)}?revision=${id(revision)}`),
        preview: (sceneId) => call('POST', `/scenes/${id(sceneId)}/preview`),
        previewDraft: (scene) => call('POST', '/preview', { scene }),
        /** Use one key per press of the user, and the same key when the answer to it got lost. */
        run: (sceneId, idempotencyKey, previewDigest = null) =>
            call('POST', `/scenes/${id(sceneId)}/run`, {
                idempotency_key: idempotencyKey,
                preview_digest: previewDigest,
            }),
        runState: (runId) => call('GET', `/runs/${id(runId)}`),
        cancel: (runId) => call('POST', `/runs/${id(runId)}/cancel`),
        triggers: () => call('GET', '/triggers'),
        /** `timeZone` is the one the user saw with the time. The hub refuses the change when it has another one now. */
        saveTrigger: (revision, trigger, timeZone) =>
            call('PUT', `/triggers/${id(trigger.trigger_id)}`, { revision, trigger, time_zone: timeZone }),
        deleteTrigger: (triggerId, revision) =>
            call('DELETE', `/triggers/${id(triggerId)}?revision=${id(revision)}`),
        press: (triggerId, eventId) => call('POST', `/triggers/${id(triggerId)}/press`, { event_id: eventId }),
        history: (triggerId) => call('GET', `/triggers/${id(triggerId)}/history`),
    };
})();
window.multiMatrixApi = multiMatrixApi;
