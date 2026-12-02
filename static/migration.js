/* Native integration migration wizard. */
(() => {
  const panel = document.createElement('dialog');
  panel.className = 'instance-details-dialog migration-dialog';
  panel.innerHTML = '<div class="instance-details-head"><div><h2 class="integration-row-title">Migrate Remote integration</h2><p class="integration-row-sub">Replace references without deleting the original integration</p></div><button class="btn btn-line" data-close>Close</button></div><div class="details migration-body"></div>';
  document.body.appendChild(panel);
  const body = panel.querySelector('.migration-body');
  panel.querySelector('[data-close]').onclick = () => panel.close();
  let inventory = [], preview = null, serial = 0;
  const name = x => typeof x === 'object' && x ? (x.en || Object.values(x)[0]) : x;
  const option = (v, label) => '<option value="'+esc(v)+'">'+esc(label)+'</option>';
  const err = e => { const el=body.querySelector('[data-error]'); if(el)el.textContent=e.message; else body.textContent=e.message; };
  const remoteId = () => body.querySelector('[data-remote]').value;
  const sourceId = () => body.querySelector('[data-source]').value;
  const targetId = () => body.querySelector('[data-target]').value;
  const mapping = () => Object.fromEntries([...body.querySelectorAll('[data-entity]')].map(e=>[e.dataset.entity,e.value]).filter(x=>x[1]));
  function invalidate(){preview=null;const b=body.querySelector('[data-apply]');if(b)b.disabled=true;const r=body.querySelector('[data-result]');if(r)r.textContent='Generate a new preview after changing the mapping.';}
  function entities(map={}){
    const src=inventory.find(x=>x.integration_id===sourceId()), dst=inventory.find(x=>x.integration_id===targetId());
    const container=body.querySelector('[data-mapping]');
    container.innerHTML=(src?.entities||[]).map(e=>{
      const choices=(dst?.entities||[]).filter(t=>t.entity_type===e.entity_type&&(e.features||[]).every(f=>(t.features||[]).includes(f)));
      return '<div class="migration-map-row"><div><strong>'+esc(name(e.name)||e.entity_id)+'</strong><div class="hint mono">'+esc(e.entity_id)+'</div></div><select data-entity="'+esc(e.entity_id)+'">'+option('','Choose compatible entity')+choices.map(t=>option(t.entity_id,(name(t.name)||t.entity_id)+' · '+t.entity_id)).join('')+'</select></div>';
    }).join('');
    container.querySelectorAll('select').forEach(el=>{el.value=map[el.dataset.entity]||'';el.onchange=invalidate;});
  }
  async function load(){
    const token=++serial;invalidate();body.querySelector('[data-error]').textContent='Reading Remote inventory…';
    try{
      const data=await api('/api/remotes/'+encodeURIComponent(remoteId())+'/migration/inventory');
      if(token!==serial)return;
      inventory=data;
      const src=body.querySelector('[data-source]'),dst=body.querySelector('[data-target]');
      src.innerHTML=option('','Select on-Remote integration')+data.filter(x=>['LOCAL','CUSTOM'].includes(x.driver_type.toUpperCase())).map(x=>option(x.integration_id,name(x.name)+' · '+x.integration_id)).join('');
      dst.innerHTML=option('','Select external integration')+data.filter(x=>x.driver_type.toUpperCase()==='EXTERNAL').map(x=>option(x.integration_id,name(x.name)+' · '+x.integration_id)).join('');
      body.querySelector('[data-error]').textContent='';entities();
    }catch(e){if(token===serial)err(e);}
  }
  async function plan(suggest){
    if(!sourceId()||!targetId())return err(new Error('Choose both integrations.'));
    const token=++serial, rid=remoteId(),source=sourceId(),target=targetId();
    invalidate();body.querySelector('[data-error]').textContent='Scanning Remote configuration…';
    try{
      const data=await api('/api/remotes/'+encodeURIComponent(rid)+'/migration/preview',{method:'POST',body:JSON.stringify({source,target,mapping:suggest?null:mapping()})});
      if(token!==serial||rid!==remoteId()||source!==sourceId()||target!==targetId())return;
      preview=data;entities(data.mapping);body.querySelector('[data-error]').textContent='';
      body.querySelector('[data-result]').innerHTML='<h4>Migration preview</h4><p>'+Object.keys(data.mapping).length+' mapped entities · '+data.usage.length+' affected configuration objects · '+data.changes+' write stages</p>'+
        data.blockers.map(x=>'<p class="migration-error">'+esc(x)+'</p>').join('')+
        data.usage.map(x=>'<div class="migration-usage"><strong>'+esc(x.label)+'</strong><div class="hint mono">'+esc(x.path)+'</div><div class="hint">'+esc(x.entities.join(', '))+'</div></div>').join('');
      body.querySelector('[data-apply]').disabled=!!data.blockers.length;
    }catch(e){if(token===serial)err(e);}
  }
  window.openMigration = async () => {
    serial++;preview=null;
    body.innerHTML='<p class="hint">First install and register the external integration on this Remote, finish its setup, and configure its entities. The source stays installed. Keep the Remote awake and idle; backup temporarily interrupts integrations.</p><div class="field"><label>Install isolated external target (optional)</label><select data-install-target></select><button class="btn btn-line btn-sm" data-install>Build isolated target</button><p class="hint">Use this when the original and external driver IDs would collide. Requires a source repository with patchable driver metadata.</p></div><div class="field"><label>Remote</label><select data-remote>'+option('','Select Remote')+(REMOTES.remotes||[]).map(r=>option(r.id,r.name||r.host)).join('')+'</select></div><div class="field"><label>Source integration</label><select data-source></select></div><div class="field"><label>External integration</label><select data-target></select></div><div class="migration-error" data-error></div><div data-mapping></div><div class="migration-actions"><button class="btn btn-line" data-suggest>Suggest mappings</button><button class="btn btn-line" data-preview>Scan references</button><button class="btn btn-primary" data-apply disabled>Back up and migrate</button></div><div data-result></div><section data-history></section>';
    body.querySelector('[data-remote]').onchange=()=>{if(remoteId())load();};
    for(const k of ['source','target'])body.querySelector('[data-'+k+']').onchange=()=>{serial++;invalidate();entities();};
    body.querySelector('[data-suggest]').onclick=()=>plan(true);
    body.querySelector('[data-preview]').onclick=()=>plan(false);
    body.querySelector('[data-apply]').onclick=async()=>{
      if(!preview||preview.blockers.length)return;
      if(!confirm('Back up the Remote and replace the reviewed references? Do not use the Remote or edit its configuration during migration. The old integration will not be deleted.'))return;
      const btn=body.querySelector('[data-apply]');btn.disabled=true;
      try{
        const result=await api('/api/remotes/'+encodeURIComponent(remoteId())+'/migration/apply',{method:'POST',body:JSON.stringify({source:sourceId(),target:targetId(),mapping:mapping(),digest:preview.digest,confirmed:true})});
        panel.close();followJob(result.job_id,'Remote integration migration');
      }catch(e){err(e);}
    };
    const installSelect=body.querySelector('[data-install-target]');
    installSelect.innerHTML=option('','Choose catalog integration')+(REGISTRY.integrations||[]).filter(i=>i.repository).map(i=>option(i.id,name(i.name)||i.id)).join('');
    body.querySelector('[data-install]').onclick=async()=>{if(!installSelect.value)return err(new Error('Choose a catalog integration.'));if(!confirm('Build a separate external instance with a unique driver ID?'))return;try{const result=await api('/api/integrations/'+encodeURIComponent(installSelect.value)+'/migration-target',{method:'POST',body:JSON.stringify({})});panel.close();followJob(result.job_id,'Install migration target');}catch(e){err(e);}};
    panel.showModal();
    try{
      const history=await api('/api/migrations');
      body.querySelector('[data-history]').innerHTML='<h4>Migration history</h4>'+history.map(h=>'<div class="migration-usage"><strong>'+esc(h.source)+' → '+esc(h.target)+'</strong><div class="hint">'+esc(h.status)+'</div>'+(h.backup?'<button class="btn btn-line btn-sm" data-backup="'+esc(h.id)+'">Download Remote backup</button>':'')+'</div>').join('');
      body.querySelectorAll('[data-backup]').forEach(b=>b.onclick=async()=>{try{const accessToken=token();const r=await fetch('/api/migrations/'+encodeURIComponent(b.dataset.backup)+'/backup',{headers:accessToken?{'Authorization':'Bearer '+accessToken}:{}});if(!r.ok)throw Error('Backup download failed');const url=URL.createObjectURL(await r.blob()),a=document.createElement('a');a.href=url;a.download='remote-migration-'+b.dataset.backup+'.tar.gz';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}catch(e){err(e);}});
    }catch(e){err(e);}
  };
  const controls=document.querySelector('.view-switch');
  if(controls){const b=document.createElement('button');b.className='btn btn-line btn-sm';b.textContent='Migrate from Remote';b.onclick=openMigration;controls.parentElement.appendChild(b);}
})();