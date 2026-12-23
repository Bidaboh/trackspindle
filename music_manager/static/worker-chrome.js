/* Lightweight authenticated chrome updates, independent of page fragments. */
(() => {
  const link = document.querySelector('[data-worker-chrome]');
  if (!link) return;
  const status = link.querySelector('[data-overall-workers]');
  const counts = [...document.querySelectorAll('[data-nav-count]')];
  const formatter = new Intl.NumberFormat();
  let timer, pending, resume=false;
  async function refresh() {
    clearTimeout(timer);
    if (pending) return;
    if (document.hidden) return;
    const request=pending=new AbortController();
    const timeout=setTimeout(()=>request.abort(),15000);
    try {
      const response = await fetch(link.dataset.workerChrome, {signal:request.signal,redirect:'error',credentials:'same-origin', cache:'no-store'});
      if (!response.ok) throw Error();
      const data = await response.json();
      if (document.hidden || request.signal.aborted) return;
      if (!window.TrackRefresh.reading(link) && status.textContent!==data.status) status.textContent = data.status;
      for (const node of counts) {
        if (window.TrackRefresh.reading(node)) continue;
        const value = data.counts[node.dataset.navCount];
        node.textContent = value == null ? '' : ' (' + formatter.format(value) + ')';
        node.classList.toggle('stale-count', !!data.stale);
      }
    } catch (_) {
      if (!document.hidden && !resume && !window.TrackRefresh.reading(link)) status.textContent='Worker status unavailable';
    } finally {
      clearTimeout(timeout);
      pending=null;
      if (!document.hidden) timer=setTimeout(refresh,resume?0:15000);
      resume=false;
    }
  }
  function relative() {
    if (document.hidden) return;
    for (const node of document.querySelectorAll('time[data-relative-time]')) {
      const seconds = Math.max(0, Math.floor((Date.now()-Date.parse(node.dateTime))/1000));
      if (!Number.isFinite(seconds)) continue;
      node.textContent = seconds < 10 ? 'just now' : seconds < 60 ? '~'+seconds+'s ago' :
        seconds < 3600 ? '~'+Math.floor(seconds/60)+' min ago' :
        seconds < 86400 ? '~'+Math.floor(seconds/3600)+' hours ago' : '~'+Math.floor(seconds/86400)+' days ago';
    }
  }
  function sleep() { clearTimeout(timer); pending?.abort(); }
  function wake() {
    if (pending) resume=pending.signal.aborted;
    else refresh();
    relative();
  }
  document.addEventListener('visibilitychange',()=>document.hidden?sleep():wake());
  window.addEventListener('pagehide',sleep);
  window.addEventListener('pageshow',event=>{if(event.persisted) wake();});
  document.addEventListener('htmx:afterSwap',relative);
  document.addEventListener('htmx:load',relative);
  setInterval(relative,5000);
  relative(); refresh();
})();