(() => {
  const clamp = x => Math.max(0, Math.min(1, x));
  const seconds = n => n.toFixed(3) + ' s';
  const hz = n => n >= 1000 ? +(n / 1000).toFixed(2) + 'k' : Math.round(n);
  const stops = [[16,24,44],[55,89,185],[24,187,163],[255,220,105],[255,255,255]];
  const palette = Array.from({length:121}, (_, i) => {
    const a = Math.min(3, Math.floor(i/30));
    return 'rgb(' + stops[a].map((n,j) => Math.round(n+(stops[a+1][j]-n)*(i/30-a))).join(',') + ')';
  });
  const left = 46, right = 14;
  function frame(canvas, xLabel, yLabel, paint) {
    const w = canvas.clientWidth, h = canvas.clientHeight;
    if (w < 100) return;
    const ratio = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = Math.round(w*ratio);
    canvas.height = Math.round(h*ratio);
    const c = canvas.getContext('2d');
    c.scale(ratio, ratio);
    c.fillStyle = '#10182c';
    c.fillRect(0,0,w,h);
    const width = w-left-right, height = h-36;
    c.translate(left,12);
    c.save();
    c.beginPath(); c.rect(0,0,width,height); c.clip();
    paint(c,width,height);
    c.restore();
    c.fillStyle = '#e4ebff';
    c.font = '11px system-ui';
    c.textAlign = 'right';
    for (let i=0;i<=4;i++) {
      const y = height*(1-i/4);
      c.fillText(yLabel(i/4),-6,y+4);
      c.fillStyle = '#ffffff30'; c.fillRect(0,y,width,1); c.fillStyle = '#e4ebff';
    }
    const ticks = Math.max(1, Math.min(6,Math.floor(width/95)));
    for (let i=0;i<=ticks;i++) {
      c.textAlign = i===0 ? 'left' : i===ticks ? 'right' : 'center';
      c.fillText(xLabel(i/ticks),width*i/ticks,height+17);
    }
  }

  function init(root) {
    const get = selector => root.querySelector(selector);
    const form = get('form'), fields = form.elements, output = get('[data-output]');
    const player = document.getElementById(root.dataset.player);
    const status = get('[role=status]'), time = get('[data-time]'), freq = get('[data-frequency]');
    const [wave,spectrum,heat] = root.querySelectorAll('canvas');
    const logarithmic = () => get('[data-scale]').value === 'log';
    const position = x => logarithmic() ? Math.log1p(x*2048)/Math.log(2049) : x;
    const inverse = x => logarithmic() ? Math.expm1(x*Math.log(2049))/2048 : x;
    let data, active, heatmap;
    const at = () => data.start + data.seconds * time.value/1000;
    const setStart = n => fields.start.value = Math.max(0,n).toFixed(3);
    function draw() {
      if (!data || !root.open) return;
      const d = data, nyquist = d.rate/2, cursor = time.value/1000, bin = +freq.value;
      const band = position(bin/(d.fft/2));
      const clock = x => +(d.start+d.seconds*x).toFixed(3)+'s';
      const axis = x => hz(inverse(x)*nyquist)+' Hz';
      const index = Math.min(d.low.length-1, Math.floor(cursor*d.low.length));
      get('[data-sample]').textContent = seconds(at())+' · Min '+d.low[index]+' · Max '+d.high[index];
      get('[data-bin]').textContent = (bin*d.rate/d.fft).toFixed(1)+' Hz · Peak '+d.peak[bin]+' dBFS · RMS '+d.rms[bin]+' dBFS';
      frame(wave,clock,y => 2*y-1,(c,w,h) => {
        c.fillStyle = '#42dcc0';
        d.low.forEach((v,i) => {
          const y = (1-d.high[i])*h/2;
          c.fillRect(w*i/d.low.length,y,Math.max(1,w/d.low.length),Math.max(1,(d.high[i]-v)*h/2));
        });
        c.fillStyle = '#fff'; c.fillRect(cursor*w,0,1.5,h);
      });
      frame(spectrum,axis,y => 120*y-120,(c,w,h) => {
        for (const [values,color] of [[d.peak,'#ffdc69'],[d.rms,'#42dcc0']]) {
          c.beginPath(); c.strokeStyle=color; c.lineWidth=1.4;
          values.forEach((v,i) => c.lineTo(position(i/(values.length-1))*w,-v*h/120));
          c.stroke();
        }
        c.fillStyle='#fff'; c.fillRect(band*w,0,1,h);
      });
      frame(heat,clock,axis,(c,w,h) => {
        if (!heatmap || heatmap.height !== h) {
          heatmap = document.createElement('canvas');
          heatmap.width = d.heat.length; heatmap.height = h;
          const ctx = heatmap.getContext('2d');
          for (let y=0;y<h;y++) {
            const b = Math.floor(inverse(1-(y+.5)/h)*d.heat[0].length);
            d.heat.forEach((column,x) => {
              ctx.fillStyle = palette[Math.min(120,120+column[b])];
              ctx.fillRect(x,y,1,1);
            });
          }
        }
        c.imageSmoothingEnabled=false;
        c.drawImage(heatmap,0,0,w,h);
        c.fillStyle='#ffffffad'; c.fillRect(cursor*w,0,1,h); c.fillRect(0,(1-band)*h,w,1);
      });
    }

    function clear() {
      active?.abort(); active=null; data=null; heatmap=null;
      output.hidden=true; status.textContent='';
      for (const canvas of [wave,spectrum,heat]) canvas.width=1;
      get('[type=submit]').disabled=false;
    }
    async function inspect() {
      if (!form.reportValidity()) return;
      clear();
      const request = active = new AbortController();
      const current = () => request === active && !request.signal.aborted && !window.TrackSession.ended &&
        root.isConnected && root.contains(form) && root.contains(output) && root.contains(status);
      get('[type=submit]').disabled=true;
      status.textContent='Checking the source and decoding the excerpt…';
      try {
        const response = await window.TrackSession.preview(form.action,
          {body:new FormData(form), signal:request.signal});
        const d = await response.json();
        if (!current()) return;
        if (!response.ok) {
          status.textContent=d.error || 'Unable to inspect this excerpt.';
          return;
        }
        data=d;
        fields.channel.replaceChildren();
        for(let i=0;i<d.channels;i++) {
          const label=d.channels===2 ? ['1 · Left','2 · Right'][i] : String(i+1);
          fields.channel.add(new Option(label,String(i)));
        }
        fields.channel.value=d.channel;
        status.textContent=seconds(d.start)+' – '+seconds(d.start+d.seconds)+(d.duration ? ' of about '+seconds(d.duration) : '')+
          ' · '+d.rate.toLocaleString()+' Hz · Channel '+(d.channel+1)+' of '+d.channels+' · Sample peak '+d.level.toFixed(4);
        get('[data-method]').textContent=d.heat.length+' sampled Hann windows of '+d.width+' samples · '+d.fft+
          '-point FFT. Yellow shows peak, green shows RMS across windows. Color shows peak per band from −120 to 0 dBFS. Times are approximate.';
        get('[data-step="-1"]').disabled=d.start===0;
        get('[data-step="1"]').disabled=d.seconds+.001 < +fields.seconds.value;
        output.hidden=false;
        draw();
      } catch {
        if (current()) status.textContent='Inspection unavailable. Refresh the page to check the source and session.';
      } finally {
        if (current()) { active=null; get('[type=submit]').disabled=false; }
      }
    }
    form.addEventListener('submit',e => { e.preventDefault(); inspect(); });
    form.addEventListener('input',() => { if (active) clear(); });
    get('[data-reset]').onclick=clear;
    get('[data-scale]').onchange=() => {heatmap=null; draw();};
    time.oninput=freq.oninput=draw;
    get('[data-center]').onclick=() => {setStart(at()); inspect();};
    if (player) {
      get('[data-current]').onclick=() => {setStart(player.currentTime); inspect();};
      get('[data-seek]').onclick=() => {
        const target=at();
        if (player.readyState) player.currentTime=target;
        else {
          player.addEventListener('loadedmetadata',() => {player.currentTime=target;},{once:true});
          player.load();
        }
      };
    }
    root.querySelectorAll('[data-step]').forEach(button => button.onclick=() => {
      setStart(data.start + Number(button.dataset.step)*Number(fields.seconds.value)); inspect();
    });
    for (const canvas of [wave,spectrum,heat]) {
      canvas.style.cursor='crosshair';
      canvas.onclick=e => {
        if (!data) return;
        const x=clamp((e.offsetX-left)/(canvas.clientWidth-left-right));
        if (canvas!==spectrum) time.value=Math.round(x*1000);
        if (canvas!==wave) freq.value=Math.round(inverse(canvas===heat ?
          clamp(1-(e.offsetY-12)/(canvas.clientHeight-36)) : x)*2048);
        draw();
      };
    }
    new ResizeObserver(draw).observe(root);
    root.addEventListener('toggle',() => {if(!root.open) clear();});
    window.addEventListener('pagehide',clear);
    clear();
  }
  document.querySelectorAll('.audio-inspection').forEach(init);
})();
