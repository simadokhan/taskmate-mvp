// TaskMate front-end: sends actions to /api/p/<id>/act and refreshes the page
// regions in place (no full reload), so the balance meter updates live (AC-7).
(function () {
  const pid = document.body.dataset.pid;
  const toastEl = document.getElementById('toast');
  let toastTimer;

  function toast(msg, isErr) {
    if (!msg) return;
    toastEl.textContent = msg;
    toastEl.className = 'toast show' + (isErr ? ' err' : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toastEl.className = 'toast'; }, isErr ? 5000 : 2600);
  }
  window.toast = toast;

  window.copyText = function (text, msg) {
    const done = () => toast(msg || 'Copied');
    const fallback = () => {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      let ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      ta.remove();
      ok ? done() : toast('Select the link and press Ctrl+C', true);
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, fallback);
      return;
    }
    fallback();
  };

  async function refresh() {
    const res = await fetch(location.href, { headers: { 'X-Refresh': '1' } });
    const html = await res.text();
    const doc = new DOMParser().parseFromString(html, 'text/html');
    document.querySelectorAll('[data-region]').forEach(el => {
      const fresh = doc.querySelector(`[data-region="${el.dataset.region}"]`);
      if (fresh) el.innerHTML = fresh.innerHTML;
    });
    // keep the bell count in sync
    const bell = document.querySelector('[data-toggle="notes"]');
    const freshBell = doc.querySelector('[data-toggle="notes"]');
    if (bell && freshBell) bell.innerHTML = freshBell.innerHTML;
    const notes = document.getElementById('notes'), freshNotes = doc.getElementById('notes');
    if (notes && freshNotes) notes.innerHTML = freshNotes.innerHTML;
  }
  window.refresh = refresh;

  async function act(fd, opts = {}) {
    const res = await fetch(`/api/p/${pid}/act`, { method: 'POST', body: fd });
    let data = {};
    try { data = await res.json(); } catch (e) { data = { ok: false, error: 'Something went wrong' }; }
    if (!data.ok) {
      toast(data.error, true);
      if (opts.onError) opts.onError(data);
      return data;
    }
    toast(data.message);
    if (opts.reload) location.reload(); else await refresh();
    return data;
  }
  window.act = act;

  // forms marked data-act are sent with fetch
  document.addEventListener('submit', async (e) => {
    const form = e.target;
    if (!form.matches('[data-act]')) return;
    e.preventDefault();
    const fd = new FormData(form);
    if (e.submitter && e.submitter.name) fd.set(e.submitter.name, e.submitter.value);
    const btn = e.submitter;
    const label = btn ? btn.innerHTML : '';
    if (btn) { btn.disabled = true; if (form.dataset.busy) btn.innerHTML = `<span class="spin"></span> ${form.dataset.busy}`; }
    const dlg = form.closest('dialog');
    const result = await act(fd, { reload: form.dataset.reload === '1', onError: window[form.dataset.onerror] });
    if (btn && document.body.contains(btn)) { btn.disabled = false; btn.innerHTML = label; }
    if (result.ok && dlg) { dlg.close(); form.reset(); }
    if (result.ok && result.review) showReview(result.review);
  });

  // AI review pop-up (after a submission, or from the "AI review" button)
  window.showReview = function (r, title) {
    const d = document.getElementById('dlg-review');
    d.querySelector('#rv-head').textContent = r.headline || 'AI review';
    d.querySelector('#rv-task').textContent = title || '';
    d.querySelector('#rv-text').textContent = r.feedback || '';
    const ul = d.querySelector('#rv-missing'); ul.innerHTML = '';
    (r.missing || []).forEach(m => { const li = document.createElement('li'); li.textContent = m; ul.appendChild(li); });
    d.querySelector('#rv-foot').textContent = (r.decision === 'done'
      ? 'The task is now Done. ' : 'The task stays Submitted so you can improve it. ')
      + 'Teammates can still overrule this review. Checked by: ' + (r.provider || 'AI');
    d.showModal();
  };

  // ---------------- assistant side chat
  const chat = document.getElementById('chat');
  if (chat && pid) {
    const log = document.getElementById('chat-log');
    let loaded = false;
    const fmt = t => t.replace(/[&<>]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]))
                     .replace(/\*\*(.+?)\*\*/g, '<b>$1</b>');
    function bubble(role, text, src) {
      const el = document.createElement('div');
      el.className = 'msg ' + role;
      el.innerHTML = fmt(text) + (src ? `<span class="src">${src}</span>` : '');
      log.appendChild(el); log.scrollTop = log.scrollHeight; return el;
    }
    async function open() {
      chat.hidden = false; document.body.classList.add('chat-open');
      if (!loaded) {
        loaded = true;
        const r = await fetch(`/api/p/${pid}/chat`).then(x => x.json()).catch(() => ({}));
        if (r.ok && r.messages.length) r.messages.forEach(m => bubble(m.role, m.content, m.role === 'assistant' ? m.provider : ''));
        else bubble('assistant', 'Hi! I know your project board. Ask me what a teammate did, what you still need to finish, or how to manage a task.');
      }
      chat.querySelector('textarea').focus();
    }
    async function send(q) {
      if (!q.trim()) return;
      bubble('user', q);
      const wait = bubble('assistant typing', 'Thinking…');
      const fd = new FormData(); fd.set('q', q);
      const r = await fetch(`/api/p/${pid}/agent`, { method: 'POST', body: fd }).then(x => x.json())
        .catch(() => ({ ok: false, error: 'Could not reach TaskMate' }));
      wait.remove();
      if (r.ok) {
        bubble('assistant', r.answer, r.provider);
        if (r.changed) setTimeout(() => window.location.reload(), 700);
      } else bubble('assistant', r.error || 'Something went wrong');
    }
    document.getElementById('chat-open').onclick = open;
    document.getElementById('chat-close').onclick = () => { chat.hidden = true; document.body.classList.remove('chat-open'); };
    document.getElementById('chat-chips').addEventListener('click', e => {
      if (e.target.tagName === 'BUTTON') send(e.target.textContent);
    });
    const form = document.getElementById('chat-form');
    const ta = form.querySelector('textarea');
    form.addEventListener('submit', e => { e.preventDefault(); const q = ta.value; ta.value = ''; send(q); });
    ta.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); } });
  }

  // inline edits on the draft plan: save when a field changes
  document.addEventListener('change', (e) => {
    const row = e.target.closest('[data-draft-row]');
    if (!row) return;
    const fd = new FormData();
    fd.set('action', 'edit_draft');
    fd.set('task', row.dataset.draftRow);
    row.querySelectorAll('[data-f]').forEach(inp => fd.set(inp.dataset.f, inp.value));
    act(fd);
  });

  // dialogs: <button data-open="dlg-id" data-task="3" data-title="..."> fills matching [name] fields
  document.addEventListener('click', (e) => {
    const opener = e.target.closest('[data-open]');
    if (opener) {
      const dlg = document.getElementById(opener.dataset.open);
      Object.entries(opener.dataset).forEach(([k, v]) => {
        if (k === 'open') return;
        dlg.querySelectorAll(`[name="${k}"], [data-fill="${k}"]`).forEach(el => {
          if (el.matches('input, select, textarea')) el.value = v; else el.textContent = v;
        });
      });
      if (dlg.dataset.prepare && window[dlg.dataset.prepare]) window[dlg.dataset.prepare](dlg, opener.dataset);
      dlg.showModal();
      return;
    }
    if (e.target.closest('[data-close]')) { e.target.closest('dialog').close(); return; }

    const toggler = e.target.closest('[data-toggle]');
    document.querySelectorAll('.menu').forEach(m => {
      if (!toggler || m.id !== toggler.dataset.toggle) { if (!e.target.closest('.menu')) m.classList.add('hidden'); }
    });
    if (toggler) {
      const menu = document.getElementById(toggler.dataset.toggle);
      menu.classList.toggle('hidden');
      if (toggler.dataset.toggle === 'notes' && !menu.classList.contains('hidden') && pid) {
        const fd = new FormData(); fd.set('action', 'read_notes');
        fetch(`/api/p/${pid}/act`, { method: 'POST', body: fd }).then(() => {
          const b = toggler.querySelector('.badge'); if (b && !document.querySelector('#notes .mi.unread .icon-dot')) b.remove();
        });
      }
    }
  });

  // CV dropzone: drag a file onto it
  document.querySelectorAll('.dropzone').forEach(dz => {
    const input = dz.querySelector('input[type=file]');
    ['dragenter', 'dragover'].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.add('over'); }));
    ['dragleave', 'drop'].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.remove('over'); }));
    dz.addEventListener('drop', e => {
      if (e.dataTransfer.files.length) { input.files = e.dataTransfer.files; input.dispatchEvent(new Event('change')); }
    });
  });

  // trade dialog: only show the chosen teammate's open tasks
  window.prepareTrade = function (dlg) {
    const who = dlg.querySelector('select[name="to_user"]');
    const req = dlg.querySelector('select[name="requested"]');
    function filter() {
      req.querySelectorAll('option[data-owner]').forEach(o => { o.hidden = o.dataset.owner !== who.value; });
      req.value = '';
    }
    who.onchange = filter; filter();
  };

  // AI failure: show the Retry / Manual Mode banner
  window.aiFailed = function (data) {
    const b = document.getElementById('ai-failed');
    if (b) { b.classList.remove('hidden'); b.querySelector('[data-msg]').textContent = data.error; }
  };
})();
