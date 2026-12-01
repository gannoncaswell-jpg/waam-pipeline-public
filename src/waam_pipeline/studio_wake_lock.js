((root) => {
  "use strict";

  function create({document: doc, navigator: nav, onStatus}) {
    let driving = false;
    let sentinel = null;
    let gen = 0;

    function releaseSentinel() {
      if (!sentinel) return;
      const s = sentinel;
      sentinel = null;
      s.onrelease = null;
      void s.release().catch(() => {});
    }

    async function update() {
      const curGen = ++gen;
      if (!driving) {
        releaseSentinel();
        onStatus("");
        return;
      }
      if (!nav?.wakeLock?.request) {
        onStatus("This browser cannot request a screen wake lock. Use this PC’s power settings to prevent idle sleep.");
        return;
      }
      if (doc?.visibilityState === "hidden") {
        releaseSentinel();
        onStatus("This tab is hidden. Return to it to request the screen wake lock again.");
        return;
      }
      if (sentinel && !sentinel.released) {
        onStatus("Screen wake lock active. Keep this tab visible.");
        return;
      }

      onStatus("Requesting screen wake lock...");
      try {
        const s = await nav.wakeLock.request("screen");
        if (curGen !== gen || !driving || doc?.visibilityState === "hidden") {
          void s.release().catch(() => {});
          return;
        }
        sentinel = s;
        sentinel.onrelease = () => {
          if (sentinel === s) {
            sentinel = null;
            onStatus("Browser released the screen wake lock. Keep this PC awake using its power settings.");
          }
        };
        if (s.released) sentinel.onrelease();
        else onStatus("Screen wake lock active. Keep this tab visible.");
      } catch {
        if (curGen === gen && driving) {
          onStatus("The browser denied the screen wake lock. Use this PC’s power settings to prevent idle sleep.");
        }
      }
    }

    return {
      setDriving(val) {
        const next = Boolean(val);
        if (driving === next) return;
        driving = next;
        if (driving) doc.addEventListener("visibilitychange", update);
        else doc.removeEventListener("visibilitychange", update);
        void update();
      }
    };
  }

  root.WaamWakeLock = { create };
})(typeof module === "object" && module.exports ? module.exports : window);
