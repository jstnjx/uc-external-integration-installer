/* Shared installation wizard for registry, additional instances, repositories and archives. */
(() => {
  const dialog=document.createElement('dialog');
  dialog.className='dialog integration-setup-dialog p1-dialog';
  dialog.setAttribute('aria-labelledby','installWizardTitle');
  dialog.innerHTML='<div class="dialog-head"><div class="dialog-icon">'+msIcon('package_2')+'</div><div><h2 class="dialog-title" id="installWizardTitle">Install integration</h2><p class="dialog-detail" id="iwName"></p></div></div><div class="dialog-body"><div id="iwSteps" class="p1-steps"></div><div id="iwContent"></div><p id="iwStatus" role="status"></p></div><div class="dialog-foot"><button class="btn btn-line" id="iwClose">Back</button><button class="btn btn-line" id="iwSkip" hidden>Skip</button><button class="btn btn-primary" id="iwNext">Install</button></div>';
  document.body.appendChild(dialog);
  const e=id=>document.getElementById('iw'+id);
  const content=e('Content'), next=e('Next'), skip=e('Skip'), close=e('Close');
  let config=null, jobId=null, instanceId=null, step=0, busy=false, action=null, skipAction=null, pollTimer=null, generation=0;
  let targets=[], currentRemote=0, results=[], setupWanted=true;
  const phases=['Review','Deploy','Register','Configure','Done'];
  function element(tag,text,cls){const node=document.createElement(tag);if(text!=null)node.textContent=text;if(cls)node.className=cls;return node;}
  function status(text){e('Status').textContent=text||'';}
  function renderStep(n){step=n;e('Steps').replaceChildren(...phases.map((label,i)=>{const s=element('span',(i+1)+'. '+label,'p1-step');if(i===n)s.classList.add('current');if(i<n)s.classList.add('completed');return s;}));content.replaceChildren();status('');}
  function buttons(label,fn,skipLabel,skipFn){next.textContent=label||'';next.hidden=!fn;action=fn;skip.textContent=skipLabel||'';skip.hidden=!skipFn;skipAction=skipFn;close.textContent=step===0?'Back':'Close';}
  function lock(value){busy=value;next.disabled=value;skip.disabled=value;close.disabled=value;}
  function info(text){content.appendChild(element('p',text,'hint'));}
  function summary(){
    renderStep(0);
    content.appendChild(element('h3','Review installation'));
    info('Version: '+(config.version||'latest')+' · Port: '+(config.port||'Automatic')+' · Environment variables: '+(config.envCount||0));
    info('Compatibility checks inspect the current host and selected source. Unverified dependencies and driver-specific compatibility remain subject to the actual build.');
    const compatibility=element('div',null,'roadmap-preflight');content.append(compatibility);
    const remotes=REMOTES.remotes||[];
    content.appendChild(element('h3','Register on Remotes (optional)'));
    const controls=[];
    for(const remote of remotes){
      const label=element('label',null,'p1-choice');const input=element('input');input.type='checkbox';input.value=remote.id;input.checked=false;
      label.append(input,element('span',remote.name||remote.id));content.appendChild(label);controls.push(input);
    }
    if(!remotes.length)info('No Remotes configured. You can install now and register later.');
    const setting=element('label',null,'p1-choice'), setup=element('input');setup.type='checkbox';setup.checked=true;setting.append(setup,element('span','Offer native integration setup after registration'));content.appendChild(setting);
    buttons('Install',()=>{targets=controls.filter(x=>x.checked).map(x=>x.value);setupWanted=setup.checked;start();});
    const checkGeneration=generation;
    next.disabled=true;compatibility.append(element('p','Checking installation compatibility…','hint'));
    const match=config.path.match(/^\/api\/integrations\/([^/]+)\/(install|add-instance)$/);
    const body={integration_id:match?decodeURIComponent(match[1]):config.body?.integration_id||null,repository:config.body?.repository||null,version:config.version==='Archive version'?'latest':config.version||'latest',port:config.port||null,additional:match?.[2]==='add-instance'||!!config.body?.repository,archive_bytes:config.formData?.get('file')?.size??null};
    api('/api/install/preflight',{method:'POST',body:JSON.stringify(body),timeout:90000}).then(result=>{
      if(checkGeneration!==generation||!dialog.open||step!==0)return;compatibility.replaceChildren();
      for(const check of result.checks||[])compatibility.append(element('p',check.status.toUpperCase()+' · '+check.message,check.status==='error'?'p1-warning':'hint'));
      next.disabled=!result.ok;
      if(!result.ok)status('Resolve blocking compatibility checks before installing.');
    }).catch(error=>{if(checkGeneration===generation&&dialog.open){compatibility.replaceChildren(element('p','Compatibility check unavailable: '+error.message,'p1-warning'));status('Return to review and retry.');}});
  }
  async function start(){
    if(busy||jobId)return;lock(true);renderStep(1);info('Creating the container using your selected version and runtime settings. Existing deployments are protected by transactional rollback.');buttons('',null);status('Submitting installation…');
    try{
      const options={method:'POST',timeout:60000};
      if(config.formData){options.body=config.formData;options.headers={};if(token())options.headers.Authorization='Bearer '+token();}
      else options.body=JSON.stringify(config.body||{});
      const result=await api(config.path,options);
      jobId=result.job_id;instanceId=result.instance_id||null;config=null;
      followJob(jobId,'Installing integration');lock(false);poll();
    }catch(error){status('Installation request could not be confirmed: '+error.message);info('Check Operations before retrying; the request may have started.');lock(false);buttons('Close',()=>dialog.close());}
  }
  async function poll(){
    if(!dialog.open||!jobId)return;const g=generation;
    try{
      const job=await api('/api/jobs/'+encodeURIComponent(jobId));
      if(g!==generation||!dialog.open)return;
      content.replaceChildren();content.append(element('h3',job.phase||job.status));
      const progress=element('progress');progress.max=100;progress.value=job.progress||0;content.append(progress);
      const log=element('pre',(job.lines||[]).slice(-20).join('\n'),'p1-log');content.append(log);log.scrollTop=log.scrollHeight;
      if(job.status==='running'){status('Deployment in progress…');buttons('',null);pollTimer=setTimeout(poll,1000);return;}
      if(job.status!=='success'){status('Installation failed. See the operation log for rollback details.');buttons('Close',()=>dialog.close());return;}
      instanceId=instanceId||job.integration_id;
      await loadInstalled();
      if(g!==generation||!dialog.open)return;
      if(!INSTALLED.some(x=>x.id===instanceId)){status('Installation succeeded, but the installed instance is not visible yet.');buttons('Refresh status',poll);return;}
      currentRemote=0;registerStep();
    }catch(error){if(g===generation){status('Could not read installation status: '+error.message);buttons('Retry status',poll);}}
  }
  function remoteName(id){return (REMOTES.remotes||[]).find(x=>x.id===id)?.name||id;}
  function registerStep(){
    if(currentRemote>=targets.length){finish();return;}
    const rid=targets[currentRemote];
    renderStep(2);content.append(element('h3','Register on '+remoteName(rid)));info('Register the installed driver without removing any existing configuration.');buttons('Register',()=>register(rid),'Skip Remote',()=>{results.push({rid,registration:'Skipped',setup:'Skipped'});currentRemote++;registerStep();});
  }
  async function register(rid){
    if(busy)return;lock(true);status('Checking registration…');
    try{
      const pre=await api('/api/remotes/'+encodeURIComponent(rid)+'/registration-preflight/'+encodeURIComponent(instanceId),{timeout:45000});
      if(!pre.ok)throw new Error((pre.issues||[]).map(x=>x.message).join('; ')||'Preflight failed');
      const result=await api('/api/remotes/'+encodeURIComponent(rid)+'/register',{method:'POST',body:JSON.stringify({integration_id:instanceId}),timeout:90000});
      if(!result.confirmed)throw new Error('Remote did not confirm registration. Check the Registration matrix.');
      results.push({rid,registration:'Registered',setup:'Not run'});
      await loadRegistrations();lock(false);
      if(setupWanted)configureStep(rid);else{results.at(-1).setup='Skipped';currentRemote++;registerStep();}
    }catch(error){status(error.message);lock(false);}
  }
  function configureStep(rid){
    renderStep(3);content.append(element('h3','Configure on '+remoteName(rid)));info('Complete the native setup requested by the integration, including pairing or credentials.');buttons('Configure integration',()=>{
      if(!openIntegrationSetup(instanceId,rid,outcome=>{
        if(!dialog.open)return;
        results.at(-1).setup=outcome==='OK'?'Configured':outcome==='ERROR'?'Failed':'Not completed';
        if(outcome==='OK'){currentRemote++;registerStep();}
        else status('Setup not completed. Retry or skip to continue.');
      }))status('Could not open integration setup. Refresh and retry.');
    },'Skip setup',()=>{results.at(-1).setup='Skipped';currentRemote++;registerStep();});
  }
  function finish(){
    renderStep(4);content.append(element('h3','Integration installed'));info('Instance: '+instanceId);
    for(const r of results){const row=element('p',remoteName(r.rid)+' — '+r.registration+' · '+r.setup);content.append(row);}
    if(!results.length)info('Registration and configuration skipped. Manage them later from Installed or Registrations.');
    buttons('Done',()=>{dialog.close();switchTab('installed');});
  }
  next.onclick=()=>{if(!busy&&action)action();};skip.onclick=()=>{if(!busy&&skipAction)skipAction();};
  close.onclick=()=>{if(!busy)dialog.close();};
  dialog.addEventListener('cancel',event=>{event.preventDefault();if(!busy)dialog.close();});
  dialog.addEventListener('close',()=>{generation++;clearTimeout(pollTimer);if(step>0&&config?.sourcePanel)closeModal(config.sourcePanel);if(step>0){hideAllWorkspacePanels();switchTab('installed');}config=null;jobId=null;instanceId=null;action=null;skipAction=null;content.replaceChildren();busy=false;});
  window.openInstallWizard=value=>{
    if(dialog.open)return;
    config=value;jobId=null;instanceId=null;results=[];targets=[];generation++;lock(false);e('Name').textContent=value.label;dialog.showModal();summary();
  };
})();
