// Bundled into the page so startup gaps cannot strand a script request.
document.addEventListener('DOMContentLoaded', () => {
  if (!window.fetch || !window.AbortController) return;
  const parse = html => new DOMParser().parseFromString(html, 'text/html');
  const options = {credentials: 'same-origin', mode: 'same-origin', cache: 'no-store', redirect: 'error'};

  function poll(read, message) {
    let timer, busy = false, finished = false;
    async function check() {
      if (busy || finished || document.hidden) return;
      busy = true;
      clearTimeout(timer);
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), 10000);
      try {
        finished = await read(controller.signal);
      } catch {
        message.textContent = 'Waiting for TrackSpindle to reconnect. The last update is shown above. Retrying automatically…';
      } finally {
        clearTimeout(timeout);
        busy = false;
        if (finished) document.removeEventListener('visibilitychange', check);
        else if (!document.hidden) timer = setTimeout(check, 4000);
      }
    }
    document.addEventListener('visibilitychange', check);
    return check;
  }

  function watch(panel, uncertain = false) {
    const url = location.pathname;
    const controls = document.createElement('div');
    const message = document.createElement('p');
    message.setAttribute('role', 'status');
    message.textContent = 'Checking reset progress…';
    const button = document.createElement('button');
    button.className = 'dashboard-button';
    button.textContent = 'Check now';
    controls.append(message, button);
    panel.after(controls);
    const check = poll(async signal => {
      const response = await fetch(url, {...options, signal});
      if (response.status === 403 && response.headers.get('X-Reset-Status') === 'unavailable') {
        message.textContent = 'TrackSpindle is reachable. This browser cannot verify the result. Open Database and check the reset before taking further action.';
        const link = document.createElement('a');
        link.href = '../';
        link.textContent = 'Review reset';
        button.replaceWith(link);
        return true;
      }
      if (!response.ok) throw Error();
      const next = parse(await response.text()).querySelector('[data-reset-state]');
      const state = next?.dataset.resetState;
      if (!['queued','running','succeeded','failed','held','cancelled'].includes(state)) throw Error();
      if (uncertain && !['queued','running'].includes(state)) {
        // A lost approval response might have left a previous reset cookie.
        message.textContent = 'TrackSpindle is reachable. Approval was not confirmed. Check the latest reset in Database before continuing.';
        const link = document.createElement('a');
        link.href = '../';
        link.textContent = 'Review reset';
        button.replaceWith(link);
        return true;
      }
      uncertain = false;
      if (!panel.isEqualNode(next)) {
        panel.replaceWith(next);
        panel = next;
      }
      if (state === 'queued' || state === 'running') {
        message.textContent = 'Checking every 4 seconds. This page will stay open during restart.';
        return false;
      }
      message.textContent = 'TrackSpindle is back online.';
      button.remove();
      return true;
    }, message);
    button.addEventListener('click', check);
    check();
  }

  const progress = document.querySelector('[data-reset-state]');
  if (progress) return watch(progress);
  let review = document.querySelector('[data-reset-review]');
  if (!review || !window.TrackSession) return;
  let submitting = false;
  const preview = review.querySelector('[data-reset-preview]');
  if (preview) {
    const message = review.querySelector('[data-watch-message]');
    const check = poll(async signal => {
      if (submitting || window.TrackSession.ended) return true;
      if (review.querySelector('form :focus') || !window.getSelection().isCollapsed) return false;
      const response = await window.TrackSession.read(preview.href, {signal});
      if (!response.ok) throw Error();
      const next = parse(await response.text()).querySelector('[data-reset-review]');
      if (!next) throw Error();
      if (['planning','building'].includes(next.dataset.resetReview)) {
        const status = next.querySelector('[data-preview-counts]');
        if (!status) throw Error();
        const current = review.querySelector('[data-preview-counts]');
        if (!current.isEqualNode(status)) current.replaceWith(status);
        message.textContent = 'Checking every 4 seconds.';
        return false;
      }
      review.replaceWith(next);
      review = next;
      return true;
    }, message);
    preview.addEventListener('click', event => { event.preventDefault(); check(); });
    check();
  }

  document.addEventListener('submit', async event => {
    const form = event.target;
    if (event.defaultPrevented || !form.matches('[data-reset-approval]')) return;
    event.preventDefault();
    if (submitting) return;
    submitting = true;
    const body = new FormData(form);
    form.reset();
    for (const control of review.querySelectorAll('button, input')) control.disabled = true;
    const notice = document.createElement('p');
    notice.setAttribute('role', 'status');
    notice.textContent = 'Waiting for reset approval…';
    form.append(notice);
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 30000);
    let uncertain = true;
    try {
      // Submit exactly once. A network failure must never replay this POST.
      const response = await window.TrackSession.preview(form.action, {
        body, signal: controller.signal, headers: {'X-Reset-Watch': '1'}
      });
      if (response.status === 409) {
        const problem = parse(await response.text()).querySelector('[data-reset-review]');
        if (problem) { review.replaceWith(problem); return; }
      }
      uncertain = response.status !== 204;
    } catch {
      if (window.TrackSession.ended) return;
    } finally {
      clearTimeout(timeout);
    }
    const main = document.createElement('main');
    main.className = 'container db-page py-4';
    const title = document.createElement('h1');
    title.textContent = document.title = 'TrackSpindle reset';
    const panel = document.createElement('section');
    panel.className = 'detail-panel';
    panel.textContent = uncertain ? 'Approval could not be confirmed. Do not submit again.' :
      'Reset approved. Keep other applications stopped until maintenance finishes.';
    main.append(title, panel);
    history.replaceState(null, '', review.dataset.progressUrl);
    window.TrackSession.end();
    document.body.replaceChildren(main);
    watch(panel, uncertain);
  });
}, {once:true});
