(() => {
  const root = document.querySelector('[data-live]'), status = document.querySelector('[data-live-status]');
  if (!root || !status) return;
  const rows = root.querySelector('[data-live-rows]') || root;
  let revisions = {}, timer, delay = 2500, busy = false;
  function schedule(ms) {clearTimeout(timer);timer = setTimeout(poll,ms);}
  function interaction() {
    return root.contains(document.activeElement) || (window.getSelection()?.toString() && root.contains(window.getSelection()?.anchorNode));
  }
  function element(html, key) {
    if (key.startsWith('job-') || key === 'empty') {
      const table = document.createElement('table');table.innerHTML = '<tbody>'+html+'</tbody>';
      return table.tBodies[0].firstElementChild;
    }
    const template = document.createElement('template');template.innerHTML = html.trim();
    return template.content.firstElementChild;
  }
  async function poll() {
    if (busy) return;
    if (document.hidden) return schedule(15000);
    if (interaction()) {status.textContent='Live updates paused while you interact';return schedule(2500);}
    busy=true;
    try {
      const response=await fetch(location.href,{headers:{'X-Trackloom-Live':'1','X-Trackloom-Revisions':JSON.stringify(revisions)},cache:'no-store',credentials:'same-origin'});
      if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) throw Error();
      const data=await response.json();
      if (interaction()) return;
      const current=new Map([...root.querySelectorAll('[data-live-key]')].map(node=>[node.dataset.liveKey,node]));
      for (const [key,node] of current) if (!(key in data.revisions)) {node.remove();current.delete(key);}
      for (const [key,html] of Object.entries(data.changed)) {
        const replacement=element(html,key);
        if (!replacement || replacement.dataset.liveKey!==key) throw Error();
        const previous=current.get(key);
        if (previous) {
          // Preserve independent animated worker elements while updating their stored checkpoint.
          const existing=new Map([...previous.querySelectorAll('[data-worker-job]')].map(node=>[node.dataset.workerJob,node]));
          for (const updated of replacement.querySelectorAll('[data-worker-job]')) {
            const old=existing.get(updated.dataset.workerJob);
            if (old && old.className===updated.className) {
              const progress=updated.querySelector('progress'), original=old.querySelector('progress');
              original.value=progress.value;original.textContent=progress.textContent;
              old.querySelector('.worker-percent').textContent=updated.querySelector('.worker-percent').textContent;
              updated.replaceWith(old);
            }
          }
          previous.replaceWith(replacement);
        }
        else (key==='pager'?root:rows).append(replacement);
        current.set(key,replacement);
      }
      let next=rows.firstElementChild;
      for (const key of data.order.filter(key=>key!=='pager')) {
        const node=current.get(key);
        if (node!==next) rows.insertBefore(node,next);
        next=node.nextElementSibling;
      }
      revisions=data.revisions;
      delay=Object.keys(data.changed).length?2500:Math.min(30000,delay*1.5);
      status.textContent='Live · updated '+new Date().toLocaleTimeString();
      document.dispatchEvent(new Event('htmx:afterSwap'));
    } catch (_) {
      delay=Math.min(60000,delay*2);status.textContent='Live updates unavailable · showing last received state; retrying';
    } finally {busy=false;schedule(delay);}
  }
  document.addEventListener('visibilitychange',()=>{if(!document.hidden)schedule(0);});
  window.addEventListener('online',()=>{delay=2500;schedule(0);});
  schedule(1000);
})();
