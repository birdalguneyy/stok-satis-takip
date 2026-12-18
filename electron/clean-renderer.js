const $=id=>document.getElementById(id),v=document.querySelector('video');
let watched=false,id;
function enable(){$('ok').disabled=!watched||document.querySelectorAll('input:checked').length!==3}
$('close').onclick=()=>clean('close');
$('load').onclick=async()=>{
 watched=false;enable();$('load').disabled=true;$('play').hidden=true;v.hidden=true;v.pause();v.removeAttribute('src');
 $('note').textContent='Tur kaydı hazırlanıyor…';
 const r=await clean('clip');$('load').disabled=false;
 if(!r?.video){$('note').textContent=r?.error||'Kayıt bulunamadı.';return}
 id=r.id;v.src='data:video/webm;base64,'+r.video;v.hidden=false;$('play').hidden=false;
 $('note').textContent='Kayıt sonu '+r.end+' TSİ • Görüntüyü sonuna kadar izleyin.';
};
$('play').onclick=()=>v.play();
v.onended=()=>{if(v.currentTime>0){watched=true;enable();$('play').textContent='Tekrar izle'}};
v.onerror=()=>{$('note').textContent='Görüntü oynatılamadı. Yeni kaydı deneyin.';watched=false;enable()};
$('ok').onclick=async()=>{
 if(watched&&await clean('accept',id)){
  $('title').textContent+=' • OK';$('note').textContent='Üç görev ve video onaylandı.';
  document.querySelectorAll('input,button').forEach(b=>b.disabled=true);
  setTimeout(()=>clean('close'),1500);
 }
};
clean('init').then(({r,tasks,dirt,motion})=>{
 $('info').textContent=(dirt?'Zeminde değişim var. Kontrol edin. ':'')+(motion?.length?'Hareket görülen görev alanları • '+motion.join(', ')+'. ':'')+'Kamera hareketi temizlik kanıtı değildir.';
 if(!r){$('close').textContent='Kapat';$('load').hidden=$('ok').hidden=true;return}
 $('title').textContent=r.name+' • Temizlik kontrolü';
 tasks.forEach((t,i)=>{
  const l=document.createElement('label'),b=document.createElement('input');b.type='checkbox';b.checked=r.checks[i];
  b.onchange=async()=>{await clean('check',{i,value:b.checked});enable()};
  l.append(b,' '+t);$('jobs').append(l);
 });
 $('load').click();
});
