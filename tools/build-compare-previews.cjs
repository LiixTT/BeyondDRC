#!/usr/bin/env node
// Serve the website locally, then freeze its existing renderer as PNG assets.
// Usage: NODE_PATH=<directory containing playwright and sharp> node tools/build-compare-previews.cjs [base URL] [--rnl-only]
const fs=require('node:fs'),path=require('node:path'),crypto=require('node:crypto');
const {chromium}=require('playwright'),sharp=require('sharp');
const root=path.resolve(__dirname,'..'),out=path.join(root,'docs/site/compare-previews');
(async()=>{
 const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
 try{
  const page=await browser.newPage({viewport:{width:1600,height:1200},deviceScaleFactor:1});
  await page.goto((process.argv[2]||'http://127.0.0.1:8768/')+'#/method');
  await page.waitForFunction(()=>typeof RUNS!=='undefined'&&typeof compareCandidates==='function');
  const items=await page.evaluate(()=>[...SCORED,...compareCandidates({all:true})].filter(t=>t.geometry||t.geometry_status==='available').flatMap(t=>[{key:'ref:'+t.id,task:t.id,kind:'ref',gds:t.gds_sha256},{key:'rnl:'+t.id,task:t.id,kind:'rnl',netlist:t.netlist_sha256,netlistText:t.netlist}]).concat(RUNS.filter(r=>(r.geometry||r.geometry_assets?.length)&&r.variant==='general').map(r=>({key:'run:'+r.id,task:r.task,kind:'run',id:r.id,gds:r.gds_sha256}))));
  const previous=JSON.parse(fs.readFileSync(path.join(root,'docs/site/compare-previews.js'),'utf8').replace(/^window.ALB_COMPARE_PREVIEWS = /,'').replace(/;\s*$/,''));
  const manifest={theme:'dark-contrast-v1',rnlTheme:'bright-v2',schema:'analog-layout.compare-png.v1',renderer:'website geometry / high-contrast dark RNL SVG, frozen to PNG',entries:{}};
  fs.mkdirSync(out,{recursive:true});
  for(const [i,item] of items.entries()){
   if(process.argv.includes('--rnl-only')&&item.kind!=='rnl'){if(!previous.entries[item.key])throw Error('Missing existing layout preview '+item.key);manifest.entries[item.key]=previous.entries[item.key];continue;}
   if(item.kind==='rnl'){item.netlist=crypto.createHash('sha256').update(item.netlistText).digest('hex');delete item.netlistText;}
   const name=crypto.createHash('sha256').update((item.kind==='rnl'?'dark-rnl-bright-v2:':'dark-contrast-v1:')+item.key+':'+(item.gds||item.netlist)).digest('hex').slice(0,24);
   let png,thumbnail,meta;
   if(item.kind==='rnl'){
    await page.evaluate(({task})=>{let t=taskById(task)||compareCandidates({all:true}).find(t=>t.id===task);document.querySelector('#png-export')?.remove();let host=document.createElement('div');host.id='png-export';host.style.cssText='position:fixed;inset:0 auto auto 0;width:1400px;height:1000px;background:#000000;z-index:99999';host.innerHTML=window.ALB_RNL_VIEWER.rnlThumbnail(t,{dark:true});document.body.append(host);},item);
    await page.waitForFunction(()=>document.querySelector('#png-export [data-rnl-state="ready"]'),{},{timeout:60000});
    await page.evaluate(()=>{const svg=document.querySelector('#png-export svg');svg.style.cssText='width:1400px;height:1000px;display:block';
     // Thicker vector strokes survive thumbnail downsampling; lift colored text
     // and wires against black without changing their hue or source geometry.
     const marks=[...svg.querySelectorAll('path,line,polyline,polygon,rect,circle,ellipse,text,tspan')].filter(e=>!e.closest('.backdrop'));
     const styles=marks.map(e=>{const c=getComputedStyle(e);return {e,stroke:c.stroke,fill:c.fill,width:parseFloat(c.strokeWidth)};});
     const lift=c=>c.replace(/^rgb\((\d+),\s*(\d+),\s*(\d+)\)$/,(_,r,g,b)=>'rgb('+[r,g,b].map(v=>Math.round(Number(v)*.45+255*.55)).join(',')+')');
     for(const {e,stroke,fill,width} of styles){if(stroke!=='none'){e.style.stroke=lift(stroke);const m=e.getScreenCTM();e.style.vectorEffect='non-scaling-stroke';e.style.strokeWidth=Math.max(4,width*Math.hypot(m.a,m.b)*2)+'px';}if(fill!=='none')e.style.fill=lift(fill);if(['text','tspan'].includes(e.localName))e.style.fontWeight='600';}
});
    png=await page.locator('#png-export').screenshot();meta={kind:'rnl',netlist_sha256:item.netlist};
    // Render thumbnails directly from vectors. Downscaling a large PNG dims
    // subpixel wires; a minimum 1.4 px stroke keeps the gallery readable.
    await page.evaluate(()=>{const host=document.querySelector('#png-export'),svg=host.querySelector('svg');host.style.width='420px';host.style.height='300px';svg.style.width='420px';svg.style.height='300px';for(const e of svg.querySelectorAll('[style]'))if(e.style.vectorEffect==='non-scaling-stroke')e.style.strokeWidth=Math.max(1.4,parseFloat(e.style.strokeWidth)*.3)+'px';});
    thumbnail=await page.locator('#png-export').screenshot();
    await page.evaluate(()=>document.querySelector('#png-export').remove());
   }else{
    const result=await page.evaluate(async item=>{
     let source,L;
     if(item.kind==='run'){
      source=runById(item.id);if(!source.geometry&&source.geometry_assets?.length){await loadRunGeometry(source);}
      L=runLayout(source);
     }else{source=taskById(item.task)||compareCandidates({all:true}).find(t=>t.id===item.task);if(!source.geometry){source.geometry=await window.ALB_CANDIDATE_VIEW.loadGeometry(source);window.ALB_CANDIDATE_VIEW.layout(source,source.geometry);}L=refLayout(source);}
     if(!L)throw Error('Missing geometry '+item.key);
     // Preserve the dark palette's layer hues, lifting midtones and fine strokes.
     // Export-only settings leave interactive viewers unchanged.
     const colors=LAYERS.map(l=>l.color),canvas=document.createElement('canvas');
     try{LAYERS.forEach(l=>{l.color='#'+[1,3,5].map(i=>Math.round(parseInt(l.color.slice(i,i+2),16)*.78+255*.22).toString(16).padStart(2,'0')).join('');});renderThumb(canvas,L,{w:1400,h:1000,vis:DEFAULT_VIS(),background:'#000000',lineWidth:2,minAlpha:.85});}
     finally{LAYERS.forEach((l,i)=>{l.color=colors[i];});}
     return {data:canvas.toDataURL('image/png').split(',')[1],bbox:L.bbox,w_um:L.w,h_um:L.h,px_per_um:fitView(L,1400,1000,.07).s,gds_sha256:source.gds_sha256};
    },item);
    png=Buffer.from(result.data,'base64');delete result.data;meta={kind:item.kind,...result};
   }
   await sharp(png).png({compressionLevel:9}).toFile(path.join(out,name+'.png'));
   await sharp(thumbnail||png).resize(420,300,{fit:'inside'}).png({compressionLevel:9}).toFile(path.join(out,name+'-thumb.png'));
   manifest.entries[item.key]={...meta,task:item.task,width:1400,height:1000,full:'docs/site/compare-previews/'+name+'.png',thumbnail:'docs/site/compare-previews/'+name+'-thumb.png'};
   if(i%10===0)console.log(`${i+1}/${items.length} ${item.key}`);
  }
  fs.writeFileSync(path.join(root,'docs/site/compare-previews.js'),'window.ALB_COMPARE_PREVIEWS = '+JSON.stringify(manifest)+';\n');
  const keep=new Set(Object.values(manifest.entries).flatMap(e=>[e.full,e.thumbnail]));
  for(const e of Object.values(previous.entries))for(const asset of [e.full,e.thumbnail]){
   if(!keep.has(asset)&&/^docs\/site\/compare-previews\/[a-f0-9]+(?:-thumb)?\.png$/.test(asset))fs.rmSync(path.join(root,asset),{force:true});
  }
  console.log(process.argv.includes('--rnl-only')?'Refreshed RNL previews; retained layout previews:':'Generated high-contrast dark PNG pairs:',items.length);
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
