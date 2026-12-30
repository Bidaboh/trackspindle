(() => {
  const byId = id => document.getElementById(id);
  const root = byId('system-page');
  if (!root) return;
  const tab = root.dataset.tab;
  function followAnchor() {
    const target = {'#provider-health':'providers', '#cover-installs':'recovery',
      '#recovery-cleanup':'cleanup', '#cleanup-batches':'cleanup'}[location.hash];
    if (target && target !== tab) {
      location.replace('?tab=' + target + location.hash);
    }
  }
  followAnchor();
  window.addEventListener('hashchange', followAnchor);

  root.addEventListener('click', event => {
    if (!TrackTables.rowClick(event)) return;
    const details = event.target.closest('tbody tr')?.querySelector('details');
    if (details) details.open = !details.open;
  });

  const form = byId('system-selection');
  const master = byId('system-master');
  let changed = false;
  const items=form?[...form.querySelectorAll('[name=item]')]:[];
  if (master && !items.length) {
    byId('system-review').hidden=true;
    byId('system-count').textContent='No eligible cleanup candidates on this page.';
  }
  const sync=master && items.length ? TrackTables.bounded({
    root,form,master,items,blocked:()=>changed,actions:byId('system-actions'),
    clear:byId('system-clear'),counter:byId('system-count')
  }):null;

  const search = byId('system-search');
  let lines = byId('system-log')?.textContent || '';
  function filterLog() {
    const q = search.value.trim().toLowerCase();
    byId('system-log').textContent = lines.split('\n').filter(line =>
      line.toLowerCase().includes(q)).join('\n') || 'No matching lines.';
  }
  search?.addEventListener('input', filterLog);

  const enabled = byId('system-live');
  const summary = byId('system-summary');
  const initial = tab === 'cleanup' ? 'block' : 'cancel';
  const original = summary.dataset[initial];
  const {mount,reading}=window.TrackRefresh;
  function idle(element,force) {
    return element && !reading(element) && (force || (!element.matches(':hover') &&
      !element.querySelector('details[open]') &&
      ![...element.querySelectorAll('.table-responsive')].some(box=>box.scrollLeft)));
  }
  async function read(signal,force) {
    const url=new URL(location.href);
    url.searchParams.set('tab',tab);
    const response=await window.TrackSession.read(url,{cache:'no-store',redirect:'error',headers:{'X-System-Live':'1'},signal});
    if (!response.ok) throw Error();
    const doc=new DOMParser().parseFromString(await response.text(),'text/html');
    const fresh=doc.getElementById('system-summary');
    if (!fresh || doc.getElementById('system-page')?.dataset.tab!==tab) throw Error();
    return () => {
      // Gate changes take priority over deferred diagnostic replacements.
      if (byId('system-changed') && fresh.dataset[initial] !== original) {
        changed = true;
        byId('system-changed').hidden = false;
        root.querySelectorAll('form[method="post"] button:not([type=button])').forEach(button => button.disabled = true);
        sync?.();
      }
      let deferred=false, updated=false;
      function replace(node,next) {
        if (!node || !next || node.innerHTML===next.innerHTML) return;
        if (!idle(node,force)) {deferred=true;return;}
        const opened=new Set([...node.querySelectorAll('details[open][data-batch]')].map(n=>n.dataset.batch));
        for (const row of next.querySelectorAll('details[data-batch]')) row.open=opened.has(row.dataset.batch);
        node.replaceChildren(...next.childNodes);
        updated=true;
      }
      replace(summary,fresh);
      if (search) {
        const sample=doc.getElementById('system-log').textContent;
        if (sample!==lines) {
          if (idle(byId('system-log'),force)) {lines=sample;filterLog();updated=true;}
          else deferred=true;
        }
      } else replace(byId('system-readout'),doc.getElementById('system-readout'));
      replace(byId('system-results'),doc.getElementById('system-results'));
      if (updated) document.dispatchEvent(new Event('trackspindle:system-refresh'));
      return {changed:updated,pending:deferred?'Changes available · finish inspecting diagnostics':''};
    };
  }
  const controls=mount({target:root.querySelector('[data-sf-connection]'),read,interval:20000,
    timeoutMs:15000,holdable:false,block:()=>enabled.checked?'':'Live summary off · enable to resume'});
  enabled.addEventListener('change',()=>{controls.invalidate();controls.wake();});
})();
