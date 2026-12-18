import bakim
import os, time, json, sys, threading, subprocess, queue, winsound
from datetime import datetime,timezone,timedelta
from pathlib import Path
from collections import deque
import tkinter as tk
from tkinter import ttk,messagebox
import cv2 as cv,numpy as np
from PIL import Image,ImageTk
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
 done=threading.Event()
 if cfg['Kayıt']:
  rec=threading.Thread(target=bakim.record,args=(cfg['Akış'],path,D,done,out),daemon=True);rec.start()
 cap=None
 try:
  while not stop.is_set():
   check(time.time())
   cap=cv.VideoCapture(cfg['Akış'],cv.CAP_FFMPEG,[cv.CAP_PROP_OPEN_TIMEOUT_MSEC,5000,cv.CAP_PROP_READ_TIMEOUT_MSEC,5000])
   last=0;baseline=None;changed=0;tracks.clear()
   while cap.isOpened() and not stop.is_set():
    ok,img=cap.read();now=time.time()
    if not ok:break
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
   cap.release();out.put(('status','Kamera kesildi • yeniden bağlanıyor'));stop.wait(3)
 except Exception as ex:out.put(('status','Ayar / kayıt hatası • '+type(ex).__name__))
 finally:
  if cap:cap.release()
  done.set()
  if rec:rec.join(14)
  for e in pending:log(e[0],e[1],'İnceleme yarım kaldı')
