'use strict';
const fs = require('fs'), path = require('path');
const dir = path.join(process.env.LOCALAPPDATA || '.', 'MamaTakip');
function sales(rows) {
  return rows.filter(x => x.entry_type === 'sale' && !x.is_queued &&
    (x.channel || 'magaza') === 'magaza' && (x.status || 'active') === 'active')
    .map(x => ({id:x.id, sold_at:x.sold_at}));
}
function snapshot(parsed,store) {
  try {
    if (!parsed.ok || !fs.existsSync(path.join(dir,'active'))) return;
    const q = store.getQueueCounts();
    const rows = parsed.sales;
    const data = {time:Date.now()/1000, busy:!!(q.pending || q.failed || q.conflict),
      invalid:rows.some(x=>!['sale','collection'].includes(x.entry_type)),
      floor:rows.length>=50 ? rows[rows.length-1].sold_at || 'invalid' : null, sales:sales(rows)};
    fs.writeFileSync(path.join(dir,'pos.tmp'),JSON.stringify(data));
    fs.renameSync(path.join(dir,'pos.tmp'),path.join(dir,'pos.json'));
  } catch {}
}
function watch(win,origin,dialog) {
  let busy=false;
  const timer=setInterval(async()=>{
    if(busy || win.isDestroyed()) return;
    try {
      busy=true;
      if(new URL(win.webContents.getURL()).origin!==origin) return;
      fs.mkdirSync(dir,{recursive:true}); clean(win,dialog).catch(()=>{});      for(const name of fs.readdirSync(dir).filter(n=>/^alert-\d+\.txt$/.test(n))){
        const file=path.join(dir,name);
        const detail=fs.readFileSync(file,'utf8').slice(0,200);
        fs.renameSync(file,file+'.seen');
        require('electron').shell.beep();
        dialog.showMessageBox(win,{type:'warning',buttons:['Anladım'],title:'Mama Takip',message:'Poşetli çıkışı kontrol edin',detail});
      }
      if(Date.now()-fs.statSync(path.join(dir,'active')).mtimeMs<20000)
        await win.webContents.executeJavaScript("fetch('/api/sales/recent?limit=50',{cache:'no-store'}).then(r=>r.ok)");
    } catch {} finally {busy=false;}
  },5000);
  win.once('closed',()=>clearInterval(timer));
}
module.exports={watch,snapshot,sales};
const jobs=['Mağaza zeminini temizle','Dış girişi süpür','Masaları sil'];
function rounds(now,times,state){
 return times.map((t,i)=>{
  const id=now.slice(0,10)+'-'+i;
  return {id,t,name:['Açılış','Öğle','Kapanış'][i],left:jobs.filter((_,j)=>!(state[id]||[]).includes(j))};
 }).filter(r=>r.t<=now.slice(11,16));
}
module.exports.rounds=rounds;
function badge(text){
 let b=document.getElementById('mama-clean-status');
 if(!b){
  b=document.createElement('button');b.id='mama-clean-status';b.type='button';
  b.style.cssText='position:fixed;bottom:5px;left:8px;max-width:42vw;z-index:2147483600;background:#124c51;color:white;border:0;border-radius:6px;padding:6px;font:12px Segoe UI;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis';
  b.onclick=()=>b.dataset.open='1';document.body.appendChild(b);
 }
 b.textContent=b.title=text;const open=b.dataset.open==='1';b.dataset.open='';return open;
}
let showing=false;
async function clean(win,dialog){
 if(showing)return;
 const file=path.join(dir,'clean-state.json');
 const read=(name,d)=>{try{return JSON.parse(fs.readFileSync(path.join(dir,name),'utf8'))}catch{return d}};
 const s=read('clean-state.json',{}),e=read('evidence.json',{});
 const times=read('temizlik.json',{times:['09:00','12:00','19:00']}).times;
 const date=()=>new Date(Date.now()+10800000).toISOString();
 const due=rounds(date(),times,s),pending=due.filter(r=>r.left.length);
 const fresh=Date.now()-e.time*1000<30000 && Date.now()>=e.time*1000;
 const dirt=fresh && e.dirt;
 const text=(due.map(r=>r.name+' · '+(r.left.join(', ')||'OK')).join(' | ')||'Temizlik · '+times[0])+(dirt?' • Zeminde değişim, kontrol edin':'');
 const clicked=await win.webContents.executeJavaScript('('+badge.toString()+')('+JSON.stringify(text)+')');
 const save=()=>{fs.writeFileSync(file+'.tmp',JSON.stringify(s));fs.renameSync(file+'.tmp',file)};
 const notify=pending.filter(r=>!s['seen'+r.id]);
 const extra=dirt && (!s.dirtAt || Date.now()-s.dirtAt>=3600000);
 if(!clicked&&!notify.length&&!extra)return;
 showing=true;
 try{
  if(notify.length || extra){
   for(const r of notify)s['seen'+r.id]=true;
   if(extra)s.dirtAt=Date.now();
   save();
   const beep=()=>require('electron').shell.beep();beep();setTimeout(beep,400);
  }
  const detail=text+'\n\n'+(fresh?'Son 5 dakikada hareket görülen alanlar: '+(jobs.filter((_,i)=>e.motion[i]).join(', ')||'Yok'):'Güncel kamera kanıtı yok')+'\nHareket temizlik kanıtı değildir. Yalnız tamamladığınız işi onaylayın.';
  const ask=async(message,buttons,detail='')=>(await dialog.showMessageBox(win,{title:'Mama Takip',message,detail,buttons:['Kapat',...buttons],defaultId:0,cancelId:0})).response-1;
  const r=pending[await ask('Temizlik kontrolü',pending.map(r=>r.name),detail)];
  if(!r)return;
  const job=r.left[await ask(r.name+' • Hangi işi tamamladınız?',r.left)];
  if(job && date().startsWith(r.id.slice(0,10))){
   (s[r.id] ||= []).push(jobs.indexOf(job));save();
  }
 }finally{showing=false}
}

