(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const root = byId('settings'), bar = byId('settings-search');
  const input = bar.querySelector('input'), source = bar.querySelector('select');
  const nav = root.querySelector('.settings-categories'), status = byId('settings-result');
  const category = byId('set-category'), sub = byId('set-part'), trail = byId('set-trail');
  const key = 'trackspindle.settings.';
  function read(name) {
    try { return localStorage.getItem(name); } catch { return null; }
  }
  function remember(name, value) {
    try { localStorage.setItem(key + name, value); } catch {}
  }
  const links = new Map([...nav.querySelectorAll('a')].map(a => [a.hash.slice(1), a]));
  const normalize = s => s.toLowerCase().replace(/[_-]/g, ' ');
  function anchor(id, label) {
    const link = document.createElement('a');
    link.href = '#' + id;
    link.textContent = label;
    return link;
  }
  const groups = [...root.querySelectorAll('.settings-section')].map(section => {
    const title = section.querySelector('h2').textContent;
    const parts = [...section.querySelectorAll('.set-part')].map(panel => {
      const label = panel.querySelector('summary').textContent;
      const context = [title, section.dataset.aliases, label, panel.dataset.aliases, panel.id].join(' ');
      // Only static labels and rendered summaries. Never read password values or index other outputs' copy menus.
      const rows = [...panel.querySelectorAll('[data-source]')].map(el => {
        let body = 'provider authorization';
        if (el.dataset.source !== 'Credentials') {
          const description = el.cloneNode(true);
          description.querySelectorAll('input,select[name=copy_from]').forEach(node => node.remove());
          body = description.textContent;
        }
        return {el, text:normalize([context, el.id, el.dataset.source, body, el.dataset.current].join(' '))};
      });
      return {panel, label, rows, text:normalize(context + ' ' + (rows.length ? '' : panel.textContent))};
    });
    const toggle = links.get(section.id).previousElementSibling;
    const children = byId('children-' + section.id);
    toggle.hidden = false;
    toggle.onclick = () => {
      children.hidden = !children.hidden;
      toggle.setAttribute('aria-expanded',String(!children.hidden));
    };
    const actions = section.querySelector('.set-expand');
    for (const button of actions.children) button.onclick = () => {
      for (const {panel} of parts) panel.open = button === actions.firstElementChild;
    };
    return {section, title, parts, actions, toggle, children};
  });
  for (const link of links.values()) link.append(document.createElement('small'));
  links.get('modified').hidden = false;
  function count(id, n) {
    links.get(id).lastElementChild.textContent = n == null ? '' : String(n);
  }

  // Forward changes to the same appearance controls used by the header.
  const mirrors = [];
  for (const id of ['appearance-select','layout-select']) {
    const original = byId(id);
    if (!original) continue;
    const select = original.cloneNode(true);
    select.removeAttribute('id');
    select.className = 'form-select';
    const label = document.createElement('label');
    label.append(original.getAttribute('aria-label'), select);
    byId('set-appearance').append(label);
    mirrors.push([original,select]);
    select.onchange = () => {
      original.value = select.value;
      original.dispatchEvent(new Event('change',{bubbles:true}));
    };
  }
  function browserValues() {
    for (const [original,select] of mirrors) select.value = original.value;
    for (const box of root.querySelectorAll('[data-source="Browser"][data-label]')) {
      const current = [], defaults = [];
      function add(label,value,base) {
        current.push(label + ' · ' + value);
        defaults.push(label + ' · ' + base);
      }
      if (box.id === 'worker-animation') {
        for (const [el] of mirrors) add(el.getAttribute('aria-label'), el.value,
          el.id === 'appearance-select' ? 'system' : 'standard');
        const motion = read('music-manager-worker-motion');
        add('Animation', motion === 'on' ? 'always on' : motion === 'off' ? 'off' : 'follow system', 'follow system');
      }
      for (const el of box.querySelectorAll('input[type=checkbox]')) {
        add(el.parentElement.textContent.trim(), el.checked ? 'on' : 'off', el.id === 'ak-review-keys' ? 'on' : 'off');
      }
      box.dataset.current = current.join(', ');
      box.dataset.default = defaults.join(', ');
      box.dataset.changed = box.dataset.current === box.dataset.default ? 'no' : 'yes';
    }
    const list = byId('modified-list');
    list.replaceChildren();
    const changed = [...root.querySelectorAll('[data-changed=yes]')];
    count('modified', changed.length);
    for (const origin of ['Saved override','Environment','Browser']) {
      const rows = changed.filter(el => el.dataset.source === origin);
      if (!rows.length) continue;
      const heading = document.createElement('h3');
      heading.textContent = origin + ' (' + rows.length + ')';
      list.append(heading);
      for (const el of rows) {
        const line = document.createElement('p');
        line.append(anchor(el.id, el.dataset.label), ' · Current value ', el.dataset.current || 'Empty',
                    ' · Default ', el.dataset.default || 'Empty');
        list.append(line);
      }
    }
    if (!changed.length) list.textContent = 'All compared values match their defaults.';
  }
  document.addEventListener('change', e => {
    if (e.target.closest('[data-source="Browser"],#appearance-options')) queueMicrotask(browserValues);
  });
  window.addEventListener('storage', event => {
    if (!event.key?.startsWith(key)) browserValues();
  });
  document.addEventListener('DOMContentLoaded', browserValues);
  byId('reset-preferences').onclick = () => {
    if (!confirm('Restore the listed browser preferences and reload? Unsaved edits will be discarded.')) return;
    try {
      for (const name of ['trackloom.appearance.v1','trackloom.layout.v1','music-manager-worker-motion',
        'trackspindle.access.reduce','trackspindle.access.focus','trackspindle.access.guidance',
        'trackspindle.access.rows',key+'selection',key+'scroll']) localStorage.removeItem(name);
      // Override the older theme fallback without deleting an unrelated storage key.
      localStorage.setItem('trackloom.appearance.v1','system');
      sessionStorage.removeItem('trackspindle.review.shortcuts');
      // A new GET also avoids resubmitting an exclusion preview or a failed edit.
      location.replace(location.pathname + (location.search ? '' : '?preferences=reset') + '#processing');
    } catch {
      status.textContent = 'Browser storage unavailable. Some preferences may remain. Reload to see current values.';
      status.focus();
    }
  };

  let selected = 'processing', selectedPart = '';
  function filter() {
    const terms = normalize(input.value).trim().split(/\s+/).filter(Boolean);
    const searching = Boolean(terms.length || source.value);
    const matches = text => terms.every(term => text.includes(term));
    const active = selectedPart || selected;
    let total = 0;
    byId('modified').hidden = searching || selected !== 'modified';
    for (const {section,parts,actions,toggle,children} of groups) {
      const show = searching || selected === 'settings' || selected === section.id;
      let n = 0;
      for (const {panel,rows,text} of parts) {
        let hits = 0;
        for (const row of rows) {
          row.el.hidden = Boolean(source.value && row.el.dataset.source !== source.value) || !matches(row.text);
          if (!row.el.hidden) hits++;
        }
        if (!rows.length && !source.value && matches(text)) hits++;
        panel.hidden = !show || !hits || (!searching && selectedPart && selectedPart !== panel.id);
        if (!panel.hidden) panel.open = searching || !!selectedPart || !panel.querySelector('.output-setting');
        count(panel.id, hits);
        n += hits;
      }
      total += n;
      section.hidden = !show || !n;
      count(section.id, n);
      actions.hidden = !searching && !!selectedPart;
      children.hidden = searching ? !n : selected !== section.id;
      toggle.setAttribute('aria-expanded', String(!children.hidden));
    }
    count('settings', total);
    for (const [id,link] of links) {
      if (!searching && id === active) link.setAttribute('aria-current','location');
      else link.removeAttribute('aria-current');
    }
    trail.hidden = searching;
    status.textContent = !searching ? '' : total ?
      total + ' matching settings and sections. Selecting a category clears filters.' :
      'No matches. Try fewer words or clear filters.';
  }
  function navigate(id, scroll) {
    input.value = source.value = '';
    let target = byId(id);
    if (!target || !root.contains(target) || (!target.closest('.settings-section') &&
        !['settings','modified'].includes(id))) target = byId('processing');
    selected = target.closest('.settings-section')?.id || target.id;
    selectedPart = target.closest('.set-part')?.id || '';
    const group = groups.find(g => g.section.id === selected);
    category.value = selected;
    sub.replaceChildren(new Option('All subcategories',''));
    sub.disabled = !group;
    trail.replaceChildren(anchor('settings','All settings'));
    if (group) {
      trail.append(' / ',anchor(selected,group.title));
      for (const {panel,label} of group.parts) {
        sub.add(new Option(label,panel.id));
        if (panel.id === selectedPart) trail.append(' / ',label);
      }
      sub.value = selectedPart;
    } else if (selected === 'modified') trail.append(' / Modified settings');
    remember('selection', selectedPart || selected);
    filter();
    if (root.dataset.target === target.id && root.querySelector('[role=alert]')) {
      const editor = target.querySelector('.setting-edit');
      if (editor) editor.open = true;
    }
    if (scroll && (target.matches('.set-part,.settings-section,#modified') && byId('settings-mobile').offsetHeight)) {
      byId('settings-mobile').scrollIntoView({block:'start'});
    } else if (scroll) {
      target.tabIndex = -1;
      target.focus({preventScroll:true});
      target.scrollIntoView({block:'start'});
    }
    const active = links.get(selectedPart || selected);
    if (active && nav.clientHeight) {
      const diff = active.getBoundingClientRect().top - nav.getBoundingClientRect().top;
      if (diff < 0 || diff + active.offsetHeight > nav.clientHeight) nav.scrollTop += diff - nav.clientHeight/3;
    }
  }
  function choose(id) {
    if (location.hash === '#' + id) navigate(id,true);
    else location.hash = id;
  }
  category.onchange = () => choose(category.value);
  sub.onchange = () => choose(sub.value || category.value);
  input.addEventListener('input',filter);
  source.addEventListener('change',filter);
  bar.querySelector('button').onclick = () => {
    input.value = source.value = '';
    filter();
    input.focus();
  };
  root.addEventListener('click',event => {
    const link = event.target.closest('a[href^="#"]');
    if (link && link.hash === location.hash) navigate(link.hash.slice(1),true);
  });
  window.addEventListener('hashchange',() => navigate(location.hash.slice(1) || 'processing',true));
  for (const form of root.querySelectorAll('[data-source="Credentials"] form[autocomplete=off]')) {
    form.addEventListener('submit', () => {
      form.querySelector('[role=status]').textContent = 'Checking provider authorization…';
    });
  }
  for (const row of root.querySelectorAll('.art-targets tbody tr')) {
    const mode = row.querySelector('select');
    const size = row.querySelector('input');
    const hint = row.querySelector('[data-priority]');
    function update() {
      hint.textContent = ['ignore','force_remove'].includes(mode.value) ? 'Targets ignored' :
        size.valueAsNumber > 0 ? 'Size takes priority' : 'Uses dimensions';
    }
    mode.addEventListener('change', update);
    size.addEventListener('input', update);
    update();
  }
  bar.hidden = byId('settings-mobile').hidden = false;
  root.classList.add('set-ready');
  status.tabIndex = -1;
  const initial = root.dataset.target || location.hash.slice(1);
  const error = root.querySelector('[role=alert]');
  const saved = read(key+'selection');
  const start = initial || (links.has(saved) ? saved : 'processing');
  if (!location.hash || root.dataset.target) history.replaceState(history.state,'','#'+start);
  if (!initial) nav.scrollTop = Number(read(key+'scroll')) || 0;
  navigate(start,Boolean(initial) && !error);
  nav.addEventListener('scroll',() => remember('scroll',nav.scrollTop),{passive:true});
  error?.focus();
})();
