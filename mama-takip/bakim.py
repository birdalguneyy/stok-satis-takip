import sqlite3,time,os,json,uuid,re
from pathlib import Path
import numpy as np
import cv2 as cv
import av
def registry(d):
 db=sqlite3.connect(d/'owned.sqlite')
 db.execute('CREATE TABLE IF NOT EXISTS media(path TEXT PRIMARY KEY,identity TEXT,ended REAL)')
 return db
def identity(p):
 s=p.stat()
 return str((s.st_dev,s.st_ino,s.st_ctime_ns,s.st_size,s.st_mtime_ns))
def own(d,p):
 if not p.is_file():return
 db=registry(d)
 with db:db.execute('INSERT OR REPLACE INTO media VALUES(?,?,?)',(str(p.resolve()),identity(p),time.time()))
 db.close()
def prune(d,now):
 db=registry(d)
 with db:
  for name,key in db.execute('SELECT path,identity FROM media WHERE ended<?',(now-72*3600,)).fetchall():
   p=Path(name)
   try:
    if not re.fullmatch(r'mama-[a-f0-9]{32}\.(mkv|mp4)',p.name):continue
    if p.is_symlink() or p.resolve()!=p or identity(p)!=key:continue
    p.unlink()
   except FileNotFoundError:pass
   except OSError:continue
   db.execute('DELETE FROM media WHERE path=?',(name,))
 db.close()
def media(root,ext):return root/('mama-'+uuid.uuid4().hex+ext)
def save(d,name,data):
 f=d/name;tmp=f.with_suffix('.tmp')
 tmp.write_text(json.dumps(data));tmp.replace(f)
default={'times':['09:00','12:00','18:50'],'zones':[[180,320,300,110],[0,260,150,180],[500,240,210,100]]}
def options(d):
 try:return json.loads((d/'temizlik.json').read_text())
 except Exception:return default
class Evidence:
 def __init__(self,d):
  self.d=d;self.prev=None;self.last=[0]*3;self.since=0;self.sent=0
 def update(self,gray,t):
  if self.prev is not None and t-self.sent<1:return
  zones=options(self.d)['zones']
  parts=[cv.resize(gray[y:y+h,x:x+w],(80,60)) for x,y,w,h in zones]
  if self.prev is None or zones!=self.zones or t-self.sent>5:
   self.prev=parts;self.base=parts[0];self.since=0;self.zones=zones;self.last=[0]*3
  for i,a in enumerate(parts):
   if np.mean(cv.absdiff(a,self.prev[i])>24)>.07:self.last[i]=t
  diff=np.mean(cv.absdiff(parts[0],self.base)>38)
  if .015<diff<.22 and t-self.last[0]>15:self.since=self.since or t
  else:self.since=0
  self.prev=parts;self.sent=t
  save(self.d,'evidence.json',dict(time=t,motion=[bool(v and t-v<300) for v in self.last],dirt=bool(self.since and t-self.since>=90)))
