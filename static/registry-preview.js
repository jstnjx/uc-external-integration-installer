/* Installed grid and stable, server-backed operations. */
(() => {
  let layout = localStorage.getItem('uc_installed_layout') === 'grid' ? 'grid' : 'list';
  const baseRender = window.renderInstalled;
  const dialog = $('instanceDetailsDialog');
  let detailId = null;
  window.setInstalledLayout = mode => {
    layout = mode === 'grid' ? 'grid' : 'list';
    localStorage.setItem('uc_installed_layout', layout);
    if (dialog.open) dialog.close();
    renderInstalled();
  };
  window.openInstanceDetails = id => {
    const it = INSTALLED.find(x => x.id === id);
    if (!it) return;
    detailId = id;
    $('instanceDetailsTitle').textContent = it.label || it.name || id;
    $('instanceDetailsSubtitle').textContent = id + ' · ' + (it.status || 'unknown');
    $('instanceDetailsBody').innerHTML = detailsHtml(it);
    if (!dialog.open) dialog.showModal();
  };
  dialog.addEventListener('close', () => { detailId = null; });
  dialog.addEventListener('click', e => {
    if (e.target === dialog) { dialog.close(); return; }
    const b = e.target.closest('button');
    // Let actions open their normal workspace or confirmation above the grid.
    if (b && b.closest('#instanceDetailsBody') && !b.closest('.tiles')) dialog.close();
  }, true);
  window.renderInstalled = function() {
    $('installedListView')?.setAttribute('aria-pressed', String(layout === 'list'));
    $('installedGridView')?.setAttribute('aria-pressed', String(layout === 'grid'));
    if (layout === 'list') return baseRender();
    const box = $('installedRows');
    const visible = filteredInstalled();
    if (!visible.length) return baseRender();
    updateOverview();
    box.className = 'installed-card-grid';
    box.replaceChildren();
    for (const it of visible) {
      const st = STATS[it.id] || {}, upd = UPDATES[it.id] || {};
      const card = document.createElement('article');
      card.className = 'card installed-card';
      const selected = SELECTED_INSTALLED.has(it.id);
      card.classList.toggle('selected', selected);
      card.innerHTML = '<div class="installed-card-heading"><div><h3>'+esc(it.label||it.name||it.id)+'</h3><span class="hint">'+esc(it.id)+'</span></div><label class="grid-select"><input type="checkbox" aria-label="Select '+esc(it.label||it.id)+'" '+(selected?'checked':'')+'></label></div>'+
        '<div class="state-group">'+statusLed(it.status)+'<span>'+esc(it.status||'unknown')+'</span><span class="state-pill '+(upd.update_available?'warn':'good')+'">'+esc(upd.update_available?'Update available':installedVersionLabel(it,upd))+'</span></div>'+
        '<div class="installed-card-metrics"><span>Port<strong>'+esc(String(it.port))+'</strong></span><span>CPU<strong>'+esc(st.cpu_pct==null?'—':st.cpu_pct+'%')+'</strong></span><span>Memory<strong>'+esc(fmtBytes(st.mem_used))+'</strong></span></div>'+
        '<div class="installed-card-footer"><span class="hint">'+(REGS[it.id]||[]).length+' registered</span><button class="btn btn-line btn-sm card-lifecycle">'+(it.status==='running'?'Restart':'Start')+'</button><button class="btn btn-primary btn-sm card-details">Details</button></div>';
      card.querySelector('input').onchange = e => toggleInstalledSelection(it.id,e.target.checked);
      card.querySelector('.card-lifecycle').onclick = () => lifecycle(it.id,it.status==='running'?'restart':'start');
      card.querySelector('.card-details').onclick = () => openInstanceDetails(it.id);
      box.appendChild(card);
    }
    updateBulkBar();
    if (dialog.open && !INSTALLED.some(x=>x.id===detailId)) dialog.close();
  };
  window.renderInstalled();

  // Every operation has a stable key and immutable creation order.
  const historyKey = 'uc_operation_history_v1';
  const list = $('operationList'), drawer = $('operationDrawer');
  let filter = 'all', polling = false, previousServerIds = new Set(), initialized = false;
  const toolbar = document.createElement('div');
  toolbar.className = 'operations-toolbar';
  toolbar.innerHTML = '<div role="group" aria-label="Filter operations"><button data-filter="all" aria-pressed="true">All</button><button data-filter="active" aria-pressed="false">Active</button><button data-filter="failed" aria-pressed="false">Failed</button></div><button class="btn btn-line btn-sm" id="clearOperationHistory">Clear completed</button>';
  drawer.insertBefore(toolbar,list);
  const expanded = new Set();
  const dismissed = new Set(JSON.parse(localStorage.getItem('uc_dismissed_job_ids') || '[]'));
  let seq = 0;
  const save = () => {
    try { localStorage.setItem(historyKey,JSON.stringify([...OPERATIONS.values()].slice(-100).map(o=>({...o,retry:null,action:null})))); localStorage.setItem('uc_dismissed_job_ids',JSON.stringify([...dismissed].slice(-300))); } catch {}
  };
  for (const o of OPERATIONS.values()) {
    o.createdAt = o.createdAt || Date.now();
    o.order = ++seq;
    if (o.status === 'running' && !/^[a-f0-9]{12}$/.test(o.id)) o.status='failed';
  }
  window.addOperation = (id,title) => {
    if (!OPERATIONS.has(id)) OPERATIONS.set(id,{id,title,status:'running',lines:[],phase:'Queued',progress:0,createdAt:Date.now(),order:++seq});
    else if (title) OPERATIONS.get(id).title=title;
    save();renderOperations();
  };
  window.updateOperation = (id,patch) => {
    const o = OPERATIONS.get(id) || {id,title:id,createdAt:Date.now(),order:++seq,status:'running',lines:[],progress:0};
    // Reject delayed responses after a newer server snapshot or terminal state.
    if (patch.serverUpdated != null && o.serverUpdated != null && patch.serverUpdated < o.serverUpdated) return;
    if (o.serverUpdated != null && ['success','failed'].includes(o.status) && patch.status==='running') return;
    Object.assign(o,patch);
    if (o.status==='error') o.status='failed';
    if (o.status==='success') o.progress=100;
    OPERATIONS.set(id,o);save();renderOperations();
  };
  window.dismissOperation = id => {
    if (OPERATIONS.get(id)?.status==='running') return;
    dismissed.add(id);OPERATIONS.delete(id);save();renderOperations();
  };
  window.clearCompletedOperations = () => {
    for(const [id,o] of OPERATIONS) if(o.status==='success'||o.status==='completed'){dismissed.add(id);OPERATIONS.delete(id);}
    save();renderOperations();
  };
  window.renderOperations = () => {
    const all=[...OPERATIONS.values()].sort((a,b)=>(b.createdAt-a.createdAt)||(b.order-a.order));
    const active=all.filter(o=>o.status==='running').length;
    const failed=all.filter(o=>o.status==='failed').length;
    drawer.classList.toggle('hidden',!all.length);
    $('operationSummary').textContent=active+' active · '+failed+' failed';
    const rows=all.filter(o=>filter==='all'||(filter==='active'?o.status==='running':o.status==='failed'));
    const existing=new Map([...list.children].map(el=>[el.dataset.operationId,el]));
    for (const [index,o] of rows.entries()) {
      let el=existing.get(o.id);
      if(!el){el=document.createElement('article');el.dataset.operationId=o.id;el.className='operation-item stable-operation';}
      const pct=Math.max(0,Math.min(100,Number(o.progress)||0));
      const phase=o.phase||({running:'Working',success:'Completed',failed:'Failed'}[o.status]||o.status);
      const signature=JSON.stringify([o.title,o.status,pct,phase,o.lines,o.suggestion,o.actionLabel,o.logTarget,!!o.retry,expanded.has(o.id)]);
      if(el.dataset.signature!==signature){
        el.dataset.signature=signature;
        el.innerHTML='<div class="operation-row"><strong>'+esc(o.title)+'</strong><span class="operation-status '+esc(o.status)+'">'+esc(phase)+'</span></div>'+
          (o.status==='running'?'<div class="operation-progress-line"><progress max="100" value="'+pct+'" aria-label="Installation stage progress"></progress><span>'+pct+'%</span></div>':'')+
          '<div class="operation-meta">'+esc((o.lines||[]).slice(-1)[0]||'Queued')+'</div>'+
          (o.suggestion?'<div class="operation-suggestion">'+esc(o.suggestion)+'</div>':'')+
          '<div class="operation-actions"></div>';
        const actions=el.querySelector('.operation-actions');
        const button=(label,fn)=>{const b=document.createElement('button');b.className='btn btn-line btn-sm';b.textContent=label;b.onclick=fn;actions.appendChild(b);};
        if(o.lines?.length)button(expanded.has(o.id)?'Hide output':'Show output',()=>{expanded.has(o.id)?expanded.delete(o.id):expanded.add(o.id);renderOperations();});
        if(o.retry)button('Retry',()=>retryOperation(o.id));
        if(o.actionLabel)button(o.actionLabel,()=>o.action?.());
        if(o.logTarget)button('Logs',()=>o.logTarget==='installer'?openInstallerLogs():openLogs(o.logTarget));
        if(o.status!=='running')button('Dismiss',()=>dismissOperation(o.id));
        if(expanded.has(o.id)){const pre=document.createElement('pre');pre.className='operation-output';pre.textContent=(o.lines||[]).join('\n');el.appendChild(pre);}
      }
      if(list.children[index]!==el)list.insertBefore(el,list.children[index]||null);
      existing.delete(o.id);
    }
    for(const el of existing.values())el.remove();
    requestAnimationFrame(updateFloatingOffsets);
  };
  toolbar.addEventListener('click',e=>{
    const b=e.target.closest('button[data-filter]');if(!b)return;
    filter=b.dataset.filter;
    toolbar.querySelectorAll('[data-filter]').forEach(x=>x.setAttribute('aria-pressed',String(x===b)));
    renderOperations();
  });
  $('clearOperationHistory').onclick=clearCompletedOperations;
  async function pollJobs() {
    if(polling)return;
    polling=true;
    try{
      const jobs=await api('/api/jobs');
      let changed=false;
      const ids=new Set(jobs.map(j=>j.id));
      for(const j of jobs){
        if(dismissed.has(j.id))continue;
        const old=OPERATIONS.get(j.id);
        const status=j.status==='error'?'failed':j.status;
        if(!old||old.serverUpdated!==j.updated||old.status!==status){
          const o=old||{id:j.id,title:j.kind.replaceAll('-',' ')+' · '+j.integration_id,order:++seq};
          if(old?.status==='running'&&status!=='running')changed=true;
          Object.assign(o,{createdAt:j.created*1000,status,progress:j.progress??0,phase:j.phase,lines:j.lines||[],serverUpdated:j.updated});
          OPERATIONS.set(j.id,o);
        }
      }
      for(const id of new Set([...previousServerIds,...[...OPERATIONS.keys()].filter(x=>/^[a-f0-9]{12}$/.test(x))])){
        const o=OPERATIONS.get(id);
        if(o?.status==='running'&&!ids.has(id)&&Date.now()-o.createdAt>10000){o.status='failed';o.phase='Interrupted';o.lines=['Operation no longer exists on the server. Check container status.'];}
      }
      previousServerIds=ids;initialized=true;save();renderOperations();
      if(changed)refreshInstalledData(true);
    }catch(e){/* Retain the last known status during transient disconnections. */}
    finally{polling=false;}
  }
  window.followJob=(id,title)=>{
    addOperation(id,title);
    drawer.classList.remove('hidden');drawer.classList.add('open');
    drawer.querySelector('.operation-head')?.setAttribute('aria-expanded','true');
    pollJobs();
  };
  renderOperations();
  setInterval(pollJobs,1500);pollJobs();
})();