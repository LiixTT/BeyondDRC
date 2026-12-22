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
window.ALB_PACKAGE_VIEW={markdown,table,mountInstruction,load,identityMatches};
})();
