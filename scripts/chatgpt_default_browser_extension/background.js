const BRIDGE_BASE = "http://127.0.0.1:18765";
const CHATGPT_URL = "https://chatgpt.com/";
const TAB_MAP_KEY = "timelineSopHandoffTabs";
const PENDING_ALARM = "timeline-sop-pending-jobs";

const DIAGNOSTIC_EVENTS = new Set([
    "extension_worker_started",
    "extension_pending_polled",
    "content_script_loaded",
    "page_probe",
    "bridge_request_failed",
    "job_offered",
    "background_tab_created",
    "job_accepted",
    "handoff_started",
    "prompt_submit_attempted",
    "prompt_submitted",
    "handoff_failed",
]);
const DIAGNOSTIC_STAGES = new Set([
    "worker",
    "page",
    "bridge_poll",
    "dispatch",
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
]);
const DIAGNOSTIC_ERROR_CODES = new Set([
    "network_error",
    "http_error",
    "invalid_response",
    "runtime_unavailable",
    "composer_missing",
    "composer_has_draft",
    "project_unavailable",
    "new_conversation_failed",
    "send_button_missing",
    "chatgpt_dom_error",
    "chatgpt_submit_unconfirmed",
    "tab_closed_before_send",
    "tab_closed_after_submit_attempt",
    "handoff_timeout",
    "extension_not_polling",
    "tab_creation_unconfirmed",
    "extension_origin_rejected",
    "timeout",
]);

let queueScanRunning = false;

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
        "message_match",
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
    if (SUBMISSION_PROOFS.has(input.submission_proof)) output.submission_proof = input.submission_proof;
    if (Number.isInteger(input.timeline_number) && input.timeline_number >= 1 && input.timeline_number <= 999) {
        output.timeline_number = input.timeline_number;
    }
    if (typeof input.job_id === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(input.job_id)) {
        output.job_id = input.job_id;
    }
    if (Number.isInteger(input.http_status) && input.http_status >= 100 && input.http_status <= 599) {
        output.http_status = input.http_status;
    }
    if (Number.isInteger(input.job_count) && input.job_count >= 0 && input.job_count <= 100) {
        output.job_count = input.job_count;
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

async function removeJobTab(jobId) {
    const map = await readTabMap();
    if (Object.prototype.hasOwnProperty.call(map, jobId)) {
        delete map[jobId];
        await writeTabMap(map);
    }
}

async function confirmBackgroundTab(job) {
    const result = await requestBridge("/extension/progress", {
        method: "POST",
        payload: { job_id: job.job_id, event: "tab_created" },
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
    let tab = null;
    try {
        tab = await chrome.tabs.create({ url: "about:blank", active: false });
        map[job.job_id] = {
            tab_id: tab.id,
            timeline_number: job.timeline_number,
            created_at: new Date().toISOString(),
        };
        await writeTabMap(map);
        await chrome.tabs.update(tab.id, { url: CHATGPT_URL, active: false });
        await confirmBackgroundTab(job);
        await reportDiagnostic({
            event: "job_offered",
            stage: "dispatch",
            outcome: "offered",
            job_id: job.job_id,
            timeline_number: job.timeline_number,
        });
    } catch (error) {
        if (tab?.id !== undefined) {
            try { await chrome.tabs.remove(tab.id); } catch { /* already closed */ }
        }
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
        const extensionVersion = chrome.runtime.getManifest().version;
        const response = await requestBridge(
            `/extension/pending?extension_version=${encodeURIComponent(extensionVersion)}`
        );
        const jobs = Array.isArray(response.jobs) ? response.jobs : [];
        await reportDiagnostic({
            event: "extension_pending_polled",
            stage: "bridge_poll",
            outcome: jobs.length ? "offered" : "ready",
            job_count: jobs.length,
            extension_version: extensionVersion,
        });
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
        if (value?.tab_id === tabId) return { job_id: jobId, timeline_number: value.timeline_number };
    }
    return null;
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (message?.type === "timeline-sop-diagnostic") {
        reportDiagnostic(message.diagnostic).then((accepted) => sendResponse({ ok: accepted }));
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
        requestBridge("/extension/progress", { method: "POST", payload: message.progress || {} })
            .then((result) => sendResponse({ ok: true, ...result }))
            .catch((error) => sendResponse({ ok: false, error_code: error.code || "network_error" }));
        return true;
    }

    if (message?.type === "timeline-sop-job-finished") {
        removeJobTab(String(message.job_id || "")).then(() => sendResponse({ ok: true }));
        return true;
    }

    return false;
});

chrome.tabs.onRemoved.addListener((tabId) => {
    void (async () => {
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
