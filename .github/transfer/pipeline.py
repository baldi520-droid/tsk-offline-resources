"""Non-publishing build pipeline. Storage adapter is supplied by the runner."""
import hashlib, io, json, re, shutil, tempfile, zipfile
from pathlib import Path
from batch305 import Schedule, check, sha, positive, SHARDS, FIELDS, PILOT, filename
from convert import Archive, ROOT, FORBIDDEN, load, digest

MARK = re.compile(r'check-([0-9]{2})\.json')
PREVIEW = 'candidate-metadata.zip'
MIB = 1 << 20

def encoded(v):
    return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(',',':'), allow_nan=False).encode('utf-8')

def fingerprint(b):
    return hashlib.sha256(b).hexdigest()

class Flow:
    def __init__(self, io_api, units, work):
        self.api = io_api
        self.s = Schedule(units)
        self.tmp = work
        self.by_unit, self.meta = {}, {}

    def inventory(self):
        units, meta, used = [], {}, set()
        for a in self.api.assets():
            name, aid = a['name'], a['id']
            check(positive(aid) and aid not in used and aid not in self.s.old_ids, 'asset collision')
            used.add(aid)
            check(a.get('uploader',{}).get('login') == 'github-actions[bot]' and a['state']=='uploaded','foreign or partial attachment')
            m = MARK.fullmatch(name)
            if m or name == PREVIEW:
                check(name not in meta and (not m or int(m[1]) <= SHARDS), 'unexpected checkpoint')
                check(positive(a['size']) and a['size'] <= (32 if not m else 3)*MIB and re.fullmatch('sha256:[0-9a-f]{64}',a.get('digest') or ''), 'checkpoint size or hash')
                meta[name]=a
            else:
                units.append(a)
        self.by_unit=self.s.inventory(units)
        self.meta=meta

    def readback(self,a,sink=None):
        # Read via draft access, never assume an anonymous draft is downloadable.
        expected=a['size']; n=0; h=hashlib.sha256()
        def feed(chunk):
            nonlocal n
            n+=len(chunk)
            check(n<=expected,'extra data')
            h.update(chunk)
            if sink is not None: sink.write(chunk)
        self.api.readback(a,feed)
        check(n==expected and 'sha256:'+h.hexdigest()==a['digest'], 'readback failed')
        return n,h.hexdigest()

    def metadata(self,name,body=None):
        if name not in self.meta:
            check(body is not None, 'missing checkpoint')
            with tempfile.TemporaryDirectory(dir=self.tmp) as td:
                p=Path(td)/name; p.write_bytes(body)
                self.api.upload(p)
            self.inventory()
        asset=self.meta[name]
        check(body is None or (len(body)==asset['size'] and 'sha256:'+fingerprint(body)==asset['digest']),'checkpoint conflict')
        buf=io.BytesIO();self.readback(asset,buf)
        return buf.getvalue()

    def build(self,uid,stage):
        row=self.s.source[uid]
        self.api.start_unit(uid)
        with tempfile.TemporaryDirectory(dir=self.tmp) as temp:
            td=Path(temp); reads=[]
            def get(start,end,out):
                check(0<=start<end<=row['archive_bytes'],'invalid interval')
                reads.append((start,end))
                self.api.fetch(row,start,end,out)
            arc=Archive(td,row,get,self.api.origin)
            p=td/'stage.zip';arc.build(p)
            check(all(not (lo<y and hi>x) for lo,hi in reads for x,y in (arc.ranges[k] for k in arc.omit)),'excluded interval touched')
            h=digest(p);size=p.stat().st_size;name=arc.filename(h)
            expected=dict(id=uid,manifest_sha256=arc.msha,archive_bytes=size,archive_sha256=h)
            check(name==filename(expected) and 0<size<420*MIB,'invalid package')
            existing=self.by_unit.get(uid)
            choice=self.s.compare(uid,expected,existing)
            stats=dict(id=uid,episode_count=row['episode_count'],omitted=len(arc.omit),selected_files=len(arc.names),output_bytes=size,intervals=len(reads))
            if not stage:
                return stats
            if choice=='missing':
                export=td/name;p.rename(export)
                self.api.upload(export)
                self.inventory()
            a=self.by_unit[uid]
            self.s.compare(uid,expected,a)
            n,hexhash=self.readback(a)
            verified=self.s.confirmed(uid,arc.row(a,h),a,n,hexhash)
            self.api.progress('verified',uid)
            return verified,n,hexhash,arc.manifest

    def probe(self):
        result=[]
        for uid in self.s.group(0):
            info=self.build(uid,False);result.append(info)
            self.api.progress('probe',uid,info['episode_count'],info['omitted'],info['output_bytes'])
        return result

    def checkpoint(self,i):
        group=self.s.group(i);name='check-%02d.json'%i
        if name not in self.meta:
            self.api.start_batch(i)
            entries=[]
            for uid in group:
                row,n,h,manifest=self.build(uid,True)
                entries.append([row,n,h,manifest.decode('utf-8')])
            blob=encoded(dict(schema=1,batch=i,head=self.api.head,entries=entries))
            check(len(blob)<=3*MIB and not FORBIDDEN.search(blob) and self.api.origin.encode() not in blob,'checkpoint content')
            raw=self.metadata(name,blob)
        else:
            raw=self.metadata(name)
        checkpoint=load(raw); entries=checkpoint['entries']
        check(checkpoint==dict(schema=1,batch=i,head=self.api.head,entries=entries) and len(entries)==len(group), 'checkpoint scope')
        receipts=[]; manifests={}
        for uid,(row,size,h,text) in zip(group,entries):
            b=text.encode('utf-8');m=load(b)
            check(len(b)==row['manifest_bytes'] and fingerprint(b)==row['manifest_sha256'] and m['schema']==2 and m['unit_id']==uid and m['character_id']==row['character_id'] and len(m['stories'])==row['episode_count'] and m['expected_bytes']+len(b)==row['unpacked_bytes'], 'checkpoint manifest')
            check(not FORBIDDEN.search(b) and self.api.origin.encode() not in b,'checkpoint blocked')
            record=self.s.confirmed(uid,row,self.by_unit[uid],size,h)
            manifests[record['manifest_path']]=b
            receipts.append((record,size,h))
        self.api.progress('batch',i,len(group))
        return receipts, manifests

    def draft(self):
        self.api.open_draft()
        self.inventory()
        if PREVIEW in self.meta:
            check(len(self.meta)==SHARDS+2 and len(self.by_unit)==305,'preview without inventory')
        receipts=[]; files={}
        for i in range(SHARDS+1):
            result,manifests=self.checkpoint(i)
            receipts.extend(result);files.update(manifests)
        self.inventory()
        rows=self.s.complete(self.by_unit.values(),receipts)
        check(len(files)==305 and all('check-%02d.json'%i in self.meta for i in range(SHARDS+1)), 'not ready')
        # No public version promise until the public client is tested.
        candidate=dict(schema=1,revision='candidate-'+fingerprint(encoded(rows))[:16],units=rows)
        data=encoded(candidate)
        check(not FORBIDDEN.search(data) and self.api.origin.encode() not in data and len(data)<MIB, 'index content')
        files[ROOT+'index.json']=data
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,'w',compression=zipfile.ZIP_STORED) as z:
            for path,b in sorted(files.items()):
                zi=zipfile.ZipInfo(path,(2027,1,1,0,0,0));zi.external_attr=0o100644<<16
                z.writestr(zi,b)
        payload=buf.getvalue()
        check(len(payload)<=32*MIB,'unexpected preview size')
        reread=self.metadata(PREVIEW,payload)
        with zipfile.ZipFile(io.BytesIO(reread)) as z:
            check(z.namelist()==sorted(files) and all(z.read(k)==v for k,v in files.items()),'preview mismatch')
        self.api.done()
        return len(rows),sum(r['episode_count'] for r in rows),fingerprint(reread)
