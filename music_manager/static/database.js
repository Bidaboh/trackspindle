(() => {
  const root = document.querySelector('.db-page');
  if (!root) return;

  function addCopyButtons(parent) {
    for (const code of parent.querySelectorAll('[data-backup-id]')) {
      const id = code.textContent.trim();
      if (!/^[a-f0-9]{32}$/.test(id)) continue;
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'dashboard-button dashboard-button-small ms-2';
      button.textContent = 'Copy ID';
      const status = document.createElement('small');
      status.setAttribute('role', 'status');
      code.after(button, status);
      button.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(id);
          status.textContent = ' Backup ID copied.';
        } catch {
          const range = document.createRange();
          range.selectNodeContents(code);
          const selection = window.getSelection();
          selection.removeAllRanges();
          selection.addRange(range);
          status.textContent = ' Use the Copy menu or Ctrl+C / ⌘C.';
        }
      });
    }
  }
  addCopyButtons(root);
  if (root.id === 'db-restore-progress') {
    // GET the progress URL only. Never reload a submission.
    let timer;
    function follow() {
      clearTimeout(timer);
      if (document.hidden || window.TrackSession.ended) return;
      if (window.TrackRefresh.protectedView() || window.TrackRefresh.reading(root)) {
        timer=setTimeout(follow,4000);
        return;
      }
      location.replace(root.querySelector('a[data-restore-progress]').href);
    }
    document.addEventListener('visibilitychange',()=>{
      clearTimeout(timer);
      if (!document.hidden) timer=setTimeout(follow,0);
    });
    timer=setTimeout(follow,4000);
    return;
  }

  const upload = document.getElementById('db-upload');
  if (upload && window.XMLHttpRequest && window.FormData) {
    upload.addEventListener('submit', event => {
      event.preventDefault();
      if (upload.dataset.sending || upload.dataset.uncertain) return;
      const xhr = new XMLHttpRequest();
      const transfer = document.getElementById('db-transfer');
      const progress = transfer.querySelector('progress');
      const message = transfer.querySelector('[role=status]');
      const percent = document.createElement('span');
      percent.setAttribute('aria-live', 'off');
      progress.after(percent);
      const files = new FormData(upload);
      upload.dataset.sending = '1';
      upload.querySelectorAll('input[type=file]').forEach(field => { field.disabled = true; });
      root.querySelectorAll('[data-exclusive]').forEach(button => { button.disabled = true; });
      transfer.hidden = false;
      progress.removeAttribute('value');
      message.textContent = 'Sending the private backup pair…';
      xhr.upload.onprogress = e => {
        if (!e.lengthComputable || !e.total) return;
        progress.max = e.total;
        progress.value = e.loaded;
        const text = Math.floor(100 * e.loaded / e.total) + '% of the browser request sent.';
        if (percent.textContent !== text) percent.textContent = text;
      };
      xhr.upload.onload = () => {
        percent.remove();
        progress.removeAttribute('value');
        message.textContent = 'Request sent. Waiting for the server to finish checking and storing the pair…';
      };
      xhr.onloadend = () => {
        if (xhr.status === 200 && xhr.response?.stored === true) {
          location.assign('?tab=history&kind=backup_import');
          return;
        }
        progress.hidden = true;
        percent.remove();
        delete upload.dataset.sending;
        upload.dataset.uncertain = '1';
        message.textContent = 'Import was not confirmed. Check History and rescan before retrying. ' +
          (xhr.response?.error || 'Check access, space, file selection and connection.');
        // Require a fresh status check before retrying an uncertain transfer.
        const reload = document.createElement('a');
        reload.href = '?tab=import';
        reload.textContent = 'Reload import';
        const history = document.createElement('a');
        history.href = '?tab=history&kind=backup_import';
        history.textContent = 'Inspect import history';
        transfer.append(history, ' · ', reload);
      };
      xhr.open('POST', upload.action);
      xhr.responseType = 'json';
      xhr.setRequestHeader('X-Database-Upload', 'progress');
      xhr.send(files);
    });
  }

  root.addEventListener('click', event => {
    if (!TrackTables.rowClick(event) || event.target.closest('details,form')) return;
    const details = event.target.closest('.db-entry')?.querySelector('details');
    if (details) details.open = !details.open;
  });

  if (root.id !== 'database' || !window.fetch) return;
  const notice = document.getElementById('db-refresh');
  notice.hidden=true;
  const {mount,reading,anchor,protectedView}=window.TrackRefresh;
  // Leave typed filters and both import forms in place. Preserve disclosure
  // identity, focus and the reader's position when new entries arrive.
  function replaceRegion(next) {
    const previous = document.getElementById(next.id);
    if (!previous) return;
    const focused = document.activeElement;
    const anchor = previous.contains(focused) ? focused.closest('[id]') : null;
    const targetIndex = anchor ? [...anchor.querySelectorAll('button, a, summary')].indexOf(focused) : -1;
    const open = new Set([...previous.querySelectorAll('details[open][id]')].map(node => node.id));
    for (const node of next.querySelectorAll('details[id]')) node.open = open.has(node.id);
    addCopyButtons(next);
    previous.replaceWith(next);
    if (targetIndex >= 0) {
      const controls = document.getElementById(anchor.id)?.querySelectorAll('button, a, summary');
      const target = controls?.[targetIndex];
      if (target && target.tagName === focused.tagName && target.textContent === focused.textContent)
        target.focus({preventScroll: true});
    }
  }

  async function readPage(poll,signal) {
    const url = new URL(location.href);
    if (!poll) url.searchParams.set('recount', '1');
    const response = await window.TrackSession.read(url, {signal,cache: 'no-store', redirect: 'error',
      headers: poll ? {'X-Database-Poll': '1'} : {}});
    if (!response.ok) throw Error('Database unavailable');
    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
    if (!doc.getElementById('db-live')) throw Error('Database status unavailable');
    return doc;
  }

  const regions=['db-summary','db-index-notice','db-results','db-storage'];
  function inspecting(force) {
    return regions.some(id=>{
      const node=document.getElementById(id);
      return reading(node) || (!force && node?.querySelector('details[open]'));
    });
  }
  let lastLive='';
  async function read(signal,force) {
    let doc=await readPage(true,signal);
    const changed=doc.getElementById('db-live').dataset.revision!==root.dataset.revision;
    const full=changed && !inspecting(force) && !protectedView() && !document.hidden;
    if (full) doc=await readPage(false,signal);
    const live=doc.getElementById('db-live');
    return () => {
      const restore=anchor(()=>root.querySelectorAll('.db-entry[id],#db-import,#db-storage'),node=>node.id);
      let deferred=false, updated=false;
      if (changed) {
        if (full && !inspecting(force)) {
          for (const id of regions) {
            const region=doc.getElementById(id);
            if (region) replaceRegion(region);
          }
          root.dataset.revision=live.dataset.revision;
          updated=true;
        } else deferred=true;
      } else {
        const event=doc.querySelector('.db-entry[id]');
        const previous=event && document.getElementById(event.id);
        if (previous && previous.dataset.stamp!==event.dataset.stamp) {
          if (reading(previous) || (!force && previous.querySelector('details[open]'))) deferred=true;
          else {replaceRegion(event);updated=true;}
        }
      }
      if (lastLive!==live.outerHTML) {
        if (reading(document.getElementById('db-live'))) deferred=true;
        else {
          lastLive=live.outerHTML;
          replaceRegion(live);
          updated=true;
        }
      }
      for (const link of root.querySelectorAll('[data-blocker-link]'))
        link.hidden = live.dataset.blocked !== 'yes';
      if (!upload?.dataset.sending) {
        for (const button of root.querySelectorAll('[data-exclusive]'))
          button.disabled = live.dataset.busy === 'yes' || !!button.closest('[data-uncertain]');
      }
      if (updated) {
        document.dispatchEvent(new Event('trackspindle:database-refresh'));
        restore();
      }
      return {changed:updated,pending:deferred?'Changes available · finish inspecting database activity':''};
    };
  }
  mount({target:notice,read,interval:5000,holdable:false});
})();
