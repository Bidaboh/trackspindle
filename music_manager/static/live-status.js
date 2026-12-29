(() => {
  const root = document.querySelector('[data-live]'), status = document.querySelector('[data-live-status]');
  if (!root || !status) return;
  const {mount,reading,anchor}=window.TrackRefresh;
  status.hidden=true;
  status.removeAttribute('role');
  const rows=root.querySelector('[data-live-rows]') || root;
  const groupedQueue=root.hasAttribute('data-live-queue-groups');
  const fixedLayout=root.hasAttribute('data-live-fixed');
  const interval=(root.hasAttribute('data-live-job-details') || root.dataset.live==='worker-manager') ? 5000 : fixedLayout ? 15000 : 2500;
  let revisions={}, waiting=false, scrolling=false, settleTimer;
  const table = () => groupedQueue ? rows : root.querySelector('.metadata-table');
  const identities = () => root.querySelectorAll(groupedQueue ? 'tbody[data-live-key]' :
    '.metadata-table tr[data-metadata-row],.metadata-table tr[data-way-row]');
  const identity = n=>n.dataset.liveKey || n.dataset.metadataRow || n.dataset.wayRow;
  function block() {
    if (document.querySelector('[data-evidence-loading]')) return 'Refreshing evidence…';
    if (root.hasAttribute('data-live-paused') || root.querySelector('[data-queue-choice]:checked'))
      return 'Checks on hold during selection';
    if (groupedQueue && root.querySelector('[data-at-dirty]')) return 'Rows on hold · unsaved priority';
    if (scrolling) return 'Updates on hold while scrolling';
    if (groupedQueue && reading(rows) && !(rows.querySelector('[data-queue-check-all]:focus') && window.getSelection().isCollapsed)) return 'Updates on hold while using the table';
    if (!fixedLayout && !groupedQueue && reading(root)) return 'Updates on hold during interaction';
    return '';
  }
  function inspecting() {
    const list=table();
    return list && (list.getBoundingClientRect().top < 0 ||
      list.closest('.table-responsive')?.scrollLeft ||
      root.querySelector('[data-queue-expand][aria-expanded=true],[data-metadata-toggle][aria-expanded=true],.queue-pager details[open]'));
  }
  function element(html, key) {
    if (key.startsWith('job-') || key === 'empty') {
      const table = document.createElement('table');
      table.innerHTML = groupedQueue ? html : '<tbody>'+html+'</tbody>';
      return groupedQueue ? table.tBodies[0] : table.tBodies[0].firstElementChild;
    }
    const template = document.createElement('template');template.innerHTML = html.trim();
    return template.content.firstElementChild;
  }
  function carryProgress(previous,replacement,reuse) {
    const existing=new Map([...previous.querySelectorAll('[data-worker-job]')].map(n=>[n.dataset.workerJob,n]));
    for (const updated of replacement.querySelectorAll('[data-worker-job]')) {
      const old=existing.get(updated.dataset.workerJob);
      if (!old || old.className!==updated.className) continue;
      const progress=updated.querySelector('progress'), original=old.querySelector('progress');
      if (!original || !progress) continue;
      original.value=progress.value;
      original.textContent=progress.textContent;
      const fill=old.querySelector('.worker-fill');
      if (fill) fill.style.width=progress.value+'%';
      old.querySelector('.worker-percent').textContent=updated.querySelector('.worker-percent').textContent;
      if (reuse) updated.replaceWith(old);
    }
  }
  async function read(signal,force) {
    const response=await fetch(location.href,{signal,redirect:'error',headers:{
      'X-Trackloom-Live':'1','X-Trackloom-Revisions':JSON.stringify(revisions)
    },cache:'no-store',credentials:'same-origin'});
    if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) throw Error();
    const data=await response.json();
    return () => {
      const current=new Map([...root.querySelectorAll('[data-live-key]')].map(node=>[node.dataset.liveKey,node]));
      const wanted=new Set(data.order);
      if (wanted.size!==data.order.length || wanted.size!==Object.keys(data.revisions).length ||
          data.order.some(k=>!Object.hasOwn(data.revisions,k) || (!current.has(k) && !Object.hasOwn(data.changed,k))) ||
          (fixedLayout && (current.size!==wanted.size || [...current.keys()].some(k=>!wanted.has(k))))) throw Error();
      const replacements=new Map();
      for (const [key,html] of Object.entries(data.changed)) {
        const node=element(html,key);
        if (!wanted.has(key) || node?.dataset.liveKey!==key) throw Error();
        replacements.set(key,node);
      }
      const before=[...current.keys()];
      const structure=!fixedLayout && (before.length!==wanted.size || data.order.some((k,i)=>k!==before[i]));
      const listKeys=['metadata-history','metadata-evidence','pager'];
      const deferList=!force && inspecting() &&
        (groupedQueue ? structure || replacements.size : listKeys.some(k=>replacements.has(k)));
      const protectedKeys=new Set([...current].filter(([,node])=>reading(node)).map(([k])=>k));
      // Keep counts and their sample labels together during focus or selection.
      const sampleKeys = root.dataset.live==='dashboard' ? ['overview','estimate','processing'] :
        [...current.keys()].filter(k=>k.startsWith('manager-') && !['manager-roster','manager-resources'].includes(k));
      const holdSample = data.navigation && (sampleKeys.some(k=>protectedKeys.has(k)) ||
        [...document.querySelectorAll('[data-nav-count],[data-worker-chrome]')].some(reading));
      const x=table()?.closest('.table-responsive')?.scrollLeft;
      const freezeQueue=groupedQueue && (deferList || protectedKeys.size>0);
      const restore=(structure || replacements.size) ? anchor(identities,identity) : ()=>{};
      const nextRevisions={...revisions};
      let changed=false, deferred=false;
      for (const [key,node] of current) {
        if (wanted.has(key)) continue;
        if (freezeQueue) {deferred=true;continue;}
        node.remove();
        current.delete(key);
        delete nextRevisions[key];
        changed=true;
      }
      for (const [key,replacement] of replacements) {
        const previous=current.get(key);
        if (freezeQueue || protectedKeys.has(key) || (holdSample && sampleKeys.includes(key)) ||
            (listKeys.includes(key) && (deferList || listKeys.some(k=>protectedKeys.has(k))))) {
          // Only independently rendered progress for the same job and state
          // can advance in a held list. Do not acknowledge the row revision.
          if (freezeQueue && previous && !protectedKeys.has(key)) carryProgress(previous,replacement,false);
          deferred=true;
          continue;
        }
        nextRevisions[key]=data.revisions[key];
        changed=true;
        if (previous) {
          // Marked disclosures are local UI state, not live server state.
          // Match explicit stable keys within the fragment, so a different job
          // or attempt does not inherit an expanded task history.
          const disclosures = new Map([...previous.querySelectorAll('details[data-live-disclosure]')].map(node => [node.dataset.liveDisclosure, node.open]));
          for (const node of replacement.querySelectorAll('details[data-live-disclosure]')) {
            if (disclosures.has(node.dataset.liveDisclosure)) node.open = disclosures.get(node.dataset.liveDisclosure);
          }
          // Job Details priority drafts survive a refresh of other action hints.
          // An actual priority change or loss of eligibility gets a new key (or
          // no select), so a stale draft cannot shadow the new saved setting.
          const drafts = new Map([...previous.querySelectorAll('select[data-live-draft]')].map(node=>[node.dataset.liveDraft,node.value]));
          for (const node of replacement.querySelectorAll('select[data-live-draft]')) {
            const value=drafts.get(node.dataset.liveDraft);
            if (value!==undefined && [...node.options].some(option=>option.value===value)) node.value=value;
          }
          // Preserve independent animated worker elements while updating their stored checkpoint.
          carryProgress(previous,replacement,true);
          previous.replaceWith(replacement);
        }
        else if (fixedLayout) throw Error();
        else (key==='pager'?root:rows).append(replacement);
        current.set(key,replacement);
      }
      if (structure && freezeQueue) deferred=true;
      if (structure && !freezeQueue) {
        changed=true;
        let next=groupedQueue?rows.querySelector(':scope > tbody[data-live-key]'):rows.firstElementChild;
        for (const key of data.order.filter(key=>key!=='pager')) {
          const node=current.get(key);
          if (node!==next) rows.insertBefore(node,next);
          next=node.nextElementSibling;
        }
      }
      // Only acknowledge revisions actually displayed. A manual catch-up always
      // reads fresh state, never a queue of cached responses or old action forms.
      if (data.navigation && !holdSample) {
        document.dispatchEvent(new CustomEvent('trackspindle:navigation', {detail:data.navigation}));
      }
      revisions=nextRevisions;
      waiting=deferred;
      if (changed) {
        document.dispatchEvent(new Event('htmx:afterSwap'));
        const scrollBox=table()?.closest('.table-responsive');
        if (x && scrollBox) scrollBox.scrollLeft=x;
        restore();
      }
      return {changed,pending:deferred ? 'Changes available · finish interacting or show changes' : ''};
    };
  }
  const topics={
    dashboard:['control','workers','jobs','operations','worker_storage','library','permanent_inventory'],
    'worker-manager':['control','workers','operations','worker_storage'],
    queue:['jobs','reviews','control','retry'],
    'processing-detail':['jobs','reviews','control','metadata'],
  }[root.dataset.live] || ['metadata','control'];
  const controls=mount({target:status,read,interval,topics,adaptive:true,block,first:1000});
  document.addEventListener('trackspindle:evidence-start',()=>{controls.invalidate();controls.render();});
  document.addEventListener('trackspindle:evidence-end',controls.wake);
  if (groupedQueue) {
    // The check-all header is stable, so clearing selection may catch up
    // without replacing the newly focused control.
    root.addEventListener('focusout',event=>{
      if (rows.contains(event.target)) setTimeout(controls.render,0);
    });
  }
  let wasSelected=root.hasAttribute('data-live-paused');
  if (groupedQueue) new MutationObserver(()=>{
    const selected=root.hasAttribute('data-live-paused');
    if (selected===wasSelected) return;
    wasSelected=selected;
    if (selected) {controls.invalidate();controls.render();}
    else controls.wake();
  }).observe(root,{attributes:true,attributeFilter:['data-live-paused']});
  function settled() {
    scrolling=false;
    if (waiting && !inspecting() && !block()) controls.wake();
    else controls.render();
  }
  if (table()) document.addEventListener('scroll',()=>{
    scrolling=true;
    clearTimeout(settleTimer);
    settleTimer=setTimeout(settled,350);
  },{capture:true,passive:true});
  root.addEventListener('focusout',()=>setTimeout(()=>{if(waiting && !inspecting() && !block()) controls.wake();},0));
  root.addEventListener('click',event=>{
    if (event.target.closest('[data-queue-expand],[data-metadata-toggle],summary')) setTimeout(()=>{
      if (waiting && !inspecting() && !block()) controls.wake();
    },0);
  });
})();
