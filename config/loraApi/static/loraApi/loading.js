/* Lora: a loading circle on every page.
 *
 * While the page loads data the user asked for (opening the page, a click, typing, changing
 * a filter), the page content blurs and a spinner shows. Background refreshes that run on
 * a timer do not count, so live pages do not flicker. Pages with their own spinner set
 * <body data-own-loading>. A part of a page that shows its own progress, and must not be
 * blurred while someone works in it, sets data-quiet-loading.
 */
(() => {
  if (window.__loraLoading) return;
  window.__loraLoading = true;

  const SHOW_AFTER_MS = 250;      // quick answers never flash the spinner
  const USER_WINDOW_MS = 1500;    // a fetch this soon after a click / key / change is the user's
  const PAGE_OPEN_MS = 4000;      // fetches while the page first opens
  const opened = Date.now();
  let lastAction = 0;
  let pending = 0;
  let timer = null;
  let layer = null;

  // Typing in a search box does not count (the page would blur on every key); Enter does.
  function acted(event) {
    const quiet = event.target instanceof Element && event.target.closest('[data-quiet-loading]');
    lastAction = quiet ? 0 : Date.now();
  }
  ['pointerdown', 'change', 'submit'].forEach(type => document.addEventListener(type, acted, true));
  document.addEventListener('keydown', event => { if (event.key === 'Enter') acted(event); }, true);

  function ownSpinner() {
    return document.body && document.body.hasAttribute('data-own-loading');
  }

  function build() {
    const style = document.createElement('style');
    style.textContent = `
      .lora-blur-target { transition: filter .2s ease, opacity .2s ease; }
      body.lora-loading .lora-blur-target { filter: blur(3px); opacity: .55; pointer-events: none; user-select: none; }
      .lora-spinner-layer { position: fixed; inset: 0; z-index: 2147483000; display: none; align-items: center; justify-content: center; pointer-events: none; }
      body.lora-loading .lora-spinner-layer { display: flex; }
      .lora-spinner-box { display: flex; flex-direction: column; align-items: center; gap: 12px; padding: 20px 26px; background: rgba(255,255,255,.94); border: 1px solid #dbe3df; border-radius: 12px; box-shadow: 0 14px 40px rgba(28,62,54,.16); }
      .lora-spinner { width: 42px; height: 42px; border: 4px solid #d7ebe5; border-top-color: #087f78; border-radius: 50%; animation: lora-spin .8s linear infinite; }
      .lora-spinner-text { color: #075d5a; font: 700 10px Poppins, Arial, sans-serif; letter-spacing: 1.2px; text-transform: uppercase; }
      @keyframes lora-spin { to { transform: rotate(360deg); } }
      @media (prefers-reduced-motion: reduce) { .lora-spinner { animation-duration: 2.4s; } }`;
    document.head.appendChild(style);
    layer = document.createElement('div');
    layer.className = 'lora-spinner-layer';
    layer.setAttribute('role', 'status');
    layer.setAttribute('aria-live', 'polite');
    layer.innerHTML = '<div class="lora-spinner-box"><div class="lora-spinner"></div><span class="lora-spinner-text">Loading…</span></div>';
    document.body.appendChild(layer);
    // Blur the page content, never the menu bar or open dialogs.
    (document.querySelector('main') || document.body).classList.add('lora-blur-target');
  }

  function show() {
    if (ownSpinner() || !document.body) return;
    if (!layer) build();
    document.body.classList.add('lora-loading');
  }

  function hide() {
    clearTimeout(timer);
    timer = null;
    if (document.body) document.body.classList.remove('lora-loading');
  }

  function userAsked() {
    const now = Date.now();
    return now - opened < PAGE_OPEN_MS || now - lastAction < USER_WINDOW_MS;
  }

  const realFetch = window.fetch.bind(window);
  window.fetch = function (...args) {
    if (!userAsked()) return realFetch(...args);
    pending += 1;
    if (!timer) timer = setTimeout(show, SHOW_AFTER_MS);
    const done = () => {
      pending = Math.max(0, pending - 1);
      if (!pending) hide();
    };
    const request = realFetch(...args);
    request.then(done, done);
    return request;
  };

  window.addEventListener('pageshow', hide);
})();
