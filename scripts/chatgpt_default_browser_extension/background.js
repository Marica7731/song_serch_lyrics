const BRIDGE_BASE = "http://127.0.0.1:18765";
importScripts("job_payload.js");

const CHATGPT_URL = "https://chatgpt.com/";
const TAB_MAP_KEY = "timelineSopHandoffTabs";
const PREPARED_TAB_MAP_KEY = "timelineSopPreparedTabs";
const SUBMISSION_TRACKS_KEY = "timelineSopSubmissionTracks";
const SUBMISSION_TRACK_TTL_MS = 5 * 60 * 1000;
const PENDING_ALARM = "timeline-sop-pending-jobs";

const DIAGNOSTIC_EVENTS = new Set([
    "extension_worker_started",
    "extension_pending_polled",
    "content_script_loaded",
    "page_probe",
    "bridge_request_failed",
    "job_offered",
    "background_tab_created",
    "background_tab_attached",
    "background_tab_open_failed",
    "chatgpt_tab_page_ready",
    "runner_tab_open_requested",
    "job_accepted",
    "handoff_started",
    "composer_fill_checked",
    "prompt_submit_attempted",
    "prompt_submitted",
    "chatgpt_api_request_started",
    "chatgpt_api_response",
    "handoff_failed",
]);
const DIAGNOSTIC_STAGES = new Set([
    "worker",
    "page",
    "bridge_poll",
    "dispatch",
    "prepare_tab",
    "prepare_conversation",
    "submit_prompt",
    "runner",
]);
const DIAGNOSTIC_OUTCOMES = new Set([
    "started",
    "ready",
    "not_ready",
    "succeeded",
    "failed",
    "failed_before_send",
    "unknown_or_failed",
    "queued",
    "offered",
    "accepted",
    "submitting",
    "submitted",
]);
const SUBMISSION_PROOFS = new Set([
    "user_message_match",
    "user_message_count",
    "conversation_turn_count",
    "generation_control",
    "chatgpt_api_2xx",
    "chatgpt_api_rejection",
]);
const DIAGNOSTIC_ERROR_CODES = new Set([
    "network_error",
    "http_error",
    "invalid_response",
    "runtime_unavailable",
    "composer_missing",
    "composer_text_mismatch",
    "composer_has_draft",
    "project_unavailable",
    "new_conversation_failed",
    "send_button_missing",
    "chatgpt_dom_error",
    "chatgpt_submit_unconfirmed",
    "chatgpt_http_error",
    "tab_closed_before_send",
    "tab_closed_after_submit_attempt",
    "handoff_timeout",
    "extension_not_polling",
    "tab_creation_unconfirmed",
    "tab_preparation_missing",
    "extension_origin_rejected",
    "timeout",
]);
const CONVERSATION_REQUEST_URLS = [
    "https://chatgpt.com/backend-api/conversation*",
    "https://chatgpt.com/backend-api/f/conversation*",
];

let queueScanRunning = false;
const submissionResponseDelivery = new Set();
const requestTrackingWrites = new Map();

