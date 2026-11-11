/* Damen AMD Job Plan Agent — application behaviour.
   Loaded as a deferred module-style script from index.html; the inline
   onclick handlers in the markup call into these globals. */
const $ = s => document.querySelector(s);
/* Declared early: the cost estimator reads this long before the PDF
   viewer section runs. */
const _HAS_PDFJS = typeof pdfjsLib !== 'undefined';
let FILES = [], SID = null, PHASE = 1;   // 1 = Extract; the Enter shortcut keys off this
let EXTRACTED_JOBS = [], DOCS_META = [], FULL_DATA = null, ACTIVE = 0;
let EDITS = {};   // {cardIndex: {title, interval, labor, criteria, steps}}
let _lastExtractData = null;  // full extraction response for session restore

/* ── Dark mode ── */
(function(){
  const saved = localStorage.getItem('damen_theme');
  if(saved === 'dark') document.documentElement.setAttribute('data-theme','dark');
})();
function _updateDarkBtn(){
  const btn=$('#darkBtn'); if(!btn)return;
  const isDark=document.documentElement.getAttribute('data-theme')==='dark';
  btn.textContent=isDark?'☀️':'🌙';
  btn.title=isDark?'Switch to light mode':'Switch to dark mode';
}
document.addEventListener('DOMContentLoaded',_updateDarkBtn);
function toggleDark(){
  const isDark=document.documentElement.getAttribute('data-theme')==='dark';
  if(isDark){
    document.documentElement.removeAttribute('data-theme');
    localStorage.setItem('damen_theme','light');
  } else {
    document.documentElement.setAttribute('data-theme','dark');
    localStorage.setItem('damen_theme','dark');
  }
  _updateDarkBtn();
}

/* ── Session persistence (localStorage) ── */
const _LS_KEY = 'damen_amd_v1';

function saveSessionState(){
  if(!SID || !EXTRACTED_JOBS.length) return;
  const payload = {
    sid: SID,
    phase: PHASE,
    jobs: EXTRACTED_JOBS,
    edits: EDITS,
    docs: DOCS_META,
    manualJobs: MANUAL_JOBS,        // jobs the engineer typed in by hand
    combined: COMBINED,             // "Combine jobs" groups
    approved: APPROVED_INDICES,     // which extracted jobs were ticked
    extractData: _lastExtractData,
    saved_at: Date.now()
  };
  try{
    localStorage.setItem(_LS_KEY, JSON.stringify(payload));
    return;
  }catch(e){}
  // QuotaExceededError: retry without heavy per-job fields (field_excerpts, raw_excerpt)
  try{
    const slim = {...payload, jobs: (payload.jobs||[]).map(j=>{
      const {field_excerpts, raw_excerpt, ...rest} = j;
      return rest;
    })};
    localStorage.setItem(_LS_KEY, JSON.stringify(slim));
    return;
  }catch(e){}
  // Still failing: save only the minimal restore anchor (sid + edits)
  try{
    localStorage.setItem(_LS_KEY, JSON.stringify({
      sid: SID, phase: PHASE, edits: EDITS, jobs: [], docs: DOCS_META,
      saved_at: Date.now(), _jobs_dropped: true
    }));
  }catch(e){}
}

function clearSessionState(){
  try{ localStorage.removeItem(_LS_KEY); }catch(e){}
}

function tryRestoreSession(){
  let state;
  try{ state = JSON.parse(localStorage.getItem(_LS_KEY)||'null'); }catch(e){ return; }
  if(!state || !state.sid || !state.jobs || !state.jobs.length) return;
  // Discard if older than 12 hours
  if(Date.now() - (state.saved_at||0) > 43200000){ clearSessionState(); return; }
  const mins = Math.round((Date.now()-state.saved_at)/60000);
  const age  = mins < 60 ? `${mins}m ago` : `${Math.round(mins/60)}h ago`;
  const nJobs = state.jobs.length;
  const el = document.createElement('div');
  el.className = 'restore-banner';
  el.innerHTML = `<span>🔄 <b>Unsaved session</b> from ${age} — ${nJobs} job${nJobs!==1?'s':''} extracted
    ${state.extractData?.vessel ? `· <b>${esc(state.extractData.vessel)}</b>` : ''}</span>
    <div class="rb-acts">
      <button class="btn ok sm" onclick="restoreSession()">Restore session</button>
      <button class="btn ghost sm" onclick="dismissRestore()">Dismiss</button>
    </div>`;
  el.id='restoreBanner';
  const phasebar = document.getElementById('phasebar');
  phasebar.parentNode.insertBefore(el, phasebar.nextSibling);
  el._state = state;
}

function restoreSession(){
  const banner = document.getElementById('restoreBanner');
  if(!banner) return;
  const state = banner._state;
  banner.remove();
  SID = state.sid;
  EXTRACTED_JOBS = state.jobs;
  EDITS = state.edits || {};
  DOCS_META = state.docs || [];
  APPROVED_INDICES = state.approved || [];
  COMBINED = state.combined || [];
  _lastExtractData = state.extractData;
  renderCostPill(_lastExtractData?.telemetry, _lastExtractData?.mode);
  if(state.phase >= 3 && DOCS_META.length){
    setPhase(3);
    renderReviewDocs({docs: DOCS_META});
  } else if(state.extractData){
    setPhase(2);
    renderReviewJobs(state.extractData);
    // renderReviewJobs resets MANUAL_JOBS, so re-apply saved ones afterwards.
    if((state.manualJobs||[]).length){
      MANUAL_JOBS = state.manualJobs;
      filterJobs();
    }
  }
  toast('Session restored');
}

function dismissRestore(){
  document.getElementById('restoreBanner')?.remove();
  clearSessionState();
}

/* ── file handling ── */
const drop = $('#drop'), fileInput = $('#file');
drop.onclick = () => fileInput.click();
fileInput.onchange = e => addFiles(e.target.files);
['dragover','dragenter'].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.add('drag')}));
['dragleave','drop'].forEach(ev=>drop.addEventListener(ev,e=>{e.preventDefault();drop.classList.remove('drag')}));
drop.addEventListener('drop', e => addFiles(e.dataTransfer.files));

function addFiles(list){
  for(const f of list){ if(!FILES.some(x=>x.name===f.name && x.size===f.size)) FILES.push(f); }
  renderChips();
  renderEstimate();
}

/* ── Pre-run cost estimate (item 21) ──────────────────────────────────────
   Page counts are read from the PDF locally with pdf.js, so the estimate
   costs nothing and needs no upload. The server supplies pricing and the
   pass/chunk limits via /api/health so the two never drift apart. */
let _ESTIMATE_PARAMS = null;
const _PAGE_COUNT_CACHE = new Map();

async function _loadEstimateParams(){
  if(_ESTIMATE_PARAMS) return _ESTIMATE_PARAMS;
  try{
    const r = await fetch('/api/health');
    if(!r.ok) return null;
    _ESTIMATE_PARAMS = (await r.json()).runtime?.estimate || null;
  }catch(e){ _ESTIMATE_PARAMS = null; }
  return _ESTIMATE_PARAMS;
}

async function _pageCount(file){
  const key = file.name + ':' + file.size;
  if(_PAGE_COUNT_CACHE.has(key)) return _PAGE_COUNT_CACHE.get(key);
  let pages = null;
  if(/\.pdf$/i.test(file.name) && _HAS_PDFJS){
    try{
      const buf = await file.arrayBuffer();
      const doc = await pdfjsLib.getDocument({data: buf}).promise;
      pages = doc.numPages;
      doc.destroy?.();
    }catch(e){ pages = null; }
  }
  if(pages === null) pages = Math.max(1, Math.round(file.size / 50000));  // rough
  _PAGE_COUNT_CACHE.set(key, pages);
  return pages;
}

async function renderEstimate(){
  const box = $('#estimateBox');
  if(!box) return;
  if(!FILES.length || _dryRun){ box.style.display = 'none'; return; }

  const p = await _loadEstimateParams();
  if(!p){ box.style.display = 'none'; return; }

  let pages = 0, exact = true;
  for(const f of FILES){
    const n = await _pageCount(f);
    if(!/\.pdf$/i.test(f.name) || !_HAS_PDFJS) exact = false;
    pages += n;
  }

  const chars       = pages * p.chars_per_page;
  const passesNeeded= Math.max(1, Math.ceil(chars / p.chars_per_pass));
  const passes      = Math.min(passesNeeded, p.max_extraction_chunks);
  const triage      = chars > p.chars_per_pass
                      ? Math.min(p.max_triage_chunks, Math.ceil(pages / 150)) : 0;
  const inTok  = passes * (p.system_prompt_tokens + p.chars_per_pass / p.chars_per_token)
               + triage * 5000;
  const outTok = (passes + triage) * p.max_completion_tokens / 2;
  const usd    = inTok/1000*p.price_input_per_1k + outTok/1000*p.price_output_per_1k;

  const capped = passesNeeded > p.max_extraction_chunks;
  box.style.display = 'block';
  box.innerHTML =
    `<b>${pages.toLocaleString()}</b> page${pages!==1?'s':''}${exact?'':' (estimated)'} · ` +
    `<b>${passes}</b> AI pass${passes!==1?'es':''}${triage?` + ${triage} scan${triage!==1?'s':''}`:''}<br>` +
    `Estimated cost <b>≈ €${(usd*_USD_TO_EUR).toFixed(2)}</b>` +
    (capped ? `<br><span style="color:var(--gold)">⚠ Needs ${passesNeeded} passes; ` +
              `capped at ${p.max_extraction_chunks}, so later pages are skipped.</span>` : '');
}
function renderChips(){
  const c=$('#chips'); c.innerHTML='';
  FILES.forEach((f,i)=>{
    const d=document.createElement('div'); d.className='chip';
    d.innerHTML=`<span class="fic">📄</span><span class="nm">${esc(f.name)}</span>
      <span class="x" title="Remove">×</span>`;
    d.querySelector('.x').onclick=()=>{FILES.splice(i,1);renderChips();renderEstimate();};
    c.appendChild(d);
  });
}

/* Live AI is the default; Demo must be chosen deliberately. */
let _dryRun = false;
function setMode(mode){
  _dryRun = mode === 'demo';
  const wrap = $('#demoToggleWrap'), box = $('#demoToggle');
  if(box) box.checked = _dryRun;
  if(wrap) wrap.classList.toggle('on', _dryRun);
  const live = $('#liveFields');
  if(live) live.style.display = _dryRun ? 'none' : 'block';
  renderEstimate();
}

const _USD_TO_EUR = 0.92;   // approximate fixed rate; adjust if needed

/**
 * Update the top-bar cost pill.
 * @param {object|null} telemetry  - server telemetry snapshot (null = demo/dry run)
 * @param {string}      mode       - 'live' | 'dry' | ''
 */
function renderCostPill(telemetry, mode){
  const pill  = document.getElementById('costPill');
  const valEl = document.getElementById('costVal');
  const tokEl = document.getElementById('costTokens');
  const sepEl = document.getElementById('costSep');
  if(!pill || !valEl) return;

  pill.style.background  = 'rgba(255,255,255,.14)';
  pill.style.color       = '#ecfff7';
  pill.style.borderColor = 'rgba(255,255,255,.28)';
  pill.style.display     = 'inline-flex';

  // Demo / dry-run — no real API cost
  if(!telemetry || mode === 'dry'){
    if(tokEl) tokEl.textContent = 'Demo';
    if(sepEl) sepEl.textContent = '';
    valEl.textContent = '';
    pill.title = 'Dry-run mode — no Azure OpenAI call was made';
    return;
  }

  const apiCalls = Number(telemetry.api_calls ?? 0);
  const tokens   = Number(telemetry.total_tokens ?? 0);
  const cost     = Number(telemetry.estimated_cost_usd ?? 0);
  const eur      = (Number.isFinite(cost) ? cost : 0) * _USD_TO_EUR;

  // Cache hit — result reused, no new tokens consumed
  if(apiCalls === 0 && tokens === 0){
    if(tokEl) tokEl.textContent = '\u2714 Cached';
    if(sepEl) sepEl.textContent = ' \u00b7 ';
    valEl.textContent = '\u20ac0.0000';
    pill.title = 'Result served from local cache — no API call was made (cost: \u20ac0)';
    return;
  }

  // Live API call
  if(tokEl) tokEl.textContent = tokens.toLocaleString() + '\u202ftokens';
  if(sepEl) sepEl.textContent = ' \u00b7 ';
  valEl.textContent = '\u20ac' + eur.toFixed(4);
  pill.title = `${tokens.toLocaleString()} tokens consumed · $${cost.toFixed(4)} USD ≈ €${eur.toFixed(4)}`;
}

/* ── Interval helpers ── */
function parseInterval(str){
  if(!str) return {value:'1',unit:'Day(s)'};
  const s=str.trim();
  if(/as.required|on.condition/i.test(s)) return {value:'',unit:'As Required'};
  const rh=s.match(/(\d+)\s*(running\s*hours?|rh\b)/i);
  if(rh) return {value:rh[1],unit:'Running Hours'};
  const m=s.match(/(\d+)\s*(day|week|month|year)/i);
  if(m){const u=m[2][0].toUpperCase()+m[2].slice(1).toLowerCase()+'(s)';return {value:m[1],unit:u};}
  if(/annual/i.test(s)) return {value:'1',unit:'Year(s)'};
  if(/monthly/i.test(s)) return {value:'1',unit:'Month(s)'};
  if(/quarterly/i.test(s)) return {value:'3',unit:'Month(s)'};
  if(/weekly/i.test(s)) return {value:'1',unit:'Week(s)'};
  if(/fortnightly/i.test(s)) return {value:'2',unit:'Week(s)'};
  if(/biannual|semi.annual/i.test(s)) return {value:'6',unit:'Month(s)'};
  if(/daily/i.test(s)) return {value:'1',unit:'Day(s)'};
  return {value:'1',unit:'Day(s)'};
}
function formatInterval(value,unit){
  if(unit==='As Required'||!value) return 'As Required';
  if(unit==='Running Hours') return `Every ${value} running hours`;
  return `${value} ${unit}`;
}

/* ── Image helpers ── */
function attachImage(i,input){
  const file=input.files[0]; if(!file) return;
  const reader=new FileReader();
  reader.onload=e=>{
    const b64=e.target.result.split(',')[1];
    const ext=file.type.split('/')[1]||'jpeg';
    if(!EDITS[i]) EDITS[i]={};
    if(!EDITS[i].user_images) EDITS[i].user_images=[];
    EDITS[i].user_images.push({b64,ext});
    renderImageThumbs(i);
    const pill=$('#jpill_imgs'+i);
    const n=EDITS[i].user_images.length;
    if(pill){pill.style.display='';pill.textContent=`🖼 ${n} image${n!==1?'s':''}`;}
    saveSessionState(); input.value='';
  };
  reader.readAsDataURL(file);
}
function renderImageThumbs(i){
  const imgs=EDITS[i]?.user_images||[];
  const c=$('#imgThumbs'+i); if(!c) return;
  c.innerHTML=imgs.map((img,idx)=>`
    <div class="img-thumb-wrap">
      <img class="img-thumb" src="data:image/${img.ext};base64,${img.b64}" title="Image ${idx+1}">
      <button class="img-remove" onclick="event.stopPropagation();removeImage(${i},${idx})">✕</button>
    </div>`).join('');
}
function removeImage(i,idx){
  if(!EDITS[i]?.user_images) return;
  EDITS[i].user_images.splice(idx,1);
  renderImageThumbs(i);
  const pill=$('#jpill_imgs'+i);
  const n=(EDITS[i].user_images||[]).length;
  if(pill){if(n===0) pill.style.display='none'; else pill.textContent=`🖼 ${n} image${n!==1?'s':''}`;}
  saveSessionState();
}

