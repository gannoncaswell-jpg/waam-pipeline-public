"use strict";
function watchSlicerReload(endpoint) {
    const panel = document.querySelector("#reloadNotice");
    const button = document.querySelector("#dismissReloadNotice");
    const progress = document.querySelector("#reloadProgress");
    const text = document.querySelector("#reloadProgressText");
    const title = document.querySelector("#reloadTitle");
    const message = document.querySelector("#reloadMessage");
    const announce = document.querySelector("#reloadAnnouncement");
    if (!panel || !button || !progress || !text || !title || !message || !announce)
        return;
    const key = "fred:dismissedReload";
    let dismissed = "";
    let current = "";
    let busy = false;
    let failures = 0;
    let previousPhase = "";
    function hide() {
        panel.hidden = true;
        announce.textContent = "";
        previousPhase = "";
    }
    function dismiss() {
        dismissed = current;
        hide();
    }
    button.addEventListener("click", () => {
        dismiss();
        try {
            localStorage.setItem(key, dismissed);
        }
        catch {                              }
    });
    window.addEventListener("storage", event => {
        if (event.key === key && event.newValue === current)
            dismiss();
    });
    async function poll() {
        if (busy || document.hidden)
            return;
        busy = true;
        const controller = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), 6500);
        try {
            const res = await fetch(endpoint, { cache: "no-store", signal: controller.signal });
            if (!res.ok)
                throw new Error("Notice unavailable");
            const state = await res.json();
            failures = 0;
            if (!state || typeof state.id !== "string") {
                current = "";
                hide();
                return;
            }
            current = state.id;
            let stored = "";
            try {
                stored = localStorage.getItem(key) || "";
            }
            catch {                                }
            if (current === dismissed || current === stored) {
                hide();
                return;
            }
            const ready = state.phase === "ready";
            if (!ready && state.phase !== "checking") {
                hide();
                return;
            }
            title.textContent = state.guest ? "Guest preview will close" : "Save your work";
            message.textContent = state.guest ? "Copy any settings you need before the server reloads."
                : ready ? "The server will reload shortly. Save your current build."
                    : "The server will reload after its checks finish. Save your current build.";
            const counted = Number.isInteger(state.total) && state.total > 0;
            if (counted) {
                progress.max = state.total;
                progress.value = state.done;
            }
            else
                progress.removeAttribute("value");
            text.textContent = ready ? "Preparing to reload" : counted
                ? state.done + " of " + state.total + " server checks complete" : "Preparing server checks";
            if (panel.hidden || previousPhase !== state.phase) {
                announce.textContent = title.textContent + ". " + message.textContent;
            }
            previousPhase = state.phase;
            panel.hidden = false;
        }
        catch {
            if (++failures >= 3)
                hide();
        }
        finally {
            clearTimeout(timeout);
            busy = false;
        }
    }
    window.addEventListener("pageshow", poll);
    document.addEventListener("visibilitychange", poll);
    window.setInterval(poll, 8000);
    void poll();
}
