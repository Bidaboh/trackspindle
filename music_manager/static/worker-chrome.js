/* Lightweight authenticated chrome updates, shared with pages displaying operational samples. */
(() => {
  const link = document.querySelector('[data-worker-chrome]');
  const session=window.TrackSession;
  if (!link || !session || session.ended) return;
  const status = link.querySelector('[data-overall-workers]');
  const initial = document.getElementById('live-navigation');
  const url = new URL(link.dataset.workerChrome, location.href);
  if (document.querySelector('[data-queue-summary]')) url.searchParams.set('estimate','1');
  const formatter = new Intl.NumberFormat();
  let timer, pending, resume=false;
  let lastEstimate;
  function apply(data) {
    if (!ready() || paused()) return;
    const counts = [...document.querySelectorAll('[data-nav-count]')];
    const summary = document.querySelector('[data-queue-summary]');
    if (counts.some(node=>window.TrackRefresh.reading(node))) return;
    if (summary && data.estimate && lastEstimate!==data.estimate && !paused()) {
      if (window.TrackRefresh.reading(summary) || document.querySelector('dialog[open], [data-confirm-pending]')) return;
      const template=document.createElement('template');
      template.innerHTML=data.estimate.trim();
      const next=template.content.firstElementChild;
      if (!next?.matches('[data-queue-summary]')) throw Error();
      next.querySelector('details').open=summary.querySelector('details').open;
      summary.replaceWith(next);
      lastEstimate=data.estimate;
      expireEstimate();
    }
    if (!window.TrackRefresh.reading(link)) set(status,connected && pushedStatus ? pushedStatus : data.status);
    // Slow estimate or page responses must never replace faster counters.
    if (latest) { if (!paused()) paint(latest); return; }
    for (const node of counts) {
      const value=data.counts[node.dataset.navCount];
      const label=value==null ? '' : ' (' + formatter.format(value) + ')';
      if (node.textContent!==label) node.textContent=label;
      node.classList.toggle('stale-count', !!data.stale);
    }
  }
  let latest, countTimer, flight, suspended=false, stale=true;
  const health=link.querySelector('[data-count-health]');
  const formatClock=zone=>new Intl.DateTimeFormat(undefined,{hour:'numeric',minute:'2-digit',second:'2-digit',
    timeZone:zone,timeZoneName:'short'});
  let clock;
  try { clock=formatClock(document.documentElement.dataset.refreshZone || 'UTC'); }
  catch (_) { clock=formatClock('UTC'); }
  const set=(node,value)=>{ if (node.textContent!==value) node.textContent=value; };
  const held=()=>document.querySelector('[data-counts-held]');
  // The mobile directory contains the badges themselves. Only change text
  // while it is open, never swap controls underneath an active dialog.
  const paused=()=>suspended || document.hidden || held() ||
    document.querySelector('dialog[open]:not(#rm-directory), [data-confirm-pending]') ||
    document.activeElement?.closest('[data-ak-navigator]');
  const primary=new Set(['running','queued','succeeded','failed','review','blocked','cancelled']);
  let repaint=false;
  // Timestamp the page once on the server. Subsequent counts can advance
  // this clock but repeated deliveries of old counts cannot reset it.
  let serverOrigin=Number(document.documentElement.dataset.serverTime)*1000 -
    (performance.getEntriesByType('navigation')[0]?.responseStart || 0);
  let expiryTimer;
  function estimatePending(panel,pending) {
    for (const node of panel.querySelectorAll('[data-estimate-value]')) node.hidden=pending;
    for (const node of panel.querySelectorAll('[data-estimate-pending]')) node.hidden=!pending;
  }
  function expireEstimate() {
    clearTimeout(expiryTimer);
    if (session.ended || suspended || !link.isConnected) return;
    const panel=document.querySelector('[data-estimate-workload]');
    if (!panel) return;
    let at;
    try { at=Date.parse(JSON.parse(panel.dataset.estimateWorkload)[0]); }
    catch (_) { at=NaN; }
    const remaining=at+180000-serverOrigin-performance.now();
    if (!(remaining>0)) {
      estimatePending(panel,true);
      return;
    }
    expiryTimer=setTimeout(expireEstimate,Math.min(180000,Math.ceil(remaining)));
  }
  function syncEstimate(panel,data) {
    // Never combine new live counts with an old duration, eligible subset
    // or explanation. The next operations sample arrives via normal refresh.
    const sample=panel.dataset.estimateWorkload;
    let pending=stale || !sample;
    if (!pending) {
      const [sampledAt,queued,running,rows]=JSON.parse(sample);
      pending=serverOrigin+performance.now()-Date.parse(sampledAt)>=180000 ||
        queued!==data.active.queued || running!==data.active.running ||
        rows.some(([kind,q,r])=>q!==(data.kinds[kind]?.queued ?? 0) || r!==(data.kinds[kind]?.running ?? 0));
    }
    estimatePending(panel,pending);
    expireEstimate();
  }
  function paint(data) {
    repaint=true;
    if (paused()) return;
    const other=document.querySelector('[data-count-other]');
    const estimate=document.querySelector('[data-estimate-workload]');
    const nodes=document.querySelectorAll('[data-nav-count],[data-current-total],[data-active-count],[data-job-count],[data-kind-state],[data-job-total],[data-count-time]');
    const selection=window.getSelection();
    if (selection && !selection.isCollapsed &&
        ([...nodes].some(window.TrackRefresh.reading) || (other && window.TrackRefresh.reading(other)) ||
          (estimate && window.TrackRefresh.reading(estimate)))) return;
    repaint=false;
    if (estimate) syncEstimate(estimate,data);
    for (const node of nodes) {
      const key=node.dataset;
      let value;
      if (key.navCount) {
        value=data.counts[key.navCount];
        set(node,value==null ? '' : ' ('+formatter.format(value)+')');
        node.classList.toggle('stale-count',stale);
        continue;
      }
      if (key.countTime!==undefined) {
        set(node,(stale?'Last count ':'Updated ')+clock.format(new Date(data.at)));
        continue;
      }
      if (key.currentTotal) value=data.counts[key.currentTotal];
      else if (key.activeCount) value=data.active[key.activeCount];
      else if (key.jobCount) value=data.jobs[key.jobCount] ?? 0;
      else if (key.kindState) value=data.kinds[node.closest('[data-count-kind]')?.dataset.countKind]?.[key.kindState] ?? 0;
      else value=Object.values(data.jobs).reduce((total,n)=>total+n,0);
      set(node,value==null?'—':formatter.format(value));
    }
    if (other && !window.TrackRefresh.reading(other)) {
      const states=Object.keys(data.jobs).filter(k=>!primary.has(k) && data.jobs[k]>0).sort();
      if (other.dataset.states!==JSON.stringify(states)) {
        const list=other.querySelector('ul');
        list.replaceChildren();
        for (const state of states) {
          const item=document.createElement('li'), a=document.createElement('a'), n=document.createElement('span');
          a.href=other.dataset.countOther+'?state='+encodeURIComponent(state);
          a.textContent=state;
          n.dataset.jobCount=state;
          n.textContent=formatter.format(data.jobs[state]);
          item.append(a,': ',n);
          list.append(item);
        }
        other.querySelector('details').hidden=!states.length;
        other.dataset.states=JSON.stringify(states);
      }
    }
  }
  // No application messages are sent to the server. Counts are complete
  // snapshots. Other topics invalidate only the current authenticated view.
  let pushedStatus, receivedBaseline=false;
  let socket, reconnect, watchdog, retry=1000, generation=0, connected=false;
  let attempts=0;
  function diagnostic(mode,received=false) {
    const label=document.querySelector('[data-socket-mode]');
    if (!label) return;
    set(label,mode);
    set(document.querySelector('[data-socket-retries]'),String(attempts));
    if (received) set(document.querySelector('[data-socket-last]'),clock.format(new Date()));
  }
  const ready=()=>link.isConnected && !document.hidden && !suspended && !held() && !session.ended;
  function notify(topics) {
    document.dispatchEvent(new CustomEvent('trackspindle:push',{detail:{connected,topics}}));
  }
  function updateCounts(data) {
    const stamp=Date.parse(data.at);
    if (data.ready && Number.isFinite(stamp)) serverOrigin=Math.max(serverOrigin,stamp-performance.now());
    stale=!data.ready;
    if (data.ready) latest=data;
    if (latest) paint(latest);
    if (!paused()) set(health,stale ? (latest?'Counts delayed':'Preparing counts…') : connected?'':'Periodic counts');
  }
  function cancelReads() {
    ++generation;
    clearTimeout(timer);
    clearTimeout(countTimer);
    countTimer=null;
    flight?.abort();
    flight=null;
    pending?.abort();
    pending=null;
    resume=false;
  }
  function fallback(ms) {
    if (countTimer || flight || connected || !ready()) return;
    countTimer=setTimeout(async()=>{
      countTimer=null;
      if (connected || !ready()) return;
      // Even if a dialog is open, a failed handshake needs an authenticated
      // read to distinguish sign-out from a temporary socket failure.
      const request=flight=new AbortController();
      const version=generation;
      const current=()=>version===generation && flight===request && !connected && ready();
      let timedOut=false;
      const timeout=setTimeout(()=>{timedOut=true;request.abort();},8000);
      try {
        const response=await session.read(link.dataset.countUrl,{signal:request.signal});
        if (!response.ok) throw Error();
        const data=await response.json();
        if (current() && !request.signal.aborted) {
          if (latest && data.ready && latest.counts.reviews!==data.counts.reviews) {
            const note=document.querySelector('[data-review-update]');
            if (note) note.hidden=false;
          }
          updateCounts(data);
        }
      } catch (_) {
        if (current() && (timedOut || !request.signal.aborted)) updateCounts({ready:false});
      } finally {
        clearTimeout(timeout);
        if (flight===request) {
          flight=null;
          fallback(15000);
        }
      }
    },ms);
  }
  function offline() {
    if (connected) {
      cancelReads();
      connected=false;
      notify(['offline']);
    }
    if (!ready()) return;
    stale=true;
    if (latest) paint(latest);
    attempts++;
    diagnostic('HTTP fallback · reconnecting');
    set(health,'Reconnecting…');
    fallback(500);
    clearTimeout(reconnect);
    reconnect=setTimeout(connect,retry*(0.8+Math.random()*0.4));
    retry=Math.min(30000,retry*2);
  }
  function connect() {
    if (!ready() || socket) return;
    const endpoint=new URL(link.dataset.liveUrl,location.href);
    endpoint.protocol=location.protocol==='https:'?'wss:':'ws:';
    let ws;
    const protocol='trackspindle.'+document.documentElement.dataset.livePage;
    try { ws=socket=new WebSocket(endpoint,protocol); }
    catch (_) { offline(); return; }
    function arm(ms) {
      clearTimeout(watchdog);
      watchdog=setTimeout(()=>{
        if (socket!==ws) return;
        socket=null;
        ws.close();
        offline();
      },ms);
    }
    arm(8000);
    ws.onmessage=event=>{
      if (socket!==ws || !ready()) return;
      if (ws.protocol!==protocol) { ws.close(); return; }
      let data;
      try {
        data=JSON.parse(event.data);
        if (!Array.isArray(data.topics) || (!connected && !data.counts)) throw Error();
      } catch (_) { ws.close(); return; }
      arm(40000);
      diagnostic('WebSocket',true);
      retry=1000;
      if (!connected) cancelReads();
      connected=true;
      if (data.status) pushedStatus=data.status;
      if (pushedStatus && !paused() && !window.TrackRefresh.reading(link)) set(status,pushedStatus);
      if (data.counts) updateCounts(data.counts);
      if (data.topics.includes('reviews') || (receivedBaseline && data.topics.includes('resync'))) {
        const note=document.querySelector('[data-review-update]');
        if (note) note.hidden=false;
      }
      receivedBaseline=true;
      if (data.topics.length) notify(data.topics);
    };
    ws.onclose=event=>{
      if (socket!==ws) return;
      socket=null;
      clearTimeout(watchdog);
      if (event.code===4401) { session.end(); return; }
      offline();
    };
  }
  function restartCounts() {
    expireEstimate();
    clearTimeout(watchdog);
    clearTimeout(reconnect);
    cancelReads();
    const old=socket;
    socket=null;
    old?.close();
    connected=false;
    pushedStatus=null;
    if (session.ended) {
      latest=null;
      repaint=false;
      return;
    }
    diagnostic(held()?'Held':'Connecting');
    if (held()) set(health,'Counts held');
    if (!ready()) return;
    if (!initial) {
      clearTimeout(timer);
      timer=setTimeout(()=>{if(!connected) refresh();},3000);
    }
    set(health,'Connecting…');
    retry=1000;
    connect();
    fallback(3000);
  }
  document.addEventListener('trackspindle:count-hold',restartCounts);
  document.addEventListener('visibilitychange',restartCounts);
  window.addEventListener('pagehide',()=>{suspended=true;restartCounts();});
  window.addEventListener('pageshow',event=>{if(event.persisted){suspended=false;restartCounts();}});
  window.addEventListener('online',restartCounts);
  function restoreCounts() {
    expireEstimate();
    if (!ready()) return;
    if (latest && !paused()) {
      paint(latest);
      set(health,stale?'Counts delayed':connected?'':'Periodic counts');
    }
    if (connected && pushedStatus && !paused() && !window.TrackRefresh.reading(link)) set(status,pushedStatus);
  }
  document.addEventListener('htmx:afterSwap',restoreCounts);
  document.addEventListener('selectionchange',()=>{if(repaint) restoreCounts();});
  document.addEventListener('close',()=>setTimeout(restoreCounts,0),true);
  document.addEventListener('focusout',()=>setTimeout(restoreCounts,0));
  restartCounts();
  if (initial) {
    apply(JSON.parse(initial.textContent));
    document.addEventListener('trackspindle:navigation',event=>apply(event.detail));
  }
  async function refresh() {
    if (initial || !ready()) return;
    clearTimeout(timer);
    if (pending) return;
    if (document.hidden) return;
    const request=pending=new AbortController();
    const version=generation;
    const target=document.querySelector('[data-queue-summary]');
    const current=()=>version===generation && pending===request && !resume && ready() && !paused()
      && target===document.querySelector('[data-queue-summary]');
    let timedOut=false;
    const timeout=setTimeout(()=>{timedOut=true;request.abort();},15000);
    try {
      const response=await session.read(url,{signal:request.signal});
      if (!response.ok) throw Error();
      const data = await response.json();
      if (!current() || request.signal.aborted) return;
      apply(data);
    } catch (_) {
      if (current() && !connected && (timedOut || !request.signal.aborted) &&
          !window.TrackRefresh.reading(link)) status.textContent='Worker status unavailable';
    } finally {
      clearTimeout(timeout);
      if (pending===request) {
        pending=null;
        if (ready() && (resume || !connected)) timer=setTimeout(refresh,resume?0:15000);
        resume=false;
      }
    }
  }
  let nextStatus=0;
  document.addEventListener('trackspindle:push',({detail:{topics}})=>{
    if (topics.includes('session')) { restartCounts(); return; }
    if (initial || !ready()) return;
    if (!topics.includes('offline') && !(url.searchParams.has('estimate') &&
        topics.some(t=>['operations','control','resync'].includes(t)))) return;
    clearTimeout(timer);
    const wait=Math.max(0,nextStatus-performance.now());
    timer=setTimeout(()=>{
      nextStatus=performance.now()+3000;
      if (pending) resume=true;
      else refresh();
    },wait);
  });
  function relative() {
    if (document.hidden || session.ended) return;
    for (const node of document.querySelectorAll('time[data-relative-time]')) {
      const seconds = Math.max(0, Math.floor((Date.now()-Date.parse(node.dateTime))/1000));
      if (!Number.isFinite(seconds)) continue;
      node.textContent = seconds < 10 ? 'just now' : seconds < 60 ? '~'+seconds+'s ago' :
        seconds < 3600 ? '~'+Math.floor(seconds/60)+' min ago' :
        seconds < 86400 ? '~'+Math.floor(seconds/3600)+' hours ago' : '~'+Math.floor(seconds/86400)+' days ago';
    }
  }
  document.addEventListener('visibilitychange',relative);
  window.addEventListener('pageshow',event=>{if(event.persisted) relative();});
  document.addEventListener('htmx:afterSwap',relative);
  document.addEventListener('htmx:load',relative);
  setInterval(relative,5000);
  relative();
})();