/* ── Add-job form image staging ── */
let _ajImages=[];
function ajAttachImage(input){
  const file=input.files[0]; if(!file) return;
  const reader=new FileReader();
  reader.onload=e=>{
    _ajImages.push({b64:e.target.result.split(',')[1],ext:file.type.split('/')[1]||'jpeg'});
    _renderAjThumbs(); input.value='';
  };
  reader.readAsDataURL(file);
}
function _renderAjThumbs(){
  const c=$('#ajImgThumbs'); if(!c) return;
  c.innerHTML=_ajImages.map((img,idx)=>`
    <div class="img-thumb-wrap">
      <img class="img-thumb" src="data:image/${img.ext};base64,${img.b64}" title="Image ${idx+1}">
      <button class="img-remove" onclick="event.stopPropagation();_ajImages.splice(${idx},1);_renderAjThumbs()">✕</button>
    </div>`).join('');
}

/* ── toast ── */
let tT;
function toast(msg, type=''){
  const t=$('#toast');
  t.textContent=msg;
  t.className='toast'+(type?' t-'+type:'');
  void t.offsetWidth;
  t.classList.add('show');
  clearTimeout(tT); tT=setTimeout(()=>t.classList.remove('show'),3000);
}

/* ── phase bar ── */
function setPhase(n){
  PHASE = n;
  [1,2,3,4].forEach(i=>{
    const el=$('#ph'+i);
    const wasDone=el.classList.contains('done');
    el.classList.remove('active','done');
    if(i < n){ el.classList.add('done'); if(!wasDone) el.querySelector('.step-dot')?.classList.remove('_'); }
    if(i === n) el.classList.add('active');
  });
  setTimeout(()=>$('#stage')?.scrollIntoView({behavior:'smooth',block:'nearest'}),80);
}

function goToPhase(n){
  if(n===2){
    if(!_lastExtractData){ toast('Run extraction first to open Review Jobs'); return; }
    setPhase(2);
    renderReviewJobs(_lastExtractData);
    return;
  }
  if(n===3){
    if(!DOCS_META.length){ toast('Generate Word docs first to open Review Docs'); return; }
    setPhase(3);
    renderReviewDocs({docs:DOCS_META});
    return;
  }
  if(n===4){
    if(!FULL_DATA){ toast('Export first to open final results'); return; }
    setPhase(4);
    renderResults();
    return;
  }
  setPhase(1);
}

/* ── loading ── */
const MSGS_DOCS = ['Generating Word documents…','Applying Damen template…','Saving .docx files…'];
const MSGS_HTML = ['Generating Maximo HTML…','Building index…','Creating ZIP bundle…'];

let _loadRaf=null;

function startProgressBar(durationMs){
  if(_loadRaf) cancelAnimationFrame(_loadRaf);
  const bar=$('#loadbar'); if(!bar) return;
  const t0=performance.now();
  const ceiling=91;
  (function tick(now){
    const pct=ceiling*(1-Math.exp(-(now-t0)/(durationMs*0.55)));
    bar.style.width=pct+'%';
    if(pct<ceiling-0.3) _loadRaf=requestAnimationFrame(tick);
  })(performance.now());
}

async function completeLoading(){
  if(_loadRaf){ cancelAnimationFrame(_loadRaf); _loadRaf=null; }
  const bar=$('#loadbar');
  if(bar){ bar.style.transition='width .3s ease'; bar.style.width='100%'; }
  await new Promise(r=>setTimeout(r,320));
}

function showLoading(msgs, durationMs=9000){
  let i=0;
  $('#stage').innerHTML=`<div class="loading">
    <div class="loader"></div>
    <div class="msg" id="lmsg">${msgs[0]}</div>
    <div class="sub">Please wait…</div>
    <div class="load-bar-wrap"><div class="load-bar" id="loadbar"></div></div>
  </div>`;
  startProgressBar(durationMs);
  const id=setInterval(()=>{
    const el=$('#lmsg'); if(!el){clearInterval(id);return;}
    i=(i+1)%msgs.length; el.textContent=msgs[i];
  },1200);
}

function showExtractLoading(){
  $('#stage').innerHTML=`<div class="loading">
    <div class="loader"></div>
    <div class="msg" id="lmsg">Starting extraction…</div>
    <div class="sub" id="lsub" style="min-height:18px">Reading manual — this may take 1–3 minutes</div>
    <div class="load-bar-wrap"><div class="load-bar" id="loadbar"></div></div>
    <div id="lpages" style="margin-top:10px;font-size:11px;font-weight:600;color:var(--muted-2);
      display:flex;align-items:center;gap:6px;opacity:0;transition:opacity .4s">
      <span style="background:var(--border);border-radius:999px;padding:2px 9px;letter-spacing:.3px">
        📄 <span id="lpagesN">0</span> pages read
      </span>
    </div>
    <button class="btn ghost sm" id="cancelBtn" style="width:auto;margin-top:14px"
      onclick="cancelExtraction()">✕ Stop extraction</button>
  </div>`;
  startProgressBar(90000);
}

/* Closing the tab does NOT stop a run — the work happens in a server-side
   background thread. This asks the server to stop it. */
async function cancelExtraction(){
  if(!SID) return;
  const btn=$('#cancelBtn');
  if(btn){ btn.disabled=true; btn.textContent='Stopping…'; }
  try{
    await fetch(`/api/cancel/${SID}`, {method:'POST'});
    toast('Stopping extraction — this can take a few seconds','warn');
  }catch(e){
    toast('Could not reach the server to cancel','err');
    if(btn){ btn.disabled=false; btn.textContent='✕ Stop extraction'; }
  }
}

async function pollExtractStatus(sid){
  const t0 = Date.now();
  let lastMsg = '', lastChange = Date.now(), consecutiveFailures = 0;
  while(true){
    await new Promise(r=>setTimeout(r,1500));

    let res;
    try{
      res = await fetch(`/api/status/${sid}`);
    }catch(netErr){
      // A transient network blip (or an app-service instance recycling) should
      // not abandon a run that may still be progressing — retry a few times.
      if(++consecutiveFailures < 5) continue;
      throw new Error('Lost connection to the server while extracting. '
        + 'The run may still be going — check the server log.');
    }
    if(!res.ok){
      if(res.status===404){
        throw new Error('The server restarted and lost this extraction. '
          + 'On Azure App Service this usually means the worker ran out of memory '
          + '— try a larger plan or set AMD_ENABLE_DOCLING=false.');
      }
      if(++consecutiveFailures < 5) continue;
      throw new Error(`Could not get extraction status (HTTP ${res.status})`);
    }
    consecutiveFailures = 0;

    const s = await res.json();
    if(s.msg && s.msg !== lastMsg){ lastMsg = s.msg; lastChange = Date.now(); }

    const el=$('#lmsg'); if(el) el.textContent = s.msg || 'Processing…';

    // Always show total elapsed time so a slow run is visibly slow, never
    // mistaken for a frozen one.
    const totalSecs = Math.round((Date.now()-t0)/1000);
    const stalledFor = Math.round((Date.now()-lastChange)/1000);
    const sub=$('#lsub');
    if(sub){
      let txt = s.pages_read
        ? `${s.pages_read} page${s.pages_read!==1?'s':''} read · ${_mmss(totalSecs)} elapsed`
        : `${_mmss(totalSecs)} elapsed`;
      if(stalledFor > 120) txt += ' · no update for ' + _mmss(stalledFor);
      sub.textContent = txt;
      sub.style.color = stalledFor > 300 ? 'var(--warn)' : '';
    }
    if(s.pages_read){
      const chip=$('#lpages');
      if(chip){ chip.style.opacity='1'; $('#lpagesN').textContent=s.pages_read; }
    }

    if(s.status==='done') return s.result;
    if(s.status==='error'){
      const err = new Error(s.msg || 'Extraction failed');
      err.cancelled = !!s.cancelled;
      throw err;
    }
  }
}

function _mmss(secs){
  const m=Math.floor(secs/60), s=secs%60;
  return m ? `${m}m ${String(s).padStart(2,'0')}s` : `${s}s`;
}

function showError(msg){
  $('#stage').innerHTML=`<div class="empty">
    <div class="hero" style="background:#fdecea;color:#c0392b">⚠</div>
    <h2>Something went wrong</h2><p>${esc(msg)}</p>
  </div>`;
}

/* ══════════════════════════════════════════════════════════
   STEP 1: Extract jobs
══════════════════════════════════════════════════════════ */
$('#go').onclick = doExtract;

async function doExtract(){
  if(FILES.length===0){
    toast('Add a manual first');
    drop.classList.add('drag'); setTimeout(()=>drop.classList.remove('drag'),600);
    return;
  }
  const btn=$('#go'); btn.disabled=true; btn.innerHTML='<span class="spin"></span> Extracting…';
  setPhase(1); showExtractLoading();

  const fd=new FormData();
  FILES.forEach(f=>fd.append('files',f));
  fd.append('vessel',$('#vessel').value);
  fd.append('preparer',$('#preparer').value);
  fd.append('dry_run',_dryRun?'true':'false');
  fd.append('max_cost','0');  // no budget limit — UI guardrail removed

  try{
    const r=await fetch('/api/extract',{method:'POST',body:fd});
    if(!r.ok){const e=await r.json().catch(()=>({detail:'Request failed'}));throw new Error(e.detail||'Request failed');}
    const {session}=await r.json();
    SID=session;
    const data=await pollExtractStatus(session);
    EXTRACTED_JOBS=data.jobs; EDITS={}; COMBINED=[]; _lastExtractData=data;
    renderCostPill(data.telemetry, data.mode);
    await completeLoading();
    setPhase(2); renderReviewJobs(data);
    saveSessionState();
  }catch(err){
    // A user-requested stop is not a failure — return to the upload screen.
    if(err.cancelled){
      $('#stage').innerHTML=`<div class="empty">
        <div class="hero">✋</div>
        <h2 style="margin:10px 0 6px">Extraction stopped</h2>
        <p style="color:var(--muted);font-size:13px">
          No documents were generated. Adjust your selection and run it again.</p>
      </div>`;
      toast('Extraction stopped');
    } else {
      showError(err.message);
    }
    setPhase(1);
  }
  finally{ btn.disabled=false; btn.innerHTML='▶ Extract Jobs from Manual'; }
}

/* ══════════════════════════════════════════════════════════
   STEP 2: Review & approve extracted jobs
══════════════════════════════════════════════════════════ */
let _jobFilter='all', _jobSort='default', _jobGroup=false, _jobSearch='';
let MANUAL_JOBS=[], APPROVED_INDICES=[];
/* "Combine jobs": groups of extracted jobs the engineer merged into one job
   plan — [{indices, title, procedure_title, interval, steps, preview}].
   `steps` is only set when the engineer edited the merged steps; `preview` is
   the server's merged job (from /api/combine-preview) used to draw the card. */
let COMBINED=[];
let _combineOpen=false;               // the Combine jobs dropdown panel is open
const _combineSel=new Set();          // extracted-job indices ticked in the panel
let _combineDraft=null;               // {indices, gi, preview, intervals} being finalised
let _combineFilter='';                // the panel's own job filter

function detectDuplicates(jobs){
  const seen={}, dups=new Set();
  jobs.forEach((j,i)=>{
    const key=(j.tag+'|'+j.interval).toLowerCase().trim();
    if(seen[key]!==undefined){ dups.add(i); dups.add(seen[key]); }
    else seen[key]=i;
  });
  return dups;
}

