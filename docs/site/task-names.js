/* Presentation names only. Dataset keys, task IDs, URLs and netlist names stay literal. */
(()=>{'use strict';
 const analog={
  'class-d-halfbridge':'Class-D Half-Bridge',
  'programmable-current-mirror':'Programmable Current Mirror',
  'gmr-degen':'Constant-Gain GM-R Amplifier',
  'gmr-degenerated-diff':'Source-Degenerated GM-R Differential Amplifier',
  'bootstrap-driver':'Bootstrap Gate Driver',
  'ring-amp8':'Ring Amplifier (Gain 8)',
  'ldo-ota5':'PMOS LDO Regulator',
  'buf-ppsf-bs':'Bootstrapped Push-Pull Source Follower',
  'cml-div2':'CML Divide-by-2',
  'tia':'Optical Receiver TIA',
  'bandgap-reference':'Bandgap Reference',
  'beta-multiplier-reference':'Beta-Multiplier Reference',
  'cgm-amp':'Constant-gₘ Bias Differential Amplifier',
  'low-power-oscillator-2mhz':'Low-Power Oscillator (2 MHz)',
  'unregulated-charge-pump':'Unregulated Charge Pump',
  'two-stage-miller-opamp':'Two-Stage Miller Op Amp',
  'cascoded-two-stage-miller-opamp':'Cascoded Two-Stage Miller Op Amp',
  'l1-ldo-error-amplifier':'LDO Error Amplifier · L1',
  'regulated-charge-pump':'Regulated Charge Pump',
  'switched-capacitor-2to1-converter':'Switched-Capacitor Converter (2:1)',
  'analog-input-mux-8to1':'Analog Input MUX (8:1)',
  'high-psrr-bandgap':'High-PSRR Bandgap Reference',
  'l0-bootstrap-gate-driver':'Bootstrap Gate Driver · L0',
  'l1-bootstrap-track-hold-cell':'Bootstrapped Track-and-Hold · L1',
  'switched-resistor-dac-5bit':'Switched-Resistor DAC (5-Bit)',
  'current-starved-ring-vco':'Current-Starved Ring VCO',
  'complementary-folded-cascode-ab-opamp':'Complementary Folded-Cascode Class-AB Op Amp',
  'l1-gmc-core':'Gm-C Core · L1',
  'flash-adc-comp-sr':'Flash ADC Comparator and SR Latch',
  'fct-residue-amplifier-900msps':'FCT Residue Amplifier (900 MS/s)',
  'ahuja-compensated-ota':'Ahuja-Compensated OTA',
  'gilbert-mixer':'Gilbert Mixer',
  'bottom-plate-sampler':'Bottom-Plate Sampler',
  'sampling-feedback-ota':'Sampling-Feedback OTA',
  'fd-two-stage-miller-opamp':'Fully Differential Two-Stage Miller Op Amp',
  'telescopic-cascode-ota':'Telescopic Cascode OTA',
  'three-stage-nmc-ota':'Three-Stage NMC OTA',
  'capless-ldo-1v0-20ma':'Capacitorless LDO (1.0 V, 20 mA)',
  'low-power-line-driver':'Low-Power Class-AB Line Driver',
  'sar-adc':'StrongARM Comparator',
  'sar-comparator':'StrongARM Comparator',
  'ota-5t':'Five-Transistor OTA',
  'divide-by-2':'Divide-by-2 Frequency Divider',
  'flash-adc-3bit':'Flash ADC (3-Bit)',
  'pll-charge-pump':'PLL Charge Pump',
  'sar-adc-4bit-afe':'SAR ADC Analog Front End (4-Bit)',
  'folded-cascode-ota':'Folded-Cascode OTA'
 };
 const circuits={a21oi:'AOI21',a22oi:'AOI22',a22o:'AO22',o21ai:'OAI21',o22ai:'OAI22',and2:'AND2',or2:'OR2',nand2:'NAND2',nand4:'NAND4',nor2:'NOR2',nor3:'NOR3',xor2:'XOR2',xor3:'XOR3',xnor2:'XNOR2',inv:'INV',buf:'BUF',mux2:'MUX2',mux4:'MUX4',fa:'Full Adder',ha:'Half Adder',dfrbp:'DFRBP',dfrtp:'DFRTP',dlxtp:'DLXTP',ebufn:'EBUFN',sdfbbp:'SDFBBP',sdlclkp:'SDLCLKP',sedfxtp:'SEDFXTP',dlclkp:'DLCLKP'};
 function digital(value){
  const m=String(value).match(/^(?:sky130-)?(hd|hdll|hvl)-([a-z0-9]+?)([14])(?:-layout-tt-v\d+)?$/i);
  if(!m||!circuits[m[2].toLowerCase()])return value;
  return `${m[1].toUpperCase()} · ${circuits[m[2].toLowerCase()]} ×${m[3]}`;
 }
 function task(t){
  const id=t.id||t.task_id||t.name||'';
  const d=digital(id);if(d!==id)return d;
  if(id==='sky130-adb41-two-stage-miller-opamp-layout-v1')return analog['cascoded-two-stage-miller-opamp'];
  const a=id.match(/^sky130-adb\d+-(.+)-layout-v\d+$/i);
  if(a&&analog[a[1].toLowerCase()])return analog[a[1].toLowerCase()];
  return digital(t.name||id);
 }
 // Short labels on report/workbench surfaces; full machine IDs and file paths are excluded.
 function text(value){return String(value)
  .replace(/(?<![\w/.-])(hd|hdll|hvl)-([a-z0-9]+)(?![\w/.-])/gi,m=>digital(m))
  .replace(/(?<![\w/.-])adb(\d+)(?:[-_](l[01]))?(?![\w/.-])/gi,(_,n,l)=>l?l.toUpperCase():'')
  .replace(/恒\s*gm\s*/g,'恒跨导').replace(/\bstrongarm\b/gi,'StrongARM')
  .replace(/(\d)(MHz|GHz|dB|MS\/s)\b/g,'$1 $2');}
 const workbenchSlugs={adb03:'gmr-degen',adb04:'gmr-degenerated-diff',adb06:'ring-amp8',adb07:'ldo-ota5',adb08:'buf-ppsf-bs',adb09:'cml-div2',adb10:'tia',adb13:'cgm-amp',adb16:'two-stage-miller-opamp',adb22_l0:'l0-bootstrap-gate-driver',adb22_l1:'l1-bootstrap-track-hold-cell',adb39:'low-power-line-driver',adb41:'cascoded-two-stage-miller-opamp',adb42:'sar-comparator',adb44:'ota-5t'};
 function workbench(key){return analog[workbenchSlugs[key]]||null;}
 const featured=new Set(['sky130-hd-nand24-layout-tt-v1','sky130-hvl-nand21-layout-tt-v1','sky130-hdll-o21ai1-layout-tt-v1','sky130-hd-ebufn1-layout-tt-v1','sky130-hd-sdlclkp1-layout-tt-v1']);
 function galleryTasks(tasks,expanded=false){return tasks.filter(t=>!t.scored||expanded||featured.has(t.id));}
 window.ALB_TASK_NAMES={digital,task,text,workbench,galleryTasks};
 if(!document.documentElement.classList.contains('alb-portal'))return;
 const selectors='h1,h2,h3,h4,.cell-strip-title,select option,td:first-child,.task-name,.cell-name,.alb-library-table td>a';
 const skip='script,style,pre,textarea,svg,canvas,[contenteditable],a[download]';
 function label(el){
  if(el.closest(skip))return;
  const walker=document.createTreeWalker(el,NodeFilter.SHOW_TEXT);let node;
  while((node=walker.nextNode())){
   if(node.parentElement.closest(skip))continue;
   const before=node.nodeValue,after=text(before);if(after!==before){node.nodeValue=after;el.dataset.originalTaskLabel=before.trim();}
  }
 }
 function syncTask(){
  const select=document.querySelector('[data-product-select="task"]');if(!select)return;
  for(const option of select.options){const name=workbench(option.value);if(name&&option.textContent!==name){option.dataset.originalTaskLabel=option.textContent;option.textContent=name;}}
  const active=document.querySelector('[data-task-switch].active');
  const heading=document.getElementById('banner-task-title');
  const name=workbench(active?.dataset.taskSwitch||select.value);
  if(heading&&name){const raw=heading.textContent,at=raw.indexOf(' · 题包');const next=name+(at>=0?raw.slice(at):'');if(raw!==next){heading.dataset.originalTaskLabel=raw;heading.textContent=next;}}
  for(const button of document.querySelectorAll('[data-task-switch]')){
   const name=workbench(button.dataset.taskSwitch);if(!name)continue;
   const n=[...button.childNodes].find(n=>n.nodeType===3&&n.nodeValue.trim());if(n&&n.nodeValue.trim()!==name){button.dataset.originalTaskLabel=button.textContent.trim();n.nodeValue=name+' ';}
  }
 }
 // Inspect added label nodes only; viewer geometry and canvas updates are never walked.
 function inspect(node){if(node.nodeType===3){const el=node.parentElement?.closest(selectors);if(el)label(el);return;}if(node.nodeType!==1||node.closest(skip))return;if(node.matches(selectors))label(node);for(const el of node.querySelectorAll(selectors))label(el);}
 inspect(document.body);syncTask();
 const pending=new Set();let frame=false;
 new MutationObserver(records=>{
  for(const r of records){if(r.type==='characterData')pending.add(r.target);else for(const n of r.addedNodes)pending.add(n);}
  if(frame||!pending.size)return;frame=true;
  requestAnimationFrame(()=>{frame=false;for(const n of pending)if(n.isConnected)inspect(n);pending.clear();syncTask();});
 }).observe(document.body,{childList:true,subtree:true,characterData:true});
})();
