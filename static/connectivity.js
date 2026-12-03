/* On-demand live checks and journal recovery for the selected integration. */
(() => {
  const dialog = document.createElement('dialog');
  dialog.className = 'dialog integration-setup-dialog connectivity-dialog';
  dialog.setAttribute('aria-labelledby','connectivityTitle');
  dialog.innerHTML = '<div class="dialog-head"><div class="dialog-icon">'+msIcon('monitor_heart')+'</div><div><h2 class="dialog-title" id="connectivityTitle">Connection diagnostics</h2><p class="dialog-detail" id="connectivityName"></p></div></div><div class="dialog-body"><p id="connectivityStatus" role="status" aria-live="polite"></p><div id="connectivityResults"></div></div><div class="dialog-foot"><button class="btn btn-line" id="connectivityClose">Close</button><button class="btn btn-line" id="connectivityRefresh">Run checks</button><button class="btn btn-primary" id="connectivityRecover" hidden>Retry deployment recovery</button></div>';
  document.body.appendChild(dialog);
  const el=id=>document.getElementById('connectivity'+id);
  let instanceId='', sequence=0, busy=false;
  const labels={ok:'Passed',error:'Failed',unknown:'Not verified',pending:'Pending',auth_required:'Authentication required',not_registered:'Unregistered',idle:'Idle / standby',not_configured:'Setup required'};
  function item(title, result){
    const row=document.createElement('div');row.className='connectivity-row';
    const body=document.createElement('div'), head=document.createElement('strong'), detail=document.createElement('p');
    head.textContent=title;
    detail.textContent=result?.detail||'No status received';
    if(result?.driver_version)detail.textContent+=' · Driver '+result.driver_version;
    if(result?.api_version)detail.textContent+=' · API '+result.api_version;
    body.append(head,detail);
    const badge=document.createElement('span');const status=result?.status||'unknown';
    badge.className='state-pill '+(status==='ok'?'good':status==='error'?'bad':'warn');
    badge.textContent=labels[status]||status;
    row.append(body,badge);return row;
  }
  function section(title){const h=document.createElement('h3');h.textContent=title;el('Results').appendChild(h);}
  function message(value){const p=document.createElement('p');p.className='hint';p.textContent=value;el('Results').appendChild(p);}
  function controls(value){busy=value;el('Refresh').disabled=value;el('Recover').disabled=value;}
  async function check(){
    if(busy||!dialog.open)return;
    const g=++sequence;controls(true);el('Recover').hidden=true;el('Results').replaceChildren();el('Status').textContent='Checking Docker, TCP, Integration API and registered Remotes…';
    try{
      const data=await api('/api/instances/'+encodeURIComponent(instanceId)+'/connectivity',{timeout:45000});
      if(g!==sequence||!dialog.open)return;
      el('Status').textContent='Checked '+new Date(data.checked_at).toLocaleString();
      if(data.recovery_pending&&!data.busy){
        message('A deployment recovery journal is present. Retry recovery before making further changes to this integration.');
        el('Recover').hidden=false;
      }
      section('Local integration');
      el('Results').append(item('Docker container',data.container),item('TCP listener',data.tcp),item('Integration WebSocket protocol',data.websocket));
      if(data.websocket?.status==='auth_required')message('The installer cannot read the integration token stored on a Remote. Check the Remote driver state for authenticated connectivity.');
      section('Remote registrations and driver connections');
      if(!data.remotes?.length)message(data.busy?'Remote checks deferred during deployment.':'No configured Remote status available.');
      for(const r of data.remotes||[]){
        const h=document.createElement('h4');h.textContent=r.name+(r.version?' · '+r.version:'');
        el('Results').append(h,item('Registration',r.registration),item('Driver connection',r.connection));
      }
      message('IDLE and NOT_CONFIGURED are reported separately from errors. This is a live point-in-time check, not a cached container health indicator.');
    }catch(e){if(g===sequence)el('Status').textContent='Checks failed: '+e.message;}
    finally{if(g===sequence)controls(false);}
  }
  el('Refresh').addEventListener('click',check);
  el('Close').addEventListener('click',()=>dialog.close());
  dialog.addEventListener('close',()=>{sequence++;busy=false;el('Results').replaceChildren();});
  el('Recover').addEventListener('click',async()=>{
    if(busy)return;
    const id=instanceId;controls(true);
    try{
      const result=await api('/api/instances/'+encodeURIComponent(id)+'/deployment-recovery',{method:'POST'});
      if(dialog.open)dialog.close();
      if(result.job_id)followJob(result.job_id,'Recovering deployment '+id);
      else refreshInstalledData(true);
    }catch(e){el('Status').textContent='Recovery could not start: '+e.message;}
    finally{controls(false);}
  });
  window.openConnectionDiagnostics=id=>{
    if(dialog.open)return;
    instanceId=id;el('Name').textContent=INSTALLED.find(i=>i.id===id)?.label||id;
    dialog.showModal();check();
  };
  window.renderDeploymentRecovery=rows=>{
    const notice=document.getElementById('deploymentRecoveryNotice');
    if(!notice)return;
    notice.replaceChildren();notice.hidden=!rows.length;
    if(!rows.length)return;
    const heading=document.createElement('strong');heading.textContent='Deployment recovery required';notice.appendChild(heading);
    for(const row of rows){
      const button=document.createElement('button');button.className='btn btn-line btn-sm';button.textContent='Review '+row.instance_id;
      button.addEventListener('click',()=>window.openConnectionDiagnostics(row.instance_id));notice.appendChild(button);
    }
  };
})();
