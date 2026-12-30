// One short read at a time. A response may commit only to the view that requested it.
(() => {
  const zone = document.documentElement.dataset.refreshZone;
  function stamp() {
    const now = new Date();
    try {
      return now.toLocaleString(undefined, {month:'short',day:'numeric',hour:'numeric',minute:'2-digit',second:'2-digit',timeZone: zone || 'UTC', timeZoneName:'short'});
    } catch (_) { return now.toISOString(); }
  }
  function protectedView() {
    return document.querySelector('dialog[open], [data-confirm-pending]') ||
      document.activeElement?.closest('[data-ak-navigator]');
  }
  function reading(node) {
    if (!node) return false;
    const selection = window.getSelection();
    return node.contains(document.activeElement) ||
      (selection?.rangeCount && !selection.isCollapsed && selection.getRangeAt(0).intersectsNode(node)) ||
      [...node.querySelectorAll('audio,video')].some(media => !media.paused);
  }
  // Anchor by identity. If it disappears use the nearest surviving visible neighbour.
  function anchor(nodes, key) {
    if (!scrollY) return () => {};
    const offsets = new Map();
    for (const node of nodes()) {
      const rect = node.getBoundingClientRect();
      if (rect.bottom > 0 && rect.top < innerHeight) offsets.set(key(node),rect.top);
    }
    return () => {
      if (!offsets.size) return;
      const current = new Map([...nodes()].map(n => [key(n),n]));
      for (const [id,before] of offsets) {
        const node = current.get(id);
        if (!node) continue;
        const delta = node.getBoundingClientRect().top - before;
        if (Math.abs(delta)>1) window.scrollBy({top:delta,behavior:'instant'});
        return;
      }
    };
  }
  function mount({target, read, interval, topics=null, adaptive=false, holdable=true, block=()=>'', first=interval, timeoutMs=20000, catchupMs=0}) {
    const box = document.createElement('div');
    box.className = 'lr-strip';
    box.innerHTML = '<div><strong></strong><span class="visually-hidden" role="status" aria-atomic="true"></span><small aria-live="off"></small></div>';
    target.after(box);
    const state = box.querySelector('strong'), times = box.querySelector('small');
    const spoken=box.querySelector('[role=status]');
    let announced='', speechTimer;
    function announce(label) {
      clearTimeout(speechTimer);
      if (label===announced || manual || document.hidden) return;
      speechTimer=setTimeout(()=>{
        // SF owns connection transitions. Keep timestamps and brief gestures quiet.
        if (!failed && (announced || label!=='Live')) spoken.textContent=label;
        announced=label;
      },600);
    }
    function button(label, action) {
      const control = document.createElement('button');
      control.type = 'button';
      control.textContent = label;
      control.className = 'dashboard-button dashboard-button-small';
      control.addEventListener('click', action);
      box.append(control);
      return control;
    }
    const check = button('Check now', () => run(true));
    const hold = holdable && button('Hold view', () => {
      held = !held;
      dirty=false;
      streaming=false;
      box.toggleAttribute('data-counts-held', held);
      document.dispatchEvent(new Event('trackspindle:count-hold'));
      hold.textContent = held ? 'Resume view' : 'Hold view';
      invalidate();
      wake();
    });
    const apply = button('Show changes', () => run(true,true));
    let timer, active, generation=0, delay=interval, held=false, stopped=false;
    let failed=false, pending='', checked='', displayed=stamp(), manual=false, again=false;
    const reason = () => revoked ? 'Session changed · reload to continue' : held ? 'View held. Processing is unchanged.' :
      protectedView() ? 'Updates on hold during review' : block();
    function render() {
      const why = reason();
      const label = stopped ? 'Progress checks finished' : why || (failed ?
        'Updates unavailable · last information retained' : manual ? 'Checking for updates…' :
        pending || (checked ? 'Live' : 'Waiting for first check'));
      if (label !== state.textContent) state.textContent = label;
      announce(label);
      box.dataset.attention = String(!!(failed || pending || why));
      const text = (checked ? 'Last checked ' + checked : 'No successful check yet') +
        ' · ' + (pending ? 'Last full update ' : 'View updated ') + displayed;
      if (times.textContent !== text) times.textContent = text;
      if ((!pending || stopped) && document.activeElement === apply) check.focus({preventScroll:true});
      apply.hidden = !pending || stopped;
      for (const b of [check,apply]) b.setAttribute('aria-disabled',String(!!(active || why || stopped)));
      if (stopped) {
        if (box.contains(document.activeElement)) {state.tabIndex=-1;state.focus({preventScroll:true});}
        check.hidden = true;
        if (hold) hold.hidden=true;
      }
    }
    let streaming=false, dirty=false, nextRead=0, revoked=window.TrackSession.ended;
    function schedule(ms) {
      clearTimeout(timer);
      if (document.hidden || stopped || held || revoked) return;
      if (streaming && !dirty && !failed && ms>0) {
        // Keep one timer, replaceable by the next notification. A deferred
        // read must be reissued even when no further notifications arrive.
        if (pending) ms=Math.min(15000,Math.max(5000,interval));
        else if (catchupMs) ms=catchupMs;
        else return;
      }
      timer=setTimeout(run,ms);
    }
    // Server invalidations and local time gates share the same single-flight
    // read. A notification during a read reserves one follow-up, never a loop.
    function requestChange() {
      if (dirty || held || stopped || revoked || document.hidden) return;
      dirty=true;
      if (!active) schedule(Math.max(0,nextRead-performance.now()));
    }
    const interested=typeof topics==='function' ? topics : topic=>topics.includes(topic);
    document.addEventListener('trackspindle:push',event=>{
      const update=event.detail;
      if (update.topics.includes('session')) {
        revoked=true;
        dirty=again=false;
        invalidate();
        failed=true;
        render();
        return;
      }
      if (!topics || revoked) return;
      const first=!streaming;
      streaming=update.connected;
      if (!streaming) {
        if (!active) schedule(interval);
        return;
      }
      if (!first && !update.topics.includes('resync') && !update.topics.some(interested)) return;
      requestChange();
    });
    function invalidate() {
      generation++;
      clearTimeout(timer);
      active?.abort();
    }
    function wake() {
      render();
      if (active) again=active.signal.aborted;
      else schedule(0);
    }
    async function run(user=false, force=false) {
      if (active || stopped || document.hidden || revoked) return;
      if (reason()) {dirty=true;render();schedule(Math.min(2500,interval));return;}
      again=false;
      dirty=false;
      nextRead=performance.now()+Math.min(interval,2500);
      clearTimeout(timer);
      const epoch=generation, url=location.pathname+location.search;
      const controller = active = new AbortController();
      const timeout=setTimeout(()=>controller.abort(),timeoutMs);
      manual=user;
      render();
      try {
        const commit = await read(controller.signal, force, user);
        if (epoch!==generation || document.hidden || location.pathname+location.search!==url) return;
        if (controller.signal.aborted) throw Error();
        if (reason()) {dirty=true;delay=Math.min(2500,interval);return;}
        const result=commit();
        checked=stamp();
        pending=result.pending || '';
        if (!pending && result.changed) displayed=checked;
        stopped=!!result.done;
        failed=false;
        window.TrackNotices?.connection(true);
        delay=adaptive && !result.changed ? Math.min(30000,delay*1.5) : interval;
      } catch (_) {
        if (epoch!==generation || document.hidden) return;
        failed=true;
        window.TrackNotices?.connection(false);
        if (adaptive) delay=Math.min(60000,delay*2);
      } finally {
        clearTimeout(timeout);
        active=null;
        manual=false;
        render();
        schedule(again ? 0 : dirty && !failed ? Math.max(0,nextRead-performance.now()) : delay);
        again=false;
      }
    }
    document.addEventListener('visibilitychange',()=>{
      streaming=dirty=false;
      if (document.hidden) invalidate(); else wake();
    });
    window.addEventListener('pagehide',()=>{streaming=dirty=false;invalidate();});
    window.addEventListener('pageshow',event=>{if(event.persisted) wake();});
    document.addEventListener('close',()=>{if(!protectedView() && !active) wake();},true);
    window.addEventListener('online',()=>{delay=interval;wake();});
    render();
    schedule(first);
    return {wake,render,invalidate,requestChange,box};
  }
  window.TrackRefresh={mount,stamp,protectedView,reading,anchor};
})();

