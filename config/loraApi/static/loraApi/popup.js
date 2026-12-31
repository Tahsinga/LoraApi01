// Lora popups: used instead of the browser's confirm() and alert() boxes, styled like the
// POSViewer update popup.
//   if (!(await loraConfirm('Delete this?', { title: 'Delete user', ok: 'Delete', danger: true }))) return;
//   loraAlert('Something went wrong.');
//   <form data-confirm="Delete Mary?" data-confirm-title="Delete user" data-confirm-ok="Delete" data-confirm-danger>
(() => {
  const css = `
    .lora-pop { width:min(460px, calc(100vw - 32px)); padding:0; border:0; border-radius:14px; overflow:hidden; color:#182326; box-shadow:0 30px 80px rgba(9,40,38,.35); font-family:Poppins,Arial,sans-serif; }
    .lora-pop::backdrop { background:rgba(12,32,31,.45); backdrop-filter:blur(3px); }
    .lora-pop[open] { animation:lora-pop-in .22s ease-out; }
    @keyframes lora-pop-in { from { opacity:0; transform:translateY(14px) scale(.97); } to { opacity:1; transform:none; } }
    .lora-pop-head { position:relative; padding:24px 26px 20px; color:#fff; background:linear-gradient(135deg, #087f78, #075d5a 70%); }
    .lora-pop.danger .lora-pop-head { background:linear-gradient(135deg, #c2463a, #8f2a22 70%); }
    .lora-pop-icon { display:grid; place-items:center; width:46px; height:46px; margin-bottom:12px; background:rgba(255,255,255,.16); border:1px solid rgba(255,255,255,.3); border-radius:12px; }
    .lora-pop-icon svg { width:24px; height:24px; }
    .lora-pop-head p { margin:0 0 4px; opacity:.8; font:700 10px Poppins,Arial,sans-serif; letter-spacing:1.6px; text-transform:uppercase; }
    .lora-pop-head h3 { margin:0; padding-right:30px; font:600 20px/1.25 Poppins,Arial,sans-serif; }
    .lora-pop-x { position:absolute; top:14px; right:14px; width:32px; height:32px; color:#fff; background:rgba(255,255,255,.12); border:0; border-radius:50%; cursor:pointer; font:20px/1 Arial,sans-serif; }
    .lora-pop-x:hover { background:rgba(255,255,255,.25); }
    .lora-pop-body { margin:0; padding:20px 26px 8px; white-space:pre-line; font:13px/1.65 Poppins,Arial,sans-serif; }
    .lora-pop-actions { display:flex; justify-content:flex-end; gap:10px; padding:14px 26px 22px; }
    .lora-pop-actions button { height:44px; padding:0 20px; border:0; border-radius:8px; cursor:pointer; font:700 11px Poppins,Arial,sans-serif; letter-spacing:.5px; text-transform:uppercase; }
    .lora-pop-actions button:focus { outline:none; }
    .lora-pop-actions button:focus-visible { outline:3px solid rgba(8,127,120,.35); outline-offset:2px; }
    .lora-pop.danger .lora-pop-actions button:focus-visible { outline-color:rgba(178,58,42,.35); }
    .lora-pop-no { color:#182326; background:#e7ecea; }
    .lora-pop-no:hover { background:#dbe3df; }
    .lora-pop-ok { color:#fff; background:#087f78; box-shadow:0 6px 16px rgba(8,127,120,.3); }
    .lora-pop-ok:hover { background:#075d5a; }
    .lora-pop.danger .lora-pop-ok { background:#b23a2a; box-shadow:0 6px 16px rgba(178,58,42,.3); }
    .lora-pop.danger .lora-pop-ok:hover { background:#8f2a22; }`;
  const icons = {
    question: '<path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3"/><path d="M12 17h.01"/><circle cx="12" cy="12" r="10"/>',
    warning: '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
    info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
  };
  const queue = [];
  let showing = false;

  function build() {
    if (!document.getElementById('lora-pop-style')) {
      const style = document.createElement('style');
      style.id = 'lora-pop-style';
      style.textContent = css;
      document.head.appendChild(style);
    }
    const dialog = document.createElement('dialog');
    dialog.className = 'lora-pop';
    dialog.innerHTML = `<div class="lora-pop-head"><button type="button" class="lora-pop-x" aria-label="Close">×</button>
      <div class="lora-pop-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"></svg></div>
      <p></p><h3></h3></div><p class="lora-pop-body"></p>
      <div class="lora-pop-actions"><button type="button" class="lora-pop-no"></button><button type="button" class="lora-pop-ok"></button></div>`;
    document.body.appendChild(dialog);
    return dialog;
  }

  function next() {
    if (showing || !queue.length) return;
    showing = true;
    const { message, options, resolve } = queue.shift();
    const dialog = build();
    const alertOnly = options.alert;
    dialog.classList.toggle('danger', Boolean(options.danger));
    dialog.querySelector('svg').innerHTML = icons[options.danger ? 'warning' : alertOnly ? 'info' : 'question'];
    dialog.querySelector('.lora-pop-head p').textContent = options.eyebrow || (alertOnly ? 'Lora' : 'Please confirm');
    dialog.querySelector('h3').textContent = options.title || (alertOnly ? 'Message' : 'Are you sure?');
    dialog.querySelector('.lora-pop-body').textContent = String(message ?? '');
    const ok = dialog.querySelector('.lora-pop-ok');
    const no = dialog.querySelector('.lora-pop-no');
    ok.textContent = options.ok || (alertOnly ? 'OK' : 'Yes, continue');
    no.textContent = options.cancel || 'Not now';
    no.hidden = Boolean(alertOnly);
    let answer = false;
    const finish = value => { answer = value; dialog.close(); };
    ok.addEventListener('click', () => finish(true));
    no.addEventListener('click', () => finish(false));
    dialog.querySelector('.lora-pop-x').addEventListener('click', () => finish(false));
    dialog.addEventListener('click', event => { if (event.target === dialog) finish(false); });
    dialog.addEventListener('close', () => {
      dialog.remove();
      showing = false;
      resolve(alertOnly ? undefined : answer);
      next();
    });
    dialog.showModal();
    (alertOnly || !options.danger ? ok : no).focus();
  }

  function open(message, options) {
    return new Promise(resolve => { queue.push({ message, options: options || {}, resolve }); next(); });
  }

  window.loraConfirm = (message, options) => open(message, options);
  window.loraAlert = (message, options) => open(message, { ...(options || {}), alert: true });
  // Any alert() left in a page shows the Lora popup too (it no longer stops the page while open).
  window.alert = message => { window.loraAlert(message); };

  // <form data-confirm="..."> asks first, then submits.
  document.addEventListener('submit', event => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.dataset.confirm || form.dataset.confirmed) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    window.loraConfirm(form.dataset.confirm, {
      title: form.dataset.confirmTitle, ok: form.dataset.confirmOk, danger: 'confirmDanger' in form.dataset,
    }).then(yes => {
      if (!yes) return;
      form.dataset.confirmed = '1';
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    });
  }, true);
})();
