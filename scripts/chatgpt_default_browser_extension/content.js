(() => {
    if (window.__timelineSopHandoffInstalled) return;
    window.__timelineSopHandoffInstalled = true;

    let polling = false;
    let handlingJob = false;
    let terminalJob = false;
    let lastProbeSignature = "";
    let lastProbeAt = 0;
    let lastPollFailureAt = 0;
    const apiSubmissionReceipts = new Map();

    const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

    chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
        if (message?.type === "asr-start-independent-chat") {
            startIndependentChatFromDraft()
                .then(sendResponse)
                .catch(() => sendResponse({ ok: false, error_code: "new_conversation_failed" }));
            return true;
        }
        if (message?.type !== "timeline-sop-api-submission-proof" ||
            typeof message.job_id !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(message.job_id)) {
            return false;
        }
        apiSubmissionReceipts.set(message.job_id, {
            outcome: message.outcome === "submitted" ? "submitted" : "rejected",
            submissionProof: message.submission_proof === "chatgpt_api_2xx"
                ? "chatgpt_api_2xx"
                : "chatgpt_api_rejection",
            httpStatus: Number.isInteger(message.http_status) ? message.http_status : undefined,
            accepted: message.accepted === true,
            status: typeof message.status === "string" ? message.status : "",
        });
        return false;
    });

    function findComposer() {
        return document.querySelector(
            "#prompt-textarea, textarea[data-testid='prompt-textarea'], " +
            "[contenteditable='true'][data-testid='prompt-textarea'], " +
            "[contenteditable='true'][role='textbox']"
        );
    }

    function composerText(composer) {
        if (!composer) return "";
        if ("value" in composer) return String(composer.value || "").trim();
        return String(composer.innerText || composer.textContent || "").trim();
    }

    function pageStatus() {
        const composer = findComposer();
        return {
            origin: location.origin,
            has_composer: Boolean(composer),
            composer_empty: Boolean(composer && !composerText(composer)),
        };
    }

    function sendDiagnostic(event, stage, fields = {}) {
        const state = pageStatus();
        const diagnostic = {
            event,
            stage,
            page_host: location.hostname === "chatgpt.com" ? "chatgpt.com" : "other",
            visible: document.visibilityState === "visible",
            has_composer: state.has_composer,
            composer_empty: state.composer_empty,
            ...fields,
        };
        try {
            chrome.runtime.sendMessage({ type: "timeline-sop-diagnostic", diagnostic }, (response) => {
                if (chrome.runtime.lastError || response?.ok !== true) {
                    console.warn("[Timeline SOP] diagnostic was not accepted by the local bridge");
                }
            });
        } catch {
            console.warn("[Timeline SOP] extension runtime is unavailable for diagnostics");
        }
    }

    function reportProgress(event, job, errorCode = "", extra = {}) {
        const progress = {
            job_id: job.job_id,
            event,
            error_code: errorCode || undefined,
            ...extra,
        };
        return new Promise((resolve) => {
            try {
                chrome.runtime.sendMessage({ type: "timeline-sop-progress", progress }, (response) => {
                    if (chrome.runtime.lastError) {
                        resolve({ ok: false, accepted: false, error_code: "runtime_unavailable" });
                        return;
                    }
                    resolve(response || { ok: false, accepted: false, error_code: "invalid_response" });
                });
            } catch {
                resolve({ ok: false, accepted: false, error_code: "runtime_unavailable" });
            }
        });
    }

    function reportJobFinished(jobId) {
        try {
            chrome.runtime.sendMessage({ type: "timeline-sop-job-finished", job_id: jobId });
        } catch { /* a terminal bridge receipt is already authoritative */ }
    }

    function isGeneratingAnswer() {
        return Boolean(
            document.querySelector("button[data-testid='stop-button']") ||
            Array.from(document.querySelectorAll("button")).some((button) =>
                /^(stop|stop generating|停止|停止生成)$/i.test(
                    String(button.getAttribute("aria-label") || button.innerText || "").trim()
                )
            )
        );
    }

    async function waitForFinalAssistantAnswer(timeoutMs = 30 * 60_000) {
        const deadline = Date.now() + timeoutMs;
        let previousText = "";
        let stableSince = 0;
        while (Date.now() < deadline) {
            const text = globalThis.TimelineSopAnswerCapture.readFinalAssistantAnswer(document);
            if (text && !isGeneratingAnswer()) {
                if (text === previousText) {
                    if (!stableSince) stableSince = Date.now();
                    if (Date.now() - stableSince >= 6_000) return text;
                } else {
                    previousText = text;
                    stableSince = 0;
                }
            } else {
                previousText = text;
                stableSince = 0;
            }
            await sleep(1_000);
        }
        return "";
    }

    function reportCapturedAnswer(jobId, answer) {
        return new Promise((resolve) => {
            try {
                chrome.runtime.sendMessage({
                    type: "timeline-sop-answer",
                    job_id: jobId,
                    answer,
                }, (response) => {
                    if (chrome.runtime.lastError) {
                        resolve({ ok: false, error_code: "runtime_unavailable" });
                        return;
                    }
                    resolve(response || { ok: false, error_code: "invalid_response" });
                });
            } catch {
                resolve({ ok: false, error_code: "runtime_unavailable" });
            }
        });
    }

    async function reportCapturedAnswerUntilConfirmed(jobId, answer, timeoutMs = 30 * 60_000) {
        const deadline = Date.now() + timeoutMs;
        while (Date.now() < deadline) {
            const receipt = await reportCapturedAnswer(jobId, answer);
            if (receipt?.ok === true && receipt.status === "captured") return true;
            await sleep(5_000);
        }
        return false;
    }

    function reportPageProbe(force = false) {
        const state = pageStatus();
        const pageHost = location.hostname === "chatgpt.com" ? "chatgpt.com" : "other";
        const signature = JSON.stringify({
            pageHost,
            visible: document.visibilityState === "visible",
            hasComposer: state.has_composer,
            composerEmpty: state.composer_empty,
        });
        const now = Date.now();
        if (!force && signature === lastProbeSignature && now - lastProbeAt < 30_000) return;
        lastProbeSignature = signature;
        lastProbeAt = now;
        sendDiagnostic("page_probe", "page", {
            outcome: state.has_composer && state.composer_empty ? "ready" : "not_ready",
        });
    }

    function classifyError(error) {
        const message = String(error?.message || error || "");
        if (/runtime/i.test(message)) return "runtime_unavailable";
        if (/network/i.test(message)) return "network_error";
        if (/http/i.test(message)) return "http_error";
        if (/invalid response/i.test(message)) return "invalid_response";
        if (/unsent draft/i.test(message)) return "composer_has_draft";
        if (/composer text mismatch/i.test(message)) return "composer_text_mismatch";
        if (/composer/i.test(message)) return "composer_missing";
        if (/project/i.test(message)) return "project_unavailable";
        if (/new conversation/i.test(message)) return "new_conversation_failed";
        if (/send button/i.test(message)) return "send_button_missing";
        return "chatgpt_dom_error";
    }

    async function waitUntil(predicate, timeoutMs, intervalMs = 200) {
        const deadline = Date.now() + timeoutMs;
        while (Date.now() < deadline) {
            const value = predicate();
            if (value) return value;
            await sleep(intervalMs);
        }
        return null;
    }

    async function ensureNewConversation(projectId) {
        let composer = await waitUntil(findComposer, 60_000);
        if (!composer) throw new Error("ChatGPT composer is not available; nothing was sent");
        if (composerText(composer)) {
            throw new Error("The new ChatGPT composer contains an unsent draft; nothing was changed or sent");
        }

        if (projectId && !location.href.includes(projectId)) {
            const projectLink = Array.from(document.querySelectorAll("a[href]")).find((link) =>
                String(link.getAttribute("href") || "").includes(projectId)
            );
            if (!projectLink) {
                throw new Error("The configured ChatGPT project is not visible in the default browser; nothing was sent");
            }
            projectLink.click();
            const selected = await waitUntil(() => location.href.includes(projectId), 10_000);
            if (!selected) throw new Error("ChatGPT did not open the configured project; nothing was sent");
            composer = await waitUntil(findComposer, 10_000);
            if (!composer) throw new Error("The configured ChatGPT project has no available composer; nothing was sent");
            if (composerText(composer)) {
                throw new Error("The configured ChatGPT project composer contains an unsent draft; nothing was changed or sent");
            }
        }

        const hasMessages = document.querySelectorAll("[data-message-author-role]").length > 0;
        if (!hasMessages && !/\/c\//.test(location.pathname)) return composer;

        const newChat = document.querySelector("button[data-testid='new-chat-button']") ||
            Array.from(document.querySelectorAll("button")).find((button) =>
                /^(new chat|新聊天)$/i.test(String(button.getAttribute("aria-label") || button.innerText || "").trim())
            );
        if (!newChat) throw new Error("Could not start an independent ChatGPT conversation; nothing was sent");
        newChat.click();
        const freshComposer = await waitUntil(() => {
            const candidate = findComposer();
            const messagesRemain = document.querySelectorAll("[data-message-author-role]").length > 0;
            return candidate && !messagesRemain && !/\/c\//.test(location.pathname) ? candidate : null;
        }, 10_000);
        if (!freshComposer) throw new Error("ChatGPT did not open a new conversation; nothing was sent");
        if (composerText(freshComposer)) {
            throw new Error("The new ChatGPT composer is not empty; nothing was sent");
        }
        return freshComposer;
    }

    async function startIndependentChatFromDraft() {
        const composer = await waitUntil(findComposer, 15_000);
        if (!composer) return { ok: false, error_code: "composer_missing" };
        if (!composerText(composer)) {
            sendDiagnostic("page_probe", "page", { outcome: "ready" });
            return { ok: true };
        }
        const newChat = document.querySelector("button[data-testid='new-chat-button']") ||
            Array.from(document.querySelectorAll("button")).find((button) =>
                /^(new chat|新聊天)$/i.test(String(button.getAttribute("aria-label") || button.innerText || "").trim())
            );
        if (!newChat) return { ok: false, error_code: "new_conversation_failed" };
        newChat.click();
        const freshComposer = await waitUntil(() => {
            const candidate = findComposer();
            const messagesRemain = document.querySelectorAll("[data-message-author-role]").length > 0;
            return candidate && !messagesRemain && !/\/c\//.test(location.pathname) && !composerText(candidate)
                ? candidate
                : null;
        }, 15_000);
        if (!freshComposer) return { ok: false, error_code: "new_conversation_failed" };
        sendDiagnostic("page_probe", "page", { outcome: "ready" });
        return { ok: true };
    }

    function setComposerText(composer, text) {
        composer.focus();
        if (composer instanceof HTMLTextAreaElement || composer instanceof HTMLInputElement) {
            const prototype = composer instanceof HTMLTextAreaElement
                ? HTMLTextAreaElement.prototype
                : HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(prototype, "value")?.set;
            if (!setter) throw new Error("ChatGPT composer value setter is unavailable");
            setter.call(composer, text);
            composer.dispatchEvent(new InputEvent("input", {
                bubbles: true,
                inputType: "insertText",
                data: text,
            }));
            return;
        }

        document.execCommand("selectAll", false);
        const inserted = document.execCommand("insertText", false, text);
        if (!inserted) {
            composer.textContent = text;
            composer.dispatchEvent(new InputEvent("input", {
                bubbles: true,
                inputType: "insertText",
                data: text,
            }));
        }
    }

    function findSendButton() {
        return document.querySelector("button[data-testid='send-button']") ||
            Array.from(document.querySelectorAll("button")).find((button) => {
                const label = String(button.getAttribute("aria-label") || "").trim();
                return /^(send|发送提示|发送)$/i.test(label);
            });
    }

    function normalizeVisibleText(value) {
        return String(value || "")
            .replace(/[\u200B-\u200D\uFEFF]/g, "")
            .replace(/\s+/g, " ")
            .trim();
    }

    function submissionSnapshot() {
        const userMessages = Array.from(document.querySelectorAll("[data-message-author-role='user']"));
        const turnNodes = new Set([
            ...document.querySelectorAll("[data-testid^='conversation-turn']"),
            ...document.querySelectorAll("[data-message-author-role]")
        ]);
        return {
            userMessageCount: userMessages.length,
            conversationTurnCount: turnNodes.size,
            pathname: location.pathname,
        };
    }

    function submissionEvidence(expectedMessage, baseline) {
        const activeComposer = findComposer();
        const userMessages = Array.from(document.querySelectorAll("[data-message-author-role='user']"));
        const turnNodes = new Set([
            ...document.querySelectorAll("[data-testid^='conversation-turn']"),
            ...document.querySelectorAll("[data-message-author-role]")
        ]);
        const expected = normalizeVisibleText(expectedMessage);
        const messageMatch = Boolean(expected && [
            ...userMessages,
            ...turnNodes,
        ].some((node) => normalizeVisibleText(node.innerText || node.textContent).includes(expected)));
        const composerEmpty = Boolean(activeComposer && !composerText(activeComposer));
        const userMessageCount = userMessages.length;
        const conversationTurnCount = turnNodes.size;
        const routeChanged = location.pathname !== baseline.pathname;
        const stopControlPresent = Boolean(
            document.querySelector("button[data-testid='stop-button']") ||
            Array.from(document.querySelectorAll("button")).some((button) =>
                /^(stop generating|停止生成)$/i.test(
                    String(button.getAttribute("aria-label") || button.innerText || "").trim()
                )
            )
        );

        let proof = "";
        if (messageMatch) proof = "user_message_match";
        else if (userMessageCount > baseline.userMessageCount) proof = "user_message_count";
        else if (composerEmpty && conversationTurnCount > baseline.conversationTurnCount) proof = "conversation_turn_count";
        else if (composerEmpty && stopControlPresent) proof = "generation_control";

        return {
            confirmed: Boolean(proof && (messageMatch || composerEmpty)),
            proof,
            composerEmpty,
            userMessageCount,
            conversationTurnCount,
            messageMatch,
            routeChanged,
            stopControlPresent,
        };
    }

    async function waitForSubmitted(jobId, expectedMessage, baseline) {
        const deadline = Date.now() + 20_000;
        let latest = submissionEvidence(expectedMessage, baseline);
        while (Date.now() < deadline) {
            const apiReceipt = apiSubmissionReceipts.get(jobId);
            if (apiReceipt) {
                apiSubmissionReceipts.delete(jobId);
                if (apiReceipt.outcome === "submitted" && apiReceipt.accepted && apiReceipt.status === "submitted") {
                    return {
                        ...latest,
                        confirmed: true,
                        proof: apiReceipt.submissionProof,
                        httpStatus: apiReceipt.httpStatus,
                    };
                }
                if (apiReceipt.outcome === "rejected") {
                    return {
                        ...latest,
                        confirmed: false,
                        rejected: true,
                        proof: apiReceipt.submissionProof,
                        httpStatus: apiReceipt.httpStatus,
                    };
                }
            }
            latest = submissionEvidence(expectedMessage, baseline);
            if (latest.confirmed) return latest;
            await sleep(250);
        }
        return latest;
    }

    function submissionDiagnosticFields(evidence, baseline) {
        return {
            submission_proof: evidence.proof || undefined,
            http_status: evidence.httpStatus,
            composer_empty: evidence.composerEmpty,
            user_message_count_before: baseline.userMessageCount,
            user_message_count_after: evidence.userMessageCount,
            conversation_turn_count_before: baseline.conversationTurnCount,
            conversation_turn_count_after: evidence.conversationTurnCount,
            message_match: evidence.messageMatch,
            route_changed: evidence.routeChanged,
            stop_control_present: evidence.stopControlPresent,
        };
    }

    async function runJob(job) {
        const timelineNumber = Number.isInteger(job.timeline_number) ? job.timeline_number : undefined;
        const jobFields = { job_id: job.job_id, timeline_number: timelineNumber };
        let submissionAttempted = false;
        sendDiagnostic("handoff_started", "prepare_conversation", {
            ...jobFields,
            outcome: "started",
        });
        try {
            const accepted = await reportProgress("handoff_started", job);
            if (!accepted?.ok || accepted.accepted !== true) {
                throw new Error("The local bridge did not acknowledge the browser handoff");
            }
            const composer = await ensureNewConversation(String(job.project_id || ""));
            const baseline = submissionSnapshot();
            const expectedMessage = String(job.message || "");
            const expectedText = normalizeVisibleText(expectedMessage);
            setComposerText(composer, expectedMessage);
            const filledComposer = await waitUntil(() => {
                const current = findComposer();
                if (!current || normalizeVisibleText(composerText(current)) !== expectedText) return null;
                return current;
            }, 10_000);
            if (!filledComposer) {
                const current = findComposer();
                const actualText = normalizeVisibleText(composerText(current));
                sendDiagnostic("composer_fill_checked", "submit_prompt", {
                    ...jobFields,
                    outcome: "failed_before_send",
                    error_code: "composer_text_mismatch",
                    composer_text_match: false,
                    expected_text_length: expectedText.length,
                    composer_text_length: actualText.length,
                });
                throw new Error("ChatGPT composer text mismatch; nothing was sent");
            }
            const sendButton = await waitUntil(() => {
                const button = findSendButton();
                return button && !button.disabled && button.getAttribute("aria-disabled") !== "true"
                    ? button
                    : null;
            }, 10_000);
            if (!sendButton) {
                sendDiagnostic("composer_fill_checked", "submit_prompt", {
                    ...jobFields,
                    outcome: "failed_before_send",
                    error_code: "send_button_missing",
                    composer_text_match: true,
                    expected_text_length: expectedText.length,
                    composer_text_length: normalizeVisibleText(composerText(filledComposer)).length,
                    send_button_present: Boolean(findSendButton()),
                    send_button_enabled: false,
                });
                throw new Error("ChatGPT send button did not become available; nothing was sent");
            }
            sendDiagnostic("composer_fill_checked", "submit_prompt", {
                ...jobFields,
                outcome: "ready",
                composer_text_match: true,
                expected_text_length: expectedText.length,
                composer_text_length: normalizeVisibleText(composerText(filledComposer)).length,
                send_button_present: true,
                send_button_enabled: true,
            });

            apiSubmissionReceipts.delete(job.job_id);
            const attemptAck = await reportProgress("prompt_submit_attempted", job);
            if (!attemptAck?.ok || attemptAck.accepted !== true) {
                throw new Error("The local bridge did not acknowledge the prompt submission attempt; nothing was sent");
            }
            sendButton.click();
            submissionAttempted = true;
            const evidence = await waitForSubmitted(job.job_id, String(job.message || ""), baseline);
            const proofFields = submissionDiagnosticFields(evidence, baseline);
            if (evidence.rejected) {
                sendDiagnostic("handoff_failed", "submit_prompt", {
                    ...jobFields,
                    outcome: "failed",
                    error_code: "chatgpt_http_error",
                    ...proofFields,
                });
                return false;
            }
            if (!evidence.confirmed) {
                const lateAck = await reportProgress("unknown_or_failed", job, "chatgpt_submit_unconfirmed");
                if (lateAck?.accepted === true && lateAck.status === "submitted" && lateAck.submission_proof) {
                    sendDiagnostic("prompt_submitted", "submit_prompt", {
                        ...jobFields,
                        outcome: "succeeded",
                        submission_proof: lateAck.submission_proof,
                        http_status: lateAck.http_status,
                        ...proofFields,
                    });
                    return true;
                }
                sendDiagnostic("handoff_failed", "submit_prompt", {
                    ...jobFields,
                    outcome: "unknown_or_failed",
                    error_code: "chatgpt_submit_unconfirmed",
                    ...proofFields,
                });
                return false;
            }

            const submittedAck = await reportProgress("prompt_submitted", job, "", {
                submission_proof: evidence.proof,
                http_status: evidence.httpStatus,
            });
            if (!submittedAck?.ok || submittedAck.accepted !== true || submittedAck.status !== "submitted") {
                sendDiagnostic("handoff_failed", "submit_prompt", {
                    ...jobFields,
                    outcome: "unknown_or_failed",
                    error_code: submittedAck?.error_code || "runtime_unavailable",
                });
                return false;
            }
            sendDiagnostic("prompt_submitted", "submit_prompt", {
                ...jobFields,
                outcome: "succeeded",
                ...proofFields,
            });
            return true;
        } catch (error) {
            const errorCode = classifyError(error);
            await reportProgress(
                submissionAttempted ? "unknown_or_failed" : "failed_before_send",
                job,
                errorCode
            );
            sendDiagnostic("handoff_failed", submissionAttempted ? "submit_prompt" : "prepare_conversation", {
                ...jobFields,
                outcome: submissionAttempted ? "unknown_or_failed" : "failed_before_send",
                error_code: errorCode,
            });
            return false;
        }
    }

    async function poll() {
        reportPageProbe();
        if (polling || handlingJob || terminalJob) return;
        polling = true;
        try {
            const response = await new Promise((resolve) => {
                chrome.runtime.sendMessage({ type: "timeline-sop-poll", page: pageStatus() }, (value) => {
                    if (chrome.runtime.lastError) {
                        resolve({ ok: false, error_code: "runtime_unavailable" });
                        return;
                    }
                    resolve(value || { ok: false, error_code: "invalid_response" });
                });
            });
            if (!response?.ok && response?.error_code === "runtime_unavailable") {
                const now = Date.now();
                if (now - lastPollFailureAt >= 30_000) {
                    lastPollFailureAt = now;
                    sendDiagnostic("bridge_request_failed", "bridge_poll", {
                        outcome: "failed",
                        error_code: "runtime_unavailable",
                    });
                }
            }
            if (response?.ok && response.job) {
                handlingJob = true;
                const succeeded = await runJob(response.job);
                terminalJob = true;
                let answerCaptured = false;
                if (succeeded && response.job.capture_answer === true) {
                    const answer = await waitForFinalAssistantAnswer();
                    if (answer) {
                        answerCaptured = await reportCapturedAnswerUntilConfirmed(response.job.job_id, answer);
                    }
                    if (!answerCaptured) {
                        console.warn("[Timeline SOP] answer capture was not confirmed; keeping this background tab open");
                    }
                }
                if (succeeded && (response.job.capture_answer !== true || answerCaptured)) {
                    reportJobFinished(response.job.job_id);
                }
                if (!succeeded) {
                    sendDiagnostic("page_probe", "page", {
                        job_id: response.job.job_id,
                        timeline_number: response.job.timeline_number,
                        outcome: "not_ready",
                    });
                }
            }
        } catch (error) {
            const now = Date.now();
            if (now - lastPollFailureAt >= 30_000) {
                lastPollFailureAt = now;
                sendDiagnostic("bridge_request_failed", "bridge_poll", {
                    outcome: "failed",
                    error_code: classifyError(error),
                });
            }
        } finally {
            handlingJob = false;
            polling = false;
        }
    }

    sendDiagnostic("content_script_loaded", "page", { outcome: "started" });
    reportPageProbe(true);
    void poll();
    window.setInterval(poll, 1_500);
})();
