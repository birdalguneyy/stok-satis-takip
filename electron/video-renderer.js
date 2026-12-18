'use strict';
const $=id=>document.getElementById(id);
const inputs=['host','user','pass','stream','Arşiv'];
for(const [id,name] of Object.entries({sabah:'Açılış',ogle:'Öğle',aksam:'Kapanış',zemin:'Zemin',giris:'Dış giriş',masa:'Masalar','Kapı x':'Kapı x','Bekleme sn':'Satış bekleme süresi (sn)',Raf:'Raf',Teslim:'Teslim','HSV alt':'HSV alt','HSV üst':'HSV üst'})){
 const l=document.createElement('label'),i=document.createElement('input');l.textContent=name;i.id=id;
 if(['sabah','ogle','aksam'].includes(id))i.type='time';
 l.append(i);$(inputs.length<11?'clean':'regions').append(l);inputs.push(id);
}
let rows=[];
function list(){
 $('list').replaceChildren();
 const q=$('search').value.toLocaleLowerCase('tr');
 for(const [t,id,msg,idx] of rows.filter(r=>r.slice(0,3).join(' ').toLocaleLowerCase('tr').includes(q)).slice(0,250)){
  const div=document.createElement('div');div.textContent=t+'   '+(id?'#'+id+'   ':'')+msg;
  if(idx>=0){const b=document.createElement('button');b.textContent='Oynat';b.onclick=async()=>{const r=await video('play',idx);if(r?.error)$('err').textContent=r.error};div.append(b)}
  $('list').append(div);
 }
}
async function reload(){
 rows=await video('archive');
 const day=new Date(Date.now()+10800000).toISOString().slice(0,10);
 $('count').textContent='Bugün · '+rows.filter(r=>r[0].startsWith(day)&&r[2]==='Giriş').length+' giriş';list();
}
$('search').oninput=list;$('refresh').onclick=reload;
$('folder').onclick=async()=>{const f=await video('folder');if(typeof f==='string')$('Arşiv').value=f};
$('save').onclick=async()=>{
 const data=Object.fromEntries(inputs.map(k=>[k,$(k).value]));data.wa=$('wa').checked;
 const r=await video('save',data);$('err').textContent=r.error||'';
 if(!r.error){$('host').value=r.host;$('stream').value=r.stream;$('pass').value='';$('pass').placeholder='Windows’ta kayıtlı';reload()}
};
$('toggle').onclick=()=>video('toggle');
async function update(){
 const r=await video('state');
 $('state').textContent=r.status;$('warning').textContent=r.warning;$('disk').textContent=r.folder+'  •  Boş alan '+r.free+'  •  72 saat';
 $('toggle').textContent=r.record?'Kaydı duraklat':'Kaydı sürdür';
 const img=document.querySelector('img');img.hidden=!r.image;$('empty').hidden=!!r.image;
 if(r.image)img.src='data:image/jpeg;base64,'+r.image;
 setTimeout(update,350);
}
video('init').then(c=>{
 for(const k of inputs)$(k).value=c[k]||'';
 $('wa').checked=!!c.wa;if(c.saved)$('pass').placeholder='Windows’ta kayıtlı';
 update();reload();setInterval(reload,30000);
});
