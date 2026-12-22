// Read-only package documentation; the page never runs commands from these files.
(()=>{'use strict';
const index=window.ALB_PACKAGE_INDEX||{},cache=new Map();
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const inline=s=>esc(s).replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>');
function markdown(text){
 const lines=String(text??'').replace(/\r\n/g,'\n').split('\n'),out=[];let list=null;
 const close=()=>{if(list){out.push('</'+list+'>');list=null;}};
 const cells=line=>line.trim().replace(/^\|/,'').replace(/\|$/,'').split('|').map(x=>x.trim());
 for(let i=0;i<lines.length;i++){
  const s=lines[i];
  if(/^\s*```/.test(s)){close();const block=[];while(++i<lines.length&&!/^\s*```/.test(lines[i]))block.push(lines[i]);out.push('<pre class="candidate-source">'+esc(block.join('\n'))+'</pre>');continue;}
  if(i+1<lines.length&&s.includes('|')&&/^\s*\|?\s*:?-{3,}/.test(lines[i+1])){
   close();const headers=cells(s),rows=[];i++;while(i+1<lines.length&&lines[i+1].includes('|')&&lines[i+1].trim())rows.push(cells(lines[++i]));out.push(table(headers,rows));continue;
  }
  const heading=s.match(/^#{1,6}\s+(.+)/);if(heading){close();out.push('<h3>'+inline(heading[1])+'</h3>');continue;}
  const bullet=s.match(/^\s*(?:[-*+]\s+|\d+\.\s+)(.+)/);if(bullet){const type=/^\s*\d+\./.test(s)?'ol':'ul';if(list!==type){close();list=type;out.push('<'+type+'>');}out.push('<li>'+inline(bullet[1])+'</li>');continue;}
  close();if(s.trim())out.push('<p>'+inline(s)+'</p>');
 }
 close();return out.join('');
}
function table(headers,rows){return '<div class="tbl-wrap" style="max-height:440px;overflow:auto"><table class="tbl"><thead><tr>'+headers.map(h=>'<th>'+inline(h)+'</th>').join('')+'</tr></thead><tbody>'+rows.map(r=>'<tr>'+r.map(v=>'<td>'+inline(v)+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';}
function fields(data,prefix='',depth=0){return Object.entries(data||{}).flatMap(([k,v])=>{
 if(v===null||v===undefined||/sha256|files_sha256/.test(k))return [];
 const label=prefix?prefix+' / '+k:k;
 if(typeof v==='object'&&!Array.isArray(v)&&depth<4)return fields(v,label,depth+1);
 return [[label,typeof v==='object'?JSON.stringify(v):String(v)]];
});}
function identityMatches(d,t){return d?.identity?.id===t.id&&(d.identity.displayed_version??d.identity.version)===t.version&&(d.identity.displayed_instruction_sha256??d.identity.instruction_sha256)===t.instruction_sha256&&(t.pr?d.identity.pr_head===t.pr.head_sha:t.local_source?d.identity.local_commit===t.local_source.commit&&d.identity.package_digest===t.digest:(d.identity.displayed_digest??d.identity.package_digest)===t.digest);}
async function load(task){
 const r=index[task.id];if(!r||!/^docs\/site\/packages\/sky130-[a-z0-9.-]+\.js$/.test(r.file))throw Error('Package details unavailable');
 if(!identityMatches({identity:r.identity},task))throw Error('Package source differs from this task');
 if(!cache.has(r.file)){
  const promise=new Promise((resolve,reject)=>{const s=document.createElement('script');let timer;
   const done=error=>{clearTimeout(timer);s.remove();error?reject(error):resolve(window.ALB_PACKAGE_DETAILS?.[task.id]);};
   s.src=r.file;s.onload=()=>done();s.onerror=()=>done(Error('Cannot load package details'));timer=setTimeout(()=>done(Error('Package details timed out')),15000);document.head.append(s);
  }).then(async payload=>{
   if(typeof payload!=='string')throw Error('Missing package payload');
   const digest=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(payload))),n=>n.toString(16).padStart(2,'0')).join('');
   if(digest!==r.sha256)throw Error('Package content hash differs');return JSON.parse(payload);
  });cache.set(r.file,promise);promise.catch(()=>cache.delete(r.file));
 }
 const d=await cache.get(r.file);if(!identityMatches(d,task))throw Error('Package identity differs');return d;
}
function shell(task){return '<section class="sec"><div class="sec-head"><div><h2>'+ (task.frozen_source?'Frozen evaluation task package':task.admitted===false?'Candidate task package':'Latest admitted task package') +'</h2><p class="lede">Runtime, requirements, testbenches and source files from this exact package.</p></div></div><div class="panel panel-pad" id="package-detail" data-package="'+esc(task.id)+'"><p class="muted">Loading package documentation…</p></div></section>';}
function documentHtml(doc){
 if(doc.format==='md')return markdown(doc.text);
 if(doc.table)return '<p class="small muted">'+doc.table.total_rows+' rows · Showing '+doc.table.rows.length+'. Download the original file for all rows.</p>'+table(doc.table.headers,doc.table.rows);
 return '<pre class="candidate-source" style="max-height:560px;overflow:auto">'+esc(doc.text)+'</pre>';
}
function render(d,task){
 const m=d.metadata,c=d.contract,env=m.environment||{},agent=m.agent||{},verifier=m.verifier||{};
 const docs=d.documents,visible=docs.map((doc,i)=>({doc,i})).filter(({doc})=>doc.path.endsWith('.md')&&doc.path!=='instruction.md');
 const conditions=docs.map((doc,i)=>({doc,i})).filter(({doc})=>doc.table);
 const section=(title,data)=>{const rows=fields(data);return rows.length?'<details style="margin-top:20px"><summary>'+esc(title)+' · '+rows.length+' fields</summary>'+table(['Declared field','Package value'],rows)+'</details>':'';};
 const buttons=i=>'<button class="btn btn-sm" type="button" data-package-open="'+i+'">Read</button> <button class="btn btn-sm" type="button" data-package-download="'+i+'">Download source</button>';
 return (d.changes_from_displayed_snapshot?.length?'<p class="small muted">Latest admitted package'+(d.source?.checked_at?' · '+esc(d.source.checked_at):'')+'. Updated files: '+esc(d.changes_from_displayed_snapshot.join(', '))+'. Recorded Prompt v3 results retain their executed package identities.</p>':'')+(task.admitted!==false&&d.circuit_matches_display===false?'<p>Latest package circuit differs from the recorded reference diagram; inspect its circuit source below.</p>':'')+'<div class="kv" style="gap:30px;flex-wrap:wrap"><div><b>'+esc(agent.timeout_sec??'—')+' s</b>Agent budget</div><div><b>'+esc(env.cpus??'—')+'</b>CPUs</div><div><b>'+esc(env.memory_mb??'—')+' MiB</b>Memory</div><div><b>'+esc(env.storage_mb??'—')+' MiB</b>Storage</div><div><b>'+esc(verifier.timeout_sec??'—')+' s</b>Verifier budget</div><div><b>'+d.files.length+'</b>Package files</div></div>'+
 '<h3 style="margin-top:28px">Submission and runtime</h3>'+table(['Field','Declared value'],[['Submitted artifacts',(m.artifacts||c.submission?.files||[]).join(', ')||'Not declared'],['Track',m.metadata?.track??'Not declared'],['Agent networking',agent.network_mode??env.network_mode??'Not declared'],['Verifier environment',verifier.environment_mode??'Not declared'],['OS / working directory',[env.os,env.workdir].filter(Boolean).join(' / ')||'Not declared']])+
 section('Physical and interface requirements',c.physical)+section('Electrical evaluation',c.electrical)+section('Fixed-circuit equivalence',c.equivalence)+section('Scoring contract',c.scoring)+section('Pinned runtime',c.runtime)+
 '<h3 style="margin-top:28px">Package documentation</h3>'+visible.map(({doc,i})=>'<details style="margin-top:16px"><summary>'+esc(doc.path)+' · '+esc(doc.role)+'</summary><p>'+buttons(i)+'</p>'+markdown(doc.text)+'</details>').join('')+
 (conditions.length?'<h3 style="margin-top:28px">Test conditions and limits</h3>'+conditions.map(({doc,i})=>'<details style="margin-top:16px"><summary>'+esc(doc.path)+' · '+doc.table.total_rows+' rows</summary><p>'+buttons(i)+'</p>'+documentHtml(doc)+'</details>').join(''):'<p class="small muted">Test conditions are defined in the task instructions and testbench sources listed below.</p>')+
 '<h3 style="margin-top:28px">Package files</h3><p class="small muted">Agent inputs, verifier code and reference solutions are labelled by their package location. Binary files are indexed with their hashes.</p><div class="tbl-wrap" style="max-height:440px;overflow:auto"><table class="tbl"><thead><tr><th>Path</th><th>Role</th><th>Bytes</th><th>Source</th></tr></thead><tbody>'+d.files.map(f=>'<tr><td><code>'+esc(f.path)+'</code><details><summary>SHA-256</summary><code>'+esc(f.sha256)+'</code></details></td><td>'+esc(f.role)+'</td><td>'+f.bytes.toLocaleString('en-US')+'</td><td>'+(f.document!==undefined?buttons(f.document):'Binary / index only')+'</td></tr>').join('')+'</tbody></table></div><div data-package-document></div>'+
 '<details style="margin-top:24px"><summary>Package identity and full configuration</summary>'+table(['Field','Value'],Object.entries({...d.identity,...(d.source?{source_commit:d.source.commit,source_repository:d.source.repository}: {})}).filter(([,v])=>v!=null))+ '<pre class="candidate-source">'+esc(JSON.stringify(m,null,2))+'</pre></details>';
}
async function mount(host,task){
 if(!host)return;try{const d=await load(task);if(host.isConnected===false||host.dataset.package!==task.id)return;host.innerHTML=render(d,task);
 host.addEventListener('click',e=>{const b=e.target.closest('[data-package-open],[data-package-download]');if(!b)return;
  const key=b.dataset.packageOpen??b.dataset.packageDownload;if(!/^\d+$/.test(key))return;const doc=d.documents[Number(key)];if(!doc)return;
  if(b.dataset.packageOpen!==undefined){const target=host.querySelector('[data-package-document]');target.innerHTML='<h3 style="margin-top:28px">'+esc(doc.path)+'</h3><p class="small muted">'+esc(doc.role)+' · SHA-256 '+esc(doc.sha256)+'</p>'+documentHtml(doc);target.scrollIntoView({block:'start',behavior:'smooth'});}
  else {const url=URL.createObjectURL(new Blob([doc.text],{type:'text/plain;charset=utf-8'})),a=document.createElement('a');a.href=url;a.download=task.id+'--'+doc.path.replaceAll('/','--');a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
 });}catch(error){if(host.isConnected!==false)host.textContent='Package details unavailable: '+error.message;}
}
// Only the public instruction document is shown on task pages.
async function mountInstruction(host,task){
 if(!host)return;
 try{
  const d=await load(task);
  if(host.isConnected===false||host.dataset.package!==task.id)return;
  if(d.circuit_matches_display===false)throw Error('Task circuit differs from the reference view');
  const doc=d.documents.find(doc=>doc.path==='instruction.md');
  if(!doc?.text)throw Error('Public instruction document is missing');
  host.innerHTML=markdown(doc.text);
 }catch(error){if(host.isConnected!==false)host.textContent='Task instructions unavailable: '+error.message;}
}
window.ALB_PACKAGE_VIEW={markdown,table,render,shell,mount,mountInstruction,load,identityMatches};
})();