function renderReviewJobs(data){
  const jobs=data.jobs;
  _jobFilter='all'; _jobSort='default'; _jobGroup=false; _jobSearch='';
  MANUAL_JOBS=[];
  // COMBINED itself survives re-renders; only the panel's working state resets.
  _combineOpen=false; _combineSel.clear(); _combineDraft=null; _combineFilter='';

  const mode=data.mode==='live'
    ? '<span class="modepill live"><span class="live-dot"></span>Live AI</span>'
    : '<span class="modepill dry">● Dry-run</span>';

  // Demo data is fabricated sample content, not extracted from the upload.
  // It must never be mistaken for a real extraction on its way to Maximo.
  const demoBanner = data.mode==='live' ? '' : `
    <div class="warn-banner" style="border-color:#e0a800;background:#fff8e6">
      <span class="wi">🧪</span>
      <div><b>Demo mode — these jobs are sample data, not extracted from your manual.</b><br>
      <span style="font-size:11.5px">Switch to <b>Live AI</b> in the sidebar to extract from the
      uploaded document. Do not use these job plans in Maximo.</span></div>
    </div>`;

  // Scanned-PDF OCR warning — enhanced with tool links
  const warnings=(data.warnings||[]).map(w=>{
    const isScanned=/scanned/i.test(w);
    if(isScanned) return `
      <div class="warn-banner">
        <span class="wi">⚠️</span>
        <div>
          <b>${esc(w)}</b><br>
          <span style="font-size:11.5px">Convert to text-based PDF first, then re-upload:</span>
          <div class="ocr-links" style="margin-top:6px">
            <a href="https://www.ilovepdf.com/ocr-pdf" target="_blank" rel="noopener">ilovePDF OCR</a>
            <a href="https://tools.pdf24.org/en/ocr-pdf" target="_blank" rel="noopener">PDF24 OCR</a>
            <a href="https://smallpdf.com/pdf-to-word" target="_blank" rel="noopener">Smallpdf</a>
          </div>
        </div>
      </div>`;
    return `<div class="warn-banner"><span class="wi">⚠️</span><span>${esc(w)}</span></div>`;
  }).join('');

  const hasVerify=jobs.some(j=>(j.low_confidence||[]).length>0);
  const verifyNote=hasVerify
    ? `<p>Fields marked <span class="pill verify">verify</span> were inferred by the AI — check before generating.</p>`
    : '';

  const verifyCount=jobs.filter(j=>(j.low_confidence||[]).length>0).length;
  const partsCount =jobs.filter(j=>j.has_spare_parts).length;
  const warnCount  =jobs.filter(j=>j.has_warning||j.has_cautions).length;

  const nc=data.not_covered||[];
  const ncHtml=nc.length===0?'': `
    <div class="not-covered">
      <div class="nc-hd">⚪ Components not found in manuals<span class="nc-count">${nc.length}</span></div>
      <div class="nc-list">
        ${nc.map(c=>`<div class="nc-row">
          <span class="nc-tag">${esc(c.tag)}</span>
          <span class="nc-name">${esc(c.name)}</span>
          <span class="nc-sup">${esc(c.supplier||'')}</span>
        </div>`).join('')}
      </div>
    </div>`;

  $('#stage').innerHTML=`
    <div class="approval">
      <div class="apr-hd">
        ${demoBanner}
        ${warnings}
        <h2>${jobs.length} job${jobs.length!==1?'s':''} identified ${mode}</h2>
        <p>Review each job. Use <b>▾ Details</b> to see spare parts and cautions, <b>✏ Edit</b> to change values before generating.</p>
        ${verifyNote}
      </div>

      <div class="job-toolbar">
        <div class="jtb-filters">
          <button class="jtb-btn active" id="jtbAll"  onclick="filterJobs('all')">All<span class="jtb-badge">${jobs.length}</span></button>
          ${verifyCount?`<button class="jtb-btn" id="jtbVerify" onclick="filterJobs('verify')">✎ Verify<span class="jtb-badge">${verifyCount}</span></button>`:''}
          ${warnCount  ?`<button class="jtb-btn" id="jtbWarn"   onclick="filterJobs('warn')">⚠ Warnings<span class="jtb-badge">${warnCount}</span></button>`:''}
          ${partsCount ?`<button class="jtb-btn" id="jtbParts"  onclick="filterJobs('parts')">🔩 Parts<span class="jtb-badge">${partsCount}</span></button>`:''}
        </div>
        <div class="jtb-right">
          <input class="jtb-search" id="jtbSearch" placeholder="Search jobs, steps, parts…" oninput="filterJobs()">
          <select class="jtb-select" id="jtbSort" onchange="filterJobs()">
            <option value="default">Default order</option>
            <option value="tag">Sort by tag</option>
            <option value="interval">Sort by interval</option>
            <option value="steps">Sort by steps ↓</option>
            <option value="confidence">Sort by confidence ↑ (worst first)</option>
          </select>
          <label class="jtb-grp-label">
            <input type="checkbox" id="jtbGroup" onchange="_jobGroup=this.checked;filterJobs()"> Group by component
          </label>
        </div>
      </div>
      <div class="combine-panel" id="combinePanel">
        <button class="combine-toggle" onclick="toggleCombinePanel()">
          🔗 <b>Combine jobs</b>
          <span class="cmb-sub">— merge the jobs you choose into one job plan</span>
          <span class="cmb-count" id="cmbCount"></span>
          <span class="cmb-chev">▾</span>
        </button>
        <div class="cmb-body" id="cmbBody" style="display:none"></div>
      </div>

      <div style="padding:8px 16px 4px">
        <div id="jobCards"></div>
      </div>

      <div style="padding:0 16px 4px">
        <button class="btn-add-job" onclick="toggleAddJobForm()">＋ Add job manually</button>
      </div>
      <div id="addJobForm" style="display:none">
        <div class="addjob-wrap" style="margin:0 16px 8px">
          <h4 id="ajFormTitle">Add job manually</h4>
          <div class="addjob-grid">
            <div class="addjob-field"><label>Component tag</label><input id="aj_tag" placeholder="e.g. ME-01"></div>
            <div class="addjob-field"><label>Component name</label><input id="aj_comp" placeholder="Main Engine"></div>
            <div class="addjob-field full"><label>Job title</label><input id="aj_title" placeholder="Replace Oil Filter Element"></div>
            <div class="addjob-field"><label>Interval value</label>
              <input type="number" id="aj_intv" min="1" max="9999" value="1">
            </div>
            <div class="addjob-field"><label>Interval unit</label>
              <select id="aj_intu">
                <option>Day(s)</option><option>Week(s)</option><option>Month(s)</option>
                <option>Year(s)</option><option>Running Hours</option><option>As Required</option>
              </select>
            </div>
            <div class="addjob-field"><label>Labor</label>
              <select id="aj_lab">
                <option>OLM - CHIEF</option><option>OLM - DECK</option>
                <option>ILM - SHORE</option><option>DLM - EXTERNAL</option>
              </select>
            </div>
            <div class="addjob-field"><label>Criteria</label>
              <select id="aj_cri"><option>Sailing</option><option>In port</option><option>Docking</option><option>Stored</option></select>
            </div>
            <div class="addjob-field"><label>Work type</label>
              <select id="aj_wt"><option>PM</option><option>IN</option><option>CERT</option></select>
            </div>
            <div class="addjob-field full"><label>Procedure steps (one per line)</label>
              <textarea id="aj_steps" rows="5" placeholder="Step 1&#10;Step 2&#10;Step 3"></textarea>
            </div>
            <div class="addjob-field full"><label>Images (optional — screenshots or diagrams)</label>
              <div class="img-upload-area">
                <label class="img-upload-btn">📎 Attach image<input type="file" accept="image/*" style="display:none" onchange="ajAttachImage(this)"></label>
                <div class="img-thumbs" id="ajImgThumbs"></div>
              </div>
            </div>
          </div>
          <div class="addjob-acts">
            <button class="btn ok sm" id="ajSubmitBtn" onclick="submitManualJob()">＋ Add job to list</button>
            <button class="btn ghost sm" onclick="_resetAddJobForm();toggleAddJobForm()">Cancel</button>
          </div>
        </div>
      </div>

      <div style="padding:0 16px 8px" id="ncSection">${ncHtml}</div>

      <div class="apr-foot" style="flex-direction:column;gap:10px;padding-bottom:16px">
        <div class="sel-progress"><div class="sel-progress-bar" id="selProgressBar" style="width:100%"></div></div>
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
          <div style="display:flex;align-items:center;gap:8px">
            <span class="sel-count-badge" id="selCount">${jobs.length}</span>
            <span style="font-size:12px;color:var(--muted)">of ${jobs.length} job${jobs.length!==1?'s':''} selected</span>
          </div>
          <div style="display:flex;gap:7px;margin-left:auto;align-items:center;flex-wrap:wrap">
            <button class="btn ghost sm" onclick="toggleAll(true)">Select all</button>
            <button class="btn ghost sm" onclick="toggleAll(false)">None</button>
            <button class="btn ok sm" id="genDocsBtn" onclick="doGenerateDocs()">${DOCS_META.length?'Regenerate':'Generate'} ${jobs.length} Document${jobs.length!==1?'s':''} →</button>
          </div>
        </div>
      </div>
    </div>`;

  filterJobs('all');
  renderCombinePanel();
}

function filterJobs(filter){
  if(filter && filter!==undefined && typeof filter==='string') _jobFilter=filter;
  _jobSearch=$('#jtbSearch')?.value.toLowerCase().trim()||'';
  _jobSort=$('#jtbSort')?.value||'default';
  _jobGroup=$('#jtbGroup')?.checked||false;

  // Update filter button states
  ['All','Verify','Warn','Parts'].forEach(f=>{
    const btn=$('#jtb'+f); if(btn) btn.classList.toggle('active', _jobFilter===(f.toLowerCase()==='all'?'all':f.toLowerCase()==='verify'?'verify':f.toLowerCase()==='warn'?'warn':'parts'));
  });

  const dupes=detectDuplicates(EXTRACTED_JOBS);
  // Jobs merged into a combined job are shown only as part of it.
  const inCombo=new Set(COMBINED.flatMap(g=>g.indices));
  let visible=[...EXTRACTED_JOBS.entries()].map(([i,j])=>({...j,_origIdx:i}))
    .filter(j=>!inCombo.has(j._origIdx));

  // Filter
  if(_jobFilter==='verify') visible=visible.filter(j=>(j.low_confidence||[]).length>0);
  else if(_jobFilter==='warn') visible=visible.filter(j=>j.has_warning||j.has_cautions);
  else if(_jobFilter==='parts') visible=visible.filter(j=>j.has_spare_parts);
  if(_jobSearch) visible=visible.filter(j=>{
    // Include the step text and the other free-text fields: "find the job that
    // mentions the drain valve" is the natural way to search a job list.
    const hay = [
      j.title, j.component, j.tag, j.interval, j.source_manual,
      (j.tasks||[]).join(' '),
      j.safety_notes, j.cautions, j.notes, j.tools_required,
      (j.spare_parts||[]).map(p=>p.description).join(' ')
    ].join(' ').toLowerCase();
    return hay.includes(_jobSearch);
  });

  // Sort
  if(_jobSort==='tag')      visible.sort((a,b)=>(a.tag||'').localeCompare(b.tag||''));
  else if(_jobSort==='interval') visible.sort((a,b)=>(a.interval||'').localeCompare(b.interval||''));
  else if(_jobSort==='steps')    visible.sort((a,b)=>b.n_steps-a.n_steps);
  // Worst first: the point of a confidence score is to triage the review queue.
  else if(_jobSort==='confidence')
    visible.sort((a,b)=>(Number(a.confidence)||0)-(Number(b.confidence)||0));

  // Combined jobs join the list as pseudo-rows. They have no verify/warning/
  // parts flags of their own, so the quick filters other than "All" skip them.
  if(_jobFilter==='all'){
    COMBINED.forEach((g,gi)=>{
      const p=g.preview||{};
      const hay=[g.title, p.tag, p.component, p.interval, g.steps||(p.tasks||[]).join(' '),
                 (p.combined_from||[]).join(' ')].join(' ').toLowerCase();
      if(_jobSearch && !hay.includes(_jobSearch)) return;
      visible.push({_combo:gi, _origIdx:Math.min(...g.indices),
                    tag:p.tag, component:p.component, interval:p.interval,
                    n_steps:(p.tasks||[]).length, confidence:p.confidence});
    });
  }
  // Default order is review-list order: a combined job sits where its first job was.
  if(_jobSort==='default') visible.sort((a,b)=>a._origIdx-b._origIdx);
  const card=j=>j._combo!==undefined ? combinedJobCard(j._combo) : jobApprovalCard(j,j._origIdx,dupes);

  const container=$('#jobCards');
  if(!container) return;

  if(_jobGroup){
    // Group by component_tag
    const groups={};
    visible.forEach(j=>{ const k=j.tag||'UNKNOWN'; (groups[k]=groups[k]||{name:j.component,jobs:[]}).jobs.push(j); });
    container.innerHTML=Object.entries(groups).map(([tag,g])=>`
      <div class="comp-group" id="cg_${tag.replace(/[^a-z0-9]/gi,'_')}">
        <div class="comp-group-hd" onclick="toggleGroup('${tag.replace(/[^a-z0-9]/gi,'_')}')">
          <span class="cg-tag">${esc(tag)}</span>
          <span class="cg-name">${esc(g.name)}</span>
          <span class="cg-count">${g.jobs.length} job${g.jobs.length!==1?'s':''}</span>
          <span class="cg-chev">▾</span>
        </div>
        <div class="comp-group-cards">
          ${g.jobs.map(card).join('')}
        </div>
      </div>`).join('');
  } else {
    if(visible.length===0 && MANUAL_JOBS.length===0){
      container.innerHTML=`<div class="empty-state">
        <div class="es-icon">🔍</div>
        <p>No jobs match the current filter</p>
        <button class="btn ghost sm" style="width:auto" onclick="filterJobs('all')">Clear filter</button>
      </div>`;
    } else {
      container.innerHTML=visible.map(card).join('');
    }
  }

  // Append manual jobs
  MANUAL_JOBS.forEach((mj,mi)=>container.insertAdjacentHTML('beforeend',manualJobCard(mj,mi)));

  // Stagger card entrance
  container.querySelectorAll('.jcard-wrap').forEach((el,i)=>{
    el.style.animationDelay = Math.min(i*30, 200)+'ms';
  });

  wireCardHandlers();
  updateSelCount();
}

function toggleGroup(id){
  const g=document.getElementById('cg_'+id);
  if(g) g.classList.toggle('collapsed');
}

function toggleAddJobForm(){
  const f=$('#addJobForm');
  const opening = f.style.display==='none';
  f.style.display = opening ? 'block' : 'none';
  if(!opening && _editingManualJob !== null) _resetAddJobForm();
}

function submitManualJob(){
  const title=$('#aj_title').value.trim();
  const steps=$('#aj_steps').value.trim();
  if(!title){ toast('Job title is required'); return; }
  if(!steps){ toast('Add at least one procedure step'); return; }
  const mj={
    tag:$('#aj_tag').value.trim()||'MANUAL',
    component:$('#aj_comp').value.trim()||'Manual Entry',
    title, interval:formatInterval($('#aj_intv').value,$('#aj_intu').value),
    labor:$('#aj_lab').value, criteria:$('#aj_cri').value,
    work_type:$('#aj_wt').value, steps,
    user_images:[..._ajImages], _manual:true
  };
  // Editing reuses this same form, so an in-progress edit replaces its entry
  // instead of appending a second copy.
  if(_editingManualJob !== null && MANUAL_JOBS[_editingManualJob]){
    MANUAL_JOBS[_editingManualJob] = mj;
  } else {
    MANUAL_JOBS.push(mj);
  }
  const wasEditing = _editingManualJob !== null;
  _resetAddJobForm();
  toggleAddJobForm();
  saveSessionState();
  filterJobs();
  toast(wasEditing ? `Manual job "${title}" updated` : `Manual job "${title}" added`);
}

/* Which manual job the form is currently editing (null = adding a new one). */
let _editingManualJob = null;

function _resetAddJobForm(){
  ['aj_tag','aj_comp','aj_title','aj_steps'].forEach(id=>{ const el=$('#'+id); if(el) el.value=''; });
  const v=$('#aj_intv'); if(v) v.value='1';
  const u=$('#aj_intu'); if(u) u.value='Day(s)';
  _ajImages=[]; _renderAjThumbs();
  _editingManualJob = null;
  const btn=$('#ajSubmitBtn'); if(btn) btn.textContent='＋ Add job to list';
  const hd=$('#ajFormTitle'); if(hd) hd.textContent='Add job manually';
}

/* Item 11: load an existing manual job back into the form for correction —
   previously the only option was to delete it and retype everything. */
function editMJCard(mi){
  const mj = MANUAL_JOBS[mi];
  if(!mj) return;
  _editingManualJob = mi;
  const set=(id,val)=>{ const el=$('#'+id); if(el) el.value=val; };
  set('aj_tag', mj.tag||''); set('aj_comp', mj.component||'');
  set('aj_title', mj.title||''); set('aj_steps', mj.steps||'');
  const parsed = parseInterval(mj.interval||'');
  set('aj_intv', parsed.value||'1'); set('aj_intu', parsed.unit||'Day(s)');
  set('aj_lab', mj.labor||''); set('aj_cri', mj.criteria||'');
  set('aj_wt', mj.work_type||'PM');
  _ajImages = [...(mj.user_images||[])]; _renderAjThumbs();
  const btn=$('#ajSubmitBtn'); if(btn) btn.textContent='✓ Save changes';
  const hd=$('#ajFormTitle'); if(hd) hd.textContent=`Edit job "${mj.title||''}"`;
  const form=$('#addJobForm'); if(form) form.style.display='block';
  form?.scrollIntoView({behavior:'smooth', block:'nearest'});
}

