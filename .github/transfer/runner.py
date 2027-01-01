"""GitHub-hosted runner only. GitHub CLI handles its own login; never print subprocess output."""
import base64, io, json, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from pipeline import Flow, fingerprint, encoded, load, check, MARK, MIB
from batch305 import Schedule,Stop
from convert import Halt
TARGET='baldi520-droid/tsk-offline-resources'
REPO_ID=1520213113
BRANCH='main'
TAG='offline-library-v1'
PIN='3528ec26738c045e5f7b3783b3a61bfc5071140afaf799d2aec39ab88a0514d1'
INDEX='33f6528524c840a4f9070441543207af0255e5ca7880fb1e8b62fbe2760e112c'
RID=474194584
PATH='offline-library/v1/index.json'
BOT='github-actions[bot]'

def stream(f,start,end,total,feed):
    line=f.readline(256).strip().split()
    check(len(line)>1 and line[0].startswith(b'HTTP/') and line[1]==(b'206' if start is not None else b'200'),'response status')
    found={};remaining=65536
    while True:
        part=f.readline(8192);remaining-=len(part)
        check(remaining>0 and part.endswith(b'\n'),'oversized response')
        if not part.strip():break
        key,sep,value=part.partition(b':');key=key.lower()
        if key in (b'content-range',b'content-length',b'content-encoding'):
            check(sep and key not in found,'response mismatch');found[key]=value.strip()
    check(found.get(b'content-encoding',b'identity')==b'identity','unexpected encoding')
    count=total
    if start is not None:
        count=end-start
        check(found.get(b'content-range')==f'bytes {start}-{end-1}/{total}'.encode(),'range mismatch')
    else:check(b'content-range' not in found,'partial readback')
    check(found.get(b'content-length',str(count).encode())==str(count).encode(),'length mismatch')
    while count:
        chunk=f.read(min(count,MIB));check(chunk,'short read');feed(chunk);count-=len(chunk)
    check(not f.read(1),'excess data')

