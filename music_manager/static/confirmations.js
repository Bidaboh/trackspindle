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
  let sending = null, pending = null;
  const reviews = new WeakMap();
  function destination(form, submitter) {
    // Named controls such as <input name="action"> can shadow form.action.
    const path = submitter?.getAttribute('formaction') ?? form.getAttribute('action');
    const url = new URL(path || location.href, document.baseURI);
    url.hash = '';
    return url.href;
  }
  function payload(form, submitter) {
    const data = new FormData(form);
    if (submitter?.name) data.append(submitter.name, submitter.value);
    return data;
  }
  function current(review) {
    const {source, submitter, action, entries} = review;
    if (review !== pending || !source.isConnected || destination(source, submitter) !== action ||
        (submitter && (submitter.form !== source || submitter.matches(':disabled'))) ||
        window.TrackSession.ended) return false;
    // Also catch autofill and programmatic changes with no input event.
    const now = [...payload(source, submitter)];
    return now.length === entries.length && entries.every(([key,value],i) =>
      now[i][0] === key && now[i][1] === value);
  }
  function showUncertain() {
    if (!sending || window.TrackSession?.ended) return;
    const {url, form} = sending;
    const dialog = form.closest('dialog');
    if (dialog) {
      // Allow Escape again when the outcome is uncertain. Closing cannot
      // undo the request, so keep the status link outside the dialog too.
      sending.uncertain = true;
      if (!sending.handleClose) {
        sending.handleClose = () => {
          if (window.TrackSession?.ended) return;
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
    if (!dialog && !note.getClientRects().length) {
      (document.querySelector('main') || document.body).prepend(note);
    }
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
    const review = reviews.get(form);
    if (review && !current(review)) {
      event.preventDefault();
      review.invalidate();
      return;
    }
    const detail = {source:review?.source || form, submitter:review ? review.submitter : event.submitter, form};
    const allowed = document.dispatchEvent(new CustomEvent('trackspindle:approval', {detail,cancelable:true}));
    const stale = review && !current(review);
    if (!allowed || stale) {
      event.preventDefault();
      if (stale) review.invalidate();
      return;
    }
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
    for (const control of form.elements) {
      if (control.type === 'submit' && (owner === form || control.matches('[data-cf-approve]')))
        control.setAttribute('aria-disabled','true');
    }
    const note = message(form, 'Submitting… Wait for the result before taking another action.');
    if (owner !== form) owner.closest('.dashboard-actions')?.after(note);
    note.scrollIntoView({block:'nearest'});
    sending.note = note;
    sending.timer = window.setTimeout(showUncertain, 12000);
    // Form data is constructed only once all submit guards have accepted.
    // This signals submission of this source, never server success.
    const submitted = () => {
      if (!event.defaultPrevented && !window.TrackSession?.ended)
        document.dispatchEvent(new CustomEvent('trackspindle:approved', {detail}));
    };
    if ('FormDataEvent' in window) form.addEventListener('formdata', submitted, {once:true});
    else submitted();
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

  if (!window.AbortController || !window.HTMLDialogElement?.prototype.showModal || !window.fetch ||
      !HTMLFormElement.prototype.requestSubmit || !window.TrackSession?.preview) return;
  document.documentElement.dataset.cfDialog = '1';
  const nativeReview = new WeakSet();
  for (const type of ['input','change','reset']) {
    document.addEventListener(type, event => {
      const source = pending?.source;
      if (source && !sending && (source === event.target || source === event.target.form || source.contains(event.target)))
        pending.invalidate();
    }, true);
  }
  document.addEventListener('trackspindle:push', event => {
    if (event.detail.topics.includes('session')) {
      window.clearTimeout(sending?.timer);
      pending?.invalidate();
    }
  });
  document.addEventListener('submit', async event => {
    const form = event.target;
    if (event.defaultPrevented || !form.matches('form[data-confirm]') || nativeReview.has(form)) return;
    event.preventDefault();
    if (pending || sending) return;
    const submitter = event.submitter;
    const trigger = submitter || document.activeElement;
    form.setAttribute('data-confirm-pending','');
    const controller = new AbortController();
    let dialog;
    const review = pending = {source:form, submitter, action:destination(form, submitter), invalidate() {
      if (pending !== review) return;
      controller.abort();
      if (dialog?.open) dialog.close();
      release('The form changed. Review the current choices again before confirming.');
    }};
    const release = (text='') => {
      if (pending !== review) return;
      pending = null;
      form.removeAttribute('data-confirm-pending');
      if (form.isConnected && !window.TrackSession.ended) message(form, text);
    };
    const timeout = window.setTimeout(() => controller.abort(), 20000);
    try {
      const data = payload(form, submitter);
      review.entries = [...data];
      message(form, 'Preparing confirmation…');
      const response = await window.TrackSession.preview(review.action, {body:data, signal:controller.signal});
      if (response.status===403) {
        release('Review unavailable. Check your access and sign-in before starting another review.');
        return;
      }
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (!current(review)) { review.invalidate(); return; }
      const panel = page.querySelector('#action-confirmation');
      if (!panel || (!response.ok && !panel.hasAttribute('data-cf-problem')) || panel.hasAttribute('data-full-review') ||
          !panel.querySelector('[data-dismiss-confirm]')) throw Error();
      dialog = document.createElement('dialog');
      dialog.className = 'action-dialog';
      dialog.setAttribute('aria-labelledby', 'confirmation-title');
      dialog.append(document.importNode(panel, true));
      for (const final of dialog.querySelectorAll('form[data-cf-final]')) reviews.set(final, review);
      const cancel = dialog.querySelector('[data-dismiss-confirm]');
      cancel.hidden = false;
      cancel.addEventListener('click', e => {e.preventDefault();dialog.close();});
      dialog.addEventListener('close', () => {
        dialog.remove();
        release();
        if (!window.TrackSession.ended && !pending) {
          if (window.TrackAccess) TrackAccess.focus(trigger) || TrackAccess.heading();
          else trigger?.focus();
        }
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
      if (pending !== review || window.TrackSession.ended) return;
      if (review.entries && !current(review)) { review.invalidate(); return; }
      release();
      // Only offer a fresh preparation. Never replay a submitted approval.
      const note = message(form, 'The dialog could not open. Check your choices before continuing. ');
      const link = document.createElement('button');
      link.type = 'button';
      link.className = 'dashboard-button';
      link.textContent = 'Review on full page';
      link.addEventListener('click', () => {
        if (pending || sending || window.TrackSession.ended || !form.isConnected ||
            (submitter && (submitter.form !== form || submitter.matches(':disabled')))) return;
        nativeReview.add(form);
        form.dataset.cfNative = '1';
        try { form.requestSubmit(submitter || undefined); }
        finally { nativeReview.delete(form); delete form.dataset.cfNative; }
      });
      note.append(link);
      link.focus();
    } finally {
      window.clearTimeout(timeout);
    }
  });
})();