// Retry progress has an independent lifetime. Results and filters stay at page load.
(() => {
  let panel=document.querySelector('#retry-progress[data-retry-active]');
  if (!panel) return;
  const {mount,reading}=window.TrackRefresh;
  async function read(signal) {
    const response=await window.TrackSession.read(location.href,{signal,cache:'no-store',redirect:'error',credentials:'same-origin'});
    if (!response.ok || !response.headers.get('content-type')?.includes('text/html')) throw Error();
    const next=new DOMParser().parseFromString(await response.text(),'text/html').getElementById('retry-progress');
    if (!next || next.dataset.requestId!==panel.dataset.requestId) throw Error();
    return () => {
      const done=!next.hasAttribute('data-retry-active');
      // Masked CSRF tokens vary even when the record has not changed.
      const changed=done || next.textContent!==panel.textContent ||
        next.querySelector('form')?.action!==panel.querySelector('form')?.action;
      if (changed) {
        panel.replaceWith(next);
        panel=next;
        document.dispatchEvent(new Event('htmx:afterSwap'));
      }
      return {done,changed};
    };
  }
  mount({target:document.querySelector('[data-sf-connection]'),read,interval:5000,topics:['retry'],holdable:false,
    block:()=>reading(panel)?'Updates on hold while inspecting retry progress':''});
})();
