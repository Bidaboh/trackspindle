/* Switch one inspected snapshot without rereading the file or decoding audio. */
(() => {
  const root = document.querySelector('[data-file-inspection]');
  if (!root) return;
  const nav = root.querySelector('[data-file-tabs]');
  const tabs = Array.from(nav.querySelectorAll('[data-file-tab]'));
  const panels = new Map(Array.from(root.querySelectorAll('[data-file-panel]'), p => [p.dataset.filePanel, p]));
  if (!tabs.every(a => panels.has(a.dataset.fileTab))) return;

  const filters = root.querySelector('[data-file-filters]');
  const fields = Array.from(root.querySelectorAll('[data-file-field]'));
  const result = root.querySelector('[data-file-filter-result]');
  const buttons = filters ? Array.from(filters.querySelectorAll('[data-file-filter]')) : [];
  function showFields(name) {
    if (!buttons.some(b => b.dataset.fileFilter === name)) return;
    let count = 0;
    fields.forEach(row => {
      const status = row.dataset.fileField;
      const visible = name === 'All' || status === name ||
        (name === 'Attention' && (status === 'Different' || status === 'Missing'));
      row.hidden = !visible;
      if (visible) count++;
    });
    buttons.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.fileFilter === name)));
    if (result) {
      result.hidden = false;
      result.textContent = count ? 'Showing ' + count + ' of ' + fields.length + ' fields.' :
        'No fields match this filter.';
    }
  }
  if (filters) {
    filters.hidden = false;
    showFields('All');
    filters.addEventListener('click', event => {
      const button = event.target.closest('[data-file-filter]');
      if (button) showFields(button.dataset.fileFilter);
    });
  }

  nav.setAttribute('role', 'tablist');
  tabs.forEach(a => {
    a.setAttribute('role', 'tab');
    a.setAttribute('aria-controls', 'file-' + a.dataset.fileTab);
    const panel = panels.get(a.dataset.fileTab);
    panel.setAttribute('role', 'tabpanel');
    panel.setAttribute('aria-labelledby', a.id);
    panel.tabIndex = 0;
  });
  const refresh = root.querySelector('[data-file-refresh]');
  const refreshBase = refresh && refresh.getAttribute('href').split('#')[0];
  function activate(name, {focus = false, updateUrl = false} = {}) {
    if (!panels.has(name)) name = 'overview';
    const active = tabs.find(a => a.dataset.fileTab === name);
    tabs.forEach(a => {
      const selected = a === active;
      a.classList.toggle('active', selected);
      a.setAttribute('aria-selected', String(selected));
      a.tabIndex = selected ? 0 : -1;
    });
    panels.forEach((p, key) => { p.hidden = key !== name; });
    if (refresh) refresh.href = refreshBase + '#file-' + name;
    if (updateUrl) history.replaceState(history.state, '', '#file-' + name);
    if (focus) active.focus();
  }
  function selectedFromHash() {
    return /^#file-(overview|tags|artwork|audio|evidence)$/.exec(location.hash)?.[1] || 'overview';
  }
  activate(selectedFromHash());
  window.addEventListener('hashchange', () => activate(selectedFromHash()));

  root.addEventListener('click', event => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const a = event.target.closest('[data-file-tab], [data-file-jump]');
    if (!a) return;
    event.preventDefault();
    if (a.dataset.fileShow) showFields(a.dataset.fileShow);
    activate(a.dataset.fileTab || a.dataset.fileJump, {focus: true, updateUrl: true});
  });
  nav.addEventListener('keydown', event => {
    const index = tabs.indexOf(event.target);
    if (index < 0) return;
    const next = event.key === 'ArrowRight' ? (index + 1) % tabs.length :
      event.key === 'ArrowLeft' ? (index + tabs.length - 1) % tabs.length :
      event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : -1;
    if (next >= 0) {
      event.preventDefault();
      activate(tabs[next].dataset.fileTab, {focus: true, updateUrl: true});
    }
  });
})();
