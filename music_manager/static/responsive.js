/* Reuse Django's permission-filtered menu, counts and forms at every width. */
(() => {
  const root = document.documentElement;
  document.querySelector('[data-way-logout]')?.addEventListener('submit', () => {
    try { sessionStorage.removeItem('trackspindle.navigation.v1'); } catch {}
  });
  const narrow = matchMedia('(max-width:899px)');
  const menu = document.getElementById('rm-directory');
  const density = document.getElementById('rm-density');
  const key = 'trackspindle.mobile.density';
  const tabs = document.getElementById('rm-tabs');
  const dock = document.getElementById('player-dock');
  function reserve() {
    const bottom = tabs?.offsetHeight || 0;
    root.style.setProperty('--rm-tabs', bottom + 'px');
    root.style.setProperty('--rm-bottom', (bottom + (dock?.offsetHeight || 0)) + 'px');
  }
  if (menu && menu.showModal) {
    const nav = document.querySelector('.shell > .main-navigation');
    const actions = document.querySelector('header .actions');
    const options = document.getElementById('appearance-options');
    const collapse = document.createElement('button');
    collapse.type = 'button';
    collapse.className = 'rm-sidebar';
    const sidebarKey = 'trackspindle.tablet.sidebar';
    collapse.setAttribute('aria-controls', nav.id);
    function setSidebar(off) {
      // Only the existing medium-width non-Library CSS responds to this class.
      root.classList.toggle('rm-sidebar-off', off);
      collapse.setAttribute('aria-expanded', String(!off));
      collapse.textContent = off ? 'Show sidebar' : 'Hide sidebar';
    }
    let hidden = false;
    try { hidden = localStorage.getItem(sidebarKey) === 'hidden'; } catch {}
    setSidebar(hidden);
    collapse.onclick = () => {
      const off = !root.classList.contains('rm-sidebar-off');
      setSidebar(off);
      try { localStorage.setItem(sidebarKey, off ? 'hidden' : 'shown'); } catch {}
    };
    actions.prepend(collapse);
    const logout = actions.querySelector('form');
    const shell = nav.parentNode;
    try { if (localStorage.getItem(key) === 'compact') density.value = 'compact'; } catch {}
    root.dataset.mobileDensity = density.value;
    density.onchange = () => {
      root.dataset.mobileDensity = density.value;
      try { localStorage.setItem(key, density.value); } catch {}
    };
    root.classList.add('rm-ready');
    function adapt() {
      if (narrow.matches) {
        menu.querySelector('#rm-links').append(nav);
        menu.append(options, logout);
      } else {
        if (menu.open) menu.close();
        shell.prepend(nav);
        actions.append(options, logout);
      }
      reserve();
    }
    let opener;
    menu.addEventListener('close', () => {
      if (opener && !menu.open && window.TrackAccess) {
        TrackAccess.focus(opener) || TrackAccess.focus(nav.querySelector('[aria-current]')) || TrackAccess.heading();
      }
      opener = null;
    });
    document.querySelectorAll('.rm-menu').forEach(button => button.onclick = () => {
      opener = button;
      menu.showModal();
      menu.scrollTop = 0;
      const active = nav.querySelector('[aria-current]');
      if (active && active.getBoundingClientRect().bottom > menu.getBoundingClientRect().bottom)
        menu.scrollTop = Math.max(0, active.getBoundingClientRect().top -
          menu.getBoundingClientRect().top - menu.clientHeight / 2);
    });
    menu.addEventListener('click', e => { if (e.target.closest('a')) menu.close(); });
    narrow.addEventListener('change', adapt);
    adapt();
    if (window.ResizeObserver) {
      const observer = new ResizeObserver(reserve);
      observer.observe(tabs);
      observer.observe(dock);
    }
    window.addEventListener('resize', reserve);
    const viewport = window.visualViewport;
    if (viewport) {
      const keyboard = () => {
        const editing = document.activeElement?.matches('input:not([type=checkbox],[type=radio],[type=range]),textarea');
        root.classList.toggle('rm-typing', Boolean(narrow.matches && editing &&
          viewport.scale === 1 && innerHeight - viewport.height > 120));
      };
      viewport.addEventListener('resize', keyboard);
      document.addEventListener('focusin', keyboard);
      document.addEventListener('focusout', () => requestAnimationFrame(keyboard));
    }
  }
})();

