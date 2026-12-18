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
  let video;
  try{video=require('./video').attach(win)}catch{}

  fs.mkdirSync(dir,{recursive:true});
  try{require('./clean').start(win,video,dir)}catch{}
  let checking=false;
  const button=setInterval(async()=>{
   if(checking||!video||win.isDestroyed())return;
   try{
    checking=true;
    if(new URL(win.webContents.getURL()).origin!==origin)return;
    const clicked=await win.webContents.executeJavaScript('('+cameraButton.toString()+')('+JSON.stringify(video.summary())+')');
    if(clicked)video.show();
   }catch{}finally{checking=false}
  },550);
  win.once('closed',()=>clearInterval(button));
  const timer=setInterval(async()=>{
    if(busy || win.isDestroyed()) return;
    try {
      busy=true;
      if(new URL(win.webContents.getURL()).origin!==origin) return;
      fs.mkdirSync(dir,{recursive:true});       for(const name of fs.readdirSync(dir).filter(n=>/^alert-\d+\.txt$/.test(n))){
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
function cameraButton(status){
 let b=document.getElementById('gallus-video-button');
 if(!b){
  b=document.createElement('button');b.type='button';b.id='gallus-video-button';
  b.style.cssText='position:fixed;bottom:5px;left:44vw;max-width:33vw;z-index:2147483600;background:#105367;color:white;border:0;border-radius:6px;padding:6px 12px;font:12px Segoe UI;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis';
  b.onclick=()=>b.dataset.open='1';document.body.appendChild(b);
 }
 b.textContent=b.title='Kamera · F8  |  '+status;
 const open=b.dataset.open==='1';b.dataset.open='';return open;
}
