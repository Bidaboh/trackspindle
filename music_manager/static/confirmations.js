(() => {
  function message(form, text) {
    let note = form.querySelector('[data-cf-feedback]');
    if (!note) {
      note = document.createElement('div');
      note.className = 'cf-feedback';
      note.dataset.cfFeedback = '';
      note.setAttribute('role', 'status');
      form.append(note);
    }
    note.textContent = text;
    return note;
  }

  // Native navigation owns the final POST, redirects and any response cookies.
  // Keep successful controls (including named submitters) in the submitted data.
  let sending = null;
  function showUncertain() {
    if (!sending) return;
    const {url, form} = sending;
    const dialog = form.closest('dialog');
    if (dialog) {
      // Allow Escape again when the outcome is uncertain. Closing cannot
      // undo the request, so keep the status link outside the dialog too.
      sending.uncertain = true;
      if (!sending.handleClose) {
        sending.handleClose = () => {
          const reminder = document.createElement('div');
          reminder.className = 'cf-feedback';
          reminder.setAttribute('role', 'status');
          reminder.append('A previous submission may still have completed. ');
          const status = document.createElement('a');
          status.href = url;
          status.textContent = 'Check current status before taking further action';
          reminder.append(status);
          (document.querySelector('main') || document.body).prepend(reminder);
          status.focus();
        };
        dialog.addEventListener('close', sending.handleClose, {once:true});
      }
    }
    const note = sending.note;
    note.textContent = 'Outcome not confirmed here. This action may already have been accepted. Check the current record or history before starting another review. ';
    const link = document.createElement('a');
    link.href = url;
    link.textContent = 'Check current status';
    note.append(link);
    if (dialog) {
      const close = document.createElement('button');
      close.type = 'button';
      close.className = 'dashboard-button';
      close.textContent = 'Close without cancelling the request';
      close.addEventListener('click', () => dialog.close());
      note.append(' ', close);
    }
    note.scrollIntoView({block:'nearest'});
  }
  document.addEventListener('submit', event => {
    const form = event.target;
    if (event.defaultPrevented) return;
    if (sending) {
      if (form === sending.form || form.matches('[data-cf-final],[data-cf-page],[data-confirm]') || event.submitter?.matches('[data-cf-approve]')) event.preventDefault();
      return;
    }
    const owner = event.submitter?.matches('[data-cf-approve]') ? event.submitter : form;
    if (owner === form && (!form.matches('[data-cf-final]') || event.submitter?.matches('[data-back]'))) return;
    const url = new URL(owner.dataset.cfStatus || '/', location.href);
    sending = {form, url: url.origin === location.origin ? url.href : '/'};
    form.setAttribute('data-confirm-pending', '');
    const box = form.closest('dialog');
    if (box) {
      box.addEventListener('cancel', e => { if (!sending.uncertain) e.preventDefault(); });
      box.querySelectorAll('[data-dismiss-confirm],.dn-dismiss,[data-back]').forEach(node => {
        node.setAttribute('aria-disabled', 'true');
        node.addEventListener('click', e => {
          e.preventDefault();
          e.stopImmediatePropagation();
        }, true);
      });
    }
    const button = event.submitter;
    if (button) button.setAttribute('aria-disabled','true');
    const note = message(form, 'Submitting… Wait for the result before taking another action.');
    if (owner !== form) owner.closest('.dashboard-actions')?.after(note);
    note.scrollIntoView({block:'nearest'});
    sending.note = note;
    sending.timer = window.setTimeout(showUncertain, 12000);
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted && sending) {
      window.clearTimeout(sending.timer);
      showUncertain();
    }
  });
  document.addEventListener('htmx:beforeSwap', event => {
    if (sending && event.detail.target?.contains(sending.form)) event.preventDefault();
  });

  if (!window.AbortController || !window.HTMLDialogElement?.prototype.showModal || !window.fetch || !HTMLFormElement.prototype.requestSubmit) return;
  let pending = false;
  const nativeReview = new WeakSet();
  document.addEventListener('submit', async event => {
    const form = event.target;
    if (event.defaultPrevented || !form.matches('form[data-confirm]') || nativeReview.has(form)) return;
    event.preventDefault();
    if (pending || sending) return;
    pending = true;
    const submitter = event.submitter;
    const trigger = submitter || document.activeElement;
    form.setAttribute('data-confirm-pending','');
    const release = () => {
      pending = false;
      form.removeAttribute('data-confirm-pending');
      message(form, '');
    };
    let dialog;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 20000);
    try {
      const data = new FormData(form);
      if (submitter?.name) data.append(submitter.name, submitter.value);
      message(form, 'Preparing confirmation…');
      const response = await fetch(form.action || location.href, {
        method:'POST', body:data, credentials:'same-origin', redirect:'error', signal:controller.signal
      });
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const panel = page.querySelector('#action-confirmation');
      if (!panel || (!response.ok && !panel.hasAttribute('data-cf-problem')) || panel.hasAttribute('data-full-review') ||
          !panel.querySelector('[data-dismiss-confirm]')) throw Error();
      dialog = document.createElement('dialog');
      dialog.className = 'action-dialog';
      dialog.setAttribute('aria-labelledby', 'confirmation-title');
      dialog.append(document.importNode(panel, true));
      const cancel = dialog.querySelector('[data-dismiss-confirm]');
      cancel.hidden = false;
      cancel.addEventListener('click', e => {e.preventDefault();dialog.close();});
      dialog.addEventListener('close', () => {
        dialog.remove();
        release();
        if (window.TrackAccess) TrackAccess.focus(trigger) || TrackAccess.heading();
        else trigger?.focus();
      }, {once:true});
      document.body.append(dialog);
      message(form, '');
      dialog.showModal();
      cancel.focus({preventScroll:true});
      if (dialog.scrollHeight > dialog.clientHeight) {
        const heading = dialog.querySelector('#confirmation-title');
        heading.tabIndex = -1;
        heading.focus({preventScroll:true});
      }
      dialog.scrollTop = 0;
    } catch (_) {
      dialog?.remove();
      release();
      // Only offer a fresh preparation. Never replay a submitted approval.
      const note = message(form, 'The dialog could not open. Check your choices before continuing. ');
      const link = document.createElement('button');
      link.type = 'button';
      link.className = 'dashboard-button';
      link.textContent = 'Review on full page';
      link.addEventListener('click', () => {
        nativeReview.add(form);
        try { form.requestSubmit(submitter?.form === form ? submitter : undefined); }
        finally { nativeReview.delete(form); }
      });
      note.append(link);
      link.focus();
    } finally {
      window.clearTimeout(timeout);
    }
  });
})();
