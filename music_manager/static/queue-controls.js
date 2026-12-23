(() => {
  const root = document.querySelector('[data-live-queue-groups]');
  if (!root) return;
  const form = document.getElementById('queue-bulk-form');
  const header = root.querySelector('[data-queue-check-all]');
  const openJobs = new Set();
  let pendingCount=null;
  let scope = null, countResult = null, countRequest = 0;
  const choices = () => [...root.querySelectorAll('[data-queue-choice]:not(:disabled)')];
  const selected = () => choices().filter(input => input.checked);

  const updateJump=form && TrackTables.selection({
    root:root.closest('.queue-center'),actions:form.querySelector('[data-queue-selection]'),
    end:root.querySelector('[data-live-rows]').parentElement,count:()=>scope?scope.count:selected().length
  });
  function resetScope() {
    pendingCount?.abort();
    pendingCount=null;
    scope = null;
    countResult = null;
    countRequest++;
    if (form) form.elements.scope_selection.value = '';
  }
  function updateSelection() {
    if (!form) return;
    const all = choices(), checked = selected(), total = scope ? scope.count : checked.length;
    header.checked = all.length > 0 && checked.length === all.length;
    header.disabled = !all.length;
    header.indeterminate = checked.length > 0 && checked.length !== all.length;
    root.toggleAttribute('data-live-paused', total > 0);
    form.querySelector('[data-queue-selection]').hidden = total === 0;
    const counter=form.querySelector('[data-queue-selected]');
    const summary=total.toLocaleString() +
      (scope?' selected across filtered results':' selected on this page');
    if (counter.textContent!==summary) counter.textContent=summary;
    updateJump();
    const offer = form.querySelector('[data-queue-all-offer]');
    const message = offer.querySelector('[data-queue-all-message]');
    const selectAll = offer.querySelector('[data-queue-select-all]');
    offer.hidden = total === 0 || !header.checked;
    if (scope) {
      message.textContent='Eligibility will be checked again. Changing a checkbox returns selection to this page.';
      selectAll.hidden = true;
    } else if (countResult) {
      message.textContent=countResult.count<checked.length ?
        'Matching eligibility changed. Clear selection and check the latest jobs before retrying.' :
        'All '+checked.length.toLocaleString()+' eligible jobs on this page selected.';
      selectAll.hidden = countResult.count <= checked.length;
      selectAll.textContent = 'Select all '+countResult.count.toLocaleString()+' eligible matching jobs';
    } else {
      message.textContent = 'Checking eligible matching results…';
      selectAll.hidden = true;
    }
  }
  async function checkCount() {
    if (!form || pendingCount || scope || !header.checked || countResult) return;
    const sequence = ++countRequest;
    const controller=pendingCount=new AbortController();
    const timeout=setTimeout(()=>controller.abort(),20000);
    const params = new URLSearchParams();
    for (const key of ['q','state','kind','sort','size']) params.set(key, form.elements[key].value);
    try {
      const response = await fetch(form.dataset.countUrl+'?'+params.toString(),
        {credentials:'same-origin', signal:controller.signal,redirect:'error',cache:'no-store', headers:{Accept:'application/json'}});
      if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) throw Error();
      const data = await response.json();
      if (sequence !== countRequest || !header.checked || scope) return;
      if (!Number.isSafeInteger(data.count) || data.count < 0 || !data.scope) throw Error();
      countResult = data;
      updateSelection();
    } catch (_) {
      if (sequence !== countRequest || !header.checked) return;
      form.querySelector('[data-queue-all-message]').textContent =
        'Matching total unavailable. Retry the selected page or clear the selection and try again.';
    } finally {
      clearTimeout(timeout);
      if (pendingCount===controller) pendingCount=null;
    }
  }
  function clearSelection() {
    resetScope();
    choices().forEach(input => input.checked = false);
    updateSelection();
    header.focus();
  }
  function expand(group, open) {
    const row = group.querySelector('[data-queue-row]'), extra = group.querySelector('[data-queue-extra]');
    if (!row || !extra) return;
    const button = row.querySelector('[data-queue-expand]'), id = row.dataset.job;
    if (!open && extra.querySelector('[data-at-dirty]')) {
      extra.querySelector('[data-at-dirty]').focus();
      return;
    }
    TrackTables.disclosure(button,open,button.dataset.atSubject);
    extra.hidden = !open;
    if (!open) {openJobs.delete(id);return;}
    openJobs.add(id);
    const panel = extra.querySelector('[data-queue-quick]');
    if (!panel || panel.dataset.loaded || panel.dataset.loading) return;
    panel.dataset.loading = '1';
    panel.setAttribute('aria-busy','true');
    panel.textContent = 'Loading available actions…';
    fetch(panel.dataset.url,{credentials:'same-origin',cache:'no-store'})
      .then(response=>{if (!response.ok || !response.headers.get('content-type')?.includes('text/html')) throw Error();return response.text();})
      .then(html=>{
        if (!panel.isConnected) return;
        const doc = new DOMParser().parseFromString(html,'text/html');
        const content = doc.querySelector('.queue-quick-panel');
        if (!content) throw Error();
        panel.replaceChildren(document.importNode(content,true));
        panel.querySelectorAll('[name=queue_return]').forEach(input=>input.value=location.search);
        const priority=panel.querySelector('[data-at-priority]');
        if (priority) priority.dataset.atInitial=priority.value;
        panel.dataset.loaded='1';
      })
      .catch(()=>{if(panel.isConnected)panel.textContent='Quick actions unavailable. Open Processing Details or close and reopen this row.';})
      .finally(()=>{delete panel.dataset.loading;panel.removeAttribute('aria-busy');});
  }
  function draft(input) {
    const dirty=input.value!==input.dataset.atInitial;
    input.toggleAttribute('data-at-dirty',dirty);
    input.form.querySelector('[data-at-discard]').hidden=!dirty;
    root.querySelector('[data-at-draft-message]').hidden=!root.querySelector('[data-at-dirty]');
  }
  root.addEventListener('reset',event=>{
    const field=event.target.querySelector('[data-at-priority]');
    if (field) setTimeout(()=>{draft(field);field.focus();},0);
  });
  root.addEventListener('change',event=>{
    const input=event.target;
    if (input.matches('[data-at-priority]')) draft(input);
    if (input.matches('[data-queue-check-all]')) {
      const checked = input.checked;
      resetScope();
      choices().forEach(choice => choice.checked = checked);
      updateSelection();checkCount();
    } else if (input.matches('[data-queue-choice]')) {
      resetScope();updateSelection();checkCount();
    }
  });
  root.addEventListener('click',event=>{
    if (event.target.closest('[data-queue-clear]')) {clearSelection();return;}
    if (event.target.closest('[data-queue-select-all]')) {
      if (countResult && header.checked) {
        scope = countResult;
        header.focus();
        form.elements.scope_selection.value = scope.scope;
        updateSelection();
      }
      return;
    }
    const row=event.target.closest('[data-queue-row]');
    if (!row) return;
    if (!event.target.closest('[data-queue-expand]') &&
        !TrackTables.rowClick(event)) return;
    expand(row.closest('tbody'), !openJobs.has(row.dataset.job));
  });
  // Live row swaps must not remove the user's expanded row state. Quick
  // actions are fetched only on expansion/changed expanded rows, not for
  // every job in the current page. Backend gates are authoritative.
  document.addEventListener('htmx:afterSwap',()=>{
    const visible = new Set();
    root.querySelectorAll('[data-queue-row]').forEach(row=>{
      visible.add(row.dataset.job);
      if (openJobs.has(row.dataset.job)) expand(row.closest('tbody'),true);
    });
    for (const id of openJobs) if (!visible.has(id)) openJobs.delete(id);
    updateSelection();
  });
  const filters=document.getElementById('queue-filters');
  const size=document.querySelector('[data-queue-page-size]');
  size?.addEventListener('change',()=>{
    const previous=form?.elements.size.value || size.querySelector('option[selected]')?.value;
    function submitted(event) {
      queueMicrotask(()=>{if(event.defaultPrevented && previous)size.value=previous;});
    }
    filters.addEventListener('submit',submitted,{once:true});
    filters.requestSubmit();
    filters.removeEventListener('submit',submitted);
  });
  form?.addEventListener('submit',e=>{if(!selected().length && !scope)e.preventDefault();});
  window.addEventListener('pageshow',event=>{
    if (!form) return;
    // A new document can restore native checkboxes after deferred scripts run.
    // Never infer a signed all-results scope from restored page checkboxes.
    if (!event.persisted || !header.checked || selected().length!==choices().length) {
      if (scope || form.elements.scope_selection.value) resetScope();
    }
    updateSelection();
    checkCount();
  });
  if (form) resetScope();
  updateSelection();
  checkCount();
})();
