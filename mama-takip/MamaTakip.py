import bakim
import os, time, json, sys, threading, subprocess, queue, winsound
from datetime import datetime,timezone,timedelta
from pathlib import Path
from collections import deque


import cv2 as cv,numpy as np

import requests
D=Path(os.environ['LOCALAPPDATA'])/'MamaTakip'
TZ=timezone(timedelta(hours=3))
def stamp(t):return datetime.fromtimestamp(t,TZ).strftime('%Y-%m-%d %H:%M:%S')
def epoch(s):
 d=datetime.fromisoformat(s)
 return (d if d.tzinfo else d.replace(tzinfo=TZ)).timestamp()
def match(data,now,start,end,uncertain=False):
 try:
  if not 0<=now-data['time']<=16 or data['time']<end or data['busy'] or data['invalid']:return 'POS kesintisi / kuyruk'
  if data['floor'] and epoch(data['floor'])>=start:return 'İncele • liste sınırı'
  ids=[str(r['id']) for r in data['sales'] if start<=epoch(r['sold_at'])<=end]
  if uncertain or len(ids)>1:return 'İncele • belirsiz '+','.join(ids)
  return 'Olası satış #'+ids[0] if ids else 'Satış bulunamadı • incele'
 except Exception:return 'POS verisi eksik'
def pos():
 try:return json.loads((D/'pos.json').read_text())
 except Exception:return {}
def send(file,caption):
 token,phone,to,version=[os.environ['MAMA_'+x] for x in ('TOKEN','PHONE_ID','TO','VERSION')]
 if not phone.isdigit() or not to.isdigit() or not __import__('re').fullmatch(r'v\d+\.\d+',version):raise ValueError()
 base=f'https://graph.facebook.com/{version}/{phone}/'
 def post(route,**kw):
  r=requests.post(base+route,headers={'Authorization':'Bearer '+token},timeout=40,allow_redirects=False,**kw)
  r.raise_for_status()
  return r.json()
 with file.open('rb') as f:mid=post('media',data={'messaging_product':'whatsapp','type':'video/mp4'},files={'file':('olay.mp4',f,'video/mp4')})['id']
 post('messages',json={'messaging_product':'whatsapp','to':to,'type':'video','video':{'id':mid,'caption':caption}})['messages']
def encode(frames,t,path):
 binary=next((Path(getattr(sys,'_MEIPASS',Path(__file__).parent)) ).glob('ffmpeg*.exe'),None)
 if not binary:
  import imageio_ffmpeg
  binary=imageio_ffmpeg.get_ffmpeg_exe()
 if len(frames)<2 or frames[0][0]>t-14.5 or frames[-1][0]<t+14.5 or any(b[0]-a[0]>1.5 for a,b in zip(frames,frames[1:])):raise ValueError()
 j=0
 with subprocess.Popen([str(binary),'-loglevel','error','-f','image2pipe','-framerate','5','-vcodec','mjpeg','-i','-','-c:v','libx264','-pix_fmt','yuv420p','-preset','veryfast',str(path)],stdin=subprocess.PIPE,creationflags=0x08000000) as proc:
  for i in range(150):
   while j+1<len(frames) and frames[j+1][0]<=t-15+i/5:j+=1
   proc.stdin.write(frames[j][1])
  proc.stdin.close()
  if proc.wait():raise RuntimeError()
class Track:
 def __init__(self,n,t):
  self.n=n;self.last=t;self.x=None;self.enter=None;self.bag=False;self.hit=0;self.uncertain=False;self.shelf=False
 def step(self,x,t,door,bag):
  event=''
  if self.x is None:self.x=x
  if self.x<door-8 and x>door+8 and not self.enter:
   self.enter=t;event='Giriş'
  if self.enter:
   self.hit=self.hit+1 if bag else 0
   if self.hit==2 and not self.bag:self.bag=True;event='Poşet adayı'
   if self.x>door+8 and x<door-8:
    event='Poşetli çıkış adayı' if self.bag else 'Çıkış'
    self.enter=None
  if abs(x-door)>8:self.x=x
  self.last=t
  return event
