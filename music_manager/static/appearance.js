(() => {
 'use strict';
 const root=document.documentElement, appearanceKey='trackloom.appearance.v1', layoutKey='trackloom.layout.v1';
 const system=matchMedia('(prefers-color-scheme: dark)');
 function read(key,choices,fallback) {try {const value=localStorage.getItem(key);return choices.includes(value)?value:fallback;}catch(_){return fallback;}}
 function write(key,value) {try{localStorage.setItem(key,value);}catch(_){}}
 let legacy='system';try{if(localStorage.getItem('theme')==='dark')legacy='dark';else if(localStorage.getItem('theme')==='light')legacy='light';}catch(_){}
 let appearance=read(appearanceKey,['system','light','dark'],legacy),layout=read(layoutKey,['standard','compact','library'],'standard');
 function apply() {
   root.dataset.bsTheme=appearance==='system'?(system.matches?'dark':'light'):appearance;
   root.dataset.layout=layout;
   const a=document.getElementById('appearance-select'),l=document.getElementById('layout-select');
   if(a)a.value=appearance;if(l)l.value=layout;
 }
 apply();
 function init() {
   apply();
   const options=document.getElementById('appearance-options');if(options)options.hidden=false;
   document.getElementById('appearance-select')?.addEventListener('change',e=>{appearance=e.target.value;write(appearanceKey,appearance);apply();});
   document.getElementById('layout-select')?.addEventListener('change',e=>{layout=e.target.value;write(layoutKey,layout);apply();});
 }
 document.addEventListener('DOMContentLoaded',init,{once:true});
 system.addEventListener('change',apply);
 window.addEventListener('storage',()=>{appearance=read(appearanceKey,['system','light','dark'],appearance);layout=read(layoutKey,['standard','compact','library'],layout);apply();});
})();
