"""Operational release loader: no model code, no vendor or database calls."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.request import Request, build_opener, HTTPRedirectHandler

SOURCE_COMMIT = 'b92ba7207387c4a139631569ecda7c9a18da52a2'
SOURCE_ID = 1486518544
FILES = {
    "sports_betting_cloud/daily_top5.py": "e721e9d42f8dc27eb2b46887a4c4fc1993ba97f5",
    "sports_betting_cloud/prediction_engine.py": "d87aec5492b5d62a6d84a3039fce1198f5d470f2",
    "sports_betting_cloud/propline_cutover.py": "fe75a058c08623916d435af5819383f53c3b0701",
    "sports_betting_cloud/propline_production.py": "013a3a91f9787a1feb2c89fc794c328b4f0ff03b",
    "sports_betting_cloud/propline_runtime.py": "97773bc2998a01d9b3ac26c2a714be19093e17cc"
}
MAX_BYTES = 256 * 1024

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        raise ValueError('redirect refused')

def fetch(path,token):
    root='/repositories/'+str(SOURCE_ID)
    if path!=root and not re.fullmatch(r'/repos/cvoreck/[A-Za-z0-9_.-]+/contents/sports_betting_cloud/[A-Za-z0-9_]+\.py\?ref='+SOURCE_COMMIT,path):
        raise ValueError('invalid source endpoint')
    req=Request('https://api.github.com'+path,headers={
        'Authorization':'Bearer '+token,'Accept':'application/vnd.github+json',
        'X-GitHub-Api-Version':'2022-11-28','User-Agent':'sea-release-loader'})
    with build_opener(NoRedirect()).open(req,timeout=5) as response:
        raw=response.read(MAX_BYTES+1)
    if len(raw)>MAX_BYTES:raise ValueError('oversize release response')
    return json.loads(raw)

def blob_sha(raw):
    return hashlib.sha1(b'blob '+str(len(raw)).encode()+b'\0'+raw).hexdigest()

def validated_files(token,request=fetch):
    if not isinstance(token,str) or not re.fullmatch(r'[A-Za-z0-9_]{20,512}',token):
        raise ValueError('source credential unavailable')
    root='/repositories/'+str(SOURCE_ID)
    meta=request(root,token)
    if meta.get('id')!=SOURCE_ID or meta.get('private') is not True:
        raise ValueError('private source identity refused')
    name=meta.get('full_name','')
    if not isinstance(name,str) or not re.fullmatch(r'cvoreck/[A-Za-z0-9_.-]+',name):
        raise ValueError('private source owner refused')
    result={}
    for path,expected in FILES.items():
        obj=request('/repos/'+name+'/contents/'+path+'?ref='+SOURCE_COMMIT,token)
        if obj.get('type')!='file' or obj.get('path')!=path or obj.get('sha')!=expected or obj.get('encoding')!='base64':
            raise ValueError('release identity refused')
        raw=base64.b64decode(''.join(obj['content'].split()),validate=True)
        if len(raw)>MAX_BYTES or blob_sha(raw)!=expected:
            raise ValueError('release checksum refused')
        compile(raw,path,'exec')
        result[path]=raw
    return result

def prepare(env,request=fetch):
    if env.get('GITHUB_REPOSITORY')!='cvoreck/private-sports-betting-model' or env.get('GITHUB_REF')!='refs/heads/main' or env.get('GITHUB_EVENT_NAME')!='schedule' or env.get('GITHUB_RUN_ATTEMPT')!='1' or env.get('GITHUB_WORKFLOW_REF')!='cvoreck/private-sports-betting-model/.github/workflows/daily-top5.yml@refs/heads/main' or env.get('GITHUB_WORKFLOW_SHA')!=env.get('GITHUB_SHA'):
        raise ValueError('release caller refused')
    data=validated_files(env.get('SEA_PRIVATE_SOURCE_TOKEN'),request)
    # No partial overlay on failure. No private files in checkout or artifacts.
    work=Path(tempfile.mkdtemp(prefix='sea-private-runtime-',dir=env['RUNNER_TEMP']))
    try:
        src=Path(env['GITHUB_WORKSPACE'])/'sports_betting_cloud'
        for f in src.glob('*.py'):
            if f.is_file() and not f.is_symlink():
                shutil.copyfile(f,work/f.name)
        for path,raw in data.items():
            (work/Path(path).name).write_bytes(raw)
        return work
    except Exception:
        shutil.rmtree(work)
        raise

def run_release(env):
    work=Path(env['SEA_PRIVATE_RUNTIME_DIR']).resolve(strict=True)
    root=Path(env['RUNNER_TEMP']).resolve(strict=True)
    if work.parent!=root or not work.name.startswith('sea-private-runtime-'):
        raise ValueError('invalid release directory')
    for path,expected in FILES.items():
        f=work/Path(path).name
        if f.is_symlink() or blob_sha(f.read_bytes())!=expected:
            raise ValueError('private release changed')
    child=dict(env)
    for key in ('SEA_PRIVATE_SOURCE_TOKEN','PROPLINE_API_KEY','SEA_NHL_SHADOW_KEY','ODDS_API_KEY','PYTHONPATH','PYTHONSTARTUP'):
        child.pop(key,None)
    # No traceback, private code, vendor payload or secret in public logs.
    try:
        completed=subprocess.run([sys.executable,'-B','propline_runtime.py'],cwd=work,env=child,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False)
        if completed.returncode!=0:raise RuntimeError('private runtime failed; no second publication attempt')
        print('SEA_PRIVATE_RUNTIME_COMPLETED (not a provider quota receipt)')
    finally:
        shutil.rmtree(work)

def main():
    if sys.argv[1:]==['prepare']:
        try:
            work=prepare(os.environ)
        except Exception:
            print('SEA_PRIVATE_RELEASE_UNAVAILABLE; primary-only fallback')
            return
        with open(os.environ['GITHUB_OUTPUT'],'a',encoding='utf-8') as out:
            out.write('ready=true\npath='+str(work)+'\n')
        print('SEA_PRIVATE_RELEASE_PINNED')
    elif sys.argv[1:]==['run']:
        run_release(os.environ)
    else:raise SystemExit('invalid release mode')

if __name__=='__main__':
    try:main()
    except Exception:raise SystemExit('SEA_PRIVATE_RELEASE_FAILED; no retry')