def camera(cfg,out,stop):
 path=Path(cfg['Arşiv']);path.mkdir(parents=True,exist_ok=True)
 ring=deque();pending=[];tracks=[];count=0;rec=None;segment=''
 hog=cv.HOGDescriptor();hog.setSVMDetector(cv.HOGDescriptor_getDefaultPeopleDetector())
 door=int(cfg['Kapı x']);delay=int(cfg['Bekleme sn'])
 def zone(k):return list(map(int,cfg[k].split(',')))
 sx,sy,sw,sh=zone('Raf');bx,by,bw,bh=zone('Teslim')
 low=np.array(zone('HSV alt'));high=np.array(zone('HSV üst'))
 def log(t,n,msg,file=''):out.put(('log',[stamp(t),str(n),msg,str(file)]))
 def finish(e,frames,result):
  t,n=e[:2];file=bakim.media(path,'.mp4')
  try:encode(frames,t,file);bakim.own(D,file)
  except Exception:bakim.own(D,file);log(t,n,result+' • klip eksik');return
  log(t,n,result,file)
  if cfg['WhatsApp'] and result.startswith('Satış bulunamadı'):
   try:send(file,stamp(t)+' TSİ • '+result);log(t,n,'WhatsApp API kabul etti',file)
   except Exception:log(t,n,'WhatsApp gönderilemedi',file)
 def check(now):
  for e in pending[:]:
   t,n,start,amb,frames=e
   if now<t+delay+6:continue
   result=match(pos(),now,start,t+delay,amb)
   if result.startswith('POS') and now<t+delay+60:continue
   pending.remove(e)
   if not result.startswith('Olası'):
    log(t,n,result)
    out.put(('alarm',stamp(t)+'  '+result))
    if not result.startswith('POS'):
     f=D/('alert-'+str(time.time_ns())+'.txt');tmp=f.with_suffix('.tmp')
     tmp.write_text(stamp(t)+'  '+result,encoding='utf8');tmp.replace(f)
   threading.Thread(target=finish,args=(e,frames,result),daemon=True).start()
 evidence=bakim.Evidence(D)
 try:
  last=0;baseline=None;changed=0
  for img in frames(cfg,path,stop,out):
    now=time.time()
    if now-last>2:tracks.clear();baseline=None;ring.clear()
    if now-last<.19:continue
    last=now;check(now)
    img=cv.resize(img,(800,450))
    jpg=cv.imencode('.jpg',img,[cv.IMWRITE_JPEG_QUALITY,80])[1].tobytes()
    ring.append((now,jpg))
    while ring and now-ring[0][0]>16:ring.popleft()
    for e in pending:
     if now<=e[0]+15.4:e[4].append((now,jpg))
    gray=cv.cvtColor(img,cv.COLOR_BGR2GRAY)
    evidence.update(gray,now)
    patch=cv.GaussianBlur(gray[sy:sy+sh,sx:sx+sw],(9,9),0)
    rects,_=hog.detectMultiScale(cv.resize(gray,(560,315)),winStride=(8,8),scale=1.08)
    tracks=[a for a in tracks if now-a.last<2]
    used=set();blocked=False
    for box in rects:
     x,y,w,h=[int(i/.7) for i in box];cx=x+w//2
     a=min((a for a in tracks if a not in used and abs(cx-a.cx)<110 and abs(y-a.y)<100),key=lambda a:abs(cx-a.cx)+abs(y-a.y),default=None)
     if not a:count+=1;a=Track(count,now);tracks.append(a)
     used.add(a);a.cx=cx;a.y=y
     if len(rects)>1:a.uncertain=True
     near=x<sx+sw and x+w>sx and y<sy+sh and y+h>sy
     blocked|=near
     if near and a.enter and not a.shelf:log(now,a.n,'Raf yakınında');a.shelf=True
     roi=img[max(by,y+h//3):min(by+bh,y+h),max(bx,x-15):min(bx+bw,x+w+15)]
     bag=roi.size>0 and cv.countNonZero(cv.inRange(cv.cvtColor(roi,cv.COLOR_BGR2HSV),low,high))>500
     start=a.enter
     event=a.step(cx,now,door,bag)
     if event:log(now,a.n,event)
     if event.startswith('Poşetli'):
      for old in pending:old[3]=True
      pending.append([now,a.n,max(start,now-180),a.uncertain or bool(pending),list(ring)])
      tracks.remove(a)
     elif event=='Çıkış':tracks.remove(a)
     cv.rectangle(img,(x,y),(x+w,y+h),(0,220,180),2);cv.putText(img,str(a.n),(x,y+20),0,.6,(0,255,255),2)
    if not blocked:
     if baseline is None:baseline=patch
     changed=changed+1 if np.mean(cv.absdiff(patch,baseline)>32)>.16 else 0
     if changed>=10:log(now,'-','Raf değişimi • kontrol');baseline=patch;changed=0
    cv.line(img,(door,0),(door,450),(255,200,0),2)
    for x,y,w,h in [(sx,sy,sw,sh),(bx,by,bw,bh)]:cv.rectangle(img,(x,y),(x+w,y+h),(0,180,255),2)
    if out.qsize()<4:out.put(('frame',img))
 except Exception as ex:out.put(('status','Analiz durdu • '+type(ex).__name__))
 finally:
  for e in pending:log(e[0],e[1],'İnceleme yarım kaldı')
import av,base64,shutil,socket
from urllib.parse import quote
def address(c):
 return 'rtsp://'+quote(c['user'],safe='')+':'+quote(c['pass'],safe='')+'@'+c['host']+':554/'+c['stream']
def problem(ex):
 code=getattr(ex,'errno',0)
 if code==825242872 or '401' in str(ex) or 'unauthorized' in str(ex).lower():return '401 • Tapo DVR/NAS kamera hesabının kullanıcı adı ve parolasını kontrol edin.'
 if '404' in str(ex):return '404 • Diğer akışı seçin.'
 if isinstance(ex,TimeoutError):return 'Zaman aşımı • Aynı ağı ve kamera IP adresini kontrol edin.'
 if isinstance(ex,ConnectionRefusedError):return '554 kapalı • Kamerada RTSP erişimini kontrol edin.'
 return 'Akış açılamadı • Kamera hesabını kontrol edin, VLC’yi kapatıp diğer akışı deneyin.'
def frames(c,path,stop,out):
 # Demux once. The analytics consumer may drop frames, the muxer never waits for HOG.
 q=queue.Queue(1)
 def pump():
  while not stop.is_set():
   dest=None;target=None
   def close():
    nonlocal dest
    if dest:
     obj=dest;dest=None
     try:obj.close()
     finally:bakim.own(D,target)
   try:
    if 'source' not in c:
     with socket.create_connection((c['host'],554),timeout=4):pass
    with av.open(c.get('source') or address(c),options={'rtsp_transport':'tcp'},timeout=(6,6)) as src:
     video=src.streams.video[0];last=0;fail=0
     for packet in src.demux(video):
      if stop.is_set():break
      if packet.dts is None:continue
      images=packet.decode()
      now=time.monotonic()
      if c['Kayıt'] and now>=fail:
       try:
        if packet.is_keyframe and (not dest or now-start>=60):
         close()
         if shutil.disk_usage(path).free<256*1024**2:raise OSError()
         target=bakim.media(path,'.mkv');start=now
         dest=av.open(str(target),'w');stream=dest.add_stream_from_template(video)
         offset=packet.dts
        if dest:
         packet.dts-=offset
         if packet.pts is not None:packet.pts-=offset
         packet.stream=stream;dest.mux(packet)
       except Exception:
        fail=now+15;close()
      if images and now-last>.18:
       last=now
       if q.empty():q.put(images[-1].to_ndarray(format='bgr24'))
       out.put(('state','Canlı • '+('Kayıt açık' if dest else 'Kayıt bekliyor • disk ve klasörü kontrol edin' if c['Kayıt'] else 'Kayıt duraklatıldı')))
     if not stop.is_set():out.put(('status','Görüntü kesildi • bağlantı yenileniyor'))
   except Exception as ex:out.put(('status',problem(ex)))
   finally:
    try:close()
    except Exception:out.put(('status','Kayıt kapanamadı • diski kontrol edin'))
   if 'source' in c:break
   stop.wait(10)
 worker=threading.Thread(target=pump,daemon=True);worker.start()
 try:
  while not stop.is_set():
   try:yield q.get(timeout=.4)
   except queue.Empty:
    if not worker.is_alive():break
 finally:stop.set();worker.join(14)
def review(d,roundtime,now):
 # Only finalized recordings of this installation in the current round window.
 db=bakim.registry(d)
 try:rows=db.execute("SELECT path,identity,ended FROM media WHERE ended BETWEEN ? AND ? ORDER BY ended DESC",(max(roundtime-600,now-900),now)).fetchall()
 finally:db.close()
 for name,key,ended in rows:
  path=Path(name)
  if path.suffix!='.mkv' or not path.is_file() or path.is_symlink() or path.resolve()!=path or bakim.identity(path)!=key:continue
  binary=next(Path(getattr(sys,'_MEIPASS',Path(__file__).parent)).glob('ffmpeg*.exe'),None)
  if not binary:
   import imageio_ffmpeg
   binary=imageio_ffmpeg.get_ffmpeg_exe()
  result=subprocess.run([str(binary),'-v','error','-nostdin','-sseof','-30','-i',name,'-an','-vf','fps=8,scale=720:-2','-c:v','libvpx','-deadline','realtime','-cpu-used','8','-b:v','650k','-f','webm','pipe:1'],capture_output=True,timeout=40,creationflags=0x08000000)
  if result.returncode==0 and result.stdout:
   return dict(video=base64.b64encode(result.stdout).decode(),end=stamp(ended),id=path.stem)
 return dict(error='Bu tur için tamamlanmış kayıt yok. Kamerayı ve kaydı kontrol edip bir dakika sonra yeniden deneyin.')
def service():
 D.mkdir(exist_ok=True)
 sys.stdin.reconfigure(encoding='utf8');sys.stdout.reconfigure(encoding='utf8')
 c=json.loads(sys.stdin.readline());stop=threading.Event();q=queue.Queue()
 def read():
  for line in sys.stdin:
   if not line.strip():break
   try:
    request=json.loads(line)
    if 'review' in request:
     def job(r):
      try:response=review(D,r['review'],time.time())
      except Exception:response={'error':'Kayıt okunamadı. Yeni kayıtla tekrar deneyin.'}
      q.put(('review',dict(response,token=r['token'])))
     threading.Thread(target=job,args=(request,),daemon=True).start()
   except Exception:pass
  stop.set()

 def emit(k,v):print(json.dumps([k,v]),flush=True)
 def prune():
  try:bakim.prune(D,time.time())
  except Exception:emit('warning','72 saatlik temizlik başarısız')
 prune()
 if not c:return
 threading.Thread(target=read,daemon=True).start()
 c['Kayıt']=c.get('record',True);c['WhatsApp']=c.get('wa',False)
 th=threading.Thread(target=camera,args=(c,q,stop),daemon=True);th.start()
 last=cleanup=0
 try:
  while th.is_alive() or not q.empty():
   now=time.time()
   if now-last>3:
    last=now;(D/'active').touch()
    if now-cleanup>=300:cleanup=now;prune()
   try:k,v=q.get(timeout=.3)
   except queue.Empty:continue
   if k=='frame':v=base64.b64encode(cv.imencode('.jpg',v,[cv.IMWRITE_JPEG_QUALITY,73])[1]).decode()
   if k=='log':
    with (D/'events.jsonl').open('a',encoding='utf8') as f:f.write(json.dumps(v)+'\n')
   emit(k,v)
 finally:stop.set();th.join(15)
if __name__=='__main__':service()
