// Candidate previews never enter the admitted task or trial collections.
(()=>{'use strict';
// Circuit-function summaries follow the public instruction for each task.
const CIRCUIT_FUNCTIONS={
  "sky130-adb03-gmr-degen-layout-v1": "A source-degenerated differential GM-R amplifier designed to maintain a nearly constant voltage gain.",
  "sky130-adb04-gmr-degenerated-diff-layout-v1": "A current-biased differential GM-R amplifier that uses source degeneration to set gain and improve linearity.",
  "sky130-adb06-ring-amp8-layout-v1": "A three-stage ring amplifier that amplifies sampled differential signals with a closed-loop gain of eight.",
  "sky130-adb07-ldo-ota5-layout-v1": "A PMOS-pass low-dropout regulator that uses feedback to maintain a 1.2 V output as supply and load change.",
  "sky130-adb08-buf-ppsf-bs-layout-v1": "A differential push-pull source-follower buffer that drives capacitive loads while isolating the signal source.",
  "sky130-adb09-cml-div2-layout-v1": "A static current-mode logic divider that produces differential outputs at half the input clock frequency.",
  "sky130-adb10-tia-layout-v1": "An optical-receiver transimpedance amplifier that converts small input currents into an amplified output voltage.",
  "sky130-adb13-cgm-amp-layout-v1": "A differential amplifier designed to preserve voltage gain across changes in process, supply and temperature.",
  "sky130-adb16-two-stage-miller-opamp-layout-v1": "A two-stage operational amplifier that uses Miller compensation for stable voltage amplification in feedback circuits.",
  "sky130-adb22-l0-bootstrap-gate-driver-layout-v1": "A differential bootstrap gate driver that controls sampling switches to keep their gate overdrive nearly constant.",
  "sky130-adb22-l1-bootstrap-track-hold-cell-layout-v1": "A differential bootstrap track-and-hold cell that samples an analog input and holds its value between clock phases.",
  "sky130-adb24-current-starved-ring-vco-layout-v1": "A current-starved ring oscillator that converts a control voltage into a tunable clock frequency.",
  "sky130-adb25-complementary-folded-cascode-ab-opamp-layout-v1": "A complementary rail-to-rail operational amplifier with a Class-AB output stage for wide-range signal amplification.",
  "sky130-adb30-gilbert-mixer-layout-v1": "A Gilbert-cell mixer that translates a 2.4 GHz RF signal to a lower intermediate frequency using a local oscillator.",
  "sky130-adb33-sampling-feedback-ota-layout-v1": "A fully differential OTA for unity-gain sampling feedback, with an emphasis on accurate settling and low noise.",
  "sky130-adb34-sampling-feedback-ota-layout-v1": "A fully differential OTA for gain-eight sampling feedback, with an emphasis on fast settling into capacitive loads.",
  "sky130-adb39-low-power-line-driver-layout-v1": "A low-power line driver that buffers analog signals into a resistive line with capacitive loading.",
  "sky130-adb41-two-stage-miller-opamp-layout-v1": "A current-biased two-stage operational amplifier that uses Miller compensation for stable, low-noise feedback amplification.",
  "sky130-adb42-sar-adc-layout-v1": "A dynamic StrongARM comparator that resolves differential input voltages at the active clock edge.",
  "sky130-adb44-ota-5t-layout-v1": "A current-biased five-transistor OTA that converts a differential input into a single-ended amplified output.",
  "sky130-adb46-flash-adc-3bit-layout-v1": "A three-bit Flash ADC that uses parallel threshold comparisons to convert analog inputs into eight output codes.",
  "sky130-adb27-flash-adc-comp-sr-layout-v1": "A dynamic StrongARM comparator and SR latch that resolve and retain a threshold decision inside a Flash ADC.",
  "sky130-adb28-fct-residue-amplifier-900msps-layout-v1": "A floating-capacitor-transfer residue amplifier that amplifies sampled differential residue signals for high-speed conversion.",
  "sky130-adb18-regulated-charge-pump-layout-v1": "A charge pump with closed-loop feedback that regulates its boosted output to 1.3 times the supply voltage.",
  "sky130-adb36-telescopic-cascode-ota-layout-v1": "A fully differential telescopic-cascode OTA that provides voltage gain with cascoded devices and common-mode control.",
  "sky130-adb21-high-psrr-bandgap-layout-v1": "A bandgap reference that combines BJT and resistor behavior to reduce temperature drift and reject supply disturbances.",
  "sky130-adb23-switched-resistor-dac-5bit-layout-v1": "A five-bit switched-resistor DAC that converts a digital input code into one of 32 analog output levels.",
  "sky130-adb45-divide-by-2-layout-v1": "A transmission-gate master-slave flip-flop configured to divide a 1 GHz input clock by two.",
  "sky130-adb02-programmable-current-mirror-layout-v1": "A programmable current sink that combines constant and temperature-proportional reference currents under two-bit control.",
  "sky130-adb11-bandgap-reference-layout-v1": "A first-order bandgap core that generates a temperature-compensated voltage reference for high-impedance loads.",
  "sky130-adb12-beta-multiplier-reference-layout-v1": "A beta-multiplier reference that generates a self-biased current for other analog circuit blocks.",
  "sky130-adb14-low-power-oscillator-2mhz-layout-v1": "A low-power oscillator that generates a nominal 2 MHz clock for timing and control.",
  "sky130-adb15-unregulated-charge-pump-layout-v1": "A clock-driven charge pump that transfers charge to generate a boosted, unregulated output voltage.",
  "sky130-adb19-switched-capacitor-2to1-converter-layout-v1": "A two-phase switched-capacitor converter that transfers charge between flying capacitors to step the supply down by two.",
  "sky130-adb20-analog-input-mux-8to1-layout-v1": "An analog multiplexer that routes one of eight input signals to a common output under three-bit control.",
  "sky130-adb29-ahuja-compensated-ota-layout-v1": "A two-stage OTA with Ahuja compensation designed to remain stable across a ten-to-one capacitive-load range.",
  "sky130-adb37-three-stage-nmc-ota-layout-v1": "A three-stage amplifier that uses nested Miller compensation to drive a large 200 pF capacitive load.",
  "sky130-adb47-pll-charge-pump-layout-v1": "A PLL charge pump that turns UP and DN commands into matched source and sink currents for a loop filter.",
  "sky130-adb48-sar-adc-4bit-afe-layout-v1": "A differential SAR ADC front-end core combining sampling, capacitive conversion and comparison for four-bit conversion.",
  "sky130-adb50-folded-cascode-ota-layout-v1": "A gain-boosted folded-cascode OTA that increases voltage gain for precision feedback amplification.",
  "sky130-adb38-capless-ldo-1v0-20ma-layout-v1": "A low-dropout regulator that uses an on-chip feedback divider to maintain a 1.0 V output for loads up to 20 mA.",
  "sky130-adb05-bootstrap-driver-layout-v1": "A bootstrap gate driver that controls the high-side and low-side NMOS switches of a half-bridge power stage.",
  "sky130-adb01-class-d-halfbridge-layout-v1": "A Class-D half-bridge power stage that switches current into a resonant load for efficient power delivery.",
  "sky130-adb35-fd-two-stage-miller-opamp-layout-v1": "A fully differential two-stage operational amplifier that amplifies differential signals while controlling output common mode.",
  "sky130-adb31-bottom-plate-sampler-layout-v1": "A differential bottom-plate sampler that acquires and holds analog inputs using a phased sampling sequence.",
  "sky130-adb26-l1-gmc-core-layout-v1": "A differential transconductor core that converts input voltage to output current in an OTA-C biquad filter.",
  "sky130-adb17-l1-ldo-error-amplifier-layout-v1": "An error-amplifier core that compares feedback with a reference to control an NMOS-pass low-dropout regulator."
};
// Keep source identities intact; only the public labels omit catalog prefixes.
function displayTask(task){
 if(!task)return task;
 return {...task,name:window.ALB_TASK_NAMES.task(task),
  description:CIRCUIT_FUNCTIONS[task.id]||task.description.replace(/\bADB\s+slot\s+\d+(?:L\d+)?\b/gi,'this circuit')};
}
const candidates=window.ALB_CANDIDATES?.tasks||[];
const byId=id=>candidates.find(t=>t.id===id);
// Only declared human provenance receives priority; geometry alone is not authorship.
const hasHumanReference=t=>t.geometry_status==='available'&&['human_ref','human_ref_hybrid_passive','human_reference'].includes(t.contract?.reference_layout_source);
function orderedTasks(){
 const rank=t=>hasHumanReference(t)?0:t.geometry_status==='available'?1:2;
 const measured=new Set((window.ALB_CURRENT_ANALOG_EVALUATION?.runs||[]).map(r=>r.task));
 return [...publishedAnalogTasks()].sort((a,b)=>Number(measured.has(b.id))-Number(measured.has(a.id))||rank(a)-rank(b));
}
const escape=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const number=v=>Number.isFinite(v)?v.toLocaleString('en-US',{maximumFractionDigits:3}):'—';
const cache=new Map();
function loadPart(part){return new Promise((resolve,reject)=>{
 if(!/^docs\/site\/candidates\/sky130-[\w.-]+\.js$/.test(part.file)){reject(new Error('Invalid geometry asset'));return;}
 const script=document.createElement('script');let timer;
 const done=error=>{clearTimeout(timer);script.remove();if(error)reject(error);else {const value=window.ALB_CANDIDATE_PARTS?.[part.key];typeof value==='string'?resolve(value):reject(new Error('Missing geometry part'));}};
 script.src=part.file;script.onload=()=>done();script.onerror=()=>done(new Error('Cannot load candidate geometry'));timer=setTimeout(()=>done(new Error('Candidate geometry timed out')),15000);document.head.append(script);
});}
async function loadGeometry(task){
 if(task.geometry_status!=='available')throw new Error('Reference GDS not available in this package');
 const key=task.id+':'+task.gds_sha256;
 if(!cache.has(key)){const p=Promise.all(task.geometry_parts.map(loadPart)).then(parts=>JSON.parse(parts.join('')));cache.set(key,p);p.catch(()=>cache.delete(key));}
 const data=await cache.get(key);
 if(data.task!==task.id||data.gds_sha256!==task.gds_sha256||data.geometry?.cell?.name.toLowerCase()!==(task.gds_top||task.top).toLowerCase())throw new Error('Candidate geometry identity mismatch');
 return data.geometry;
}
function releaseGeometry(task){
 cache.delete(task.id+':'+task.gds_sha256);
 for(const part of task.geometry_parts||[])if(window.ALB_CANDIDATE_PARTS)delete window.ALB_CANDIDATE_PARTS[part.key];
}
function layout(task,geometry){
 for(const layer of geometry.cell.layers)if(!LAYERS.some(l=>l.gds===layer.id)){
  const [,dt]=layer.id.split('/').map(Number);LAYERS.push({id:layer.id,gds:layer.id,name:layer.id,color:'#7a9cab',pat:'dots',off:dt!==20});LAYER_INDEX[layer.id]=LAYERS.length-1;
 }
 return layoutFromGeometry({...task,geometry},task.reference_area_um2);
}
function row(t){t=displayTask(t);return `<a class="task-row candidate-card" href="#/candidate/${escape(t.id)}">
 <div class="ts" aria-hidden="true">${t.netlist?window.ALB_RNL_VIEWER.rnlThumbnail(t,{dark:true}):'<div class="candidate-blank">Schematic preview unavailable<br>Netlist available in details</div>'}</div>
 <div class="tm"><div class="meta"><span class="st ${t.frozen_source?'st-pass':'st-draft'}">${t.frozen_source?'Frozen evaluation · Ready':'Preview · Not admitted'}</span><span class="chip">${t.frozen_source?`Commit ${escape(t.frozen_source.commit.slice(0,8))}`:t.pr?`PR #${t.pr.number}`:"Local draft"}</span><span class="chip">v${escape(t.version)}</span></div><h3>${escape(t.name)}</h3><p>${escape(t.description)}</p>
 <div class="kv"><div><b>${number(t.rnl?.leaf_devices??t.rnl?.devices)}</b>${t.rnl?.hierarchy_levels?'Leaf devices':'Netlist devices'}</div><div><b>${number(t.ports.length)}</b>Ports</div><div><b>${number(t.reference_area_um2)} µm²</b>Package reference area</div><div><b>${t.geometry_status==='available'?'Available':'Not provided'}</b>Reference GDS</div></div></div>
 <div class="tl" data-candidate-geometry="${escape(t.id)}">${t.geometry_status==='available'?'<canvas aria-label="reference layout"></canvas>':'<div class="candidate-blank">Reference GDS not provided</div>'}</div></a>`;}
function section({embedded=false,limit=Infinity}={}){
 const visible=orderedTasks().slice(0,limit);
 if(!candidates.length)return '';
 if(embedded)return `<div class="candidate-rows">${visible.map(row).join('')}</div>`;
 const summary=`${publishedAnalogTasks().length} selected analog block layout tasks`;
 const content=`<div class="candidate-rows">${visible.map(row).join('')}</div>`;
 return `<section class="sec" id="analog-blocks"><div class="sec-head"><div><h2>Analog Block Layout</h2><p class="lede">${summary}. Reference layouts and public instructions. Completed What results appear in the main leaderboard.</p></div></div>${content}</section>`;
}
function mountCards(root,{register=true}={}){
 const nodes=root.querySelectorAll('[data-candidate-geometry]');
 const paint=node=>{const t=byId(node.dataset.candidateGeometry),canvas=node.querySelector('canvas');if(!canvas||!t)return;
  loadGeometry(t).then(g=>{if(node.isConnected!==false)renderThumb(canvas,layout(t,g),{pad:.06});}).catch(()=>{if(node.isConnected!==false)node.innerHTML='<div class="candidate-blank">Reference preview unavailable</div>';});};
 if(typeof IntersectionObserver==='undefined'){nodes.forEach(paint);return;}
 const observer=new IntersectionObserver(entries=>{for(const e of entries)if(e.isIntersecting){observer.unobserve(e.target);paint(e.target);}},{rootMargin:'200px'});
 nodes.forEach(node=>observer.observe(node));const view={destroy:()=>observer.disconnect()};if(register)VIEWS.push(view);return view;
}
function view(id){const t=displayTask(byId(id));if(!t)return viewMissing();
 app.innerHTML=`<div class="wrap page candidate-detail"><nav class="crumbs"><a href="#/tasks">Tasks</a><span>/</span><span>Analog Block Layout</span></nav><h1 class="h1">${escape(t.name)}</h1>
 <div class="meta candidate-meta"><span class="st ${t.frozen_source?'st-pass':'st-draft'}">${t.frozen_source?'Frozen evaluation · Ready':'Preview · Not admitted'}</span><span class="chip">v${escape(t.version)}</span>${t.geometry_status==='available'?`<a class="btn btn-sm" href="#/compare?task=${escape(t.id)}">Compare</a>`:''}</div>
 <section class="sec"><div class="sec-head"><h2>RNL schematic and reference layout</h2></div><div id="candidate-bench"><p class="muted">Loading reference view…</p></div></section>
 <section class="sec"><div class="sec-head"><h2>Public task instructions</h2></div><div class="panel panel-pad" id="task-instruction" data-package="${escape(t.id)}"><p class="muted">Loading task instructions…</p></div></section></div>`;
 window.ALB_PACKAGE_VIEW.mountInstruction(document.querySelector('#task-instruction'),t);
 const host=document.querySelector('#candidate-bench'),task={...t,short:t.name};
 const schematicOnly=()=>{
  host.innerHTML='<div class="bench"><div class="bench-body tall"><div class="schem"></div><div class="candidate-blank">Reference GDS not provided in this package</div></div></div>';
  const sch=host.querySelector('.schem'),selection=window.ALB_PROBE.createSelection(h=>schHighlight(sch,h));
  const bench={sch,view:{o:{},destroy(){}},...selection};window.ALB_RNL_VIEWER.mountReadOnlyRnl(bench,task,{compact:true,dark:true});VIEWS.push(bench.view);
 };
 if(t.geometry_status!=='available'){schematicOnly();return;}
 loadGeometry(t).then(g=>{if(host.isConnected===false)return;mountBench(host,task,layout(t,g),{title:t.top,tall:true,crossProbe:true,subtitle:t.frozen_source?'Frozen evaluation package · reference geometry':'Candidate preview · reference geometry'});}).catch(error=>{if(host.isConnected!==false)host.textContent='Reference preview unavailable: '+error.message;});
}
window.ALB_CANDIDATE_VIEW={displayTask,section,mountCards,view,loadGeometry,releaseGeometry,layout,row,orderedTasks,hasHumanReference};
})();
