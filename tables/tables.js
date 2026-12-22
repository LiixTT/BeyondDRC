'use strict';
// Local session and authenticated reads
const el = id => document.getElementById(id);
const encoder = new TextEncoder();
const fmt = n => n.toLocaleString('en-US');
let key, catalog, table, rows, view, offset, sort, direction;
const pageSize = 50;
async function read(file, password) {
  const response = await fetch(file + '.bin?v=8', {credentials:'omit', cache:'no-store'});
  if (!response.ok) throw Error('Download failed');
  let bytes = new Uint8Array(await response.arrayBuffer());
  if (file === 'index') {
    const source = await crypto.subtle.importKey('raw', encoder.encode(password), 'PBKDF2', false, ['deriveKey']);
    key = await crypto.subtle.deriveKey({
      name:'PBKDF2', salt:bytes.slice(0,16), iterations:600000, hash:'SHA-256'
    }, source, {name:'AES-GCM',length:256}, false, ['decrypt']);
    bytes = bytes.subarray(16);
  }
  const plain = await crypto.subtle.decrypt({
    name:'AES-GCM', iv:bytes.slice(0,12), additionalData:encoder.encode('alb-tables-v1/' + file)
  }, key, bytes.subarray(12));
  const stream = new Blob([plain]).stream().pipeThrough(new DecompressionStream('gzip'));
  return new Response(stream).json();
}
function lock() {
  hidePapers();
  key = catalog = table = rows = view = null;
  setupRanking();
  el('workspace').hidden = el('lock').hidden = true;
  el('gate').hidden = false;
  el('password').value = el('filter').value = '';
  document.querySelectorAll('thead,tbody,#table,#snapshot,#note,#message,#range,#subject,#reading,#figure-title,#visual,#caption').forEach(node => node.replaceChildren());
}
window.addEventListener('pagehide',lock);
el('lock').onclick = () => { lock(); location.reload(); };
el('access').onsubmit = async event => {
  event.preventDefault();
  el('unlock').disabled = true;
  el('error').textContent = '';
  try {
    if (!window.crypto?.subtle || !window.DecompressionStream) {
      el('error').textContent = '请使用支持 HTTPS 和解压缩功能的新版浏览器。';
      return;
    }
    const request = read('index',el('password').value.trim());
    el('password').value = '';
    catalog = await request;
    catalog.forEach((item,i) => el('table').add(new Option(String(i+1).padStart(2,'0') + '   ' + item.title + '  ·  ' + fmt(item.count) + ' 行',i)));
    el('snapshot').textContent = '2026 年 12 月 17 日更新   /   ' + catalog.length + ' 张表   /   ' +
      fmt(catalog.reduce((n,item)=>n+item.count,0)) + ' 行';
    el('gate').hidden = true;
    el('workspace').hidden = el('lock').hidden = false;
    await select();
  } catch {
    lock();
    el('error').textContent = '解锁失败，请检查密码和网络。';
  } finally {
    el('unlock').disabled = false;
  }
};
// Table controls
async function select() {
  const current = catalog[el('table').selectedIndex];
  const session = key;
  el('message').textContent = '';
  el('subject').textContent = current.title;
  el('note').textContent = current.note;
  el('reading').textContent = current.read;
  el('figure-title').textContent = current.plot.title;
  el('caption').textContent = current.caption;
  drawFigure(current.plot);
  el('range').textContent = '加载中…';
  el('filter').value = '';
  el('filter').disabled = el('csv').disabled = el('prev').disabled = el('next').disabled = true;
  document.querySelector('#grid thead').replaceChildren();
  document.querySelector('#grid tbody').replaceChildren();
  table = current;
  setupRanking();
  hidePapers();
  if (current.figures) showPapers(current);
  if (current.id==='blind_summary') {
    const links = tag(el('reading'),'span');
    links.className = 'blindLinks';
    for (const [id,label] of [['blind_ranks','逐题排序'],['blind_viewing','放大试验'],['blind_ai_only','仅 AI 预试验']]) {
      const target = catalog.findIndex(t=>t.id===id);
      if (target<0) continue;
      tag(links,'button',label).onclick = ()=>{
        el('table').selectedIndex = target;
        el('table').onchange();
      };
    }
  }
  rows = view = null;
  try {
    const data = await read(current.file);
    if (table !== current || session !== key) return;
    rows = data;
    sort = -1;
    el('filter').disabled = false;
    filter();
  } catch {
    if (table === current) el('range').textContent = '加载失败，请重新选择或刷新页面。';
  }
}
function compare(a,b) {
  const x=a[sort], y=b[sort];
  if (x == null || x === '') return y == null || y === '' ? 0 : 1;
  if (y == null || y === '') return -1;
  return direction * (Number.isFinite(+x) && Number.isFinite(+y) ? x-y : String(x).localeCompare(String(y)));
}
function filter() {
  if (!rows) return;
  const terms = el('filter').value.trim().toLowerCase().split(/\s+/);
  const source = table.options ? rankedRows() : rows;
  view = terms[0] ? source.filter(row => {
    const text = row.join(' ').toLowerCase();
    return terms.every(term => text.includes(term));
  }) : source.slice();
  if (sort >= 0) view.sort(compare);
  offset = 0;
  render();
}
function render() {
  const header = document.createElement('tr');
  table.columns.forEach((name,i) => {
    const th = document.createElement('th'), button = document.createElement('button');
    if (sort === i) th.setAttribute('aria-sort',direction===1?'ascending':'descending');
    button.textContent = table.labels[i] + (sort===i ? direction===1?' ↑':' ↓' : '');
    const code = document.createElement('small');
    code.textContent = name;
    button.append(code);
    button.onclick = () => {
      direction = sort === i ? -direction : 1;
      sort = i;
      view.sort(compare);
      offset = 0;
      render();
      document.querySelector('th[aria-sort] button').focus({preventScroll:true});
    };
    th.append(button);
    header.append(th);
  });
  document.querySelector('#grid thead').replaceChildren(header);
  const body = document.querySelector('#grid tbody');
  body.replaceChildren();
  for (const row of view.slice(offset,offset+pageSize)) {
    const tr = body.insertRow();
    for (const value of row) {
      const cell = tr.insertCell();
      cell.textContent = value == null || value === '' ? '—' : String(value);
      if (value !== '' && value != null && typeof value !== 'boolean' && Number.isFinite(+value)) {
        cell.className = 'numeric';
        cell.title = String(value);
        cell.textContent = Number((+value).toPrecision(7)).toString();
      }
      if (cell.textContent.length > 48 || cell.textContent.length > 12 && /[一-龥]/.test(cell.textContent)) cell.className = 'long';
    }
  }
  el('range').textContent = view.length ? fmt(offset+1)+'–'+fmt(Math.min(view.length,offset+pageSize))+' 行，共 '+fmt(view.length)+' 行' : '没有匹配的记录';
  el('prev').disabled = !offset;
  el('next').disabled = offset+pageSize >= view.length;
  el('csv').disabled = !view.length;
  el('grid').scrollTop = 0;
}
el('table').onchange = () => { el('grid').scrollLeft = 0; select(); };
el('prev').onclick = () => { offset -= pageSize; render(); };
el('next').onclick = () => { offset += pageSize; render(); };
let timer;
el('filter').oninput = () => { clearTimeout(timer); timer = setTimeout(filter,150); };
// Controls, labels and rule descriptions come from the authenticated catalog.
function setupRanking() {
  const controls = el('choices');
  controls.replaceChildren();
  el('rules').replaceChildren();
  el('ranking').hidden = !table?.options;
  if (!table?.options) return;
  for (const {field,title,items} of table.options) {
    const label = tag(controls,'label',title);
    const menu = tag(label,'select');
    menu.id = 'choice-'+field;
    for (const [value,name] of items) menu.add(new Option(name,value));
    menu.onchange = () => {
      sort = -1;
      el('grid').scrollLeft = 0;
      filter();
    };
  }
}
function rankedRows() {
  const index = field => table.columns.indexOf(field);
  const selected = field => el('choice-'+field);
  const criteria = [], notes = [];
  for (const {field,items} of table.options) {
    if (field==='order') continue;
    const menu = selected(field);
    criteria.push([index(field),menu.value]);
    notes.push(items[menu.selectedIndex][2]);
  }
  const order = selected('order');
  const col = index(order.value);
  const data = rows.filter(row=>criteria.every(([i,v])=>row[i]===v));
  data.sort((a,b)=>b[col]-a[col]);
  const fields = (table.plot.fields || ['chip_pct','l2_pct']).map(index);
  const series = [...table.plot.series];
  const name = order.selectedOptions[0].text;
  if (!fields.includes(col)) {
    fields.unshift(col);
    series.unshift(name);
  }
  let place;
  const labels = data.map((row,i)=>{
    if (!i || data[i-1][col]!==row[col]) place = i+1;
    return place+'  '+row[index('model')];
  });
  const title = selected('panel').selectedOptions[0].text+' · 按'+name+'排名';
  el('figure-title').textContent = title;
  el('rules').textContent = notes.join(' ');
  drawFigure({...table.plot,title,series,labels,values:data.map(row=>fields.map(i=>row[i]))});
  return data;
}
el('blindJump').onclick = () => {
  const item = catalog.findIndex(t=>t.id==='blind_summary');
  if (item<0) return;
  el('table').selectedIndex = item;
  el('table').onchange();
  el('guide').scrollIntoView({block:'start'});
};
el('rankJump').onclick = () => {
  const item = catalog.findIndex(t=>t.options);
  if (item<0) return;
  el('table').selectedIndex = item;
  el('table').onchange();
  el('ranking').scrollIntoView({block:'start'});
};

