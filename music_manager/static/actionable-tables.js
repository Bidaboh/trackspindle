// Presentation only. Pages own eligibility, operation scope and confirmation.
(() => {
  'use strict';
  const controls='a,button,label,input,select,textarea,summary,audio,video,[contenteditable],[role=button],[data-at-ignore]';
  function rowClick(event) {
    const details=event.target.closest('details');
    if (details && event.target.closest('tr')?.contains(details)) return false;
    return !event.defaultPrevented && event.button===0 && !event.ctrlKey && !event.metaKey &&
      !event.altKey && !event.shiftKey && !event.target.closest(controls) &&
      !window.getSelection()?.toString();
  }
  function disclosure(button,open,subject='') {
    const label=open?'Close':'Details';
    button.setAttribute('aria-expanded',String(open));
    const text=label+(open?' ▴':' ▾');
    if (button.textContent!==text) button.textContent=text;
    if (subject) button.setAttribute('aria-label',label+' for '+subject.trim());
  }

  // Scope is supplied by the page, never inferred from an arbitrary checkbox.
  function selection({root,actions,end,count,navigate=null}) {
    const jump=document.createElement('button');
    jump.type='button';
    jump.className='dashboard-button dashboard-button-small at-jump';
    jump.hidden=true;
    end.after(jump);
    actions.dataset.atActions='';
    jump.addEventListener('click',()=>{
      const access=window.TrackAccess;
      if (access) access.focus(actions);
      else {actions.tabIndex=-1;actions.focus();}
    });
    function update() {
      const n=count();
      jump.hidden=!n || actions.hidden;
      const text='Jump to selected actions · '+n.toLocaleString();
      if (jump.textContent!==text) jump.textContent=text;
      window.TrackAccess?.refresh();
    }
    function allow() {
      const n=count();
      const dirty=root.querySelector('[data-at-dirty]');
      if (!n && !dirty) return true;
      const losses=[];
      if (n) losses.push('the selection ('+n.toLocaleString()+' selected)');
      if (dirty) losses.push('unsaved priority changes');
      return window.confirm('Changing this view clears '+losses.join(' and ')+'. Continue?');
    }
    // A page with independent drafts can also guard the shell and actions.
    // Keep ordinary bounded selection scoped to its own links and GET forms.
    const area=navigate ? document : root;
    area.addEventListener('click',event=>{
      const link=event.target.closest('a[href]');
      if (!link || event.defaultPrevented || event.button!==0 || event.ctrlKey || event.metaKey ||
          event.shiftKey || event.altKey || link.matches('[download],[data-play],[data-dismiss-confirm]') ||
          (link.target && link.target!=='_self') || link.origin!==location.origin ||
          (link.pathname===location.pathname && link.search===location.search && link.hash)) return;
      if (navigate) navigate(event,null);
      else if (!allow()) event.preventDefault();
    },true);
    area.addEventListener('submit',event=>{
      const form=event.target;
      if (event.defaultPrevented || (form.target && form.target!=='_self') || form.method==='dialog') return;
      if (navigate) navigate(event,form);
      else if (form.method==='get' && !allow()) event.preventDefault();
    },true);
    return update;
  }
  // Page-only choices. A master click fills remaining slots in rendered order,
  // including collapsed groups, without replacing individually checked records.
  function bounded({root,form,master,items,actions,clear,counter,blocked=()=>false}) {
    const limit=Number(form.dataset.limit);
    if (!Number.isSafeInteger(limit) || limit<1 || !items.length) return;
    const chosen=()=>items.filter(item=>item.checked);
    const update=selection({root,actions,end:form,count:()=>chosen().length});
    const groups=[...form.querySelectorAll('.ri-group')];
    function sync() {
      const n=chosen().length, locked=blocked();
      let collapsed=0;
      for (const group of groups) {
        const amount=group.querySelectorAll('[name=review]:checked').length;
        if (!group.open) collapsed+=amount;
        group.querySelector('[data-selected]').textContent=amount?' · '+amount+' selected':'';
      }
      for (const item of items) item.disabled=locked || (!item.checked && n>=limit);
      master.disabled=locked;
      master.checked=n>0 && n===Math.min(limit,items.length);
      master.indeterminate=n>0 && !master.checked;
      const summary=n+' selected on this page · '+items.length+(locked?' listed candidates':' eligible')+
        (collapsed?' · '+collapsed+' in collapsed folders':'')+
        (n>=limit?' · Limit reached. Clear a choice to select another.':'')+
        (locked?' · Conditions changed. Refresh before continuing.':'');
      if (counter.textContent!==summary) counter.textContent=summary;
      actions.hidden=!n;
      for (const button of actions.querySelectorAll('button[type=submit],button:not([type])'))
        button.hidden=locked || n>limit;
      update();
    }
    master.closest('label').hidden=false;
    clear.hidden=false;
    clear.addEventListener('click',()=>{
      for (const item of items) item.checked=false;
      sync();
      if (master.disabled) window.TrackAccess?.focus(counter);
      else master.focus();
    });
    master.addEventListener('change',()=>{
      let remaining=limit-chosen().length;
      for (const item of items) {
        if (!master.checked) item.checked=false;
        else if (!item.checked && remaining>0) {item.checked=true;remaining--;}
      }
    });
    form.addEventListener('change',sync);
    for (const group of groups) group.addEventListener('toggle',sync);
    form.addEventListener('submit',event=>{
      const n=chosen().length;
      if (blocked() || !n || n>limit) event.preventDefault();
    });
    window.addEventListener('pageshow',sync);
    sync();
    return sync;
  }
  // Only explicitly marked rows with a single informative disclosure.
  // A nested form, link, summary or text selection keeps its native gesture.
  document.addEventListener('click',event=>{
    const row=event.target.closest('tr[data-at-native]');
    if (!row || !rowClick(event)) return;
    const details=row.querySelector('details[data-at-detail]');
    if (details) details.open=!details.open;
  });
  window.TrackTables={rowClick,disclosure,selection,bounded};
})();