def ui():
 D.mkdir(exist_ok=True)
 root=tk.Tk();root.title('Mama Takip   /   Mağaza izleme');root.configure(bg='#102c39')
 style=ttk.Style();style.theme_use('clam');style.configure('.',font=('Segoe UI',10));style.configure('Treeview',rowheight=26)
 title=tk.StringVar();tk.Label(root,textvariable=title,bg='#102c39',fg='#69e2c4',font=('Segoe UI',14,'bold'),pady=9).pack()
 panel=ttk.Frame(root,padding=10);panel.pack(side='left',fill='y')
 right=ttk.Frame(root,padding=6);right.pack(side='right',fill='both',expand=True)
 screen=tk.Canvas(right,width=800,height=450,bg='#14212b',highlightthickness=0);screen.pack()
 item=screen.create_image(0,0,anchor='nw')
 status=tk.StringVar(value='VLC’de çalışan RTSP adresini girin')
 tk.Label(right,textvariable=status,bg='#ffdfa2',pady=5).pack(fill='x')
 search=tk.StringVar()
 ttk.Label(right,text='Arşivde ara  •  tarih, saat, ziyaret veya durum     /     Klip için çift tıklayın').pack(anchor='w')
 ttk.Entry(right,textvariable=search).pack(fill='x')
 tree=ttk.Treeview(right,columns=('Zaman','No','Olay','Klip'),show='headings',height=6)
 for k,w in zip(tree['columns'],[180,60,470,70]):tree.heading(k,text=k);tree.column(k,width=w)
 tree.pack(fill='both',expand=True)
 log=D/'events.jsonl';rows=[];q=queue.Queue();stop=threading.Event();thread=None
 if log.exists():
  for l in log.read_text(encoding='utf8').splitlines():
   try:rows.append(json.loads(l))
   except ValueError:pass
 def refresh(*_):
  tree.delete(*tree.get_children())
  for i in reversed(range(len(rows))):
   r=rows[i]
   if search.get().lower() in ' '.join(r[:3]).lower():tree.insert('','end',iid=str(i),values=r[:3]+['Aç' if r[3] else ''])
 def openclip(e):
  if tree.focus():
   f=Path(rows[int(tree.focus())][3])
   if f.is_file() and f.suffix=='.mp4':os.startfile(str(f))
 tree.bind('<Double-1>',openclip);search.trace_add('write',refresh);refresh()
 fields={};config=D/'ayar.json'
 defaults={'Akış':'','Kapı x':'170','Teslim':'380,125,240,240','Raf':'640,70,150,310','HSV alt':'0,0,195','HSV üst':'179,58,255','Bekleme sn':'45','Arşiv':r'E:\MamaVideo'}
 if config.exists():defaults.update(json.loads(config.read_text(encoding='utf8')))
 for k,v in defaults.items():
  ttk.Label(panel,text=k).pack(anchor='w');fields[k]=tk.StringVar(value=v)
  ttk.Entry(panel,width=26,textvariable=fields[k],show='*' if k=='Akış' else '').pack(pady=3)
 for k in ['Kayıt','WhatsApp']:
  fields[k]=tk.BooleanVar();ttk.Checkbutton(panel,text=k,variable=fields[k]).pack(anchor='w',pady=5)
 def start():
  nonlocal thread
  if thread and thread.is_alive():return
  c={k:v.get() for k,v in fields.items()}
  try:
   assert c['Akış'].startswith(('rtsp://','rtsps://')) and 15<=int(c['Bekleme sn'])<=600 and 10<int(c['Kapı x'])<790
   for k in ['Teslim','Raf']:
    x,y,w,h=map(int,c[k].split(','));assert min(x,y)>=0 and w*h>0 and min(w,h)>0 and x+w<=800 and y+h<=450
   for k in ['HSV alt','HSV üst']:assert len(list(map(int,c[k].split(','))))==3
   Path(c['Arşiv']).mkdir(parents=True,exist_ok=True)
  except Exception:return status.set('RTSP, bölge, arşiv veya süre ayarını kontrol edin')
  config.write_text(json.dumps({k:c[k] for k in defaults if k!='Akış'}),encoding='utf8')
  stop.clear();thread=threading.Thread(target=camera,args=(c,q,stop),daemon=True);thread.start();status.set('Bağlanıyor…')
 ttk.Button(panel,text='İzlemeyi başlat',command=start).pack(fill='x',pady=8)
 ttk.Button(panel,text='Durdur',command=stop.set).pack(fill='x')
 ttk.Button(panel,text='Uyarıyı kapat',command=lambda:status.set('İzleniyor')).pack(fill='x',pady=6)
 ttk.Button(panel,text='Temizlik ayarları',command=lambda:bakim.settings(root,D)).pack(fill='x')
 def cleanup():
  try:bakim.prune(D,time.time())
  except Exception:status.set('Arşiv temizliği başarısız')
  root.after(300000,cleanup)
 cleanup()
 last=0
 def tick():
  nonlocal last
  now=time.time()
  if now-last>2:
   last=now;active=thread and thread.is_alive() and not stop.is_set()
   if active:(D/'active').touch()
   data=pos();good=0<=now-data.get('time',0)<16 and not data.get('busy') and not data.get('invalid')
   title.set('MAMA TAKİP     /     Bugün  '+str(sum(r[0][:10]==stamp(now)[:10] and r[2]=='Giriş' for r in rows))+' giriş     •     '+('POS güncel' if good else 'POS bekleniyor')+('     •     İzleme açık' if active else '     •     Durdu'))
  while not q.empty():
   key,v=q.get()
   if key=='frame':
    screen.photo=ImageTk.PhotoImage(Image.fromarray(v[:,:,::-1]));screen.itemconfigure(item,image=screen.photo)
    if status.get().startswith(('Bağlan','Kamera')):status.set('İzleniyor')
   elif key=='log':
    with log.open('a',encoding='utf8') as f:f.write(json.dumps(v)+'\n')
    rows.append(v);refresh()
   else:
    status.set(v)
    if key=='alarm':winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
  root.after(100,tick)
 def close():
  stop.set()
  if thread and thread.is_alive():root.after(200,close)
  else:tick();root.destroy()
 root.protocol('WM_DELETE_WINDOW',close);tick()
 if '--test' in sys.argv:root.after(500,close)
 root.mainloop()
if __name__=='__main__':ui()