/* Keep a single set of controls. Never duplicate a selectable row or editor. */
(() => {
  const small = matchMedia('(max-width:899px)');
  let serial = 0;
  const lists = 'table.queue-table,table.at-results,table.metadata-table,table.library-table,table.artist-table,table.edition-table,table.album-track-table,table.se-table,table.rd-fields,.rd-pair table,table.rl-table,table.mi-comparison,#system-page table.table';
  const filters = 'form.queue-filters,form.metadata-filters,form.library-filters,form.artist-filters,form.edition-filters,form.ri-filters,form.ga-search,form.db-filters,form.account-filters';
  function cards(table) {
    const head = table.tHead;
    if (!head || head.rows.length !== 1 || head.querySelector('[colspan],[rowspan]')) return;
    const columns = [...head.rows[0].cells];
    if (!columns.length) return;
    const names = columns.map(cell => cell.textContent.trim().replace(/\s+/g,' '));
    table.classList.add('rm-cards');
    for (const group of table.tBodies) {
      for (const row of group.rows) {
        if (row.dataset.rmLabeled || row.cells.length !== columns.length) continue;
        row.dataset.rmLabeled = 'true';
        [...row.cells].forEach((cell,i) => {
          if (names[i] && cell.colSpan === 1) cell.dataset.rmLabel = names[i];
        });
      }
    }
  }
  function fold(form) {
    if (form.dataset.rmFold) return;
    form.dataset.rmFold = 'true';
    if (!form.id) form.id = 'rm-filter-' + ++serial;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'dashboard-button rm-filter-toggle';
    button.setAttribute('aria-controls',form.id);
    const choices = [...form.querySelectorAll('input:not([type=hidden]),select')];
    function update() {
      const count = choices.filter(field => {
        if (['size','order','sort','direction'].includes(field.name)) return false;
        if (['checkbox','radio'].includes(field.type)) return field.checked;
        if (field.tagName === 'SELECT') return field.selectedIndex > 0;
        return Boolean(field.value.trim());
      }).length;
      button.textContent = (form.classList.contains('rm-open') ? 'Hide filters' : 'Filters') + (count ? ' ('+count+')' : '');
      button.setAttribute('aria-expanded',String(form.classList.contains('rm-open')));
    }
    button.onclick = () => { form.classList.toggle('rm-open'); update(); };
    form.addEventListener('keydown', event => {
      if (event.key !== 'Escape' || event.defaultPrevented || event.isComposing ||
          !small.matches || event.target.closest('select,textarea,input,[contenteditable],dialog')) return;
      if (form.classList.contains('rm-open')) {
        event.preventDefault();
        form.classList.remove('rm-open');
        update();
        button.focus();
      }
    });
    form.addEventListener('input',update);
    form.addEventListener('invalid',() => { form.classList.add('rm-open'); update(); },true);
    form.before(button);
    form.addEventListener('focusin',() => { form.classList.add('rm-open'); update(); });
    if (form.querySelector(':invalid') || form.contains(document.activeElement) || form.querySelector('[role=alert],.errorlist')) form.classList.add('rm-open');
    update();
  }
  function refresh() {
    if (!small.matches) return;
    document.querySelectorAll(lists).forEach(cards);
    document.querySelectorAll(filters).forEach(fold);
  }
  small.addEventListener('change',refresh);
  document.addEventListener('htmx:afterSwap',refresh);
  document.addEventListener('trackspindle:system-refresh',refresh);
  refresh();
})();
