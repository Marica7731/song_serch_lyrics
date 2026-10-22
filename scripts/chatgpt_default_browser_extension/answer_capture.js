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

    const api = Object.freeze({ readFinalAssistantAnswer });
    if (typeof module === "object" && module.exports) module.exports = api;
    if (globalObject) globalObject.TimelineSopAnswerCapture = api;
})(typeof globalThis === "undefined" ? this : globalThis);