function safeDiagnostic(input) {
    if (!input || typeof input !== "object") return null;
    const output = {};
    if (DIAGNOSTIC_EVENTS.has(input.event)) output.event = input.event;
    if (DIAGNOSTIC_STAGES.has(input.stage)) output.stage = input.stage;
    if (!output.event || !output.stage) return null;
    if (DIAGNOSTIC_OUTCOMES.has(input.outcome)) output.outcome = input.outcome;
    if (DIAGNOSTIC_ERROR_CODES.has(input.error_code)) output.error_code = input.error_code;
    if (input.page_host === "chatgpt.com" || input.page_host === "other") output.page_host = input.page_host;
    for (const field of [
        "visible",
        "has_composer",
        "composer_empty",
        "request_observed",
        "composer_text_match",
        "message_match",
        "send_button_present",
        "send_button_enabled",
        "route_changed",
        "stop_control_present",
    ]) {
        if (typeof input[field] === "boolean") output[field] = input[field];
    }
    for (const field of [
        "user_message_count_before",
        "user_message_count_after",
        "conversation_turn_count_before",
        "conversation_turn_count_after",
    ]) {
        if (Number.isInteger(input[field]) && input[field] >= 0 && input[field] <= 5000) {
            output[field] = input[field];
        }
    }
    for (const field of ["expected_text_length", "composer_text_length"]) {
        if (Number.isInteger(input[field]) && input[field] >= 0 && input[field] <= 2_000_000) {
            output[field] = input[field];
        }
    }
    if (SUBMISSION_PROOFS.has(input.submission_proof)) output.submission_proof = input.submission_proof;
    if (Number.isInteger(input.timeline_number) && input.timeline_number >= 1 && input.timeline_number <= 999) {
        output.timeline_number = input.timeline_number;
    }
    if (typeof input.job_id === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(input.job_id)) {
        output.job_id = input.job_id;
    }
    if (typeof input.tab_request_id === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(input.tab_request_id)) {
        output.tab_request_id = input.tab_request_id;
    }
    if (Number.isInteger(input.http_status) && input.http_status >= 100 && input.http_status <= 599) {
        output.http_status = input.http_status;
    }
    if (Number.isInteger(input.job_count) && input.job_count >= 0 && input.job_count <= 100) {
        output.job_count = input.job_count;
    }
    if (Number.isInteger(input.tab_request_count) && input.tab_request_count >= 0 && input.tab_request_count <= 100) {
        output.tab_request_count = input.tab_request_count;
    }
    if (typeof input.extension_version === "string" && /^\d{1,3}(?:\.\d{1,3}){1,3}$/.test(input.extension_version)) {
        output.extension_version = input.extension_version;
    }
    return output;
}

async function requestBridge(path, { method = "GET", payload } = {}) {
    let response;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5_000);
    try {
        response = await fetch(`${BRIDGE_BASE}${path}`, {
            method,
            headers: payload === undefined ? { Accept: "application/json" } : {
                "Content-Type": "application/json",
                Accept: "application/json",
            },
            body: payload === undefined ? undefined : JSON.stringify(payload),
            cache: "no-store",
            signal: controller.signal,
        });
    } catch {
        const error = new Error(controller.signal.aborted ? "timeout" : "network_error");
        error.code = controller.signal.aborted ? "timeout" : "network_error";
        throw error;
    } finally {
        clearTimeout(timeout);
    }
    const result = await response.json().catch(() => null);
    if (!response.ok) {
        const error = new Error("http_error");
        error.code = "http_error";
        error.status = response.status;
        throw error;
    }
    if (!result || typeof result !== "object") {
        const error = new Error("invalid_response");
        error.code = "invalid_response";
        throw error;
    }
    return result;
}

async function reportDiagnostic(input) {
    const diagnostic = safeDiagnostic(input);
    if (!diagnostic) return false;
    const status = diagnostic.outcome || diagnostic.error_code || "recorded";
    console.info(`[Timeline SOP] ${diagnostic.event} stage=${diagnostic.stage} status=${status}`);
    try {
        await requestBridge("/extension/diagnostic", { method: "POST", payload: diagnostic });
        return true;
    } catch (error) {
        console.warn(`[Timeline SOP] diagnostic delivery failed code=${error.code || "network_error"}`);
        return false;
    }
}

async function readTabMap() {
    const value = await chrome.storage.session.get(TAB_MAP_KEY);
    return value[TAB_MAP_KEY] && typeof value[TAB_MAP_KEY] === "object" ? value[TAB_MAP_KEY] : {};
}

async function writeTabMap(value) {
    await chrome.storage.session.set({ [TAB_MAP_KEY]: value });
}

async function readPreparedTabMap() {
    const value = await chrome.storage.session.get(PREPARED_TAB_MAP_KEY);
    return value[PREPARED_TAB_MAP_KEY] && typeof value[PREPARED_TAB_MAP_KEY] === "object"
        ? value[PREPARED_TAB_MAP_KEY]
        : {};
}

async function writePreparedTabMap(value) {
    await chrome.storage.session.set({ [PREPARED_TAB_MAP_KEY]: value });
}

async function readSubmissionTracks() {
    const value = await chrome.storage.session.get(SUBMISSION_TRACKS_KEY);
    return value[SUBMISSION_TRACKS_KEY] && typeof value[SUBMISSION_TRACKS_KEY] === "object"
        ? value[SUBMISSION_TRACKS_KEY]
        : {};
}

