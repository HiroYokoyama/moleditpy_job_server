'use strict';
const $ = selector => document.querySelector(selector);
const state = {sort:['number',-1], jobs:null, token:null, expires:0, authenticated:0,  me:null, capabilities:null, paused:false, job:null, jobInfo:null, queueBusy:false, offset:0, page:0, busy:false, refreshPending:false, generation:0, busyGeneration:-1, detailRequest:0, accountsRequest:0, accountRequest:0, activityRequest:0, browseRequest:0, browsePath:'', resetUser:null, names:null, serverBg:''};
const encoder = new TextEncoder();
async function digest(value) {
  if(globalThis.crypto?.subtle)return [...new Uint8Array(await crypto.subtle.digest('SHA-256',value))].map(v=>v.toString(16).padStart(2,'0')).join('');
  return sha256(value);
}
function randomId() {
  if(globalThis.crypto?.randomUUID)return crypto.randomUUID();
  if(!globalThis.crypto?.getRandomValues)throw new Error('Secure random generation is unavailable. Use a supported browser.');
  const bytes=crypto.getRandomValues(new Uint8Array(16));
  bytes[6]=(bytes[6]&15)|64;bytes[8]=(bytes[8]&63)|128;
  const hex=[...bytes].map(v=>v.toString(16).padStart(2,'0')).join('');
  return [hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join('-');
}
// A bar fixed to the foot of the window: a message never pushes the page about. Cut to one line; the whole text is its tooltip.
function message(text) { $('#notice').textContent = text; $('#notice').title = text; $('#notice').hidden = !text; }
// Memory is stored in MB but shown and entered in GiB (1024 MB, the unit Windows calls GB).
function gb(mb) { return typeof mb==='number' ? (mb/1024).toFixed(1) : '—'; }
function date(value) { return value ? new Date(value*1000).toLocaleString() : '—'; }
function origin(device) { return device.last_address ? device.last_address+(device.last_tailscale_user ? ' ('+device.last_tailscale_user+')' : '') : '—'; }
function cell(row,text,className='') { const td = document.createElement('td'); td.textContent=String(text); td.className=className; row.append(td); return td; }
// Lists are rebuilt only when what they show has changed: rebuilding identical rows on
// every refresh made them flicker and dropped the pointer's hover and keyboard focus.
function renderList(container,data,build) {
  const key=JSON.stringify(data);
  if(container.dataset.rendered===key)return false;
  container.replaceChildren(...build());container.dataset.rendered=key;return true;
}
function clearList(container) { container.replaceChildren(); delete container.dataset.rendered; }
// Rewriting unchanged text still drops a selection the user is making in it.
function setText(element,value) { if(element.textContent!==value)element.textContent=value; }
// Dials and trend lines for the overview figures. The server records its load every
// few seconds whether or not anyone is signed in; this tab fetches it a little at a time.
const TRENDS={running:1,pending:2,'cpu-now':3,'memory-now':4,cpu:5,memory:6,'gpu-now':7,gpu:8};
// The web overview always shows the last five minutes.
// skew: how far the server's clock is ahead of this browser's. Samples carry the server's
// time, so the plots measure 'now' by its clock; otherwise the lines run off the cards.
const trendState={rows:[],gap:30,span:300,skew:0};
function serverNow() { return Date.now()/1000+trendState.skew; }
const SVG='http://www.w3.org/2000/svg';
function share(used,total) { return typeof used==='number'&&typeof total==='number'&&total>0?Math.max(0,Math.min(100,100*used/total)):null; }
function svgElement(name,attributes) { const element=document.createElementNS(SVG,name); for(const [key,value] of Object.entries(attributes))element.setAttribute(key,String(value)); return element; }
// A 270-degree dial opening at the bottom, filled clockwise from its lower left.
function dialArc(fraction) {
  const point=angle=>(22+17*Math.cos(angle)).toFixed(2)+' '+(22+17*Math.sin(angle)).toFixed(2);
  const start=Math.PI*3/4,sweep=Math.PI*3/2*Math.min(fraction,0.9999);
  return 'M'+point(start)+'A17 17 0 '+(sweep>Math.PI?1:0)+' 1 '+point(start+sweep);
}
// Where every core is busy, as a share of all threads; null without hyper-threading.
const coreLine={share:null,cores:null};
function dial(key,value) {
  const known=typeof value==='number';
  const label=$('#dial-text-'+key);if(label)setText(label,known?Math.round(value)+'%':'—');
  const arc=$('#dial-'+key);if(typeof arc?.setAttribute!=='function')return;
  arc.setAttribute('d',known&&value>0?dialArc(value/100):'');
  // Coloured by the share of its limit: every core for CPU use on a hyper-threaded PC.
  const limit=key==='cpu-now'&&coreLine.share!==null?coreLine.share:100,ofLimit=known?100*value/limit:0;
  arc.setAttribute('class','dial-value'+(!known||value<=0?' unknown':limit<100&&value>Math.min(limit+10,100)?' over':ofLimit>=90?' high':ofLimit>=70?' warn':''));
}
// GPU cards appear only on a server that has GPUs; an older server sends no fields.
function renderGpus(resource) {
  const usage=Array.isArray(resource.gpu_usage)?resource.gpu_usage:[],total=Number.isInteger(resource.gpus)?resource.gpus:0;
  $('#gpu-now-card').hidden=!usage.length;$('#gpu-card').hidden=!total;
  $('.metrics').classList.toggle('with-gpu',Boolean(usage.length||total));
  // The GPU inputs only where a job could be given one.
  for(const field of document.querySelectorAll('.gpu-field'))field.hidden=!total;
  if(total){$('#gpu').textContent=(resource.reserved_gpus??0)+' / '+total;dial('gpu',share(resource.reserved_gpus??0,total));}
  if(!usage.length)return;
  // The dial and figure are all GPUs together; the graph has a line for each.
  const busy=usage.map(g=>g.utilization_percent).filter(v=>typeof v==='number');
  const together=busy.length?busy.reduce((a,b)=>a+b,0)/busy.length:null;
  $('#gpu-now').textContent=together===null?'—':Math.round(together)+'%';dial('gpu-now',together);
  const list=$('#gpu-list');list.replaceChildren();
  for(const [position,g] of usage.entries()){const item=document.createElement('li');item.style.setProperty('--gpu',GPU_COLORS[position%GPU_COLORS.length]);
    const memory=typeof g.memory_used_mb==='number'&&typeof g.memory_total_mb==='number'?' · '+gb(g.memory_used_mb)+' / '+gb(g.memory_total_mb)+' GiB':'';
    item.textContent='GPU '+g.index+'  '+(typeof g.utilization_percent==='number'?g.utilization_percent+'%':'—')+memory;list.append(item);}
}
// A light dotted tick across a dial where its limit falls, such as every core busy.
function dialMark(key,value) {
  const mark=$('#dial-mark-'+key);if(typeof mark?.setAttribute!=='function')return;
  const known=typeof value==='number',angle=Math.PI*3/4+Math.PI*3/2*(known?value/100:0);
  const at=radius=>[(22+radius*Math.cos(angle)).toFixed(2),(22+radius*Math.sin(angle)).toFixed(2)];
  const [x1,y1]=at(12),[x2,y2]=at(22);
  for(const [name,value2] of Object.entries({x1,y1,x2,y2}))mark.setAttribute(name,value2);
  mark.setAttribute('class','dial-mark'+(known?'':' unknown'));
}
function mergeHistory(reply) {
  if(!reply||!Array.isArray(reply.samples))return;
  const clientNow=Date.now()/1000,newest=reply.samples.length?reply.samples[reply.samples.length-1][0]:null;
  // An older server sends no time of its own: then a sample from its future sets the difference.
  if(typeof reply.now==='number')trendState.skew=reply.now-clientNow;
  else if(typeof newest==='number'&&newest>clientNow+trendState.skew)trendState.skew=newest-clientNow;
  const last=trendState.rows.length?trendState.rows[trendState.rows.length-1][0]:0;
  for(const row of reply.samples)if(row[0]>last)trendState.rows.push(row);
  trendState.gap=3*(reply.interval||10);
  const horizon=serverNow()-trendState.span;
  while(trendState.rows.length&&trendState.rows[0][0]<horizon)trendState.rows.shift();
  for(const key of Object.keys(TRENDS))drawTrend(key);
}
// The value the top of the plot stands for: 100% for a share, a round number above the counts shown for jobs.
function trendTop(key,rows=trendState.rows.filter(row=>row[0]>=serverNow()-trendState.span)) {
  if(!['running','pending'].includes(key))return 100;
  // A round number above the largest count (1, 2, 5, 10, 20, 50...), so the line never lies on the top.
  const largest=Math.max(0,...rows.map(row=>row[TRENDS[key]]).filter(value=>typeof value==='number'));
  for(let step=1;;step*=10)for(const factor of [1,2,5])if(factor*step>largest)return factor*step;
}
// One colour per GPU, in nvidia-smi's order; the list under the figure is the key.
const GPU_COLORS=['#2a78d6','#e8710a','#12a4a4','#8e44ad','#c62828','#6d8b1e','#d4a017','#5c6bc0'];
function gpuCount(rows=trendState.rows) { return Math.max(0,...rows.map(row=>Array.isArray(row[TRENDS['gpu-now']])?row[TRENDS['gpu-now']].length:0)); }
function trendPoints(key,width,height,now=serverNow(),series=null) {
  const column=TRENDS[key],rows=trendState.rows.filter(row=>row[0]>=now-trendState.span);
  const top=trendTop(key,rows),points=[];
  let previous=null;
  for(const row of rows){
    // A silence longer than a few samples is time the server was not running: break the line.
    if(previous!==null&&row[0]-previous>trendState.gap)points.push({when:previous,value:null,x:null,y:null});
    previous=row[0];const raw=series===null?row[column]:(Array.isArray(row[column])?row[column][series]:null);const value=typeof raw==='number'?raw:null;
    points.push({when:row[0],value,row,x:value===null?null:width*Math.max(0,Math.min(1,1-(now-row[0])/trendState.span)),y:value===null?null:2+(height-4)*(1-Math.min(value,top)/top)});
  }
  return points;
}
function drawTrend(key,hover=null) {
  const svg=$('#trend-'+key);if(typeof svg?.setAttribute!=='function'||typeof document.createElementNS!=='function')return;
  const width=svg.clientWidth||200,height=svg.clientHeight||30;
  svg.setAttribute('viewBox','0 0 '+width+' '+height);
  if(key==='gpu-now'){drawGpuTrend(svg,width,height,hover);return;}
  let path='',area='',drawing=false,last=null;
  const close=()=>{if(last!==null)area+='L'+last+' '+height+'Z';last=null;};
  for(const point of trendPoints(key,width,height)){
    if(point.x===null){drawing=false;close();continue;}
    const x=point.x.toFixed(1),y=point.y.toFixed(1);
    path+=(drawing?'L':'M')+x+' '+y;area+=drawing?'L'+x+' '+y:'M'+x+' '+height+'L'+x+' '+y;drawing=true;last=x;
  }
  close();
  // A thin line marks the top of the scale; its right end says what it stands for.
  const top=trendTop(key),label=svgElement('text',{class:'trend-top-label',x:width-2,y:-3});
  label.textContent=(['running','pending'].includes(key)?top:top+'%');
  const parts=[svgElement('line',{class:'trend-top',x1:0,x2:width,y1:2,y2:2}),svgElement('line',{class:'trend-base',x1:0,x2:width,y1:height-0.5,y2:height-0.5}),svgElement('path',{class:'trend-area',d:area}),svgElement('path',{class:'trend-line',d:path}),label];
  if(hover)parts.push(svgElement('line',{class:'trend-cross',x1:hover.x,x2:hover.x,y1:0,y2:height}),svgElement('circle',{class:'trend-dot',cx:hover.x,cy:hover.y,r:4}));
  if(key==='cpu-now'&&coreLine.share!==null){
    // 100% is every thread; past the dotted line the hyper-threads are in use.
    const y=(2+(height-4)*(1-coreLine.share/100)).toFixed(1),note=svgElement('text',{class:'trend-top-label',x:width-2,y:Number(y)-4});
    note.textContent='Phys. cores';
    parts.splice(1,0,svgElement('line',{class:'trend-cores',x1:0,x2:width,y1:y,y2:y}));parts.push(note);
  }
  svg.replaceChildren(...parts);
}
// One line per GPU, no fill: overlapping areas would hide each other.
function drawGpuTrend(svg,width,height,hover) {
  const parts=[svgElement('line',{class:'trend-top',x1:0,x2:width,y1:2,y2:2}),svgElement('line',{class:'trend-base',x1:0,x2:width,y1:height-0.5,y2:height-0.5})];
  for(let index=0;index<gpuCount();index++){
    let path='',drawing=false;
    for(const point of trendPoints('gpu-now',width,height,serverNow(),index)){
      if(point.x===null){drawing=false;continue;}
      path+=(drawing?'L':'M')+point.x.toFixed(1)+' '+point.y.toFixed(1);drawing=true;
    }
    // Through the CSSOM: the page's CSP blocks a style attribute, which left every line the default blue.
    const line=svgElement('path',{class:'trend-line',d:path});line.style.stroke=GPU_COLORS[index%GPU_COLORS.length];parts.push(line);
  }
  const label=svgElement('text',{class:'trend-top-label',x:width-2,y:-3});label.textContent='100%';parts.push(label);
  if(hover)parts.push(svgElement('line',{class:'trend-cross',x1:hover.x,x2:hover.x,y1:0,y2:height}));
  svg.replaceChildren(...parts);
}
function describeSample(key,point) {
  if(key==='gpu-now'){const values=Array.isArray(point.row?.[TRENDS['gpu-now']])?point.row[TRENDS['gpu-now']]:[];
    return new Date(point.when*1000).toLocaleTimeString()+' — '+values.map((value,index)=>'GPU '+index+' '+(typeof value==='number'?Math.round(value)+'%':'—')).join(' · ');}
  const amount=['running','pending'].includes(key)?String(Math.round(point.value)):Math.round(point.value)+'%';
  return new Date(point.when*1000).toLocaleTimeString()+' — '+amount;
}
for(const key of Object.keys(TRENDS)){
  const svg=$('#trend-'+key);
  svg.addEventListener('pointermove',event=>{
    const box=svg.getBoundingClientRect?.();if(!box)return;
    const x=event.clientX-box.left,points=trendPoints(key,box.width,box.height,serverNow(),key==='gpu-now'?0:null).filter(point=>point.x!==null);
    const nearest=points.reduce((best,point)=>!best||Math.abs(point.x-x)<Math.abs(best.x-x)?point:best,null);
    const tip=$('#trend-tip');
    // Only a reading close to the pointer is described: across a gap there is nothing to read.
    if(!nearest||Math.abs(nearest.x-x)>12){tip.hidden=true;drawTrend(key);return;}
    tip.textContent=describeSample(key,nearest);tip.hidden=false;
    const room=(globalThis.innerWidth||Infinity)-(tip.offsetWidth||0)-8;tip.style.left=Math.min(event.clientX+12,room)+'px';tip.style.top=(event.clientY-38)+'px';
    drawTrend(key,nearest);
  });
  svg.addEventListener('pointerleave',()=>{$('#trend-tip').hidden=true;drawTrend(key);});
}
globalThis.addEventListener?.('resize',()=>{for(const key of Object.keys(TRENDS))drawTrend(key);});
function clearTrends() { trendState.rows.length=0; trendState.skew=0; coreLine.share=coreLine.cores=null; dialMark('cpu-now',null); for(const key of Object.keys(TRENDS)){drawTrend(key);if(!['running','pending'].includes(key))dial(key,null);} }

function cores(count) { return count+(count===1?' core':' cores'); }
// Appended only when a job asks for GPUs, so a server without them reads as before.
function gpuText(count) { return count>0?' · '+count+(count===1?' GPU':' GPUs'):''; }
function ahead(count) { return count===0 ? 'next in line' : count+' ahead'; }
function renderQueue(queue) {
  const rows=[];
  const add=(entry,place,stateText)=>{
    const row=document.createElement('tr');if(entry.mine)row.className='mine';
    cell(row,place);const name=cell(row,entry.name,'job-name');
    cell(row,entry.mine?entry.owner+' (you)':entry.owner);
    cell(row,cores(entry.cpus)+' · '+gb(entry.memory_mb)+' GiB'+gpuText(entry.gpus||0));
    const status=cell(row,'');const badge=document.createElement('span');badge.className='badge '+stateText.toLowerCase();badge.textContent=stateText;status.append(badge);
    if(entry.priority){const note=document.createElement('small');note.className='job-id';note.textContent='Priority '+entry.priority;status.append(note);}
    cell(row,entry.note||'','job-note');
    const open=cell(row,'');if(entry.job_id)button(open,'Open',()=>detail(entry.job_id));
    rows.push(row);return name;
  };
  renderList($('#queue-body'),[queue.running,queue.waiting],()=>{
    for(const entry of queue.running)add(entry,'—','RUNNING');
    for(const entry of queue.waiting)add(entry,entry.position,entry.display_state);
    if(!queue.running.length&&!queue.waiting.length){const row=document.createElement('tr');const empty=cell(row,'Nothing is running or waiting.','empty');empty.colSpan=7;rows.push(row);}
    return rows;
  });
  const next=queue.waiting.find(entry=>entry.mine);
  $('#queue-summary').textContent=queue.running.length+' running · '+queue.waiting.length+' waiting'+(next?' · your next job: '+ahead(next.position-1):'')+(queue.paused?' · paused':'');
}
function button(parent,text,call) { const element=document.createElement('button'); element.textContent=text; element.addEventListener('click',()=>safe(call)); parent.append(element); return element; }
async function safe(call) { try { await call(); } catch(error) { if(error.staleSession)return; if(error.status===401&&state.me)clearSession();message(error.message); if(!$('#login').hidden)$('#login-status').textContent=error.message; } }
function setSignedIn(value) {
  document.body.classList.toggle('signed-out',!value);
  $('#close-login').hidden=!value;
  if(!value)panel('login',{record:false});
}
function clearPasswordForms() {
  for(const form of [$('#password-form'),$('#reset-form')])form.reset?.();
  $('#password-status').textContent='';$('#reset-status').textContent='';
}
function connection(text,online=false) {
  for(const element of [$('#connection-text'),$('#login-connection')]) {
    element.textContent=text;
  }
  $('#connection-dot').classList.toggle('online',online);
}
function showPc(health) {
  $('#pc-name').textContent=health.hostname||'';
  $('#pc-label').textContent=health.label||'';
  $('#login-pc-name').textContent=health.hostname||'';
  $('#login-pc-label').textContent=health.label||'';
  $('#login-pc-description').textContent=health.description||'';
  $('#login-pc').hidden=!health.hostname;
  state.serverBg=normalizeHexColor(health.theme_color||'');
  applySidebarTheme();
}
const SIDEBAR_VARS=['--nav','--nav-ink','--nav-brand','--nav-brand-sub','--nav-caption','--nav-link','--nav-active-bg','--nav-active-ink','--nav-border','--nav-preview','--nav-muted'];
function normalizeHexColor(value) {
  if(typeof value!=='string')return '';
  const trimmed=value.trim();
  if(/^#[0-9a-f]{6}$/i.test(trimmed))return trimmed.toLowerCase();
  if(/^#[0-9a-f]{3}$/i.test(trimmed))return '#'+trimmed.slice(1).toLowerCase().replace(/./g,c=>c+c);
  return '';
}
function hexRgb(hex) { return [parseInt(hex.slice(1,3),16),parseInt(hex.slice(3,5),16),parseInt(hex.slice(5,7),16)]; }
function mixHex(a,b,w) {
  const [r1,g1,b1]=hexRgb(a),[r2,g2,b2]=hexRgb(b);
  return '#'+[r1*(1-w)+r2*w,g1*(1-w)+g2*w,b1*(1-w)+b2*w].map(v=>Math.max(0,Math.min(255,Math.round(v))).toString(16).padStart(2,'0')).join('');
}
function luminance(hex) {
  const [r,g,b]=hexRgb(hex).map(v=>{const s=v/255;return s<=0.04045?s/12.92:Math.pow((s+0.055)/1.055,2.4);});
  return 0.2126*r+0.7152*g+0.0722*b;
}
function contrast(a,b) { const l1=luminance(a),l2=luminance(b); return (Math.max(l1,l2)+0.05)/(Math.min(l1,l2)+0.05); }
function deriveSidebarVars(color) {
  const lum=luminance(color);
  const darkInk=lum>=0.26?'#121820':'#000000',lightInk=lum<=0.10?'#f4f7fb':'#ffffff';
  const dark=contrast(color,lightInk)>contrast(color,darkInk);
  const brand=dark?lightInk:darkInk;
  if(dark){
    return {'--nav':color,'--nav-ink':mixHex(brand,color,0.12),'--nav-brand':brand,'--nav-brand-sub':mixHex(brand,color,0.34),'--nav-caption':mixHex(brand,color,0.42),'--nav-link':mixHex(brand,color,0.28),'--nav-active-bg':mixHex(color,'#ffffff',lum<=0.08?0.12:0.15),'--nav-active-ink':'#ffffff','--nav-border':mixHex(brand,color,0.72),'--nav-preview':mixHex(brand,color,0.22),'--nav-muted':mixHex(brand,color,0.36)};
  }
  return {'--nav':color,'--nav-ink':mixHex(brand,color,0.12),'--nav-brand':brand,'--nav-brand-sub':mixHex(brand,color,0.38),'--nav-caption':mixHex(brand,color,0.44),'--nav-link':mixHex(brand,color,0.26),'--nav-active-bg':mixHex(color,'#000000',0.10),'--nav-active-ink':brand,'--nav-border':mixHex(brand,color,0.76),'--nav-preview':mixHex(brand,color,0.28),'--nav-muted':mixHex(brand,color,0.38)};
}
function applySidebarTheme() {
  const effective=state.serverBg||'';
  const root=document.documentElement?.style;
  if(!root)return;
  if(effective){
    for(const [name,value] of Object.entries(deriveSidebarVars(effective)))root.setProperty(name,value);
  }else{
    for(const name of SIDEBAR_VARS)root.removeProperty(name);
  }
}
const THEME_KEY='job-server-web-theme';
const THEME_MODES=['auto','light','dark'];
const THEME_LABELS={auto:'◐ Auto',light:'☀ Light',dark:'☾ Dark'};
const THEME_TITLES={auto:'Color theme: Auto (follows system)',light:'Color theme: Light',dark:'Color theme: Dark'};
function readThemePreference() {
  try {const saved=localStorage.getItem(THEME_KEY);return THEME_MODES.includes(saved)?saved:'auto';} catch {return 'auto';}
}
function applyColorScheme(mode=state.themeMode||'auto') {
  const valid=THEME_MODES.includes(mode)?mode:'auto';
  state.themeMode=valid;
  const doc=document.documentElement;
  if(doc){
    if(valid==='auto'){doc.removeAttribute?.('data-theme');if(doc.dataset)delete doc.dataset.theme;}
    else{doc.setAttribute?.('data-theme',valid);if(doc.dataset)doc.dataset.theme=valid;}
  }
  const toggle=$('#theme-toggle');
  if(toggle){
    toggle.textContent=THEME_LABELS[valid];
    toggle.title=THEME_TITLES[valid];
    toggle.setAttribute?.('aria-label',THEME_TITLES[valid]);
  }
}
function setColorScheme(mode) {
  const valid=THEME_MODES.includes(mode)?mode:'auto';
  try {if(valid==='auto')localStorage.removeItem(THEME_KEY);else localStorage.setItem(THEME_KEY,valid);} catch {}
  applyColorScheme(valid);
}
function requireSession(generation) {
  if(generation!==state.generation){const error=new Error('Session changed');error.staleSession=true;throw error;}
}
const SESSION_KEY='job-server-web-session';
function saveSession() {
  try {sessionStorage.setItem(SESSION_KEY,JSON.stringify({token:state.token,expires:state.expires,authenticated:state.authenticated}));} catch {}
}
function clearSession() {
  try {sessionStorage.removeItem(SESSION_KEY);} catch {}
  state.generation++;state.detailRequest++;state.accountsRequest++;state.accountRequest++;state.activityRequest++;state.browseRequest++;
  Object.assign(state,{token:null,expires:0,authenticated:0,me:null,capabilities:null,job:null,jobInfo:null,queueBusy:false,offset:0,page:0,paused:false,refreshPending:false,browsePath:'',resetUser:null,names:null,ownerUsers:null,priorityEdited:false,noteEdited:false,reservationEdited:false,dependencyEdited:false,jobs:null});$('#job-note').value='';$('#note-status').textContent='';
  $('#signin').hidden=false;$('#user-chip').hidden=true;$('#signout').hidden=true;$('#accounts-nav').hidden=true;$('#account-nav').hidden=true;$('#pause').hidden=true;
  if($('#reset-dialog').open)$('#reset-dialog').close();clearPasswordForms();
  for(const id of ['jobs-body','queue-body','users-body','devices-body','result-files','my-devices-body','browser-body','activity-body'])clearList($('#'+id));
  for(const id of ['log','detail-name','detail-id','detail-spec','queue-summary'])$('#'+id).textContent='';
  for(const id of ['running','pending','cpu','memory','cpu-now','memory-now'])$('#'+id).textContent='—';
  clearTrends();
  $('#job-controls').hidden=true;setSignedIn(false);return state.generation;
}

// The server asks administrator calls for a sign-in in the last 300 s; 240 leaves a margin.
function adminFresh() { return Date.now()/1000-state.authenticated<=240; }
async function api(method,path,body,options={}) {
  const generation=state.generation;
  if (!options.public && (!state.token || state.expires<Date.now()/1000+10 || (path.startsWith('/admin/') && !adminFresh()))) throw Object.assign(new Error('Sign in again to continue.'),{status:401});
  requireSession(generation);
  const headers={...options.headers};
  if (!options.public) headers.Authorization='Bearer '+state.token;
  if (options.token) headers.Authorization='Bearer '+options.token;
  let payload;
  if (body instanceof Blob || body instanceof ArrayBuffer) payload=body;
  else if (method==='POST'||method==='PUT') {headers['Content-Type']='application/json';payload=JSON.stringify(body||{});}
  const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),10000);
  let response;
  try {
    response=await fetch('/api/v1'+path,{method,headers,body:payload,credentials:'omit',redirect:'error',cache:'no-store',signal:controller.signal});
    requireSession(generation);
    if (!response.ok) {
      const error=await response.json().catch(()=>({message:'Server request failed'}));
      requireSession(generation);
      if (response.status===401&&!options.public) state.token=null;
      const failure=new Error(error.code==='origin_forbidden'
        ? 'Remote access needs setup on the server PC. In Job Server, open Settings → Web access URLs and add '+location.origin+'. Save, then choose Server → Restart.'
        : error.message||'Server request failed');
      failure.status=response.status;failure.code=error.code;throw failure;
    }
    if (response.headers.get('X-API-Version')!=='1') throw new Error('Unsupported server API version');
    const result=await response.json();requireSession(generation);return result;
  } catch(error) {
    if(error.name==='AbortError')throw new Error('Connection timed out. Check the server and Tailscale Serve destination.');
    throw error;
  } finally {clearTimeout(timer);}
}
async function login(username,password) {
  const generation=clearSession();
  $('#login-status').textContent='Signing in…';
  try {
    const session=await api('POST','/auth/web-login',{username,password},{public:true});
    requireSession(generation);
    state.token=session.token;state.expires=session.expires_at;state.authenticated=Date.now()/1000;
    await openSession();
  } catch(error) {if(generation===state.generation)clearSession();throw error;}
}
async function openSession() {
  state.me=await api('GET','/me');state.capabilities=await api('GET','/capabilities');
  // Said before submitting: a job that grows past it is stopped. Servers before 1.13.2 do not tell.
  const quota=state.capabilities.storage_quota_mb;
  $('#storage-limit').textContent=typeof quota==='number'?' A job is stopped once its work folder, scratch files included, passes '+gb(quota)+' GiB.':'';
  const admin=state.me.role==='admin';
  // Who is signed in is shown as a chip leading to My account, unlike the Sign out action.
  $('#signin').hidden=true;$('#signout').hidden=false;$('#user-chip').hidden=false;
  $('#user-name').textContent=state.me.username;$('#user-role').textContent=admin?'Administrator':'User';
  $('#user-initial').textContent=state.me.username.slice(0,1).toUpperCase();$('#accounts-nav').hidden=!admin;$('#account-nav').hidden=false;$('#pause').hidden=!admin;
  $('#login-status').textContent='';setSignedIn(true);
  $('#jobs-caption').textContent=admin?'All jobs on this server.':'Your jobs on this server.';
  saveSession();message('');await refresh();followRoute();
}
async function restoreSession() {
  let saved;
  try {saved=JSON.parse(sessionStorage.getItem(SESSION_KEY)||'null');} catch {}
  const generation=clearSession();
  if(!saved||typeof saved.token!=='string'||!saved.token||saved.token.length>256||
     !Number.isFinite(saved.expires)||saved.expires<Date.now()/1000+10||
     !Number.isFinite(saved.authenticated)||saved.authenticated>Date.now()/1000+30) {
    startAtLoginAddress();await refresh();return;
  }
  state.token=saved.token;state.expires=saved.expires;state.authenticated=saved.authenticated;
  try {await openSession();} catch(error) {if(generation===state.generation){clearSession();startAtLoginAddress();}throw error;}
}
$('#login-form').addEventListener('submit',event=>{
  event.preventDefault();const form=event.currentTarget,submit=form.querySelector('[type=submit]');
  if(submit.disabled)return;submit.disabled=true;
  const username=form.elements.username.value.trim(),password=form.elements.password.value;
  form.elements.password.value='';
  safe(()=>login(username,password)).finally(()=>{submit.disabled=false;});
});
$('#signin').addEventListener('click',()=>{panel('login');$('#login-status').textContent='';});
function cancelLogin(){if($('#login-form').querySelector('[type=submit]').disabled)clearSession();$('#login-form').elements.password.value='';if(state.me)panel('overview');}
$('#close-login').addEventListener('click',cancelLogin);
function signOut() {
  const token=state.token;clearSession();
  // The next person to sign in here starts from the sign-in page, not from this user's page.
  try {globalThis.history?.replaceState?.({depth:0},'','#login');} catch {}
  if(token)fetch('/api/v1/auth/logout',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:'{}',credentials:'omit',redirect:'error',cache:'no-store',keepalive:true}).catch(()=>{});
}
$('#signout').addEventListener('click',signOut);
$('#user-chip').addEventListener('click',()=>panel('account'));

