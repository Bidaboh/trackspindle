/* Continuity marker for this rendered page. Authentication remains cookie-based. */
(() => {
  const marker=document.documentElement.dataset.livePage;
  const header='X-TrackSpindle-Page';
  let ended=false;

  function end() {
    if (ended) return;
    ended=true;
    document.dispatchEvent(new CustomEvent('trackspindle:push',{
      detail:{connected:false,topics:['session']}
    }));
    // Remove the old account's controls and drafts, including pending dialogs.
    // Both recovery links are plain GETs with no return fields or form replay.
    const notice=document.getElementById('session-ended');
    if (notice) {
      for (const media of document.querySelectorAll('audio,video')) media.pause();
      document.body.replaceChildren(notice);
      notice.hidden=false;
      notice.focus();
    }
  }

  function matches(value) {
    if (value==='changed' || (value && value!==marker)) end();
    return !!marker && !ended && value===marker;
  }

  async function request(method, url, options={}) {
    if (!marker || ended || new URL(url,location.href).origin!==location.origin) throw Error();
    const headers=new Headers(options.headers);
    headers.set(header,marker);
    const response=await fetch(url,{...options,headers,method,credentials:'same-origin',
      cache:'no-store',mode:'same-origin',redirect:'error'});
    if (options.signal?.aborted || !matches(response.headers.get(header))) throw Error();
    return response;
  }

  window.TrackSession={read:(url,options)=>request('GET',url,options),
    preview:(url,options)=>request('POST',url,options),end,get ended(){return ended;}};
  if (!marker) return;
  // The permanent inventory card uses HTMX instead of TrackRefresh.
  document.addEventListener('htmx:configRequest',event=>{
    if (ended) { event.preventDefault(); return; }
    event.detail.headers[header]=marker;
  });
  document.addEventListener('htmx:beforeOnLoad',event=>{
    if (!matches(event.detail.xhr.getResponseHeader(header))) event.preventDefault();
  });
  document.addEventListener('submit',event=>{
    if (!ended) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  },true);
})();