async function writeSubmissionTracks(value) {
    await chrome.storage.session.set({ [SUBMISSION_TRACKS_KEY]: value });
}

async function trackSubmissionAttempt(job, tabId) {
    const tabMap = await readTabMap();
    if (tabMap[job.job_id]?.tab_id !== tabId) return false;
    const tracks = await readSubmissionTracks();
    const now = Date.now();
    for (const [key, value] of Object.entries(tracks)) {
        if (!value || !Number.isFinite(value.attempted_at) || now - value.attempted_at > SUBMISSION_TRACK_TTL_MS) {
            delete tracks[key];
        }
    }
    tracks[String(tabId)] = {
        tab_id: tabId,
        job_id: job.job_id,
        timeline_number: job.timeline_number,
        attempted_at: now,
        extension_version: chrome.runtime.getManifest().version,
        request_ids: [],
        response_seen: false,
        pending_response: null,
    };
    await writeSubmissionTracks(tracks);
    return true;
}

function isConversationRequest(details) {
    if (!details || details.method !== "POST" || details.type !== "xmlhttprequest" || details.frameId !== 0) {
        return false;
    }
    try {
        const url = new URL(details.url);
        if (url.protocol !== "https:" || url.hostname !== "chatgpt.com" ||
            !/^\/backend-api\/(?:f\/)?conversation(?:\/|$)/.test(url.pathname)) return false;
        if (details.initiator) {
            const initiator = new URL(details.initiator);
            if (initiator.protocol !== "https:" || initiator.hostname !== "chatgpt.com") return false;
        }
        return true;
    } catch {
        return false;
    }
}

async function recordChatGPTRequest(details) {
    if (!isConversationRequest(details) || !Number.isInteger(details.tabId) || details.tabId < 0 ||
        typeof details.requestId !== "string" || !details.requestId) return;
    const tracks = await readSubmissionTracks();
    const key = String(details.tabId);
    const track = tracks[key];
    if (!track || track.response_seen || track.pending_response ||
        Date.now() - Number(track.attempted_at || 0) > SUBMISSION_TRACK_TTL_MS) return;
    const requestIds = Array.isArray(track.request_ids) ? track.request_ids : [];
    if (requestIds.some((item) => item?.request_id === details.requestId)) return;
    requestIds.push({ request_id: details.requestId, started_at: Date.now() });
    track.request_ids = requestIds.slice(-8);
    tracks[key] = track;
    await writeSubmissionTracks(tracks);
    void reportDiagnostic({
        event: "chatgpt_api_request_started",
        stage: "submit_prompt",
        outcome: "started",
        job_id: track.job_id,
        timeline_number: track.timeline_number,
        extension_version: track.extension_version,
        request_observed: true,
    }).catch((error) => {
        console.warn(`[Timeline SOP] ChatGPT request diagnostic failed code=${error.code || "bridge_error"}`);
    });
}

async function flushSubmissionResponse(tabId) {
    if (!Number.isInteger(tabId) || tabId < 0) return false;
    const key = String(tabId);
    if (submissionResponseDelivery.has(key)) return false;
    const tracks = await readSubmissionTracks();
    const track = tracks[key];
    const receipt = track?.pending_response;
    if (!track || !receipt || track.response_seen ||
        Date.now() - Number(track.attempted_at || 0) > SUBMISSION_TRACK_TTL_MS) return false;

    submissionResponseDelivery.add(key);
    try {
        const result = await requestBridge("/extension/progress", {
            method: "POST",
            payload: {
                job_id: track.job_id,
                event: "chatgpt_api_response",
                submission_proof: receipt.submission_proof,
                http_status: receipt.http_status,
                extension_version: track.extension_version,
            },
        });
        if (result.accepted !== true) {
            console.warn(`[Timeline SOP] ChatGPT response receipt not accepted status=${result.status || "unknown"}`);
            return false;
        }
        track.response_seen = true;
        track.response_seen_at = Date.now();
        track.http_status = receipt.http_status;
        track.submission_proof = receipt.submission_proof;
        track.pending_response = null;
        tracks[key] = track;
        await writeSubmissionTracks(tracks);
        try {
            await chrome.tabs.sendMessage(tabId, {
                type: "timeline-sop-api-submission-proof",
                job_id: track.job_id,
                outcome: receipt.submission_proof === "chatgpt_api_2xx" ? "submitted" : "rejected",
                submission_proof: receipt.submission_proof,
                http_status: receipt.http_status,
                accepted: result.accepted === true,
                status: result.status,
            });
        } catch {
            // The local bridge is authoritative even if the content script has already ended its wait.
        }
        return true;
    } catch (error) {
        console.warn(`[Timeline SOP] ChatGPT response receipt delivery failed code=${error.code || "network_error"}`);
        return false;
    } finally {
        submissionResponseDelivery.delete(key);
    }
}

