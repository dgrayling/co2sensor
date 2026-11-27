// Calibration timer game for the ESPHome web page.
// Hides the plain "Calibrate" button and replaces it with a game: press Start,
// then press Stop while the clock is inside a random 1-second target window.
// Only a hit sends the calibrate command, so a stray click can't trigger it.
(() => {
  const BUTTON_NAME = "Calibrate to 400 ppm (outdoor air only)";
  const PRESS_URL = "/button/" + encodeURIComponent(BUTTON_NAME) + "/press";

  // --- Hide the original button (the ESPHome UI lives inside shadow DOM) ---
  function shadowRoots(root, out = []) {
    root.querySelectorAll("*").forEach((el) => {
      if (el.shadowRoot) { out.push(el.shadowRoot); shadowRoots(el.shadowRoot, out); }
    });
    return out;
  }
  function hideOriginal() {
    for (const root of [document, ...shadowRoots(document)]) {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      let node;
      while ((node = walker.nextNode())) {
        if (node.textContent.trim() !== BUTTON_NAME) continue;
        // Walk up to the smallest element holding both the name and its button.
        let el = node.parentElement;
        while (el && !el.querySelector("button") && el.parentElement) el = el.parentElement;
        if (el && el.textContent.length < BUTTON_NAME.length + 60) el.style.display = "none";
      }
    }
  }
  setInterval(hideOriginal, 1000);

  // --- Game panel ---
  const panel = document.createElement("div");
  panel.innerHTML = `
    <style>
      #calgame { font-family: system-ui, sans-serif; max-width: 420px; margin: 24px auto;
        padding: 16px 20px; border: 1px solid #8884; border-radius: 12px; text-align: center; }
      #calgame h3 { margin: 0 0 4px; font-size: 1.05em; }
      #calgame .warn { font-size: .85em; opacity: .75; margin: 0 0 12px; }
      #calgame .clock { font: 600 3em ui-monospace, monospace; margin: 8px 0; }
      #calgame .msg { min-height: 1.4em; margin: 8px 0; }
      #calgame button { font-size: 1em; padding: 8px 28px; border-radius: 8px;
        border: 1px solid #8886; cursor: pointer; }
      #calgame .ok { color: #1a8f3c; } #calgame .bad { color: #c0392b; }
    </style>
    <div id="calgame">
      <h3>Calibrate to 400 ppm</h3>
      <p class="warn">Only outdoors, after 20+ minutes, away from people.<br>
        Stop the clock inside the target window to calibrate.</p>
      <div class="clock">0.0</div>
      <div class="msg">Press Start to begin.</div>
      <button>Start</button>
    </div>`;
  document.body.appendChild(panel);

  const $ = (s) => panel.querySelector(s);
  const clock = $(".clock"), msg = $(".msg"), btn = $("button");
  let running = false, t0 = 0, target = 0, raf = 0;

  function setMsg(text, cls = "") { msg.textContent = text; msg.className = "msg " + cls; }

  function tick() {
    const el = (performance.now() - t0) / 1000;
    clock.textContent = el.toFixed(1);
    if (el > target + 3) return finish(false, el, "Too slow.");
    raf = requestAnimationFrame(tick);
  }

  function start() {
    target = 5 + Math.floor(Math.random() * 8);   // 5..12 s, different every time
    running = true; t0 = performance.now();
    setMsg(`Stop between ${target}.0 and ${target}.9 seconds`);
    btn.textContent = "Stop";
    raf = requestAnimationFrame(tick);
  }

  async function finish(hit, el, why = "") {
    cancelAnimationFrame(raf);
    running = false;
    btn.textContent = "Start";
    clock.textContent = el.toFixed(1);
    if (!hit) {
      return setMsg(`${why || "Missed"} Needed ${target}.0–${target}.9. Not calibrated.`, "bad");
    }
    btn.disabled = true;
    setMsg("Hit! Sending calibration…");
    try {
      const r = await fetch(PRESS_URL, { method: "POST", body: "" });
      setMsg(r.ok ? "Calibrated to 400 ppm. Readings settle in a minute or two."
                  : `Calibration failed (HTTP ${r.status}).`, r.ok ? "ok" : "bad");
    } catch (e) {
      setMsg("Calibration failed: couldn't reach the sensor.", "bad");
    }
    btn.disabled = false;
  }

  btn.addEventListener("click", () => {
    if (!running) return start();
    const el = (performance.now() - t0) / 1000;
    finish(el >= target && el < target + 1, el);
  });
})();
