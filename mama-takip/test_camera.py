from MamaTakip import *
from unittest.mock import patch,MagicMock
import tempfile
t=epoch('2026-12-18 12:00:00')
d=dict(time=t+50,busy=False,invalid=False,floor=None,sales=[])
def result(**kw):return match({**d,**kw},t+51,t-100,t+45)
assert result().startswith('Satış bulunamadı')
assert result(busy=True).startswith('POS')
assert result(time=t).startswith('POS')
assert result(invalid=True).startswith('POS')
r=dict(id=15,sold_at=stamp(t+38))
assert result(sales=[r])=='Olası satış #15'
assert result(sales=[r,r]).startswith('İncele')
assert result(floor=stamp(t)).startswith('İncele')
a=Track(1,t)
assert not a.step(80,t,150,False)
assert a.step(170,t+1,150,False)=='Giriş'
a.step(240,t+2,150,True)
assert a.step(225,t+3,150,True)=='Poşet adayı'
assert a.step(90,t+4,150,False)=='Poşetli çıkış adayı'
with tempfile.TemporaryDirectory() as tmp:
 p=Path(tmp)/'test.mp4'
 frames=[(t-15+i/5,cv.imencode('.jpg',np.full((450,800,3),i,np.uint8))[1].tobytes()) for i in range(151)]
 encode(frames,t,p)
 cap=cv.VideoCapture(str(p))
 assert cap.isOpened() and cap.get(cv.CAP_PROP_FRAME_COUNT)==150 and cap.get(cv.CAP_PROP_FPS)==5
 cap.release()
 with patch.dict(os.environ,MAMA_PHONE_ID='1',MAMA_TOKEN='test',MAMA_TO='2',MAMA_VERSION='v1.0'),patch('requests.post') as m:
  m.return_value.json.side_effect=[{'id':'123'},{'messages':[{}]}]
  send(p,stamp(t))
  assert m.call_count==2 and m.call_args.kwargs['json']['video']['caption']==stamp(t)
print('OK - 30 s, 150 frames, POS, track, mock')
import bakim as b
with tempfile.TemporaryDirectory() as tmp:
 d=Path(tmp)
 old,new,other,replaced=[b.media(d,'.mkv') for _ in range(4)]
 for f in [old,new,other,replaced]:f.write_bytes(b'test')
 for f in [old,replaced]:b.own(d,f)
 replaced.write_bytes(b'backup')
 now=time.time()
 with patch('time.time',return_value=now+10):b.own(d,new)
 b.prune(d,now+72*3600+1)
 assert not old.exists() and new.exists() and other.exists() and replaced.exists()
 e=b.Evidence(d);a=np.zeros((450,800),np.uint8)
 e.update(a,now);a[330:350,200:260]=255
 for i in range(1,100):e.update(a,now+i)
 assert json.loads((d/'evidence.json').read_text())['dirt']
 a[:]=255;e.update(a,now+101)
 evidence=json.loads((d/'evidence.json').read_text())
 assert not evidence['dirt'] and all(evidence['motion'])
 p=d/'sample.mp4'
 encode(frames,t,p)
 stop=MagicMock();stop.is_set.side_effect=lambda:False
 class Once:
  done=False
  def is_set(self):return self.done
  def wait(self,s):self.done=True
 folder=d/'video';folder.mkdir()
 q=queue.Queue()
 import MamaTakip as mt
 mt.D=d
 assert mt.address(dict(host='127.0.0.1',user='a@b',**{'pass':'x:/#%'},stream='stream1')).endswith('a%40b:x%3A%2F%23%25@127.0.0.1:554/stream1')
 assert list(mt.frames({'source':str(p),'Kayıt':True},folder,threading.Event(),q))
 while not q.empty():
  k,v=q.get()
  assert k=='state' or v.startswith('Görüntü kesildi'),v
 if os.getenv('GALLUS_SAMPLE'):shutil.copyfile(p,os.getenv('GALLUS_SAMPLE'))
 assert q.empty(),list(q.queue)
 archive=next(folder.glob('*.mkv'))
 def read(f):
  with b.av.open(str(f)) as src:return [a.to_ndarray(format='gray').tobytes() for a in src.decode(video=0)]
 assert read(p)==read(archive) and len(read(archive))==150
 print('retention, evidence, 150 identical frames OK')

 proof=mt.review(d,time.time(),time.time())
 assert proof.get('video'),proof.get('error')
 import io
 with b.av.open(io.BytesIO(mt.base64.b64decode(proof['video']))) as stream:
  assert sum(1 for _ in stream.decode(video=0))>=230
 assert 'error' in mt.review(d,time.time()+900,time.time()+900)
 print('review OK')
