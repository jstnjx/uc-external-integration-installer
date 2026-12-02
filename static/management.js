/* Shared management surfaces. */
(() => {
  const panel=document.createElement('section'); panel.id='managementBack';panel.className='workspace-panel';panel.dataset.workspacePanel='true';
  panel.innerHTML='<div class="workspace-view"><header><h2 id="managementTitle">Management</h2><button class="x" aria-label="Back" onclick="closeModal(\'managementBack\')">'+msIcon('arrow_back')+'</button></header><div class="body" id="managementContent"></div></div>';
  document.querySelector('main').appendChild(panel);
  const el=$('managementContent'), title=$('managementTitle');
  const endpoint=(iid,tail='')=>'/api/instances/'+encodeURIComponent(iid)+tail;
  const btn=(label,action,style='btn-line')=>{const b=document.createElement('button');b.className='btn '+style+' btn-sm';b.textContent=label;b.onclick=action;return b;};
  const cell=(label,value)=>'<div class="kv"><span class="k2">'+esc(label)+'</span><span class="v2">'+esc(value)+'</span></div>';
  const err=e=>toast(e.message,'bad');
  const instance=id=>INSTALLED.find(i=>i.id===id);
  const closeDetails=()=>{const d=$('instanceDetailsDialog');if(d?.open)d.close();};
  let generation=0;
  function show(name){closeDetails();title.textContent=name;showWorkspacePanel('managementBack');el.innerHTML='<p class="hint">Loading…</p>';return ++generation;}
  function active(gen){return generation===gen&&panel.classList.contains('show');}
  async function download(path,filename){
    const r=await fetch(path,{headers:headers()});if(!r.ok)throw Error('Download failed');
    const url=URL.createObjectURL(await r.blob()),a=document.createElement('a');a.href=url;a.download=filename;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
  }
  function section(name,html=''){const node=document.createElement('section');node.className='management-section';node.innerHTML='<h3>'+esc(name)+'</h3>'+html;el.append(node);return node;}
  function row(parent,primary,secondary=''){const node=document.createElement('div');node.className='management-row';node.innerHTML='<div><strong>'+esc(primary)+'</strong><div class="hint">'+esc(secondary)+'</div></div><div class="management-actions"></div>';parent.append(node);return node.lastElementChild;}
  async function action(path,body,label){const r=await api(path,{method:'POST',body:JSON.stringify(body||{})});if(r.job_id)followJob(r.job_id,label);return r;}
  function closePanelThen(fn){closeModal('managementBack');fn();}
  window.openManagementHome=async()=>{
    const gen=show('Home');
    await refreshInstalledData(true);
    if(!active(gen))return;
    el.innerHTML='';
    const overview=section('Integration overview','<div class="tiles">'+[['Installed',INSTALLED.length],['Running',INSTALLED.filter(i=>i.status==='running').length],['Updates',Object.values(UPDATES).filter(u=>u.update_available).length],['Remotes',(REMOTES.remotes||[]).length],['CPU usage',Object.values(STATS).reduce((a,b)=>a+(Number(b.cpu_pct)||0),0).toFixed(1)+'%'],['Memory',fmtBytes(Object.values(STATS).reduce((a,b)=>a+(Number(b.mem_used)||0),0))]].map(([k,v])=>'<div class="tile"><div class="tile-v">'+esc(v)+'</div><div class="tile-k">'+esc(k)+'</div></div>').join('')+'</div>');
    const links=section('Manage');
    for(const [label,fn] of [['Integration updates',openIntegrationUpdates],['Remote registration matrix',openRegistrationMatrix],['Monitoring',openManagementMonitoring],['Ports and storage',openPortsStorage],['Backups and settings',openManagementSettings],['Centralized logs',openCentralLogs],['Environment profiles',openEnvironmentProfiles],['Migration',()=>{closeModal('managementBack');openMigration();}]])links.append(btn(label,fn));
    const recent=section('Recent operations');
    try{const events=await api('/api/events?limit=12');if(active(gen))for(const e of events.events)row(recent,e.message,e.ts+' · '+e.kind);}catch(e){if(active(gen))err(e);}
  };
  window.openIntegrationUpdates=async()=>{
    const gen=show('Integration updates');
    await refreshInstalledData(true);if(!active(gen))return;
    el.innerHTML='';const available=section('Available updates'),current=section('Other instances');
    for(const i of INSTALLED){
      const u=UPDATES[i.id]||{}, target=u.latest_version;
      const actions=row(u.update_available?available:current,i.label||i.name,(u.installed_version||i.version||'unknown')+' → '+(target||'unknown')+' · '+(u.policy?.mode||i.update_policy?.mode||'manual'));
      actions.append(btn('Policy',()=>closePanelThen(()=>openUpdatePolicy(i.id))));
      if(u.update_available&&target){
        actions.append(btn('Changelog',async()=>{try{const notes=await api(endpoint(i.id,'/release-notes?tag='+encodeURIComponent(target)));const parent=actions.parentElement;let pre=parent.querySelector('pre');if(pre){pre.remove();return;}pre=document.createElement('pre');pre.className='management-notes';pre.textContent=notes.notes||'No release notes published.';parent.append(pre);}catch(e){err(e);}}));
        actions.append(btn('Ignore version',async()=>{try{await api(endpoint(i.id,'/metadata'),{method:'PATCH',body:JSON.stringify({ignored_versions:[...(i.ignored_versions||[]),target]})});openIntegrationUpdates();}catch(e){err(e);}}));
        actions.append(btn('Install '+target,async()=>{if(!confirm('Install '+target+' for '+i.label+'?'))return;try{await action(endpoint(i.id,'/rebuild'),{version:target},'Updating '+i.label);}catch(e){err(e);}},'btn-primary'));
      }
      actions.append(btn('History / rollback',()=>openInstanceHistory(i.id)));
    }
    if(!available.querySelector('.management-row'))available.append('No updates available.');
  };
  window.openInstanceHistory=async iid=>{
    const i=instance(iid),gen=show('Version history · '+(i?.label||iid));
    try{const snapshots=await api(endpoint(iid,'/snapshots'));if(!active(gen))return;el.innerHTML='';const list=section('Retained rollback snapshots','<p class="hint">Rollback restores the previous image and managed configuration and changes the update policy to notify-only.</p>');if(!snapshots.length)list.append('No snapshots yet. A snapshot is created before each replacement.');
      for(const s of snapshots){const actions=row(list,s.version||'unknown',s.created+' · '+s.reason+' · '+s.image);actions.append(btn('Rollback',async()=>{if(!confirm('Restore this image and configuration? Changes since the snapshot will be replaced.'))return;try{await action(endpoint(iid,'/snapshots/'+encodeURIComponent(s.id)+'/rollback'),{},'Rolling back '+iid);}catch(e){err(e);}},'btn-danger'));}
    }catch(e){if(active(gen))el.textContent=e.message;}
  };
  window.openInstanceMetadata=async iid=>{
    const i=instance(iid);if(!i)return;const gen=show('Instance settings · '+(i.label||iid));el.innerHTML='';
    const form=section('Display and organization','<div class="field"><label>Display name</label><input id="metaName" value="'+esc(i.label||i.name)+'"></div><div class="field"><label>Group</label><input id="metaGroup" value="'+esc(i.group||'')+'"></div><div class="field"><label>Tags (comma separated)</label><input id="metaTags" value="'+esc((i.tags||[]).join(', '))+'"></div>');
    const runtime=section('Runtime','<div class="field"><label>Web UI port (0 = none)</label><input type="number" min="0" max="65535" id="metaWeb" value="'+esc(i.web_ui_port||0)+'"><div class="hint" id="metaListeners"></div></div><label class="checkline"><input type="checkbox" id="metaHttps" '+(i.web_ui_https?'checked':'')+'> HTTPS Web UI</label><div class="field"><label>CPU limit (cores, 0 = unlimited)</label><input type="number" step=".1" min="0" id="metaCpu" value="'+esc(i.cpu_limit||0)+'"></div><div class="field"><label>Memory limit (MB, 0 = unlimited)</label><input type="number" min="0" id="metaMem" value="'+esc(i.memory_limit_mb||0)+'"><div class="hint">Resource limits apply when the container is rebuilt.</div></div>');
    const updates=section('Updates','<label class="checkline"><input type="checkbox" id="metaInherit" '+(i.inherit_update_policy?'checked':'')+'> Inherit global update policy</label><div class="field"><label>Ignored versions (comma separated)</label><input id="metaIgnored" value="'+esc((i.ignored_versions||[]).join(', '))+'"></div>');
    el.append(btn('Save',async()=>{try{await api(endpoint(iid,'/metadata'),{method:'PATCH',body:JSON.stringify({label:$('metaName').value,group:$('metaGroup').value,tags:$('metaTags').value.split(','),web_ui_port:Number($('metaWeb').value),web_ui_https:$('metaHttps').checked,cpu_limit:Number($('metaCpu').value),memory_limit_mb:Number($('metaMem').value),inherit_update_policy:$('metaInherit').checked,ignored_versions:$('metaIgnored').value.split(',')})});await loadInstalled();toast('Instance settings saved','ok');closeModal('managementBack');}catch(e){err(e);}},'btn-primary'));
    try{const l=await api(endpoint(iid,'/listeners'));if(active(gen))$('metaListeners').textContent=l.ports?'TCP listeners owned by this container: '+l.ports.join(', '):'Listener ownership unavailable';}catch{}
  };
  window.cloneManagedInstance=async iid=>{
    closeDetails();const i=instance(iid);if(!i)return;
    const gen=show('Clone · '+i.label);el.innerHTML='';
    section('Clone instance','<div class="field"><label>Port (0 = auto)</label><input id="clonePort" type="number" min="0" max="65535" value="0"></div><label class="checkline"><input type="checkbox" id="cloneData"> Copy managed configuration and data (source must be stopped)</label><p class="hint">Environment variables are copied. Configuration may contain device identities or credentials; verify the new instance before registering it.</p>');
    el.append(btn('Create clone',async()=>{try{await action(endpoint(iid,'/clone'),{port:Number($('clonePort').value)||null,copy_configuration:$('cloneData').checked},'Cloning '+i.label);closeModal('managementBack');}catch(e){err(e);}},'btn-primary'));
  };
  window.openRegistrationMatrix=async()=>{
    const gen=show('Remote registration matrix');try{
      const data=await api('/api/management/matrix');if(!active(gen))return;el.innerHTML='';
      const box=section('Registrations','<p class="hint">Conflicts are not automatically deleted. Unmanaged registrations may belong to a different host.</p>'),wrap=document.createElement('div');wrap.className='management-table-wrap';const table=document.createElement('table');table.className='management-table';table.innerHTML='<thead><tr><th>Instance</th>'+data.map(r=>'<th>'+esc(r.name)+'</th>').join('')+'</tr></thead><tbody></tbody>';wrap.append(table);box.append(wrap);
      for(const i of INSTALLED){const tr=document.createElement('tr');tr.innerHTML='<th>'+esc(i.label||i.name)+'</th>';for(const r of data){const td=document.createElement('td'),state=r.rows[i.id]||'unavailable';td.append(btn(state,async()=>{if(state==='unavailable')return;if(state==='conflict'){const repair=r.repairs?.[i.id];if(!repair||!confirm('Repair external URL on '+r.name+'?\n'+repair.observed_url+' → '+repair.expected_url+'\nExisting configured entities will not be deleted.'))return;try{await api('/api/remotes/'+encodeURIComponent(r.id)+'/repair-registration/'+encodeURIComponent(i.id),{method:'POST',body:JSON.stringify({confirmed:true,observed_url:repair.observed_url})});openRegistrationMatrix();}catch(e){err(e);}return;}if(!confirm((state==='registered'?'Unregister (may remove configured entities and references) ':'Register ')+i.label+' '+r.name+'?'))return;try{if(state==='registered')await unregisterIntegrationFromRemote(i.id,r.id);else await registerIntegration(i.id,r.id);openRegistrationMatrix();}catch(e){err(e);}},state==='registered'?'btn-primary':'btn-line'));td.firstChild.disabled=state==='unavailable'||(state==='conflict'&&!r.repairs?.[i.id]);tr.append(td);}table.tBodies[0].append(tr);}
      for(const r of data){const group=section(r.name+' · unmanaged drivers');if(r.error)group.append(r.error);else if(!r.unmanaged?.length)group.append('None');else for(const d of r.unmanaged)row(group,d.driver_id,'External registration not owned by this installer');group.append(btn('Configured entities',()=>openRemoteEntities(r.id,r.name)));}
    }catch(e){if(active(gen))el.textContent=e.message;}
  };
  window.openRemoteEntities=async(rid,name)=>{
    const gen=show('Configured entities · '+name);try{const data=await api('/api/management/remotes/'+encodeURIComponent(rid)+'/entities');if(!active(gen))return;el.innerHTML='';for(const i of data){const box=section(i.integration_id);for(const e of i.entities)row(box,e.entity_id,e.entity_type+' · '+(e.features||[]).join(', '));box.append(btn('Scan dependencies',async()=>{try{const result=await api('/api/remotes/'+encodeURIComponent(rid)+'/dependencies/'+encodeURIComponent(i.integration_id));if(!active(gen))return;const dep=document.createElement('div');dep.className='management-section';dep.innerHTML='<h4>Dependency scan</h4>';for(const x of result.usage)row(dep,x.label,x.path+' · '+x.entities.join(', '));for(const x of result.warnings)row(dep,'Unresolved',x);if(!result.usage.length&&!result.warnings.length)dep.append('No references found in supported configuration.');box.append(dep);}catch(e){err(e);}}));box.append(btn('Configure available entities',async()=>{try{const path='/api/remotes/'+encodeURIComponent(rid)+'/available-entities/'+encodeURIComponent(i.integration_id),available=await api(path);if(!active(gen))return;const picker=document.createElement('div');picker.className='management-section';picker.innerHTML='<h4>Available entities</h4>';for(const x of available){const label=document.createElement('label'),input=document.createElement('input');input.type='checkbox';input.value=x.entity_id;label.append(input,' '+x.entity_id+' · '+x.entity_type);label.style.display='block';picker.append(label);}picker.append(btn('Configure selected',async()=>{const ids=[...picker.querySelectorAll('input:checked')].map(e=>e.value);if(!ids.length)return;try{const result=await api(path,{method:'POST',body:JSON.stringify({entity_ids:ids})});toast('Configured '+result.configured.length+' entities','ok');openRemoteEntities(rid,name);}catch(e){err(e);}},'btn-primary'));box.append(picker);}catch(e){err(e);}}));}}catch(e){if(active(gen))el.textContent=e.message;}
  };
  function spark(values,max){
    const width=240,height=46, points=values.map((v,i)=>v==null?null:[i*width/Math.max(1,values.length-1),height-4-Math.max(0,Math.min(1,v/max))*(height-8)]);
    let d='',prev=false;for(const p of points){if(!p){prev=false;continue;}d+=(prev?'L':'M')+p[0].toFixed(1)+' '+p[1].toFixed(1)+' ';prev=true;}
    return '<svg viewBox="0 0 240 46" class="management-spark" role="img" aria-label="Sample history"><path d="'+d+'" stroke="currentColor" fill="none" stroke-width="1.5"/></svg>';
  }
  window.openManagementMonitoring=async(hours=24)=>{
    const gen=show('Monitoring');try{const history=await api('/api/management/history?hours='+hours);if(!active(gen))return;el.innerHTML='';const control=section('History','<p class="hint">Five-minute samples. Availability is the share of observed samples with a running container, not an end-to-end SLA.</p>');[24,168,720].forEach(h=>control.append(btn(h===24?'24 hours':h===168?'7 days':'30 days',()=>openManagementMonitoring(h))));for(const i of INSTALLED){const samples=history.map(r=>r.instances[i.id]).filter(Boolean);const cpu=samples.map(r=>r.cpu_pct),mem=samples.map(r=>r.mem_used);const n=samples.length,up=n?(100*samples.filter(r=>r.status==='running').length/n).toFixed(1)+'%':'—';const box=section(i.label||i.id,'<div class="det-grid">'+cell('Observed running',up)+cell('Samples',n)+cell('CPU latest',cpu.at(-1)==null?'—':cpu.at(-1)+'%')+cell('Memory latest',mem.at(-1)==null?'—':fmtBytes(mem.at(-1)))+'</div><div class="management-charts"><div><span class="hint">CPU</span>'+spark(cpu,Math.max(100,...cpu.filter(v=>v!=null)))+'</div><div><span class="hint">Memory</span>'+spark(mem,Math.max(1,...mem.filter(v=>v!=null)))+'</div></div>');}}catch(e){if(active(gen))el.textContent=e.message;}
  };
  window.openPortsStorage=async()=>{
    const gen=show('Ports and storage');try{const [ports,storage]=await Promise.all([api('/api/management/ports'),api('/api/management/storage')]);if(!active(gen))return;el.innerHTML='';const p=section('Port allocation');for(const x of ports)row(p,x.label,'Driver '+x.driver_port+' · Web UI '+(x.web_ui_port||'not configured')).append(btn('Settings',()=>openInstanceMetadata(x.instance)));const d=section('Storage','<div class="det-grid">'+cell('Disk free',fmtBytes(storage.free))+cell('Disk used',fmtBytes(storage.used))+'</div>');for(const [k,v] of Object.entries(storage.directories))row(d,k,fmtBytes(v));if(storage.docker)for(const [k,v] of Object.entries(storage.docker))row(d,k,k.endsWith('bytes')?fmtBytes(v):v);}catch(e){if(active(gen))el.textContent=e.message;}
  };
  window.openCentralLogs=async()=>{
    const gen=show('Centralized logs');el.innerHTML='';const filters=section('Search integration logs','<div class="field"><label>Search text</label><input id="centralQuery" placeholder="Error, integration message…"></div><div class="field"><label>Lines per integration</label><input id="centralTail" type="number" min="1" max="500" value="100"></div>');const out=section('Results');const search=async()=>{try{const rows=await api('/api/management/logs?query='+encodeURIComponent($('centralQuery').value)+'&tail='+Number($('centralTail').value));if(!active(gen))return;out.innerHTML='<h3>Results · '+rows.length+'</h3>';const pre=document.createElement('pre');pre.className='management-notes';pre.textContent=rows.map(x=>x.instance+' · '+x.line).join('\n');out.append(pre);}catch(e){err(e);}};filters.append(btn('Search',search,'btn-primary'));search();
  };
  window.openManagementSettings=async()=>{
    const gen=show('Update and backup settings');try{const [data,backups]=await Promise.all([api('/api/management/settings'),api('/api/management/backups')]);if(!active(gen))return;el.innerHTML='';const form=section('Global defaults','<div class="field"><label>Default update policy (instances may opt in)</label><select id="managePolicy">'+['off','notify','stable','prerelease'].map(v=>'<option '+(data.default_policy===v?'selected':'')+'>'+v+'</option>').join('')+'</select></div><label class="checkline"><input id="manageGuard" type="checkbox" '+(data.activity_guard?'checked':'')+'> Defer automatic updates when a Remote activity depends on the integration or Remote status cannot be checked</label><label class="checkline"><input id="manageStaged" type="checkbox" '+(data.staged_rollouts?'checked':'')+'> Stage automatic updates across sibling instances</label><div class="field"><label>Snapshot retention (per instance)</label><input id="manageKeep" type="number" min="1" max="50" value="'+data.snapshot_retention+'"></div><div class="field"><label>Online backup interval in hours (0 = disabled)</label><input id="manageBackup" type="number" min="0" max="720" value="'+data.scheduled_backup_hours+'"><div class="hint">Online backups are best-effort; cold pre-update snapshots are separate.</div></div>');form.append(btn('Save',async()=>{try{await api('/api/management/settings',{method:'PUT',body:JSON.stringify({default_policy:$('managePolicy').value,activity_guard:$('manageGuard').checked,staged_rollouts:$('manageStaged').checked,snapshot_retention:Number($('manageKeep').value),scheduled_backup_hours:Number($('manageBackup').value)})});toast('Settings saved','ok');}catch(e){err(e);}},'btn-primary'));const list=section('Scheduled backups');for(const b of backups)row(list,b.name,fmtBytes(b.size)).append(btn('Download',()=>download('/api/management/backups/'+encodeURIComponent(b.name),b.name).catch(err)));if(!backups.length)list.append('No scheduled backups yet.');}catch(e){if(active(gen))el.textContent=e.message;}
  };
  window.openEnvironmentProfiles=async()=>{
    const gen=show('Environment profiles');try{const data=await api('/api/management/environment-profiles');if(!active(gen))return;el.innerHTML='';const form=section('Create or replace profile','<div class="field"><label>Profile name</label><input id="envProfileName"></div><div class="field"><label>Environment variables (JSON object)</label><textarea id="envProfileJson" rows="5" placeholder=\'{"VARIABLE":"value"}\'></textarea><p class="hint">Values are stored privately and are never returned by the profile list.</p></div>');form.append(btn('Save',async()=>{try{await api('/api/management/environment-profiles',{method:'POST',body:JSON.stringify({name:$('envProfileName').value,env:JSON.parse($('envProfileJson').value)})});openEnvironmentProfiles();}catch(e){err(e);}},'btn-primary'));const list=section('Profiles');for(const p of data){const a=row(list,p.name,p.keys.join(', '));const select=document.createElement('select');select.innerHTML=INSTALLED.map(i=>'<option value="'+esc(i.id)+'">'+esc(i.label)+'</option>').join('');a.append(select,btn('Apply',async()=>{if(!confirm('Merge profile variables and recreate this instance?'))return;try{await action(endpoint(select.value,'/environment-profiles/'+encodeURIComponent(p.name)),{},'Applying '+p.name);}catch(e){err(e);}}),btn('Delete',async()=>{if(!confirm('Delete environment profile?'))return;try{await api('/api/management/environment-profiles/'+encodeURIComponent(p.name),{method:'DELETE'});openEnvironmentProfiles();}catch(e){err(e);}},'btn-danger'));}}catch(e){if(active(gen))el.textContent=e.message;}
  };
  // Actual shared details renderer with tabs; existing management actions retain
  // their handlers. Preserve selected tab across list refreshes.
  const tabs=new Map(), oldDetails=window.detailsHtml;
  window.detailsHtml=it=>{
    const node=document.createElement('div');node.innerHTML=oldDetails(it);
    const root=node.querySelector('.details-sections');if(!root)return node.innerHTML;
    const sections=[...root.querySelectorAll(':scope > section')];
    const labels=['Overview','Configuration','Remotes','Management'];
    const nav=document.createElement('div');nav.className='management-tabs';nav.setAttribute('role','tablist');
    sections.forEach((s,i)=>{s.dataset.detailTab=String(i);s.hidden=i!==(tabs.get(it.id)||0);const b=btn(labels[i]||'Details',null);b.dataset.detailSwitch=String(i);b.setAttribute('role','tab');b.setAttribute('aria-selected',String(!s.hidden));nav.append(b);});
    root.prepend(nav);
    const extra=document.createElement('div');extra.className='management-actions';
    for(const [label,fn] of [['Instance settings','openInstanceMetadata'],['Clone','cloneManagedInstance'],['Version history / rollback','openInstanceHistory']]){const b=btn(label,null);b.dataset.detailAction=fn;b.dataset.instance=it.id;extra.append(b);}
    if(it.web_ui_port){const b=btn('Open Web UI',null);b.dataset.webUi=it.web_ui_port;b.dataset.https=String(!!it.web_ui_https);extra.append(b);}
    sections[3]?.append(extra);
    root.dataset.detailInstance=it.id;return node.innerHTML;
  };
  document.addEventListener('click',e=>{
    const b=e.target.closest('[data-detail-switch],[data-detail-action],[data-web-ui]');
    if(!b)return;const root=b.closest('.details-sections');if(!root)return;e.stopPropagation();
    if(b.dataset.detailSwitch!==undefined){const t=Number(b.dataset.detailSwitch);tabs.set(root.dataset.detailInstance,t);root.querySelectorAll('[data-detail-tab]').forEach(x=>x.hidden=Number(x.dataset.detailTab)!==t);root.querySelectorAll('[data-detail-switch]').forEach(x=>x.setAttribute('aria-selected',String(x===b)));}
    if(b.dataset.detailAction){closeDetails();window[b.dataset.detailAction](b.dataset.instance);}
    if(b.dataset.webUi){const url=new URL(location.href);url.protocol=b.dataset.https==='true'?'https:':'http:';url.port=b.dataset.webUi;url.pathname='/';url.search='';url.hash='';window.open(url.href,'_blank','noopener');}
  });
  const originalRender=window.renderInstalled;
  const groupMode=document.createElement('select');groupMode.className='filter';groupMode.innerHTML='<option value="">No grouping</option><option value="group">Group by custom group</option><option value="tag">Group by first tag</option>';groupMode.value=localStorage.getItem('uc_group_mode')||'';$('installedSort').after(groupMode);
  const collapsed=new Set(JSON.parse(localStorage.getItem('uc_collapsed_groups')||'[]'));
  groupMode.onchange=()=>{localStorage.setItem('uc_group_mode',groupMode.value);renderInstalled();};
  window.renderInstalled=()=>{
    originalRender();
    const box=$('installedRows'),rows=[...box.querySelectorAll(':scope > .integration-row')];
    if(!groupMode.value||!rows.length)return;
    const grid=box.classList.contains('installed-card-grid'),groups=new Map();
    for(const r of rows){const i=instance(r.dataset.instanceId),g=(groupMode.value==='group'?i?.group:i?.tags?.[0])||'Ungrouped';if(!groups.has(g))groups.set(g,[]);groups.get(g).push(r);}
    box.className='management-groups';
    for(const [name,items] of groups){const section=document.createElement('section');section.className='management-group';const head=btn(name+' · '+items.length,()=>{collapsed.has(name)?collapsed.delete(name):collapsed.add(name);localStorage.setItem('uc_collapsed_groups',JSON.stringify([...collapsed]));renderInstalled();});head.className='management-group-head';head.setAttribute('aria-expanded',String(!collapsed.has(name)));section.append(head);const inner=document.createElement('div');inner.className=grid?'rows installed-card-grid':'rows installed-list';inner.hidden=collapsed.has(name);inner.append(...items);section.append(inner);box.append(section);}
  };
  const nav=document.querySelector('.workspace-nav .tabs');
  if(nav){for(const [label,fn] of [['Home',openManagementHome],['Updates',openIntegrationUpdates]]){const b=btn(label,fn);b.className='tab';nav.prepend(b);}}
  const header=document.querySelector('.header-actions');if(header){const b=btn('Matrix',openRegistrationMatrix);b.className='nav-action';header.append(b);}
  renderInstalled();
})();