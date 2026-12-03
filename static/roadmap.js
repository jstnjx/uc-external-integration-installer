/* Remaining roadmap: deployment management, search, personalization and live state. */
(() => {
  'use strict';
  const E=id=>document.getElementById(id),enc=encodeURIComponent;
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!=null)n.textContent=String(text);if(cls)n.className=cls;return n;};
  const p=(text,cls='hint')=>el('p',text,cls);
  const btn=(text,action,style='line')=>{const b=el('button',text,'btn btn-'+style+' btn-sm');b.type='button';b.onclick=action;return b;};
  const inst=id=>INSTALLED.find(i=>i.id===id);
  const name=id=>inst(id)?.label||inst(id)?.name||id;
  const endpoint=(id,action)=>'/api/instances/'+enc(id)+'/'+action;
  const json=(method,data)=>({method,body:JSON.stringify(data),timeout:90000});
  const read=(key,fallback)=>{try{return JSON.parse(localStorage.getItem(key))??fallback;}catch{return fallback;}};
  const write=(key,value)=>{try{localStorage.setItem(key,JSON.stringify(value));}catch{}};
  const modal=(title,subtitle='')=>InstallerUI.modal(title,subtitle);
  function field(root,title,node,hint=''){
    node.setAttribute('aria-label',title);const label=el('label',null,'p1-field');label.append(el('span',title),node);if(hint)label.append(p(hint));root.append(label);return node;
  }
  function input(root,title,value='',type='text',hint=''){
    const node=el('input');node.type=type;node.value=value??'';return field(root,title,node,hint);
  }
  function textarea(root,title,value='',hint=''){
    const node=el('textarea');node.rows=5;node.value=value;node.spellcheck=false;return field(root,title,node,hint);
  }
  function select(root,title,options,value=''){
    const node=el('select');for(const opt of options){const o=el('option',Array.isArray(opt)?opt[1]:opt);o.value=Array.isArray(opt)?opt[0]:opt;node.append(o);}node.value=value;return field(root,title,node);
  }
  function check(root,title,value=false){const label=el('label',null,'p1-choice'),node=el('input');node.type='checkbox';node.checked=value;node.setAttribute('aria-label',title);label.append(node,el('span',title));root.append(label);return node;}
  function perform(m,title,fn,style='primary'){
    const b=btn(title,async()=>{b.disabled=true;m.close.disabled=true;const old=m.body.querySelector('.roadmap-error');old?.remove();
      try{await fn();}catch(e){m.body.append(p(e.message,'p1-warning roadmap-error'));}
      finally{if(m.d.open){b.disabled=false;m.close.disabled=false;}}},style);m.foot.append(b);return b;
  }
  async function load(m,path){const status=p('Loading…');m.body.append(status);try{const data=await api(path,{timeout:90000});status.remove();return data;}catch(e){status.textContent=e.message;throw e;}}
  async function download(path,filename){
    const r=await fetch(path,{headers:headers()});if(!r.ok)throw Error('Download failed (HTTP '+r.status+')');
    const blob=await r.blob(),url=URL.createObjectURL(blob),a=el('a');a.href=url;a.download=filename;a.click();setTimeout(()=>URL.revokeObjectURL(url),2000);
  }
  function done(m,result,title){m.d.close();followJob(result.job_id,title);}
  // Compatibility is integrated in the install wizard. Additional instance duplication.
  window.openDuplicateInstance=id=>{
    const m=modal('Duplicate integration instance',name(id)),item=inst(id);
    m.body.append(p('Creates a new independent container, port and driver ID. No Remote registration is copied. Stop the source first if you need to copy its configuration.'));
    const port=input(m.body,'New port (blank = automatic)','','number');port.min=1;port.max=65535;
    const config=check(m.body,'Copy configuration files (may contain device identity and credentials)');
    const env=check(m.body,'Copy environment variables (including credentials)');
    const version=check(m.body,'Copy installed version and version selection',true);
    const policy=check(m.body,'Copy update policy and channel controls');
    if(item&&['running','restarting','paused'].includes(item.status))m.body.append(p('Source currently running. Stop it before copying configuration.'));
    perform(m,'Duplicate',async()=>{const r=await api(endpoint(id,'duplicate'),json('POST',{port:port.value?Number(port.value):null,copy_config:config.checked,copy_environment:env.checked,copy_version:version.checked,copy_policy:policy.checked}));done(m,r,'Duplicating '+name(id));});
  };
  function keyValueRows(root,initial,columns,defaults){
    const list=el('div',null,'p2-list-editor');root.append(list);
    function add(row){
      const item=el('div',null,'p2-editor-row'),fields={};
      for(const col of columns)fields[col.key]=col.check?check(item,col.label,!!row[col.key]):input(item,col.label,row[col.key]||'');
      item.append(btn('Remove',()=>item.remove(),'line'));item.fields=fields;list.append(item);
    }
    initial.forEach(add);root.append(btn('Add',()=>add({...defaults})));
    return ()=>[...list.children].map(row=>Object.fromEntries(columns.map(col=>[col.key,col.check?row.fields[col.key].checked:row.fields[col.key].value])));
  }
  window.openBuildProfile=async(id,integrationId=null)=>{
    const iid=integrationId||inst(id)?.integration_id||id,m=modal('Custom build profile',name(id)+' · '+iid);
    let data;try{data=await load(m,'/api/integrations/'+enc(iid)+'/build-profile');}catch{return;}
    if(!m.d.open)return;
    const s=data.settings||{};
    m.body.append(p('Shared by future installations and rebuilds of this integration. Existing containers are unchanged until rebuilt. Do not enter credentials in build arguments.'));
    const source=input(m.body,'Source subdirectory',s.source_subdir||'','text','Relative to repository root');
    const dockerfile=input(m.body,'Dockerfile override',s.dockerfile||'','text','Relative to source subdirectory');
    const argsSection=InstallerUI.disclose('Build arguments',m.body,Object.keys(s.build_args||{}).length>0);
    const args=keyValueRows(argsSection,Object.entries(s.build_args||{}).map(([name,value])=>({name,value})),[{key:'name',label:'Argument'},{key:'value',label:'Value'}],{name:'',value:''});
    const command=textarea(m.body,'Runtime command arguments (one per line)',(s.command||[]).join('\n'),'Leave empty for the repository default. Each line is a separate argument.');
    const platform=select(m.body,'Platform',[['','Host default'],'linux/amd64','linux/arm64','linux/arm/v7'],s.platform||'');
    const mountsSection=InstallerUI.disclose('Persistent volumes',m.body,!!s.mounts?.length);
    const mounts=keyValueRows(mountsSection,s.mounts||[],[{key:'name',label:'Storage name'},{key:'target',label:'Container path'},{key:'read_only',label:'Read-only',check:true}],{name:'data',target:'/data',read_only:false});
    const force=check(m.body,'Force source build instead of prebuilt image',!!s.force_source);
    perform(m,'Save build profile',async()=>{await api('/api/integrations/'+enc(iid)+'/build-profile',json('PUT',{settings:{source_subdir:source.value.trim(),dockerfile:dockerfile.value.trim(),build_args:Object.fromEntries(args().filter(row=>row.name).map(row=>[row.name,row.value])),command:command.value.split('\n').filter(Boolean),platform:platform.value,mounts:mounts(),force_source:force.checked}}));m.d.close();toast('Build profile saved','ok');});
  };
  window.openDeploymentHistory=async id=>{
    const m=modal('Deployment history and rollback',name(id));let data;
    try{data=await load(m,endpoint(id,'deployment-history'));}catch{return;}
    if(!m.d.open)return;
    const active=el('section',null,'p2-section');active.append(el('h3','Active deployment'),p('Version: '+(data.active.version||'unknown')),p('Image: '+(data.active.image_id||'unknown'),'mono'),p('Source commit: '+(data.active.source_commit||'not recorded'),'mono'));m.body.append(active);
    m.body.append(p('The five newest retained data snapshots can be paired with exact image IDs. Rollback restores the historical image, configuration and runtime data while retaining the current integration port. Older archived records may no longer be restorable.'));
    for(const row of data.history||[]){
      const card=el('section',null,'p2-section');card.append(el('h3',row.version||'Unknown version'),p(new Date(row.created_at*1000).toLocaleString()),p('Image: '+(row.image_id||'unavailable'),'mono'),p('Source commit: '+(row.source_commit||'not recorded'),'mono'),p((row.image_available?'Image retained':'Image unavailable')+' · '+(row.snapshot_available?'Data snapshot retained':'Archived metadata only')));
      if(row.rollback_available){const ack=check(card,'Restore this image and replace current configuration/runtime data');const b=btn('Roll back',async()=>{if(!ack.checked)return;b.disabled=true;try{const r=await api(endpoint(id,'deployment-history/'+enc(row.snapshot)+'/rollback'),{method:'POST',timeout:90000});done(m,r,'Rolling back '+name(id));}catch(e){card.append(p(e.message,'p1-warning'));b.disabled=false;}},'danger');b.disabled=true;ack.onchange=()=>b.disabled=!ack.checked;card.append(b);}
      m.body.append(card);
    }
    if(!data.history?.length)m.body.append(p('No recorded previous deployments yet.'));
  };
  window.openUpdateControls=async id=>{
    const m=modal('Update settings',name(id));let data;try{data=await load(m,endpoint(id,'update-controls'));}catch{return;}
    if(!m.d.open)return;
    const policy=inst(id)?.update_policy||{mode:inst(id)?.auto_update?'stable':'off'};
    const mode=select(m.body,'Automatic updates',[['off','Manual only'],['notify','Notify only'],['stable','Install stable releases'],['prerelease','Install stable and pre-releases'],['scheduled','Scheduled stable updates']],policy.mode||'off');
    const schedule=el('div');m.body.append(schedule);
    const delay=input(schedule,'Delay after release (days)',policy.delay_days||0,'number');delay.min=0;delay.max=365;
    const maintenance=input(schedule,'Maintenance window',policy.maintenance_window||'','text','HH:MM-HH:MM, 24-hour time');
    const s=data.settings||{},channel=select(m.body,'Update channel',[['release','Registry releases (policy determines stable/pre-release)'],['branch','GitHub branch'],['commit','Exact Git commit'],['image','Custom Docker image tag']],s.channel||'release');
    const ref=input(m.body,'Git branch or full commit SHA',s.ref||''),image=input(m.body,'Docker image with explicit tag',s.image||'','text','Example: ghcr.io/owner/integration:nightly');
    const exclusions=InstallerUI.disclose('Exclusions and postponement',m.body,!!(s.skip?.length||s.postpone_until||s.suspended));
    const skip=textarea(exclusions,'Excluded versions or target digests (one per line)',(s.skip||[]).join('\n'));
    const target=UPDATES[id]?.latest_version;
    if(target)exclusions.append(btn('Exclude current target '+String(target).slice(0,20),()=>{const rows=skip.value.split('\n').filter(Boolean);if(!rows.includes(target))rows.push(target);skip.value=rows.join('\n');}));
    const until=input(exclusions,'Postpone until',s.postpone_until?localDate(s.postpone_until):'','datetime-local');
    const suspended=check(exclusions,'Temporarily suspend automatic updates',!!s.suspended);
    function sync(){ref.disabled=!['branch','commit'].includes(channel.value);ref.closest('label').hidden=ref.disabled;image.disabled=channel.value!=='image';image.closest('label').hidden=image.disabled;schedule.hidden=mode.value!=='scheduled';}
    channel.onchange=mode.onchange=sync;sync();
    m.body.append(p('Branches and image tags track immutable commit or image digests. Manual version changes remain available from the instance.'));
    perform(m,'Save controls',async()=>{const chosen={mode:mode.value,delay_days:mode.value==='scheduled'?Number(delay.value):0,maintenance_window:mode.value==='scheduled'?maintenance.value.trim():''};if(chosen.mode==='scheduled'&&!/^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$/.test(chosen.maintenance_window))throw Error('Enter a maintenance window in HH:MM-HH:MM format');await api(endpoint(id,'update-controls'),json('PUT',{settings:{channel:channel.value,ref:ref.disabled?'':ref.value.trim(),image:image.disabled?'':image.value.trim(),skip:skip.value.split('\n').map(x=>x.trim()).filter(Boolean),postpone_until:until.value?new Date(until.value).toISOString():'',suspended:suspended.checked},policy:chosen}));m.d.close();await refreshInstalledData(true);toast('Update settings saved','ok');});
  };
  window.openUpdatePolicy=window.openUpdateControls;
  function localDate(value){const d=new Date(value);if(!Number.isFinite(d.getTime()))return '';return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,16);}
  // Unmatched registration review is deliberately never automatic deletion.
  let unmatchedBusy=false;
  window.loadUnmatchedRegistrations=async()=>{
    const root=E('unmatchedRegistrations');if(!root||unmatchedBusy)return;unmatchedBusy=true;
    try{
      const data=await api('/api/registration-repair');root.replaceChildren();if(E('unmatchedCount'))E('unmatchedCount').textContent=(data.unmatched||[]).length?String(data.unmatched.length):'';
      for(const row of data.unmatched||[]){
        const card=el('article',null,'p2-backup-row'),info=el('div');
        info.append(el('strong',row.driver_id),p(row.remote_name+' · '+(row.driver_state||'unknown')+(row.stale?' · Cached':'')),p(row.driver_url||'Unknown endpoint','mono'));card.append(info);
        const b=btn('Review removal',()=>reviewUnmatched(row),'danger');b.disabled=row.stale;card.append(b);root.append(card);
      }
      if(!root.children.length)root.append(p('No unmatched external registrations in the current snapshot.'));
    }catch(e){root.replaceChildren(p(e.message,'p1-warning'));}finally{unmatchedBusy=false;}
  };
  async function reviewUnmatched(row){
    const m=modal('Review unmatched registration',row.driver_id+' · '+row.remote_name);
    m.body.append(p('This driver may belong to another integration host. Only remove it if you have verified it is no longer needed.'));
    const prefix='/api/remotes/'+enc(row.remote_id)+'/drivers/'+enc(row.driver_id);
    try{
      const report=await load(m,prefix+'/dependencies');
      m.body.append(p(report.reference_count+' known references · '+(report.complete?'Scan completed':'Scan incomplete')));
      for(const r of report.remotes||[])for(const dep of r.references||[])m.body.append(p(dep.section+' · '+dep.name+' · '+dep.entity_id));
    }catch{m.body.append(p('Dependency scan unavailable. Existing references may remain.','p1-warning'));}
    if(!m.d.open)return;
    const ack=check(m.body,'I reviewed ownership and dependencies and explicitly authorize unregistration');
    const b=perform(m,'Unregister external driver',async()=>{if(!ack.checked)throw Error('Confirm ownership and dependencies first');await api(prefix+'/remove-unmatched',json('POST',{registration_etag:row.registration_etag,acknowledge_dependencies:true}));m.d.close();await loadRegistrationMatrix(true);await loadUnmatchedRegistrations();},'danger');b.disabled=true;ack.onchange=()=>b.disabled=!ack.checked;
  }
  window.openSupportBundle=id=>{
    const m=modal('Download support bundle',id?name(id):'All installed integrations');
    m.body.append(p('Includes version information, container metadata, registration and runtime diagnostics, and operation history. Configuration files and environment values are excluded. Known credentials are redacted; review the archive before sharing.'));
    const logs=check(m.body,'Include recent integration logs and operation messages (may contain unrecognized sensitive data)');
    perform(m,'Download ZIP',async()=>{await download('/api/support-bundle?include_logs='+logs.checked+(id?'&instance_id='+enc(id):''),'uc-support'+(id?'-'+id:'')+'.zip');m.d.close();});
  };
  // Presentation and local view preferences.
  window.openInstancePresentation=id=>{
    const item=inst(id),s=item?.presentation||{},m=modal('Instance name, icon and organization',name(id));
    const label=input(m.body,'Display name (blank = default)',s.label||''),icon=input(m.body,'Icon (emoji or short text)',s.icon||''),group=input(m.body,'Group',s.group||''),tags=input(m.body,'Tags (comma-separated)',(s.tags||[]).join(', '));
    m.body.append(p('Presentation changes do not modify the driver identifier, Remote entities or container name.'));
    perform(m,'Save presentation',async()=>{const result=await api(endpoint(id,'presentation'),json('PUT',{settings:{label:label.value,icon:icon.value,group:group.value,tags:tags.value.split(',').map(t=>t.trim()).filter(Boolean)}}));if(item){item.presentation=result.settings;item.label=result.label;}m.d.close();renderInstalled();await refreshInstalledData(false);});
  };
  const filterIds=['installedSearch','statusFilter','healthFilter','registrationFilter','updateFilter','installedSort','instanceGroupFilter','instanceTagFilter'];
  const columns=['version','identity','registrations','port','cpu','memory','uptime'];
  let prefs=read('uc_list_preferences',{density:'comfortable',columns:columns.slice()});
  if(!Array.isArray(prefs.columns))prefs.columns=columns.slice();
  function syncOrganization(){
    for(const [id,key,label] of [['instanceGroupFilter','group','All groups'],['instanceTagFilter','tags','All tags']]){
      const root=E(id);if(!root)return;
      const values=[...new Set(INSTALLED.flatMap(i=>key==='tags'?i.presentation?.tags||[]:[i.presentation?.group||'']).filter(Boolean))].sort();
      const saved=read('uc_installed_view',{}),prior=root.value||(!root.dataset.initialized?saved[id]:'');
      const sig=JSON.stringify(values);if(root.dataset.signature!==sig){root.dataset.signature=sig;root.replaceChildren(el('option',label));root.firstChild.value='';for(const val of values){const o=el('option',val);o.value=val;root.append(o);}root.value=values.includes(prior)?prior:'';}root.dataset.initialized='1';
    }
  }
  function decorateRows(){
    const root=E('installedRows');if(!root)return;root.classList.toggle('roadmap-compact',prefs.density==='compact');
    for(const row of root.querySelectorAll('.integration-row[data-instance-id]')){
      const item=inst(row.dataset.instanceId);if(!item)continue;const pres=item.presentation||{};
      const title=row.querySelector('.integration-row-title');
      if(title&&pres.icon&&!title.querySelector('.roadmap-icon'))title.prepend(el('span',pres.icon+' ','roadmap-icon'));
      const sub=row.querySelector('.integration-row-sub');
      if(sub&&!sub.querySelector('.roadmap-tags')&&(pres.group||pres.tags?.length)){const tags=el('span',null,'roadmap-tags');for(const val of [pres.group,...(pres.tags||[])].filter(Boolean))tags.append(el('span',val,'state-pill'));sub.after(tags);}
      if(root.classList.contains('installed-list')){
        for(const [key,selector] of [['version','.version-state'],['identity','.integration-row-sub'],['registrations','.state-group']]){const n=row.querySelector(selector);if(n)n.classList.toggle('roadmap-column-hidden',!prefs.columns.includes(key));}
        for(const [i,key] of ['port','cpu','memory','uptime'].entries()){const n=row.querySelector('.integration-row-meta')?.children[i];if(n)n.classList.toggle('roadmap-column-hidden',!prefs.columns.includes(key));}
      }
    }
  }
  const baseRender=window.renderInstalled;
  window.renderInstalled=function(...args){syncOrganization();const value=baseRender.apply(this,args);decorateRows();filterCount();return value;};
  window.openListPreferences=()=>{
    const m=modal('Installed display options','Saved in this browser');
    const density=select(m.body,'Display density',[['comfortable','Comfortable'],['compact','Compact']],prefs.density);
    const settings=columns.map(key=>[key,check(m.body,'Show '+key,prefs.columns.includes(key))]);
    perform(m,'Apply display options',async()=>{prefs={density:density.value,columns:settings.filter(([,c])=>c.checked).map(([k])=>k)};write('uc_list_preferences',prefs);m.d.close();renderInstalled();});
  };
  let presets=read('uc_filter_presets',{});if(!presets||Array.isArray(presets)||typeof presets!=='object')presets={};
  function renderPresets(){const root=E('filterPresets'),current=root.value;root.replaceChildren(el('option','Saved filters'));root.firstChild.value='';for(const key of Object.keys(presets).sort()){const o=el('option',key);o.value=key;root.append(o);}root.value=Object.hasOwn(presets,current)?current:'';}
  window.saveFilterPreset=async()=>{
    const m=modal('Save filtering preset','Saved in this browser'),title=input(m.body,'Preset name');
    perform(m,'Save preset',async()=>{const key=title.value.trim();if(!key||key.length>80||['__proto__','prototype','constructor'].includes(key))throw Error('Enter a valid preset name');if(Object.keys(presets).length>=50&&!Object.hasOwn(presets,key))throw Error('Maximum 50 presets');presets[key]=Object.fromEntries(filterIds.map(id=>[id,E(id)?.value||'']));write('uc_filter_presets',presets);renderPresets();E('filterPresets').value=key;m.d.close();});
  };
  window.applyFilterPreset=key=>{if(!Object.hasOwn(presets,key))return;for(const id of filterIds){const root=E(id);if(root)root.value=presets[key][id]||'';}renderInstalled();saveInstalledView();};
  window.deleteFilterPreset=async()=>{const key=E('filterPresets').value;if(!Object.hasOwn(presets,key))return;const m=modal('Delete filter preset',key);perform(m,'Delete preset',async()=>{delete presets[key];write('uc_filter_presets',presets);renderPresets();m.d.close();},'danger');};
  // Keep the existing route buttons/IDs, but group them by task.
  function groupNavigation(){
    const tabs=document.querySelector('.workspace-nav .tabs');if(!tabs||tabs.dataset.grouped)return;tabs.dataset.grouped='1';tabs.classList.add('roadmap-nav-groups');
    const groups=[['Integrations',['tabInstalledBtn','tabBrowseBtn','tabUpdatesBtn']],['Remotes',['tabMatrixBtn','tabEntitiesBtn']],['Monitoring',['tabMetricsBtn']],['System',['tabBackupsBtn']]];
    for(const [title,ids] of groups){const group=el('div',null,'roadmap-nav-group');group.setAttribute('role','group');group.setAttribute('aria-label',title);for(const id of ids){const node=E(id);if(node)group.append(node);}tabs.append(group);}
    const header=document.querySelector('.header-actions');
    const action=(label,icon,fn)=>{const b=btn('',fn);b.className='nav-action';b.title=label;b.setAttribute('aria-label',label);const glyph=el('span',icon,'material-symbols-outlined');glyph.setAttribute('aria-hidden','true');b.append(glyph,el('b',label));header?.append(b);return b;};
    action('Operations','list_alt',()=>openOperationHistory());
    action('Support bundle','download',()=>openSupportBundle());
  }
  window.toggleInstalledFilters=()=>{
    const panel=E('installedFilterPanel'),button=E('installedFilterToggle');
    panel.hidden=!panel.hidden;button.setAttribute('aria-expanded',String(!panel.hidden));
  };
  window.clearInstalledFilters=()=>{
    for(const id of filterIds){const node=E(id);if(node)node.value=id==='installedSort'?'name':'';}
    E('filterPresets').value='';saveInstalledView();renderInstalled();
  };
  function filterCount(){
    const count=filterIds.filter(id=>!['installedSort','installedSearch'].includes(id)&&E(id)?.value).length;
    E('activeFilterCount').textContent=count?String(count):'';
  }
  // Common search + keyboard navigation, including actual integration actions.
  let palette=null;
  const nav=[
    ['Installed integrations','containers list',()=>switchTab('installed')],['Browse registry','install catalog',()=>switchTab('browse')],['Updates','releases versions',()=>switchTab('updates')],['Entities','commands',()=>switchTab('entities')],['Registrations','remote matrix repair',()=>switchTab('matrix')],['Remotes','devices',()=>openRemotes()],['Metrics','CPU RAM history',()=>switchTab('metrics')],['Health','diagnostics',()=>openHealth()],['Installer logs','logs',()=>openInstallerLogs()],['Activity','events',()=>openActivity()],['Operations history','jobs queue',()=>openOperationHistory()],['Backups','restore recovery',()=>switchTab('backups')],['Settings','configuration',()=>openMaint()],['Support bundle','export diagnostics',()=>openSupportBundle()]
  ];
  window.openCommandPalette=()=>{
    if(palette?.open)return;
    const m=modal('Search and commands','Search installed integrations, registry entries and management views');palette=m.d;
    const search=input(m.body,'Search commands and integrations');search.placeholder='Search…';const list=el('div',null,'roadmap-search-list');m.body.append(list);
    let rows=[],index=0;
    function activate(n){const row=rows[n];if(!row)return;m.d.close();row[2]();}
    function render(){
      const q=search.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
      const all=[...nav];
      for(const item of INSTALLED){
        const title=item.label||item.name||item.id,hay=[item.id,item.driver_id,item.repository,item.presentation?.group,...(item.presentation?.tags||[])].join(' ');
        all.push([title+' · Details',hay,()=>{switchTab('installed');if(typeof openInstanceDetails==='function')openInstanceDetails(item.id);else {E('installedSearch').value=item.id;renderInstalled();}}]);
        for(const [action,fn] of [['Logs',()=>openLogs(item.id)],['Configuration',()=>openConfig(item.id)],['Entities',()=>openEntityExplorer(item.id)],['Deployment history',()=>openDeploymentHistory(item.id)],['Build profile',()=>openBuildProfile(item.id)],['Update controls',()=>openUpdateControls(item.id)],['Duplicate',()=>openDuplicateInstance(item.id)],['Recovery policy',()=>openRecoveryPolicy(item.id)]])all.push([title+' · '+action,hay,fn]);
      }
      for(const item of REGISTRY.integrations||[]){const title=item.name||item.id;all.push([title+' · Browse',item.id+' '+(item.repository||''),()=>{switchTab('browse');E('searchInput').value=item.id;renderBrowse();}],[title+' · Build profile',item.id,()=>openBuildProfile(item.id,item.id)]);}
      rows=all.filter(row=>q.every(word=>(row[0]+' '+row[1]).toLowerCase().includes(word))).slice(0,60);index=0;list.replaceChildren();
      rows.forEach((row,i)=>{const b=btn(row[0],()=>activate(i));b.className='roadmap-search-result';b.setAttribute('aria-selected',String(i===0));list.append(b);});if(!rows.length)list.append(p('No matching commands or integrations.'));
    }
    search.oninput=render;search.onkeydown=e=>{
      if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();index=Math.max(0,Math.min(rows.length-1,index+(e.key==='ArrowDown'?1:-1)));[...list.children].forEach((b,i)=>b.setAttribute('aria-selected',String(i===index)));list.children[index]?.scrollIntoView({block:'nearest'});}
      if(e.key==='Enter'){e.preventDefault();activate(index);}
    };render();search.focus();
  };
  document.addEventListener('keydown',e=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){e.preventDefault();if(palette?.open)palette.close();else openCommandPalette();}});
  window.openOperationHistory=async()=>{
    const m=modal('Operation history','Persistent job history on this host');let jobs;try{jobs=await load(m,'/api/jobs');}catch{return;}
    if(!m.d.open)return;
    const search=input(m.body,'Filter operations');const list=el('div');m.body.append(list);
    const render=()=>{const q=search.value.toLowerCase();list.replaceChildren();for(const job of [...jobs].reverse().filter(j=>[j.kind,j.status,j.integration_id,j.phase].join(' ').toLowerCase().includes(q)).slice(0,200)){const card=el('details',null,'p2-section'),summary=el('summary',job.kind+' · '+job.integration_id+' · '+job.status);card.append(summary,p(new Date(job.created*1000).toLocaleString()+' · '+job.phase),el('pre',(job.lines||[]).join('\n'),'p1-log'));list.append(card);}};search.oninput=render;render();
  };
  // Server-sent events over authenticated fetch: no access token in the URL.
  window.roadmapStreamConnected=false;
  let controller=null,lastEvent=0,streamGeneration=0,latestJobs=new Map(),pendingDashboard=null;
  const tracked=new Map(),handled=new Set();
  function showConnection(value){const n=E('liveConnectionStatus');if(n)n.textContent=value;}
  function acceptJobs(jobs){
    latestJobs=new Map(jobs.map(j=>[j.id,j]));
    for(const job of jobs){
      if(job.status==='running'&&!OPERATIONS.has(job.id))addOperation(job.id,job.kind+' · '+job.integration_id);
      if(!OPERATIONS.has(job.id)&&!tracked.has(job.id))continue;
      const op=OPERATIONS.get(job.id),status=job.status==='error'?'failed':job.status;
      if(op?.status!==status||op?.progress!==job.progress||JSON.stringify(op?.lines)!==JSON.stringify(job.lines))updateOperation(job.id,{status,lines:job.lines||[],progress:job.progress||0});
      if(job.status!=='running'&&tracked.has(job.id)&&!handled.has(job.id)){
        handled.add(job.id);tracked.delete(job.id);refreshInstalledData(true);
      }
    }
  }
  const originalFollow=window.followJob;
  window.followJob=(id,title)=>{
    if(!window.roadmapStreamConnected)return originalFollow(id,title);
    addOperation(id,title);tracked.set(id,title);const drawer=E('operationDrawer');drawer?.classList.add('open');drawer?.classList.remove('hidden');if(latestJobs.has(id))acceptJobs([...latestJobs.values()]);
  };
  function handleEvent(event){
    const type=event.split('\n').find(x=>x.startsWith('event: '))?.slice(7),payload=event.split('\n').filter(x=>x.startsWith('data: ')).map(x=>x.slice(6)).join('\n');
    if(!type||!payload)return;
    if(type==='unavailable'){window.roadmapStreamConnected=false;showConnection('Polling fallback');return;}
    const data=JSON.parse(payload);
    lastEvent=Date.now();window.roadmapStreamConnected=true;showConnection('Live updates');
    if(type==='dashboard'){pendingDashboard=data;if(!document.querySelector('.workspace-panel.show, .menu.show, dialog[open]')){applyDashboard(data);pendingDashboard=null;}}
    if(type==='jobs')acceptJobs(data);
  }
  async function connectStream(generation){
    const c=new AbortController();controller=c;
    try{
      const r=await fetch('/api/stream',{headers:headers(),signal:c.signal,cache:'no-store'});
      if(!r.ok||!r.body||!String(r.headers.get('content-type')).includes('text/event-stream'))throw Error('Stream unavailable');
      const reader=r.body.getReader(),decoder=new TextDecoder();let buffer='';
      while(generation===streamGeneration){
        const {value,done}=await reader.read();if(done)break;lastEvent=Date.now();buffer+=decoder.decode(value,{stream:true});
        if(buffer.length>32*1024*1024)throw Error('Event stream exceeded buffer limit');
        let i;while((i=buffer.indexOf('\n\n'))>=0){const event=buffer.slice(0,i);buffer=buffer.slice(i+2);if(event.startsWith(':'))continue;handleEvent(event);}
      }
    }catch{}finally{
      if(generation===streamGeneration){window.roadmapStreamConnected=false;showConnection('Polling fallback');setTimeout(()=>connectStream(generation),5000);}
    }
  }
  window.startRoadmapStream=()=>{streamGeneration++;controller?.abort();lastEvent=Date.now();connectStream(streamGeneration);};
  setInterval(()=>{
    if(controller&&Date.now()-lastEvent>18000){controller.abort();lastEvent=Date.now();}
    if(pendingDashboard&&!document.querySelector('.workspace-panel.show, .menu.show, dialog[open]')){applyDashboard(pendingDashboard);pendingDashboard=null;}
    if(!window.roadmapStreamConnected&&tracked.size){for(const id of [...tracked.keys()])api('/api/jobs/'+enc(id)).then(job=>{latestJobs.set(id,job);acceptJobs([...latestJobs.values()]);}).catch(()=>{});}
  },3000);
  groupNavigation();renderPresets();syncOrganization();decorateRows();
  const logout=document.createElement('button');logout.className='btn secondary';logout.textContent='Sign out';logout.addEventListener('click',async()=>{try{await api('/api/session',{method:'DELETE'});}finally{sessionStorage.removeItem('uc_session');localStorage.removeItem('uc_token');location.reload();}});
  const header=document.querySelector('.header-actions');logout.className='nav-action';if(header&&token())header.append(logout);
  if(TAB==='matrix')loadUnmatchedRegistrations();
})();