class Runner:
    def __init__(self,mode):
        e=os.environ
        check(e.get('GITHUB_ACTIONS')=='true' and e.get('HOST_KIND')=='github-hosted','not hosted')
        check(e.get('GITHUB_REPOSITORY')==TARGET and e.get('GITHUB_REPOSITORY_ID')==str(REPO_ID) and e.get('GITHUB_REF')=='refs/heads/main' and e.get('GITHUB_EVENT_NAME')=='workflow_dispatch','wrong dispatch')
        check(e.get('GITHUB_ACTOR')==e.get('GITHUB_TRIGGERING_ACTOR')==TARGET.split('/')[0] and mode in ('probe','draft'),'owner only')
        self.origin=e.get('SOURCE_REPOSITORY','');self.head=e.get('GITHUB_SHA','')
        check(fingerprint(self.origin.encode())==PIN and re.fullmatch('[a-f0-9]{40}',self.head),'source settings')
        check(all(e.get(k) for k in ('GH_TOKEN','GITHUB_TOKEN')),'missing grant')
        self.mode=mode;self.release=None;self.deadline=time.monotonic()+295*60
        self.exe=shutil.which('gh');check(self.exe,'cli unavailable')
        self.base={k:e[k] for k in ('PATH','HOME','LANG','RUNNER_TEMP') if k in e}
        self.base.update(GH_PROMPT_DISABLED='1',GH_NO_UPDATE_NOTIFIER='1',NO_COLOR='1',GH_HOST='github.com',GH_CONFIG_DIR=str(Path(e['RUNNER_TEMP'])/'clean-settings'))
        self.phase='preflight';self.uid=0
    def env(self,source):
        # Keep the two official CLI contexts separate. Never pass both to one subprocess.
        key='GH_TOKEN' if source else 'GITHUB_TOKEN'
        return {**self.base,key:os.environ[key]}
    def cmd(self,source,args,data=None,limit=16*MIB):
        run=subprocess.run([self.exe,*args],env=self.env(source),input=data,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=360)
        check(run.returncode==0 and len(run.stdout)<=limit,'cli operation')
        return run.stdout
    def api(self,source,path,data=None):
        check(path.startswith('/') and '..' not in path,'api scope')
        if data is not None:check(not source and self.mode=='draft' and path=='/releases' and data.get('draft') is True,'write blocked')
        route='repos/'+(self.origin if source else TARGET)+path
        opt=['--method','POST','--input','-'] if data is not None else ['--method','GET']
        return load(self.cmd(source,['api',route,*opt],encoded(data) if data is not None else None))
    def repository(self,source):
        name=self.origin if source else TARGET
        r=load(self.cmd(source,['api','repos/'+name]))
        check(r['full_name']==name and r['private'] is source and not r['fork'],'wrong repository')
        if not source:check(r['id']==REPO_ID and r['default_branch']==BRANCH,'target changed')
    def pin(self):
        check(self.api(False,'/git/ref/heads/main')['object']['sha']==self.head and not self.api(False,'/git/matching-refs/tags/'+TAG),'branch or tag changed')
    def index(self):
        self.phase='target-check';self.repository(False);self.pin()
        self.phase='source-check';self.repository(True)
        release=self.api(True,'/releases/'+str(RID))
        check(release['id']==RID and release['tag_name']==TAG,'wrong source release')
        self.phase='source-index'
        r=self.api(True,'/contents/'+PATH)
        check(r['path']==PATH and r['encoding']=='base64' and r['type']=='file','source file')
        b=base64.b64decode(''.join(r['content'].split()),validate=True)
        check(len(b)==r['size'] and fingerprint(b)==INDEX,'index pin')
        data=load(b);check(data['schema']==1,'index schema')
        schedule=Schedule(data['units'])
        self.phase='source-inventory';assets=self.list_assets(True,RID)
        mapper={a['id']:a for a in assets}; check(len(mapper)==len(assets),'duplicate source asset')
        for x in schedule.source.values():
            a=mapper[x['archive_asset_id']]
            check(a['state']=='uploaded' and a['size']==x['archive_bytes'] and a.get('digest') in (None,'','sha256:'+x['archive_sha256']),'source mismatch')
        self.progress('snapshot',len(schedule.source))
        return tuple(schedule.source.values())
    def list_assets(self,source,rid):
        result=[]
        for page in range(1,12):
            items=self.api(source,f'/releases/{rid}/assets?per_page=100&page={page}')
            check(isinstance(items,list) and len(items)<=100,'bad inventory page');result.extend(items)
            if len(items)<100:return result
        raise Stop('inventory overflow')
    def validate(self,r):
        check(r['draft'] is True and r['prerelease'] is False and r['tag_name']==r['name']==TAG and r['target_commitish']==BRANCH and r['author']['login']==BOT and not r.get('body') and not r.get('published_at'),'draft conflict')
        check(type(r['id']) is int and r['id']>0 and self.release in (None,r['id']),'release mismatch')
        return r['id']
    def open_draft(self):
        self.phase='draft-guard';check(self.mode=='draft','write blocked');self.pin()
        rs=self.api(False,'/releases?per_page=2');check(len(rs)<=1,'foreign releases')
        if rs:release=rs[0]
        else:
            self.phase='new-draft'
            release=self.api(False,'/releases',dict(tag_name=TAG,name=TAG,target_commitish=BRANCH,draft=True,prerelease=False,body=''))
        self.release=self.validate(release)
    def assets(self):
        self.phase='target-inventory';check(self.release and self.mode=='draft','draft required')
        return self.list_assets(False,self.release)
    def transfer(self,source,aid,total,feed,start=None,end=None):
        check(type(aid) is int and aid>0 and 0<total<420*MIB,'asset size')
        check(source==(start is not None) and (source or self.release),'transfer scope')
        repo=self.origin if source else TARGET
        args=[self.exe,'api',f'repos/{repo}/releases/assets/{aid}','--include','-H','Accept: application/octet-stream']
        if source:
            check(0<=start<end<=total,'bad interval')
            args+=['-H',f'Range: bytes={start}-{end-1}']
        with subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL,env=self.env(source)) as p:
            try:
                stream(p.stdout,start,end,total,feed)
                check(p.wait(timeout=15)==0,'transfer status')
            finally:
                if p.poll() is None:p.kill()
    def fetch(self,row,start,end,out):
        self.phase='source-range'
        self.transfer(True,row['archive_asset_id'],row['archive_bytes'],out.write,start,end)
        self.phase='conversion'
    def readback(self,a,feed):
        self.phase='draft-readback'
        self.transfer(False,a['id'],a['size'],feed)
        self.phase='verification'
    def upload(self,p):
        self.phase='draft-upload-guard'
        check(self.mode=='draft' and self.release and p.is_file() and not p.is_symlink(),'write blocked')
        self.pin();self.validate(self.api(False,'/releases/'+str(self.release)))
        self.phase='draft-upload'
        self.cmd(False,['release','upload',TAG,str(p),'-R',TARGET])
    def start_unit(self,uid):
        self.uid=uid;check(time.monotonic()<self.deadline,'runtime limit')
    def start_batch(self,i):
        self.phase='quota';self.uid=0
        # Stay below both API budgets; no retry of an uncertain write.
        for source,required in ((False,245),(True,650)):
            r=load(self.cmd(source,['api','rate_limit']))['resources']['core']
            if r['remaining']<required:
                wait=max(1,min(3700,int(r['reset']-time.time())+10))
                check(time.monotonic()+wait<self.deadline,'run budget')
                self.progress('quota-pause',wait);time.sleep(wait)
                check(load(self.cmd(source,['api','rate_limit']))['resources']['core']['remaining']>=required,'quota')
        self.pin()
    def done(self):
        self.pin();self.validate(self.api(False,'/releases/'+str(self.release)))
    def progress(self,event,*numbers):
        print(event,*(int(n) for n in numbers),flush=True)

def main():
    runner=None
    try:
        os.umask(0o077);mode=os.environ.get('RUN_MODE','')
        runner=Runner(mode);rows=runner.index()
        with tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as work:
            job=Flow(runner,rows,work)
            if mode=='probe':
                stats=job.probe();runner.pin();print('PROBE_OK',len(stats),sum(t['episode_count'] for t in stats))
            else:print('DRAFT_ONLY',*job.draft())
        return 0
    except Exception as exc:
        print('STOP',runner.phase if runner else 'configuration',runner.uid if runner else 0,type(exc).__name__,flush=True)
        return 1
if __name__=='__main__':sys.exit(main())
