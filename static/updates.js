/* Dedicated integration updates tab. Shares installer state and operations. */
(() => {
  const box = $('updatesRows'), status = $('updatesCheckStatus'), refresh = $('refreshUpdatesBtn');
  let refreshing = false, refreshError = '', signature = '';
  const submitting = new Set(), queued = new Map();
  const excluded=new Set();
  const isBusy = id => submitting.has(id) || queued.has(id) || window.activeIntegrationJobs?.has(id);
  const candidates = () => INSTALLED.filter(it => UPDATES[it.id]?.update_available && UPDATES[it.id]?.latest_version);
  const policyLabel = it => {
    const policy = it.update_policy || {};
    const mode = policy.mode || (it.auto_update ? 'stable' : 'notify');
    return ({off:'Manual',notify:'Notify only',stable:'Automatic · stable',prerelease:'Automatic · all releases',scheduled:'Scheduled'})[mode] || 'Manual';
  };
  window.refreshIntegrationUpdates = async () => {
    if (refreshing) return;
    refreshing = true; refreshError = ''; renderUpdates();
    try {
      if (updatesRequest) await updatesRequest;
      await loadRegistry(true);
      await loadInstalled();
      await loadUpdates();
    } catch (e) { refreshError = e.message || 'Registry refresh failed'; }
    finally { refreshing = false; renderUpdates(); }
  };
  async function installUpdate(id, tag) {
    if (isBusy(id) || refreshing || updatesRequest || updatesError || refreshError || REGISTRY.stale || UPDATES[id]?.blocked) return;
    const it = INSTALLED.find(x => x.id === id);
    if (!it || UPDATES[id]?.latest_version !== tag || !UPDATES[id]?.update_available) return;
    submitting.add(id); renderUpdates();
    try {
      const decision = await uiConfirm({title:'Update integration',message:'Update '+(it.label || it.name || id)+' to '+fmtVer(tag)+'?',detail:'The integration container will be recreated. The existing configuration is retained, but the integration will briefly be unavailable.',confirmText:'Update',icon:'restart_alt'});
      if (!decision.confirmed) return;
      if (UPDATES[id]?.latest_version !== tag || !UPDATES[id]?.update_available || window.activeIntegrationJobs?.has(id)) {
        throw new Error('Update availability changed or an operation is already running. Review the current status.');
      }
      const result = await api('/api/instances/'+encodeURIComponent(id)+'/rebuild',{method:'POST',body:JSON.stringify({version:tag,preserve_selection:true})});
      queued.set(id,result.job_id);
      followJob(result.job_id,'Updating '+(it.label||id)+' to '+fmtVer(tag));
    } catch (e) {
      refreshError = e.message || 'Could not start update';
    } finally { submitting.delete(id); renderUpdates(); }
  }
  window.renderUpdates = () => {
    if (!box || !status) return;
    for (const [id, job] of queued) {
      const op = OPERATIONS.get(job);
      if (!op || op.status === 'running') continue;
      if (op.status === 'success' && UPDATES[id]?.update_available && INSTALLED.find(i=>i.id===id)?.version!==UPDATES[id]?.latest_version) {
        // Keep the action disabled until a fresh installed/update snapshot arrives.
        if (window.activeIntegrationJobs?.has(id) || updatesRequest) continue;
      }
      queued.delete(id);
    }
    const available = candidates();
    const unknown = INSTALLED.filter(it => !UPDATES[it.id]?.latest_version && !UPDATES[it.id]?.update_available).length;
    const checking = refreshing || !!updatesRequest || (!updatesCheckedAt && !!backendCache.updates?.refreshing);
    const warning = refreshError || updatesError || (REGISTRY.stale ? 'Registry data may be stale. Refresh before installing updates.' : '');
    const checked = updatesCheckedAt ? 'Last checked: '+new Date(updatesCheckedAt).toLocaleString() : 'Update versions have not been checked yet.';
    status.textContent = checking ? 'Checking for integration updates…' : (warning ? warning+' · '+checked : checked+(unknown?' · '+unknown+' instance'+(unknown===1?'':'s')+' without release information':''));
    status.classList.toggle('warn', !!warning);
    refresh.disabled = checking;
    const next = JSON.stringify([checking,warning,!!updatesCheckedAt,INSTALLED.length,unknown,[...excluded],available.map(it=>[it.id,it.label,it.name,it.version,it.status,UPDATES[it.id].latest_version,UPDATES[it.id].published_at,UPDATES[it.id].blocked_reason,policyLabel(it),isBusy(it.id)])]);
    if(typeof renderBatchToolbar==='function')renderBatchToolbar(available.filter(it=>!isBusy(it.id)&&!UPDATES[it.id]?.blocked),excluded,checking||!!warning);
    if (next === signature) return;
    signature=next; box.replaceChildren();
    if (!available.length) {
      const empty = document.createElement('div'); empty.className='empty';
      const title=document.createElement('h3'), detail=document.createElement('p');
      title.textContent=checking?'Checking for updates':warning?'Update availability could not be verified':!updatesCheckedAt?'Updates not checked':!INSTALLED.length?'No integrations installed':'No newer versions reported';
      detail.textContent=checking?'Checking installed versions against the integration registry.':warning?'Use Check for updates to retry.':!INSTALLED.length?'Install an integration from Browse first.':unknown?'Some integrations do not have release information.':'Available integration updates will appear here.';
      empty.append(title,detail);box.append(empty);return;
    }
    for (const it of available) {
      const update = UPDATES[it.id], row = document.createElement('article');
      row.className='row integration-row';
      const date=update.published_at?new Date(update.published_at):null;
      const published=date&&!Number.isNaN(date.getTime())?' · Released '+date.toLocaleDateString():'';
      row.innerHTML='<div class="integration-row-main"><div class="integration-row-state warning" aria-hidden="true"></div>'+
        '<div class="integration-row-content"><div class="integration-row-head"><span class="integration-row-title">'+esc(it.label||it.name||it.id)+'</span><span class="state-pill warn">Update available</span></div>'+
        '<div class="integration-row-sub">'+esc(it.id)+'</div><div class="integration-row-meta"><span><strong>'+esc(installedVersionLabel(it,update))+'</strong> <span class="update-version-arrow">→</span> <strong class="update-target">'+esc(fmtVer(update.latest_version))+'</strong></span><span>'+esc(policyLabel(it)+published)+'</span></div></div>'+
        '<div class="integration-row-actions"></div></div>';
      const actions=row.querySelector('.integration-row-actions');
      const button=(label,fn,primary=false,disabled=false)=>{const b=document.createElement('button');b.className='btn '+(primary?'btn-primary':'btn-line')+' btn-sm';b.textContent=label;b.disabled=disabled;b.onclick=fn;actions.appendChild(b);};
      const busy=isBusy(it.id);
      const select=document.createElement('label');select.className='p1-batch-select';const checkbox=document.createElement('input');checkbox.type='checkbox';checkbox.checked=!excluded.has(it.id);checkbox.disabled=busy||!!update.blocked;checkbox.setAttribute('aria-label','Select '+(it.label||it.id)+' for batch update');checkbox.onchange=()=>{checkbox.checked?excluded.delete(it.id):excluded.add(it.id);renderUpdates();};select.append(checkbox,document.createTextNode(' Select'));actions.prepend(select);
      if(!update.channel||update.channel==='release')button('Release notes',()=>openReleaseNotes(it.id,update.latest_version),false,false);
      button('Update controls',()=>openUpdateControls(it.id),false,busy);
      if(update.blocked){const note=document.createElement('span');note.className='hint';note.textContent=update.blocked_reason;actions.append(note);}
      button('Update settings',()=>openUpdatePolicy(it.id),false,busy);
      button('Change version',()=>openVersion(it.id),false,busy);
      button(busy?'Updating…':'Update',()=>installUpdate(it.id,update.latest_version),true,busy||checking||!!warning||!!update.blocked);
      box.appendChild(row);
    }
  };
  renderUpdates();
})();