function manualJobCard(mj,mi){
  return `<div class="jcard-wrap checked-wrap" id="mjwrap${mi}" style="border-color:#b8d4f5">
    <div class="jcard" style="cursor:default">
      <input type="checkbox" checked data-manual="${mi}" onclick="event.stopPropagation();updateSelCount()">
      <div class="jinfo">
        <div class="jtag">${esc(mj.tag)} · <em>Added manually</em></div>
        <div class="jtitle">${esc(mj.title)}</div>
        <div class="jmeta">
          <span class="pill">${esc(mj.interval)}</span>
          <span class="pill">${esc(mj.labor)}</span>
          <span class="pill ok">${countSteps(mj.steps)} steps</span>
          <span class="pill" style="background:#f0e8ff;color:#5b3a8a;border-color:#e0cffc">✦ Manual</span>
          ${(mj.user_images||[]).length>0?`<span class="pill">🖼 ${mj.user_images.length} image${mj.user_images.length!==1?'s':''}</span>`:''}
        </div>
      </div>
      <div style="display:flex;gap:5px;flex-shrink:0">
        <button class="jedit-btn" onclick="event.stopPropagation();editMJCard(${mi})">✏ Edit</button>
        <button class="jedit-btn" onclick="event.stopPropagation();removeMJCard(${mi})" style="color:#c0392b">✕ Remove</button>
      </div>
    </div>
  </div>`;
}

function removeMJCard(mi){
  MANUAL_JOBS.splice(mi,1);
  filterJobs();
  saveSessionState();
}

function wireCardHandlers(){
  document.querySelectorAll('.jcard-wrap:not([data-wired])').forEach(wrap=>{
    wrap.dataset.wired='1';
    const cb=wrap.querySelector('input[type=checkbox]');
    const row=wrap.querySelector('.jcard');
    if(!cb||!row) return;
    cb.addEventListener('change',()=>{ onSelectionChanged(cb); updateSelCount(); });
    row.addEventListener('click',e=>{
      if(e.target.closest('.jedit-btn')||e.target.closest('.jedit')||
         e.target.closest('.jdet-btn')||e.target.closest('.jdet')) return;
      if(e.target.tagName==='INPUT') return;
      cb.checked=!cb.checked;
      wrap.classList.toggle('checked-wrap',cb.checked);
      onSelectionChanged(cb);
      updateSelCount();
    });
  });
}

/* Extraction-confidence badge. The backend blends the model's self-rating with
   evidence signals (verbatim quotes, page traceability, interval canonicality,
   logprob entropy); < 0.6 is the documented human-review threshold. */
function confidencePill(j){
  const conf = Number(j.confidence);
  if(!Number.isFinite(conf) || conf <= 0) return '';
  const pct = Math.round(conf*100);
  const cls = conf >= 0.8 ? 'ok' : (conf >= 0.6 ? '' : 'dup');
  const label = conf >= 0.8 ? 'High' : (conf >= 0.6 ? 'Medium' : 'Review');
  const why = j.confidence_reason || 'Blended model + evidence confidence score';
  return `<span class="pill ${cls}" title="${esc(why)}">◉ ${label} ${pct}%</span>`;
}

function jobApprovalCard(j,i,dupes){
  const flags=[];
  if(dupes&&dupes.has(i)) flags.push('<span class="pill dup" title="Same tag + interval found in another job — possible duplicate">⚠ Duplicate?</span>');
  if(j.has_warning)    flags.push('<span class="pill warn">⚠ Warning</span>');
  if(j.has_cautions)   flags.push('<span class="pill warn">⚡ Cautions</span>');
  if(j.has_spare_parts)flags.push('<span class="pill ok">🔩 Spare parts</span>');
  const nTables=(j.tables||[]).length, nDrawings=(j.drawings||[]).length;
  if(nTables)   flags.push(`<span class="pill" title="Tables placed in the job plan after the step that refers to them">▦ ${nTables} table${nTables!==1?'s':''}</span>`);
  if(nDrawings) flags.push(`<span class="pill" title="Drawings from the manual placed in the job plan">🖼 ${nDrawings} drawing${nDrawings!==1?'s':''}</span>`);
  if(j.grounding_verified===false) flags.push('<span class="pill dup" title="Extracted values could not be traced back to a verbatim quote in the source manual — review carefully">⚠ Unverified</span>');
  if((j.judge_flags||[]).length>=2) flags.push(`<span class="pill dup" title="Quality review flagged: ${esc((j.judge_flags||[]).join(', '))}">⚠ Review</span>`);
  if(j.requires_isolation) flags.push(`<span class="pill dup" title="This job requires physical energy isolation (LOTO) before work can begin. Isolation type: ${esc(j.isolation_type||'mechanical')}">⚡ LOTO</span>`);
  if(j.phase_1_interval) flags.push(`<span class="pill verify" title="Two-phase interval: initial one-time task (${esc(j.phase_1_interval)}) ${esc(j.interval_conjunction||'then')} recurring (${esc(j.interval)})">1st: ${esc(j.phase_1_interval)}</span>`);
  if(j.source_language) flags.push(`<span class="pill" title="Manual was translated from ${esc(j.source_language.toUpperCase())} — source quotes in the PDF are in the original language">🌐 ${esc(j.source_language.toUpperCase())}</span>`);
  const lc=new Set(j.low_confidence||[]);
  /* Fields the backend flagged as weakly evidenced get a "verify" marker so the
     legend and the Verify filter refer to something the engineer can actually see. */
  const vTag = (field, why) => lc.has(field)
    ? `<span class="pill verify" title="${esc(why)}">verify</span>` : '';
  flags.unshift(confidencePill(j));

  const fp = j.field_pages||{};
  const fe = j.field_excerpts||{};
  /* Build a page-ref anchor. fieldKey="" → overall source ref (larger pill in jmeta).
     fieldKey set → small field-level ref shown inside detail rows.
     Highlight priority: per-field verbatim quote (fe[fieldKey]) → global raw_excerpt.  */
  function mkRef(pages, manual, fieldKey, highlight){
    if(!pages||!manual) return '';
    const cls='page-ref'+(fieldKey?' field-ref':'');
    const hlText = fieldKey ? (fe[fieldKey]||highlight||'') : (highlight||'');
    const hl=hlText?` data-highlight="${esc(String(hlText).substring(0,400))}"` : '';
    const langNote = j.source_language && hlText
      ? ` — search text is in original ${j.source_language.toUpperCase()} (PDF was not translated)`
      : '';
    return `<a class="${cls}" href="#" data-sid="${SID}" data-manual="${esc(manual)}" data-pages="${esc(pages)}"${hl} title="View in PDF: p.${esc(pages)}${langNote}">📄 p.${esc(pages)}</a>`;
  }
  const rawExc=(j.raw_excerpt||'').trim();
  const pageRef = mkRef(j.source_pages, j.source_manual, '', rawExc);

  // Build detail rows shown inside the detail/edit panel
  const cautionHtml = j.cautions ? `
    <div class="jdet-row jdet-caution">
      <span class="jdet-label">⚡ Caution ${mkRef(fp.cautions,j.source_manual,'cautions',rawExc)}</span>
      <span class="jdet-val">${esc(j.cautions)}</span>
    </div>` : '';
  const safetyHtml = j.safety_notes ? `
    <div class="jdet-row jdet-caution">
      <span class="jdet-label">⚠ Warning ${mkRef(fp.safety_notes,j.source_manual,'safety_notes',rawExc)}</span>
      <span class="jdet-val">${esc(j.safety_notes)}</span>
    </div>` : '';
  const notesHtml = j.notes ? `
    <div class="jdet-row jdet-note">
      <span class="jdet-label">ℹ Notes ${mkRef(fp.notes,j.source_manual,'notes',rawExc)}</span>
      <span class="jdet-val">${esc(j.notes)}</span>
    </div>` : '';
  const toolsHtml = j.tools_required ? `
    <div class="jdet-row">
      <span class="jdet-label">🔧 Tools ${mkRef(fp.tools_required,j.source_manual,'tools_required',rawExc)}</span>
      <span class="jdet-val">${esc(j.tools_required)}</span>
    </div>` : '';
  const spParts = j.spare_parts||[];
  const spHtml = spParts.length>0 ? `
    <div class="jdet-row" style="flex-direction:column;gap:4px">
      <span class="jdet-label">🔩 Spare parts ${mkRef(fp.spare_parts,j.source_manual,'spare_parts',rawExc)}</span>
      <table class="sp-tbl">
        <tr><th>Description</th><th>Qty</th></tr>
        ${spParts.map(p=>`<tr><td>${esc(p.description||'')}</td><td>${esc(String(p.quantity||''))}</td></tr>`).join('')}
      </table>
    </div>` : '';
  const tasksRef = mkRef(fp.tasks, j.source_manual, 'tasks', rawExc);

  const langNote = j.source_language
    ? ` <span style="font-size:10px;color:var(--muted);font-weight:normal;">(original ${esc(j.source_language.toUpperCase())} — PDF quotes are in source language)</span>`
    : '';
  const sourceHtml = j.source_pages ? `
    <div class="jdet-row">
      <span class="jdet-label">📄 Source${langNote}</span>
      <span class="jdet-val">${pageRef}</span>
    </div>` : '';

  const lotoHtml = j.requires_isolation ? `
    <div class="jdet-row jdet-caution">
      <span class="jdet-label">⚡ LOTO / Isolation</span>
      <span class="jdet-val" style="color:#b3261e;font-weight:bold;">Required — ${esc(j.isolation_type||'mechanical')} isolation before work begins</span>
    </div>` : '';
  const phase1Html = j.phase_1_interval ? `
    <div class="jdet-row">
      <span class="jdet-label">📅 Initial interval</span>
      <span class="jdet-val">${esc(j.phase_1_interval)} ${j.interval_conjunction ? esc(j.interval_conjunction.replace('_',' ')) : ''} recurring at ${esc(j.interval)}</span>
    </div>` : '';
  /* Tables and drawings the procedure refers to — exactly what goes in the job plan. */
  const tablesHtml = (j.tables||[]).map((t,ti)=>`
    <div class="jdet-row" style="flex-direction:column;gap:4px">
      <span class="jdet-label">▦ Table ${ti+1}${t.caption?' — '+esc(t.caption):''}${t.after_step?` <span style="font-weight:normal">(after step ${t.after_step})</span>`:''}</span>
      <table class="sp-tbl">
        ${(t.headers||[]).length?`<tr>${t.headers.map(h=>`<th>${esc(h)}</th>`).join('')}</tr>`:''}
        ${(t.rows||[]).map(r=>`<tr>${r.map(c=>`<td>${esc(c)}</td>`).join('')}</tr>`).join('')}
      </table>
    </div>`).join('');
  const drawingsHtml = (j.drawings||[]).map((d,di)=>`
    <div class="jdet-row">
      <span class="jdet-label">🖼 Figure ${di+1}</span>
      <span class="jdet-val">${esc(d.caption||'Drawing')} — manual p.${esc(String(d.page||''))}${d.after_step?` (after step ${d.after_step})`:''}</span>
    </div>`).join('');
  const hasDetails = j.cautions || j.notes || j.tools_required || (j.spare_parts||[]).length>0 || j.safety_notes || j.source_pages || Object.keys(fp).length>0 || j.requires_isolation || j.phase_1_interval || tablesHtml || drawingsHtml;

  const detailsBlock = hasDetails ? `
    <div class="jdet" id="jdet${i}">
      <div class="jdet-inner">
        ${lotoHtml}${phase1Html}${cautionHtml}${safetyHtml}${notesHtml}${toolsHtml}${spHtml}${tablesHtml}${drawingsHtml}${sourceHtml}
      </div>
    </div>` : '';

  const stepsVal = esc(stepsText(j.tasks));
  const curInterval = (EDITS[i]?.interval)||j.interval||'';
  const intParsed = parseInterval(curInterval);
  const INT_UNITS = ['Day(s)','Week(s)','Month(s)','Year(s)','Running Hours','As Required'];
  /* Intervals the value+unit widget cannot represent faithfully (e.g.
     "First 50 running hours", "Unspecified") used to be silently rewritten to
     "1 Day(s)" the moment the engineer saved any other field. Offer an explicit
     "keep the original" option instead. */
  const keepOriginal = !!curInterval &&
    formatInterval(intParsed.value, intParsed.unit) !== curInterval;
  /* A blank first option is essential: labor and criteria are deliberately left
     empty by the pipeline for the engineer to assign in Maximo. Without it the
     browser pre-selects "OLM - CHIEF"/"Sailing" and saving an unrelated edit
     writes those values into the job plan as if the manual had stated them. */
  const curLabor = EDITS[i]?.labor ?? j.labor ?? '';
  const curCrit  = EDITS[i]?.criteria ?? j.criteria ?? '';
  const laborOptions=['','OLM - CHIEF','OLM - DECK','ILM - SHORE','DLM - EXTERNAL']
    .map(o=>`<option value="${esc(o)}"${curLabor===o?' selected':''}>${o||'— assign in Maximo —'}</option>`).join('');
  const ed = EDITS[i] || {};
  const curProcTitle = ed.procedure_title ?? (j.procedure_title || j.title || '');
  const curSafety    = ed.safety_notes    ?? (j.safety_notes || '');
  const curCautions  = ed.cautions        ?? (j.cautions || '');
  const curNotes     = ed.notes           ?? (j.notes || '');
  const curTools     = ed.tools_required  ?? (j.tools_required || '');
  const curDuration  = ed.estimated_duration ?? (j.estimated_duration || '');
  const curParts     = ed.spare_parts_text ?? partsToText(j.spare_parts || []);
  const curWorkType  = ed.work_type       ?? (j.work_type || 'PM');
  const workTypeOptions = ['PM','IN','CERT']
    .map(o=>`<option value="${o}"${curWorkType===o?' selected':''}>${o}</option>`).join('');
  const criteriaOptions=['','Sailing','In port','Docking','Stored']
    .map(o=>`<option value="${esc(o)}"${curCrit===o?' selected':''}>${o||'— assign in Maximo —'}</option>`).join('');

  const detBtn = hasDetails
    ? `<button class="jdet-btn" id="dbtn${i}" onclick="event.stopPropagation();toggleDetails(${i})">▾ Details</button>`
    : '';

  return `<div class="jcard-wrap checked-wrap" id="wrap${i}">
    <div class="jcard" data-idx="${i}" style="cursor:pointer">
      <input type="checkbox" checked data-idx="${i}" onclick="event.stopPropagation()">
      <div class="jinfo">
        <div class="jtag">${esc(j.tag)} · ${esc(j.source_manual)}</div>
        <div class="jtitle" id="jtitle${i}">${esc(j.title||j.component)}</div>
        <div class="jmeta">
          <span class="pill" id="jpill_int${i}">${esc(j.interval)}</span>
          ${vTag('interval','No verbatim interval quote was found in the manual — confirm the frequency before generating.')}
          ${j.labor?`<span class="pill" id="jpill_lab${i}">${esc(j.labor)}</span>`:`<span class="pill" id="jpill_lab${i}" style="display:none">—</span>`}
          ${j.criteria?`<span class="pill" id="jpill_cri${i}">${esc(j.criteria)}</span>`:`<span class="pill" id="jpill_cri${i}" style="display:none">—</span>`}
          <span class="pill ok" id="jpill_st${i}">${j.n_steps} steps</span>
          ${vTag('tasks','Single-step procedure or quotes could not be traced to the manual — check the steps are complete.')}
          ${vTag('duration','Duration should only be filled when the manual states it explicitly — verify or clear it.')}
          ${vTag('source','No page reference could be resolved — this job cannot be traced back to the manual.')}
          <span class="pill" id="jpill_imgs${i}" style="display:${(EDITS[i]?.user_images||[]).length>0?'':'none'}">${(EDITS[i]?.user_images||[]).length>0?`🖼 ${EDITS[i].user_images.length} image${EDITS[i].user_images.length!==1?'s':''}`:''}</span>
          ${flags.join('')}
          ${pageRef}
          ${tasksRef && fp.tasks && fp.tasks!==j.source_pages ? tasksRef : ''}
        </div>
      </div>
      <div style="display:flex;gap:5px;flex-shrink:0">
        ${detBtn}
        <button class="jedit-btn" id="ebtn${i}" onclick="event.stopPropagation();toggleEdit(${i})">✏ Edit</button>
      </div>
    </div>
    ${detailsBlock}
    <div class="jedit" id="jedit${i}">
      <div class="ef"><label>Job title</label>
        <input id="ef_title${i}" value="${esc(j.title||j.component)}"></div>
      <div class="ef-row">
        <div class="ef"><label>Interval</label>
          <div class="ef-int-row">
            <input type="number" id="ef_intv${i}" min="1" max="9999" value="${esc(intParsed.value)}" ${intParsed.unit==='As Required'||keepOriginal?'disabled':''}>
            <select id="ef_intu${i}" data-original="${esc(curInterval||'')}"
              onchange="const v=document.getElementById('ef_intv${i}');if(v)v.disabled=(this.value==='As Required'||this.value==='__keep__')">
              ${keepOriginal?`<option value="__keep__" selected>Keep: ${esc(curInterval)}</option>`:''}
              ${INT_UNITS.map(u=>`<option value="${esc(u)}"${!keepOriginal&&intParsed.unit===u?' selected':''}>${u}</option>`).join('')}
            </select>
          </div>
        </div>
        <div class="ef"><label>Labor</label>
          <select id="ef_lab${i}">${laborOptions}</select></div>
      </div>
      <div class="ef-row">
        <div class="ef"><label>Criteria</label>
          <select id="ef_cri${i}">${criteriaOptions}</select></div>
        <div class="ef"><label>Work type</label>
          <select id="ef_wt${i}">${workTypeOptions}</select></div>
      </div>
      <div class="ef"><label>Procedure heading <span class="ef-hint">shown above the steps in the job plan</span></label>
        <input id="ef_proct${i}" value="${esc(curProcTitle)}"></div>
      <div class="ef"><label>Procedure steps (one per line)</label>
        <textarea id="ef_steps${i}">${stepsVal}</textarea></div>
      <div class="ef"><label>⚠ Safety warning <span class="ef-hint">job-specific only; the DAMEN General Warning is added automatically</span></label>
        <textarea id="ef_safety${i}" rows="2">${esc(curSafety)}</textarea></div>
      <div class="ef"><label>⚡ Cautions <span class="ef-hint">risk of damage to equipment</span></label>
        <textarea id="ef_caut${i}" rows="2">${esc(curCautions)}</textarea></div>
      <div class="ef"><label>ℹ Notes</label>
        <textarea id="ef_notes${i}" rows="2">${esc(curNotes)}</textarea></div>
      <div class="ef-row">
        <div class="ef"><label>🔧 Tools required</label>
          <input id="ef_tools${i}" value="${esc(curTools)}"></div>
        <div class="ef"><label>Duration <span class="ef-hint">only if stated in the manual</span></label>
          <input id="ef_dur${i}" value="${esc(curDuration)}" placeholder="e.g. 0.5 hours"></div>
      </div>
      <div class="ef"><label>🔩 Spare parts <span class="ef-hint">one per line as: description | quantity</span></label>
        <textarea id="ef_parts${i}" rows="2" placeholder="Seal kit | 1">${esc(curParts)}</textarea></div>
      <div class="ef"><label>Images (screenshots or diagrams)</label>
        <div class="img-upload-area">
          <label class="img-upload-btn">📎 Attach image<input type="file" accept="image/*" style="display:none" onchange="attachImage(${i},this)"></label>
          <div class="img-thumbs" id="imgThumbs${i}"></div>
        </div>
      </div>
      <div class="ef-actions">
        <button class="esave" onclick="saveEdit(${i})">✓ Save changes</button>
        <button class="erevert" id="erevert${i}" onclick="revertEdit(${i})"
          style="display:${EDITS[i]?'':'none'}"
          title="Discard your changes and restore what the AI extracted">↺ Revert to AI original</button>
      </div>
    </div>
  </div>`;
}

