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

const { songlistTarget } = require("./chatgpt_default_browser_extension/answer_capture.js");
const songlistControl = (doc, job) => songlistTarget(doc, job).control || null;
const file = "songlist_vtuber_group01_merged.md";
const job = {
    timeline_number: 84,
    run_id: "example_Timeline84_123",
    message: "请读取以下私有 GitHub raw 链接，完成 Timeline 84 的搜歌与歌单整理。\n/example_Timeline84_123/",
};
const user = { textContent: job.message, compareDocumentPosition: () => 4, querySelectorAll: () => [] };
const link = href => ({ textContent: file, getAttribute: name => name === "href" ? href : null });
const attachment = link("sandbox:/mnt/data/" + file);
let controls = [attachment];
let cards = [];
const page = {
    querySelectorAll: selector => selector.includes(".rich-text-user-turn") ? [user] :
        selector === "button[aria-label]" ? cards : [{ textContent: file, querySelectorAll: () => controls }],
};
const card = { getAttribute: name => name === "aria-label" ? "下载文件" : null,
    parentElement: { parentElement: { textContent: "  " + file } } };
cards = [card];
assert.equal(songlistControl(page, job), card);
assert.equal(songlistControl(page, { ...job, run_id: "another_run" }), null);
cards = [card, card];
assert.equal(songlistTarget(page, job).status, "ambiguous");
cards = [];
assert.equal(songlistControl(page, job), attachment);
assert.equal(songlistControl(page, { ...job, capture_answer: true }), null);
assert.equal(songlistControl(page, { ...job, timeline_number: 85 }), null);
controls = [link("https://example.org/" + file)];
assert.equal(songlistControl(page, job), null);
controls = [link("#"), attachment];
assert.equal(songlistControl(page, job), null);
controls = [link("#")];
assert.equal(songlistControl(page, job), controls[0]);
user.compareDocumentPosition = () => 2;
assert.equal(songlistControl(page, job), null);
user.compareDocumentPosition = () => 4;
user.textContent = "different conversation";
assert.equal(songlistControl(page, job), null);
console.log("timeline attachment matching and isolation passed");