async function recordChatGPTResponse(details) {
    if (!isConversationRequest(details) || !Number.isInteger(details.tabId) || details.tabId < 0 ||
        typeof details.requestId !== "string" || !details.requestId) return;
    const trackingWrite = requestTrackingWrites.get(details.requestId);
    if (trackingWrite) {
        try {
            await trackingWrite;
        } catch {
            return;
        }
    }
    const tracks = await readSubmissionTracks();
    const key = String(details.tabId);
    const track = tracks[key];
    if (!track || track.response_seen || track.pending_response ||
        Date.now() - Number(track.attempted_at || 0) > SUBMISSION_TRACK_TTL_MS) return;
    if (!(Array.isArray(track.request_ids) ? track.request_ids : []).some((item) => item?.request_id === details.requestId)) return;
    const statusCode = Number(details.statusCode);
    if (!Number.isInteger(statusCode) || statusCode < 200 || statusCode >= 600) return;

    // Keep only status metadata for the exact request ID observed after the submit attempt.
    // The response body is never read, and this listener never blocks or changes the request.
    track.pending_response = {
        request_id: details.requestId,
        http_status: statusCode,
        submission_proof: statusCode >= 200 && statusCode < 300
            ? "chatgpt_api_2xx"
            : "chatgpt_api_rejection",
        observed_at: Date.now(),
    };
    tracks[key] = track;
    await writeSubmissionTracks(tracks);
    await flushSubmissionResponse(details.tabId);
}

async function flushPendingSubmissionResponses() {
    const tracks = await readSubmissionTracks();
    const tabIds = Object.values(tracks)
        .filter((track) => track?.pending_response && Number.isInteger(track.tab_id))
        .map((track) => track.tab_id);
    for (const tabId of tabIds) await flushSubmissionResponse(tabId);
}

async function removeJobTab(jobId) {
    const map = await readTabMap();
    if (Object.prototype.hasOwnProperty.call(map, jobId)) {
        delete map[jobId];
        await writeTabMap(map);
    }
}

async function createPreparedTab(request) {
    const prepared = await readPreparedTabMap();
    const existing = prepared[request.request_id];
    if (existing?.tab_id !== undefined) {
        try {
            await chrome.tabs.get(existing.tab_id);
            return;
        } catch {
            delete prepared[request.request_id];
            await writePreparedTabMap(prepared);
        }
    }

    let tab = null;
    const extensionVersion = chrome.runtime.getManifest().version;
    try {
        tab = await chrome.tabs.create({ url: "about:blank", active: false });
        prepared[request.request_id] = {
            tab_id: tab.id,
            timeline_number: request.timeline_number,
            create_new_chat_on_draft: request.create_new_chat_on_draft === true,
            created_at: new Date().toISOString(),
        };
        await writePreparedTabMap(prepared);
        const result = await requestBridge("/extension/tab-progress", {
            method: "POST",
            payload: {
                request_id: request.request_id,
                event: "tab_created",
                extension_version: extensionVersion,
            },
        });
        if (!result.accepted) throw new Error("bridge_rejected_tab_created");
        await chrome.tabs.update(tab.id, { url: CHATGPT_URL, active: false });
        await reportDiagnostic({
            event: "background_tab_created",
            stage: "prepare_tab",
            outcome: "succeeded",
            tab_request_id: request.request_id,
            timeline_number: request.timeline_number,
            extension_version: extensionVersion,
        });
    } catch (error) {
        if (tab?.id !== undefined) {
            try { await chrome.tabs.remove(tab.id); } catch { /* already closed */ }
        }
        delete prepared[request.request_id];
        await writePreparedTabMap(prepared);
        try {
            await requestBridge("/extension/tab-progress", {
                method: "POST",
                payload: {
                    request_id: request.request_id,
                    event: "failed_before_send",
                    error_code: "runtime_unavailable",
                    extension_version: extensionVersion,
                },
            });
        } catch { /* the local runner records the bounded preparation timeout */ }
        console.warn(`[Timeline SOP] requested background tab failed code=${error?.message || "runtime_unavailable"}`);
    }
}

