(() => {
  const root = document.querySelector('[data-live]'), status = document.querySelector('[data-live-status]');
  if (!root || !status) return;
  const {mount,reading,anchor}=window.TrackRefresh;
  status.hidden=true;
  status.removeAttribute('role');
  const rows=root.querySelector('[data-live-rows]') || root;
  const groupedQueue=root.hasAttribute('data-live-queue-groups');
  const jobStatus=groupedQueue || root.hasAttribute('data-live-job-details');
  const fixedLayout=root.hasAttribute('data-live-fixed');
  const interval=(root.hasAttribute('data-live-job-details') || root.dataset.live==='worker-manager' ||
    root.hasAttribute('data-metadata-tab') || root.dataset.live==='metadata-history') ? 5000 : fixedLayout ? 15000 : 2500;
  let revisions={}, compact='', waiting=false, scrolling=false, settleTimer;
  const table = () => groupedQueue ? rows : root.querySelector('.metadata-table');
  const identities = () => root.querySelectorAll(groupedQueue ? 'tbody[data-live-key]' :
    '.metadata-table tr[data-metadata-row],.metadata-table tr[data-way-row]');
  const identity = n=>n.dataset.liveKey || n.dataset.metadataRow || n.dataset.wayRow;
  // Closed disclosure buttons and unchecked boxes can retain focus after a
  // click. Keep the same control focused by job id when its row changes.
  function passiveControl() {
    const el=document.activeElement;
    return groupedQueue && rows.contains(el) && window.getSelection()?.isCollapsed &&
      el.matches('[data-queue-expand][aria-expanded="false"],[data-queue-choice]:not(:checked),[data-queue-row] .queue-source a') ? el : null;
  }
  function block() {
    if (document.querySelector('[data-evidence-loading]')) return 'Refreshing evidence…';
    if (root.hasAttribute('data-live-paused') || root.querySelector('[data-queue-choice]:checked'))
      return 'Checks on hold during selection';
    if (groupedQueue && root.querySelector('[data-at-dirty]')) return 'Rows on hold · unsaved priority';
    if (groupedQueue && root.querySelector('[data-queue-expand][aria-expanded=true]'))
      return 'Updates on hold while job details are open';
    if (scrolling) return 'Updates on hold while scrolling';
    if (groupedQueue && reading(rows) && !passiveControl() && !(rows.querySelector('[data-queue-check-all]:focus') && window.getSelection().isCollapsed)) return 'Updates on hold while using the table';
    if (!fixedLayout && !groupedQueue && reading(root)) return 'Updates on hold during interaction';
    return '';
  }
  function inspecting() {
    const list=table();
    if (groupedQueue) return false;
    return list && (list.getBoundingClientRect().top < 0 ||
      list.closest('.table-responsive')?.scrollLeft ||
      root.querySelector('[data-queue-expand][aria-expanded=true],[data-metadata-toggle][aria-expanded=true],.queue-pager details[open]'));
  }
  function carryPriority(previous,replacement) {
    const draft=previous.querySelector('select[data-live-draft]');
    if (!draft || draft.value===draft.dataset.originalPriority) return;
    const next=replacement.querySelector('select[data-live-draft]');
    if (!next || next.dataset.liveDraft!==draft.dataset.liveDraft) {
      const note=document.createElement('p');
      note.className='detail-help';
      note.setAttribute('role','status');
      note.textContent='Priority editing is no longer available. Your proposed priority ('+draft.value+') was not saved.';
      replacement.append(note);
      return;
    }
    // Keep a local proposal only. The new form always supplies the current
    // action signature. Never carry approval to a different job revision.
    next.value=draft.value;
    if (next.value===next.dataset.originalPriority) return;
    const old=draft.form.querySelector('[data-priority-review]');
    const review=next.form.querySelector('[data-priority-review]');
    const changed=draft.dataset.originalPriority!==next.dataset.originalPriority ||
      draft.form.elements.revision.value!==next.form.elements.revision.value;
    if (changed || !old.hidden) {
      review.hidden=false;
      const checkbox=review.querySelector('input');
      checkbox.disabled=false;
      checkbox.checked=!changed && old.querySelector('input').checked;
    }
  }
  root.addEventListener('change',event=>{
    const field=event.target;
    if (!field.matches('select[data-live-draft]')) return;
    const review=field.form.querySelector('[data-priority-review]');
    const checkbox=review.querySelector('input');
    checkbox.checked=false;
    if (field.value===field.dataset.originalPriority) {
      review.hidden=true;
      checkbox.disabled=true;
    }
  });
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
    const headers={'X-Trackloom-Live':'1'};
    const known=compact || JSON.stringify(revisions);
    // Limit this advisory field to 4 KiB. Printable ASCII is exactly one
    // byte per character. Omission requests every fragment in this view.
    if (known.length<=4096 && /^[\x20-\x7e]*$/.test(known)) headers['X-Trackloom-Revisions']=known;
    const response=await window.TrackSession.read(location.href,{signal,redirect:'error',headers,
      cache:'no-store',credentials:'same-origin'});
    if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) throw Error();
    const data=await response.json();
    return () => {
      const current=new Map([...root.querySelectorAll('[data-live-key]')].map(node=>[node.dataset.liveKey,node]));
      const wanted=new Set(data.order);
      if (wanted.size!==data.order.length || wanted.size!==Object.keys(data.revisions).length ||
          data.order.some(k=>!Object.hasOwn(data.revisions,k) || (!Object.hasOwn(data.changed,k) &&
            (!current.has(k) || revisions[k]!==data.revisions[k]))) ||
          (fixedLayout && (current.size!==wanted.size || [...current.keys()].some(k=>!wanted.has(k))))) {
        // An independently replaced or missing row must get fresh markup.
        revisions={};
        compact='';
        throw Error();
      }
      const replacements=new Map();
      for (const [key,html] of Object.entries(data.changed)) {
        if (!wanted.has(key)) throw Error();
        // Full responses use the same displayed-revision checks locally.
        // Never acknowledge a deferred fragment until it is displayed.
        if (current.has(key) && data.revisions[key]===revisions[key]) continue;
        const node=element(html,key);
        if (node?.dataset.liveKey!==key) throw Error();
        replacements.set(key,node);
      }
      const before=[...current.keys()];
      const structure=!fixedLayout && (before.length!==wanted.size || data.order.some((k,i)=>k!==before[i]));
      const listKeys=['metadata-history','metadata-evidence','pager'];
      const deferList=!force && inspecting() &&
        (groupedQueue ? structure || replacements.size : listKeys.some(k=>replacements.has(k)));
      const control=passiveControl();
      const focusKey=control?.closest('[data-live-key]')?.dataset.liveKey;
      const protectedKeys=new Set([...current].filter(([key,node])=>key!==focusKey && reading(node)).map(([k])=>k));
      // Keep counts and their sample labels together during focus or selection.
      const sampleKeys = root.dataset.live==='dashboard' ? ['overview','estimate','processing'] :
        [...current.keys()].filter(k=>k.startsWith('manager-') && !['manager-roster','manager-resources'].includes(k));
      const holdSample = data.navigation && (sampleKeys.some(k=>protectedKeys.has(k)) ||
        [...document.querySelectorAll('[data-nav-count],[data-worker-chrome]')].some(reading));
      const x=table()?.closest('.table-responsive')?.scrollLeft;
      const freezeQueue=groupedQueue && (deferList || protectedKeys.size>0);
      const restore=(structure || replacements.size) ? anchor(identities,identity) : ()=>{};
      const nextRevisions={...revisions};
      let changed=false, deferred=!!holdSample;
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
          carryPriority(previous,replacement);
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
      // A compact token describes the entire received snapshot. Never echo
      // one for a partial display or a protected row with only progress moved.
      compact=!deferred && typeof data.compact==='string' &&
        data.order.every(k=>revisions[k]===data.revisions[k]) ? data.compact : '';
      waiting=deferred;
      if (changed) {
        document.dispatchEvent(new Event('htmx:afterSwap'));
        const scrollBox=table()?.closest('.table-responsive');
        if (x && scrollBox) scrollBox.scrollLeft=x;
        if (focusKey && document.activeElement===document.body) {
          const row=current.get(focusKey);
          const target=row?.querySelector(control.matches('a') ? '.queue-source a' :
            control.matches('[data-queue-choice]') ? '[data-queue-choice]:enabled' : '[data-queue-expand]');
          (target || row?.querySelector('[data-queue-expand]'))?.focus({preventScroll:true});
        }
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
    'metadata-history':['metadata','control'],
    'metadata-detail':root.dataset.metadataTab==='jobs' ? ['metadata','control','jobs'] : ['metadata','control'],
  }[root.dataset.live] || ['metadata','control'];
  // Re-evaluate the currently displayed rows after starts, completions and
  // page changes. Idle queue pages need no per-worker telemetry reads.
  const interested=topic=>topics.includes(topic) || (jobStatus && topic==='worker_storage' &&
    !!root.querySelector('[data-worker-job].is-playing'));
  // A quiet stream still needs to age sampled counts, wait hints and
  // action gates. This reads visible fragments only, never the counts URL.
  const controls=mount({target:status,read,interval,topics:interested,adaptive:true,block,first:1000,catchupMs:30000});
  if (jobStatus) document.addEventListener('trackspindle:delay-expired',controls.requestChange);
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
  if (!groupedQueue && table()) document.addEventListener('scroll',()=>{
    scrolling=true;
    clearTimeout(settleTimer);
    settleTimer=setTimeout(settled,350);
  },{capture:true,passive:true});
  let releaseTimer;
  function interactionEnded() {
    if (!waiting) return;
    clearTimeout(releaseTimer);
    releaseTimer=setTimeout(()=>{
      if (waiting && !inspecting() && !block()) controls.requestChange();
    },100);
  }
  document.addEventListener('focusout',interactionEnded);
  document.addEventListener('selectionchange',interactionEnded);
  for (const event of ['pause','ended']) document.addEventListener(event,interactionEnded,true);
  root.addEventListener('click',event=>{
    if (groupedQueue && event.target.closest('[data-queue-row]')) {
      setTimeout(()=>{
        if (block()) controls.render();
        else controls.wake();
      },0);
      return;
    }
    if (event.target.closest('[data-metadata-toggle],summary')) setTimeout(()=>{
      if (waiting && !inspecting() && !block()) controls.wake();
    },0);
  });
})();
