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
  fs.mkdirSync(dir,{recursive:true});
  try { require('./clean').start(win, dir); } catch (error) {
    console.warn('Temizlik hatırlatması başlatılamadı:', error.message);
  }
  win.webContents.on('before-input-event', (event, input) => {
    if (input.type !== 'keyDown' || input.key !== 'F8' || input.isAutoRepeat) return;
    if (new URL(win.webContents.getURL()).origin !== origin) return;
    event.preventDefault();
    win.webContents.executeJavaScript("window.gallusPosCameraGuard?.openGuardDashboardModal()").catch(() => {});
  });
  const timer=setInterval(async()=>{
    if(busy || win.isDestroyed()) return;
    try {
      busy=true;
      if(new URL(win.webContents.getURL()).origin!==origin) return;
      fs.mkdirSync(dir,{recursive:true});       for(const name of fs.readdirSync(dir).filter(n=>/^alert-\d+\.txt$/.test(n))){
        const file=path.join(dir,name);
        fs.renameSync(file,file+'.seen');
      }
      if(Date.now()-fs.statSync(path.join(dir,'active')).mtimeMs<20000)
        await win.webContents.executeJavaScript("fetch('/api/sales/recent?limit=50',{cache:'no-store'}).then(r=>r.ok)");
    } catch {} finally {busy=false;}
  },5000);
  win.once('closed',()=>clearInterval(timer));
}
module.exports={watch,snapshot,sales};