async function markPreparedTabPageReady(diagnostic, sender) {
    const tabId = sender?.tab?.id;
    if (!Number.isInteger(tabId) || diagnostic?.event !== "page_probe" ||
        diagnostic.has_composer !== true) return;
    const prepared = await readPreparedTabMap();
    const entry = Object.entries(prepared).find(([, value]) => value?.tab_id === tabId);
    if (!entry) return;
    const [requestId, value] = entry;
    if (diagnostic.composer_empty !== true) {
        if (value.create_new_chat_on_draft === true && !Number.isInteger(value.draft_hold_tab_id) &&
            value.draft_recovery_tab_creating !== true) {
            value.draft_recovery_tab_creating = true;
            await writePreparedTabMap(prepared);
            let recoveryTab = null;
            try {
                recoveryTab = await chrome.tabs.create({ url: "about:blank", active: false });
                value.draft_hold_tab_id = tabId;
                value.draft_recovery_tab_created = true;
                delete value.draft_recovery_tab_creating;
                value.tab_id = recoveryTab.id;
                await writePreparedTabMap(prepared);
                await chrome.tabs.update(recoveryTab.id, { url: CHATGPT_URL, active: false });
                await reportDiagnostic({
                    event: "background_draft_recovery_tab_created",
                    stage: "prepare_tab",
                    outcome: "created",
                    tab_request_id: requestId,
                    timeline_number: value.timeline_number,
                    extension_version: chrome.runtime.getManifest().version,
                });
            } catch {
                if (Number.isInteger(recoveryTab?.id)) {
                    try { await chrome.tabs.remove(recoveryTab.id); } catch { /* already closed */ }
                }
                const current = await readPreparedTabMap();
                delete current[requestId];
                await writePreparedTabMap(current);
                const failure = await requestBridge("/extension/tab-progress", {
                    method: "POST",
                    payload: {
                        request_id: requestId,
                        event: "failed_before_send",
                        error_code: "new_conversation_failed",
                        has_composer: true,
                        composer_empty: false,
                        extension_version: chrome.runtime.getManifest().version,
                    },
                });
                if (failure.accepted) {
                    await reportDiagnostic({
                        event: "background_draft_recovery_tab_failed",
                        stage: "prepare_tab",
                        outcome: "failed_before_send",
                        error_code: "new_conversation_failed",
                        tab_request_id: requestId,
                        timeline_number: value.timeline_number,
                        extension_version: chrome.runtime.getManifest().version,
                    });
                }
            }
            return;
        }
        if (value.create_new_chat_on_draft === true && Number.isInteger(value.draft_hold_tab_id)) {
            if (value.draft_recovery_chat_started === true) return;
            value.draft_recovery_chat_started = true;
            await writePreparedTabMap(prepared);
            let recovery = null;
            try {
                recovery = await chrome.tabs.sendMessage(tabId, { type: "asr-start-independent-chat" });
            } catch {
                recovery = null;
            }
            if (recovery?.ok === true) return;
            if (!recovery?.error_code) {
                const current = await readPreparedTabMap();
                const currentEntry = current[requestId];
                if (currentEntry?.tab_id === tabId) {
                    currentEntry.draft_recovery_chat_started = false;
                    await writePreparedTabMap(current);
                }
                return;
            }
            const failure = await requestBridge("/extension/tab-progress", {
                method: "POST",
                payload: {
                    request_id: requestId,
                    event: "failed_before_send",
                    error_code: recovery.error_code,
                    has_composer: true,
                    composer_empty: false,
                    extension_version: chrome.runtime.getManifest().version,
                },
            });
            if (failure.accepted) {
                const current = await readPreparedTabMap();
                delete current[requestId];
                await writePreparedTabMap(current);
                await reportDiagnostic({
                    event: "handoff_failed",
                    stage: "prepare_tab",
                    outcome: "failed_before_send",
                    error_code: recovery.error_code,
                    tab_request_id: requestId,
                    timeline_number: value.timeline_number,
                    has_composer: true,
                    composer_empty: false,
                    extension_version: chrome.runtime.getManifest().version,
                });
            }
            return;
        }
        const failure = await requestBridge("/extension/tab-progress", {
            method: "POST",
            payload: {
                request_id: requestId,
                event: "failed_before_send",
                error_code: "composer_has_draft",
                has_composer: true,
                composer_empty: false,
                extension_version: chrome.runtime.getManifest().version,
            },
        });
        if (failure.accepted) {
            delete prepared[requestId];
            await writePreparedTabMap(prepared);
            await reportDiagnostic({
                event: "handoff_failed",
                stage: "prepare_tab",
                outcome: "failed_before_send",
                error_code: "composer_has_draft",
                tab_request_id: requestId,
                timeline_number: value.timeline_number,
                has_composer: true,
                composer_empty: false,
                extension_version: chrome.runtime.getManifest().version,
            });
        }
        return;
    }
    if (diagnostic.outcome !== "ready") return;
    const result = await requestBridge("/extension/tab-progress", {
        method: "POST",
        payload: {
            request_id: requestId,
            event: "page_ready",
            has_composer: true,
            composer_empty: true,
            extension_version: chrome.runtime.getManifest().version,
        },
    });
    if (result.accepted) {
        await reportDiagnostic({
            event: "chatgpt_tab_page_ready",
            stage: "prepare_tab",
            outcome: "ready",
            tab_request_id: requestId,
            timeline_number: value.timeline_number,
            has_composer: true,
            composer_empty: true,
            extension_version: chrome.runtime.getManifest().version,
        });
    }
}

