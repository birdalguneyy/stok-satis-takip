'use strict';
const fs=require('fs'),path=require('path');
const tasks=['Mağaza zeminini temizle','Dış girişi süpür','Masaları sil'];
function due(now,times,s){
 const dt=new Date(now+10800000).toISOString(),day=dt.slice(0,10);
 return times.map((t,i)=>{
  const id=day+'-'+i;
  if(dt.slice(11,16)===t&&!s[id])s[id]={checks:[false,false,false],next:0,at:Date.parse(day+'T'+t+':00+03:00')/1000,name:['Açılış','Öğle','Kapanış'][i]};
  return s[id]&&{...s[id],id};
 }).filter(r=>r&&!complete(r)&&r.next<=now);
}
function complete(r){return r.checks.every(Boolean)&&!!r.accepted}
function snooze(r,now){r.next=now+120000}
module.exports={due,complete,snooze};
module.exports.start=(main,video,dir)=>{
 const {BrowserWindow,ipcMain,shell}=require('electron');
 const read=(n,d)=>{try{return JSON.parse(fs.readFileSync(path.join(dir,n),'utf8'))}catch{return d}};
 const file=path.join(dir,'rounds.json'),s=read('rounds.json',{});
 const save=()=>{fs.writeFileSync(file+'.tmp',JSON.stringify(s));fs.renameSync(file+'.tmp',file)};
 let w,active,proof;
 function tick(){
  const now=Date.now(),times=read('temizlik.json',{times:['09:00','12:00','18:50']}).times;
  const count=Object.keys(s).length;
  const next=due(now,times,s)[0];
  if(count!==Object.keys(s).length)save();
  if(w)return;
  const e=read('evidence.json',{}),fresh=now-e.time*1000>=0&&now-e.time*1000<30000;
  const extra=fresh&&e.dirt&&now-(s.dirtAt||0)>=3600000;
  if(!next&&!extra)return;
  if(extra){s.dirtAt=now;save()}
  active=next?.id;proof=null;
  const bounds=main.getBounds();
  const area=require('electron').screen.getDisplayMatching(bounds).workArea;
  const width=Math.min(area.width,620),height=Math.min(area.height,720);
  w=new BrowserWindow({parent:main,modal:false,width,height,x:Math.floor(area.x+(area.width-width)/2),y:Math.floor(area.y+(area.height-height)/2),autoHideMenuBar:true,show:false,webPreferences:{preload:path.join(__dirname,'clean-preload.js'),sandbox:true,contextIsolation:true,nodeIntegration:false}});
  w.webContents.setWindowOpenHandler(()=>({action:'deny'}));w.webContents.on('will-navigate',ev=>ev.preventDefault());
  w.once('ready-to-show',()=>{if(w){w.showInactive();shell.beep();setTimeout(()=>shell.beep(),400)}});
  w.once('closed',()=>{if(active&&!complete(s[active])){snooze(s[active],Date.now());save()}w=null;proof=null});
  w.loadFile(path.join(__dirname,'clean.html'));
 }
 ipcMain.removeHandler('gallus-clean');
 ipcMain.handle('gallus-clean',async(ev,op,data)=>{
  if(!w||ev.sender!==w.webContents||ev.senderFrame!==w.webContents.mainFrame)return;
  const r=s[active];
  if(op==='close'){w.close();return}
  if(op==='init'){
   const e=read('evidence.json',{}),fresh=Date.now()-e.time*1000<30000;
   return {r,tasks,dirt:fresh&&e.dirt,motion:fresh?tasks.filter((_,i)=>e.motion?.[i]):null};
  }
  if(!r)return;
  if(op==='check'&&Number.isInteger(data.i)&&data.i>=0&&data.i<3&&!complete(r)){r.checks[data.i]=!!data.value;save()}
  if(op==='clip'){
   proof=null;
   if(!video)return {error:'Video bileşeni kullanılamıyor.'};
   const clip=await video.review(r.at);
   if(!w||w.isDestroyed()||ev.sender!==w.webContents)return;
   if(clip.video)proof={id:clip.id,end:clip.end};
   return clip;
  }
  if(op==='accept'&&proof&&r.checks.every(Boolean)&&data===proof.id){
   r.accepted={...proof,at:Date.now()};save();return true;
  }
 });
 tick();const timer=setInterval(tick,1000);
 main.once('closed',()=>clearInterval(timer));
};