/* ── Items 17 & 18: capture rejections ─────────────────────────────────────
   Unticking a job is the engineer saying "this should not exist" — the
   strongest correction signal there is, and it used to be discarded silently.
   The reason is asked once per job, inline, and can be skipped. */
const REJECTION_REASONS = [
  ['not_pm',        'Not a maintenance job'],
  ['wrong_equipment','Wrong equipment / component'],
  ['duplicate',     'Duplicate of another job'],
  ['hallucinated',  'Not in the manual (invented)'],
  ['wrong_interval','Interval is wrong'],
  ['other',         'Other'],
];
const REJECTED = {};      // origIdx -> reason code

function onSelectionChanged(cb){
  const idx = cb.dataset.idx;
  if(idx === undefined) return;              // manually-added job
  const i = +idx;
  const wrap = cb.closest('.jcard-wrap');
  if(wrap) wrap.classList.toggle('checked-wrap', cb.checked);
  if(cb.checked){
    delete REJECTED[i];
    $('#rej'+i)?.remove();
    return;
  }
  if($('#rej'+i)) return;                    // already asking
  showRejectionPrompt(i, wrap);
}

function showRejectionPrompt(i, wrap){
  if(!wrap) return;
  const box = document.createElement('div');
  box.className = 'rej-prompt';
  box.id = 'rej'+i;
  box.innerHTML =
    `<span class="rej-q">Why is this job not needed?</span>` +
    REJECTION_REASONS.map(([code,label]) =>
      `<button class="rej-opt" onclick="recordRejection(${i},'${code}')">${esc(label)}</button>`
    ).join('') +
    `<button class="rej-skip" onclick="dismissRejection(${i})">Skip</button>`;
  wrap.appendChild(box);
}

function dismissRejection(i){ $('#rej'+i)?.remove(); }

function recordRejection(i, reason){
  REJECTED[i] = reason;
  $('#rej'+i)?.remove();
  const j = EXTRACTED_JOBS[i] || {};
  if(!SID) return;
  fetch('/api/feedback', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({
      session_id: SID, job_index: i,
      component_tag: j.tag||'', source_manual: j.source_manual||'',
      job_title: j.title||j.component||'',
      interval_before: j.interval||'', interval_after: j.interval||'',
      confidence_before: j.confidence||0,
      grounding_verified: j.grounding_verified ?? null,
      judge_flags: j.judge_flags||[],
      fields_changed: [], corrections: {},
      was_rejected: true, rejection_reason: reason,
    })
  }).catch(()=>{});
  const label = (REJECTION_REASONS.find(r=>r[0]===reason)||[,reason])[1];
  toast(`Noted: ${label}`);
}

function updateSelCount(){
  const total=document.querySelectorAll('.jcard-wrap input[type=checkbox]').length;
  const checked=document.querySelectorAll('.jcard-wrap input[type=checkbox]:checked').length;
  const el=$('#selCount'); if(el) el.textContent=checked;
  const bar=$('#selProgressBar'); if(bar && total>0) bar.style.width=(checked/total*100)+'%';
  const btn=$('#genDocsBtn');
  if(btn){ btn.disabled=(checked===0); btn.textContent=`Generate ${checked} Document${checked!==1?'s':''}  →`; }
}

function toggleAll(on){
  document.querySelectorAll('.jcard-wrap input[type=checkbox]').forEach(cb=>{
    cb.checked=on;
    const w=cb.closest('.jcard-wrap'); if(w) w.classList.toggle('checked-wrap',on);
  });
  updateSelCount();
}

function toggleDetails(i){
  const panel=$('#jdet'+i), btn=$('#dbtn'+i);
  if(!panel||!btn) return;
  const open=panel.classList.toggle('open');
  btn.classList.toggle('active',open);
  btn.textContent=open?'▴ Details':'▾ Details';
}

function toggleEdit(i){
  const panel=$('#jedit'+i), btn=$('#ebtn'+i);
  const open=panel.classList.toggle('open');
  btn.classList.toggle('active',open);
  btn.textContent=open?'✕ Close':'✏ Edit';
  if(open) renderImageThumbs(i);
}

/* Spare parts round-trip between the table form and a simple text box.
   "description | quantity" per line keeps them editable without a sub-grid. */
function partsToText(parts){
  return (parts||[]).map(p=>{
    const d=(p.description||'').trim(), q=String(p.quantity||'').trim();
    return q ? `${d} | ${q}` : d;
  }).filter(Boolean).join('\n');
}
// Steps shown one per line; lines the manual prints under a step (a warning,
// a setting range) are shown indented and stay with that step on save.
function stepsText(tasks){
  return (tasks||[]).map(t=>String(t).replace(/\n/g,'\n    ')).join('\n');
}
function countSteps(text){
  return (text||'').split('\n').filter(l=>l.trim() && !/^[ \t]/.test(l)).length;
}
function textToParts(text){
  return (text||'').split('\n').map(l=>l.trim()).filter(Boolean).map(line=>{
    const bar=line.lastIndexOf('|');
    return bar===-1
      ? {description:line, quantity:''}
      : {description:line.slice(0,bar).trim(), quantity:line.slice(bar+1).trim()};
  });
}

/* The values the AI produced, for change detection and for Revert. */
function originalValues(j){
  return {
    title: j.title||j.component||'',
    procedure_title: j.procedure_title||j.title||'',
    interval: j.interval||'',
    labor: j.labor||'',
    criteria: j.criteria||'',
    work_type: j.work_type||'PM',
    steps: stepsText(j.tasks),
    safety_notes: j.safety_notes||'',
    cautions: j.cautions||'',
    notes: j.notes||'',
    tools_required: j.tools_required||'',
    estimated_duration: j.estimated_duration||'',
    spare_parts_text: partsToText(j.spare_parts||[]),
  };
}

function saveEdit(i){
  const j = EXTRACTED_JOBS[i];
  const val = id => (document.getElementById(id+i)?.value ?? '');

  const intv   = val('ef_intv').trim();
  const intuEl = document.getElementById('ef_intu'+i);
  const intu   = intuEl?.value || 'Day(s)';
  const interval = intu==='__keep__'
    ? (intuEl?.dataset.original || j.interval || '')
    : formatInterval(intv, intu);

  const next = {
    title:              val('ef_title').trim(),
    procedure_title:    val('ef_proct').trim(),
    interval,
    labor:              val('ef_lab'),
    criteria:           val('ef_cri'),
    work_type:          val('ef_wt') || 'PM',
    steps:              val('ef_steps'),
    safety_notes:       val('ef_safety').trim(),
    cautions:           val('ef_caut').trim(),
    notes:              val('ef_notes').trim(),
    tools_required:     val('ef_tools').trim(),
    estimated_duration: val('ef_dur').trim(),
    spare_parts_text:   val('ef_parts').trim(),
  };

  /* Compare against what the AI produced, not against the previous edit, so a
     field the engineer corrected and then restored is not reported as changed. */
  const orig = originalValues(j);
  const changedFields = Object.keys(next).filter(k => next[k] !== orig[k]);
  const corrections = {};
  changedFields.forEach(k => { corrections[k] = {before: orig[k], after: next[k]}; });

  EDITS[i] = {...next,
              spare_parts: textToParts(next.spare_parts_text),
              user_images: EDITS[i]?.user_images || []};

  if(changedFields.length && SID){
    fetch('/api/feedback', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        session_id: SID, job_index: i,
        component_tag: j.tag||'', source_manual: j.source_manual||'',
        job_title: orig.title,
        interval_before: orig.interval, interval_after: next.interval,
        confidence_before: j.confidence||0,
        grounding_verified: j.grounding_verified ?? null,
        judge_flags: j.judge_flags||[],
        fields_changed: changedFields,
        corrections,
        was_rejected: false,
      })
    }).catch(()=>{});
  }

  refreshCardPills(i, next);
  const rev = $('#erevert'+i); if(rev) rev.style.display = '';
  toggleEdit(i);
  saveSessionState();
  toast(changedFields.length
    ? `Saved ${changedFields.length} change${changedFields.length!==1?'s':''} — applied when generating documents`
    : 'No changes to save');
}

/* Item 12: discard edits and restore exactly what the AI extracted. */
function revertEdit(i){
  if(!EDITS[i]) return;
  const j = EXTRACTED_JOBS[i];
  const imgs = EDITS[i].user_images || [];
  delete EDITS[i];
  if(imgs.length) EDITS[i] = {user_images: imgs};   // keep attachments
  refreshCardPills(i, originalValues(j));
  const panel = $('#jedit'+i);
  const wasOpen = panel && panel.classList.contains('open');
  filterJobs();                       // re-render the card from the original
  if(wasOpen) toggleEdit(i);
  saveSessionState();
  toast('Reverted to the AI-extracted values');
}

/* Keep the collapsed card in step with whatever the panel now holds. */
function refreshCardPills(i, v){
  const j = EXTRACTED_JOBS[i] || {};
  const t = $('#jtitle'+i); if(t) t.textContent = v.title || j.title || '';
  const pi = $('#jpill_int'+i);
  if(pi){ pi.textContent = v.interval || j.interval || ''; pi.classList.remove('verify'); pi.title=''; }
  const pl = $('#jpill_lab'+i);
  if(pl){ const lv = v.labor || ''; pl.textContent = lv || '—'; pl.style.display = lv?'':'none'; }
  const pc = $('#jpill_cri'+i);
  if(pc){ const cv = v.criteria || ''; pc.textContent = cv || '—'; pc.style.display = cv?'':'none'; }
  const ps = $('#jpill_st'+i);
  if(ps){ const n = countSteps(v.steps); if(n>0) ps.textContent = n+' steps'; }
}

/* ── Combine jobs ─────────────────────────────────────────────────────────
   Which jobs belong in one job plan is the maintenance engineer's decision,
   so the app does not judge it. The "Combine jobs" dropdown under the toolbar
   lists the extracted jobs; the engineer ticks the ones to merge, then sets
   the title, the one interval (a Maximo job plan has exactly one) and the
   steps. The group is kept in COMBINED and sent with /api/generate-docs,
   where agent/combine.py builds the merged job plan. */
function _editsPayload(){
  const p={};
  Object.entries(EDITS).forEach(([k,v])=>p[String(k)]=v);
  return p;
}