async function confirmBackgroundTab(job) {
    const result = await requestBridge("/extension/progress", {
        method: "POST",
        payload: {
            job_id: job.job_id,
            event: "tab_created",
            extension_version: chrome.runtime.getManifest().version,
        },
    });
    if (!result.accepted) throw new Error("bridge_rejected_tab_created");
    await reportDiagnostic({
        event: "background_tab_created",
        stage: "dispatch",
        outcome: "succeeded",
        job_id: job.job_id,
        timeline_number: job.timeline_number,
    });
}

async function createHandoffTab(job) {
    const map = await readTabMap();
    if (map[job.job_id]) {
        let exists = false;
        try {
            await chrome.tabs.get(map[job.job_id].tab_id);
            exists = true;
        } catch {
            delete map[job.job_id];
        }
        if (exists) {
            await confirmBackgroundTab(job);
            return;
        }
    }
    const requestId = String(job.prepared_tab_request_id || "");
    const prepared = await readPreparedTabMap();
    const entry = prepared[requestId];
    if (!requestId || !entry || !Number.isInteger(entry.tab_id)) {
        try {
            await requestBridge("/extension/progress", {
                method: "POST",
                payload: { job_id: job.job_id, event: "failed_before_send", error_code: "tab_preparation_missing" },
            });
        } catch { /* the runner records the job failure */ }
        await reportDiagnostic({
            event: "background_tab_open_failed",
            stage: "prepare_tab",
            outcome: "failed_before_send",
            error_code: "tab_preparation_missing",
            job_id: job.job_id,
            timeline_number: job.timeline_number,
        });
        return;
    }
    try {
        await chrome.tabs.get(entry.tab_id);
        map[job.job_id] = {
            tab_id: entry.tab_id,
            ...buildHandoffJobRecord(job),
            prepared_tab_request_id: requestId,
            attached_at: new Date().toISOString(),
        };
        await writeTabMap(map);
        delete prepared[requestId];
        await writePreparedTabMap(prepared);
        await confirmBackgroundTab(job);
        await reportDiagnostic({
            event: "job_offered",
            stage: "dispatch",
            outcome: "offered",
            job_id: job.job_id,
            timeline_number: job.timeline_number,
        });
    } catch (error) {
        await removeJobTab(job.job_id);
        try {
            await requestBridge("/extension/progress", {
                method: "POST",
                payload: { job_id: job.job_id, event: "failed_before_send", error_code: "runtime_unavailable" },
            });
        } catch { /* bridge timeout will preserve the failure as unconfirmed */ }
        console.warn(`[Timeline SOP] background tab creation failed code=${error?.message || "runtime_unavailable"}`);
    }
}

