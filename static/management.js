/* P1 management workspaces, safe dependency review, Web UI and batch updates. */
(() => {
  'use strict';
  const enc=encodeURIComponent;
  const $id=id=>document.getElementById(id);
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!=null)n.textContent=String(text);if(cls)n.className=cls;return n;};
  const btn=(text,action,kind='line')=>{const b=el('button',text,'btn btn-'+kind+' btn-sm');b.type='button';b.onclick=action;return b;};
  const paragraph=(text,cls='hint')=>el('p',text,cls);
  const label=value=>typeof value==='string'?value:(value?.en||Object.values(value||{})[0]||'');
  const nice=value=>String(value||'unknown').replaceAll('_',' ').replace(/\b\w/g,x=>x.toUpperCase());
  const pill=(text,status)=>el('span',text,'state-pill '+(['connected','success','configured','ok'].includes(status)?'good':['error','conflict','failed'].includes(status)?'bad':'warn'));
  const nameOf=id=>INSTALLED.find(i=>i.id===id)?.label||INSTALLED.find(i=>i.id===id)?.name||id;
  const remoteName=id=>(REMOTES.remotes||[]).find(r=>r.id===id)?.name||id;
  const modal=(title,subtitle='')=>InstallerUI.modal(title,subtitle);
  function field(body,title,control,hint){
    const wrapper=el('label',null,'field p1-field');wrapper.append(el('span',title),control);
    if(hint)wrapper.append(paragraph(hint));body.append(wrapper);return control;
  }
  function textField(body,title,value='',hint=''){
    const input=el('input');input.value=value??'';return field(body,title,input,hint);
  }
  function choice(body,text,checked=false){
    const row=el('label',null,'p1-choice'),box=el('input');box.type='checkbox';box.checked=checked;
    row.append(box,el('span',text));body.append(row);return box;
  }
  function selectOptions(select,rows,selected){
    const signature=JSON.stringify(rows);
    if(select.dataset.p1Options!==signature){
      select.dataset.p1Options=signature;
      select.replaceChildren(...rows.map(row=>{const option=el('option',row.label);option.value=row.value;return option;}));
    }
    if(rows.some(row=>row.value===selected)&&select.value!==selected)select.value=selected;
  }
  function externalLink(url,title){
    const link=el('a',title,'btn btn-line btn-sm');link.href=url;link.target='_blank';link.rel='noopener noreferrer';return link;
  }
  async function refreshManagement(){
    await refreshInstalledData(false);
    if(TAB==='matrix')await loadRegistrationMatrix(true);
  }

  // Registration matrix -----------------------------------------------------
  let matrixData=null,matrixBusy=false,matrixSignature='';
  const activeCell=new Set();
  window.loadRegistrationMatrix=async(refresh=false)=>{
    if(matrixBusy)return;matrixBusy=true;
    const status=$id('matrixStatus'),refreshBtn=$id('matrixRefreshBtn');refreshBtn.disabled=true;
    if(refresh||!matrixData)status.textContent=refresh?'Refreshing Remote registrations…':'Loading registration snapshot…';
    try{
      if(refresh)await requestBackendRefresh('remotes',60000);
      matrixData=await api('/api/registration-matrix');
      status.textContent='States reflect the backend’s latest Remote snapshot. Offline or unknown states are never treated as unregistered.';
      renderRegistrationMatrix();
    }catch(error){status.textContent='Could not refresh registration matrix: '+error.message;}
    finally{matrixBusy=false;refreshBtn.disabled=false;}
  };
  window.renderRegistrationMatrix=()=>{
    if(!matrixData)return;
    const q=$id('matrixSearch').value.toLowerCase(),filter=$id('matrixFilter').value;
    const rows=matrixData.integrations.filter(r=>(r.name+' '+r.instance_id+' '+(r.driver_id||'')).toLowerCase().includes(q)&&
      (!filter||r.cells.some(c=>filter==='attention'?['unknown','conflict','setup_required','error'].includes(c.status)||c.version_mismatch:c.status===filter)));
    const signature=JSON.stringify([matrixData.remotes,rows,[...activeCell],q,filter]);
    if(signature===matrixSignature)return;matrixSignature=signature;
    const box=$id('matrixRows');box.replaceChildren();
    if(!matrixData.remotes.length){box.append(paragraph('Add a Remote to begin managing registrations.'));return;}
    if(!rows.length){box.append(paragraph('No matching installed integrations.'));return;}
    const table=el('table',null,'p1-matrix-table'),head=el('thead'),header=el('tr');
    const integration=el('th','Integration');integration.scope='col';header.append(integration);
    for(const remote of matrixData.remotes){const th=el('th',remote.name);th.scope='col';header.append(th);}
    head.append(header);table.append(head);
    const tbody=el('tbody');
    for(const row of rows){
      const tr=el('tr'),heading=el('th');heading.scope='row';
      heading.append(el('strong',row.name),paragraph(row.driver_id||row.instance_id,'hint mono'));tr.append(heading);
      for(const cell of row.cells){
        const td=el('td'),key=row.instance_id+':'+cell.remote_id,actions=el('div',null,'p1-actions');
        td.append(pill(nice(cell.status),cell.status));
        if(cell.version)td.append(paragraph('Version '+cell.version));
        if(cell.version_mismatch)td.append(pill('Version mismatch','conflict'));
        if(cell.stale)td.append(paragraph('Cached / not verified'));
        if(cell.url_mismatch)td.append(paragraph('Registration endpoint differs'));
        let destination=actions;
        const add=(text,fn,kind='line')=>{const b=btn(text,fn,kind);b.disabled=activeCell.has(key)||!cell.reachable;destination.append(b);};
        if(cell.status==='unregistered'){
          add('Register',()=>matrixRegister(row,cell),'primary');
        }else if(cell.registered&&cell.external){
          if(cell.url_mismatch){
            if(cell.expected_url)add('Repair URL',()=>matrixRepair(row,cell,true));
          }else if(cell.status!=='unknown'){
            add('Configure',()=>openIntegrationSetup(row.instance_id,cell.remote_id));
            if(cell.version_mismatch)add('Refresh driver',()=>matrixRepair(row,cell,true));
          }
          destination=InstallerUI.disclose('More',actions,false);
          if(!cell.url_mismatch&&cell.status!=='unknown'){
            if(cell.status!=='setup_required')add('Reconnect',()=>matrixRepair(row,cell,false));
            add('Entities',()=>openEntityExplorer(row.instance_id,cell.remote_id));
          }
          add('Unregister',()=>unregisterDriver(cell.remote_id,row.driver_id),'danger');
        }else if(cell.registered){
          td.append(paragraph('Driver ID belongs to a non-external driver. No modification allowed.'));
        }
        td.append(actions);tr.append(td);
      }
      tbody.append(tr);
    }
    table.append(tbody);box.append(table);
  };
  async function withCell(row,cell,action){
    const key=row.instance_id+':'+cell.remote_id;if(activeCell.has(key))return;
    activeCell.add(key);renderRegistrationMatrix();
    try{await action();}
    catch(error){toast(error.message,'bad');}
    finally{activeCell.delete(key);matrixSignature='';await refreshManagement();renderRegistrationMatrix();}
  }
  async function matrixRegister(row,cell){
    const decision=await uiConfirm({title:'Register integration',message:'Register '+row.name+' on '+remoteName(cell.remote_id)+'?',confirmText:'Register'});
    if(!decision.confirmed)return;
    await withCell(row,cell,async()=>{
      const prefix='/api/remotes/'+enc(cell.remote_id);
      const pre=await api(prefix+'/registration-preflight/'+enc(row.instance_id),{timeout:45000});
      if(!pre.ok)throw Error((pre.issues||[]).map(x=>x.message).join('; ')||'Preflight failed');
      const result=await api(prefix+'/register',{method:'POST',body:JSON.stringify({integration_id:row.instance_id}),timeout:90000});
      toast(result.confirmed?'Registration confirmed':'Remote has not yet confirmed registration',result.confirmed?'ok':'bad');
    });
  }
  async function matrixRepair(row,cell,repair){
    const detail=repair?'Current: '+(cell.driver_url||'unknown')+'\nExpected: '+(cell.expected_url||'unknown')+'\nExisting configured instances will be preserved. Only the connection URL is patched.':'Request connection of enabled integration instances. No entities will be removed.';
    const decision=await uiConfirm({title:repair?'Repair registration':'Reconnect integration',message:row.name+' on '+remoteName(cell.remote_id),detail,confirmText:repair?'Repair':'Reconnect'});
    if(!decision.confirmed)return;
    await withCell(row,cell,async()=>{
      const data=await api('/api/remotes/'+enc(cell.remote_id)+'/instances/'+enc(row.instance_id)+'/reconnect',{method:'POST',body:JSON.stringify({repair_url:repair,current_url:cell.driver_url||null,registration_etag:cell.registration_etag||null}),timeout:90000});
      toast((repair?'Registration URL verified':'Reconnect requested')+' · '+nice(data.driver_state),'ok');
    });
  }

  // Dependency review and destructive operations ----------------------------
  function showReport(body,report){
    if(!report){body.append(paragraph('No report available.'));return;}
    body.append(el('h3',report.reference_count+' reference'+(report.reference_count===1?'':'s')+' found'));
    if(!report.complete)body.append(paragraph('Incomplete analysis: one or more Remote sections were unavailable. Other dependencies may exist.','p1-warning'));
    if(!report.remotes.length)body.append(paragraph('No Remotes configured.'));
    for(const remote of report.remotes){
      const group=el('section',null,'p1-report-section');
      group.append(el('h4',remote.name),paragraph(remote.registered===false?'Not registered':remote.registered===null?'Registration unknown':(remote.entity_count??'Unknown')+' configured entities'));
      for(const issue of remote.issues||[])group.append(paragraph('Not checked: '+issue.section+(issue.id?' / '+issue.id:'')+' ('+issue.error+')','p1-warning'));
      if(remote.registered&&remote.complete&&!remote.references.length)group.append(paragraph('No references found in inspected sections.'));
      for(const ref of remote.references||[]){
        const line=el('div',null,'p1-reference');
        line.append(el('strong',ref.section+' · '+ref.name),paragraph(ref.entity_id,'mono'),paragraph(ref.path));group.append(line);
      }
      body.append(group);
    }
  }
  async function review(title,subtitle,requests,action=null,purgeAllowed=false){
    const {d,body,foot,close}=modal(title,subtitle);
    const status=paragraph('Scanning Remote configuration…');body.append(status);
    let reports=[],failed=false;
    for(const request of requests){
      const section=el('section');if(request.name)section.append(el('h3',request.name));body.append(section);
      try{
        const report=await api(request.path,{timeout:120000});
        if(!d.open)return;reports.push(report);showReport(section,report);
      }catch(error){
        if(!d.open)return;failed=true;section.append(paragraph('Dependency check unavailable: '+error.message,'p1-warning'));
      }
    }
    if(!d.open)return;status.remove();
    if(!action)return;
    const risk=failed||reports.some(r=>!r.complete||r.reference_count>0);
    const purge=purgeAllowed?choice(body,'Also delete saved configuration and cloned source'):null;
    const ack=choice(body,risk?'I understand that dependencies may be affected or incomplete. Continue anyway.':'I reviewed the dependency report and confirm this operation.');
    const confirm=btn(title,async()=>{
      if(!ack.checked)return;confirm.disabled=true;close.disabled=true;ack.disabled=true;if(purge)purge.disabled=true;
      try{await action(!!purge?.checked);d.close();}
      catch(error){body.append(paragraph(error.message,'p1-warning'));confirm.disabled=false;close.disabled=false;ack.disabled=false;if(purge)purge.disabled=false;}
    },'danger');
    confirm.disabled=true;ack.onchange=()=>{confirm.disabled=!ack.checked;};foot.append(confirm);
    d.addEventListener('cancel',e=>{if(close.disabled)e.preventDefault();});
  }
  window.showIntegrationDependencies=(id,rid)=>review('Dependency analysis',nameOf(id),[{path:'/api/instances/'+enc(id)+'/dependencies'+(rid?'?remote_id='+enc(rid):'')}]);
  window.removeIntegration=id=>review('Remove integration',nameOf(id)+' · Container will be removed; Remote registrations remain.',[{path:'/api/instances/'+enc(id)+'/dependencies'}],async(purge)=>{
    await api('/api/instances/'+enc(id)+'?purge='+purge+'&acknowledge_dependencies=true',{method:'DELETE',timeout:60000});
    toast('Removed '+nameOf(id),'ok');$id('instanceDetailsDialog')?.close();await refreshManagement();
  },true);
  window.bulkRemove=()=>{
    const ids=selectedInstalledIds();
    if(!ids.length)return;
    review('Remove integrations',ids.length+' selected integrations',ids.map(id=>({name:nameOf(id),path:'/api/instances/'+enc(id)+'/dependencies'})),async(purge)=>{
      const errors=[];let removed=0;
      for(const id of ids){
        try{await api('/api/instances/'+enc(id)+'?purge='+purge+'&acknowledge_dependencies=true',{method:'DELETE',timeout:60000});SELECTED_INSTALLED.delete(id);removed++;}
        catch(error){errors.push(nameOf(id)+': '+error.message);}
      }
      await refreshManagement();toast(removed+' removed · '+errors.length+' failed',errors.length?'bad':'ok');
      if(errors.length)throw Error(errors.join('\n'));
    },true);
  };
  window.unregisterDriver=(rid,driverId)=>review('Unregister driver',driverId+' on '+remoteName(rid),[{path:'/api/remotes/'+enc(rid)+'/drivers/'+enc(driverId)+'/dependencies'}],async()=>{
    await api('/api/remotes/'+enc(rid)+'/drivers/'+enc(driverId)+'?acknowledge_dependencies=true',{method:'DELETE',timeout:60000});
    toast('Unregistered '+driverId,'ok');await refreshManagement();
    if($id('remBack')?.classList.contains('show'))renderRemoteList();
  });
  window.unregisterIntegrationFromRemote=(id,rid)=>{
    const it=INSTALLED.find(x=>x.id===id);if(it)window.unregisterDriver(rid,it.driver_id||id);
  };

  // Entity explorer ---------------------------------------------------------
  let entities=[],entitySequence=0,detailSequence=0,selectionKey='',selectedEntity=null;
  const remoteSelect=$id('entityRemote'),integrationSelect=$id('entityIntegration');
  window.syncExplorerSelectors=()=>{
    const remotes=REMOTES.remotes||[],instances=INSTALLED;
    const oldRemote=remoteSelect.value,oldInstance=integrationSelect.value;
    selectOptions(remoteSelect,remotes.map(r=>({value:r.id,label:r.name||r.id})),oldRemote||REMOTES.active);
    selectOptions(integrationSelect,instances.map(i=>({value:i.id,label:i.label||i.name||i.id})),oldInstance);
    return oldRemote!==remoteSelect.value||oldInstance!==integrationSelect.value;
  };
  window.renderEntityExplorer=()=>{syncExplorerSelectors();loadExplorerEntities();};
  window.openEntityExplorer=(id,rid)=>{
    $id('instanceDetailsDialog')?.close();
    syncExplorerSelectors();
    if(rid)remoteSelect.value=rid;
    else if(id&&(REGS[id]||[]).length)remoteSelect.value=REGS[id][0].remote_id;
    if(id)integrationSelect.value=id;
    switchTab('entities');
  };
  remoteSelect.onchange=()=>loadExplorerEntities();integrationSelect.onchange=()=>loadExplorerEntities();
  const entityPath=()=>'/api/remotes/'+enc(remoteSelect.value)+'/instances/'+enc(integrationSelect.value)+'/entities';
  window.loadExplorerEntities=async()=>{
    const rid=remoteSelect.value,iid=integrationSelect.value;
    const generation=++entitySequence;detailSequence++;selectedEntity=null;entities=[];selectionKey=rid+':'+iid;
    $id('entityRows').replaceChildren();$id('entityDetail').replaceChildren();
    const status=$id('entityStatus');
    if(!rid||!iid){status.textContent='Add a Remote and install an integration first.';return;}
    status.textContent='Loading configured and available entities…';
    try{
      const data=await api(entityPath(),{timeout:90000});
      if(generation!==entitySequence)return;
      entities=data.entities||[];status.textContent=entities.length+' entities · '+(data.instances||[]).length+' integration instances';
      if(data.issues?.length)status.textContent+=' · '+data.issues.length+' available-entity section(s) unavailable';
      renderExplorerRows();
    }catch(error){if(generation===entitySequence)status.textContent='Could not load entities: '+error.message;}
  };
  window.renderExplorerRows=()=>{
    const q=$id('entitySearch').value.toLowerCase(),filter=$id('entityFilter').value;
    const rows=entities.filter(e=>(label(e.name)+' '+e.entity_id+' '+e.entity_type+' '+(e.area||'')).toLowerCase().includes(q)&&(!filter||(filter==='configured'?e.configured:!e.configured)));
    const box=$id('entityRows');box.replaceChildren();
    if(!rows.length){box.append(paragraph('No matching entities.'));return;}
    for(const item of rows){
      const row=el('button',null,'p1-entity-row');row.type='button';
      row.onclick=()=>openEntity(item);
      const text=el('div');text.append(el('strong',label(item.name)||item.entity_id),paragraph(item.entity_id,'hint mono'),paragraph(item.entity_type+' · '+(item.area||item.integration_id)));
      row.append(text,pill(item.configured?'Configured':'Available',item.configured?'configured':'available'));
      if(selectedEntity===item)row.classList.add('selected');
      box.append(row);
    }
  };
  function jsonView(data){return el('pre',JSON.stringify(data??{},null,2),'p1-log');}
  async function openEntity(item){
    selectedEntity=item;renderExplorerRows();const generation=++detailSequence;
    const box=$id('entityDetail');box.replaceChildren(el('h3',label(item.name)||item.entity_id),paragraph(item.entity_id,'mono'),paragraph(item.entity_type+' · '+item.integration_id));
    box.append(el('h4','Features'),paragraph((item.features||[]).join(', ')||'None reported'),el('h4','State and attributes'),jsonView(item.attributes||{}));
    if(!item.configured){box.append(paragraph('Available but not configured on this Remote. Add the entity using the Remote configurator before executing commands.'));return;}
    const status=paragraph('Loading entity-specific commands…');box.append(status);
    try{
      const result=await api(entityPath()+'/'+enc(item.entity_id)+'/commands',{timeout:35000});
      if(generation!==detailSequence||selectedEntity!==item)return;
      status.remove();
      if(result.entity?.attributes){box.replaceChildren(el('h3',label(item.name)||item.entity_id),paragraph(item.entity_id,'mono'),paragraph(item.entity_type+' · '+item.integration_id),el('h4','Features'),paragraph((result.entity.features||item.features||[]).join(', ')||'None reported'),el('h4','State and attributes'),jsonView(result.entity.attributes));}
      box.append(el('h4','Supported commands'));
      if(!result.commands?.length){box.append(paragraph('No supported commands returned.'));return;}
      const commands=el('select');selectOptions(commands,result.commands.map(c=>({value:c.id,label:c.name+' · '+c.id})));
      field(box,'Command',commands);
      const parameters=el('div');box.append(parameters);
      const output=paragraph('');const confirmed=choice(box,'I confirm this command may control a physical device.');
      const run=btn('Execute command',async()=>{
        if(!confirmed.checked)return;
        let params;try{params=JSON.parse(input.value||'{}');if(!params||Array.isArray(params)||typeof params!=='object')throw Error('Parameters must be a JSON object');}catch(error){output.textContent=error.message;return;}
        run.disabled=true;confirmed.disabled=true;output.textContent='Sending command…';
        try{
          await api(entityPath()+'/'+enc(item.entity_id)+'/command',{method:'PUT',body:JSON.stringify({command_id:commands.value,params,confirmed:true}),timeout:40000});
          output.textContent='Command accepted by the Remote. Refresh entities to inspect the resulting state.';
        }catch(error){output.textContent='Command could not be confirmed: '+error.message;}
        finally{confirmed.checked=false;confirmed.disabled=false;run.disabled=true;}
      },'primary');
      run.disabled=true;confirmed.onchange=()=>run.disabled=!confirmed.checked;
      const input=el('textarea');input.rows=4;input.value='{}';
      function renderParams(){
        const command=result.commands.find(c=>c.id===commands.value);parameters.replaceChildren();
        const defaults={};
        for(const p of command?.params||[]){if(p.param&&p.default!==undefined)defaults[p.param]=p.default;}
        input.value=JSON.stringify(defaults,null,2);field(parameters,'Command parameters (JSON)',input,'Review the command metadata and provide parameters as needed.');
        if(command?.params?.length)parameters.append(jsonView(command.params));
        confirmed.checked=false;run.disabled=true;
      }
      commands.onchange=renderParams;renderParams();box.append(run,output);
    }catch(error){if(generation===detailSequence)status.textContent='Entity-specific commands unavailable: '+error.message;}
  }
  window.showExplorerDependencies=()=>{if(integrationSelect.value)showIntegrationDependencies(integrationSelect.value,remoteSelect.value||null);};

  // Integration Web UI ------------------------------------------------------
  function webUrl(settings){
    if(!settings)return null;
    let url;
    if(settings.url)url=new URL(settings.url);
    else if(settings.port){
      const host=location.hostname.includes(':')&&!location.hostname.startsWith('[')?'['+location.hostname+']':location.hostname;
      url=new URL((settings.scheme||'http')+'://'+host+':'+settings.port+(settings.path||'/'));
    }else return null;
    if(!['http:','https:'].includes(url.protocol)||url.username||url.password)throw Error('Invalid Web UI address');
    return url.href;
  }
  function showWebUI(id,settings){
    const url=webUrl(settings);
    if(!url){openWebUISettings(id);return;}
    if(!settings.embed){window.open(url,'_blank','noopener,noreferrer');return;}
    const {body,foot}=modal('Integration Web UI',nameOf(id));
    body.append(paragraph('Isolated embedding is optional. Login, cookies, frame restrictions or HTTPS mixed-content policy may require opening a separate tab.'));
    const frame=el('iframe');frame.title=nameOf(id)+' Web UI';frame.setAttribute('sandbox','allow-scripts allow-forms');frame.referrerPolicy='no-referrer';frame.className='p1-web-frame';frame.src=url;body.append(frame);
    foot.prepend(externalLink(url,'Open in new tab'));
  }
  window.openWebUI=id=>{
    try{
      const instance=INSTALLED.find(i=>i.id===id), settings=instance?.web_ui;
      if(webUrl(settings)){showWebUI(id,settings);return;}
      const candidates=instance?.web_ui_candidates||[];
      if(candidates.length===1){showWebUI(id,candidates[0]);return;}
      openWebUISettings(id);
    }
    catch(error){toast(error.message,'bad');openWebUISettings(id);}
  };
  window.openWebUISettings=async(id)=>{
    const {d,body,foot,close}=modal('Web UI settings',nameOf(id));
    const status=paragraph('Loading settings…');body.append(status);
    try{
      const data=await api('/api/instances/'+enc(id)+'/web-ui');
      if(!d.open)return;status.remove();const settings=data.settings||{};
      const url=textField(body,'Explicit URL (optional)',settings.url,'Use a complete HTTP(S) URL when the installer is accessed through a reverse proxy or different hostname. Do not include credentials.');
      const scheme=el('select');selectOptions(scheme,[{label:'HTTP',value:'http'},{label:'HTTPS',value:'https'}],settings.scheme||'http');field(body,'Scheme',scheme);
      const port=textField(body,'HTTP port',settings.port??'','Uses the hostname of the installer page when no explicit URL is set.');port.type='number';port.min=1;port.max=65535;
      const path=textField(body,'Path',settings.path||'/');
      const embed=choice(body,'Open inside an isolated sandboxed frame (optional)',!!settings.embed);
      const found=el('div',null,'web-ui-candidates');body.append(found);
      function renderCandidates(candidates, message){
        found.replaceChildren(paragraph(message||'Automatically detected HTTP interfaces:'));
        for(const candidate of candidates||[]){
          const row=el('div',null,'web-ui-candidate');
          row.append(btn(candidate.scheme.toUpperCase()+' :'+candidate.port+(candidate.requires_auth?' · Authentication required':''),()=>{url.value='';scheme.value=candidate.scheme;port.value=candidate.port;path.value=candidate.path||'/';}),
                     btn('Open',()=>showWebUI(id,candidate)));
          found.append(row);
        }
      }
      const discover=btn('Detect HTTP interfaces',async()=>{
        discover.disabled=true;found.replaceChildren(paragraph('Checking sockets owned by this integration…'));
        try{
          const data=await api('/api/instances/'+enc(id)+'/web-ui/discover',{timeout:65000});
          if(!d.open)return;renderCandidates(data.candidates,data.warning);
        }catch(error){found.replaceChildren(paragraph(error.message,'p1-warning'));}
        finally{discover.disabled=false;}
      });body.append(discover);
      const candidates=data.candidates||[];
      if(candidates.length)renderCandidates(candidates);
      else if(!settings.url&&!settings.port)discover.click();
      const feedback=paragraph('');body.append(feedback);
      const save=btn('Save',async()=>{
        save.disabled=true;close.disabled=true;
        const settings={url:url.value.trim(),scheme:scheme.value,port:port.value?Number(port.value):null,path:path.value.trim()||'/',embed:embed.checked};
        try{
          if(settings.url||settings.port)webUrl(settings);
          const data=await api('/api/instances/'+enc(id)+'/web-ui',{method:'PUT',body:JSON.stringify(settings)});
          const instance=INSTALLED.find(i=>i.id===id);if(instance)instance.web_ui=data.settings;
          toast('Web UI settings saved','ok');d.close();refreshInstalledData(false);
        }catch(error){feedback.textContent=error.message;save.disabled=false;close.disabled=false;}
      },'primary');foot.append(save);
      d.addEventListener('cancel',e=>{if(close.disabled)e.preventDefault();});
    }catch(error){status.textContent=error.message;}
  };

  // Release notes and update batches ---------------------------------------
  window.openReleaseNotes=async(id,tag)=>{
    const {d,body,foot}=modal('Release notes',nameOf(id)+' · '+tag);
    const status=paragraph('Loading release notes…');body.append(status);
    try{
      const notes=await api('/api/instances/'+enc(id)+'/release-notes?tag='+enc(tag),{timeout:30000});
      if(!d.open)return;status.remove();
      if(notes.available){
        body.append(el('h3',notes.name||tag));
        if(notes.published_at)body.append(paragraph('Published '+new Date(notes.published_at).toLocaleString()));
        if(notes.prerelease)body.append(pill('Pre-release','warn'));
        if(notes.breaking_changes?.length){body.append(el('h4','Potential breaking changes'));for(const line of notes.breaking_changes)body.append(paragraph(line,'p1-warning'));}
        body.append(el('pre',notes.body||'No release description.','p1-release-text'));
        if(notes.truncated)body.append(paragraph('Long release description truncated. Read the full release on GitHub.'));
        const links=[...new Set((notes.body||'').match(/https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/commit\/[a-fA-F0-9]{7,40}\b/g)||[])].slice(0,30);
        if(links.length){body.append(el('h4','Referenced commits'));for(const url of links)body.append(externalLink(url,'Commit '+url.split('/').at(-1).slice(0,12)));}
      }else body.append(paragraph(notes.reason||'Release notes unavailable.'));
      for(const [url,title] of [[notes.release_url,'View release / tag'],[notes.compare_url,'Compare commits']]){
        if(url&&url.startsWith('https://github.com/'))foot.prepend(externalLink(url,title));
      }
    }catch(error){status.textContent=error.message;}
  };
  let batchRows=[],batchPolling=false,batchSignature='',toolbarSignature='';
  window.renderBatchToolbar=(available,excluded,disabled)=>{
    const box=$id('batchToolbar');if(!box)return;
    const selected=available.filter(i=>!excluded.has(i.id));
    const signature=JSON.stringify([available.map(i=>[i.id,UPDATES[i.id]?.latest_version]),[...excluded],disabled]);
    if(signature===toolbarSignature)return;toolbarSignature=signature;box.replaceChildren();
    if(!available.length)return;
    box.append(el('strong',selected.length+' of '+available.length+' selected'));
    box.append(btn('Select all',()=>{for(const it of available)excluded.delete(it.id);renderUpdates();}));
    box.append(btn('Clear selection',()=>{for(const it of available)excluded.add(it.id);renderUpdates();}));
    const update=btn(selected.length===available.length?'Update all':'Update selected',()=>reviewBatch(selected),'primary');update.disabled=disabled||!selected.length;box.append(update);
  };
  function reviewBatch(selected){
    const targets=selected.map(it=>({instance_id:it.id,version:UPDATES[it.id]?.latest_version,installed:it.version,name:it.label||it.id}));
    const {d,body,foot,close}=modal('Review batch update',targets.length+' integrations · Sequential deployment');
    body.append(paragraph('Each update uses transactional startup and Remote verification. Stopping a batch allows the current update to finish or roll back; queued updates are skipped.'));
    for(const t of targets){const row=el('div',null,'p1-reference');row.append(el('strong',t.name),paragraph((t.installed||'latest')+' → '+t.version));body.append(row);}
    const stop=choice(body,'Stop remaining updates if an update fails',true),status=paragraph('');body.append(status);
    const start=btn('Start update batch',async()=>{
      start.disabled=true;close.disabled=true;stop.disabled=true;
      try{
        const batch=await api('/api/update-batches',{method:'POST',body:JSON.stringify({items:targets.map(t=>({instance_id:t.instance_id,version:t.version})),stop_on_error:stop.checked}),timeout:30000});
        d.close();addOperation(batch.id,'Updating '+targets.length+' integrations');
        // The batch panel already owns progress and cancellation. Do not cover it with the floating drawer.
        if($id('operationDrawer')?.classList.contains('open'))toggleOperationDrawer();
        await loadBatches();
      }catch(error){status.textContent=error.message;start.disabled=false;close.disabled=false;stop.disabled=false;}
    },'primary');foot.append(start);d.addEventListener('cancel',e=>{if(close.disabled)e.preventDefault();});
  }
  async function loadBatches(){
    if(batchPolling)return;batchPolling=true;
    try{const data=await api('/api/update-batches');batchRows=data.batches||[];renderBatches();}
    catch(error){if(TAB==='updates'&&batchRows.some(b=>b.status==='running')){const box=$id('batchProgress');let warning=box.querySelector('.p1-batch-error');if(!warning){warning=paragraph('','p1-warning p1-batch-error');box.prepend(warning);}warning.textContent='Batch status unavailable: '+error.message;}}
    finally{batchPolling=false;}
  }
  function renderBatches(){
    const box=$id('batchProgress'),rows=batchRows.filter((b,i)=>b.status==='running'||i===0);
    const signature=JSON.stringify(rows);if(signature===batchSignature)return;batchSignature=signature;box.replaceChildren();
    for(const batch of rows){
      const section=el('section',null,'p1-batch-card'),head=el('div',null,'p1-batch-header');
      head.append(el('strong','Update batch'),pill(nice(batch.status),batch.status));
      if(batch.status==='running'){
        const stop=btn(batch.stop_requested?'Stopping after current update…':'Stop after current update',async()=>{
          stop.disabled=true;
          try{await api('/api/update-batches/'+enc(batch.id)+'/stop',{method:'POST'});await loadBatches();}
          catch(error){toast(error.message,'bad');stop.disabled=false;}
        });stop.disabled=batch.stop_requested;head.append(stop);
      }
      section.append(head);
      for(const item of batch.items){
        const row=el('div',null,'p1-batch-item'),text=el('div');text.append(el('strong',item.name),paragraph(item.installed_version+' → '+item.version));
        row.append(text,pill(nice(item.outcome),item.outcome));
        if(item.outcome==='running'){const progress=el('progress');progress.max=100;progress.value=item.progress||0;row.append(progress);}
        section.append(row);
      }
      box.append(section);
    }
  }
  // Existing dashboard polling remains local; matrix and batch status are
  // cheap snapshot reads and only polled while their workspaces are visible.
  setInterval(()=>{
    if(TAB==='matrix'&&!document.querySelector('.workspace-panel.show'))loadRegistrationMatrix();
    if(TAB==='updates'||batchRows.some(b=>b.status==='running'))loadBatches();
    if(TAB==='entities'&&syncExplorerSelectors()&&selectionKey!==remoteSelect.value+':'+integrationSelect.value)loadExplorerEntities();
  },3000);
  if(TAB==='updates')loadBatches();
  if(TAB==='matrix')loadRegistrationMatrix();
  if(TAB==='entities')renderEntityExplorer();
  if(typeof renderUpdates==='function')renderUpdates();
})();