// CSV and ZIP exports
function csv(columns,data) {
  const line = row => row.map(value => {
    const s = String(value ?? '');
    return /[,"\n\r]/.test(s) ? '"' + s.replaceAll('"','""') + '"' : s;
  }).join(',') + '\r\n';
  return new Blob(['\uFEFF',line(columns),data.map(line).join('')], {type:'text/csv;charset=utf-8'});
}
function save(name,blob) {
  const link = document.createElement('a');
  link.href = URL.createObjectURL(blob);
  link.download = name;
  link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),30000);
}
el('csv').onclick = () => save(table.id+'.csv',csv(table.columns,view));

// Small ZIP32 archives with ASCII filenames. The browser's gzip encoder supplies
// the DEFLATE stream and CRC32. No third-party scripts see the unlocked data.
async function appendEntry(archive,name,blob) {
  const stream = blob.stream().pipeThrough(new CompressionStream('gzip'));
  const gzip = new Uint8Array(await new Response(stream).arrayBuffer());
  if (gzip[3] !== 0) throw Error('Unexpected gzip flags');
  const data = gzip.subarray(10,-8);
  const filename = encoder.encode(name);
  const local = new Uint8Array(30+filename.length);
  const h = new DataView(local.buffer);
  h.setUint32(0,0x04034b50,true);
  h.setUint16(4,20,true);
  h.setUint16(8,8,true);
  h.setUint16(12,((2026-1980)<<9)|(12<<5)|17,true);
  local.set(gzip.subarray(-8,-4),14);
  h.setUint32(18,data.length,true);
  h.setUint32(22,blob.size,true);
  h.setUint16(26,filename.length,true);
  local.set(filename,30);
  const central = new Uint8Array(46+filename.length);
  const d = new DataView(central.buffer);
  d.setUint32(0,0x02014b50,true);
  d.setUint16(4,20,true);
  central.set(local.subarray(4,30),6);
  d.setUint32(42,archive.size,true);
  central.set(filename,46);
  archive.files.push(local,data);
  archive.size += local.length+data.length;
  archive.directory.push(central);
}
function finish(archive) {
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0,0x06054b50,true);
  end.setUint16(8,archive.directory.length,true);
  end.setUint16(10,archive.directory.length,true);
  end.setUint32(12,archive.directory.reduce((n,b)=>n+b.length,0),true);
  end.setUint32(16,archive.size,true);
  return new Blob([...archive.files,...archive.directory,end],{type:'application/zip'});
}
el('all').onclick = async () => {
  const session = key, items = catalog, archive = {files:[],directory:[],size:0};
  el('all').disabled = true;
  el('message').textContent = '';
  try {
    await appendEntry(archive,'catalog.csv',csv(['file','title','rows','description','reading','figure','caption'],
      items.map(t=>[t.id+'.csv',t.title,t.count,t.note,t.read,t.plot.title,t.caption])));
    await appendEntry(archive,'fields.csv',csv(['file','field','label_zh'],
      items.flatMap(t=>t.columns.map((name,i)=>[t.id+'.csv',name,t.labels[i]]))));
    const rankings = items.filter(t=>t.options);
    if (rankings.length) {
      const rules = rankings.flatMap(ranking => ranking.options.flatMap(({field,title,items}) =>
        items.map(([value,label,description])=>[ranking.id,field,title,value,label,description])));
      await appendEntry(archive,'ranking_rules.csv',csv(['table','field','field_zh','value','label_zh','description_zh'],rules));
    }
    for (const [i,item] of items.entries()) {
      if (session !== key) return;
      el('all').textContent = '正在打包 '+(i+1)+' / '+items.length;
      const data = await read(item.file);
      if (session !== key) return;
      await appendEntry(archive,item.id+'.csv',csv(item.columns,data));
    }
    if (session === key) save('alb-tables-20261217.zip',finish(archive));
  } catch {
    if (session === key) el('message').textContent = '导出失败，请检查网络后重试。';
  } finally {
    el('all').disabled = false;
    el('all').textContent = '下载全部表格与说明（ZIP）';
  }
};

