/* Native Remote integration configuration, independent of container settings. */
(() => {
  'use strict';
  const dialog = document.createElement('dialog');
  dialog.className = 'dialog integration-setup-dialog';
  dialog.setAttribute('aria-labelledby','integrationSetupTitle');
  dialog.innerHTML = '<div class="dialog-head"><div class="dialog-icon">'+msIcon('settings')+'</div><div><h2 class="dialog-title" id="integrationSetupTitle">Configure integration</h2><div class="dialog-detail" id="integrationSetupName"></div></div></div><div class="dialog-body"><div class="field"><label for="integrationSetupRemote">Remote</label><select id="integrationSetupRemote"></select></div><p id="integrationSetupStatus" role="status" aria-live="polite"></p><p id="integrationSetupError" role="alert" hidden></p><form id="integrationSetupForm"></form></div><div class="dialog-foot"><button type="button" class="btn btn-line" id="integrationSetupClose">Close</button><button type="button" class="btn btn-danger" id="integrationSetupAbort" hidden>Abort setup</button><button type="submit" form="integrationSetupForm" class="btn btn-primary" id="integrationSetupNext" hidden>Continue</button></div>';
  document.body.appendChild(dialog);
  const el = id => document.getElementById('integrationSetup'+id);
  const remote = el('Remote'), form = el('Form'), next = el('Next'), abort = el('Abort'), close = el('Close');
  let finishCallback=null;
  let instance, session, metadata, timer, generation=0, busy=false, action=null, signature='', leaseAt=0, pollErrors=0, pollInFlight=false;
  const text = value => typeof value==='string'?value:String(value?.en ?? Object.values(value||{})[0] ?? '');
  const active = s => !!s && ['NEW','SETUP','WAIT_USER_ACTION'].includes(s.state);
  const path = () => '/api/remotes/'+encodeURIComponent(remote.value)+'/instances/'+encodeURIComponent(instance.id)+'/setup';
  function status(message){el('Status').textContent=message;}
  function error(message=''){const e=el('Error');e.textContent=message;e.hidden=!message;}
  function button(label, fn){next.textContent=label;next.hidden=!fn;action=fn;}
  function lock(value){busy=value;next.disabled=value;abort.disabled=value;close.disabled=value;remote.disabled=value||active(session)||!!finishCallback; for(const input of form.elements)input.disabled=value;}
  function resetForm(){form.replaceChildren();button('',null);signature='';}
  function paragraph(value){const p=document.createElement('p');p.className='integration-setup-text';p.textContent=text(value);form.appendChild(p);return p;}
  function fields(page){
    if(page?.title){const h=document.createElement('h3');h.textContent=text(page.title);form.appendChild(h);}
    const controls=[];
    for(const field of page?.settings||[]){
      const spec=field.field||{},kind=['label','text','textarea','password','number','checkbox','dropdown'].find(k=>Object.hasOwn(spec,k));
      if(!kind){paragraph('Unsupported field: '+text(field.label));return null;}
      const cfg=spec[kind]||{};
      if(kind==='label'){paragraph(cfg.value);continue;}
      const wrap=document.createElement('div');wrap.className='field';
      const label=document.createElement('label');label.textContent=text(field.label)||field.id;label.htmlFor='integration-setup-field-'+controls.length;
      let input;
      if(kind==='dropdown'){
        input=document.createElement('select');
        if(cfg.value==null){const placeholder=new Option('Select an option','');placeholder.disabled=true;placeholder.selected=true;input.add(placeholder);}
        for(const item of cfg.items||[])input.add(new Option(text(item.label)||String(item.id),String(item.id)));
        if(cfg.value!=null)input.value=String(cfg.value);
        input.required=true;
      } else {
        input=document.createElement(kind==='textarea'?'textarea':'input');
        if(kind!=='textarea')input.type=kind;
        if(kind==='checkbox')input.checked=cfg.value===true||cfg.value==='true';
        else input.value=cfg.value==null?'':String(cfg.value);
        if(kind==='password')input.autocomplete='off';
        if(kind==='number'){if(cfg.min!=null)input.min=cfg.min;if(cfg.max!=null)input.max=cfg.max;input.step=cfg.steps??(cfg.decimals!=null?Math.pow(10,-cfg.decimals):'any');}
        if(kind==='text'||kind==='password'){if(cfg.regex)input.pattern=cfg.regex;}
      }
      input.id=label.htmlFor;wrap.append(label,input);
      if(kind==='number'&&cfg.unit){const unit=document.createElement('small');unit.textContent=text(cfg.unit);wrap.appendChild(unit);}
      form.appendChild(wrap);controls.push([String(field.id),input,kind]);
    }
    return ()=>Object.fromEntries(controls.map(([id,input,kind])=>[id,kind==='checkbox'?String(input.checked):input.value]));
  }
  function showConfirmation(page){
    if(page.title){const h=document.createElement('h3');h.textContent=text(page.title);form.appendChild(h);}
    if(page.message1)paragraph(page.message1);
    // Only render bounded raster images; never inject driver-supplied HTML or SVG.
    if(typeof page.image==='string'&&page.image.length<=262144){
      const raw=page.image.replace(/\s/g,'');let mime='';
      if(raw.startsWith('iVBORw0KGgo'))mime='image/png';
      else if(raw.startsWith('/9j/'))mime='image/jpeg';
      else if(raw.startsWith('R0lGOD'))mime='image/gif';
      else if(raw.startsWith('UklGR'))mime='image/webp';
      if(mime){const img=document.createElement('img');img.src='data:'+mime+';base64,'+raw;img.alt='Integration confirmation image';img.className='integration-setup-image';form.appendChild(img);}
      else paragraph('The driver supplied an unsupported confirmation image.');
    }
    if(page.message2)paragraph(page.message2);
  }
  function schedule(){
    clearTimeout(timer);
    if(!dialog.open||!active(session))return;
    timer=setTimeout(poll,Math.min(1500,Math.max(250,(Number(session.keepalive_timeout_sec)||300)*100)));
  }
  function apply(data,force=false){
    if(!data||typeof data.state!=='string')throw new Error('Remote did not return setup status');
    session=data;abort.hidden=!active(session);remote.disabled=active(session)||!!finishCallback;
    status(({NEW:'Preparing integration…',SETUP:'Configuring integration…',WAIT_USER_ACTION:'Your input is required.',OK:'Configuration completed successfully.',ERROR:'Configuration failed.'})[data.state]||data.state);
    if(data.setup_limit_active&&data.setup_expires_in_sec!=null)status(el('Status').textContent+' Remote battery limit: '+data.setup_expires_in_sec+' seconds remaining.');
    error(text(data.error_message)|| (data.error&&data.error!=='NONE'?String(data.error):''));
    const key=JSON.stringify([data.state,data.require_user_action,data.error,data.error_message]);
    if(force||signature!==key){
      resetForm();signature=key;
      if(data.state==='WAIT_USER_ACTION'){
        const request=data.require_user_action||{};
        if(request.input){const values=fields(request.input);if(values)button('Continue',()=>send('PUT',{input_values:values()}));else error('This driver uses an unsupported field. Use the Remote web configurator.');}
        else if(request.confirmation){showConfirmation(request.confirmation);button('Confirm',()=>send('PUT',{confirm:true}));}
        else error('Unsupported setup action. Use the Remote web configurator.');
      }else if(data.state==='OK'){
        paragraph('The Remote confirmed that integration setup is complete.');
        loadRegistrations().catch(()=>{});
      }else if(data.state==='ERROR'){
        button('Start again',loadMetadata);
      }
    }
    schedule();
  }
  async function poll(){
    if(!dialog.open||!active(session))return;
    if(busy||pollInFlight){schedule();return;}
    const g=generation;pollInFlight=true;
    try{
      const lease=Number(session.keepalive_timeout_sec)||0;
      const renew=lease>0&&Date.now()-leaseAt>=Math.max(250,lease*1000/4);
      const data=await api(path()+(renew?'/keepalive':'/status'),{method:renew?'PUT':'GET',timeout:30000});
      if(g!==generation||!dialog.open||busy)return;
      if(renew)leaseAt=Date.now();
      pollErrors=0;apply(data);
    }catch(e){
      if(g!==generation||!dialog.open||busy)return;
      if(e.status===404){session=null;abort.hidden=true;resetForm();remote.disabled=!!finishCallback;status('Setup session is no longer available. Its final result could not be verified.');button('Reload setup',loadMetadata);}
      else {pollErrors++;error('Could not read setup status: '+e.message);if(pollErrors>=3)status('Waiting for the Remote connection…');schedule();}
    }finally{pollInFlight=false;}
  }
  async function send(method,body){
    if(busy)return;
    const g=++generation;clearTimeout(timer);lock(true);error('');
    try{
      const data=await api(path(),{method,body:JSON.stringify(body),timeout:60000});
      if(g!==generation||!dialog.open)return;
      leaseAt=Date.now();apply(data,true);
    }catch(e){
      if(g!==generation||!dialog.open)return;
      error(e.message);
      if(method==='POST'&&(e.status===409||e.transport||!e.status)){
        // A start may have succeeded even if its response was lost. Reload, never repeat automatically.
        button('Reload setup',loadMetadata);
      }
    }finally{if(g===generation){lock(false);schedule();}}
  }
  function initial(){
    resetForm();status('Enter the settings requested by this integration.');
    const values=fields(metadata.schema);
    if(!values){error('Unsupported settings field. Use the Remote web configurator.');return;}
    if(!metadata.schema)paragraph('This driver has no initial settings. It may ask for additional information after starting.');
    const label=document.createElement('label');label.className='checkline';
    const checkbox=document.createElement('input');checkbox.type='checkbox';checkbox.checked=Number(metadata.instance_count)>0;
    label.append(checkbox,document.createTextNode(' Reconfigure existing integration'));form.appendChild(label);
    button('Start setup',()=>send('POST',{setup_data:values(),reconfigure:checkbox.checked}));
  }
  async function loadMetadata(){
    if(busy)return;
    const g=++generation;clearTimeout(timer);session=null;metadata=null;abort.hidden=true;resetForm();error('');status('Loading driver settings…');lock(true);
    try{
      metadata=await api(path(),{timeout:60000});
      if(g!==generation||!dialog.open)return;
      if(active(metadata.session)){
        status('A setup session is already running on this Remote.');
        paragraph('Resume the existing session or close this dialog. No new session will be started automatically.');
        button('Resume setup',()=>{leaseAt=0;apply(metadata.session,true);});
      }else initial();
    }catch(e){if(g===generation){status('Configuration unavailable.');error(e.message);button('Retry',loadMetadata);}}
    finally{if(g===generation)lock(false);}
  }
  form.addEventListener('submit',event=>{event.preventDefault();if(!busy&&action&&form.reportValidity())action();});
  remote.addEventListener('change',loadMetadata);
  abort.addEventListener('click',async()=>{
    if(busy||!active(session))return;
    const g=++generation;clearTimeout(timer);lock(true);
    try{await api(path(),{method:'DELETE',timeout:60000});if(g!==generation)return;session=null;abort.hidden=true;resetForm();error('');status('Setup abort requested.');button('Reload setup',loadMetadata);}
    catch(e){if(g===generation)error(e.message);}
    finally{if(g===generation){lock(false);schedule();}}
  });
  close.addEventListener('click',()=>{if(!busy)dialog.close();});
  dialog.addEventListener('cancel',e=>{e.preventDefault();if(!busy)dialog.close();});
  dialog.addEventListener('close',()=>{const outcome=session?.state||'closed',done=finishCallback;finishCallback=null;generation++;clearTimeout(timer);form.replaceChildren();session=null;metadata=null;instance=null;busy=false;action=null;if(done)done(outcome);});
  document.addEventListener('visibilitychange',()=>{if(!document.hidden&&dialog.open&&active(session)&&!busy){clearTimeout(timer);leaseAt=0;poll();}});
  window.openIntegrationSetup=(id,remoteId,onFinished)=>{
    if(dialog.open)return;
    instance=INSTALLED.find(i=>i.id===id);if(!instance)return;
    const remotes=REMOTES.remotes||[];if(!remotes.length){toast('Add and register a Remote first','bad');return;}
    el('Name').textContent=instance.label||instance.name||id;
    remote.replaceChildren(...remotes.map(r=>new Option(r.name||r.host||r.id,r.id)));
    const registered=(REGS[id]||[]).find(r=>remotes.some(x=>x.id===r.remote_id));
    remote.value=remoteId||registered?.remote_id||REMOTES.active||remotes[0].id;
    if(!remote.value)remote.value=remotes[0].id;
    finishCallback=typeof onFinished==='function'?onFinished:null;
    dialog.showModal();loadMetadata();return true;
  };
})();
