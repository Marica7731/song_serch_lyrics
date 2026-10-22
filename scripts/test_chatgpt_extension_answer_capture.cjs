const assert = require("node:assert/strict");
const { buildHandoffJobRecord, buildJobForTab } = require("./chatgpt_default_browser_extension/job_payload.js");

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

console.log("extension answer-capture flag forwarding passed");
