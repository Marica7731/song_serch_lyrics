"use strict";

function buildHandoffJobRecord(job) {
    const record = { timeline_number: job.timeline_number };
    if (job.capture_answer === true) record.capture_answer = true;
    if (job.allow_composer_draft_replace === true) record.allow_composer_draft_replace = true;
    return record;
}

function buildJobForTab(jobId, value) {
    const job = { job_id: jobId, timeline_number: value?.timeline_number };
    if (value?.capture_answer === true) job.capture_answer = true;
    if (value?.allow_composer_draft_replace === true) job.allow_composer_draft_replace = true;
    return job;
}

if (typeof module !== "undefined" && module.exports) {
    module.exports = { buildHandoffJobRecord, buildJobForTab };
}
