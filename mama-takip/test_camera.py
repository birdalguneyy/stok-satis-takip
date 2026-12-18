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