async function scanPendingJobs() {
    if (queueScanRunning) return;
    queueScanRunning = true;
    try {
        await flushPendingSubmissionResponses();
        const extensionVersion = chrome.runtime.getManifest().version;
        const response = await requestBridge(
            `/extension/pending?extension_version=${encodeURIComponent(extensionVersion)}`
        );
        const jobs = Array.isArray(response.jobs) ? response.jobs : [];
        const tabRequests = Array.isArray(response.tab_requests) ? response.tab_requests : [];
        await reportDiagnostic({
            event: "extension_pending_polled",
            stage: "bridge_poll",
            outcome: jobs.length || tabRequests.length ? "offered" : "ready",
            job_count: jobs.length,
            tab_request_count: tabRequests.length,
            extension_version: extensionVersion,
        });
        for (const request of tabRequests) {
            if (typeof request?.request_id === "string" && Number.isInteger(request.timeline_number)) {
                await createPreparedTab(request);
            }
        }
        for (const job of jobs) {
            if (typeof job?.job_id === "string" && Number.isInteger(job.timeline_number)) {
                await createHandoffTab(job);
            }
        }
    } catch (error) {
        console.warn(`[Timeline SOP] pending-job scan failed code=${error.code || "network_error"}`);
        await reportDiagnostic({
            event: "bridge_request_failed",
            stage: "bridge_poll",
            outcome: "failed",
            error_code: error.code || "network_error",
            http_status: error.status,
        });
    } finally {
        queueScanRunning = false;
    }
}

async function jobForTab(tabId) {
    const map = await readTabMap();
    for (const [jobId, value] of Object.entries(map)) {
        if (value?.tab_id === tabId) return buildJobForTab(jobId, value);
    }
    return null;
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (message?.type === "timeline-sop-diagnostic") {
        Promise.all([
            reportDiagnostic(message.diagnostic),
            markPreparedTabPageReady(message.diagnostic, sender).catch(() => false),
        ]).then(([accepted]) => sendResponse({ ok: accepted }));
        return true;
    }

    if (message?.type === "timeline-sop-poll") {
        const tabId = sender?.tab?.id;
        if (!Number.isInteger(tabId)) {
            sendResponse({ ok: true, job: null });
            return false;
        }
        jobForTab(tabId).then(async (job) => {
            if (!job) return { ok: true, job: null };
            const page = { ...(message.page || {}), job_id: job.job_id };
            const result = await requestBridge("/extension/next", { method: "POST", payload: page });
            if (result.job) {
                await reportDiagnostic({
                    event: "job_accepted",
                    stage: "dispatch",
                    outcome: "accepted",
                    job_id: job.job_id,
                    timeline_number: job.timeline_number,
                });
            }
            return { ok: true, ...result };
        }).then(sendResponse).catch((error) => {
            const code = error.code || "network_error";
            reportDiagnostic({
                event: "bridge_request_failed",
                stage: "bridge_poll",
                outcome: "failed",
                error_code: code,
                http_status: error.status,
            });
            sendResponse({ ok: false, job: null, error_code: code });
        });
        return true;
    }

    if (message?.type === "timeline-sop-progress") {
        const progress = message.progress || {};
        const tabId = sender?.tab?.id;
        (async () => {
            if (progress.event === "prompt_submit_attempted") {
                if (!Number.isInteger(tabId) || !(await trackSubmissionAttempt(progress, tabId))) {
                    throw Object.assign(new Error("submission_tab_job_mismatch"), { code: "submission_tab_job_mismatch" });
                }
            }
            const result = await requestBridge("/extension/progress", { method: "POST", payload: progress });
            if (progress.event === "prompt_submit_attempted" && result.accepted !== true) {
                const tracks = await readSubmissionTracks();
                delete tracks[String(tabId)];
                await writeSubmissionTracks(tracks);
            }
            return result;
        })()
            .then((result) => sendResponse({ ok: true, ...result }))
            .catch((error) => sendResponse({ ok: false, error_code: error.code || "network_error" }));
        return true;
    }

    if (message?.type === "timeline-sop-answer") {
        const tabId = sender?.tab?.id;
        const jobId = String(message.job_id || "");
        const answer = typeof message.answer === "string" ? message.answer : "";
        (async () => {
            if (!Number.isInteger(tabId) || !jobId || !answer.trim() || answer.length > 500_000) {
                throw Object.assign(new Error("answer_capture_payload_invalid"), { code: "answer_capture_payload_invalid" });
            }
            const current = await jobForTab(tabId);
            if (!current || current.job_id !== jobId) {
                throw Object.assign(new Error("answer_capture_tab_job_mismatch"), { code: "answer_capture_tab_job_mismatch" });
            }
            return requestBridge("/extension/answer", {
                method: "POST",
                payload: { job_id: jobId, answer },
            });
        })()
            .then((result) => sendResponse({ ok: result?.accepted === true, ...result }))
            .catch((error) => sendResponse({ ok: false, error_code: error.code || "network_error" }));
        return true;
    }

    if (message?.type === "timeline-sop-job-finished") {
        removeJobTab(String(message.job_id || "")).then(() => sendResponse({ ok: true }));
        return true;
    }

    return false;
});

