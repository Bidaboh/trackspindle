(() => {
  const root = document.querySelector('[data-job-detail]');
  if (!root) return;
  let tabs, panels, nav;
  const message=root.querySelector('[data-evidence-message]');
  const {reading,protectedView,stamp}=window.TrackRefresh;
  let request;
  const target = tab => tab.hash.slice(1);
  function activate(id, updateHash=false) {
    if (!panels.some(panel=>panel.id===id)) return false;
    tabs.forEach(tab=>{
      const current=target(tab)===id;
      tab.setAttribute('aria-selected',String(current));
      tab.tabIndex=current?0:-1;
      tab.classList.toggle('active',current);
    });
    panels.forEach(panel=>panel.hidden=panel.id!==id);
    if (updateHash && location.hash!=='#'+id) history.replaceState(history.state,'','#'+id);
    return true;
  }
  function setup(active) {
    tabs=[...root.querySelectorAll('[data-job-tabs] a')];
    panels=[...root.querySelectorAll('[data-job-tab]')];
    nav=root.querySelector('[data-job-tabs]');
    nav.setAttribute('role','tablist');
    root.querySelector('[data-snapshot-time]').textContent='Evidence loaded '+stamp();
    tabs.forEach((tab,index)=>{
      const id=target(tab), panel=panels.find(item=>item.id===id);
      if (!panel) return;
      tab.id='tab-'+id;
      tab.setAttribute('role','tab');
      tab.setAttribute('aria-controls',id);
      panel.setAttribute('role','tabpanel');
      panel.setAttribute('aria-labelledby',tab.id);
      tab.addEventListener('keydown',event=>{
        let next;
        if (event.key==='ArrowRight') next=(index+1)%tabs.length;
        else if (event.key==='ArrowLeft') next=(index+tabs.length-1)%tabs.length;
        else if (event.key==='Home') next=0;
        else if (event.key==='End') next=tabs.length-1;
        else if (event.key===' ' || event.key==='Enter') next=index;
        else return;
        event.preventDefault();
        activate(target(tabs[next]),true);tabs[next].focus();
      });
    });
    if (!activate(active) && !activate(root.dataset.defaultTab,true)) activate(target(tabs[0]),true);
    root.querySelectorAll('[data-job-attempt-toggle]').forEach(button=>{
      const detail=document.getElementById(button.getAttribute('aria-controls'));
      if (detail) {
        detail.hidden=true;
        button.hidden=false;
        button.dataset.atSubject='attempt '+button.closest('tr').querySelector('th').textContent;
        TrackTables.disclosure(button,false,button.dataset.atSubject);
      }
    });
  }
  setup(location.hash.slice(1) || root.dataset.defaultTab);
  async function refreshEvidence(trigger) {
    if (request || protectedView() || document.hidden) return;
    const controller=request=new AbortController();
    const summary=root.querySelector('.job-detail-summary'), inspector=root.querySelector('.job-detail-inspector');
    const current=()=>request===controller && !window.TrackSession.ended && root.isConnected &&
      root.contains(summary) && root.contains(inspector) && trigger.isConnected;
    const timer=setTimeout(()=>controller.abort(),20000);
    root.dataset.evidenceLoading='';
    document.dispatchEvent(new Event('trackspindle:evidence-start'));
    message.textContent='Loading evidence and history…';
    try {
      const response=await window.TrackSession.read(trigger.href,{headers:{'X-TrackSpindle-Evidence':'1'},signal:controller.signal,credentials:'same-origin',cache:'no-store',redirect:'error'});
      if (!response.ok || !response.headers.get('content-type')?.includes('text/html')) throw Error();
      const fresh=new DOMParser().parseFromString(await response.text(),'text/html').querySelector('[data-job-detail]');
      if (!current()) return;
      const next=fresh?.querySelector('.job-detail-summary'), body=fresh?.querySelector('.job-detail-inspector');
      if (!fresh || fresh.dataset.jobId!==root.dataset.jobId || !next?.querySelector('[data-snapshot-time]') ||
          !body?.querySelector('[data-job-tabs] a') || !body.querySelector('[data-job-tab]')) throw Error();
      if (controller.signal.aborted || document.hidden || protectedView() || reading(inspector) ||
          (reading(summary) && (document.activeElement!==trigger || !window.getSelection().isCollapsed))) {
        message.textContent='Evidence unchanged. Finish interacting and refresh again.';
        return;
      }
      const active=target(tabs.find(tab=>tab.getAttribute('aria-selected')==='true') || tabs[0]);
      const expanded=[...inspector.querySelectorAll('[data-job-attempt-toggle][aria-expanded=true]')]
        .map(button=>button.getAttribute('aria-controls'));
      const open=new Set([...inspector.querySelectorAll('details[open]')].map(d=>
        [d.closest('[data-job-tab]')?.id,d.querySelector('summary')?.textContent].join('|')));
      for (const detail of body.querySelectorAll('details')) {
        if (open.has([detail.closest('[data-job-tab]')?.id,detail.querySelector('summary')?.textContent].join('|'))) detail.open=true;
      }
      if (summary.contains(document.activeElement)) {message.tabIndex=-1;message.focus({preventScroll:true});}
      summary.replaceWith(next);
      inspector.replaceWith(body);
      root.dataset.jobSnapshot=fresh.dataset.jobSnapshot;
      root.dataset.defaultTab=fresh.dataset.defaultTab;
      setup(active);
      for (const button of body.querySelectorAll('[data-job-attempt-toggle]')) {
        if (expanded.includes(button.getAttribute('aria-controls'))) {
          TrackTables.disclosure(button,true,button.dataset.atSubject);
          document.getElementById(button.getAttribute('aria-controls')).hidden=false;
        }
      }
      message.textContent='Evidence and history refreshed.';
      document.dispatchEvent(new Event('htmx:afterSwap'));
    } catch (_) {
      if (current()) message.textContent='Could not refresh evidence. Check your connection and sign-in before trying again.';
    } finally {
      clearTimeout(timer);
      request=null;
      delete root.dataset.evidenceLoading;
      document.dispatchEvent(new Event('trackspindle:evidence-end'));
    }
  }
  document.addEventListener('visibilitychange',()=>{if(document.hidden) request?.abort();});
  window.addEventListener('pagehide',()=>request?.abort());
  window.addEventListener('hashchange',()=>activate(location.hash.slice(1)));
  root.addEventListener('click',event=>{
    const tab=event.target.closest('[data-job-tabs] a,[data-job-tab-link]');
    if (tab && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && event.button===0) {
      const id=target(tab);
      if (activate(id,true)) {
        event.preventDefault();
        if (tab.hasAttribute('data-job-tab-link')) {
          tabs.find(item=>target(item)===id)?.focus();
          nav.scrollIntoView({block:'nearest'});
        }
      }
      return;
    }
    const refresh=event.target.closest('[data-job-refresh]');
    if (refresh && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && event.button===0) {
      event.preventDefault();refreshEvidence(refresh);return;
    }
    const row=event.target.closest('[data-job-attempt-row]');
    if (!row) return;
    const button=row.querySelector('[data-job-attempt-toggle]');
    if (!button || (!event.target.closest('[data-job-attempt-toggle]') &&
        !TrackTables.rowClick(event))) return;
    const detail=document.getElementById(button.getAttribute('aria-controls'));
    if (!detail) return;
    detail.hidden=!detail.hidden;
    TrackTables.disclosure(button,!detail.hidden,button.dataset.atSubject);
  });
  function checkSnapshot() {
    const version=root.querySelector('[data-job-detail-version]')?.dataset.jobDetailVersion;
    const stale=root.querySelector('[data-job-stale]');
    const snapshot=root.dataset.jobSnapshot;
    if (version && stale && version!==snapshot && Date.parse(version)>=Date.parse(snapshot))
      stale.hidden=false;
  }
  document.addEventListener('htmx:afterSwap',checkSnapshot);
  checkSnapshot();
})();
