((root) => {
  "use strict";

  const fmtBytes = (b) => {
    if (!Number.isFinite(b) || b < 0) return "N/A";
    const u = ["B", "KiB", "MiB", "GiB", "TiB"];
    let i = 0, n = Number(b);
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return `${n.toFixed(i === 0 ? 0 : 2)} ${u[i]}`;
  };

  const fmtDur = (s) => Number.isFinite(s) && s >= 0 ? `${s.toFixed(1)} s` : "N/A";

  function create({window: parentWin, request, button, feedback}) {
    let session = null;

    function ownsWindow(view) {
      if (!view || session !== view || view.popup.closed) return false;
      try { return view.popup.document === view.doc; }
      catch { return false; }
    }

    function disposeSession(view) {
      if (!view || view !== session) return;
      session = null;
      clearTimeout(view.timer);
      view.abort?.abort();
    }

    function append(doc, parent, tag, text, className) {
      const el = doc.createElement(tag);
      el.textContent = text;
      if (className) el.className = className;
      parent.appendChild(el);
      return el;
    }

    function initDOM(doc) {
      doc.title = "Run health · Fred";
      const typography = parentWin.document.getElementById("fred-typography");
      if (typography) doc.head.appendChild(typography.cloneNode(true));
      const style = doc.createElement("style");
      style.textContent = `
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body { font: 14px/1.5 var(--ui-font); background: #f8f9fa; color: #202124; padding: 16px; }
        h1 { font-size: 22px; font-weight: 600; }
        #banner { padding: 6px 8px; border-radius: var(--ui-radius); margin-bottom: 10px; font-weight: 500; }
        .ok { background: #e6f4ea; color: #137333; }
        .warn { background: #fef7e0; color: #754100; }
        .err { background: #fce8e6; color: #c5221f; }
        .sec { background: #fff; border: 1px solid #dadce0; border-radius: var(--ui-radius); margin-bottom: 8px; padding: 8px 10px; }
        .sec-title { font-size: 14px; font-weight: 650; margin-bottom: 6px; }
        .row { display: flex; gap: 12px; justify-content: space-between; padding: 2px 0; border-bottom: 1px solid #f1f3f4; }
        .row:last-child { border-bottom: none; }
        .lbl { color: #5f6368; }
        .val { font-weight: 500; font-variant-numeric: tabular-nums; text-align: right; }
        .val.stale { color: #d93025; }
        footer { font-size: 12px; color: #5f6368; margin-top: 6px; text-align: right; }
      `;
      doc.head.appendChild(style);
      append(doc, doc.body, "h1", "Run health");
      const banner = append(doc, doc.body, "p", "Connecting…", "warn");
      banner.id = "banner";
      banner.setAttribute("role", "status");
      append(doc, doc.body, "main", "").id = "content";
      append(doc, doc.body, "footer", "Refreshes every 5 seconds");
    }

    async function poll(currSession) {
      if (!ownsWindow(currSession)) {
        disposeSession(currSession);
        return;
      }
      const ac = new parentWin.AbortController();
      currSession.abort = ac;
      const t0 = parentWin.performance.now();
      const tid = setTimeout(() => ac.abort(), 4000);
      let data = null, outcome = false, failureKind = null, latency = null;

      try {
        const res = await request("/api/stage2/health", {
          method: "GET", cache: "no-store",
          headers: { Accept: "application/json" },
          signal: ac.signal
        });
        if (res.redirected || res.status === 401 || res.status === 403) failureKind = "auth";
        else if (!res.ok) failureKind = "unavailable";
        else {
          const json = await res.json();
          if (json?.ok === true && Number.isFinite(Date.parse(json.sampled_at))) {
            data = json;
            outcome = true;
          } else failureKind = "unavailable";
        }
        latency = parentWin.performance.now() - t0;
      } catch {
        failureKind = ac.signal.aborted ? "timeout" : "network";
      } finally {
        clearTimeout(tid);
      }

      if (!ownsWindow(currSession)) return;
      const outcomes = currSession.outcomes;
      outcomes.push(outcome);
      if (outcomes.length > 10) outcomes.shift();

      const banner = currSession.doc.getElementById("banner");
      let sampleStale = false, clockDifference = false;
      let sampleTimeStr = currSession.lastSample || "N/A";
      if (data) {
        const sampleMs = Date.parse(data.sampled_at);
        sampleTimeStr = new Date(sampleMs).toLocaleTimeString();
        clockDifference = Math.abs(Date.now() - sampleMs) > 30000;
        sampleStale = data.sampled_at === currSession.lastStamp ||
          (Number.isFinite(data.monotonic_seconds) && data.monotonic_seconds === currSession.lastClock);
        currSession.lastSample = sampleTimeStr;
        currSession.lastStamp = data.sampled_at;
        currSession.lastClock = data.monotonic_seconds;
      }

      if (banner) {
        if (!outcome) {
          banner.className = "err";
          banner.textContent = failureKind === "auth" ? "Sign in to Fred to see current readings." :
            failureKind === "timeout" ? "Fred did not respond within 4 seconds." :
            failureKind === "unavailable" ? "Server readings unavailable." : "Could not reach Fred.";
        } else if (sampleStale || clockDifference) {
          banner.className = "warn";
          banner.textContent = sampleStale ? "Repeated server sample. Readings may be stale." :
            "The server sample time differs from this PC by over 30 seconds.";
        } else {
          banner.className = "ok";
          banner.textContent = "Receiving samples";
        }
      }

      let cpu = "N/A";
      const previous = currSession.previous;
      if (data && !sampleStale && previous && Number.isFinite(data.process_cpu_seconds) &&
          Number.isFinite(previous.process_cpu_seconds)) {
        const elapsed = data.monotonic_seconds - previous.monotonic_seconds;
        const used = data.process_cpu_seconds - previous.process_cpu_seconds;
        if (elapsed > 0 && used >= 0) cpu = `${(100 * used / elapsed).toFixed(1)}%`;
      }
      currSession.previous = sampleStale ? null : data;
      const rows = [
        ["Connection", [
          ["Browser → Fred round trip", latency != null ? `${Math.round(latency)} ms` : "N/A", false],
          ["Recent requests", `${outcomes.filter(Boolean).length} OK / ${outcomes.filter((x) => !x).length} failed`, false],
          ["Last server sample", sampleTimeStr, sampleStale || !outcome]
        ]],
        ["Fred server", [
          ["HTTP workers in use", data ? `${data.busy_workers ?? "N/A"} / ${data.worker_limit ?? "N/A"}` : "N/A", sampleStale],
          ["VM load (1 min) / logical CPUs", data ? `${Number.isFinite(data.load_1m) ? data.load_1m.toFixed(2) : "N/A"} / ${data.cpu_count ?? "N/A"}` : "N/A", sampleStale],
          ["Fred CPU (100% per core)", cpu, sampleStale],
          ["Fred resident memory", fmtBytes(data?.process_rss_bytes), sampleStale],
          ["VM RAM available / total", `${fmtBytes(data?.ram_available_bytes)} / ${fmtBytes(data?.ram_total_bytes)}`, sampleStale],
          ["Saves disk free / total", `${fmtBytes(data?.disk_free_bytes)} / ${fmtBytes(data?.disk_total_bytes)}`, sampleStale]
        ]],
        ["Cell link", [
          ["Recorder", data?.cell_online != null ? (data.cell_online ? "Online" : "Offline") : "N/A", sampleStale || data?.cell_online === false],
          ["Last heartbeat", fmtDur(data?.heartbeat_age_s), sampleStale]
        ]]
      ];

      for (const [secTitle, items] of rows) {
        let sec = currSession.sections[secTitle];
        if (!sec) {
          sec = currSession.doc.createElement("div");
          sec.className = "sec";
          append(currSession.doc, sec, "h2", secTitle, "sec-title");
          currSession.doc.getElementById("content")?.appendChild(sec);
          currSession.sections[secTitle] = sec;
        }
        for (const [lbl, val, stale] of items) {
          let row = currSession.cells[lbl];
          if (!row) {
            row = currSession.doc.createElement("div");
            row.className = "row";
            append(currSession.doc, row, "span", lbl, "lbl");
            currSession.cells[lbl] = append(currSession.doc, row, "span", "", "val");
            sec.appendChild(row);
          }
          currSession.cells[lbl].textContent = val;
          currSession.cells[lbl].className = `val${stale ? " stale" : ""}`;
        }
      }

      currSession.timer = setTimeout(() => poll(currSession), 5000);
    }

    function openPopup() {
      if (ownsWindow(session)) {
        session.popup.focus();
        return;
      }
      disposeSession(session);
      let popup;
      try {
        popup = parentWin.open("", "_blank", "width=420,height=600,resizable=yes,scrollbars=yes");
      } catch {
        popup = null;
      }
      if (!popup || popup.closed || !popup.document) {
        feedback.textContent = "The browser blocked the run health window. Allow pop-ups for Fred to open it.";
        return;
      }
      feedback.textContent = "";
      const doc = popup.document;
      initDOM(doc);
      session = { popup, doc, timer: null, abort: null, sections: {}, cells: {}, outcomes: [] };
      const cur = session;
      popup.addEventListener("pagehide", () => disposeSession(cur), {once:true});
      void poll(cur);
    }

    button.addEventListener("click", openPopup);
    const onOpenerHide = () => {
      const view = session;
      if (ownsWindow(view)) view.popup.close();
      disposeSession(view);
    };
    parentWin.addEventListener?.("pagehide", onOpenerHide);

  }

  root.WaamRunHealth = { create };
})(typeof module === "object" && module.exports ? module.exports : window);
