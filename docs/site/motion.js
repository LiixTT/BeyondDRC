/* Site motion. Automatic homepage cross-probing uses real, source-bound IDs. */
(()=>{'use strict';
function createBackdrop(page=false){
 const background=document.createElement('div');background.className='motion-backdrop'+(page?' page-backdrop':'');background.setAttribute('aria-hidden','true');
 background.innerHTML='<i class="motion-orb"></i><i class="motion-orb"></i><i class="motion-orb"></i>';
 return background;
}
function mount(root,{heroTask}={}){
 if(!root)return {attachBench(){},destroy(){}};
 const hero=root.querySelector('.hero');if(!hero)return {attachBench(){},destroy(){}};
 const media=window.matchMedia('(prefers-reduced-motion: reduce)');
 let paused=media.matches,disposed=false,inView=true,demoVisible=typeof IntersectionObserver!=='function',timer=null,raf=null,bench=null,phase=0,attempts=0,manual=false,completed=false,demoActive=false;
 const cleanups=[];
 const listen=(target,type,fn,options)=>{target.addEventListener(type,fn,options);cleanups.push(()=>target.removeEventListener(type,fn,options));};
 const background=createBackdrop();
 hero.prepend(background);
 const deviceIds=new Set((heroTask?.netlist||'').split('\n').filter(l=>/^\s*[MXRC]/i.test(l)).map(l=>l.trim().split(/\s+/)[0].toLowerCase()));
 const phases=[['Input pair',['XM1','XM2']],['Active load',['XM3','XM4']],['Bias branch',['XM5','XM6']]]
  .filter(([,ids])=>ids.every(id=>deviceIds.has(id.toLowerCase()))).map(([name,ids])=>({name,target:{items:ids.map(dev=>({dev}))}}));
 const output=heroTask?.ports?.find(n=>n.toLowerCase()==='vout');if(output)phases.push({name:'Output net',target:{net:output}});
 const runnable=()=>!disposed&&!paused&&!media.matches&&!document.hidden&&inView;
 const demoRunnable=()=>runnable()&&demoVisible;
 const ready=()=>bench?.view.mapping&&bench.sch.dataset.rnlState==='ready';
 function clearDemo(){if(demoActive){demoActive=false;bench?.hover(null);}}
 function stop(){clearTimeout(timer);timer=null;clearDemo();}
 function queue(delay=250){
  clearTimeout(timer);timer=null;
  if(demoRunnable()&&bench&&!manual&&!completed&&phases.length)timer=setTimeout(tick,delay);
 }
 function showPhase(){
  const next=phases[phase++];demoActive=true;bench.hover(next.target);
 }
 function tick(){
  timer=null;if(!demoRunnable()||manual||completed)return;
  if(!ready()){
   if(++attempts<40)queue(500);else completed=true;
   return;
  }
  if(bench.getSelection?.()){takeControl();return;}
  if(phase>=phases.length){completed=true;clearDemo();return;}
  showPhase();queue(750);
 }
 function takeControl(){manual=true;stop();}
 function unavailable(){if(disposed)return;completed=true;stop();}
 function sync(){
  root.classList.toggle('motion-paused',paused);root.classList.toggle('motion-suspended',document.hidden||!inView);
  if(!demoRunnable()){
   stop();if(raf!==null){cancelAnimationFrame(raf);raf=null;}
  }else queue();
 }
 const changed=()=>{paused=media.matches;sync();};media.addEventListener?.('change',changed);cleanups.push(()=>media.removeEventListener?.('change',changed));
 listen(document,'visibilitychange',sync);
 listen(hero,'pointermove',event=>{
  if(!runnable()||event.pointerType==='touch'||raf!==null)return;
  const box=hero.getBoundingClientRect(),x=((event.clientX-box.left)/box.width-.5)*24,y=((event.clientY-box.top)/box.height-.5)*16;
  raf=requestAnimationFrame(()=>{raf=null;if(runnable()){hero.style.setProperty('--motion-x',x+'px');hero.style.setProperty('--motion-y',y+'px');}});
 });
 listen(hero,'pointerleave',()=>{hero.style.setProperty('--motion-x','0px');hero.style.setProperty('--motion-y','0px');});
 let visibility=null;
 if(typeof IntersectionObserver==='function'){
  visibility=new IntersectionObserver(entries=>{for(const e of entries){if(e.target===hero)inView=e.isIntersecting;else demoVisible=e.isIntersecting&&(e.intersectionRatio??1)>=.3;}sync();},{threshold:[0,.3]});visibility.observe(hero);
 }
 sync();
 return {
  unavailable,
  attachBench(value){
   if(disposed)return;bench=value;
   const container=root.querySelector('#hero-bench');
   visibility?.observe(container);
   // Hovering, keyboard focus or a touch gives the visitor permanent ownership for this visit.
   for(const event of ['pointerenter','pointerdown','wheel','focusin','keydown'])listen(container,event,takeControl,{capture:true,passive:event==='wheel'});
   if(container.matches?.(':hover'))takeControl();
   sync();
  },
  destroy(){
   disposed=true;stop();if(raf!==null)cancelAnimationFrame(raf);
   visibility?.disconnect();cleanups.forEach(f=>f());background.remove();
   root.classList.remove('motion-paused','motion-suspended');
  }
 };
}
function mountPage(root){
 if(!root)return {destroy(){}};
 const media=window.matchMedia('(prefers-reduced-motion: reduce)'),items=new Set(),revealed=new WeakSet();
 const selector='.h1, .sec-head, .task-row, .cell, .chart, .panel-pad, .gallery-row, .home-team, .verdict, #lb tr.row';
 let disposed=false,paused=media.matches,io=null,mutations=null,scanFrame=null;
 root.classList.add('page-motion');const home=Boolean(root.querySelector('.home-motion'));root.classList.toggle('page-motion-home',home);
 const background=home?null:createBackdrop(true);if(background)root.prepend(background);
 const enabled=()=>!paused&&!document.hidden;
 function reveal(el){revealed.add(el);el.classList.add('is-visible');io?.unobserve(el);}
 function scan(){
  scanFrame=null;if(disposed)return;
  if(background&&!root.contains(background))root.prepend(background);
  for(const el of items)if(!root.contains(el)){io?.unobserve(el);items.delete(el);}
  for(const el of root.querySelectorAll(selector)){
   if(items.has(el)||el.closest('.rnl-host, .lvh, .gallery-card'))continue;
   // Animate each content block once, not every nested child of that block.
   if(el.parentElement?.closest('.task-row, .cell, .gallery-row, .panel-pad'))continue;
   items.add(el);el.style.setProperty('--reveal-delay',(items.size-1)%4*90+'ms');
   if(paused||!io)reveal(el);else {el.classList.add('motion-item');io.observe(el);}
  }
 }
 const requestScan=()=>{if(scanFrame===null)scanFrame=requestAnimationFrame(scan);};
 if(typeof IntersectionObserver==='function')io=new IntersectionObserver(entries=>{
  for(const e of entries){
   if(e.target===background){background.classList.toggle('backdrop-offscreen',!e.isIntersecting);continue;}
   if(e.isIntersecting&&enabled())reveal(e.target);
  }
 },{threshold:.04,rootMargin:'0px 0px 36px 0px'});
 if(background)io?.observe(background);
 function sync(){
  root.classList.toggle('page-motion-paused',paused);root.classList.toggle('page-motion-hidden',Boolean(document.hidden));
  for(const el of items){if(paused)reveal(el);else if(!revealed.has(el)){io?.unobserve(el);io?.observe(el);}}
 }
 const onMedia=()=>{paused=media.matches;sync();},onVisibility=()=>sync();
 const onFocus=e=>{const el=e.target.closest('.motion-item');if(el)reveal(el);};
 media.addEventListener?.('change',onMedia);document.addEventListener('visibilitychange',onVisibility);root.addEventListener('focusin',onFocus);
 if(typeof MutationObserver==='function'){mutations=new MutationObserver(records=>{if(records.some(r=>r.addedNodes.length||r.removedNodes.length))requestScan();});mutations.observe(root,{childList:true,subtree:true});}
 scan();sync();
 return {destroy(){
  disposed=true;io?.disconnect();mutations?.disconnect();if(scanFrame!==null)cancelAnimationFrame(scanFrame);
  media.removeEventListener?.('change',onMedia);document.removeEventListener('visibilitychange',onVisibility);root.removeEventListener('focusin',onFocus);background?.remove();
  for(const el of items)el.classList.remove('motion-item','is-visible');items.clear();root.classList.remove('page-motion','page-motion-home','page-motion-paused','page-motion-hidden');
 }};
}
window.ALB_MOTION={mount,mountPage};
})();
