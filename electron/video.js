'use strict';
const fs=require('fs'),path=require('path'),{spawn}=require('child_process');
const dir=path.join(process.env.LOCALAPPDATA,'MamaTakip');
function validate(c){
 const host=c.host.trim().replaceAll('\\','').replace(/^rtsp:\/\//i,'');
 const m=host.match(/^(10\.\d+|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.([0-9]+)\.([0-9]+)(?::554)?(?:\/(stream[12]))?\/?$/);
 if(!m)throw Error('Yerel IPv4 adresini girin. Kullanıcı ve parolayı ayrı yazın.');
 c.host=host.split(/[:/]/)[0];
 if(!require('net').isIPv4(c.host))throw Error('IP adresi geçersiz.');
 c.stream=m[4]||c.stream;
 if(!['stream1','stream2'].includes(c.stream)||!c.user.trim()||!c.pass)throw Error('DVR/NAS kamera hesabını girin.');
 if(!/^[a-z]:\\/i.test(c['Arşiv'])||c['Arşiv'].includes('..'))throw Error('Yerel disk klasörü seçin.');
 if(!(Number(c['Kapı x'])>10&&Number(c['Kapı x'])<790&&Number(c['Bekleme sn'])>=15&&Number(c['Bekleme sn'])<=600))throw Error('Kapı 11–789, süre 15–600 olmalı.');
 for(const k of ['Kapı x','Bekleme sn'])if(!/^\d+$/.test(c[k]))throw Error('Tam sayı kullanın.');
 for(const k of ['Raf','Teslim','zemin','giris','masa']){
  const [x,y,w,h]=c[k].split(',').map(Number);
  if(!/^\d+,\d+,\d+,\d+$/.test(c[k])||!(w>10&&h>10&&x+w<=800&&y+h<=450))throw Error(k+' bölgesini kontrol edin.');
 }
 for(const k of ['HSV alt','HSV üst'])if(!/^\d+,\d+,\d+$/.test(c[k])||c[k].split(',').some(x=>+x>255))throw Error('HSV biçimini kontrol edin.');
 const times=[c.sabah,c.ogle,c.aksam];
 if(!times.every(t=>/^([01]\d|2[0-3]):[0-5]\d$/.test(t))||!(times[0]<times[1]&&times[1]<times[2]))throw Error('Saatleri sıralı girin.');
 return {times,zones:[c.zemin,c.giris,c.masa].map(s=>s.split(',').map(Number))};
}
module.exports.validate=validate;
module.exports.attach=function(main){
 const {BrowserWindow,ipcMain,safeStorage,app,shell,dialog}=require('electron');
 fs.mkdirSync(dir,{recursive:true});
 const file=path.join(dir,'gallus-camera.dpapi');
 const read=(n,f)=>{try{return JSON.parse(fs.readFileSync(path.join(dir,n),'utf8'))}catch{return f}};
 const cfg=read('temizlik.json',{times:['09:00','12:00','18:50'],zones:[[180,320,300,110],[0,260,150,180],[500,240,210,100]]});
 let c={host:'',stream:'stream1',user:'',pass:'','Arşiv':'E:\\MamaVideo','Kapı x':'170','Bekleme sn':'45',Teslim:'380,125,240,240',Raf:'640,70,150,310','HSV alt':'0,0,195','HSV üst':'179,58,255',...read('ayar.json',{}),...read('endpoint.json',{}),sabah:cfg.times[0],ogle:cfg.times[1],aksam:cfg.times[2],zemin:cfg.zones[0].join(','),giris:cfg.zones[1].join(','),masa:cfg.zones[2].join(','),wa:false};
 let panel,child,exiting=false,restart=false,timer,image='',status='Kamera hesabını kaydedin',warning='',record=true,heartbeat=0;
 if(fs.existsSync(file))try{c=JSON.parse(safeStorage.decryptString(fs.readFileSync(file)))}catch{status='Hesap açılamadı • yeniden kaydedin'}
 let reviewWait;
 function review(time){
  if(!child||!c.pass||child.stdin.writableEnded)return Promise.resolve({error:'Kamera bağlantısı yok. F8 ile kamera hesabını ve kaydı kontrol edin.'});
  if(reviewWait)return Promise.resolve({error:'Klip hazırlanıyor. Biraz sonra tekrar deneyin.'});
  return new Promise(resolve=>{
   const token=Date.now();
   const timeout=setTimeout(()=>{reviewWait=null;resolve({error:'Kayıt okunamadı. Yeniden deneyin.'})},45000);
   reviewWait={token,finish:v=>{clearTimeout(timeout);reviewWait=null;resolve(v)}};
   child.stdin.write(JSON.stringify({review:time,token})+'\n');
  });
 }
 function launch(){
  clearTimeout(timer);
  if(exiting||child)return;
  if(c.pass)status='Bağlanıyor…';
  const exe=app.isPackaged?path.join(process.resourcesPath,'GallusVideo.exe'):path.join(__dirname,'..','build','GallusVideo.exe');
  if(!fs.existsSync(exe)){status='Video bileşeni eksik • kurulum klasörünü kontrol edin';return}
  child=spawn(exe,[],{windowsHide:true,stdio:['pipe','pipe','ignore'],env:{...process.env,PYTHONUTF8:'1'}});
  child.on('error',()=>status='Video bileşeni başlatılamadı');
  child.stdin.on('error',()=>{});
  if(c.pass)child.stdin.write(JSON.stringify({...c,record})+'\n');else child.stdin.end('null\n');
  require('readline').createInterface({input:child.stdout}).on('line',line=>{
   try{
    const [k,v]=JSON.parse(line);
    if(k==='review'&&reviewWait&&reviewWait.token===v.token)reviewWait.finish(v);
    if(k==='state'){status=v;heartbeat=Date.now()}
    if(k==='frame')image=v;
    if(k==='status'){status=v;image=''}
    if(k==='warning'||k==='alarm')warning=v;
    if(k==='alarm'&&v.includes('POS'))shell.beep();
   }catch{}
  });
  child.once('close',()=>{
   child=null;image='';
   if(exiting)return;
   if(restart){restart=false;launch();return}
   if(c.pass)status='Video bileşeni durdu • disk ve klasör izinlerini kontrol edin';
   timer=setTimeout(launch,c.pass?15000:300000);
  });
 }
 function change(){
  image='';status='Yenileniyor…';warning='';
  if(child){restart=true;if(!child.stdin.writableEnded)child.stdin.end('\n')}else launch();
 }
 function show(){
  if(panel&&!panel.isDestroyed()){panel.show();panel.focus();return}
  panel=new BrowserWindow({parent:main,title:'Gallus Mama POS • Kamera',width:1190,height:820,minWidth:900,minHeight:640,autoHideMenuBar:true,webPreferences:{preload:path.join(__dirname,'video-preload.js'),sandbox:true,contextIsolation:true,nodeIntegration:false}});
  panel.webContents.setWindowOpenHandler(()=>({action:'deny'}));panel.webContents.on('will-navigate',e=>e.preventDefault());
  panel.loadFile(path.join(__dirname,'video.html'));
 }
 function events(){
  try{return fs.readFileSync(path.join(dir,'events.jsonl'),'utf8').trim().split('\n').flatMap(l=>{try{return [JSON.parse(l)]}catch{return []}})}catch{return []}
 }
 function videos(){
  try{return fs.readdirSync(c['Arşiv']).filter(n=>/^mama-[a-f0-9]{32}\.mkv$/.test(n)).map(n=>{
   const p=path.join(c['Arşiv'],n);
   return [new Date(fs.statSync(p).mtimeMs+10800000).toISOString().slice(0,19).replace('T',' '),'','Sürekli kayıt',p];
  })}catch{return []}
 }
 let files=[];
 ipcMain.removeHandler('gallus-video');
 ipcMain.handle('gallus-video',async(e,action,data)=>{
  if(!panel||panel.isDestroyed()||e.sender!==panel.webContents||e.senderFrame!==panel.webContents.mainFrame)return;
  try{
   if(action==='init'){const {pass,...rest}=c;return {...rest,saved:!!pass}}
   if(action==='save'){
    const next={...c};for(const k of Object.keys(c))if(Object.hasOwn(data,k))next[k]=data[k];
    if(!next.pass && next.host===c.host && next.user===c.user)next.pass=c.pass;
    const setup=validate(next);
    if(!safeStorage.isEncryptionAvailable())throw Error('Windows şifreleme kullanılamıyor.');
    fs.mkdirSync(next['Arşiv'],{recursive:true});fs.accessSync(next['Arşiv'],fs.constants.W_OK);
    fs.writeFileSync(file+'.tmp',safeStorage.encryptString(JSON.stringify(next)));fs.renameSync(file+'.tmp',file);
    fs.writeFileSync(path.join(dir,'temizlik.json'),JSON.stringify(setup));
    c=next;record=true;change();
    fetch('http://127.0.0.1:18429/api/camera/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:true,host:c.host,username:c.user,password:c.pass,record_stream:'/'+c.stream,recording_dir:c['Arşiv'],motion_record_duration_seconds:180})}).catch(()=>{});
    return {host:c.host,stream:c.stream};
   }
   if(action==='toggle'){record=!record;change()}
   if(action==='folder'){const result=await dialog.showOpenDialog(panel,{properties:['openDirectory','createDirectory']});return result.filePaths[0]}
   if(action==='archive'){
    files=events().concat(videos()).sort((a,b)=>b[0].localeCompare(a[0],'tr'));
    return files.map(([t,id,msg,f],i)=>[t,id,msg,f&&fs.existsSync(f)?i:-1]);
   }
   if(action==='play'){
    const f=files[data]?.[3];
    if(!f||!/^mama-[a-f0-9]{32}\.(mkv|mp4)$/.test(path.basename(f))||!fs.existsSync(f))return {error:'Video bulunamadı.'};
    if(await shell.openPath(f))return {error:'Video oynatıcıyı kontrol edin.'};
   }
   if(action==='state'){
    let free='—';try{const s=fs.statfsSync(c['Arşiv']);free=(s.bavail*s.bsize/1e9).toFixed(1)+' GB'}catch{}
    return {status:summary(),warning,record,image,free,folder:c['Arşiv']};
   }
  }catch(err){return {error:err.code?'Disk yolu ve yazma izinlerini kontrol edin.':err.message}}
 });
 function summary(){return status.startsWith('Canlı')&&Date.now()-heartbeat>8000?'Görüntü gecikti • bağlantı kontrol ediliyor':status}
 main.webContents.on('before-input-event',(event,input)=>{if(input.key==='F8'&&input.type==='keyDown'){event.preventDefault();show()}});
 main.once('closed',()=>{exiting=true;clearTimeout(timer);if(child&&!child.stdin.writableEnded)child.stdin.end('\n')});
 app.once('before-quit',()=>{exiting=true;clearTimeout(timer);if(child&&!child.stdin.writableEnded)child.stdin.end('\n')});
 launch();return {show,summary,review};
};
