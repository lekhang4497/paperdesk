// Paperdesk page behaviour: theme, sidebar, dialogs, menus, copy buttons, forms that take a while, the status line, chart
// tooltips, toasts. Everything but menus and dialogs also works without this file.
(() => {
  const root = document.documentElement;
  const store = {
    get(key) { try { return localStorage.getItem(key); } catch (e) { return null; } },
    set(key, value) { try { localStorage.setItem(key, value); } catch (e) { /* private mode */ } },
  };

  // The clipboard API only exists on localhost and https. Opened under another name, the old command still works.
  function copyText(text) {
    if (navigator.clipboard) return navigator.clipboard.writeText(text);
    const box = document.createElement('textarea');
    box.value = text;
    box.style.position = 'fixed';
    box.style.opacity = '0';
    document.body.append(box);
    box.select();
    const done = document.execCommand('copy');
    box.remove();
    return done ? Promise.resolve() : Promise.reject(new Error('copy'));
  }

  // On a phone the sidebar is a drawer over the page. While it is open the keyboard stays in it, and closing it gives the focus
  // back to the button that opened it.
  const phone = window.matchMedia('(max-width: 767px)');
  function setDrawer(open) {
    if ((root.dataset.drawer === 'open') === open) return;
    if (open) root.dataset.drawer = 'open'; else delete root.dataset.drawer;
    document.querySelector('.main')?.toggleAttribute('inert', open);
    document.querySelector(open ? '.sidebar button' : '.topbar [data-action="sidebar"]')?.focus();
  }
  phone.addEventListener('change', () => setDrawer(false));

  document.addEventListener('click', (event) => {
    const target = event.target.closest('[data-action], [data-open], [data-close], [data-copy], [data-dismiss]');

    // Close any open menu when the click lands outside it.
    document.querySelectorAll('details.menu[open]').forEach((menu) => {
      if (!menu.contains(event.target)) menu.removeAttribute('open');
    });
    if (!target) return;

    if (target.dataset.action === 'theme') {
      const dark = root.dataset.theme !== 'dark';
      if (dark) root.dataset.theme = 'dark'; else delete root.dataset.theme;
      store.set('paperdesk.theme', dark ? 'dark' : 'light');
    } else if (target.dataset.action === 'sidebar') {
      if (phone.matches) {
        setDrawer(root.dataset.drawer !== 'open');
      } else {
        const collapsed = root.dataset.sidebar !== 'collapsed';
        if (collapsed) root.dataset.sidebar = 'collapsed'; else delete root.dataset.sidebar;
        store.set('paperdesk.sidebar', collapsed ? 'collapsed' : 'open');
      }
    } else if (target.dataset.action === 'drawer-close') {
      setDrawer(false);
    } else if (target.dataset.open) {
      const dialog = document.getElementById(target.dataset.open);
      if (dialog) {
        const menu = target.closest('details.menu');
        if (menu) {                 // the browser gives the focus back to where it is now, and the menu's item is about to go
          menu.removeAttribute('open');
          menu.querySelector('summary').focus();
        }
        // A button can pre-fill fields of the dialog it opens: data-fill='{"venue": "ACL"}'
        if (target.dataset.fill) {
          for (const [name, value] of Object.entries(JSON.parse(target.dataset.fill))) {
            const input = dialog.querySelector(`[name="${name}"]`);
            if (input) { input.value = value; input.dispatchEvent(new Event('change', { bubbles: true })); }
          }
        }
        dialog.showModal();
        // Start in the first field, not on the close button. A phone would open its keyboard over the dialog, so not there.
        if (window.matchMedia('(pointer: fine)').matches) {
          dialog.querySelector('.dialog-body :is(input:not([type="hidden"]), select, textarea)')?.focus();
        }
      }
    } else if (target.dataset.close !== undefined) {
      target.closest('dialog')?.close();
    } else if (target.dataset.dismiss !== undefined) {
      target.closest('.toast').remove();
    } else if (target.dataset.copy) {
      copyText(target.dataset.copy).then(() => toast('Copied'), () => toast('Could not copy. Select the text instead.', 'error'));
    }
  });

  // Clicking the backdrop closes a dialog.
  document.querySelectorAll('dialog.dialog').forEach((dialog) => {
    dialog.addEventListener('click', (event) => { if (event.target === dialog) dialog.close(); });
  });

  // Escape closes what a click outside would close, and gives the focus back.
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    document.querySelectorAll('details.menu[open]').forEach((menu) => {
      menu.removeAttribute('open');
      menu.querySelector('summary').focus();
    });
    setDrawer(false);
    // Escape also stops a request that is under way, so its form can be sent again.
    document.querySelectorAll('[data-sent]').forEach((form) => {
      delete form.dataset.sent;
      const button = form.querySelector('button[aria-busy][data-label]');
      if (!button) return;
      button.innerHTML = button.dataset.label;
      button.removeAttribute('aria-busy');
    });
  });

  // Destructive forms ask first. A form is sent once, however often it is clicked, and a button with data-busy="Connecting…"
  // says so while the answer is on its way.
  document.addEventListener('submit', (event) => {
    const form = event.target;
    // Not form.method: in a form with a field of that name it is the field.
    if (form.getAttribute('method')?.toLowerCase() !== 'post' || event.defaultPrevented) return;
    if (form.dataset.sent || (form.dataset.confirm && !window.confirm(form.dataset.confirm))) {
      event.preventDefault();
      return;
    }
    form.dataset.sent = '1';
    const button = event.submitter;
    if (!button?.dataset.busy) return;
    button.setAttribute('aria-busy', 'true');
    button.dataset.label = button.innerHTML;
    button.textContent = button.dataset.busy;
  });
  // The browser may keep a page as it was and show it again after "back".
  window.addEventListener('pageshow', (event) => { if (event.persisted && document.querySelector('[data-sent]')) location.reload(); });

  // A page that shows a form again after a mistake starts at the message.
  document.querySelector('[data-focus]')?.focus();

  // Paperdesk may run on a server in another time zone, so the first setup proposes the zone of the browser.
  const zone = document.querySelector('select[data-guess]');
  if (zone) {
    const here = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const known = [...zone.options].find((option) => option.value === here);
    if (known && !zone.options[0].textContent.includes(here.replaceAll('_', ' '))) known.selected = true;
  }

  // Choosing a venue in the submit dialog picks its review form.
  document.querySelectorAll('[data-venue-select]').forEach((select) => {
    const form = select.closest('form');
    const sync = () => {
      const option = select.selectedOptions[0];
      const other = form.querySelector('[data-venue-other]');
      if (other) other.classList.toggle('hidden', select.value !== '__other');
      const formSelect = form.querySelector('[name="form"]');
      if (formSelect && option?.dataset.form) formSelect.value = option.dataset.form;
      const edition = form.querySelector('[name="edition"]');
      if (edition && option?.dataset.edition !== undefined && !edition.dataset.touched) edition.value = option.dataset.edition;
    };
    select.addEventListener('change', sync);
    form.querySelector('[name="edition"]')?.addEventListener('input', (e) => { e.target.dataset.touched = '1'; });
    sync();
  });

  // The line at the bottom of the sidebar: is everything saved and synced? Asked more often while deadlines are being fetched;
  // when they arrive, the page is loaded again, unless the user is in the middle of something.
  const status = document.querySelector('[data-status]');
  if (status?.dataset.status) {
    const editing = () => document.querySelector('dialog[open], .toast.error') || document.activeElement?.matches('input, textarea, select');
    const ask = async () => {
      let busy = Boolean(status.dataset.busy);
      if (!document.hidden) {
        try {
          const answer = await fetch(status.dataset.status);
          if (answer.ok && !answer.redirected) {
            const now = await answer.json();
            const line = status.querySelector('[data-sync-line]');
            if (line) {
              line.textContent = now.line;
              line.parentElement.className = `side-sync tone-${now.tone}`;
            }
            if (busy && !now.fetching) {
              if (!editing()) { location.reload(); return; }
              status.querySelector('[data-fetching]')?.remove();
              delete status.dataset.busy;
              busy = false;
            }
          }
        } catch (e) { /* Paperdesk was stopped, or the computer slept: the next round tells */ }
      }
      setTimeout(ask, busy ? 2000 : 30000);
    };
    setTimeout(ask, status.dataset.busy ? 2000 : 30000);
  }

  // One tooltip for every chart mark. Values lead, labels follow; text goes in with textContent.
  const tip = document.createElement('div');
  tip.className = 'tooltip hidden';
  tip.setAttribute('role', 'tooltip');
  const tipValue = document.createElement('b');
  const tipLabel = document.createElement('span');
  tip.append(tipValue, tipLabel);
  document.body.append(tip);
  const showTip = (el) => {
    tipValue.textContent = el.dataset.tip;
    tipLabel.textContent = el.dataset.tipLabel || '';
    tip.classList.remove('hidden');
    const box = el.getBoundingClientRect();
    const own = tip.getBoundingClientRect();
    const left = Math.min(window.innerWidth - own.width - 8, Math.max(8, box.left + box.width / 2 - own.width / 2));
    tip.style.left = `${left}px`;
    tip.style.top = `${Math.max(8, box.top - own.height - 6)}px`;
  };
  const hideTip = () => tip.classList.add('hidden');
  document.addEventListener('pointerover', (e) => { const el = e.target.closest('[data-tip]'); if (el) showTip(el); });
  document.addEventListener('pointerout', (e) => { if (e.target.closest('[data-tip]')) hideTip(); });
  document.addEventListener('focusin', (e) => { const el = e.target.closest('[data-tip]'); if (el) showTip(el); });
  document.addEventListener('focusout', hideTip);

  // Toasts: good news goes away by itself, a problem stays until it is closed, because it says what to do.
  const toasts = document.querySelector('.toasts');
  function toast(text, kind = 'ok') {
    const item = document.createElement('div');
    item.className = `toast ${kind}`;
    item.textContent = text;
    toasts.append(item);
    setTimeout(() => item.remove(), kind === 'error' ? 9000 : 2600);
  }
  toasts.querySelectorAll('.toast:not(.error)').forEach((item) => setTimeout(() => item.remove(), 5000));
})();