// Remove credentials stored by older browser clients; never read or reuse them.
try {globalThis.indexedDB?.deleteDatabase('moleditpy-job-server');} catch {}

// Each page has its own address, so the browser's Back and Forward move between pages
// of this app instead of leaving it, and a reload stays on the same page.
const PAGES=['overview','submit','accounts','account'];
const JOB_ID=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
function route() {
  const hash=String(globalThis.location?.hash||'').replace(/^#/,'');
  if(hash==='login')return {name:'login'};
  if(hash.startsWith('job/')&&JOB_ID.test(hash.slice(4)))return {name:'detail',job:hash.slice(4).toLowerCase()};
  return {name:PAGES.includes(hash)?hash:'overview'};
}
function startAtLoginAddress() {
  // A signed-out arrival at the overview's address starts from the sign-in
  // page's own address instead, so signing in puts the overview on top of
  // it and the browser's Back returns to the sign-in page. A deep link to
  // another page is kept, and signing in follows it as before.
  if(route().name!=='overview')return;
  try {globalThis.history?.replaceState?.({depth:0},'','#login');} catch {}
}
function remember(name,job) {
  const hash='#'+(name==='detail'?'job/'+job:name);
  if(!globalThis.history?.pushState||globalThis.location?.hash===hash)return;
  if(!globalThis.location?.hash&&name==='overview')history.replaceState({depth:0},'',hash);
  else history.pushState({depth:(history.state?.depth||0)+1},'',hash);
}
function followRoute() {
  const target=route();
  if(target.name==='detail'){if(state.job!==target.job)safe(()=>detail(target.job,true,{record:false}));}
  else if(target.name==='login')panel('overview');
  else if(target.name==='accounts'&&state.me?.role!=='admin')panel('overview',{record:false});
  else panel(target.name,{record:false});
}
globalThis.addEventListener?.('popstate',()=>{
  if(!state.me||route().name==='login')panel('login',{record:false});
  else followRoute();
});
function panel(name,{record=true,job=null}={}) {
  if (name==='accounts'&&state.me?.role!=='admin') return;
  if (record) remember(name,job);
  document.body.classList.toggle('login-page',name==='login');
  document.querySelectorAll('.panel').forEach(element=>element.hidden=element.id!==name);
  document.querySelectorAll('.nav').forEach(element=>element.classList.toggle('active',element.dataset.panel===name));
  const title={overview:'Overview',submit:'Submit a job',accounts:'Users & devices',account:'My account',detail:'Job details',login:'Sign in'}[name];
  $('#page-title').textContent=title;
  // Named per page, so the browser's history and tab list say where each entry leads.
  document.title=title+' · Job Server';
  if (name!=='detail') {state.job=null;state.detailRequest++;}
  if (name==='accounts') safe(accounts);
  if (name==='account'&&state.me) safe(accountPage);
  if (name==='overview'&&state.me) safe(refresh);
}
document.querySelectorAll('[data-panel]').forEach(element=>element.addEventListener('click',()=>panel(element.dataset.panel)));
// Back to where the job was opened from, as the browser's Back button would.
$('#back').addEventListener('click',()=>{if(globalThis.history?.state?.depth>0)history.back();else panel('overview');});
async function refresh() {
  const generation=state.generation;
  if(state.busy&&state.busyGeneration===generation){state.refreshPending=true;return;}
  state.busy=true;state.busyGeneration=generation;
  try {
    const health=await api('GET','/health',null,{public:true});
    connection('Server online · '+health.server_version,true);
    showPc(health);
    if(!state.me)return;
    // Past the administrator sign-in window the refresh reads only what any user may,
    // so a page left open stays signed in instead of failing every 5 seconds.
    const admin=state.me.role==='admin'&&adminFresh();
    if(admin&&!$('#accounts').hidden)await accounts();
    const resource=await api('GET','/system/resources');
    $('#running').textContent=resource.running;$('#pending').textContent=resource.pending;
    $('#cpu').textContent=resource.reserved_cpus+' / '+resource.cpus;
    $('#memory').textContent=gb(resource.reserved_memory_mb)+' / '+gb(resource.memory_mb);
    $('#cpu-now').textContent=typeof resource.cpu_percent==='number'?Math.round(resource.cpu_percent)+'%':'—';
    $('#memory-now').textContent=typeof resource.memory_percent==='number'?gb(resource.memory_used_mb)+' / '+gb(resource.memory_total_mb):'—';
    const shares={'cpu-now':typeof resource.cpu_percent==='number'?resource.cpu_percent:null,'memory-now':typeof resource.memory_percent==='number'?resource.memory_percent:null,cpu:share(resource.reserved_cpus,resource.cpus),memory:share(resource.reserved_memory_mb,resource.memory_mb)};
    const hyper=Number.isInteger(resource.cpu_cores)&&Number.isInteger(resource.cpu_threads)&&resource.cpu_cores>0&&resource.cpu_cores<resource.cpu_threads;
    coreLine.share=hyper?100*resource.cpu_cores/resource.cpu_threads:null;coreLine.cores=hyper?resource.cpu_cores:null;
    for(const [key,value] of Object.entries(shares))dial(key,value);
    renderGpus(resource);
    dialMark('cpu-now',coreLine.share);drawTrend('cpu-now');
    // Optional: a server from before 0.12 has no history, and the figures work without it.
    const since=trendState.rows.length?trendState.rows[trendState.rows.length-1][0]:Math.max(0,serverNow()-trendState.span);
    try {mergeHistory(await api('GET','/system/resources/history?since='+since));} catch(error) {if(error.staleSession||error.status===401)throw error;}
    renderQueue(await api('GET','/queue'));
    state.paused=resource.paused;$('#queue-label').textContent=resource.paused?'Queue paused':'Shared queue';$('#pause').textContent=resource.paused?'Resume queue':'Pause queue';
    const page=state.page;
    const jobs=await api('GET',(admin?'/admin/jobs':'/jobs')+'?limit=50&offset='+page*50);
    if(page!==state.page){state.refreshPending=true;return;}
    $('#jobs-caption').textContent=admin?'All jobs on this server.':state.me.role==='admin'?'Your jobs on this server. Sign in again to see everyone\'s.':'Your jobs on this server.';
    if(admin&&(!state.names||jobs.some(job=>!state.names[job.owner_id]))){
      state.names=Object.fromEntries((await api('GET','/admin/users')).map(user=>[user.id,user.username]));
    }
    state.jobs=jobs;
    renderList($('#jobs-body'),[state.sort,jobs.map(job=>[job.id,job.number,job.spec.name,job.spec.note,admin?state.names[job.owner_id]||null:null,job.display_state,job.priority,job.force_run,job.queue_ahead,job.spec.resources.cpus_per_task,job.spec.resources.memory_mb,job.disk_bytes,job.created_at,job.started_at])],()=>{const rows=[];
    for(const job of sortedJobs(jobs)){
      const row=document.createElement('tr');row.className='clickable';row.dataset.state=job.state;row.dataset.display=job.display_state;
      // The whole row opens the job, unless the click was on a button or ends a text selection.
      row.addEventListener('click',event=>{if(event.target?.closest?.('button')||String(globalThis.getSelection?.()||''))return;safe(()=>detail(job.id));});
      cell(row,job.number??'','job-number');
      const name=cell(row,job.spec.name,'job-name');
      const id=document.createElement('small');id.className='job-id';id.textContent=(admin?(state.names[job.owner_id]||'(deleted user)')+' · ':'')+job.id;name.append(id);
      const status=cell(row,'');const badge=document.createElement('span');badge.className='badge '+job.display_state.toLowerCase();badge.textContent=job.display_state;status.append(badge);const priority=document.createElement('small');priority.className='job-id';priority.textContent='Priority '+(job.priority??0)+(job.force_run?' · Force requested':'')+(typeof job.queue_ahead==='number'?' · '+ahead(job.queue_ahead):'');status.append(priority);
      cell(row,cores(job.spec.resources.cpus_per_task)+' · '+gb(job.spec.resources.memory_mb)+' GiB'+gpuText(job.spec.resources.gpus||0));cell(row,size(job.disk_bytes));cell(row,job.spec.note||'','job-note');cell(row,date(job.created_at));cell(row,date(job.started_at));button(cell(row,''),'Open',()=>detail(job.id));rows.push(row);
    }
    if(!jobs.length){const row=document.createElement('tr');const empty=cell(row,'No jobs on this page.','empty');empty.colSpan=9;rows.push(row);}
    return rows;});
    filterJobs();
    $('#previous-page').disabled=state.page===0;$('#next-page').disabled=jobs.length<50;$('#page-number').textContent='Page '+(state.page+1);
    if(state.job)await detail(state.job,false);
  } catch(error) {if(!error.staleSession)connection('Connection failed');throw error;
  } finally {
    if(state.busyGeneration===generation){
      state.busy=false;
      if(state.refreshPending){state.refreshPending=false;safe(refresh);}
    }
  }
}
// Click a heading to sort this page; again to reverse. Newest first until then.
const SORT_KEYS={number:job=>job.number??-1,name:job=>String(job.spec.name).toLowerCase(),state:job=>job.display_state,reserved:job=>[job.spec.resources.cpus_per_task,job.spec.resources.memory_mb],disk:job=>job.disk_bytes??-1,note:job=>String(job.spec.note||'').toLowerCase(),submitted:job=>job.created_at??0,started:job=>job.started_at??Infinity};
function compareKeys(a,b){if(Array.isArray(a))return compareKeys(a[0],b[0])||compareKeys(a[1],b[1]);return a<b?-1:a>b?1:0;}
function sortedJobs(jobs){const [key,direction]=state.sort,value=SORT_KEYS[key]||SORT_KEYS.number;return [...jobs].sort((a,b)=>direction*compareKeys(value(a),value(b))||compareKeys(b.created_at??0,a.created_at??0));}
function showSort(){for(const heading of document.querySelectorAll('#jobs-head .sort')){if(heading.dataset.sort===state.sort[0])heading.setAttribute('aria-sort',state.sort[1]>0?'ascending':'descending');else heading.removeAttribute?.('aria-sort');}}
for(const heading of document.querySelectorAll('#jobs-head .sort'))heading.addEventListener('click',()=>{
  const key=heading.dataset.sort;state.sort=[key,state.sort[0]===key?-state.sort[1]:(['number','disk','submitted','reserved'].includes(key)?-1:1)];showSort();
  if(state.jobs)safe(refresh);
});
showSort();
const STATE_FILTERS={active:['UPLOADING','PENDING','RUNNING'],finished:['DONE','FAILED','CANCELLED','LOST'],problem:['FAILED','CANCELLED','LOST']};
// The dashboard's "Running and waiting", matched on the displayed state as there.
const DISPLAY_FILTERS={runningwaiting:['RUNNING','PENDING','QUEUED','BLOCKED','HELD','UPLOADING']};
function filterJobs() {
  const words=($('#job-filter').value||'').toLowerCase().split(/\s+/).filter(Boolean);
  const key=$('#job-state-filter').value||'';
  const states=STATE_FILTERS[key],displays=DISPLAY_FILTERS[key];
  for(const row of $('#jobs-body').children){
    if(!row.dataset?.state){row.hidden=false;continue;}
    const text=(row.textContent||'').toLowerCase();
    const shown=states!==undefined?states.includes(row.dataset.state):displays!==undefined?displays.includes(row.dataset.display):true;
    row.hidden=!words.every(word=>text.includes(word))||!shown;
  }
}
$('#job-filter').addEventListener('input',filterJobs);
$('#job-state-filter').addEventListener('change',filterJobs);
$('#refresh').addEventListener('click',()=>safe(refresh));
$('#previous-page').addEventListener('click',()=>{state.page=Math.max(0,state.page-1);safe(refresh);});
$('#next-page').addEventListener('click',()=>{state.page++;safe(refresh);});
$('#pause').addEventListener('click',()=>safe(async()=>{await api('POST','/admin/queue/pause',{paused:!state.paused});await refresh();}));

// Input files for a new job, in the order the command numbers them: {1} is the first
// row and also {input}. Each entry keeps the browser File and the path it gets in the
// job folder, which a dropped or chosen folder fills with its own structure.
const uploads={list:[],next:1,busy:false,abort:false,dragFrom:null};
const UPLOAD_RESERVED=new Set(['.moleditpy_rc','.moleditpy_rc.tmp','moleditpy_run.sh','moleditpy_run.ps1','job.log','payload.ps1','.server_process','.moleditpy_server_job.json']);
const UPLOAD_DEVICE=/^(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])(?:\.|$)/i;
// The server's own rules (files.validate_path), checked here so a bad name is shown on
// its row before anything is hashed or reserved.
function uploadPathProblem(path) {
  if(!path||path.length>1024||path.includes('\\'))return 'Use a relative path with / between folders';
  for(const part of path.split('/')){
    if(!part||part==='.'||part==='..')return 'Empty, . or .. folder name';
    if(/[. ]$/.test(part))return 'A name cannot end with a dot or a space';
    if(part.length>255)return 'A name is longer than 255 characters';
    if([...part].some(c=>c.charCodeAt(0)<32||':<>"|?*'.includes(c)))return 'Names cannot contain : < > " | ? * or control characters';
    if(UPLOAD_DEVICE.test(part))return part+' is a reserved Windows device name';
    if(UPLOAD_RESERVED.has(part.toLowerCase()))return part+' is reserved for the server';
  }
  return '';
}
// Per row: its own problem, or the clash the server would refuse (same name ignoring
// case, or a file where another row needs a folder).
function uploadProblems() {
  const problems=uploads.list.map(entry=>uploadPathProblem(entry.path));
  const seen=new Map();
  uploads.list.forEach((entry,index)=>{const key=entry.path.toLowerCase();if(problems[index])return;if(seen.has(key)){problems[index]='Same path as row '+(seen.get(key)+1);return;}seen.set(key,index);});
  uploads.list.forEach((entry,index)=>{
    if(problems[index])return;const parts=entry.path.toLowerCase().split('/');
    for(let depth=1;depth<parts.length;depth++){const folder=parts.slice(0,depth).join('/');if(seen.has(folder)){problems[index]='Row '+(seen.get(folder)+1)+' is a file named like this folder';break;}}
  });
  return problems;
}
function formatBytes(size) {
  if(size<1024)return size+' B';
  const units=['KiB','MiB','GiB','TiB'];let value=size/1024,unit=0;
  while(value>=1024&&unit<units.length-1){value/=1024;unit++;}
  return value.toFixed(value<10?1:0)+' '+units[unit];
}
// A file with the path of one already listed replaces it in place: choosing an edited
// input again should not leave the old copy in the job.
function addUploads(entries) {
  if(uploads.busy)return;let replaced=0;
  for(const {file,path} of entries){
    const clean=String(path||file.name).replace(/^\/+/,'');
    const index=uploads.list.findIndex(entry=>entry.path.toLowerCase()===clean.toLowerCase());
    const entry={id:uploads.next++,file,path:clean};
    if(index>=0){uploads.list[index]=entry;replaced++;}else uploads.list.push(entry);
  }
  renderUploads();
  if(replaced)message(replaced+' listed file'+(replaced===1?' was':'s were')+' replaced by the new copy.');
}
function moveUpload(from,to) {
  if(uploads.busy||from===to||from<0||to<0||from>=uploads.list.length||to>=uploads.list.length)return;
  const [entry]=uploads.list.splice(from,1);uploads.list.splice(to,0,entry);renderUploads();
}
function removeUpload(index) { if(uploads.busy)return;uploads.list.splice(index,1);renderUploads(); }
function clearUploads() { if(uploads.busy)return;uploads.list=[];renderUploads(); }
function smallButton(parent,text,label,call,disabled) {
  const element=document.createElement('button');element.type='button';element.textContent=text;
  element.title=label;element.setAttribute('aria-label',label);element.disabled=!!disabled;
  element.addEventListener('click',call);parent.append(element);return element;
}
function renderUploads() {
  const list=$('#file-list'),problems=uploadProblems(),busy=uploads.busy,count=uploads.list.length;
  list.replaceChildren(...uploads.list.map((entry,index)=>{
    const row=document.createElement('li');row.className='file-row'+(problems[index]?' invalid':'');
    row.draggable=!busy;row.dataset.index=String(index);
    const number=document.createElement('span');number.className='file-number';number.textContent='{'+(index+1)+'}';
    number.title=index?'Use {'+(index+1)+'} in the command':'Use {1} or {input} in the command';
    const name=document.createElement('input');name.className='file-path';name.value=entry.path;name.disabled=busy;
    name.setAttribute('aria-label','Path of file '+(index+1)+' in the job folder');name.spellcheck=false;
    name.addEventListener('change',()=>{entry.path=name.value.trim().replace(/^\/+/,'');renderUploads();});
    const size=document.createElement('small');size.className='file-size';size.textContent=formatBytes(entry.file.size);
    const actions=document.createElement('span');actions.className='file-actions';
    smallButton(actions,'↑','Move up',()=>moveUpload(index,index-1),busy||index===0);
    smallButton(actions,'↓','Move down',()=>moveUpload(index,index+1),busy||index===count-1);
    smallButton(actions,'×','Remove',()=>removeUpload(index),busy);
    row.append(number,name,size,actions);
    if(problems[index]){const problem=document.createElement('small');problem.className='file-problem';problem.textContent=problems[index];row.append(problem);}
    row.addEventListener('dragstart',event=>{uploads.dragFrom=index;event.dataTransfer?.setData('application/x-job-file',String(index));if(event.dataTransfer)event.dataTransfer.effectAllowed='move';row.classList.add('dragging');});
    row.addEventListener('dragend',()=>{uploads.dragFrom=null;row.classList.remove('dragging');});
    row.addEventListener('dragover',event=>{if(uploads.dragFrom===null)return;event.preventDefault();row.classList.add('drop-target');});
    row.addEventListener('dragleave',()=>row.classList.remove('drop-target'));
    row.addEventListener('drop',event=>{if(uploads.dragFrom===null)return;event.preventDefault();event.stopPropagation();row.classList.remove('drop-target');const from=uploads.dragFrom;uploads.dragFrom=null;moveUpload(from,index);});
    return row;
  }));
  const total=uploads.list.reduce((sum,entry)=>sum+entry.file.size,0),bad=problems.filter(Boolean).length;
  $('#file-summary').textContent=count?count+' file'+(count===1?'':'s')+' · '+formatBytes(total)+(bad?' · '+bad+' to fix':''):'No files yet. A job can also run without any.';
  $('#clear-files').hidden=!count;$('#clear-files').disabled=busy;
  $('#drop-zone').classList.toggle('disabled',busy);
  showPlaceholders();
}
// What {1}, {2}, ... in the command will be, and the numbers that have no file.
function commandFileNumbers(command) {
  const numbers=new Set();
  for(const match of String(command||'').matchAll(/\{(\d+)\}/g))if(match.index===0||command[match.index-1]!=='$')numbers.add(Number(match[1]));
  return [...numbers].sort((a,b)=>a-b);
}
function showPlaceholders() {
  const command=$('#submit-form').elements?.command?.value||'',count=uploads.list.length;
  const numbers=commandFileNumbers(command),missing=numbers.filter(number=>number<1||number>count);
  const usesInput=/\{(input|stem|output|all)\}/.test(command)||numbers.length>0;
  const hint=$('#placeholder-hint');
  if(missing.length)hint.textContent='The command uses '+missing.map(n=>'{'+n+'}').join(', ')+', but '+(count?'only '+count+' file'+(count===1?' is':'s are')+' listed':'no files are listed')+'.';
  else if(usesInput&&!count)hint.textContent='The command refers to an input file, but no files are listed.';
  else if(count)hint.textContent=uploads.list.slice(0,6).map((entry,index)=>'{'+(index+1)+'} = '+entry.path).join(' · ')+(count>6?' · …':'')+(count>1?' · {all} = all '+count:'');
  else hint.textContent='';
  hint.classList.toggle('problem',missing.length>0||(usesInput&&!count));
}
// Folders dropped from the desktop arrive as entries to walk; a browser without that
// API still hands over the plain files.
function readEntries(reader) { return new Promise((resolve,reject)=>reader.readEntries(resolve,reject)); }
async function walkEntry(entry,prefix,found) {
  if(entry.isFile){found.push({file:await new Promise((resolve,reject)=>entry.file(resolve,reject)),path:prefix+entry.name});return;}
  if(!entry.isDirectory)return;
  const reader=entry.createReader();
  for(let batch=await readEntries(reader);batch.length;batch=await readEntries(reader))
    for(const child of [...batch].sort((a,b)=>a.name.localeCompare(b.name,undefined,{numeric:true})))await walkEntry(child,prefix+entry.name+'/',found);
}
async function droppedFiles(transfer) {
  const entries=[...(transfer.items||[])].filter(item=>item.kind==='file').map(item=>item.webkitGetAsEntry?.()).filter(Boolean);
  if(!entries.length)return [...(transfer.files||[])].map(file=>({file,path:file.name}));
  const found=[];for(const entry of entries)await walkEntry(entry,'',found);return found;
}
function carriesFiles(event) { return [...(event.dataTransfer?.types||[])].includes('Files'); }
function dropFiles(event) {
  if(!carriesFiles(event))return;event.preventDefault();$('#drop-zone').classList.remove('over');
  if(uploads.busy){message('Wait for the current upload to finish before adding files.');return;}
  if(!state.me)return;
  const transfer=event.dataTransfer;safe(async()=>addUploads(await droppedFiles(transfer)));
}
$('#add-files').addEventListener('click',()=>$('#file-picker').click());
$('#add-folder').addEventListener('click',()=>$('#folder-picker').click());
$('#file-picker').addEventListener('change',event=>{addUploads([...event.target.files].map(file=>({file,path:file.name})));event.target.value='';});
$('#folder-picker').addEventListener('change',event=>{addUploads([...event.target.files].map(file=>({file,path:file.webkitRelativePath||file.name})));event.target.value='';});
$('#clear-files').addEventListener('click',clearUploads);
$('#drop-zone').addEventListener('keydown',event=>{if(event.target===event.currentTarget&&(event.key==='Enter'||event.key===' ')){event.preventDefault();$('#file-picker').click();}});
$('#drop-zone').addEventListener('dragenter',event=>{if(carriesFiles(event))$('#drop-zone').classList.add('over');});
$('#drop-zone').addEventListener('dragleave',event=>{if(!event.currentTarget.contains?.(event.relatedTarget))$('#drop-zone').classList.remove('over');});
$('#submit-form').addEventListener('paste',event=>{const files=[...(event.clipboardData?.files||[])];if(!files.length)return;event.preventDefault();addUploads(files.map(file=>({file,path:file.name})));});
$('#submit-form').elements?.command?.addEventListener?.('input',showPlaceholders);
// A file let go anywhere on the page would otherwise make the browser open it in this
// tab and drop the sign-in. On the submit page it is added; elsewhere it is ignored.
addEventListener('dragover',event=>{if(carriesFiles(event)){event.preventDefault();if(event.dataTransfer)event.dataTransfer.dropEffect=$('#submit').hidden?'none':'copy';}});
addEventListener('drop',event=>{if(!carriesFiles(event))return;event.preventDefault();if(!$('#submit').hidden)dropFiles(event);});
addEventListener('beforeunload',event=>{if(uploads.busy){event.preventDefault();event.returnValue='';}});
$('#cancel-upload').addEventListener('click',()=>{uploads.abort=true;$('#cancel-upload').disabled=true;$('#upload-progress').textContent='Stopping after this piece…';});
renderUploads();

