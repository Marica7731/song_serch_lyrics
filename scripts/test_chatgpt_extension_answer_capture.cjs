const assert = require("node:assert/strict");
const { buildHandoffJobRecord, buildJobForTab } = require("./chatgpt_default_browser_extension/job_payload.js");
const { readFinalAssistantAnswer } = require("./chatgpt_default_browser_extension/answer_capture.js");

const captureRecord = buildHandoffJobRecord({ timeline_number: 812, capture_answer: true });
assert.deepEqual(captureRecord, { timeline_number: 812, capture_answer: true });
assert.deepEqual(buildJobForTab("asr-job", captureRecord), {
    job_id: "asr-job",
    timeline_number: 812,
    capture_answer: true,
});

const timelineRecord = buildHandoffJobRecord({ timeline_number: 39 });
assert.deepEqual(timelineRecord, { timeline_number: 39 });
assert.deepEqual(buildJobForTab("timeline-job", timelineRecord), {
    job_id: "timeline-job",
    timeline_number: 39,
});

const legacySelector = "[data-message-author-role='assistant']";
const currentSelector = "[data-markdown-text-style='assistant-message']";
const makeDocument = (legacyNodes, currentNodes) => ({
    selectors: [],
    querySelectorAll(selector) {
        this.selectors.push(selector);
        if (selector === legacySelector) return legacyNodes;
        if (selector === currentSelector) return currentNodes;
        throw new Error(`unexpected selector: ${selector}`);
    },
});

const legacyDocument = makeDocument([
    { innerText: "old answer", textContent: "old answer" },
    { innerText: "latest legacy answer", textContent: "latest legacy answer" },
], [{ innerText: "current selector should not win" }]);
assert.equal(readFinalAssistantAnswer(legacyDocument), "latest legacy answer");
assert.deepEqual(legacyDocument.selectors, [legacySelector]);

const currentDocument = makeDocument([], [
    { innerText: "older current answer", textContent: "older current answer" },
    { innerText: "new current answer", textContent: "new current answer" },
]);
assert.equal(readFinalAssistantAnswer(currentDocument), "new current answer");
assert.deepEqual(currentDocument.selectors, [legacySelector, currentSelector]);

const emptyDocument = makeDocument([], []);
assert.equal(readFinalAssistantAnswer(emptyDocument), "");
assert.equal(readFinalAssistantAnswer(null), "");

console.log("extension answer capture selectors and opt-in forwarding passed");