// Figure specifications and all labels are part of the authenticated catalog.
function tag(parent,name,text) {
  const node = document.createElement(name);
  if (text != null) node.textContent = text;
  parent.append(node);
  return node;
}
function svg(parent,name,attrs,text) {
  const node = document.createElementNS('http://www.w3.org/2000/svg',name);
  for (const [k,v] of Object.entries(attrs)) node.setAttribute(k,String(v));
  if (text != null) node.textContent = text;
  parent.append(node);
  return node;
}
function drawFigure(plot) {
  const box = el('visual');
  box.replaceChildren();
  if (plot.kind === 'curve') return drawCurve(box,plot);
  const example = plot.kind === 'example';
  const series = example ? ['损失 s','保持率'] : plot.series;
  const grid = tag(box,'table');
  grid.setAttribute('aria-label',plot.title);
  grid.className = series.length>3 ? 'dense' : 'narrow';
  const head = tag(grid,'thead').insertRow();
  tag(head,'th','');
  for (const label of series) tag(head,'th',label);
  if (plot.detail) tag(head,'th','样本').className='detail';
  const body = tag(grid,'tbody');
  plot.labels.forEach((name,i) => {
    const tr = body.insertRow();
    tag(tr,'th',name).scope = 'row';
    plot.values[i].forEach(value => {
      const td = tr.insertCell();
      if (value == null) { td.textContent = '—'; return; }
      td.textContent = value.toLocaleString('zh-CN',{maximumFractionDigits:plot.digits ?? 2})+(plot.suffix || '');
      if (example) return;
      const bar = series.length===1;
      if (bar) td.className = 'barcell';
      const size = value / plot.cap;
      const intensity = plot.reverse ? 1-size : size;
      const background = svg(td,'svg',{'aria-hidden':true});
      svg(background,'rect',{width:'100%',height:'100%',rx:4,fill:'#f0f4fa'});
      svg(background,'rect',{width:bar?size*100+'%':'100%',height:'100%',rx:4,
        fill:bar?'#98bcff':'#1544ae',opacity:bar?0.9:intensity*.92});
      if (!bar && intensity>=.6) td.className = 'deep';
      td.title = name+' · '+value+(plot.suffix||'');
    });
    if (plot.detail) tag(tr,'td',plot.detail[i]).className='detail';
  });
  if (example) {
    const minimum = Math.min(...plot.values.map(v=>v[1]));
    tag(box,'strong','三项取最低值，联合保持率为 '+Math.round(100*minimum)+'%。');
  }
}
function drawCurve(box,plot) {
  const colors=['#1d4ed8','#a34209','#01806f','#7344bd','#c31b65','#106d99','#647632','#844c31','#455468'];
  const canvas = svg(box,'svg',{viewBox:'0 0 580 222',class:'curve',role:'img','aria-label':plot.title});
  const x = v=>43+v*515/182, y=v=>186-1.73*v;
  const text={fill:'#4d5f79','font-size':12};
  for (let p=0;p<=100;p+=20) {
    svg(canvas,'line',{x1:43,x2:558,y1:y(p),y2:y(p),stroke:'#dce3ef'});
    svg(canvas,'text',{...text,x:36,y:y(p)+4,'text-anchor':'end'},p+'%');
  }
  for (let t=0;t<=180;t+=30) {
    svg(canvas,'line',{x1:x(t),x2:x(t),y1:13,y2:186,stroke:t===150?'#bf8960':'#e7edf4','stroke-dasharray':'4 4'});
    svg(canvas,'text',{...text,x:x(t),y:206,'text-anchor':'middle'},t===180?'180 分钟':t);
  }
  const legend=tag(box,'div');
  legend.className='legend';
  const lines = plot.values.map((points,i)=> {
    const line = svg(canvas,'polyline',{points:points.map(([t,v])=>x(t)+','+y(v)).join(' '),
      stroke:colors[i],fill:'none','stroke-linejoin':'round','stroke-width':2});
    svg(line,'title',{},plot.labels[i]);
    return line;
  });
  const buttons=plot.labels.map((label,i)=>{
    const button=tag(legend,'button');
    svg(svg(button,'svg',{width:11,height:11,'aria-hidden':true}),'circle',{cx:5.5,cy:5.5,r:5,fill:colors[i]});
    button.append(label);
    button.setAttribute('aria-pressed','false');
    button.onclick=()=>{
      const clear=button.getAttribute('aria-pressed')==='true';
      buttons.forEach((b,j)=>{
        b.setAttribute('aria-pressed',String(!clear && j===i));
        lines[j].setAttribute('opacity',clear || j===i ? '1' : '0.08');
      });
      readout.textContent=clear ? '' : label+'（'+plot.series[i]+' 次） · '+[60,120,150,182].map(t=>{
        const [,value]=plot.values[i].filter(([time])=>time<=t).at(-1);
        return t+' 分钟 '+value.toFixed(1)+'%';
      }).join('　');
    };
    return button;
  });
  const readout=tag(box,'output');
  readout.setAttribute('aria-live','polite');
}

