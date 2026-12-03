/* Navigation, breadcrumbs, keyboard shortcuts, and connection feedback. */
(() => {
  const s=AppStore.state;
  const banner=document.createElement('div'); banner.id='connectionBanner'; banner.className='connection-banner'; banner.setAttribute('role','status'); banner.setAttribute('aria-live','polite'); banner.innerHTML='<span class="led warn"></span><span id="connectionText">Connection to installer lost. Retrying…</span>';
  document.body.prepend(banner);
  const crumbs=document.createElement('nav'); crumbs.id='breadcrumbs'; crumbs.className='breadcrumbs'; crumbs.setAttribute('aria-label','Breadcrumb');
  const main=document.querySelector('main'); main?.prepend(crumbs);
  function labelFor(route){ if(route.startsWith('logs/')) return ['Installed',decodeURIComponent(route.slice(5)),'Logs']; if(route==='installer-logs')return ['Logs','Installer service']; if(route.startsWith('configure/'))return ['Installed',decodeURIComponent(route.slice(10)),'Configure']; if(route==='update')return ['Settings','Updates']; return [route.replace(/-/g,' ').replace(/\b\w/g,c=>c.toUpperCase())]; }
  function renderBreadcrumbs(){ const route=(location.hash||'#/installed').replace(/^#\/?/,''); const parts=labelFor(route); crumbs.innerHTML=parts.map((p,i)=>'<span'+(i===parts.length-1?' aria-current="page"':'')+'>'+esc(p)+'</span>').join('<b>'+msIcon('chevron_right')+'</b>'); crumbs.style.display=parts.length>1?'flex':'none'; AppStore.set({route}); }
  window.addEventListener('hashchange',renderBreadcrumbs); renderBreadcrumbs();

  const originalApi=window.api;
  function setOnline(){ if(s.connection==='online')return; s.connection='online';banner.classList.remove('show');toast('Connection restored','ok'); }
  function setOffline(){ s.connection='offline';banner.classList.add('show'); }
  window.api=async function(path,opts){
    try { const out=await originalApi(path,opts);setOnline();return out; }
    catch(e){ if(e.transport===true)setOffline();else if(Number.isInteger(e.status))setOnline();throw e; }
  };
  let probing=false;
  setInterval(async()=>{
    if(s.connection!=='offline'||probing)return;
    probing=true;
    const ctrl=new AbortController(),timer=setTimeout(()=>ctrl.abort(),5000);
    try { const res=await fetch('/api/health',{cache:'no-store',headers:headers(),signal:ctrl.signal});if(res.ok)setOnline(); }
    catch(e){} finally{clearTimeout(timer);probing=false;}
  },3000);

  let chord=''; let chordTimer;
  document.addEventListener('keydown',e=>{
    if(document.querySelector('dialog[open], .dialog-back.show'))return;
    if(e.ctrlKey||e.metaKey||e.altKey)return;
    const tag=e.target.tagName; const typing=/INPUT|TEXTAREA|SELECT/.test(tag)||e.target.isContentEditable;
    if(e.key==='Escape'){ closeMenus(); if(window.SELECTED_INSTALLED?.size){SELECTED_INSTALLED.clear();renderInstalled();} return; }
    if(typing) return;
    if(e.key==='/'){e.preventDefault();(($('installedSearch')&&TAB==='installed')?$('installedSearch'):$('searchInput'))?.focus();return;}
    if(e.key.toLowerCase()==='r'){e.preventDefault(); if(TAB==='installed')loadInstalled(); else if(TAB==='browse')loadRegistry(true); else if(TAB==='updates'&&typeof refreshIntegrationUpdates==='function')refreshIntegrationUpdates(); else if(location.hash.includes('logs'))refreshLogs();return;}
    if(e.key.toLowerCase()==='g'){chord='g';clearTimeout(chordTimer);chordTimer=setTimeout(()=>chord='',900);return;}
    if(chord==='g'){chord=''; const k=e.key.toLowerCase(); if(k==='b')switchTab('browse'); if(k==='i')switchTab('installed'); if(k==='u')switchTab('updates'); if(k==='l')openInstallerLogs(); if(k==='s')openMaint();}
    if(e.key==='?'){window.uiInfo?.({title:'Keyboard shortcuts',message:'/  Focus search\ng b  Browse\ng i  Installed\ng u  Updates\ng l  Logs\ng s  Settings\nr  Refresh current page\nEsc  Close menus or clear selection'});}
  });
})();
