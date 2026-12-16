/*
 * Rudi chat widget (docs/platform/edge-api.md §5, decision #60).
 *
 * A tenant embeds it on a page where its user is signed in:
 *
 *   <script src="rudi-widget.js" defer></script>
 *   <script>
 *     addEventListener("DOMContentLoaded", () => RudiWidget.start({
 *       endpoint: "https://…lambda-url…/v1",   // the edge-api URL (deploy.py prints it)
 *       tenant: "testclinic",
 *       token: () => fetch("/my-rudi-token").then(r => r.text()),  // the tenant's JWT
 *       title: "Rudi",                          // optional
 *       locale: "nl",                           // optional: else the page's <html lang>
 *       texts: { send: "…" },                   // optional: any of the widget's own words
 *     }));
 *   </script>
 *
 * The widget draws in its own shadow root with the Rudi identity's tokens (web/brand), so it
 * neither changes nor inherits the page's styles; it makes no request but the chat API's. It
 * keeps nothing: the transcript lives in the page until it is closed. Replies are shown as text,
 * never as HTML.
 */
(function () {
  "use strict";

  const STYLE = `
    :host { all: initial; }
    * { box-sizing: border-box; }
    .wrap {
      --petrol: #244a4c; --petrol-hover: #345e60; --ivory: #f8f5ec; --paper: #fffcf5;
      --wash: #fbf2d5; --ink-muted: #48615f; --field-border: #5e8a8d; --ring: #a67a21;
      --hairline: rgba(36, 74, 76, 0.15); --danger: #bd2828; --radius: 0.75rem;
      --font-body: "DM Sans", system-ui, sans-serif;
      --font-display: "Manrope", system-ui, sans-serif;
      position: fixed; right: 20px; bottom: 20px; z-index: 2147483000;
      font: 400 15px/1.5 var(--font-body); color: var(--petrol);
    }
    button { font: inherit; cursor: pointer; }
    :focus-visible { outline: 3px solid var(--ring); outline-offset: 2px; }
    .open {
      border: 0; border-radius: 999px; padding: 14px 20px; background: var(--petrol);
      color: var(--ivory); font: 600 15px/1 var(--font-display);
      box-shadow: 0 12px 25px rgba(36, 74, 76, 0.18);
    }
    .open:hover { background: var(--petrol-hover); }
    .panel {
      display: flex; flex-direction: column; width: min(380px, calc(100vw - 40px));
      height: min(560px, calc(100vh - 40px)); background: var(--paper);
      border: 1px solid var(--hairline); border-radius: 1.5rem; overflow: hidden;
      box-shadow: 0 18px 40px rgba(36, 74, 76, 0.18);
    }
    .head {
      display: flex; align-items: center; justify-content: space-between; padding: 14px 18px;
      background: var(--petrol); color: var(--ivory); font: 700 16px/1.2 var(--font-display);
    }
    .close { border: 0; background: transparent; color: var(--ivory); font-size: 22px; }
    .log {
      flex: 1; overflow-y: auto; padding: 16px; display: flex; flex-direction: column;
      gap: 10px;
    }
    .bubble {
      max-width: 85%; padding: 12px 16px; border-radius: 18px 18px 18px 3px;
      background: var(--wash); white-space: pre-wrap; overflow-wrap: anywhere;
    }
    .bubble.user {
      margin-left: auto; border-radius: 18px 18px 3px 18px; background: var(--petrol);
      color: var(--ivory); font-weight: 500;
    }
    .note { color: var(--ink-muted); font-size: 13px; text-align: center; }
    .note.error { color: var(--danger); }
    form { display: flex; gap: 8px; padding: 12px; border-top: 1px solid var(--hairline); }
    textarea {
      flex: 1; min-height: 48px; max-height: 120px; resize: none; padding: 11px 14px;
      border: 1px solid var(--field-border); border-radius: var(--radius);
      background: var(--paper); color: var(--petrol); font: 400 16px/1.5 var(--font-body);
    }
    .send {
      border: 0; border-radius: var(--radius); padding: 0 18px; background: var(--petrol);
      color: var(--ivory); font-weight: 600;
    }
    .send:disabled { opacity: 0.55; cursor: default; }
    [hidden] { display: none !important; }
  `;

  const MAX_TEXT = 2000;
  // The widget's own words, by language; a tenant may pass `texts` to change any of them.
  const TEXTS = {
    en: {
      send: "Send", close: "Close", message: "Message",
      failed: "Rudi could not answer just now. Please try again.",
      offline: "No connection. Please try again.",
    },
    nl: {
      send: "Verstuur", close: "Sluiten", message: "Bericht",
      failed: "Rudi kon nu niet antwoorden. Probeer het opnieuw.",
      offline: "Geen verbinding. Probeer het opnieuw.",
    },
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function newRef() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
    return String(Date.now()) + "-" + Math.random().toString(36).slice(2);
  }

  function start(options) {
    const opts = options || {};
    if (!opts.endpoint || !opts.tenant || typeof opts.token !== "function") {
      throw new Error("RudiWidget.start needs endpoint, tenant and a token function");
    }
    const url = String(opts.endpoint).replace(/\/+$/, "") + "/" +
      encodeURIComponent(opts.tenant) + "/messages";
    const label = opts.title || "Rudi";
    const lang = String(opts.locale || document.documentElement.lang || "en").slice(0, 2);
    const t = Object.assign({}, TEXTS[lang] || TEXTS.en, opts.texts || {});

    const host = el("div");
    host.setAttribute("data-rudi-widget", "");
    const root = host.attachShadow({ mode: "open" });
    const style = el("style");
    style.textContent = STYLE;
    const wrap = el("div", "wrap");

    const opener = el("button", "open", label);
    opener.type = "button";
    opener.setAttribute("aria-expanded", "false");

    const panel = el("section", "panel");
    panel.hidden = true;
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", label);
    const head = el("div", "head");
    const heading = el("span", "", label);
    const closer = el("button", "close", "×");
    closer.type = "button";
    closer.setAttribute("aria-label", t.close);
    head.append(heading, closer);
    const log = el("div", "log");
    log.setAttribute("aria-live", "polite");
    const form = el("form");
    const input = el("textarea");
    input.rows = 1;
    input.maxLength = MAX_TEXT;
    input.setAttribute("aria-label", t.message);
    const send = el("button", "send", t.send);
    send.type = "submit";
    form.append(input, send);
    panel.append(head, log, form);
    wrap.append(opener, panel);
    root.append(style, wrap);
    document.body.appendChild(host);

    function add(text, who) {
      log.appendChild(el("div", who === "user" ? "bubble user" : "bubble", text));
      log.scrollTop = log.scrollHeight;
    }

    function note(text, isError) {
      const n = el("div", isError ? "note error" : "note", text);
      log.appendChild(n);
      log.scrollTop = log.scrollHeight;
      return n;
    }

    function toggle(show) {
      panel.hidden = !show;
      opener.hidden = show;
      opener.setAttribute("aria-expanded", String(show));
      (show ? input : opener).focus();
    }

    async function post(text, ref, fresh) {
      const token = String((await opts.token(fresh)) || "").trim();
      return fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: "Bearer " + token },
        body: JSON.stringify({ text: text, client_ref: ref }),
        credentials: "omit",
      });
    }

    async function onSubmit(event) {
      event.preventDefault();
      const text = input.value.trim();
      if (!text || send.disabled) return;
      input.value = "";
      add(text, "user");
      send.disabled = true;
      const waiting = note("…");
      const ref = newRef();
      try {
        let res = await post(text, ref, false);
        if (res.status === 401) res = await post(text, ref, true); // a stale token, once
        const body = await res.json().catch(() => ({}));
        waiting.remove();
        if (res.ok && body.ok) {
          if (body.reply) add(body.reply, "rudi");
        } else {
          note(t.failed, true);
        }
      } catch (e) {
        waiting.remove();
        note(t.offline, true);
      } finally {
        send.disabled = false;
        input.focus();
      }
    }

    opener.addEventListener("click", () => toggle(true));
    closer.addEventListener("click", () => toggle(false));
    form.addEventListener("submit", onSubmit);
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        form.requestSubmit();
      }
      if (e.key === "Escape") toggle(false);
    });
    return { open: () => toggle(true), close: () => toggle(false) };
  }

  window.RudiWidget = Object.freeze({ start: start });
})();
