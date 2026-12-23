(() => {
  'use strict';
  const main = document.querySelector('main');
  if (!main) return;
  const output = document.createElement('span');
  output.className = 'visually-hidden';
  output.setAttribute('role', 'status');
  output.setAttribute('aria-atomic', 'true');
  main.append(output);
  const titles = new Set();
  let announceTimer;
  function announce(text) {
    if (!text) return;
    titles.add(text);
    clearTimeout(announceTimer);
    output.textContent = '';
    announceTimer = setTimeout(() => {
      output.textContent = Array.from(titles).join('. ');
      titles.clear();
    }, 100);
  }

  // A receipt belongs to one page load. Never store notice content or
  // dismissal state in browser storage, or suppress a future action.
  function refreshButtons() {
    for (const button of main.querySelectorAll('[data-sf-dismiss][hidden]')) {
      button.hidden = false;
    }
  }
  function dismiss(node) {
    const focused = node.contains(document.activeElement);
    const owner = node.closest('.setting-row, .output-setting, .detail-panel, .detail-page') || main;
    const next = node.nextElementSibling;
    node.remove();
    if (focused) {
      const target = owner.matches('.setting-row,.output-setting') ?
        owner.querySelector('h3,summary') : owner.querySelector('h1,h2') || next || main;
      if (!window.TrackAccess?.focus(target)) {
        if (!window.TrackAccess?.focus(next)) window.TrackAccess?.heading();
      }
      announce('Notice dismissed.');
    }
  }
  main.addEventListener('click', event => {
    const button = event.target.closest('[data-sf-dismiss]');
    if (button) dismiss(button.closest('[data-sf-notice]'));
  });

  // Swaps may recreate an entire region. Compare semantic states rather
  // than element identity, transfer bytes, counts or sample timestamps.
  let previous = new Set();
  function refresh(initial = false) {
    // Only collapse identical adjacent notices in the same context.
    // Equal wording on different records must stay visible.
    for (const node of main.querySelectorAll('[data-sf-notice] + [data-sf-notice]')) {
      const prior = node.previousElementSibling;
      if (prior?.matches('[data-sf-notice]') && !node.contains(document.activeElement) &&
          node.className === prior.className && node.dataset.sfWatch === prior.dataset.sfWatch &&
          node.querySelector('.sf-copy').isEqualNode(prior.querySelector('.sf-copy')) &&
          Boolean(node.querySelector('[data-sf-dismiss]')) === Boolean(prior.querySelector('[data-sf-dismiss]'))) {
        node.remove();
      }
    }
    refreshButtons();
    const current = new Set();
    for (const node of main.querySelectorAll('[data-sf-watch]')) {
      if (node.closest('[hidden]') || !node.getClientRects().length) continue;
      const title = node.querySelector('.sf-copy > strong')?.textContent.trim();
      if (!title) continue;
      const key = node.dataset.sfWatch + ':' + title;
      if (!initial && !previous.has(key) && !current.has(key)) announce(title);
      current.add(key);
    }
    previous = current;
  }
  refresh(true);
  // Announce the result once on navigation, without speaking paths or diagnostic details.
  document.addEventListener('DOMContentLoaded', () => {
    for (const button of main.querySelectorAll('[data-sf-dismiss]')) {
      const receipt = button.closest('[data-sf-notice]');
      if (receipt?.getClientRects().length) announce(receipt.querySelector('strong')?.textContent);
    }
  }, {once:true});
  document.addEventListener('htmx:afterSwap', () => refresh());
  document.addEventListener('trackspindle:system-refresh', () => refresh());
  document.addEventListener('trackspindle:database-refresh', () => refresh());

  let offline = false, active, timeout;
  function connection(available) {
    if (available === !offline) return;
    offline = !available;
    const anchor = main.querySelector('[data-sf-connection]');
    if (!anchor) return;
    clearTimeout(timeout);
    const template = document.getElementById(available ? 'sf-restored' : 'sf-unavailable');
    const notice = template.content.firstElementChild.cloneNode(true);
    notice.removeAttribute('role');
    const focused = active?.contains(document.activeElement);
    active?.remove();
    anchor.append(notice);
    active = notice;
    refreshButtons();
    if (focused) window.TrackAccess?.focus(notice);
    announce(notice.querySelector('strong').textContent);
    if (!available) return;
    function expire() {
      if (!notice.isConnected) return;
      if (document.hidden || notice.matches(':hover,:focus-within') ||
          notice.contains(window.getSelection()?.anchorNode)) {
        timeout = setTimeout(expire, 2000);
      } else notice.remove();
    }
    timeout = setTimeout(expire, 8000);
  }
  window.TrackNotices = {connection};
})();