// Web Crypto hashes a whole buffer at once, so very large files go through the bundled
// hash a slice at a time instead of being read into memory whole.
const WHOLE_FILE_DIGEST=256*1024*1024,DIGEST_SLICE=8*1024*1024;
async function fileDigest(file,progress) {
  if(globalThis.crypto?.subtle&&file.size<=WHOLE_FILE_DIGEST)return digest(await file.arrayBuffer());
  const hash=sha256.create();
  for(let offset=0;offset<file.size;offset+=DIGEST_SLICE){
    if(uploads.abort)throw Object.assign(new Error('Upload stopped.'),{stopped:true});
    hash.update(await file.slice(offset,offset+DIGEST_SLICE).arrayBuffer());progress(Math.min(file.size,offset+DIGEST_SLICE));
  }
  return hash.hex();
}
function setUploadBar(done,total) { const bar=$('#upload-bar');bar.hidden=!total;bar.max=Math.max(1,total);bar.value=done; }
function filePath(path) { return path.split('/').map(encodeURIComponent).join('/'); }

$('#submit-form').addEventListener('submit',event=>{
  event.preventDefault();const form=event.currentTarget;return safe(async()=>{
    if(!state.me)throw new Error('Sign in before submitting a job.');
    if(uploads.busy)return;
    const problems=uploadProblems(),first=problems.findIndex(Boolean);
    if(first>=0)throw new Error('Input file '+(first+1)+': '+problems[first]+'.');
    const fields=form.elements,missing=commandFileNumbers(fields.command.value).filter(n=>n<1||n>uploads.list.length);
    if(missing.length)throw new Error('The command uses '+missing.map(n=>'{'+n+'}').join(', ')+', but '+uploads.list.length+' input file'+(uploads.list.length===1?' is':'s are')+' listed. Files are numbered from {1} in list order.');
    const generation=state.generation;
    const submit=form.querySelector('[type=submit]');submit.disabled=true;
    const entries=[...uploads.list],total=entries.reduce((sum,entry)=>sum+entry.file.size,0);
    uploads.busy=true;uploads.abort=false;renderUploads();$('#cancel-upload').hidden=!entries.length;$('#cancel-upload').disabled=false;
    try{
      const manifest=[];let hashed=0;
      for(const [index,entry] of entries.entries()){
        const label='Checking '+(index+1)+'/'+entries.length+' '+entry.path;$('#upload-progress').textContent=label+'…';
        const sha=await fileDigest(entry.file,done=>{setUploadBar(hashed+done,total);$('#upload-progress').textContent=label+' · '+Math.floor(done/entry.file.size*100)+'%';});
        if(uploads.abort)throw Object.assign(new Error('Upload stopped.'),{stopped:true});
        manifest.push({path:entry.path,size:entry.file.size,sha256:sha});hashed+=entry.file.size;setUploadBar(hashed,total);
      }
      const spec={name:fields.name.value,note:fields.note.value,command:fields.command.value,files:manifest,resources:{cpus_per_task:Number(fields.cpus.value),memory_mb:Math.max(0,Math.round(Number(fields.memory.value)*1024)),walltime_seconds:Number(fields.walltime.value),gpus:Number(fields.gpus?.value)||0},after_job:fields.after.value||null,chain_any:fields.chain_any.checked,auto_download:true,fetch_globs:fields.globs.value.split(',').map(x=>x.trim()).filter(Boolean)};
      const fingerprint=await digest(encoder.encode(JSON.stringify(spec)));
      requireSession(generation);
      // The same job submitted again, after a stop or a lost connection, reuses its key:
      // the server hands back the reservation and only the missing bytes are sent.
      const prior=JSON.parse(sessionStorage.getItem('pending-submit')||'null');
      const key=prior?.fingerprint===fingerprint?prior.key:randomId();
      sessionStorage.setItem('pending-submit',JSON.stringify({key,fingerprint}));
      const reservation=await api('POST','/jobs',spec,{headers:{'Idempotency-Key':key}});
      const statuses=await api('GET','/jobs/'+reservation.id+'/uploads'),byPath=new Map(entries.map(entry=>[entry.path,entry.file]));
      let sent=statuses.reduce((sum,entry)=>sum+(entry.complete?entry.size:entry.offset),0);setUploadBar(sent,total);
      for(const [index,entry] of statuses.entries()){if(entry.complete)continue;const file=byPath.get(entry.path);let offset=entry.offset;
        if(!file)throw new Error('The server expects '+entry.path+', which is no longer listed. Submit again.');
        while(offset<file.size){
          if(uploads.abort)throw Object.assign(new Error('Upload stopped. Submit again unchanged to continue where it stopped.'),{stopped:true});
          const end=Math.min(file.size,offset+state.capabilities.max_chunk_bytes);
          $('#upload-progress').textContent='Uploading '+(index+1)+'/'+statuses.length+' '+entry.path+' · '+Math.floor(offset/file.size*100)+'% · all '+Math.floor(sent/Math.max(1,total)*100)+'%';
          const result=await api('PUT','/jobs/'+reservation.id+'/files/'+filePath(entry.path),file.slice(offset,end),{headers:{'Content-Range':`bytes ${offset}-${end-1}/${file.size}`}});
          sent+=result.offset-offset;offset=result.offset;setUploadBar(sent,total);
        }
        if(!file.size)await api('PUT','/jobs/'+reservation.id+'/files/'+filePath(entry.path),new Blob([]));
      }
      await api('POST','/jobs/'+reservation.id+'/commit');sessionStorage.removeItem('pending-submit');
      uploads.busy=false;uploads.list=[];renderUploads();
      $('#upload-progress').textContent='Job accepted.';message('');state.page=0;await refresh();await detail(reservation.id);
    }catch(error){if(error.stopped){$('#upload-progress').textContent=error.message;return;}$('#upload-progress').textContent='';throw error;}
    finally{submit.disabled=false;uploads.busy=false;uploads.abort=false;$('#cancel-upload').hidden=true;setUploadBar(0,0);renderUploads();}
  });
});
async function detail(id,reset=true,{record=true}={}){
  if(!id)return;
  const request=++state.detailRequest;
  state.job=id;if(reset){state.resultFiles=null;state.browseRequest++;clearList($('#browser-body'));$('#browse-path').textContent='/';state.jobInfo=null;$('#job-controls').hidden=true;state.offset=0;$('#log').textContent='';$('#detail-name').textContent='Loading…';$('#detail-id').textContent=id;$('#detail-spec').textContent='';clearList($('#result-files'));panel('detail',{record,job:id});state.job=id;}
  const current=()=>state.job===id&&state.detailRequest===request;
  const job=await api('GET','/jobs/'+id);if(!current())return;state.jobInfo=job;
  if(reset&&job.state!=='UPLOADING')safe(()=>browse(id,''));
  $('#job-controls').hidden=state.me?.role!=='admin'||job.state!=='PENDING';
  // The page refreshes every few seconds: an edited priority stays until it is set or another job opens.
  if(reset)state.priorityEdited=false;
  if(!state.priorityEdited&&document.activeElement!==$('#job-priority'))$('#job-priority').value=job.priority??0;
  $('#hold-job').hidden=job.state!=='PENDING';$('#hold-job').textContent=job.held?'Release hold':'Hold';
  $('#hold-job').disabled=state.queueBusy;
  $('#owner-controls').hidden=state.me?.role!=='admin'||job.state==='UPLOADING';
  $('#reservation-controls').hidden=state.me?.role!=='admin'||!['PENDING','RUNNING'].includes(job.state);
  if(reset)state.reservationEdited=false;
  if(!state.reservationEdited&&![$('#job-cpus'),$('#job-memory'),$('#job-gpus')].includes(document.activeElement)){$('#job-cpus').value=job.spec.resources.cpus_per_task;$('#job-memory').value=Math.round(job.spec.resources.memory_mb/102.4)/10;state.reservationMemory=$('#job-memory').value;$('#job-gpus').value=job.spec.resources.gpus||0;}
  if(!$('#owner-controls').hidden)await ownerChoices(job,reset);if(!current())return;
  // Like the priority: a note being typed is not replaced by the periodic refresh.
  if(reset){state.noteEdited=false;$('#note-status').textContent='';}
  if(!state.noteEdited&&document.activeElement!==$('#job-note'))$('#job-note').value=job.spec.note||'';
  $('#dependency-controls').hidden=job.state!=='PENDING';
  if(reset)state.dependencyEdited=false;
  if(!state.dependencyEdited&&![$('#job-after'),$('#job-chain-any')].includes(document.activeElement)){$('#job-after').value=job.spec.after_job||'';$('#job-chain-any').checked=Boolean(job.spec.chain_any);}
  $('#force-job').textContent=job.force_run?'Cancel force request':'Force run…';
  $('#force-job').disabled=$('#set-priority').disabled=state.queueBusy;
  setText($('#detail-name'),job.spec.name+' · '+job.display_state+(typeof job.queue_ahead==='number'?' · '+ahead(job.queue_ahead):''));setText($('#detail-id'),id);
  const devices=job.spec.resources.gpu_devices;
  setText($('#detail-spec'),job.spec.command+'\n\n'+job.spec.resources.cpus_per_task+' CPU cores · '+gb(job.spec.resources.memory_mb)+' GiB'+gpuText(job.spec.resources.gpus||0)+(Array.isArray(devices)&&devices.length?' (device '+devices.join(', ')+')':'')+' · exit code '+(job.exit_code??'—')+(job.reason?'\n'+job.reason:''));
  $('#cancel-job').disabled=['DONE','FAILED','CANCELLED','LOST'].includes(job.state);
  $('#mark-lost').hidden=state.me?.role!=='admin'||job.state!=='RUNNING'||!String(job.reason||'').startsWith('NEEDS_RECHECK');
  const log=await api('GET',`/jobs/${id}/log?offset=${state.offset}&limit=65536`);if(!current())return;
  if(log.text){
    // Follow new output only while the reader is at the end; otherwise leave them where they are.
    const box=$('#log'),following=!(box.scrollHeight>box.clientHeight+box.scrollTop+8);
    box.textContent=(box.textContent+log.text).slice(-1000000);
    if(following&&typeof box.scrollHeight==='number')box.scrollTop=box.scrollHeight;
  }
  state.offset=log.next_offset;
  // A finished job's files no longer change, and listing a large folder costs the server a
  // walk of it, so the list is read once per opening of the job (and again on Refresh).
  const finished=['DONE','FAILED','CANCELLED','LOST'].includes(job.state);
  const files=!finished?[]:state.resultFiles?.id===id?state.resultFiles.files:await api('GET','/jobs/'+id+'/files');
  if(finished)state.resultFiles={id,files};
  if(!current())return;
  renderList($('#result-files'),[id,files],()=>files.map(entry=>{const row=document.createElement('li');const name=document.createElement('span');name.textContent=entry.path;const size=document.createElement('small');size.textContent=entry.size.toLocaleString()+' bytes';name.append(size);row.append(name);button(row,'Download',()=>download(id,entry));return row;}));
}
$('#job-note').addEventListener('input',()=>{state.noteEdited=true;$('#note-status').textContent='Not saved';});
$('#job-after').addEventListener('input',()=>{state.dependencyEdited=true;});
$('#job-chain-any').addEventListener('change',()=>{state.dependencyEdited=true;});
$('#set-dependency').addEventListener('click',()=>safe(async()=>{
  const job=state.jobInfo,id=state.job;
  if(!job||job.id!==id||job.state!=='PENDING')return;
  const after_job=($('#job-after').value||'').trim()||null;
  const chain_any=after_job?Boolean($('#job-chain-any').checked):false;
  $('#set-dependency').disabled=true;
  try {await api('POST','/jobs/'+encodeURIComponent(id)+'/dependency',{after_job,chain_any});} finally {$('#set-dependency').disabled=false;}
  state.dependencyEdited=false;
  message(after_job?'Dependency updated.':'Dependency cleared.');
  if(state.job===id)await detail(id,false);
}));
$('#save-note').addEventListener('click',()=>safe(async()=>{
  const id=state.job,note=$('#job-note').value;
  state.noteEdited=false;
  if(note.length>2000)throw new Error('A note can be at most 2000 characters.');
  $('#save-note').disabled=true;
  try {await api('POST','/jobs/'+id+'/note',{note});} finally {$('#save-note').disabled=false;}
  if(state.job!==id)return;
  // Typing during the save leaves the newer text unsaved, and says so.
  if(state.noteEdited)return;
  $('#note-status').textContent=note?'Saved':'Cleared';await detail(id,false);
}));
$('#refresh-detail').addEventListener('click',()=>{state.resultFiles=null;safe(()=>detail(state.job,false));});
$('#cancel-job').addEventListener('click',()=>safe(async()=>{if(!confirm('Stop this job and its child processes?'))return;await api('POST','/jobs/'+state.job+'/cancel');await detail(state.job,false);}));
$('#mark-lost').addEventListener('click',()=>safe(async()=>{if(!confirm('The server can no longer follow this job, for example after a restart of the server PC. Marking it lost releases its CPU and memory reservation. If its calculation might still be running, check first. Mark it lost?'))return;await api('POST','/admin/jobs/'+state.job+'/mark-lost');await detail(state.job,false);}));
async function queueControl(action) {
  const job=state.jobInfo,id=state.job,generation=state.generation;
  if(state.queueBusy||state.me?.role!=='admin'||!job||job.id!==id||job.state!=='PENDING')return;
  let path,body;
  if(action==='priority') {
    const priority=Number($('#job-priority').value);
    if(!Number.isInteger(priority)||priority < -1000||priority > 1000)throw new Error('Priority must be an integer from -1000 to 1000.');
    path='priority';body={priority};
  } else {
    const force_run=!job.force_run;
    if(force_run&&!confirm('Force this job to run? This overrides queue pause, waiting order, CPU/memory budgets and per-user active limits. It may overcommit this PC. Dependency conditions still apply.'))return;
    path='force-run';body={force_run};
  }
  state.queueBusy=true;$('#force-job').disabled=$('#set-priority').disabled=true;
  try {
    await api('POST','/admin/jobs/'+encodeURIComponent(id)+'/'+path,body);
    requireSession(generation);
    if(action==='priority')state.priorityEdited=false;
    if(state.job===id)await detail(id,false);
  } finally {
    if(generation===state.generation){state.queueBusy=false;$('#force-job').disabled=$('#set-priority').disabled=false;}
  }
}
$('#set-priority').addEventListener('click',()=>safe(()=>queueControl('priority')));
for(const field of [$('#job-cpus'),$('#job-memory'),$('#job-gpus')])field.addEventListener('input',()=>{state.reservationEdited=true;});
$('#set-reservation').addEventListener('click',()=>safe(async()=>{
  const job=state.jobInfo,id=state.job;
  if(state.me?.role!=='admin'||!job||job.id!==id||!['PENDING','RUNNING'].includes(job.state))return;
  // The field shows GiB to one decimal; an untouched field keeps the exact megabytes,
  // so correcting only the cores never moves the memory (or pushes it past the budget).
  const cpus_per_task=Number($('#job-cpus').value);
  const memory_mb=$('#job-memory').value===state.reservationMemory?job.spec.resources.memory_mb:Math.round(Number($('#job-memory').value)*1024);
  if(!Number.isInteger(cpus_per_task)||cpus_per_task<0||!Number.isFinite(memory_mb)||memory_mb<0)throw new Error('Enter a whole number of cores and a memory size of 0 or more.');
  $('#set-reservation').disabled=true;
  const gpus=Number($('#job-gpus').value)||0;
  try {await api('POST','/admin/jobs/'+encodeURIComponent(id)+'/resources',{cpus_per_task,memory_mb,gpus});} finally {$('#set-reservation').disabled=false;}
  state.reservationEdited=false;
  if(state.job===id)await detail(id,false);
}));
$('#job-priority').addEventListener('input',()=>{state.priorityEdited=true;});
$('#hold-job').addEventListener('click',()=>safe(()=>holdJob()));
$('#set-owner').addEventListener('click',()=>safe(()=>changeOwner()));
async function holdJob(){
  const job=state.jobInfo,id=state.job,generation=state.generation;
  if(state.queueBusy||!job||job.id!==id||job.state!=='PENDING')return;
  state.queueBusy=true;$('#hold-job').disabled=true;
  try {
    await api('POST','/jobs/'+encodeURIComponent(id)+'/hold',{held:!job.held});
    requireSession(generation);
    if(state.job===id)await detail(id,false);
  } finally {
    if(generation===state.generation){state.queueBusy=false;$('#hold-job').disabled=false;}
  }
}
// Enabled users to hand a job to; the current owner stays listed, even when disabled, so the choice shows who has it.
// Read when a job opens, not on every refresh: administrator reads need a recent sign-in, and the
// refresh must keep working after that lapses.
async function ownerChoices(job,reload){
  if((reload||!state.ownerUsers)&&adminFresh()){
    state.ownerUsers=await api('GET','/admin/users');
    state.names=Object.fromEntries(state.ownerUsers.map(user=>[user.id,user.username]));
  }
  const users=state.ownerUsers||[];
  const select=$('#job-owner'),chosen=document.activeElement===select?select.value:job.owner_id;
  const options=users.filter(user=>user.enabled||user.id===job.owner_id).map(user=>{const option=document.createElement('option');option.value=user.id;option.textContent=user.username+(user.role==='admin'?' (admin)':'')+(user.enabled?'':' (disabled)');return option;});
  if(!users.some(user=>user.id===job.owner_id)){const option=document.createElement('option');option.value=job.owner_id;option.textContent='(deleted user)';options.push(option);}
  select.replaceChildren(...options);select.value=chosen;
}
async function changeOwner(){
  const job=state.jobInfo,id=state.job,generation=state.generation,user_id=$('#job-owner').value;
  if(state.queueBusy||state.me?.role!=='admin'||!job||job.id!==id||!user_id||user_id===job.owner_id)return;
  if(!confirm('Give this job to '+(state.names?.[user_id]||'this user')+'? It leaves your job list if it was yours.'))return;
  state.queueBusy=true;$('#set-owner').disabled=true;
  try {
    await api('POST','/admin/jobs/'+encodeURIComponent(id)+'/owner',{user_id});
    requireSession(generation);
    if(state.job===id)await detail(id,false);
  } finally {
    if(generation===state.generation){state.queueBusy=false;$('#set-owner').disabled=false;}
  }
}
$('#force-job').addEventListener('click',()=>safe(()=>queueControl('force')));
async function download(id,entry){
  const generation=state.generation;
  if(!state.token||state.expires<Date.now()/1000+10)throw Object.assign(new Error('Sign in again to download results.'),{status:401});
  requireSession(generation);
  const response=await fetch('/api/v1/jobs/'+id+'/files/'+entry.path.split('/').map(encodeURIComponent).join('/'),{headers:{Authorization:'Bearer '+state.token},credentials:'omit',redirect:'error'});
  if(!response.ok)throw new Error('Download failed. Refresh your session and try again.');
  requireSession(generation);
  const blob=await response.blob();requireSession(generation);
  const checksum=await digest(await blob.arrayBuffer());
  requireSession(generation);
  // The folder browser has no manifest entry, so it checks the server's digest of this file.
  const expected=entry.sha256||response.headers.get('X-SHA256');
  if((entry.size!==undefined&&blob.size!==entry.size)||checksum!==expected)throw new Error('Downloaded checksum differs. Please retry.');
  saveBlob(blob,entry.path.split('/').pop());
}
function saveBlob(blob,name){
  const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=name;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
}
function size(bytes){
  if(typeof bytes!=='number')return '';
  if(bytes<1024)return bytes+' B';
  const units=['KB','MB','GB','TB'];let value=bytes,unit=-1;
  while(value>=1024&&unit<units.length-1){value/=1024;unit++;}
  return value.toFixed(1)+' '+units[unit];
}
// One folder at a time. Paths come from the server's listing, and every name is shown as text.
async function browse(job,path,offset=0){
  const request=++state.browseRequest;
  const result=await api('GET','/browse?path='+encodeURIComponent(path?job+'/'+path:job)+'&offset='+offset+'&limit=500');
  if(request!==state.browseRequest||state.job!==job)return;
  state.browsePath=path;$('#browse-path').textContent='/'+path;$('#browse-up').disabled=!path;
  if(!offset)$('#browser-body').replaceChildren();
  for(const entry of result.entries){
    const row=document.createElement('tr'),relative=entry.path.slice(job.length+1);
    const name=cell(row,entry.type==='directory'?'':entry.name,'job-name');
    if(entry.type==='directory')button(name,entry.name+'/',()=>browse(job,relative)).className='folder-link';
    cell(row,size(entry.size));
    const action=cell(row,'');
    if(entry.type==='directory')button(action,'ZIP',()=>downloadFolder(job,relative));
    else button(action,'Download',()=>download(job,{path:relative}));
    $('#browser-body').append(row);
  }
  if(result.next_offset!==null){
    const row=document.createElement('tr'),more=cell(row,'');more.colSpan=3;
    button(more,'Load more',()=>{row.remove();return browse(job,path,result.next_offset);});
    $('#browser-body').append(row);
  }else if(!offset&&!result.entries.length){
    const row=document.createElement('tr'),empty=cell(row,'This folder is empty.','empty');empty.colSpan=3;$('#browser-body').append(row);
  }
}
async function downloadFolder(job,path){
  const generation=state.generation;
  if(!state.token||state.expires<Date.now()/1000+10)throw Object.assign(new Error('Sign in again to download results.'),{status:401});
  message('Preparing ZIP…');
  const response=await fetch('/api/v1/jobs/'+job+'/archive'+(path?'?path='+encodeURIComponent(path):''),{headers:{Authorization:'Bearer '+state.token},credentials:'omit',redirect:'error'});
  requireSession(generation);
  if(!response.ok){const error=await response.json().catch(()=>({}));throw new Error(error.message||'The folder could not be downloaded.');}
  const blob=await response.blob();requireSession(generation);
  saveBlob(blob,(path?path.split('/').pop():'job-'+job.slice(0,8))+'.zip');message('');
}
$('#browse-up').addEventListener('click',()=>safe(()=>browse(state.job,state.browsePath.split('/').slice(0,-1).join('/'))));
$('#browse-refresh').addEventListener('click',()=>safe(()=>browse(state.job,state.browsePath)));
$('#browse-zip').addEventListener('click',()=>safe(()=>downloadFolder(state.job,state.browsePath)));
async function accounts(){
  const request=++state.accountsRequest,generation=state.generation;
  const users=await api('GET','/admin/users');
  const devices=await api('GET','/admin/devices');
  if(request!==state.accountsRequest||generation!==state.generation)return;
  state.names=Object.fromEntries(users.map(user=>[user.id,user.username]));
  renderList($('#users-body'),[state.me.user_id,users.map(user=>[user.id,user.username,user.role,user.enabled])],()=>{const rows=[];
  for(const user of users){
    const own=user.id===state.me.user_id,row=document.createElement('tr');
    cell(row,user.username+(own?' (you)':''));cell(row,user.role==='admin'?'Administrator':'User');cell(row,user.enabled?'Enabled':'Disabled');
    const action=cell(row,'','row-actions');
    if(own)button(action,'Change my password',()=>panel('account'));
    else{
      const change=(text,path,body)=>async()=>{if(confirm(text)){await api('POST','/admin/users/'+user.id+path,body);await accounts();}};
      if(user.enabled)button(action,'Disable',change('Disable '+user.username+'? Their sign-ins and devices stop working at once. Their queued and running jobs are not cancelled.','/disable'));
      else button(action,'Enable',change('Enable '+user.username+'? Their password and devices start working again.','/enable'));
      button(action,'Reset password',()=>openReset(user));
      if(user.role==='admin')button(action,'Make user',change('Make '+user.username+' a regular user? They lose administration at once.','/role',{role:'user'}));
      else button(action,'Make administrator',change('Make '+user.username+' an administrator? Administrators can manage every user and job on this server.','/role',{role:'admin'}));
      button(action,'Delete',async()=>{
        const typed=prompt('Delete '+user.username+' permanently? Their sign-in and devices are removed and this cannot be undone. Finished jobs and files stay on the server under a deleted owner. To keep the account recoverable, disable it instead.\n\nType '+user.username+' to confirm:');
        if(typed===null)return;
        if(typed.trim()!==user.username){message('Not deleted: the name did not match.');return;}
        await api('DELETE','/admin/users/'+user.id);message('');await accounts();
      });
    }
    rows.push(row);
  }
  return rows;});
  renderList($('#devices-body'),[users,devices],()=>{const rows=[];
  for(const device of devices){const row=document.createElement('tr');cell(row,device.id);cell(row,users.find(u=>u.id===device.user_id)?.username||device.user_id);cell(row,date(device.last_access));cell(row,origin(device));const action=cell(row,'');if(device.revoked_at)action.textContent='Revoked';else button(action,'Revoke',async()=>{if(confirm('Revoke this device and its current tokens?')){await api('POST','/admin/devices/'+device.id+'/revoke');await accounts();}});rows.push(row);}
  return rows;});
}
function openReset(user){
  state.resetUser=user;clearPasswordForms();
  $('#reset-user').textContent='Set a new password for '+user.username+'. Their current sign-ins end. Give it to them over a private channel; they can change it afterwards.';
  $('#reset-dialog').showModal();
}
function closeReset(){state.resetUser=null;clearPasswordForms();if($('#reset-dialog').open)$('#reset-dialog').close();}
$('#reset-cancel').addEventListener('click',closeReset);
$('#reset-dialog').addEventListener('cancel',closeReset);
$('#reset-form').addEventListener('submit',event=>{
  event.preventDefault();const fields=event.currentTarget.elements,user=state.resetUser;
  safe(async()=>{
    if(!user)return;
    if(fields.new.value!==fields.repeat.value){$('#reset-status').textContent='The passwords differ.';return;}
    const body={new_password:fields.new.value,revoke_devices:fields.revoke.checked};
    await api('POST','/admin/users/'+user.id+'/password',body);
    closeReset();message('Password reset for '+user.username+'.');await accounts();
  });
});
async function accountPage(){
  const request=++state.accountRequest,me=await api('GET','/me');
  if(request!==state.accountRequest)return;
  $('#account-name').textContent=me.username+' · '+(me.role==='admin'?'Administrator':'User');
  $('#password-form').elements.username.value=me.username;
  $('#password-warning').hidden=location.protocol!=='http:'||['127.0.0.1','localhost','[::1]'].includes(location.hostname);
  $('#my-devices-body').replaceChildren();
  for(const device of me.devices){
    const row=document.createElement('tr');cell(row,device.id);cell(row,date(device.created_at));cell(row,date(device.last_access));cell(row,origin(device));
    const action=cell(row,'');
    if(device.revoked_at)action.textContent='Revoked';
    else button(action,'Revoke',async()=>{if(confirm('Revoke this device and its current tokens? It must register again.')){await api('POST','/me/devices/'+device.id+'/revoke');await accountPage();}});
    $('#my-devices-body').append(row);
  }
  if(!me.devices.length){const row=document.createElement('tr'),empty=cell(row,'No registered devices. Browser sign-in does not register one.','empty');empty.colSpan=5;$('#my-devices-body').append(row);}
}
$('#password-form').addEventListener('submit',event=>{
  event.preventDefault();const form=event.currentTarget,fields=form.elements,status=$('#password-status');
  safe(async()=>{
    status.textContent='';
    if(fields.new.value!==fields.repeat.value){status.textContent='The new passwords differ.';return;}
    if(fields.new.value===fields.current.value){status.textContent='Choose a password different from the current one.';return;}
    const username=fields.username.value;
    try{
      const result=await api('POST','/me/password',{current_password:fields.current.value,new_password:fields.new.value,revoke_devices:fields.revoke.checked});
      form.reset();fields.username.value=username;
      status.textContent='Password changed.'+(result.devices_revoked?' '+result.devices_revoked+' device(s) revoked.':'');
      await accountPage();
    }catch(error){
      fields.current.value='';status.textContent=error.message;
      if(error.status===401)throw error;
    }
  });
});
async function activity(){
  const request=++state.activityRequest,events=await api('GET','/admin/events?newest=100');
  if(request!==state.activityRequest)return;
  $('#activity-body').replaceChildren();
  for(const event of events){
    const row=document.createElement('tr');cell(row,date(event.timestamp));cell(row,event.event.replaceAll('_',' '));
    cell(row,event.actor?(state.names?.[event.actor]||'(deleted user)'):'local / system');
    let details={};try{details=JSON.parse(event.details);}catch{}
    if(event.job_id)details.job=event.job_id;
    if(state.names?.[details.user_id]){details.user=state.names[details.user_id];delete details.user_id;}
    cell(row,Object.entries(details).map(([key,value])=>key+': '+value).join(' · '));
    $('#activity-body').append(row);
  }
}
$('#activity').addEventListener('toggle',()=>{if($('#activity').open)safe(activity);});
$('#user-form').addEventListener('submit',event=>{event.preventDefault();const form=event.currentTarget;safe(async()=>{await api('POST','/admin/users',{username:form.elements.username.value,password:form.elements.password.value,role:form.elements.role.value});form.reset();await accounts();});});
$('#theme-toggle')?.addEventListener('click',()=>{const next=THEME_MODES[(THEME_MODES.indexOf(state.themeMode||'auto')+1)%THEME_MODES.length];setColorScheme(next);});
applyColorScheme(readThemePreference());
setSignedIn(false);$('#login-submit').disabled=false;
safe(restoreSession);setInterval(()=>{if(!document.hidden)safe(refresh);},5000);
document.addEventListener?.('visibilitychange',()=>{if(!document.hidden)safe(refresh);});
