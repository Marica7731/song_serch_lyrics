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
    function songlistTarget(doc, job) {
        if (!job.run_id || !job.timeline_number || job.capture_answer) return { status: "not_matched" };
        const users = doc.querySelectorAll("[data-message-author-role='user'], [data-turn='user'], .rich-text-user-turn");
        const user = Array.from(users).at(-1);
        const instruction = "完成 Timeline " + job.timeline_number + " 的搜歌与歌单整理";
        if (!user || !user.textContent.includes(instruction) ||
            !(user.textContent.includes("/" + job.run_id + "/") ||
              Array.from(user.querySelectorAll("a[href]")).some(link =>
                  link.getAttribute("href").includes("/" + job.run_id + "/")))) {
            return { status: "not_matched" };
        }
        const answers = doc.querySelectorAll(LEGACY_ASSISTANT_SELECTOR + ", " + CURRENT_ASSISTANT_SELECTOR);
        const last = Array.from(answers).at(-1);
        if (!last || !(user.compareDocumentPosition(last) & 4)) return { status: "generating" };
        if (last.textContent.trim() === "ATTACHMENT_UNAVAILABLE") return { status: "unavailable" };
        // The current file card is a sibling of the markdown, with separate preview and download controls.
        const cards = Array.from(doc.querySelectorAll("button[aria-label]")).filter(button =>
            /^(下载文件|download file|download|下載檔案)$/i.test(button.getAttribute("aria-label")) &&
            !button.disabled && button.getAttribute("aria-disabled") !== "true" &&
            (user.compareDocumentPosition(button) & 4) &&
            button.parentElement?.parentElement?.textContent.trim() === filename
        );
        if (cards.length > 1) return { status: "ambiguous" };
        if (cards.length === 1) return { status: "ready", control: cards[0] };
        const controls = Array.from(last.querySelectorAll("a, button, [role='button']")).filter(node => {
            if (node.disabled || node.getAttribute("aria-disabled") === "true") return false;
            const label = [node.textContent, node.getAttribute("download"), node.getAttribute("title"),
                node.getAttribute("aria-label")].join(" ");
            const href = node.getAttribute("href") || "";
            const sandbox = "sandbox:/mnt/data/" + filename;
            if (href === sandbox) return true;
            if (!label.includes(filename)) return false;
            if (!href || href === "#") return !/预览|preview|^open /i.test(label.trim());
            try {
                const url = new URL(href, "https://chatgpt.com/");
                return url.origin === "https://chatgpt.com" && url.pathname.startsWith("/backend-api/files/");
            } catch { return false; }
        });
        return controls.length === 1 ? { status: "ready", control: controls[0] }
            : { status: controls.length ? "ambiguous" : "no_attachment" };
    }

    const api = Object.freeze({ readFinalAssistantAnswer, songlistTarget });
    if (typeof module === "object" && module.exports) module.exports = api;
    if (globalObject) globalObject.TimelineSopAnswerCapture = api;
})(typeof globalThis === "undefined" ? this : globalThis);