// The selected figure is decrypted in memory, separately from the table.
let previewURL, paperRequest = 0;
function clearPaper() {
  paperRequest++;
  if (previewURL) URL.revokeObjectURL(previewURL);
  previewURL = null;
  el('preview').hidden = true;
  el('preview').removeAttribute('src');
  el('preview').alt = '';
  el('pdf').onclick = el('png').onclick = null;
  el('pdf').disabled = el('png').disabled = el('zoom').disabled = true;
  el('paper-scroll').classList.remove('large');
  el('zoom').textContent = '放大查看';
  el('zoom').setAttribute('aria-pressed','false');
  el('progress').textContent = '';
}
function hidePapers() {
  clearPaper();
  el('papers').hidden = el('exceptions').hidden = true;
  el('exceptions').querySelector('details').open = false;
  for (const id of ['which','legend','causes']) el(id).replaceChildren();
}
function showPapers(current) {
  el('papers').hidden = false;
  el('exceptions').hidden = !current.audit;
  el('paperHint').hidden = !current.audit;
  current.figures.forEach((f,i)=>el('which').add(new Option(f.title,i)));
  for (const [headline,description] of current.audit || []) {
    tag(el('causes'),'dt',headline);
    tag(el('causes'),'dd',description);
  }
  loadPaper();
}
async function loadPaper() {
  clearPaper();
  const request = paperRequest;
  const f = table.figures[el('which').selectedIndex];
  el('legend').textContent = f.kind+' · '+f.note;
  el('progress').textContent = '正在解密配图…';
  try {
    const asset = await read(f.file);
    if (request !== paperRequest) return;
    const blob = (data,type)=>new Blob([Uint8Array.from(atob(data),c=>c.charCodeAt(0))],{type});
    const png = blob(asset.png,'image/png');
    const image = el('preview');
    previewURL = URL.createObjectURL(png);
    image.src = previewURL;
    image.alt = f.title;
    await image.decode();
    if (request !== paperRequest) return;
    image.hidden = false;
    el('progress').textContent = '';
    el('pdf').onclick = ()=>save(f.name+'.pdf',blob(asset.pdf,'application/pdf'));
    el('png').onclick = ()=>save(f.name+'.png',png);
    el('pdf').disabled = el('png').disabled = el('zoom').disabled = false;
  } catch {
    if (request === paperRequest) el('progress').textContent = '配图加载失败，请切换配图后重试。';
  }
}
el('which').onchange = loadPaper;
el('zoom').onclick = ()=>{
  const big = el('paper-scroll').classList.toggle('large');
  el('zoom').textContent = big?'适应宽度':'放大查看';
  el('zoom').setAttribute('aria-pressed',String(big));
};
el('jump').onclick = ()=>{
  const item = catalog.findIndex(t=>t.id==='reversals');
  if (item<0) return;
  el('table').selectedIndex = item;
  el('which').selectedIndex = 0;
  el('table').onchange();
  el('papers').scrollIntoView({block:'start'});
};
document.querySelectorAll('[data-kind]').forEach(button=>{
  button.onclick = ()=>{
    if (!rows) return;
    el('filter').value = button.dataset.kind;
    filter();
    el('grid').scrollLeft = 0;
    el('exceptions').scrollIntoView({block:'start'});
  };
});
