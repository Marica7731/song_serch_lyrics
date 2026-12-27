/* Shared, testable reader for ChatGPT assistant answer nodes. */
(function installTimelineSopAnswerCapture(globalObject) {
    const LEGACY_ASSISTANT_SELECTOR = "[data-message-author-role='assistant']";
    const CURRENT_ASSISTANT_SELECTOR = "[data-markdown-text-style='assistant-message']";

    function readFinalAssistantAnswer(documentObject) {
        if (!documentObject || typeof documentObject.querySelectorAll !== "function") return "";
        const legacyNodes = Array.from(documentObject.querySelectorAll(LEGACY_ASSISTANT_SELECTOR));
        const nodes = legacyNodes.length
            ? legacyNodes
            : Array.from(documentObject.querySelectorAll(CURRENT_ASSISTANT_SELECTOR));
        const last = nodes[nodes.length - 1];
        return String(last?.innerText || last?.textContent || "").trim();
    }

    const filename = "songlist_vtuber_group01_merged.md";
    function isSonglistJob(job) {
        return job.capture_answer !== true &&
            job.message?.startsWith("请读取以下私有 GitHub raw 链接，完成 Timeline " + job.timeline_number + " 的搜歌与歌单整理。") &&
            job.message.includes("下载歌单 " + filename);
    }

    function songlistControl(doc, job) {
        if (!isSonglistJob(job)) return null;
        // Tie the answer to this newly submitted turn, even if the tab was later reused.
        const users = Array.from(doc.querySelectorAll("[data-message-author-role='user']"));
        const user = users.at(-1) || Array.from(doc.querySelectorAll("[data-turn='user']")).at(-1);
        const instruction = job.message.split("\n")[0];
        if (!user || !String(user.textContent || "").includes(instruction)) return null;
        const answers = doc.querySelectorAll(LEGACY_ASSISTANT_SELECTOR + ", " + CURRENT_ASSISTANT_SELECTOR);
        const last = Array.from(answers).at(-1);
        if (!last || !(user.compareDocumentPosition(last) & 4)) return null;
        const controls = Array.from(last.querySelectorAll("a, button, [role='button']")).filter(node => {
            if (node.disabled || node.getAttribute("aria-disabled") === "true") return false;
            const label = [node.textContent, node.getAttribute("download"), node.getAttribute("title"),
                node.getAttribute("aria-label")].join(" ");
            const href = node.getAttribute("href") || "";
            const sandbox = "sandbox:/mnt/data/" + filename;
            if (href === sandbox) return true;
            if (!label.includes(filename)) return false;
            if (!href || href === "#") return true;
            try {
                const url = new URL(href, "https://chatgpt.com/");
                return url.origin === "https://chatgpt.com" && url.pathname.startsWith("/backend-api/files/");
            } catch { return false; }
        });
        return controls.length === 1 ? controls[0] : null;
    }

    const api = Object.freeze({ readFinalAssistantAnswer, isSonglistJob, songlistControl });
    if (typeof module === "object" && module.exports) module.exports = api;
    if (globalObject) globalObject.TimelineSopAnswerCapture = api;
})(typeof globalThis === "undefined" ? this : globalThis);
