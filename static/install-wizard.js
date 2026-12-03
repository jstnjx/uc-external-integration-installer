/* One installation form, followed by progress and optional native configuration. */
(() => {
  const d=document.createElement('dialog');d.className='dialog integration-setup-dialog p1-dialog ui-dialog';
  d.setAttribute('aria-labelledby','installWizardTitle');
  d.innerHTML='<div class="dialog-head"><div class="dialog-icon">'+msIcon('package_2')+'</div><div><h2 class="dialog-title" id="installWizardTitle">Install integration</h2><p class="dialog-detail" id="iwName"></p></div></div><div class="dialog-body"><div id="iwContent"></div><p id="iwStatus" role="status"></p></div><div class="dialog-foot"><button class="btn btn-line" id="iwClose">Close</button><button class="btn btn-primary" id="iwNext">Install</button></div>';
  document.body.append(d);
  const e=id=>document.getElementById('iw'+id),content=e('Content'),next=e('Next'),close=e('Close');
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!=null)n.textContent=String(text);if(cls)n.className=cls;return n;};
  const button=(label,fn)=>{const b=el('button',label,'btn btn-line btn-sm');b.type='button';b.onclick=fn;return b;};
  let config=null,jobId=null,instanceId=null,busy=false,stage='idle',generation=0,timer=null,targets=[],results=[],setupWanted=true;
  const forms=new Map();
  function remoteChoices(parent){
    const wrapper=el('section',null,'install-remote-options');
    wrapper.append(el('h3','Remote registration'),el('p','Optional — register the driver automatically after installation.','hint'));
    const controls=[];
    for(const remote of REMOTES.remotes||[]){
      const label=el('label',null,'p1-choice'),input=el('input');input.type='checkbox';input.value=remote.id;label.append(input,el('span',remote.name||remote.id));wrapper.append(label);controls.push(input);
    }
    if(!controls.length)wrapper.append(el('p','No Remotes configured. Registration can be done later.','hint'));
    const option=el('label',null,'p1-choice'),setup=el('input');setup.type='checkbox';setup.checked=true;option.append(setup,el('span','Offer integration setup after registration'));wrapper.append(option);
    const sync=()=>{option.hidden=!controls.some(c=>c.checked);};controls.forEach(c=>c.onchange=sync);sync();parent.append(wrapper);
    return {wrapper,read:()=>({remoteTargets:controls.filter(c=>c.checked).map(c=>c.value),setupWanted:setup.checked})};
  }
  window.syncInstallForm=()=>{
    const f=forms.get('cfgBack');if(f)f.wrapper.hidden=!['install','add'].includes(cfgMode);
    const advanced=$('cfgInstallAdvanced');if(advanced){advanced.hidden=cfgMode==='version';advanced.open=cfgMode==='config';}
    if($('cfgBuildProfile'))$('cfgBuildProfile').hidden=!['install','add'].includes(cfgMode);
  };
  window.prepareInstallForm=panel=>{
    const body=document.querySelector('#'+panel+' .body');if(!body)return;
    const old=forms.get(panel);old?.wrapper.remove();
    forms.set(panel,remoteChoices(body));syncInstallForm();
  };
  window.installFormSelection=panel=>forms.get(panel)?.read()||{remoteTargets:[],setupWanted:false};
  function status(value,warning=false){e('Status').textContent=value||'';e('Status').classList.toggle('p1-warning',warning);}
  function setAction(label,fn){next.textContent=label||'';next.hidden=!fn;next.onclick=fn||null;next.disabled=false;}
  function lock(value){busy=value;close.disabled=value;next.disabled=value;}
  function showTitle(title,description=''){content.replaceChildren(el('h3',title));if(description)content.append(el('p',description,'hint'));status('');}
  function showProgress(job){
    let heading=content.querySelector('h3'),progress=content.querySelector('progress'),log=content.querySelector('pre');
    if(!progress){if(!heading)showTitle('Installing integration');progress=el('progress');progress.max=100;progress.setAttribute('aria-label','Installation progress');content.append(progress);const details=InstallerUI.disclose('Installation output',content,false);log=el('pre','','p1-log');details.append(log);heading=content.querySelector('h3');}
    heading.textContent=job.phase||'Installing integration';progress.value=job.progress||0;log.textContent=(job.lines||[]).slice(-30).join('\n');log.scrollTop=log.scrollHeight;
  }
  async function begin(){
    if(busy||jobId)return;lock(true);stage='preflight';showTitle('Checking compatibility','Host, port, image and source checks run before deployment.');setAction('',null);
    const g=generation,match=config.path.match(/^\/api\/integrations\/([^/]+)\/(install|add-instance)$/);
    const body={integration_id:match?decodeURIComponent(match[1]):config.body?.integration_id||null,repository:config.body?.repository||null,version:config.version==='Archive version'?'latest':config.version||'latest',port:config.port||null,additional:match?.[2]==='add-instance'||!!config.body?.repository,archive_bytes:config.formData?.get('file')?.size??null};
    let checked;
    try{checked=await api('/api/install/preflight',{method:'POST',body:JSON.stringify(body),timeout:90000});}catch(error){
      if(g!==generation)return;lock(false);status('Compatibility check unavailable: '+error.message,true);setAction('Retry checks',begin);return;
    }
    if(g!==generation||!d.open)return;
    if(!checked.ok){
      lock(false);showTitle('Installation blocked','Resolve the following checks, then return to the installation form.');
      for(const check of checked.checks||[])content.append(el('p',check.status.toUpperCase()+' · '+check.message,check.status==='error'?'p1-warning':'hint'));
      setAction('Retry checks',begin);return;
    }
    stage='deploy';showTitle('Installing integration','The operation will also appear in Operations.');
    const warnings=(checked.checks||[]).filter(c=>c.status!=='ok');
    if(warnings.length){const body=InstallerUI.disclose('Compatibility notes ('+warnings.length+')',content,false);for(const c of warnings)body.append(el('p',c.message,'hint'));}
    try{
      const options={method:'POST',timeout:60000};
      if(config.formData){options.body=config.formData;options.headers={};if(token())options.headers.Authorization='Bearer '+token();}
      else options.body=JSON.stringify(config.body||{});
      const result=await api(config.path,options);
      if(g!==generation||!d.open)return;
      jobId=result.job_id;instanceId=result.instance_id||null;config.formData=null;config.body=null;
      followJob(jobId,'Installing '+e('Name').textContent);lock(false);close.textContent=targets.length?'Close without registration':'Continue in Operations';poll();
    }catch(error){if(g===generation){lock(false);status('Installation request could not be confirmed: '+error.message+'. Check Operations before retrying.',true);setAction('Done',()=>d.close());}}
  }
  async function poll(){
    if(!d.open||!jobId)return;const g=generation;
    try{
      const job=await api('/api/jobs/'+encodeURIComponent(jobId));
      if(g!==generation||!d.open)return;
      showProgress(job);
      if(job.status==='running'){timer=setTimeout(poll,1000);return;}
      if(job.status!=='success'){stage='failed';status('Installation failed. Review the operation output.',true);setAction('Done',()=>d.close());return;}
      instanceId=instanceId||job.integration_id;
      await loadInstalled();
      if(g!==generation||!d.open)return;
      if(!INSTALLED.some(x=>x.id===instanceId)){status('Installed instance is not visible yet.');setAction('Refresh status',poll);return;}
      stage='register';results=targets.map(rid=>({rid,registration:'Pending',setup:'Not configured'}));await registerSelected(g);
    }catch(error){if(g===generation){status('Could not read installation status: '+error.message,true);setAction('Retry status',poll);}}
  }
  function remoteName(id){return (REMOTES.remotes||[]).find(x=>x.id===id)?.name||id;}
  function showResults(){
    showTitle('Integration installed',instanceId);
    if(!results.length)content.append(el('p','No Remotes selected. You can register this instance from Installed.','hint'));
    for(const r of results){
      const row=el('div',null,'install-result-row'),text=el('div');
      text.append(el('strong',remoteName(r.rid)),el('p',r.registration+(r.registration==='Registered'?' · '+r.setup:''),'hint'));row.append(text);
      if(r.registration==='Registered'&&r.setup!=='Configured'&&setupWanted&&stage==='complete'){
        row.append(button('Configure',()=>configure(r)));
      }else if(r.registration==='Failed'&&stage==='complete')row.append(button('Retry',()=>retry(r)));
      if(r.error)text.append(el('p',r.error,'p1-warning'));
      content.append(row);
    }
    if(stage==='complete'){close.textContent='Close';setAction('Done',()=>d.close());}else setAction('',null);
  }
  async function registerOne(r,g){
    r.registration='Registering…';r.error='';showResults();
    try{
      const prefix='/api/remotes/'+encodeURIComponent(r.rid);
      const pre=await api(prefix+'/registration-preflight/'+encodeURIComponent(instanceId),{timeout:45000});
      if(!pre.ok)throw Error((pre.issues||[]).map(x=>x.message).join('; ')||'Preflight failed');
      const result=await api(prefix+'/register',{method:'POST',body:JSON.stringify({integration_id:instanceId}),timeout:90000});
      if(!result.confirmed)throw Error('Remote did not confirm registration');
      r.registration='Registered';
    }catch(error){r.registration='Failed';r.error=error.message;}
    if(g===generation&&d.open)showResults();
  }
  async function registerSelected(g){
    lock(true);
    for(const r of results){if(g!==generation||!d.open)break;await registerOne(r,g);}
    if(g!==generation||!d.open)return;
    await loadRegistrations();stage='complete';lock(false);showResults();
  }
  async function retry(r){
    if(busy)return;const g=generation;stage='register';lock(true);await registerOne(r,g);if(g!==generation)return;await loadRegistrations();stage='complete';lock(false);showResults();
  }
  function configure(r){
    if(!openIntegrationSetup(instanceId,r.rid,outcome=>{
      if(!d.open)return;r.setup=outcome==='OK'?'Configured':outcome==='ERROR'?'Setup failed':'Not configured';showResults();
    }))status('Could not open integration setup.',true);
  }
  async function requestClose(){if(busy)return;if(stage==='deploy'&&jobId&&targets.length){const confirm=await uiConfirm({title:'Continue in Operations?',message:'Installation will continue. Selected Remote registrations will need to be completed manually.',confirmText:'Continue without registration'});if(!confirm.confirmed)return;}d.close();}
  close.onclick=requestClose;
  d.addEventListener('cancel',event=>{event.preventDefault();requestClose();});
  d.addEventListener('close',()=>{generation++;clearTimeout(timer);const deployed=!!jobId;config=null;jobId=null;instanceId=null;stage='idle';busy=false;content.replaceChildren();if(deployed){hideAllWorkspacePanels();switchTab('installed');}});
  window.openInstallWizard=value=>{
    if(d.open)return;
    config=value;jobId=null;instanceId=null;results=[];targets=value.remoteTargets||[];setupWanted=value.setupWanted!==false;generation++;stage='form';lock(false);close.textContent='Close';e('Name').textContent=value.label;d.showModal();
    if(value.sourcePanel){begin();return;}
    showTitle('Install archive',value.label);const form=remoteChoices(content);setAction('Install',()=>{const selection=form.read();targets=selection.remoteTargets;setupWanted=selection.setupWanted;begin();});
  };
  // Registry source builds use the original version form, with optional settings folded away.
  const version=$('cfgVersionField'),advanced=el('details',null,'feature-disclosure');advanced.id='cfgInstallAdvanced';advanced.append(el('summary','Container settings (optional)'));
  const advancedBody=el('div',null,'feature-disclosure-body');advancedBody.append($('cfgPortField'),$('cfgEnvField'));advanced.append(advancedBody);version.after(advanced);
  const profile=button('Build profile',()=>openBuildProfile(cfgIntegration,cfgIntegration));profile.id='cfgBuildProfile';advancedBody.append(profile);
  syncInstallForm();
})();