if (chrome.webRequest?.onBeforeRequest) {
    chrome.webRequest.onBeforeRequest.addListener(
        (details) => {
            const requestId = typeof details?.requestId === "string" ? details.requestId : "";
            const tracking = recordChatGPTRequest(details);
            if (requestId) requestTrackingWrites.set(requestId, tracking);
            void tracking.then(
                () => {
                    if (requestTrackingWrites.get(requestId) === tracking) requestTrackingWrites.delete(requestId);
                },
                (error) => {
                    if (requestTrackingWrites.get(requestId) === tracking) requestTrackingWrites.delete(requestId);
                    console.warn(`[Timeline SOP] ChatGPT request observation failed code=${error.code || "bridge_error"}`);
                }
            );
        },
        { urls: CONVERSATION_REQUEST_URLS, types: ["xmlhttprequest"] }
    );
}

if (chrome.webRequest?.onHeadersReceived) {
    chrome.webRequest.onHeadersReceived.addListener(
        (details) => {
            void recordChatGPTResponse(details).catch((error) => {
                console.warn(`[Timeline SOP] ChatGPT response receipt failed code=${error.code || "bridge_error"}`);
            });
        },
        {
            urls: CONVERSATION_REQUEST_URLS,
            types: ["xmlhttprequest"],
        }
    );
}

chrome.tabs.onRemoved.addListener((tabId) => {
    void (async () => {
        const prepared = await readPreparedTabMap();
        const preparedEntry = Object.entries(prepared).find(([, value]) => value?.tab_id === tabId);
        if (preparedEntry) {
            const [requestId] = preparedEntry;
            delete prepared[requestId];
            await writePreparedTabMap(prepared);
            try {
                await requestBridge("/extension/tab-progress", {
                    method: "POST",
                    payload: { request_id: requestId, event: "failed_before_send", error_code: "tab_closed_before_send" },
                });
            } catch { /* runner keeps the explicit tab-open failure in its receipt */ }
            return;
        }
        const map = await readTabMap();
        const entry = Object.entries(map).find(([, value]) => value?.tab_id === tabId);
        if (!entry) return;
        const [jobId] = entry;
        delete map[jobId];
        await writeTabMap(map);
        try {
            await requestBridge("/extension/tab-closed", {
                method: "POST",
                payload: { job_id: jobId },
            });
        } catch { /* the runner's bounded handoff timeout will record the unknown state */ }
    })();
});

chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm.name === PENDING_ALARM) void scanPendingJobs();
});

async function ensurePendingAlarm() {
    try {
        const existing = await chrome.alarms.get(PENDING_ALARM);
        if (existing) return;
    } catch { /* create below if the alarm API has no readable state yet */ }
    await chrome.alarms.create(PENDING_ALARM, { periodInMinutes: 0.5 });
}

function startWorker() {
    void reportDiagnostic({
        event: "extension_worker_started",
        stage: "worker",
        outcome: "started",
        extension_version: chrome.runtime.getManifest().version,
    });
    void ensurePendingAlarm().catch(() => {
        console.warn("[Timeline SOP] pending-job alarm could not be scheduled");
    });
    void scanPendingJobs();
}

chrome.runtime.onInstalled.addListener(startWorker);
chrome.runtime.onStartup.addListener(startWorker);
startWorker();
