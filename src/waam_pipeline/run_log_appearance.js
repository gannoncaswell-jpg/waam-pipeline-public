
"use strict";

;
(() => {
    if (!document.defaultView)
        return;
    const guestKey = "waamStudioPreferences:guest:v1";
    let generation = 0;
    function object(value) {
        return typeof value === "object" && value !== null && !Array.isArray(value);
    }
    function look(preferences) {
        if (!object(preferences))
            return;
        const value = preferences.theme;
        if (value === "graphite" || value === "drafting" || value === "operator")
            return value;
    }
    async function read(path, parameters = {}) {
        const url = new URL(path, window.location.origin);
        const key = new URLSearchParams(window.location.search).get("k");
        if (key)
            url.searchParams.set("k", key);
        for (const [name, value] of Object.entries(parameters))
            url.searchParams.set(name, value);
        const response = await window.fetch(url, { credentials: "same-origin", cache: "no-store" });
        if (!response.ok)
            throw new Error("Appearance unavailable");
        return response.json();
    }
    async function savedTheme() {
        const identity = await read("/api/whoami");
        if (!object(identity) || identity.ok !== true)
            return;
        if (identity.sso) {
            const owner = identity.library_owner;
            if (typeof owner !== "string" || !owner)
                return;
            const result = await read("/api/preferences", { owner });
            if (object(result) && result.ok === true && result.owner_id === owner)
                return look(result.preferences);
            return;
        }
        return look(JSON.parse(window.localStorage.getItem(guestKey) || "null"));
    }
    async function refresh() {
        const current = ++generation;
        let theme;
        try {
            theme = await savedTheme();
        }
        catch {                             }
        if (current === generation)
            document.body.dataset.look = theme ?? "graphite";
    }
    if (window.BroadcastChannel) {
        try {
            const channel = new window.BroadcastChannel("fred-studio-appearance");
            channel.onmessage = refresh;
        }
        catch {                                                                     }
    }
    window.addEventListener("storage", event => {
        if (event.key === guestKey || event.key === null)
            void refresh();
    });
    window.addEventListener("pageshow", event => { if (event.persisted)
        void refresh(); });
    document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible")
            void refresh();
    });
    void refresh();
})();
