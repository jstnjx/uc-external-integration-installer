/* Historical monitoring, recovery, advanced runtime and encrypted backups. */
(() => {
  'use strict';
  const enc=encodeURIComponent, E=id=>document.getElementById(id);
  const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!=null)n.textContent=String(text);if(cls)n.className=cls;return n;};
  const p=(text,cls='hint')=>el('p',text,cls);
  const btn=(text,fn,kind='line')=>{const b=el('button',text,'btn btn-'+kind+' btn-sm');b.type='button';b.onclick=fn;return b;};
  const name=id=>INSTALLED.find(i=>i.id===id)?.label||INSTALLED.find(i=>i.id===id)?.name||id;
  const path=(id,endpoint)=>'/api/instances/'+enc(id)+'/'+endpoint;
  const json=(method,value)=>({method,body:JSON.stringify(value),timeout:60000});
  const bytes=value=>value==null?'Unavailable':fmtBytes(value);
  const date=value=>value?new Date(value*1000).toLocaleString():'Never';
  const modal=(title,subtitle='')=>InstallerUI.modal(title,subtitle,'wide');
  function field(body,title,input,hint=''){
    input.setAttribute('aria-label',title);
    const row=el('label',null,'p1-field');row.append(el('span',title),input);
    if(hint)row.append(p(hint));body.append(row);return input;
  }
  function input(body,title,value='',type='text',hint=''){
    const n=el('input');n.type=type;n.value=value??'';return field(body,title,n,hint);
  }
  function number(body,title,value,min,max,step=1,hint=''){
    const n=input(body,title,value,'number',hint);n.min=min;n.max=max;n.step=step;return n;
  }
  function select(body,title,options,value,hint=''){
    const n=el('select');for(const opt of options){const o=el('option',Array.isArray(opt)?opt[1]:opt);o.value=Array.isArray(opt)?opt[0]:opt;n.append(o);}
    n.value=value;return field(body,title,n,hint);
  }
  function check(body,title,checked=false){
    const row=el('label',null,'p1-choice'),c=el('input');c.type='checkbox';c.checked=checked;row.append(c,el('span',title));body.append(row);return c;
  }
  function busy(m,button,fn){
    button.disabled=true;m.close.disabled=true;
    return Promise.resolve().then(fn).catch(error=>{const old=m.body.querySelector('.p2-error');if(old)old.remove();m.body.append(p(error.message,'p1-warning p2-error'));}).finally(()=>{if(m.d.open){button.disabled=false;m.close.disabled=false;}});
  }
  function saveAction(m,title,fn,kind='primary'){
    const button=btn(title,()=>busy(m,button,fn),kind);m.foot.append(button);return button;
  }
  const pretty=data=>el('pre',JSON.stringify(data,null,2),'p1-log');
  function appendValues(root,rows){const grid=el('div',null,'ui-key-values');for(const [key,value] of rows){const line=el('div',null,'ui-key-value');line.append(el('span',key,'hint'),el('span',value??'—'));grid.append(line);}root.append(grid);}
  const section=(body,title,description='')=>{const box=el('section',null,'p2-section');box.append(el('h3',title));if(description)box.append(p(description));body.append(box);return box;};
  function showJob(m,result,title){m.d.close();followJob(result.job_id,title);}
  // Historical resource monitoring. Null values remain gaps, not zeros.
  const selected=new Set();
  let selectedInitialized=false,history=null,metricRequest=0,lastMetricKey='';
  const palette=['#faff69','#5bb5ff','#59d9a0','#ef9d4f','#bca4ff','#f17da7','#7ce0ed','#e6e6e6'];
  function syncMetricChoices(){
    const root=E('metricsInstances'), ids=INSTALLED.map(i=>[i.id,i.label||i.name||i.id]);
    if(!selectedInitialized&&ids.length){ids.slice(0,8).forEach(i=>selected.add(i[0]));selectedInitialized=true;}
    for(const id of [...selected])if(!ids.some(i=>i[0]===id))selected.delete(id);
    const key=JSON.stringify([ids,[...selected]]);if(root.dataset.signature===key)return;root.dataset.signature=key;root.replaceChildren();
    for(const [id,title] of ids){const c=check(root,title,selected.has(id));c.onchange=()=>{if(c.checked&&selected.size>=20){c.checked=false;toast('Select at most 20 integrations','bad');return;}c.checked?selected.add(id):selected.delete(id);loadMetrics();};}
    if(!ids.length)root.append(p('Install an integration to start collecting samples.'));
  }
  const formatMetric=(key,v)=>{
    if(v==null)return '—';
    if(['mem_used','net_rx','net_tx'].includes(key))return bytes(v);
    if(key==='cpu_pct')return v.toFixed(1)+'%';
    if(key==='uptime')return (v/3600).toFixed(1)+' h';
    return String(Math.round(v*10)/10);
  };
  window.openInstanceMetrics=id=>{selectedInitialized=true;selected.clear();selected.add(id);switchTab('metrics');};
  window.loadMetrics=async()=>{
    syncMetricChoices();const g=++metricRequest,ids=[...selected],hours=Number(E('metricsHours').value),status=E('metricsStatus');
    if(!ids.length){history=null;renderChart();status.textContent='Select integrations to compare.';return;}
    status.textContent='Loading historical samples…';
    try{
      const data=await api('/api/metrics/history?hours='+hours+'&ids='+enc(ids.join(',')));
      if(g!==metricRequest)return;history=data;lastMetricKey=JSON.stringify([ids,hours]);renderChart();
      status.textContent='Samples every minute · '+data.retention_days+'-day retention · Chart buckets: '+data.bucket_seconds+' s. Missing values are not estimated.';
    }catch(error){if(g===metricRequest){history=null;renderChart();status.textContent=error.message;}}
  };
  function renderChart(){
    const root=E('metricsChart'),summary=E('metricsSummary');root.replaceChildren();summary.replaceChildren();
    if(!history)return;
    const field=E('metricsField').value,all=Object.values(history.series||{}).flat();
    const points=all.filter(x=>typeof x[field]==='number'&&Number.isFinite(x[field]));
    if(!points.length){root.append(p('No samples for this metric yet. Host-network drivers may not expose per-container network counters.'));return;}
    const svgNS='http://www.w3.org/2000/svg',svg=document.createElementNS(svgNS,'svg');svg.setAttribute('viewBox','0 0 960 340');svg.setAttribute('role','img');svg.setAttribute('aria-label','Historical '+field+' by integration');root.append(svg);
    const add=(tag,attrs,text)=>{const n=document.createElementNS(svgNS,tag);for(const [k,v] of Object.entries(attrs))n.setAttribute(k,String(v));if(text!=null)n.textContent=text;svg.append(n);return n;};
    const right=935,left=100,top=18,bottom=292;
    const end=Date.now()/1000,start=end-history.hours*3600;
    const max=Math.max(1,...points.map(x=>x[field]));
    const sx=t=>left+Math.max(0,Math.min(1,(t-start)/(end-start)))*(right-left);
    const sy=v=>bottom-(Math.max(0,v)/max)*(bottom-top);
    for(let i=0;i<=4;i++){
      const v=max*i/4,y=sy(v);add('line',{x1:left,x2:right,y1:y,y2:y,stroke:'var(--line-2)'});
      add('text',{x:left-8,y:y+4,'text-anchor':'end',fill:'var(--muted)','font-size':11},formatMetric(field,v));
      const t=start+(end-start)*i/4,x=sx(t);add('text',{x,y:bottom+24,'text-anchor':i===0?'start':i===4?'end':'middle',fill:'var(--muted)','font-size':11},new Date(t*1000).toLocaleString([],history.hours>24?{month:'short',day:'numeric'}:{hour:'2-digit',minute:'2-digit'}));
    }
    const legend=el('div',null,'p2-legend');root.append(legend);
    (history.instances||[]).forEach((item,index)=>{
      const rows=history.series[item.id]||[],color=palette[index%palette.length];
      let line='',last=null;
      for(const row of rows){
        const value=row[field];
        if(typeof value!=='number'||!Number.isFinite(value)){last=null;continue;}
        const x=sx(row.ts),y=sy(value);
        if(last&&row.ts-last.ts<=history.bucket_seconds*1.6){
          // Counter resets must not be presented as a continuous cumulative increase.
          if(['net_rx','net_tx','uptime','restarts'].includes(field)&&value<last[field])line+=' M'+x+' '+y;
          else line+=' L'+x+' '+y;
        }else line+=' M'+x+' '+y;
        last=row;
      }
      add('path',{d:line,fill:'none',stroke:color,'stroke-width':2,'stroke-linecap':'round','stroke-linejoin':'round'});
      const valid=rows.filter(r=>typeof r[field]==='number'),latest=valid.at(-1),lastState=rows.at(-1);
      if(valid.length===1)add('circle',{cx:sx(latest.ts),cy:sy(latest[field]),r:4,fill:color});
      const key=el('span');const marker=el('i');marker.style.background=color;key.append(marker,document.createTextNode(item.name));legend.append(key);
      const card=el('article',null,'p2-section');card.append(el('h4',item.name),p('Latest: '+formatMetric(field,latest?.[field])),p('Health: '+(lastState?.health||'unknown')+' · '+(lastState?.status||'no samples')),p('Non-running or unhealthy samples: '+rows.reduce((n,r)=>n+(r.unhealthy_samples||0),0)),btn('Recovery policy',()=>openRecoveryPolicy(item.id)));summary.append(card);
    });
  }
  E('metricsHours').onchange=loadMetrics;E('metricsField').onchange=renderChart;
  // Recovery policy --------------------------------------------------------
  window.openRecoveryPolicy=async id=>{
    const m=modal('Automatic recovery policy',name(id)),status=p('Loading policy…');m.body.append(status);
    try{
      const data=await api(path(id,'recovery-policy'));if(!m.d.open)return;status.remove();
      const policy=data.policy,enabled=check(m.body,'Enable automatic recovery',policy.enabled);
      m.body.append(p('Only verified failures trigger recovery. Idle, setup-required, offline and authentication-required states are not failures. A manual Stop suspends recovery until the integration is started again.'));
      const state=section(m.body,'Recovery state');
      state.append(p(data.suspended?'Suspended after manual stop':data.latched?'Retry limit reached — manual reset required':policy.enabled?'Active policy':'Disabled'),p('Consecutive failures: '+data.failures+' · Recent attempts: '+data.attempts.length),p('Next eligible attempt: '+date(data.next_attempt)),p('Last result: '+(data.last_result||'None')));
      const container=select(m.body,'Unhealthy or crashing container',['off','restart'],policy.container);
      const protocol=select(m.body,'Integration API failure',['off','restart'],policy.protocol);
      const remote=select(m.body,'Repeated matching Remote connection errors',['off','reconnect','restart'],policy.remote);
      const threshold=number(m.body,'Consecutive failed checks',policy.failure_threshold,2,20);
      const max=number(m.body,'Maximum attempts per window',policy.max_attempts,1,10);
      const delay=number(m.body,'Initial backoff (seconds)',policy.base_delay,30,3600);
      const ceiling=number(m.body,'Maximum backoff (seconds)',policy.max_delay,60,86400);
      const windowSeconds=number(m.body,'Retry window (seconds)',policy.window_seconds,300,604800);
      const reset=check(m.body,'Reset retry budget and crash-loop protection',false);
      saveAction(m,'Save policy',async()=>{
        await api(path(id,'recovery-policy'),json('PUT',{policy:{enabled:enabled.checked,container:container.value,protocol:protocol.value,remote:remote.value,failure_threshold:Number(threshold.value),max_attempts:Number(max.value),base_delay:Number(delay.value),max_delay:Number(ceiling.value),window_seconds:Number(windowSeconds.value)},reset:reset.checked}));
        toast('Recovery policy saved','ok');m.d.close();
      });
    }catch(error){status.textContent=error.message;}
  };
  // Advanced runtime ------------------------------------------------------
  function listEditor(body,title,rows,columns,defaults){
    const box=section(body,title),list=el('div',null,'p2-list-editor');box.append(list);
    function add(row){
      const item=el('div',null,'p2-editor-row'),fields={};
      for(const column of columns){
        let n;
        if(column.type==='select')n=select(item,column.label,column.options,row[column.key]??defaults[column.key]);
        else if(column.type==='checkbox')n=check(item,column.label,!!row[column.key]);
        else n=input(item,column.label,row[column.key]??defaults[column.key],column.type||'text');
        fields[column.key]=n;
      }
      item.append(btn('Remove',()=>item.remove(),'danger'));list.append(item);item.fields=fields;
    }
    for(const row of rows||[])add(row);
    box.append(btn('Add',()=>add({...defaults})));
    return ()=>[...list.children].map(row=>Object.fromEntries(columns.map(c=>[c.key,c.type==='checkbox'?row.fields[c.key].checked:c.type==='number'?Number(row.fields[c.key].value):(c.preserve?row.fields[c.key].value:row.fields[c.key].value.trim())])));
  }
  async function containerSettings(id,expanded=false){
    const item=INSTALLED.find(i=>i.id===id);if(!item)return;
    const m=modal('Container settings',name(id)),status=p('Loading container settings…');m.body.append(status);
    try{
      const result=await api(path(id,'advanced-runtime'));if(!m.d.open)return;status.remove();const s=result.settings;
      m.body.append(p('Changes recreate the container using its exact installed image. Existing files are snapshotted and a failed replacement is rolled back.'));
      const integrationPort=number(m.body,'Integration port',item.port,1,65535);
      const envGroup=InstallerUI.disclose('Environment variables',m.body,Object.keys(item.env||{}).length>0);
      const env=listEditor(envGroup,'Variables',Object.entries(item.env||{}).map(([key,value])=>({key,value})),[{key:'key',label:'Name'},{key:'value',label:'Value',preserve:true}],{key:'',value:''});
      const runtime=InstallerUI.disclose('Advanced runtime',m.body,expanded);
      const cpu=number(runtime,'CPU limit (cores; blank = unlimited)',s.cpu??'',0.1,256,0.1);
      const mem=number(runtime,'Memory limit (MiB; blank = unlimited)',s.memory_mb??'',16,1048576);
      const restart=select(runtime,'Docker restart policy',['no','on-failure','always','unless-stopped'],s.restart);
      const retries=number(runtime,'On-failure retry limit (0 = unlimited)',s.restart_retries,0,100);
      const syncRestart=()=>{retries.closest('label').hidden=restart.value!=='on-failure';};restart.onchange=syncRestart;syncRestart();
      const network=select(runtime,'Networking',['host','bridge'],s.network,'Host networking is recommended for discovery/mDNS. Bridge mode publishes the integration port and optional mappings; some drivers require host mode.');
      const portGroup=InstallerUI.disclose('Additional port mappings',runtime,!!s.ports?.length);
      const ports=listEditor(portGroup,'Bridge ports',s.ports,[{key:'host',label:'Host port',type:'number'},{key:'container',label:'Container port',type:'number'},{key:'protocol',label:'Protocol',type:'select',options:['tcp','udp']}],{host:9999,container:9999,protocol:'tcp'});
      const mountGroup=InstallerUI.disclose('Persistent volumes',runtime,!!s.mounts?.length);
      const mounts=listEditor(mountGroup,'Managed volumes',s.mounts,[{key:'name',label:'Storage name'},{key:'target',label:'Container path'},{key:'read_only',label:'Read-only',type:'checkbox'}],{name:'data',target:'/data',read_only:false});
      mountGroup.append(p('Managed volumes reside inside this instance’s persistent runtime directory and are included in rollback and portable backups.'));
      const deviceGroup=InstallerUI.disclose('Device passthrough',runtime,!!s.devices?.length);
      const devices=listEditor(deviceGroup,'Devices',s.devices,[{key:'host',label:'Host /dev path'},{key:'target',label:'Container /dev path'},{key:'permissions',label:'Access',type:'select',options:['r','rw','rwm']}],{host:'/dev/ttyUSB0',target:'/dev/ttyUSB0',permissions:'rw'});
      const syncNetwork=()=>{portGroup.parentElement.hidden=network.value!=='bridge';};network.onchange=syncNetwork;syncNetwork();
      const acknowledged=check(m.body,'I reviewed port mappings, device access and possible downtime.',false);
      const save=saveAction(m,'Apply & restart',async()=>{
        if(!acknowledged.checked)throw Error('Confirm the container changes first');
        const entries=env();
        if(entries.some(r=>!r.key||!/^[A-Za-z_][A-Za-z0-9_]*$/.test(r.key)))throw Error('Enter valid environment variable names');
        if(new Set(entries.map(r=>r.key)).size!==entries.length)throw Error('Environment variable names must be unique');
        const result=await api(path(id,'config'),json('POST',{port:Number(integrationPort.value),env:Object.fromEntries(entries.map(r=>[r.key,r.value])),advanced_runtime:{cpu:cpu.value?Number(cpu.value):null,memory_mb:mem.value?Number(mem.value):null,restart:restart.value,restart_retries:Number(retries.value),network:network.value,ports:network.value==='bridge'?ports():[],mounts:mounts(),devices:devices()}}));
        showJob(m,result,'Applying container settings for '+name(id));
      });save.disabled=true;acknowledged.onchange=()=>save.disabled=!acknowledged.checked;
    }catch(error){status.textContent=error.message;}
  }
  window.openConfig=id=>containerSettings(id,false);
  window.openAdvancedRuntime=id=>containerSettings(id,true);
  // Format JSON by changing only whitespace outside literal tokens. Preserve
  // duplicate keys, numeric precision, escape sequences and ordering.
  function formatConfig(path, raw){
    if(!/\.json$/i.test(path))return raw;
    try{JSON.parse(raw);}catch{return raw;}
    const tokens=raw.match(/"(?:\\.|[^"\\])*"|[{}\[\],:]|[^\s{}\[\],:"]+/g)||[];
    let result='',depth=0;
    const indent=()=>'\n'+'  '.repeat(depth);
    for(let i=0;i<tokens.length;i++){
      const token=tokens[i], previous=tokens[i-1], next=tokens[i+1];
      if(result.length>2*1024*1024)return raw;
      if(token==='{'||token==='['){
        result+=token;depth++;
        if(depth>128)return raw;
        if(next!==(token==='{'?'}':']'))result+=indent();
      }else if(token==='}'||token===']'){
        depth--;
        if(previous!==(token==='}'?'{':'['))result+=indent();
        result+=token;
      }else if(token===',')result+=token+indent();
      else if(token===':')result+=': ';
      else result+=token;
    }
    return result.length<=2*1024*1024?result:raw;
  }
  // File editor with optimistic concurrency and retained previous versions.
  window.openConfigFiles=async id=>{
    const m=modal('Configuration file editor',name(id)),status=p('Loading configuration files…');m.body.append(status);
    try{
      const data=await api(path(id,'config-files'));if(!m.d.open)return;status.remove();
      m.body.append(p('Only regular UTF-8 files up to 1 MiB are editable. JSON, YAML and TOML syntax is checked before transactional replacement. Previous file contents are retained privately.'));
      const picker=select(m.body,'Configuration file',[['','Select a file'],...data.files.filter(f=>f.editable).map(f=>[f.path,f.path+' · '+bytes(f.size)])],'');
      const area=el('textarea');area.rows=16;area.spellcheck=false;area.className='mono p2-editor';field(m.body,'File contents',area);
      const tools=el('div',null,'config-editor-tools');
      const original=btn('Show original',async()=>{if(area.value!==formattedContent&&area.value!==rawContent){const answer=await uiConfirm({title:'Discard unsaved edits?',message:'Return to the original file content?',confirmText:'Show original'});if(!answer.confirmed)return;}area.value=rawContent;feedback.textContent='Original file content loaded.';});
      const beautify=btn('Beautify JSON',()=>{area.value=formatConfig(file||'',area.value);feedback.textContent='Formatted preview. Unedited original content is preserved on save.';});
      tools.append(original,beautify);m.body.append(tools);
      original.disabled=beautify.disabled=true;
      const versionBox=section(m.body,'Previous versions'),feedback=p('');m.body.append(feedback);
      let file=null,etag=null,sequence=0,rawContent='',formattedContent='';
      const save=saveAction(m,'Save and apply',async()=>{
        if(!file||!etag)throw Error('Load a file first');
        const content=area.value===formattedContent?rawContent:area.value;
        const result=await api(path(id,'config-file'),json('PUT',{path:file,content,etag}));showJob(m,result,'Saving configuration for '+name(id));
      });save.disabled=true;area.disabled=true;
      async function loadFile(){
        const g=++sequence;file=null;etag=null;save.disabled=true;area.disabled=true;original.disabled=beautify.disabled=true;rawContent=formattedContent='';area.value='';versionBox.replaceChildren(el('h3','Previous versions'));
        if(!picker.value)return;feedback.textContent='Loading file…';
        try{
          const data=await api(path(id,'config-file')+'?path='+enc(picker.value));
          if(g!==sequence)return;file=data.path;etag=data.etag;rawContent=data.content;formattedContent=formatConfig(file,rawContent);area.value=formattedContent;area.disabled=false;save.disabled=false;original.disabled=false;beautify.disabled=!/\.json$/i.test(file);feedback.textContent='Ready. Saving may restart a running integration.';
          const history=await api(path(id,'config-file-history')+'?path='+enc(file));
          if(g!==sequence)return;
          if(!history.versions.length)versionBox.append(p('No previous versions.'));
          for(const version of history.versions){const b=btn(date(version.created_at),async()=>{
            try{const old=await api(path(id,'config-file-history/'+enc(version.id)));if(g!==sequence||old.path!==file)return;rawContent=old.content;formattedContent=formatConfig(file,rawContent);area.value=formattedContent;feedback.textContent='Previous content loaded into editor. Save to apply it.';}catch(error){feedback.textContent=error.message;}
          });versionBox.append(b);}
        }catch(error){feedback.textContent=error.message;}
      }
      picker.onchange=loadFile;
      if(data.truncated)m.body.append(p('File list truncated at the server’s safety limit.'));
      if(data.files.length===0)m.body.append(p('No regular configuration files found.'));
    }catch(error){status.textContent=error.message;}
  };
  window.openContainerInspection=async id=>{
    const m=modal('Container inspection',name(id)),body=el('div');m.body.append(body);
    async function load(reveal=false){
      body.replaceChildren(p('Inspecting Docker metadata…'));
      try{
        const data=await api(path(id,'container-inspection')+(reveal?'?reveal_environment=true':''));
        if(!m.d.open)return;body.replaceChildren();
        const overview=section(body,'Container');
        appendValues(overview,[['Status',data.status],['Container ID',data.id],['Image ID',data.image_id],['Image size',bytes(data.image_size)],['Network',data.network_mode],['Restarts',data.restart_count]]);
        const resources=InstallerUI.disclose('Resources and restart policy',body,false);
        appendValues(resources,[['CPU limit',data.nano_cpus?String(data.nano_cpus/1e9)+' cores':'Unlimited'],['Memory limit',data.memory?bytes(data.memory):'Unlimited'],['Restart policy',data.restart_policy?.Name],['Retry limit',data.restart_policy?.MaximumRetryCount]]);
        for(const [title,values] of [['Image tags',data.image_tags],['Image layers',data.layers],['Mounts',data.mounts],['Port bindings',data.port_bindings],['Devices',data.devices]]){
          const box=InstallerUI.disclose(title,body,false);if(values&&Object.keys(values).length)box.append(pretty(values));else box.append(p('None reported.'));
        }
        const environment=InstallerUI.disclose('Environment variables and runtime command',body,reveal);
        appendValues(environment,(data.environment||[]).map(row=>[row.name,row.value??'Hidden']));
        if(reveal){environment.append(el('h4','Entrypoint'),pretty(data.entrypoint),el('h4','Command'),pretty(data.command));}
        else environment.append(p('Values and runtime arguments are hidden until explicitly revealed.'));
        InstallerUI.disclose('Raw Docker metadata',body,false).append(pretty(data));
      }catch(error){body.replaceChildren(p(error.message,'p1-warning'));}
    }
    m.foot.prepend(btn('Reveal environment and command',async()=>{const result=await uiConfirm({title:'Reveal sensitive values?',message:'Environment variables and runtime arguments may contain credentials.',confirmText:'Reveal'});if(result.confirmed)load(true);}));
    await load();
  };
  window.openStorageUsage=async id=>{
    const m=modal('Storage usage',id?name(id):'Installer host'),status=p('Measuring storage…');m.body.append(status);
    try{
      const data=await api('/api/storage',{timeout:120000});if(!m.d.open)return;status.remove();
      const disk=section(m.body,'Host storage');
      appendValues(disk,[['Available space',bytes(data.disk.free)+' / '+bytes(data.disk.total)],['Encrypted backups',bytes(data.backup_bytes)],['Monitoring database',bytes(data.monitoring_bytes)]]);
      if(data.disk.total){const bar=el('progress');bar.max=data.disk.total;bar.value=Math.max(0,data.disk.total-data.disk.free);bar.setAttribute('aria-label','Disk space used');disk.append(bar);}
      m.body.append(p('Image and source sizes may be shared by multiple instances; do not sum them as physical disk consumption.'));
      for(const row of data.instances.filter(x=>!id||x.id===id)){
        const box=section(m.body,row.name);appendValues(box,[['Image',bytes(row.image_bytes)],['Source',bytes(row.source_bytes)],['Configuration',bytes(row.config_bytes)],['Runtime data',bytes(row.runtime_bytes)],['File history',bytes(row.file_history_bytes)],['Retained deployment snapshots',bytes(row.snapshot_bytes)]]);
      }
    }catch(error){status.textContent=error.message;}
  };
  // Encrypted portable backup management ----------------------------------
  let backupData=null,backupLoading=false,backupSignature='';
  window.loadPortableBackups=async()=>{
    if(backupLoading)return;backupLoading=true;const status=E('backupStatus');
    try{const data=await api('/api/backups');backupData=data;renderBackups();status.textContent='Archives use authenticated encryption. Keep the passphrase separately and copy backups off this host.';}
    catch(error){status.textContent=error.message;}finally{backupLoading=false;}
  };
  function renderBackups(){
    if(!backupData)return;
    const installed=INSTALLED.map(i=>[i.id,i.status]),signature=JSON.stringify([backupData,installed]);if(signature===backupSignature)return;backupSignature=signature;
    const schedule=backupData.schedule||{},summary=E('backupScheduleSummary'),rows=E('backupRows'),notice=E('backupNotice'),restore=E('restoreRows');
    summary.replaceChildren(el('h3','Automatic backups'),p(schedule.enabled?'Every '+schedule.interval_hours+' hours · Retain '+schedule.retain+' archives':'Schedule disabled'),p('Last successful scheduled backup: '+date(schedule.last_success)),p('Encrypted copy destination: '+(backupData.destination?.kind||'none')));
    if(schedule.last_error)summary.append(p(schedule.last_error,'p1-warning'));
    rows.replaceChildren();
    for(const item of backupData.files||[]){
      const row=el('article',null,'p2-backup-row'),text=el('div');
      text.append(el('strong',item.name),p(bytes(item.size)+' · '+date(item.created_at)));row.append(text);
      row.append(btn('Browse',()=>openBackupViewer(item.name)));
      row.append(btn('Download',async()=>{
        try{const ticket=await api('/api/backups/'+enc(item.name)+'/download-ticket',{method:'POST'});const link=el('a');link.href=ticket.url;link.referrerPolicy='no-referrer';link.download=item.name;document.body.append(link);link.click();link.remove();}catch(error){toast(error.message,'bad');}
      }));
      row.append(btn('Delete',async()=>{
        const d=await uiConfirm({title:'Delete encrypted backup',message:item.name,danger:true,confirmText:'Delete'});if(!d.confirmed)return;
        try{await api('/api/backups/'+enc(item.name),{method:'DELETE'});await loadPortableBackups();}catch(error){toast(error.message,'bad');}
      },'danger'));rows.append(row);
    }
    if(!backupData.files?.length)rows.append(p('No encrypted portable backups yet.'));
    notice.replaceChildren();
    if(backupData.recovery_required){
      const box=section(notice,'Interrupted backup recovery','Container operations are blocked until the previously running containers or incomplete import are recovered.');
      box.append(btn('Retry recovery',async()=>{try{await api('/api/backups/recover',{method:'POST',timeout:120000});await loadPortableBackups();}catch(error){toast(error.message,'bad');}},'primary'));
    }
    restore.replaceChildren();
    const missing=Object.entries(backupData.restored_instances||{}).filter(([id])=>INSTALLED.some(i=>i.id===id&&['missing','unknown'].includes(i.status)));
    if(missing.length){
      const box=section(restore,'Pending restored containers','Recreate missing instances from their exact imported images. Review host ports and device paths first.');
      for(const [id,rec] of missing){const row=el('div',null,'p2-backup-row');row.append(el('strong',name(id)),p(rec.state||'unknown'),btn('Advanced runtime',()=>openAdvancedRuntime(id)),btn('Recreate',async()=>{try{const result=await api('/api/backups/recreate/'+enc(id),{method:'POST'});followJob(result.job_id,'Recreating '+name(id));}catch(error){toast(error.message,'bad');}},'primary'));box.append(row);}
    }
  }
  // Read-only backup browser; capability stays in memory and is closed on exit.
  window.openBackupViewer=(filename='')=>{
    const m=modal('Backup viewer',filename||'Inspect an encrypted archive');
    m.body.append(p('Read-only access. Backups may contain passwords, tokens and other secrets. Use a trusted connection and keep downloaded files private.'));
    const form=el('div'), content=el('div'), feedback=p('');
    m.body.append(form,feedback,content);
    const file=el('input');file.type='file';file.accept='.ucbackup';
    if(!filename)field(form,'Encrypted backup archive',file);
    const password=input(form,'Backup passphrase','','password');password.autocomplete='off';
    let ticket='', generation=0, timer=null, folder='', offset=0, query='';
    const viewHeaders=()=>headers({'X-Backup-View':ticket});
    const call=(action,body={})=>api('/api/backups/view/'+action,{method:'POST',headers:viewHeaders(),body:JSON.stringify(body),timeout:600000});
    function closeTicket(value){
      if(value)fetch('/api/backups/view/close',{method:'POST',headers:headers({'X-Backup-View':value}),keepalive:true}).catch(()=>{});
    }
    function lock(message){
      generation++;clearTimeout(timer);const old=ticket;ticket='';closeTicket(old);
      password.value='';content.replaceChildren();form.hidden=false;unlock.disabled=false;lockBtn.hidden=true;
      feedback.textContent=message||'Backup locked.';
    }
    const onPageHide=()=>{closeTicket(ticket);ticket='';};
    window.addEventListener('pagehide',onPageHide);
    m.d.addEventListener('close',()=>{lock();window.removeEventListener('pagehide',onPageHide);password.value='';},{once:true});
    const lockBtn=btn('Lock backup',()=>lock());lockBtn.hidden=true;m.foot.prepend(lockBtn);
    const status=el('div',null,'backup-view-toolbar'), list=el('div',null,'backup-view-list'), preview=el('div',null,'backup-view-preview');
    const crumb=el('strong','/'), search=el('input');search.type='search';search.placeholder='Filter this folder';search.setAttribute('aria-label','Filter backup entries');
    const prev=btn('Previous',()=>navigate(folder,Math.max(0,offset-200),query)), next=btn('Next',()=>navigate(folder,offset+200,query));
    const paging=el('div',null,'backup-view-toolbar'), count=p('');
    paging.append(prev,count,next);
    const up=btn('Up',()=>navigate(folder.split('/').slice(0,-1).join('/')));
    status.append(up,crumb,search);
    const layout=el('div',null,'backup-view-layout');layout.append(list,preview);
    function showError(error){
      if(error.status===410||error.status===401){lock(error.message);lockBtn.hidden=true;}
      else feedback.textContent=error.message;
    }
    async function navigate(path='',start=0,filter=''){
      if(!ticket)return;
      const g=++generation;feedback.textContent='Loading folder…';preview.replaceChildren();
      try{const data=await call('list',{folder:path,offset:start,query:filter});if(g===generation)render(data,filter);}
      catch(error){if(g===generation)showError(error);}
    }
    async function inspect(row){
      const g=++generation;preview.replaceChildren(el('strong',row.name),p(bytes(row.size)));
      const download=btn('Download file',async()=>{
        download.disabled=true;
        try{
          const response=await fetch('/api/backups/view/download',{method:'POST',headers:viewHeaders(),body:JSON.stringify({path:row.path})});
          if(!response.ok){const data=await response.json();throw Object.assign(Error(data.detail||'Download failed'),{status:response.status});}
          if(g!==generation)return;
          const url=URL.createObjectURL(await response.blob());
          const link=el('a');link.href=url;link.download=row.name;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
        }catch(error){showError(error);}finally{download.disabled=false;}
      });
      download.disabled=row.size>32*1024*1024;preview.append(download);
      if(row.size>1024*1024){preview.append(p('Preview limited to 1 MiB. Individual downloads limited to 32 MiB.'));return;}
      try{
        const data=await call('preview',{path:row.path});if(g!==generation)return;
        const pre=el('pre',formatConfig(row.path,data.content),'backup-view-code mono');
        preview.append(pre);
      }catch(error){if(g===generation){if(error.status===410||error.status===401)showError(error);else preview.append(p(error.message));}}
    }
    function render(data,filter=''){
      folder=data.folder;offset=data.offset;query=filter;crumb.textContent='/'+folder;search.value=query;up.disabled=!folder;
      list.replaceChildren();feedback.textContent='Unlocked · read-only · expires after 15 minutes';
      for(const row of data.entries){
        const line=el('button',null,'backup-view-entry');line.type='button';
        line.append(el('span',row.kind==='folder'?'folder':row.kind==='link'?'link':'description','material-symbols-outlined'),el('span',row.name),el('small',row.kind==='file'?bytes(row.size):row.kind));
        line.disabled=row.kind==='link';line.onclick=()=>row.kind==='folder'?navigate(row.path):inspect(row);list.append(line);
      }
      if(!data.entries.length)list.append(p('No entries in this folder.'));
      count.textContent=(data.total?offset+1:0)+'–'+Math.min(offset+200,data.total)+' of '+data.total;prev.disabled=offset===0;next.disabled=offset+200>=data.total;
    }
    search.oninput=()=>navigate(folder,0,search.value);
    const unlock=btn('Unlock backup',async()=>{
      if(password.value.length<12||(!filename&&!file.files[0])){feedback.textContent='Select an archive and enter its passphrase.';return;}
      unlock.disabled=true;feedback.textContent='Authenticating and indexing archive… Large backups may take several minutes.';
      const g=++generation, fd=new FormData();fd.append('passphrase',password.value);
      if(filename)fd.append('filename',filename);else fd.append('file',file.files[0]);
      password.value='';
      const h=headers();delete h['Content-Type'];
      try{
        const data=await api('/api/backups/view/open',{method:'POST',headers:h,body:fd,timeout:600000});
        if(!m.d.open||g!==generation){closeTicket(data.ticket);return;}
        ticket=data.ticket;form.hidden=true;lockBtn.hidden=false;content.replaceChildren(status,layout,paging);preview.replaceChildren(p('Select a file to preview it.'));
        render(data);timer=setTimeout(()=>{lock('Backup session expired. Unlock again to continue.');lockBtn.hidden=true;},data.expires_in*1000);
      }catch(error){if(g===generation)feedback.textContent=error.message;}
      finally{if(g===generation)unlock.disabled=false;}
    },'primary');
    form.append(unlock);
  };
  window.openBackupSchedule=async()=>{
    const m=modal('Scheduled encrypted backups','Backup policy');
    try{
      const data=await api('/api/backups'),s=data.schedule;if(!m.d.open)return;
      const enabled=check(m.body,'Enable automatic encrypted backups',s.enabled);
      const interval=number(m.body,'Interval (hours)',s.interval_hours,1,720);
      const retain=number(m.body,'Retain newest backups',s.retain,1,100);
      const password=input(m.body,'Backup passphrase', '', 'password',s.passphrase_set?'Leave blank to retain the stored passphrase.':'At least 12 characters. Store it separately.');
      password.autocomplete='new-password';
      m.body.append(p('For unattended encryption the passphrase is stored in a root-private installer file. Integrations are briefly stopped to capture consistent persistent files; immutable Docker images are exported before stopping.'));
      saveAction(m,'Save schedule',async()=>{await api('/api/backups/schedule',json('PUT',{enabled:enabled.checked,interval_hours:Number(interval.value),retain:Number(retain.value),passphrase:password.value}));m.d.close();toast('Backup schedule saved','ok');await loadPortableBackups();});
    }catch(error){m.body.append(p(error.message,'p1-warning'));}
  };
  window.openCreateBackup=()=>{
    const m=modal('Create encrypted backup','Portable disaster-recovery archive');
    m.body.append(p('Includes exact Docker images, installer settings and credentials, Remote definitions, source files, configuration and persistent runtime data. The installer will stop running containers during data capture and restore their original states afterward.'));
    const password=input(m.body,'Encryption passphrase','','password','Use at least 12 characters and retain this passphrase outside the backup.');password.autocomplete='new-password';
    const again=input(m.body,'Confirm passphrase','','password');again.autocomplete='new-password';
    const ack=check(m.body,'I accept temporary integration downtime and have sufficient free disk space.');
    saveAction(m,'Create backup',async()=>{
      if(!ack.checked||password.value.length<12||password.value!==again.value)throw Error('Confirm matching passphrases of at least 12 characters and acknowledge downtime.');
      const result=await api('/api/backups/create',json('POST',{passphrase:password.value}));showJob(m,result,'Creating encrypted backup');
    });
  };
  window.openDisasterRestore=()=>{
    const m=modal('Restore encrypted disaster backup','Fresh installer host');
    m.body.append(p('Restore is allowed only on an empty installer with no managed containers or existing persistent data. Exact images and files are imported, then containers are recreated. Review host-specific ports, devices and Remote advertise addresses afterward.'));
    const file=el('input');file.type='file';file.accept='.ucbackup';field(m.body,'Encrypted backup archive',file);
    const password=input(m.body,'Backup passphrase','','password');
    const ack=check(m.body,'I confirm this is the intended fresh destination and want to restore the encrypted deployment.');
    saveAction(m,'Authenticate and restore',async()=>{
      if(!file.files[0]||password.value.length<12||!ack.checked)throw Error('Select an archive, enter its passphrase and confirm the destination.');
      const fd=new FormData();fd.append('file',file.files[0]);fd.append('passphrase',password.value);
      const h={};if(token())h.Authorization='Bearer '+token();
      const result=await api('/api/backups/restore',{method:'POST',body:fd,headers:h,timeout:600000});
      showJob(m,result,'Restoring disaster backup');
    });
  };
  // Optional off-host copies of encrypted backups.
  window.openBackupDestination=async()=>{
    const m=modal('Backup destination','Encrypted copies after each successful local backup');
    try{
      const data=await api('/api/backups'),s=data.destination||{kind:'none'};if(!m.d.open)return;
      const kind=select(m.body,'Destination',[['none','Local backups only'],['local','Additional local directory'],['sftp','SFTP'],['webdav','WebDAV (HTTPS)'],['s3','S3-compatible storage']],s.kind);
      const fields=el('div');m.body.append(fields);
      let inputs={};
      function render(){
        fields.replaceChildren();inputs={};const old=kind.value===s.kind?s:{};
        function add(key,label,type='text',fallback='',hint=''){inputs[key]=input(fields,label,old[key]??fallback,type,hint);if(type==='password')inputs[key].autocomplete='new-password';}
        if(kind.value==='local')add('directory','Existing absolute local directory','text','','A mounted external disk or network filesystem is supported.');
        else if(kind.value==='webdav'){add('url','HTTPS collection URL');add('username','Username');add('password','Password','password','',old.password_set?'Leave blank to retain existing password.':'');}
        else if(kind.value==='sftp'){
          add('host','SSH host');inputs.port=number(fields,'SSH port',old.port||22,1,65535);
          add('username','Username');add('password','SSH password','password','',old.password_set?'Leave blank to retain existing password.':'');
          add('directory','Existing remote directory','text','/backups');
          add('fingerprint','Verified SSH host key SHA256 fingerprint','text','','Compare against the server’s key through a trusted channel.');
        }else if(kind.value==='s3'){
          add('endpoint','HTTPS S3 endpoint (blank = AWS)');add('region','Region','text','us-east-1');add('bucket','Bucket');add('prefix','Object prefix','text','uc-installer');
          add('access_key','Access key ID','password','',old.access_key_set?'Leave blank to retain existing access key.':'');
          add('secret_key','Secret access key','password','',old.secret_key_set?'Leave blank to retain existing secret.':'');
        }
      }
      kind.onchange=render;render();
      m.body.append(p('Credentials are stored locally in a private file. Only completed encrypted archives are copied. Local retention does not delete remote copies; configure destination lifecycle separately.'));
      saveAction(m,'Save destination',async()=>{
        const settings={kind:kind.value};
        for(const [key,n] of Object.entries(inputs))settings[key]=key==='port'?Number(n.value):n.value.trim();
        await api('/api/backups/destination',json('PUT',{settings}));m.d.close();toast('Backup destination saved','ok');await loadPortableBackups();
      });
    }catch(error){m.body.append(p(error.message,'p1-warning'));}
  };
  window.downloadDeploymentManifest=async()=>{
    try{
      const data=await api('/api/deployment-manifest');
      const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));
      const link=el('a');link.href=url;link.download='uc-deployment-manifest.json';document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),2000);
    }catch(error){toast(error.message,'bad');}
  };
  window.openInstanceSnapshots=async id=>{
    const m=modal('Deployment configuration snapshots',name(id)),status=p('Loading snapshots…');m.body.append(status);
    try{
      const data=await api(path(id,'snapshots'));if(!m.d.open)return;status.remove();
      m.body.append(p('The five newest pre-deployment snapshots contain the previous configuration and persistent runtime data. Restoring selected sections uses a new transaction with rollback. Image/version history is not changed.'));
      for(const row of data.snapshots){
        const box=section(m.body,date(row.created_at),bytes(row.size)+' · '+row.name);
        const config=check(box,'Restore configuration',true),runtime=check(box,'Restore persistent runtime data',true);
        const ack=check(box,'I confirm replacing the selected files and restarting the integration if running.');
        const button=btn('Restore selected sections',()=>busy(m,button,async()=>{
          if(!ack.checked||(!config.checked&&!runtime.checked))throw Error('Select and confirm the sections to restore.');
          const result=await api(path(id,'snapshots/'+enc(row.name)+'/restore'),json('POST',{config:config.checked,runtime:runtime.checked}));showJob(m,result,'Restoring configuration snapshot for '+name(id));
        }),'primary');box.append(button);
        box.append(btn('Download unencrypted snapshot',async()=>{
          const confirm=await uiConfirm({title:'Download unencrypted snapshot?',message:'The snapshot may contain credentials. Store it securely.',confirmText:'Download'});if(!confirm.confirmed)return;
          try{
            const response=await fetch(path(id,'snapshots/'+enc(row.name)),{headers:headers()});
            if(!response.ok)throw Error('Snapshot download failed (HTTP '+response.status+')');
            const url=URL.createObjectURL(await response.blob()),link=el('a');link.href=url;link.download=id+'-'+row.name;document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),2000);
          }catch(error){toast(error.message,'bad');}
        }));
      }
      if(!data.snapshots.length)m.body.append(p('Snapshots appear after an existing deployment is updated or reconfigured.'));
    }catch(error){status.textContent=error.message;}
  };
  // Scoped private repository credentials.
  window.openRepositoryCredentials=async()=>{
    const m=modal('Private GitHub repositories','Repository-scoped HTTPS credentials');
    m.body.append(p('Use a fine-grained GitHub token restricted to the repository with read-only Contents access. Tokens are stored in a private local file, not embedded in clone URLs or displayed in the UI.'));
    const list=section(m.body,'Configured repositories');
    async function reload(){
      const data=await api('/api/repository-credentials');if(!m.d.open)return;
      list.replaceChildren(el('h3','Configured repositories'));
      for(const repository of data.repositories){const row=el('div',null,'p2-backup-row');row.append(el('strong',repository),btn('Remove credential',async()=>{try{await api('/api/repository-credentials',json('PUT',{repository,token:''}));await reload();}catch(error){toast(error.message,'bad');}},'danger'));list.append(row);}
      if(!data.repositories.length)list.append(p('No repository-specific credentials configured.'));
    }
    const repository=input(m.body,'GitHub repository','', 'text','owner/repository or https://github.com/owner/repository');
    const secret=input(m.body,'Fine-grained token','','password');secret.autocomplete='new-password';
    saveAction(m,'Save credential',async()=>{
      if(!repository.value.trim()||!secret.value)throw Error('Enter the repository and token');
      await api('/api/repository-credentials',json('PUT',{repository:repository.value,token:secret.value}));secret.value='';await reload();toast('Credential saved','ok');
    });
    try{await reload();}catch(error){list.append(p(error.message,'p1-warning'));}
  };
  setInterval(()=>{
    if(TAB==='backups'&&!document.querySelector('.workspace-panel.show'))loadPortableBackups();
    if(TAB==='metrics'){
      syncMetricChoices();
      const key=JSON.stringify([[...selected],Number(E('metricsHours').value)]);
      if(key!==lastMetricKey&&selected.size)loadMetrics();
    }
  },5000);
  setInterval(()=>{if(TAB==='metrics')loadMetrics();},60000);
  if(TAB==='metrics')loadMetrics();
  if(TAB==='backups')loadPortableBackups();
})();