/* Title / interval / tag of an extracted job as the engineer last edited it. */
function _jobLabel(i){
  const j=EXTRACTED_JOBS[i]||{}, ed=EDITS[i]||{};
  return {title:ed.title||j.title||j.component||'', interval:ed.interval||j.interval||'', tag:j.tag||''};
}

function toggleCombinePanel(open){
  _combineOpen = (open===undefined) ? !_combineOpen : open;
  if(!_combineOpen) _combineDraft=null;
  renderCombinePanel();
}

function renderCombinePanel(){
  const panel=$('#combinePanel'); if(!panel) return;
  panel.classList.toggle('open', _combineOpen);
  const cnt=$('#cmbCount');
  if(cnt) cnt.textContent = COMBINED.length ? `${COMBINED.length} combined` : '';
  const body=$('#cmbBody'); if(!body) return;
  body.style.display = _combineOpen ? '' : 'none';
  if(!_combineOpen){ body.innerHTML=''; return; }
  body.innerHTML = _combineDraft ? _combineFormHtml() : `
    <p class="cmb-help">Tick the jobs you want merged into <b>one job plan</b>. Their steps are
      joined into one procedure; you set the title and interval in the next step.</p>
    <input class="jtb-search cmb-search" placeholder="Filter jobs by title, interval or tag…"
      value="${esc(_combineFilter)}" oninput="_combineFilter=this.value;_refreshCombineList()">
    <div class="cmb-list" id="cmbList">${_combineRowsHtml()}</div>
    <div class="cmb-foot" id="cmbFoot">${_combineFootHtml()}</div>`;
}

function _combineRowsHtml(){
  const taken=new Set(COMBINED.flatMap(g=>g.indices));   // already in a combined job
  const q=_combineFilter.toLowerCase().trim();
  const rows=EXTRACTED_JOBS.map((_,i)=>i).filter(i=>!taken.has(i)).filter(i=>{
    if(!q) return true;
    const l=_jobLabel(i);
    return `${l.title} ${l.interval} ${l.tag}`.toLowerCase().includes(q);
  }).map(i=>{
    const l=_jobLabel(i), on=_combineSel.has(i);
    return `<label class="cmb-row${on?' on':''}" id="cmbRow${i}">
      <input type="checkbox" ${on?'checked':''} onchange="toggleCombineSel(${i},this.checked)">
      <span class="cmb-title" title="${esc(l.title)}">${esc(l.title)}</span>
      <span class="pill pill-sm">${esc(l.interval)}</span>
      <span class="cmb-tag">${esc(l.tag)}</span>
    </label>`;
  }).join('');
  return rows || '<div class="cmb-empty">No jobs match this filter</div>';
}

function _combineFootHtml(){
  const n=_combineSel.size;
  return `<span class="cmb-sel"><b>${n}</b> selected</span>
    <button class="btn ghost sm" onclick="_combineSel.clear();renderCombinePanel()" ${n?'':'disabled'}>Clear</button>
    <button class="btn ok sm" onclick="startCombine()" ${n<2?'disabled':''}>Combine ${n>=2?n+' jobs':'selected'} →</button>`;
}

/* Filter typing only redraws the list, so the filter box keeps its focus. */
function _refreshCombineList(){
  const list=$('#cmbList'); if(list) list.innerHTML=_combineRowsHtml();
}

function toggleCombineSel(i, on){
  if(on) _combineSel.add(i); else _combineSel.delete(i);
  $('#cmbRow'+i)?.classList.toggle('on', on);
  const foot=$('#cmbFoot'); if(foot) foot.innerHTML=_combineFootHtml();
}

/* gi undefined → combine the ticked jobs; gi set → edit that combined job. */
async function startCombine(gi){
  const editing = gi!==undefined;
  const indices = editing ? [...COMBINED[gi].indices] : [..._combineSel].sort((a,b)=>a-b);
  if(indices.length<2){ toast('Select at least two jobs to combine'); return; }
  _combineOpen=true;
  _combineDraft={indices, gi, loading:true};
  renderCombinePanel();
  $('#combinePanel')?.scrollIntoView({behavior:'smooth', block:'start'});
  let res;
  try{
    const r=await fetch('/api/combine-preview',{
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({session:SID, indices, edits:_editsPayload()})
    });
    if(!r.ok){const e=await r.json().catch(()=>({detail:'Request failed'}));throw new Error(e.detail||'Request failed');}
    res=await r.json();
  }catch(err){
    _combineDraft=null; renderCombinePanel(); toast(err.message); return;
  }
  if(!_combineDraft) return;                 // panel closed while loading
  Object.assign(_combineDraft, {loading:false, preview:res.preview, intervals:res.intervals||[]});
  renderCombinePanel();
}

function _combineFormHtml(){
  const d=_combineDraft;
  if(d.loading) return '<p class="cmb-help">Building the combined job…</p>';
  const editing=d.gi!==undefined, g=editing ? COMBINED[d.gi] : null, p=d.preview;
  const curInt = g?.interval || p.interval;
  const several = d.intervals.length>1;
  const intField = several
    ? `<select id="cmb_int">${d.intervals.map(v=>`<option${v===curInt?' selected':''}>${esc(v)}</option>`).join('')}</select>`
    : `<input id="cmb_int" value="${esc(curInt)}" disabled>`;
  const members=d.indices.map(i=>{
    const l=_jobLabel(i);
    return `<li>${esc(l.title)} <span style="color:var(--muted-2)">· ${esc(l.interval)} · ${esc(l.tag)}</span></li>`;
  }).join('');
  return `
    <p class="cmb-help">Combining <b>${d.indices.length} jobs</b> into one job plan:</p>
    <ol class="cmb-members">${members}</ol>
    <div class="jedit open cmb-form">
      <div class="ef"><label>Job title <span class="ef-hint">start with one job-class verb, e.g. Examine-Clean — under 60 characters</span></label>
        <input id="cmb_title" maxlength="80" value="${esc(g?.title||p.title)}"></div>
      <div class="ef-row">
        <div class="ef"><label>Interval ${several?'<span class="ef-hint">these jobs differ — a job plan has one interval</span>':''}</label>
          ${intField}</div>
        <div class="ef"><label>Procedure heading</label>
          <input id="cmb_proct" value="${esc(g?.procedure_title||p.procedure_title||p.title)}"></div>
      </div>
      <div class="ef"><label>Procedure steps (one per line) <span class="ef-hint">a step repeated across the jobs is kept once — reorder or edit as needed</span></label>
        <textarea id="cmb_steps" rows="10">${esc(g?.steps||stepsText(p.tasks))}</textarea></div>
      <p class="cmb-help" style="margin:0">Warnings, cautions, notes, tools and spare parts from every job are kept.</p>
    </div>
    <div class="cmb-foot">
      <button class="btn ghost sm" onclick="_combineDraft=null;renderCombinePanel()">← Back</button>
      <button class="btn ok sm" onclick="confirmCombine()">${editing?'✓ Save combined job':'🔗 Create combined job'}</button>
    </div>`;
}

function confirmCombine(){
  const d=_combineDraft; if(!d||!d.preview) return;
  const title=$('#cmb_title').value.trim();
  if(!title){ toast('The combined job needs a title'); return; }
  const interval=$('#cmb_int').value.trim();
  const stepsTxt=$('#cmb_steps').value;
  const merged=stepsText(d.preview.tasks);
  const group={
    indices:d.indices, title, interval,
    procedure_title:$('#cmb_proct').value.trim(),
    // Only send steps the engineer changed; otherwise the server merges them.
    steps: stepsTxt.trim()===merged.trim() ? '' : stepsTxt,
    preview:{...d.preview, title, interval},
  };
  if(d.gi!==undefined) COMBINED[d.gi]=group; else COMBINED.push(group);
  _combineDraft=null; _combineSel.clear(); _combineOpen=false;
  renderCombinePanel();
  filterJobs();
  saveSessionState();
  toast(`Combined ${d.indices.length} jobs into "${title}"`,'ok');
}

function uncombine(gi){
  const g=COMBINED[gi]; if(!g) return;
  COMBINED.splice(gi,1);
  renderCombinePanel();
  filterJobs();
  saveSessionState();
  toast(`Split back into ${g.indices.length} separate jobs`);
}

function combinedJobCard(gi){
  const g=COMBINED[gi], p=g.preview||{};
  const nSteps = g.steps ? countSteps(g.steps) : (p.tasks||[]).length;
  const from = p.combined_from||[];
  return `<div class="jcard-wrap checked-wrap combo-card" id="cwrap${gi}">
    <div class="jcard" style="cursor:default">
      <input type="checkbox" checked data-combo="${gi}" onclick="event.stopPropagation();updateSelCount()">
      <div class="jinfo">
        <div class="jtag">${esc(p.tag||'')} · ${esc(p.source_manual||'')}</div>
        <div class="jtitle">${esc(g.title)}</div>
        <div class="jmeta">
          <span class="pill">${esc(g.interval||p.interval||'')}</span>
          ${p.labor?`<span class="pill">${esc(p.labor)}</span>`:''}
          ${p.criteria?`<span class="pill">${esc(p.criteria)}</span>`:''}
          <span class="pill ok">${nSteps} steps</span>
          <span class="pill combo" title="${esc(from.join('\n'))}">🔗 Combined from ${g.indices.length} jobs</span>
        </div>
        <div style="font-size:11.5px;color:var(--muted);margin-top:4px">${from.map(esc).join(' · ')}</div>
      </div>
      <div style="display:flex;gap:5px;flex-shrink:0">
        <button class="jedit-btn" onclick="event.stopPropagation();startCombine(${gi})">✏ Edit</button>
        <button class="jedit-btn" onclick="event.stopPropagation();uncombine(${gi})" style="color:#c0392b"
          title="Split back into the original separate jobs">↺ Uncombine</button>
      </div>
    </div>
  </div>`;
}

/* ══════════════════════════════════════════════════════════
   STEP 3: Generate Word documents
══════════════════════════════════════════════════════════ */
async function doGenerateDocs(){
  const checkedCbs=[...document.querySelectorAll('.jcard-wrap input[type=checkbox]:checked')];
  const checked=checkedCbs.filter(cb=>cb.dataset.idx!==undefined).map(cb=>+cb.dataset.idx);
  const checkedManual=checkedCbs.filter(cb=>cb.dataset.manual!==undefined).map(cb=>+cb.dataset.manual);
  const combinedPayload=checkedCbs.filter(cb=>cb.dataset.combo!==undefined)
    .map(cb=>COMBINED[+cb.dataset.combo]).filter(Boolean)
    .map(g=>({indices:g.indices, title:g.title, procedure_title:g.procedure_title||'',
              interval:g.interval||'', steps:g.steps||''}));

  if(checked.length===0 && checkedManual.length===0 && combinedPayload.length===0 && MANUAL_JOBS.length===0){
    toast('Select at least one job'); return;
  }

  APPROVED_INDICES=[...checked];
  const btn=$('#genDocsBtn'); btn.disabled=true; btn.innerHTML='<span class="spin"></span> Generating…';
  setPhase(3); showLoading(MSGS_DOCS);

  const editsPayload=_editsPayload();

  const manualPayload=checkedManual.map(mi=>MANUAL_JOBS[mi]).filter(Boolean);

  try{
    const r=await fetch('/api/generate-docs',{
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({session:SID, approved_indices:checked, edits:editsPayload,
                           manual_jobs:manualPayload, combined_jobs:combinedPayload})
    });
    if(!r.ok){const e=await r.json().catch(()=>({detail:'Request failed'}));throw new Error(e.detail||'Request failed');}
    const data=await r.json();
    DOCS_META=data.docs;
    await completeLoading();
    renderReviewDocs(data);
    toast(`✓ ${data.docs.length} document${data.docs.length!==1?'s':''} generated`,'ok');
  }catch(err){ showError(err.message); setPhase(2); }
}

/* ══════════════════════════════════════════════════════════
   STEP 4: Review Word documents, then generate HTML
══════════════════════════════════════════════════════════ */
let _activeDListIdx=-1;

function renderReviewDocs(data){
  const docs=data.docs;

  $('#stage').innerHTML=`
    <div class="approval doc-review" style="overflow:hidden">
      <div class="apr-hd">
        <h2>✓ ${docs.length} Word document${docs.length!==1?'s':''} ready for review</h2>
        <p>Click any card to preview the job plan. Spot an error? Use <b>↩ Back</b> to fix jobs without re-running extraction.</p>
      </div>
      <div class="doc-split">
        <div class="doc-split-list" id="docSplitList">
          ${docs.map((d,i)=>dlistCard(d,i)).join('')}
        </div>
        <div class="doc-split-preview" id="docSplitPreview">
          <div class="empty-preview">
            <div style="font-size:36px;margin-bottom:10px">📄</div>
            <p>Click a document to preview it here</p>
          </div>
        </div>
      </div>
      <div class="apr-foot">
        <div style="display:flex;gap:8px;align-items:center">
          <button class="btn ghost sm" onclick="backToReview()">↩ Back to jobs</button>
          <span style="font-size:12px;color:var(--muted)">${docs.length} document${docs.length!==1?'s':''} ready</span>
        </div>
        <button class="btn ok" style="width:auto;padding:10px 22px" onclick="doFinalizeHtml()">
          Approve &amp; Export Maximo HTML →
        </button>
      </div>
    </div>`;

  // Auto-open first doc
  if(docs.length>0) selectDocPreview(0, docs[0]);
  saveSessionState();
}

function dlistCard(d,i){
  // The source job index is what lets a single document be corrected and
  // regenerated on its own, instead of rebuilding the whole batch.
  const src = (typeof d.job_index === 'number') ? d.job_index : -1;
  return `<div class="dlist-card" id="dlist${i}" onclick="selectDocPreview(${i}, DOCS_META[${i}])">
    <div class="dlist-num">${esc(d.doc_number)}</div>
    <div class="dlist-title">${esc(d.title)}</div>
    <div class="dlist-meta">
      <span class="pill pill-sm">${esc(d.tag)}</span>
      <span class="pill pill-sm">${esc(d.interval)}</span>
      <span class="pill pill-sm ok">${d.n_steps} steps</span>
    </div>
    ${src >= 0 ? `<button class="dlist-fix" title="Correct this job and rebuild only this document"
      onclick="event.stopPropagation();fixOneJob(${src})">✏ Fix this job</button>` : ''}
  </div>`;
}

/* Item 16: jump back to one job's editor, then rebuild only that document. */
function fixOneJob(origIdx){
  if(!_lastExtractData){ toast('No extraction data — please re-run extraction'); return; }
  _returnToDocsAfterFix = true;
  setPhase(2);
  renderReviewJobs(_lastExtractData);
  restoreApprovedSelection();
  setTimeout(()=>{
    const card = $('#wrap'+origIdx);
    card?.scrollIntoView({behavior:'smooth', block:'center'});
    const panel = $('#jedit'+origIdx);
    if(panel && !panel.classList.contains('open')) toggleEdit(origIdx);
    card?.classList.add('flash-target');
    setTimeout(()=>card?.classList.remove('flash-target'), 1600);
  }, 120);
  toast('Edit the job, save, then use "Regenerate documents"');
}

let _returnToDocsAfterFix = false;

function restoreApprovedSelection(){
  if(!APPROVED_INDICES.length) return;
  document.querySelectorAll('.jcard-wrap input[type=checkbox]').forEach(cb=>{
    if(cb.dataset.idx === undefined) return;
    cb.checked = APPROVED_INDICES.includes(+cb.dataset.idx);
    const w = cb.closest('.jcard-wrap');
    if(w) w.classList.toggle('checked-wrap', cb.checked);
  });
  updateSelCount();
}

async function selectDocPreview(i, d){
  _activeDListIdx=i;
  document.querySelectorAll('.dlist-card').forEach((el,j)=>el.classList.toggle('active',j===i));

  const preview=$('#docSplitPreview');
  preview.innerHTML=`<div class="empty-preview">
    <span class="spin" style="width:28px;height:28px;border-width:3px"></span>
    <p style="margin-top:14px">Rendering document…</p>
  </div>`;

  try{
    if(typeof mammoth==='undefined') throw new Error('mammoth.js not loaded');
    const url=`/api/file/${SID}/${encodeURIComponent(d.docx)}`;
    const resp=await fetch(url);
    if(!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const buf=await resp.arrayBuffer();
    const result=await mammoth.convertToHtml({arrayBuffer:buf});
    if(result.messages && result.messages.length>0) console.log('mammoth warnings:',result.messages);
    preview.innerHTML=`
      <div class="docbar-mini">
        <span class="t">${esc(d.doc_number)} — ${esc(d.title)}</span>
        <a class="btn ghost sm" href="/api/file/${SID}/${encodeURIComponent(d.docx)}" download style="white-space:nowrap;flex-shrink:0">⬇ Word</a>
      </div>
      <div class="doc-preview-inner">${result.value||'<p>(empty document)</p>'}</div>`;
  }catch(err){
    preview.innerHTML=`<div class="doc-preview-err" style="padding:24px">
      ⚠ Could not render preview: ${esc(err.message)}<br>
      <a href="/api/file/${SID}/${encodeURIComponent(d.docx)}" download style="margin-top:8px;display:inline-block">Download Word file to open in Word</a>
    </div>`;
  }
}

function backToReview(){
  if(!_lastExtractData){ toast('No extraction data — please re-run extraction'); return; }
  setPhase(2);
  renderReviewJobs(_lastExtractData);
  // Restore which jobs were previously approved
  restoreApprovedSelection();
  toast('Back to review — your previous selections are preserved');
}


async function doFinalizeHtml(){
  const btn=document.querySelector('.apr-foot .btn.ok'); if(btn){btn.disabled=true;btn.innerHTML='<span class="spin"></span> Generating…';}
  setPhase(4); showLoading(MSGS_HTML);

  try{
    const r=await fetch('/api/generate-html',{
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({session:SID})
    });
    if(!r.ok){const e=await r.json().catch(()=>({detail:'Request failed'}));throw new Error(e.detail||'Request failed');}
    FULL_DATA=await r.json(); ACTIVE=0;
    await completeLoading();
    renderResults();
    toast(`✓ ${FULL_DATA.plans.length} job plan${FULL_DATA.plans.length!==1?'s':''} exported — ready for Maximo`,'ok');
    setTimeout(()=>$('.exp-header')?.classList.add('flash'),200);
  }catch(err){ showError(err.message); setPhase(3); }
}

/* ══════════════════════════════════════════════════════════
   STEP 5: Final results
══════════════════════════════════════════════════════════ */
function renderResults(){
  const m=FULL_DATA.metrics;
  const mode=FULL_DATA.mode==='live'
    ? '<span class="modepill live"><span class="live-dot"></span>Live AI</span>'
    : '<span class="modepill dry">● Dry-run</span>';

  const header=`<div class="exp-header">
    <div class="exp-hd-info">
      <div class="exp-hd-title">📦 Export complete &nbsp;${mode}</div>
      <div class="exp-hd-sub">Vessel: ${esc(FULL_DATA.vessel)}</div>
    </div>
    <div class="exp-stats">
      <div class="exp-stat"><div class="sv">${m.manuals}</div><div class="sl">Manuals</div></div>
      <div class="exp-stat"><div class="sv">${m.jobs}</div><div class="sl">Jobs</div></div>
      <div class="exp-stat"><div class="sv">${m.steps}</div><div class="sl">Steps</div></div>
    </div>
    <div class="exp-hd-acts">
      <a class="btn-idx" href="/api/file/${FULL_DATA.session}/index.html" target="_blank">🔗 Index</a>
      <button class="btn-zip" id="zipBtn">⬇ Download ZIP</button>
    </div>
  </div>`;

  const list=FULL_DATA.plans.map((p,i)=>ejobCard(p,i)).join('');
  const body=`<div class="exp-split">
    <div class="exp-jlist">
      <div class="exp-jlist-hd">
        <input class="exp-jsearch" id="expSearch" placeholder="Filter jobs…" oninput="filterExpJobs()">
      </div>
      <div class="exp-jscroll" id="expJobScroll">${list}</div>
    </div>
    <div class="exp-doc" id="docpane">
      <div class="empty-preview" style="min-height:500px">
        <div style="font-size:36px;margin-bottom:10px">📋</div>
        <p>Select a job from the list to view its documents</p>
      </div>
    </div>
  </div>`;

  $('#stage').innerHTML=`<div class="exp-wrap">${header}${body}</div>`;
  $('#zipBtn').onclick=()=>location.href=`/api/file/${FULL_DATA.session}/${FULL_DATA.zip}`;

  document.querySelectorAll('.ejob').forEach(el=>el.onclick=()=>{ACTIVE=+el.dataset.i;paintList();renderDoc();});

  // Keyboard navigation on the scroll container
  const scroll=$('#expJobScroll');
  if(scroll) scroll.setAttribute('tabindex','0');
  if(scroll) scroll.addEventListener('keydown',e=>{
    if(e.key==='ArrowDown'){e.preventDefault();ACTIVE=Math.min(ACTIVE+1,FULL_DATA.plans.length-1);paintList();renderDoc();}
    if(e.key==='ArrowUp'){e.preventDefault();ACTIVE=Math.max(ACTIVE-1,0);paintList();renderDoc();}
  });

  paintList(); renderDoc();

  // Count-up animation on metric numbers
  requestAnimationFrame(()=>{
    document.querySelectorAll('.exp-stat .sv').forEach(el=>{
      const raw=el.textContent.replace(/[^0-9]/g,'');
      const num=parseInt(raw); if(isNaN(num)||num<2) return;
      const prefix=el.textContent.startsWith('~')?'~':'';
      const suffix=el.textContent.replace(/[~0-9]/g,'');
      el.textContent=prefix+'0'+suffix;
      const t0=performance.now();
      const dur=700+Math.min(num*8,600);
      (function tick(now){
        const p=Math.min((now-t0)/dur,1);
        const e=1-Math.pow(1-p,3);
        el.textContent=prefix+Math.round(e*num)+suffix;
        if(p<1) requestAnimationFrame(tick);
      })(performance.now());
    });
  });
}

function ejobCard(p,i){
  const pages=p.source_pages
    ?`<a class="page-ref" href="#" data-sid="${FULL_DATA.session||SID}" data-manual="${esc(p.source_manual||p.manual||'')}" data-pages="${esc(p.source_pages)}" data-highlight="${esc(p.raw_excerpt||'')}" title="View in PDF: p.${esc(p.source_pages)}">📄 p.${esc(p.source_pages)}</a>`
    :'';
  return `<div class="ejob" data-i="${i}" tabindex="0">
    <div class="ej-num">${esc(p.doc_number)}</div>
    <div class="ej-title">${esc(p.title)}</div>
    <div class="ej-meta">
      <span class="pill pill-sm">${esc(p.interval)}</span>
      <span class="pill pill-sm ok">${p.n_steps} steps</span>
      ${pages}
    </div>
  </div>`;
}

function filterExpJobs(){
  const q=($('#expSearch')?.value||'').toLowerCase().trim();
  document.querySelectorAll('.ejob').forEach(el=>{
    el.style.display=(!q||el.textContent.toLowerCase().includes(q))?'':'none';
  });
}

function paintList(){
  document.querySelectorAll('.ejob').forEach((el,i)=>{
    el.classList.toggle('active',i===ACTIVE);
    if(i===ACTIVE) el.scrollIntoView({block:'nearest',behavior:'smooth'});
  });
}

function renderDoc(){
  const p=FULL_DATA.plans[ACTIVE]; if(!p) return;
  const pane=$('#docpane'); if(!pane) return;
  pane.innerHTML=`
    <div class="exp-doc-hd">
      <div class="exp-doc-num">${esc(p.doc_number)}</div>
      <div class="exp-doc-title">${esc(p.title)}</div>
      <div class="exp-doc-meta">
        <span class="pill pill-sm">${esc(p.tag)}</span>
        <span class="pill pill-sm">${esc(p.interval)}</span>
        <span class="pill pill-sm ok">${p.n_steps} steps</span>
        ${p.source_pages?`<a class="page-ref" href="#" data-sid="${FULL_DATA.session||SID}" data-manual="${esc(p.source_manual||p.manual||'')}" data-pages="${esc(p.source_pages)}" data-highlight="${esc(p.raw_excerpt||'')}" title="View in PDF: p.${esc(p.source_pages)}">📄 p.${esc(p.source_pages)}</a>`:''}
      </div>
    </div>
    <div class="exp-actbar">
      <button class="copy-maximo-btn" id="copyBtn">📋 Copy for Maximo</button>
      <div class="exp-actbar-right">
        <a class="btn ghost sm" href="/api/file/${FULL_DATA.session}/${encodeURIComponent(p.html_file)}" target="_blank">Open HTML</a>
        <a class="btn ghost sm" href="/api/file/${FULL_DATA.session}/${encodeURIComponent(p.docx)}" download>⬇ Word</a>
      </div>
    </div>
    <div class="preview-tabs">
      <button class="ptab active" id="ptab-maximo" onclick="switchPTab('maximo')">Maximo HTML</button>
      <button class="ptab" id="ptab-word" onclick="switchPTab('word')">Word preview</button>
    </div>
    <div id="ptab-maximo-pane" class="exp-preview-pane">
      <div class="sheet">${p.html}</div>
    </div>
    <div id="ptab-word-pane" class="exp-preview-pane" style="display:none">
      <div id="wordPreviewLoader" class="empty-preview" style="min-height:200px">
        <div style="font-size:28px;margin-bottom:8px">📄</div>
        <p>Click "Word preview" tab above to render this document</p>
      </div>
    </div>`;
  $('#copyBtn').onclick=()=>copyForMaximo(p.html);
}

function switchPTab(tab){
  const isMaximo=tab==='maximo';
  const tm=$('#ptab-maximo'); if(tm) tm.classList.toggle('active',isMaximo);
  const tw=$('#ptab-word');   if(tw) tw.classList.toggle('active',!isMaximo);
  const mp=$('#ptab-maximo-pane'); if(mp) mp.style.display=isMaximo?'':'none';
  const wp=$('#ptab-word-pane');   if(wp) wp.style.display=isMaximo?'none':'';
  if(!isMaximo){
    const loader=$('#wordPreviewLoader');
    if(!loader||loader.dataset.loaded) return;
    loader.dataset.loaded='1';
    loader.innerHTML='<span class="spin" style="width:28px;height:28px;border-width:3px"></span><p style="margin-top:14px;color:var(--muted)">Rendering Word document…</p>';
    const p=FULL_DATA.plans[ACTIVE]; if(!p) return;
    const url=`/api/file/${FULL_DATA.session}/${encodeURIComponent(p.docx)}`;
    fetch(url).then(r=>{if(!r.ok) throw new Error(`HTTP ${r.status}`); return r.arrayBuffer();})
      .then(buf=>mammoth.convertToHtml({arrayBuffer:buf}))
      .then(result=>{
        const wp2=$('#ptab-word-pane');
        if(wp2) wp2.innerHTML=`<div class="doc-preview-inner" style="max-width:720px;margin:22px auto;border:1px solid var(--border);border-radius:10px;box-shadow:var(--sh-sm);padding:26px 32px;font-family:'Calibri',Georgia,serif;font-size:13.5px;line-height:1.65">${result.value||'<p>(empty)</p>'}</div>`;
      }).catch(err=>{
        const wp2=$('#ptab-word-pane');
        if(wp2) wp2.innerHTML=`<div style="padding:24px;color:#c0392b;font-size:12.5px">⚠ Could not render: ${esc(err.message)}<br><a href="/api/file/${FULL_DATA.session}/${encodeURIComponent(FULL_DATA.plans[ACTIVE]?.docx||'')}" download style="margin-top:8px;display:inline-block">Download Word file</a></div>`;
      });
  }
}

async function copyForMaximo(html){
  try{
    await navigator.clipboard.write([new ClipboardItem({
      'text/html':new Blob([html],{type:'text/html'}),
      'text/plain':new Blob([stripTags(html)],{type:'text/plain'})})]);
    const btn=$('#copyBtn');
    if(btn){ btn.textContent='✓ Copied!'; btn.classList.add('copied');
      setTimeout(()=>{ btn.textContent='📋 Copy for Maximo'; btn.classList.remove('copied'); },2500); }
    toast('Copied — paste directly into the Maximo long-description field');
  }catch(e){
    try{ await navigator.clipboard.writeText(html); toast('Copied HTML to clipboard'); }
    catch(_){ toast('Copy failed — use the HTML download link'); }
  }
}

function stripTags(h){const d=document.createElement('div');d.innerHTML=h;return d.innerText;}
function esc(s){return(s==null?'':String(s)).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}

/* ── Item 27: what was generated, for which vessel, when ────────────────── */
async function openHistory(){
  const modal = $('#histModal'), body = $('#histBody');
  modal.classList.add('open');
  body.innerHTML = '<p class="hist-empty">Loading…</p>';
  try{
    const r = await fetch('/api/history?limit=100');
    if(!r.ok) throw new Error('HTTP '+r.status);
    const data = await r.json();
    if(!data.runs.length){
      body.innerHTML = '<p class="hist-empty">No job plans have been exported yet.<br>'
        + '<span style="font-size:11px">Completed exports are recorded in '
        + esc(data.output_dir||'the output folder') + '</span></p>';
      return;
    }
    body.innerHTML = data.runs.map(run=>{
      const when = (run.completed_at||'').replace('T',' ').slice(0,16);
      const manuals = (run.manuals||[]).join(', ');
      const acts = run.available
        ? `<a href="/api/file/${esc(run.session)}/job_plans.zip">⬇ ZIP</a>
           <a href="/api/file/${esc(run.session)}/index.html" target="_blank">🔗 Index</a>`
        : `<span class="hist-gone" title="Removed from disk">no longer on disk</span>`;
      return `<div class="hist-row">
        <span class="hist-when">${esc(when)}</span>
        <span class="hist-vessel">${esc(run.vessel||'—')}
          <span class="hist-sub">${esc(manuals||'—')}</span></span>
        <span class="hist-jobs">${run.n_jobs} job${run.n_jobs!==1?'s':''}</span>
        <span class="hist-acts">${acts}</span>
      </div>`;
    }).join('');
  }catch(e){
    body.innerHTML = `<p class="hist-empty">Could not load history: ${esc(e.message)}</p>`;
  }
}
function closeHistory(){ $('#histModal').classList.remove('open'); }

/* ── new session ── */
$('#newBtn').onclick=()=>{ clearSessionState(); location.reload(); };
$('#histBtn').onclick=openHistory;
$('#darkBtn').onclick=toggleDark;

/* ── keyboard shortcuts ── */
document.addEventListener('keydown',e=>{
  // Enter on Step 1 = start extraction (when not inside a form field or button)
  if(e.key==='Enter' && !e.shiftKey && PHASE===1){
    if(e.target.matches('textarea,input,select,button')) return;
    const goBtn=$('#go'); if(goBtn&&!goBtn.disabled){ e.preventDefault(); goBtn.click(); }
  }
  // Escape = close any open edit / detail panels
  if(e.key==='Escape'){
    closeHistory();
    document.querySelectorAll('.jedit.open').forEach(el=>el.classList.remove('open'));
    document.querySelectorAll('.jdet.open').forEach(el=>el.classList.remove('open'));
  }
});

/* ── restore on load ── */
setMode('live');      // Live AI is the working mode; Demo is opt-in
tryRestoreSession();

// Top step labels are interactive: click to navigate across completed stages.
document.querySelectorAll('#phasebar .step').forEach((el, idx)=>{
  const n = idx + 1;
  el.setAttribute('title', `Go to step ${n}`);
  el.setAttribute('role', 'button');
  el.setAttribute('tabindex', '0');
  el.addEventListener('click', ()=>goToPhase(n));
  el.addEventListener('keydown', (e)=>{
    if(e.key === 'Enter' || e.key === ' '){
      e.preventDefault();
      goToPhase(n);
    }
  });
});

/* ── PDF preview — PDF.js canvas renderer ───────────────── */
/* pdf.js and mammoth are loaded from public CDNs. On an offline machine or
   behind a proxy that blocks them, `pdfjsLib` is undefined — touching it at the
   top level used to throw and abort the rest of this script, taking the
   page-reference click handler below down with it. Degrade instead. */
if(_HAS_PDFJS){
  pdfjsLib.GlobalWorkerOptions.workerSrc='https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js';
}
let _PDF=null,_PDFPage=1,_PDFRendering=false,_PDFQueued=null,_PDFUrl='',_PDFHighlight='';

async function openPdfModal(apiUrl,label,startPage,highlightText){
  if(!_HAS_PDFJS){
    toast('PDF viewer unavailable offline — opening in a new tab','warn');
    window.open(apiUrl,'_blank','noopener');
    return;
  }
  _PDFUrl=apiUrl;
  $('#pdfModalTitle').textContent=label||'';
  $('#pdfOpenTab').href=apiUrl;
  $('#pdfModal').classList.add('open');
  _PDFPage=Math.max(1,parseInt(startPage)||1);
  _PDF=null;_PDFRendering=false;_PDFQueued=null;_PDFHighlight=(highlightText||'').trim();
  const wrap=$('#pdfFrameWrap');
  wrap.innerHTML='<div style="height:100%;display:flex;align-items:center;justify-content:center;color:#9ab;font-size:13px">Loading PDF…</div>';
  try{
    const r=await fetch(apiUrl);
    if(!r.ok) throw new Error('Server returned '+r.status);
    const buf=await r.arrayBuffer();
    _PDF=await pdfjsLib.getDocument({data:buf}).promise;
    if(_PDFPage>_PDF.numPages)_PDFPage=1;
    _buildPdfViewer();
    await _pdfRender(_PDFPage);
  }catch(e){
    wrap.innerHTML='<div style="height:100%;display:flex;align-items:center;justify-content:center;color:#f87;font-size:13px;padding:20px;text-align:center">'+e.message+'</div>';
  }
}

function _buildPdfViewer(){
  $('#pdfFrameWrap').innerHTML=`
    <div style="display:flex;flex-direction:column;height:100%;min-height:0">
      <div style="display:flex;align-items:center;gap:10px;padding:6px 14px;background:#111320;flex-shrink:0;border-bottom:1px solid rgba(255,255,255,.1)">
        <button onclick="pdfNav(-1)" style="background:none;border:1px solid rgba(255,255,255,.25);color:#ccd;border-radius:5px;padding:2px 11px;cursor:pointer;font-size:15px;line-height:1.5">‹</button>
        <span id="pdfPgInfo" style="color:#ccd;font-size:12px;min-width:100px;text-align:center">—</span>
        <button onclick="pdfNav(1)"  style="background:none;border:1px solid rgba(255,255,255,.25);color:#ccd;border-radius:5px;padding:2px 11px;cursor:pointer;font-size:15px;line-height:1.5">›</button>
      </div>
      <div id="pdfScroll" style="flex:1;overflow-y:auto;display:flex;justify-content:center;align-items:flex-start;padding:16px;background:#606468;min-height:0">
        <div id="pdfCanvasWrap" style="position:relative;display:inline-block;box-shadow:0 4px 24px rgba(0,0,0,.5)">
          <canvas id="pdfCanvas" style="display:block"></canvas>
        </div>
      </div>
    </div>`;
}

async function _pdfRender(n){
  if(!_PDF)return;
  if(_PDFRendering){_PDFQueued=n;return;}
  _PDFRendering=true;
  try{
    const page=await _PDF.getPage(n);
    const scroll=$('#pdfScroll');
    const fitW=scroll?Math.max(scroll.clientWidth-32,300):600;
    const scale=Math.min(fitW/page.getViewport({scale:1}).width,2.5);
    const vp=page.getViewport({scale});
    const canvas=$('#pdfCanvas');
    canvas.width=vp.width;canvas.height=vp.height;
    await page.render({canvasContext:canvas.getContext('2d'),viewport:vp}).promise;
    const wrap=$('#pdfCanvasWrap');
    const old=wrap&&wrap.querySelector('.pdfTL');
    if(old)old.remove();
    if(wrap){
      const tl=document.createElement('div');
      tl.className='pdfTL';
      tl.style.cssText=`position:absolute;top:0;left:0;width:${vp.width}px;height:${vp.height}px;overflow:hidden;`;
      wrap.appendChild(tl);
      const tc=await page.getTextContent();
      /* Handle PDF.js 3.x API: renderTextLayer returns a TextLayer with .promise,
         or in some builds returns the promise directly. */
      const rl=pdfjsLib.renderTextLayer({textContent:tc,container:tl,viewport:vp,textDivs:[]});
      await (rl && typeof rl.then==='function' ? rl : (rl&&rl.promise ? rl.promise : Promise.resolve()));
      /* PDF.js 3.11 sizes the text layer via --scale-factor CSS variable.
         Set it now so span left/top percentages resolve to correct canvas pixels. */
      tl.style.setProperty('--scale-factor', vp.scale);
      /* Let the browser reflow with the corrected scale variable */
      await new Promise(r=>setTimeout(r,150));
      _hlLog('render done, highlight='+((_PDFHighlight||'(empty)').substring(0,60)));
      if(_PDFHighlight)_pdfHighlight(tl,_PDFHighlight,canvas);
    }
    const info=$('#pdfPgInfo');
    if(info)info.textContent=`Page ${n} of ${_PDF.numPages}`;
  }finally{
    _PDFRendering=false;
    if(_PDFQueued!==null){const q=_PDFQueued;_PDFQueued=null;_pdfRender(q);}
  }
}

/* Get canvas bounding box of a PDF.js text-layer span.
   PDF.js 3.x applies a scale transform on the .pdfTL container so span CSS left/top
   are in PDF user-space, not canvas pixels. getBoundingClientRect() returns the
   fully-transformed viewport position; subtracting the canvas rect gives canvas pixels.
   Call this only while scroll position is stable (no scrollTop change in the same frame). */
function _spanCanvasBox(el,canvas){
  const sr=el.getBoundingClientRect();
  const cr=canvas.getBoundingClientRect();
  const x=sr.left-cr.left;
  const y=sr.top-cr.top;
  const w=Math.max(sr.width,8);
  const h=Math.max(sr.height,4);
  /* discard if span maps outside the canvas — happens when PDF page is not rendered yet */
  if(x<-20||y<-20||x>cr.width+20||y>cr.height+20)return null;
  return {x,y,w,h};
}

/* Highlight-matching diagnostics. Off by default so the console stays clean for
   real errors; enable in DevTools with `localStorage.damen_pdf_debug = '1'`. */
function _hlLog(msg){
  try{ if(localStorage.getItem('damen_pdf_debug')) console.log('[pdf-hl] '+msg); }catch(e){}
}

function _pdfHighlight(tl,searchText,canvas){
  _hlLog('called, text[0..60]='+(searchText||'').substring(0,60));
  if(!searchText||!tl)return;
  function norm(s){
    return s
      .replace(/­/g,'')
      .replace(/[‐-―−]/g,'-')
      .replace(/['‘’ʼ]/g,"'")
      .replace(/[“”„‟]/g,'"')
      .replace(/[   ​]/g,' ')
      .replace(/\s+/g,' ').trim().toLowerCase();
  }
  const needle=norm(searchText);
  if(needle.length<4)return;

  const allSpans=Array.from(tl.querySelectorAll('span'));
  const items=allSpans.map(el=>({el,t:norm(el.textContent)})).filter(x=>x.t.length>0);
  if(!items.length){_hlLog('no spans in text layer');return;}
  _hlLog('spans:'+items.length+', needle[0..60]='+needle.substring(0,60));

  /* Haystack A: join spans with spaces; handles line-break hyphens */
  let haystackA='',posA=0;
  const startsA=[];
  for(let j=0;j<items.length;j++){
    const t=items[j].t;
    const nextT=j<items.length-1?items[j+1].t:'';
    const lineHyphen=t.length>=2&&t.endsWith('-')&&/[a-z]/.test(t[t.length-2])&&/^[a-z]/.test(nextT);
    startsA.push(posA);
    if(lineHyphen){const c=t.slice(0,-1);haystackA+=c;posA+=c.length;}
    else{haystackA+=t;posA+=t.length;if(j<items.length-1){haystackA+=' ';posA++;}}
  }
  /* Haystack B: no spaces (handles intra-word span splits) */
  let haystackB='';
  const startsB=[];
  for(let j=0;j<items.length;j++){startsB.push(haystackB.length);haystackB+=items[j].t;}

  function _search(haystack,starts,ndl){
    let idx=-1,matchLen=0;
    for(const len of [120,100,80,60,40,25,15,10]){
      const sub=ndl.substring(0,len);
      if(sub.length<4)break;
      idx=haystack.indexOf(sub);
      if(idx!==-1){matchLen=sub.length;break;}
    }
    if(idx===-1){
      for(let s=0;s<=ndl.length-10;s+=4){
        const chunk=ndl.substring(s,s+20);
        if(chunk.length<4)break;
        const found=haystack.indexOf(chunk);
        if(found!==-1){idx=found;matchLen=20;break;}
      }
    }
    if(idx===-1)return null;
    const matchEnd=idx+Math.max(matchLen,40);
    const matched=[];
    for(let j=0;j<items.length;j++){
      const sS=starts[j],sE=j<items.length-1?starts[j+1]:haystack.length;
      if(sE>idx&&sS<matchEnd)matched.push(items[j]);
    }
    return matched.length?{matched,idx}:null;
  }

  const needleNS=needle.replace(/\s+/g,'');
  let result=_search(haystackA,startsA,needle)||_search(haystackB,startsB,needleNS);

  /* Word-chunk fallback: try 4-word windows from needle */
  if(!result){
    const words=needle.split(/\s+/).filter(w=>w.length>2);
    for(let wi=0;wi+2<words.length;wi++){
      const chunk4=words.slice(wi,wi+4).join(' ');
      if(chunk4.length>=8){
        result=_search(haystackA,startsA,chunk4)||_search(haystackB,startsB,chunk4.replace(/\s+/g,''));
        if(result)break;
      }
    }
  }

  if(!result){
    _hlLog('NO MATCH. needle='+needle.substring(0,80));
    _hlLog('haystackA sample='+haystackA.substring(0,120));
    return;
  }
  _hlLog('matched '+result.matched.length+' spans');

  /* Mark spans (CSS fallback) and draw highlight boxes directly on the canvas
     using coordinates extracted from each span's CSS transform matrix.
     This ensures the highlight is at the correct visual position regardless of
     any PDF.js text-layer offset issues. */
  const ctx2d=canvas?canvas.getContext('2d'):null;
  let firstCanvasY=null;
  let firstCanvasX=null;
  for(const item of result.matched){
    item.el.classList.add('pdf-hl');
    if(ctx2d){
      const box=_spanCanvasBox(item.el,canvas);
      if(box){
        if(firstCanvasY===null){firstCanvasY=box.y;firstCanvasX=box.x;}
        ctx2d.save();
          ctx2d.fillStyle='rgba(255,210,0,0.05)';
          ctx2d.strokeStyle='rgba(200,80,0,0.10)';
          ctx2d.lineWidth=0.8;
        ctx2d.fillRect(box.x,box.y,box.w,box.h);
        ctx2d.strokeRect(box.x,box.y,box.w,box.h);
        ctx2d.restore();
      }
    }
  }

  /* Scroll so the first highlighted line is centred in the PDF scroll area.
     getBoundingClientRect gives current viewport positions, so:
     wrapOffsetInScroll = wrap.top - scroll.top + scroll.scrollTop  (= abs offset in scroll content) */
  const scroll=$('#pdfScroll');
  const wrap=$('#pdfCanvasWrap');
  if(firstCanvasY!==null&&scroll&&canvas&&wrap){
    setTimeout(()=>{
      const sr=scroll.getBoundingClientRect();
      const wr=wrap.getBoundingClientRect();
      const wrapInContent=wr.top-sr.top+scroll.scrollTop;
      scroll.scrollTop=Math.max(0,wrapInContent+firstCanvasY-scroll.clientHeight/2+20);
    },200);
  }else if(result.matched[0]){
    setTimeout(()=>result.matched[0].el.scrollIntoView({block:'center',behavior:'smooth'}),200);
  }
}

async function pdfNav(d){
  if(!_PDF)return;
  const n=_PDFPage+d;
  if(n<1||n>_PDF.numPages)return;
  _PDFPage=n;
  await _pdfRender(n);
}

function closePdfModal(){
  $('#pdfModal').classList.remove('open');
  $('#pdfFrameWrap').innerHTML='';
  _PDF=null;
}

document.addEventListener('click',function(e){
  const a=e.target.closest('a.page-ref');
  if(!a)return;
  e.preventDefault();
  const manual=a.dataset.manual||'';
  const pages=a.dataset.pages||'';
  const sid=a.dataset.sid||SID||'';
  const highlight=a.dataset.highlight||'';
  const firstPage=pages.split(/[-,\s]/)[0].trim()||'1';
  if(!sid||!manual)return;
  const apiUrl=`/api/manual/${sid}/${encodeURIComponent(manual)}`;
  const label=`${manual}  —  p.${pages||'?'}`;
  openPdfModal(apiUrl,label,firstPage,highlight);
});
