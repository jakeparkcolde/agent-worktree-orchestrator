#!/usr/bin/env python3
"""Studio-wide worktree inventory and opt-in safety snapshots; standard library only."""
from __future__ import annotations
import argparse
import collections
import datetime as dt
import fnmatch
import hashlib
import importlib
import importlib.util
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from xml.parsers.expat import ExpatError
from pathlib import Path

HOME = Path.home()
ROOT = HOME / 'orca/workspaces'
STATE = HOME / '.local/state/worktree-keeper'
BOARD = HOME / 'orca/projects/Studio_base/dashboard/status/worktrees.md'
MOVED = HOME / '.local/share/studio-setup/moved.log'
LAUNCH = HOME / 'Library/LaunchAgents'
AUTO_AFTER = dt.date(2026, 11, 20)
MOVED_LINE = re.compile(r'^\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2}:\d{2})?\s+MOVED\s+(\S+)')
SOURCE_EXTS = {'.py','.ts','.tsx','.js','.jsx','.mjs','.cjs','.sh','.zsh','.sql','.md','.markdoc','.html','.css','.scss','.go','.rs','.java','.kt','.swift','.rb','.php','.c','.cc','.cpp','.h','.hpp'}
DATA_EXTS = {'','.json','.yaml','.yml','.toml','.ini','.conf','.txt','.cfg','.xml'}
SECRET_WORDS = re.compile(r'secret|credential|password|passwd|token|private[_-]?key',re.I)
KEY_EXTS = {'.pem','.p12','.pfx','.key','.keystore','.jks'}
DEFAULT_MAIN_CHECKOUTS = (HOME/'agents', HOME/'system-ops', HOME/'security-ops')
MAX_FILE = 50_000_000
MAX_FOLDER_BYTES = 50_000_000
MAX_FOLDER_FILES = 2_000
MAX_SNAPSHOT_BYTES = 200_000_000
SNAPSHOT_CHANGE_RETRIES = 2
SNAPSHOT_CHANGE_RETRY_DELAY = 5
SNAPSHOT_LOG_MAX_BYTES = 20 * 1024 * 1024
SNAPSHOT_LOG_KEEP = 14
MYBOOK_MOUNT = Path('/Volumes/My Book')
GB = 1_000_000_000
STUDIO_LEAD = 't2py'
CONTENT_LEAD = 't2q3'
OWNER_LABELS = {'t2py':'스튜디오 총괄', 't2q1':'깃밥 총괄', 't2q2':'맥미니 운영 재작성 총괄', 't2q3':'콘텐츠 총괄', 't2q5':'네이버 순위 총괄', 't2q6':'작업폴더 관리 총괄', 't2q8':'마케팅 총괄', 't2qd':'판매 실무', 't2tk':'유통 실무', 't2pq':'학익 총괄', 't2rn':'SNS 총괄', 't2vd':'맥미니 운영 재작성 총괄', 't2qg':'단발성 업무'}

def _sibling(name):
    this_mod = sys.modules.get(__name__)
    if __package__:
        if this_mod is not None and hasattr(this_mod, 'git'):
            sys.modules.setdefault(f'{__package__}.keeper', this_mod)
    elif this_mod is not None and hasattr(this_mod, 'git'):
        if 'keeper' not in sys.modules:
            sys.modules['keeper'] = this_mod
        elif not hasattr(sys.modules['keeper'], 'git') and 'keeper.keeper' not in sys.modules:
            sys.modules['keeper.keeper'] = this_mod
    path = (Path(__file__).resolve().parent / f'{name}.py').resolve()
    candidates = [f'{__package__}.{name}'] if __package__ else []
    candidates.extend((name, f'keeper.{name}'))
    for key in candidates:
        existing = sys.modules.get(key)
        existing_file = getattr(existing, '__file__', None)
        if existing is not None and existing_file and Path(existing_file).resolve() == path:
            return existing
    if __package__:
        return importlib.import_module(f'{__package__}.{name}')
    mod_name = f'keeper.{name}' if name in sys.modules else name
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod

def nfc(value):
    return unicodedata.normalize('NFC', str(value))

def run(argv, cwd=None, env=None, timeout=30, data=None):
    try:
        p = subprocess.run([str(x) for x in argv], cwd=cwd, env=env, input=data,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        return p.returncode, p.stdout, p.stderr.decode('utf-8', 'replace').strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 125, b'', str(e)

def git(path, *args, env=None, data=None, timeout=60):
    e = os.environ.copy(); e['GIT_OPTIONAL_LOCKS'] = '0'
    if env: e.update(env)
    return run(['git', '--no-optional-locks', '-C', path, *args], env=e, timeout=timeout, data=data)

def gout(path, *args):
    code, out, err = git(path, *args)
    if code: raise RuntimeError(err or f'git exited {code}')
    return out.decode('utf-8', 'surrogateescape').strip()

def iso(): return dt.datetime.now(dt.timezone.utc).isoformat()

def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as f:
        json.dump(value, f, ensure_ascii=False, indent=2); f.write('\n'); temp = f.name
    os.replace(temp, path)

def metadata(path):
    dot = path / '.git'
    if not dot.is_file() or dot.is_symlink(): return None
    try:
        s = dot.read_text().strip()
        if not s.startswith('gitdir: '): return None
        target = Path(s[8:]); return (path / target).resolve() if not target.is_absolute() else target.resolve()
    except (OSError, UnicodeError): return None

def inventory(root):
    items=[]
    if not root.is_dir(): return items
    for repo in sorted(root.iterdir()):
        if not repo.is_dir() or repo.is_symlink(): continue
        for path in sorted(repo.iterdir()):
            if path.is_symlink() or path.is_dir(): items.append(path)
    return items

def owner_for(path):
    m=metadata(path)
    if not m: return {}
    try:
        obj=json.loads((m/'keeper.json').read_text())
        return obj if isinstance(obj,dict) else {}
    except (OSError, ValueError): return {}

def classify(path, shared, context):
    item={'path':str(path), 'owner':owner_for(path).get('owner'), 'flags':[], 'reasons':[]}
    if path.is_symlink():
        item.update(kind='symlink', classification='D'); item['reasons'].append('symlink'); return item
    m=metadata(path)
    if m is None or not m.is_dir():
        item.update(kind='broken-git', classification='D'); item['reasons'].append('missing or broken git metadata'); return item
    if str(m) in shared:
        item.update(kind='shared-metadata', classification='D'); item['reasons'].append('metadata shared by multiple paths'); return item
    try:
        reverse=(m/'gitdir').read_text().strip()
        if Path(reverse).resolve() != (path/'.git').resolve(): raise ValueError('reverse pointer mismatch')
        if Path(gout(path,'rev-parse','--show-toplevel')).resolve() != path.resolve(): raise ValueError('git root mismatch')
        item['head']=gout(path,'rev-parse','HEAD')
        common=Path(gout(path,'rev-parse','--path-format=absolute','--git-common-dir')).resolve()
        primary=common.parent if common.name=='.git' else None
        moved=context.get('moved_primary_paths',set())
        item['mini_review_required']=not primary or str(primary) not in moved
        if item['mini_review_required']: item['reasons'].append('맥미니 확인 필요')
        item['branch']=gout(path,'symbolic-ref','--quiet','--short','HEAD') if git(path,'symbolic-ref','--quiet','--short','HEAD')[0]==0 else None
        status=git(path,'status','--porcelain=v1','-z','--untracked-files=all',timeout=120)
        if status[0]: raise ValueError('status failed: '+status[2])
        entries=status[1].split(b'\0'); entries=[x for x in entries if x]
        item['changes']=len(entries)
        signature=hashlib.sha256(status[1])
        large=[]
        for entry in entries:
            if len(entry)<4: continue
            name=os.fsdecode(entry[3:]); f=path/name
            try:
                st=f.lstat(); signature.update(os.fsencode(name)); signature.update(f'{st.st_size}:{st.st_mtime_ns}'.encode())
                if entry.startswith(b'?? ') and st.st_size>100_000_000: large.append(nfc(name))
            except OSError: pass
        item['change_signature']=signature.hexdigest(); item['large_untracked']=large[:50]
        ignored=git(path,'ls-files','--others','--ignored','--exclude-standard','--directory','-z',timeout=120)
        if ignored[0]: raise ValueError('ignored scan failed: '+ignored[2])
        item['ignored_present']=bool(ignored[1])
        # Filenames only. Ignored directories are conservatively preserved regardless of contents.
        names=[os.fsdecode(x[3:]) for x in entries if len(x)>3]+[os.fsdecode(x) for x in ignored[1].split(b'\0') if x]
        # Only changed/untracked/ignored and branch-only additions can be at risk.
        unique=git(path,'diff','--name-only','--diff-filter=ACMR','-z','refs/heads/main...HEAD',timeout=120)
        if unique[0]: raise ValueError('branch-only files scan failed: '+unique[2])
        names += [os.fsdecode(x) for x in unique[1].split(b'\0') if x]
        item['secret_names']=[nfc(x) for x in names if is_secret(x)][:50]
        merged=git(path,'merge-base','--is-ancestor','HEAD','refs/heads/main')[0]
        if merged not in (0,1): raise ValueError('local main/merge check unavailable')
        item['merged']=merged==0
        behind_ref='main'
        behind_target='refs/heads/main'
        upstream=git(path,'rev-parse','--abbrev-ref','--symbolic-full-name','@{upstream}')
        if upstream[0]==0 and upstream[1].decode('utf-8','replace').strip()=='origin/main':
            if git(path,'show-ref','--verify','--quiet','refs/remotes/origin/main')[0]==0:
                behind_ref='origin/main'
                behind_target='refs/remotes/origin/main'
        behind=git(path,'rev-list','--count',f'HEAD..{behind_target}')
        if behind[0]: raise ValueError('behind count unavailable')
        item['behind']=int(behind[1])
        item['behind_ref']=behind_ref
        sz=run(['du','-skx',path],timeout=180)
        if sz[0]: raise ValueError('size check failed: '+sz[2])
        item['bytes']=int(sz[1].split()[0])*1024
        item['plist_refs']=[p for p,b in context['plists'] if any(nfc(path) in nfc(v) for v in plist_strings(b)[0])]
        item['users']=[v for v in context['users'] if nfc(v)==nfc(path) or nfc(v).startswith(nfc(path)+'/')]
        # Running processes can have files open with a cwd elsewhere; check on closure separately.
        item['review_pass_age_hours']=review_age(path)
        for episode, count in review_drafts(path):
            if count>=3: item['flags'].append(f'review drafts {count}: {episode}')
        if item['behind']>20: item['flags'].append(f'behind {behind_ref} {item["behind"]} commits')
        if not item['merged'] and item['review_pass_age_hours'] is not None and item['review_pass_age_hours']>24:
            item['flags'].append('review passed >24h but not merged')
        if item['bytes']>20*GB: item['flags'].append('over 20 GB')
        if item['plist_refs'] or item['secret_names'] or item['large_untracked'] or item['bytes']>20*GB:
            item['classification']='D'
        elif item['users']: item['classification']='C'
        elif item['changes'] or not item['merged']: item['classification']='B'
        else: item['classification']='A'
        if item['ignored_present']: item['reasons'].append('ignored data requires preservation')
        if not context['complete']: item['reasons'].append('holder or plist inventory unavailable; closure prohibited')
        item['kind']='worktree'
    except (OSError, ValueError, RuntimeError) as e:
        item.update(kind='uninspectable',classification='D'); item['reasons'].append(str(e))
    return item

def review_age(path):
    found=[]
    # Explicit progress file only, not arbitrary file contents.
    for file in (path/'PROGRESS.md',path/'docs/PROGRESS.md'):
        try:
            if file.stat().st_size>2_000_000: continue
            if re.search(r'(?im)^.*antigravity.*\bpass(?:ed)?\b.*$',file.read_text(errors='replace')):
                found.append((dt.datetime.now().timestamp()-file.stat().st_mtime)/3600)
        except OSError: pass
    return max(found) if found else None

def review_drafts(path):
    found=[]; base=path/'projects'
    if not base.is_dir() or base.is_symlink(): return found
    try:
        device=base.stat().st_dev
        for directory,dirs,_ in os.walk(base,followlinks=False):
            parent=Path(directory); depth=len(parent.relative_to(base).parts)
            if parent.stat().st_dev!=device: dirs[:]=[]; continue
            drafts=[d for d in dirs if d.startswith('review-draft-') and not (parent/d).is_symlink() and (parent/d).stat().st_dev==device]
            if len(drafts)>=3: found.append((str(parent),len(drafts)))
            dirs[:]=[d for d in dirs if not d.startswith('review-draft-') and d not in ('.git','node_modules','.next','renders','assets','flow-downloads','evidence') and not (parent/d).is_symlink()] if depth<4 else []
    except OSError: pass
    return found

def plist_strings(data):
    def values(value):
        if isinstance(value,str): yield value
        elif isinstance(value,dict):
            for key,val in value.items():
                yield from values(key); yield from values(val)
        elif isinstance(value,(list,tuple)):
            for val in value: yield from values(val)
    try: return list(values(plistlib.loads(data))),True
    except (ValueError,plistlib.InvalidFileException,OverflowError,TypeError,ExpatError): return [data.decode('utf-8','replace')],False

def context():
    users=[]; plists=[]; complete=True
    code,out,_=run(['lsof','-n','-P','-a','-d','cwd','-F','n'],timeout=60)
    if code: complete=False
    else: users += [os.fsdecode(x[1:]) for x in out.splitlines() if x.startswith(b'n/')]
    code,out,_=run(['hc','ls','--json'],timeout=30)
    if code: complete=False
    else:
        try:
            for t in json.loads(out).get('terminals',[]):
                # Remote sessions may have the same absolute path on another machine.
                if '/' not in t.get('address','') and t.get('state')=='live' and t.get('cwd'): users.append(t['cwd'])
        except (ValueError,TypeError): complete=False
    try:
        for p in LAUNCH.glob('*.plist'):
            try:
                data=p.read_bytes(); _,valid=plist_strings(data); plists.append((str(p),data))
                if not valid: complete=False
            except (OSError,ValueError,plistlib.InvalidFileException,OverflowError): complete=False
    except OSError: complete=False
    return dict(users=users,plists=plists,complete=complete)

def check(root,ctx=None,main_paths=None):
    paths=inventory(root); metas=collections.Counter(str(metadata(p)) for p in paths if not p.is_symlink() and metadata(p))
    shared={m for m,c in metas.items() if c>1}; ctx=dict(ctx or context())
    moved=moved_roots(); ctx['moved_primary_paths']={str(p.resolve()) for p in moved}
    items=[classify(p,shared,ctx) for p in paths]
    path_counts=collections.Counter(nfc(str(p)) for p in paths)
    for item in items:
        if path_counts[nfc(item['path'])]>1:
            item['classification']='D'; item['kind']='unicode-collision'; item['reasons'].append('NFC path collision')
    primaries=moved + (primary_roots(STATE/'config.json') if main_paths is None else main_paths)
    for path in paths:
        if path.is_symlink() or not metadata(path): continue
        code,out,_=git(path,'worktree','list','--porcelain','-z')
        if code==0 and out.startswith(b'worktree '): primaries.append(Path(os.fsdecode(out.split(b'\0',1)[0][9:])))
    main_alerts=[]
    for primary in dict.fromkeys(primaries):
        for episode,count in review_drafts(primary): main_alerts.append({'path':episode,'count':count})
    try: free=shutil.disk_usage(root if root.exists() else HOME).free
    except OSError: free=None
    remote_paths=primaries+[p for p in paths if not p.is_symlink() and metadata(p)]
    remote_checks=[remote_push_check(p) for p in dict.fromkeys(remote_paths)]
    return {'timestamp':iso(),'root':str(root),'items':items,'free_bytes':free,'context_complete':ctx['complete'],'main_review_drafts':main_alerts,'remote_push_checks':remote_checks}

def remote_push_check(path):
    # Never retain or print URLs or refspec contents, which can contain credentials.
    code,out,_=git(path,'config','--get-regexp',r'^remote\..*\.(push|mirror)$')
    if code==1: return {'path':str(path),'issues':[]}
    if code: return {'path':str(path),'error':'remote config unavailable'}
    issues=[]
    for line in out.decode('utf-8','replace').splitlines():
        key,_,value=line.partition(' ')
        remote=key[len('remote.'):].rsplit('.',1)[0]
        if key.endswith('.mirror'):
            if value.strip().lower() not in ('false','no','off','0'): issues.append({'remote':remote,'kind':'mirror'})
        elif key.endswith('.push'):
            spec=value.strip().lstrip('+'); src,_,dst=spec.partition(':')
            if (src.startswith('refs/wip') or dst.startswith('refs/wip') or
                (src and ('*' in src or '?' in src) and
                 (src.startswith('refs/') or src.startswith('*') or fnmatch.fnmatchcase('refs/wip/keeper/example',src)))):
                issues.append({'remote':remote,'kind':'wip push refspec'})
    return {'path':str(path),'issues':issues}

def fingerprint(item):
    # Exclude timestamps and disk size jitter; a new HEAD/status/condition restarts the 7-day clock.
    obj={k:item.get(k) for k in ('classification','head','changes','change_signature','merged','behind','flags','reasons','secret_names','plist_refs')}
    return hashlib.sha256(json.dumps(obj,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

def _resolve_owner_display(owner, active_path=None):
    if not owner:
        return owner, ''
    if active_path is not None:
        roles = _sibling('roles')
        info = roles.resolve_owner(owner, active_path=active_path)
        if info.get('resolved') and info.get('address'):
            addr = info['address']
            label = info.get('label')
            return addr, f'{label} ({addr})' if label else addr
        label = OWNER_LABELS.get(owner) or info.get('label')
        return owner, f'{label} ({owner})' if label else owner
    if owner in OWNER_LABELS:
        return owner, f'{OWNER_LABELS[owner]} ({owner})'
    roles = _sibling('roles')
    token_lower = str(owner).strip().lower()
    if token_lower in roles.ROLE_TO_ACTIVE_KEY or token_lower in roles.ROLE_LABELS:
        info = roles.resolve_owner(owner)
        if info.get('resolved') and info.get('address'):
            addr = info['address']
            label = info.get('label')
            return addr, f'{label} ({addr})' if label else addr
        label = info.get('label')
        return owner, f'{label} ({owner})' if label else owner
    return owner, owner

def write_report(report,state_dir,board,active_path=None):
    state_file=state_dir/'state.json'
    try: state=json.loads(state_file.read_text())
    except (OSError,ValueError): state={}
    now=dt.datetime.now(dt.timezone.utc); today=dt.date.today(); current={}
    groups=collections.defaultdict(list); excluded=[]; owner_held=[]; titles={}
    def track_owner(raw_owner):
        target,title=_resolve_owner_display(raw_owner,active_path=active_path)
        if target and target not in titles: titles[target]=title
        return target,title
    studio_lead=STUDIO_LEAD; content_lead=CONTENT_LEAD
    if active_path is not None:
        roles=_sibling('roles')
        studio_info=roles.resolve_owner('overall-lead',active_path=active_path)
        if studio_info.get('resolved') and studio_info.get('address'):
            studio_lead=studio_info['address']
            label=studio_info.get('label')
            titles[studio_lead]=f'{label} ({studio_lead})' if label else studio_lead
        content_info=roles.resolve_owner('content-lead',active_path=active_path)
        if content_info.get('resolved') and content_info.get('address'):
            content_lead=content_info['address']
            label=content_info.get('label')
            titles[content_lead]=f'{label} ({content_lead})' if label else content_lead
    track_owner(studio_lead); track_owner(content_lead)
    for item in report['items']:
        if item.get('kind')=='symlink':
            excluded.append(item); continue
        if item['classification'] in ('B','D') or item.get('flags'):
            key=nfc(item['path']); fp=fingerprint(item); old=state.get(key,{})
            first=old.get('first_seen',now.isoformat()) if old.get('fingerprint')==fp else now.isoformat()
            try: age=(now-dt.datetime.fromisoformat(first)).total_seconds()/86400
            except (ValueError,TypeError): age=0; first=now.isoformat()
            ownership=owner_for(Path(item['path']))
            try: until=dt.date.fromisoformat(ownership.get('until',''))
            except (ValueError,TypeError): until=None
            held=bool(ownership.get('owner') and until is not None and until>=today)
            item['unchanged_days']=round(age,1); item['jake_waiting']=age>7 and not held
            if held and age>7: owner_held.append((item,ownership['owner'],until))
            current[key]={'fingerprint':fp,'first_seen':first}
        if item['classification']=='C' and not item.get('flags'): continue
        raw_owner=item.get('owner')
        owner_target=track_owner(raw_owner)[0] if raw_owner else studio_lead
        targets={owner_target}
        if any('over 20 GB' in f for f in item.get('flags',[])): targets.add(studio_lead)
        if any('review drafts' in f for f in item.get('flags',[])): targets.add(content_lead)
        details=item.get('flags',[])+item.get('reasons',[])
        if item.get('changes'): details.append(f"미커밋 {item['changes']}건")
        if item.get('merged') is False: details.append('로컬 main 미병합')
        if item.get('secret_names'): details.append('비밀 추정 이름 존재')
        if item.get('large_untracked'): details.append('100MB 초과 미추적 파일 존재')
        if item.get('plist_refs'): details.append('LaunchAgent 참조 존재')
        line=f"- **{item['classification']}** `{item['path']}` — "+(', '.join(details) or '확인 필요')
        for target in targets: groups[target].append(line)
    for alert in report.get('main_review_drafts',[]):
        groups[content_lead].append(f"- 원본 회차 review-draft {alert['count']}개: `{alert['path']}`")
    if report['free_bytes'] is not None and report['free_bytes']<300*GB:
        groups[studio_lead].append(f"- 스튜디오 내장 여유 공간 300 GB 미만: {report['free_bytes']/GB:.1f} GB")
    counts=collections.Counter(i['classification'] for i in report['items'])
    lines=['# 작업 폴더 현황',f"점검: {report['timestamp']}",'','## Jake 결정 대기']
    waiting=[i for i in report['items'] if i.get('jake_waiting') and i.get('kind')!='symlink']
    lines += [f"- {i['path']} — {i['classification']}, 변화 없음 {i['unchanged_days']}일" for i in waiting] or ['- 없음']
    lines += ['', '## 주인 처리 예정']
    for item,owner,until in owner_held:
        _,title=_resolve_owner_display(owner,active_path=active_path)
        lines.append(f"- {item['path']} — {item['classification']}, 주인 {title}, {until.isoformat()}까지, 변화 없음 {item['unchanged_days']}일")
    if not owner_held: lines.append('- 없음')
    lines += ['', '## 요약', '- '+', '.join(f'{c}: {counts[c]}' for c in 'ABCD'),f"- 내장 여유: {report['free_bytes']/GB:.1f} GB" if report['free_bytes'] is not None else '- 디스크 여유 확인 실패', '', '## 총괄별 확인']
    if not groups: lines.append('- 없음')
    for owner,entries in sorted(groups.items()):
        title=titles.get(owner) or _resolve_owner_display(owner,active_path=active_path)[1]
        lines += ['',f'### {title}',*entries]
    if excluded:
        lines += ['', '## 자동 처리 제외']
        lines += [f"- 심볼릭 링크 `{i['path']}`" for i in excluded]
    lines += ['', '## 스냅샷 비밀 검사']
    try:
        snapshots=json.loads((state_dir/'snapshot-latest.json').read_text())
        lines.append(f"- 최근 실행: {snapshots.get('timestamp','확인 불가')}")
        for item in snapshots.get('results',[]):
            if 'error' in item: lines.append(f"- `{item['path']}`: 스냅샷 실패 — {item['error']}")
            else:
                omitted=item.get('skipped',[])
                if omitted:
                    count=sum(s.get('count',1) for s in omitted)
                    size=sum(s.get('bytes',0) for s in omitted)
                    top=sorted(omitted,key=lambda s:s.get('bytes',0),reverse=True)[:3]
                    lines.append(f"- `{item['path']}`: 스냅샷 제외 {count}건, {size:,}바이트 — "+', '.join(f"`{s['path']}`" for s in top)+' (별도 백업 필요)')
                for skipped in item.get('skipped',[]):
                    if skipped.get('reason')=='secret scan':
                        lines.append(f"- `{item['path']}` / `{skipped['path']}`: {', '.join(skipped['rules'])}")
    except (OSError,ValueError,TypeError): lines.append('- 검사 결과 없음')
    lines += ['', '## 원격 스냅샷 전송 설정']
    remote_issues=[(r,i) for r in report.get('remote_push_checks',[]) for i in r.get('issues',[])]
    remote_errors=[r for r in report.get('remote_push_checks',[]) if r.get('error')]
    if not remote_issues and not remote_errors: lines.append('- refs/wip 전송 refspec 또는 mirror 설정 발견 없음')
    for result,issue in remote_issues: lines.append(f"- `{result['path']}` / `{issue['remote']}`: {issue['kind']}")
    for result in remote_errors: lines.append(f"- `{result['path']}`: 원격 설정 검사 실패")
    board.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile('w',encoding='utf-8',dir=board.parent,delete=False) as f:
        f.write('\n'.join(lines)+'\n'); board_temp=f.name
    os.replace(board_temp,board)
    atomic_json(state_file,current); atomic_json(state_dir/'latest.json',report)
    with (state_dir/'runs.jsonl').open('a',encoding='utf-8') as f: f.write(json.dumps({'timestamp':iso(),'counts':dict(counts),'free_bytes':report['free_bytes']},ensure_ascii=False)+'\n')

def safe_close(item, root):
    # Fresh global inventory catches duplicates and state transitions, then lsof +D checks open files.
    fresh=check(root); candidate=next((i for i in fresh['items'] if i['path']==item['path']),None)
    if not candidate or candidate['classification']!='A' or not re.fullmatch(r't[0-9a-z]+',candidate.get('owner') or '') or candidate.get('ignored_present') or candidate.get('mini_review_required') or not fresh['context_complete']:
        return False,'safety recheck failed or ignored data exists'
    p=Path(item['path']); registration=owner_for(p).get('awo')
    if registration is not None and (not isinstance(registration,dict) or registration.get('state')!='registered'):
        return False,'AWO registration incomplete; preserve worktree'
    code,out,err=run(['lsof','+D',p],timeout=90)
    if code==0 or out: return False,'open files found'
    if code!=1 or err: return False,'lsof failed or incomplete: '+err
    # Locked worktrees and Git refusing removal are preserved, never forced.
    code,listing,err=git(p,'worktree','list','--porcelain','-z')
    if code or not listing.startswith(b'worktree '): return False,'primary checkout unavailable'
    primary=os.fsdecode(listing.split(b'\0',1)[0][9:])
    code,_,err=git(primary,'worktree','remove',str(p),timeout=120)
    return code==0,err

def register_awo_task(path,owner,task):
    """Bind a Keeper worktree to the existing AWO task ledger, without dispatch."""
    registry=Path(os.environ.get('AWO_PROJECTS_FILE',str(HOME/'agent-worktree-orchestrator/projects.yaml')))
    if not registry.is_file(): return {'state':'unregistered','reason':'AWO registry unavailable'}
    scripts=str(Path(__file__).resolve().parents[1]/'scripts')
    if scripts not in sys.path: sys.path.insert(0,scripts)
    from awo_report import project_list
    from awo_request import load_tasks, task_lock
    from awo_state import event, folder, pending, project_lock
    from awo_lifecycle import bind, verify
    code,worktrees,_=git(path,'worktree','list','--porcelain','-z')
    if code or not worktrees.startswith(b'worktree '): raise RuntimeError('AWO primary checkout unavailable')
    primary=Path(os.fsdecode(worktrees.split(b'\0',1)[0][9:])).resolve()
    keys=[key for key,repo,_ in project_list(registry) if Path(repo).expanduser().resolve()==primary]
    if not keys: return {'state':'unregistered','reason':'repository absent from AWO registry'}
    if len(keys)!=1: raise RuntimeError('ambiguous AWO project registry')
    project=keys[0]; file=folder(primary)/'tasks.json'
    with project_lock(primary), task_lock(file):
        if pending(primary): raise RuntimeError('unresolved AWO dispatch; reconcile before registration')
        tasks=load_tasks(file)
        matches=[item for item in tasks if item.get('path')==str(path)]
        if len(matches)>1: raise RuntimeError('ambiguous AWO task binding')
        if matches:
            existing=matches[0]
            if existing.get('project')!=project or existing.get('state')=='완료':
                raise RuntimeError('existing AWO task requires review')
            if existing.get('goal','').strip()!=task.strip():
                raise RuntimeError('existing AWO task has a different goal')
            verify(primary,existing)
            existing['execution_manager']='herdr'
            existing['keeper_owner']=owner
            event(existing,'keeper-adopt',owner=owner,keeper_task=task)
            bound=existing
        else:
            bound=event({'project':project,'goal':task,'path':None,'branch':None,'identity':None,
                         'state':'진행','next':'','execution_manager':'herdr','keeper_owner':owner},
                        'keeper-create',owner=owner)
            tasks.append(bound)
            bind(primary,tasks,bound,str(path))
        from awo_audit import save
        save(file,tasks)
    return {'state':'registered','project':project,'task_id':bound['id']}

def adopt(path,owner,task,until):
    path=Path(path).absolute()
    if path.is_symlink(): raise ValueError('symlink cannot be adopted')
    if not isinstance(task,str) or not task.strip(): raise ValueError('task must not be empty')
    path=path.resolve()
    m=metadata(path)
    if not m or not m.is_dir(): raise ValueError('not a linked git worktree')
    if Path((m/'gitdir').read_text().strip()).resolve() != (path/'.git').resolve(): raise ValueError('metadata reverse pointer mismatch')
    duplicates=[p for p in inventory(ROOT) if not p.is_symlink() and metadata(p)==m]
    if len(duplicates)>1: raise ValueError('metadata shared')
    dt.date.fromisoformat(until)
    if not re.fullmatch(r't[0-9a-z]+',owner): raise ValueError('owner must be a local hc terminal id')
    data={'owner':owner,'task':task,'until':until,'path':str(path),'updated':iso(),
          'awo':{'state':'pending'}}
    atomic_json(m/'keeper.json',data)
    try: data['awo']=register_awo_task(path,owner,task)
    except (OSError,RuntimeError,ValueError,ImportError,subprocess.SubprocessError) as e:
        data['awo']={'state':'error','reason':str(e)}; atomic_json(m/'keeper.json',data)
        raise RuntimeError('Keeper metadata saved, AWO registration failed; preserve worktree: '+str(e)) from e
    atomic_json(m/'keeper.json',data)
    return m/'keeper.json'

def new(repo,task,owner,until,root):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*',task) or task in ('.','..'): raise ValueError('invalid task')
    dt.date.fromisoformat(until)
    if not re.fullmatch(r't[0-9a-z]+',owner): raise ValueError('invalid owner')
    repo=Path(repo).resolve(); top=Path(gout(repo,'rev-parse','--show-toplevel')).resolve()
    if repo!=top: raise ValueError('repo must be primary checkout root')
    target=root/repo.name/task
    if target.exists() or target.is_symlink(): raise ValueError('target exists')
    target.parent.mkdir(parents=True,exist_ok=True)
    code,_,err=git(repo,'worktree','add','-b','keeper/'+task,str(target),'main',timeout=120)
    if code: raise RuntimeError(err)
    try: adopt(target,owner,task,until)
    except Exception as e: raise RuntimeError(f'worktree created at {target}, owner or AWO registration failed; preserve and adopt manually: {e}') from e
    return target

def is_secret(path):
    name=Path(path).name.lower()
    if name.startswith('.env'):
        return not re.search(r'(?:^|[._-])(example|sample|template)(?:$|[._-])',name)
    if name in ('.netrc','.npmrc','.pypirc','.htpasswd') or re.match(r'^id_(rsa|dsa|ecdsa|ed25519)(?:\.|$)',name): return True
    if name.startswith('auth') and name.endswith('.json'): return True
    suffix=Path(name).suffix
    if suffix in KEY_EXTS: return True
    return suffix not in SOURCE_EXTS and suffix in DATA_EXTS and bool(SECRET_WORDS.search(name))

def configured_roots(config):
    if not config.exists(): return []
    try: obj=json.loads(config.read_text())
    except (OSError,ValueError) as e: raise ValueError('invalid keeper config: '+str(e)) from e
    if not isinstance(obj,dict): raise ValueError('keeper config must be an object')
    paths=[]
    for field in ('extra_repos','main_checkouts'):
        entries=obj.get(field,[])
        if not isinstance(entries,list) or not all(isinstance(x,str) and x for x in entries):
            raise ValueError(field+' must be a list of paths')
        for entry in entries:
            path=Path(entry).expanduser()
            if not path.is_absolute(): raise ValueError('main checkout paths must be absolute')
            paths.append(path)
    return list(dict.fromkeys(paths))

def primary_roots(config):
    # Match AWO's documented minimal projects.yaml path format.
    candidates=list(DEFAULT_MAIN_CHECKOUTS)
    candidates.extend(HOME.glob('*-studio'))
    projects=HOME/'orca/projects'
    if projects.is_dir(): candidates.extend(projects.iterdir())
    registry=Path(os.environ.get('AWO_PROJECTS_FILE',str(HOME/'agent-worktree-orchestrator/projects.yaml')))
    try:
        for line in registry.read_text().splitlines():
            match=re.match(r'^    path:\s*(.*?)\s*$',line)
            if match:
                value=re.sub(r'\s+#.*$','',match.group(1)).strip().strip('"').strip("'")
                path=Path(value).expanduser()
                if path.is_absolute(): candidates.append(path)
    except OSError: pass
    found=[]
    for p in dict.fromkeys(candidates):
        if p.is_symlink() or not p.is_dir(): continue
        code,out,_=git(p,'rev-parse','--show-toplevel')
        if code==0 and Path(os.fsdecode(out).strip()).resolve()==p.resolve(): found.append(p)
    # Explicit entries are not silently discarded: snapshot reports missing/invalid paths.
    found.extend(configured_roots(config))
    return list(dict.fromkeys(found))

def absent_loose_branch(path,symbolic):
    common=Path(gout(path,'rev-parse','--path-format=absolute','--git-common-dir')).resolve()
    ref=Path(gout(path,'rev-parse','--path-format=absolute','--git-path',symbolic))
    # Git resolves a dangling ref symlink in --git-path; inspect the literal path too.
    literal=common.joinpath(*symbolic.split('/'))
    if ref!=literal: return False
    try: parts=literal.relative_to(common).parts
    except ValueError: return False
    if not parts: return False
    current=common
    for index,part in enumerate(parts):
        current=current/part
        try: info=current.lstat()
        except FileNotFoundError: return True
        except OSError: return False
        if index==len(parts)-1 or not stat.S_ISDIR(info.st_mode): return False
    return False

def gitleaks_executable():
    for candidate in (shutil.which('gitleaks'), '/opt/homebrew/bin/gitleaks', '/usr/local/bin/gitleaks'):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK): return candidate
    raise RuntimeError('secret scan unavailable: gitleaks missing')

def scan_index(path, index, timeout=600):
    """Scan the entire index against an unborn HEAD; retain only path and rule IDs."""
    executable=gitleaks_executable()
    common=Path(gout(path,'rev-parse','--path-format=absolute','--git-common-dir'))
    with tempfile.TemporaryDirectory(prefix='keeper-scan-') as scratch:
        code,_,_=run(['git','init','-q',scratch])
        if code: raise RuntimeError('secret scan unavailable: scratch git init failed')
        env=os.environ.copy()
        for key in ('GITLEAKS_CONFIG','GITLEAKS_CONFIG_TOML','GIT_CONFIG','GIT_CONFIG_COUNT','GIT_COMMON_DIR'):
            env.pop(key,None)
        env.update(GIT_DIR=str(Path(scratch)/'.git'),GIT_WORK_TREE=scratch,
                   GIT_INDEX_FILE=str(index),GIT_ALTERNATE_OBJECT_DIRECTORIES=str(common/'objects'),
                   GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM='1',GIT_OPTIONAL_LOCKS='0',GOMAXPROCS='4')
        code,out,_=run([executable,'git','--staged','--redact=100','--no-banner',
                        '--log-level=error','--report-format=json','--report-path=-',
                        '--gitleaks-ignore-path',scratch,'--ignore-gitleaks-allow',scratch],
                       env=env,timeout=timeout)
        if code not in (0,1): raise RuntimeError('secret scan unavailable: gitleaks failed')
        try: findings=json.loads(out)
        except (ValueError,TypeError): raise RuntimeError('secret scan unavailable: invalid gitleaks report')
        if findings is None: findings=[]
        if not isinstance(findings,list) or (code==1 and not findings) or (code==0 and findings):
            raise RuntimeError('secret scan unavailable: inconsistent gitleaks report')
        result=collections.defaultdict(set)
        code,index_names,_=git(path,'ls-files','-z',env={'GIT_INDEX_FILE':str(index)},timeout=120)
        if code: raise RuntimeError('secret scan unavailable: cannot validate paths')
        valid_names={os.fsdecode(x) for x in index_names.split(b'\0') if x}
        for item in findings:
            if not isinstance(item,dict) or not isinstance(item.get('File'),str) or not isinstance(item.get('RuleID'),str):
                raise RuntimeError('secret scan unavailable: malformed finding')
            if item['File'] not in valid_names:
                raise RuntimeError('secret scan unavailable: unmatched finding path')
            result[item['File']].add(item['RuleID'])
        return {name:sorted(rules) for name,rules in result.items()}

def remove_index_paths(path,env,names):
    if not names: return
    raw=b'\0'.join(os.fsencode(x) for x in names)+b'\0'
    code,_,_=git(path,'update-index','--force-remove','-z','--stdin',env=env,data=raw,timeout=120)
    if code: raise RuntimeError('secret scan exclusion failed')

class WorkingFileChanged(RuntimeError):
    def __init__(self,name):
        super().__init__('working file changed during snapshot')
        self.name=name

def prescan_worktree(path,names,env,skipped,write=True,expected=None,algorithm='sha1'):
    """Scan hard-linked regular files before writing their safe contents as Git blobs."""
    executable=gitleaks_executable()
    with tempfile.TemporaryDirectory(prefix='keeper-prescan-') as tmp, tempfile.TemporaryDirectory(prefix='keeper-ignore-') as ignore:
        root=Path(tmp); hashes={}; modes={}
        for name in names:
            if name == '.gitleaks.toml':
                skipped.append({'path':name,'reason':'scanner configuration'}); continue
            src=path/name
            try:
                info=src.lstat()
                if not stat.S_ISREG(info.st_mode):
                    skipped.append({'path':nfc(name),'reason':'non-regular working file'}); continue
                dest=root/name; dest.parent.mkdir(parents=True,exist_ok=True)
                os.link(src,dest,follow_symlinks=False)
                linked=dest.lstat()
                if not stat.S_ISREG(linked.st_mode) or (linked.st_dev,linked.st_ino)!=(info.st_dev,info.st_ino):
                    raise WorkingFileChanged(name)
                with dest.open('rb') as f: hashes[name]=hashlib.file_digest(f,'sha256').digest() if hasattr(hashlib,'file_digest') else hashlib.sha256(f.read()).digest()
                modes[name]=info.st_mode
            except OSError: raise RuntimeError('secret scan unavailable: cannot safely link working file')
        scan_env=os.environ.copy()
        for key in ('GITLEAKS_CONFIG','GITLEAKS_CONFIG_TOML'): scan_env.pop(key,None)
        scan_env['GOMAXPROCS']='4'
        code,out,_=run([executable,'dir','--redact=100','--no-banner','--log-level=error',
                        '--report-format=json','--report-path=-','--gitleaks-ignore-path',ignore,
                        '--ignore-gitleaks-allow','.'],cwd=tmp,env=scan_env,timeout=600)
        if code not in (0,1): raise RuntimeError('secret scan unavailable: worktree scan failed')
        try: findings=json.loads(out)
        except (ValueError,TypeError): raise RuntimeError('secret scan unavailable: invalid worktree report')
        if findings is None: findings=[]
        if not isinstance(findings,list) or (code==1 and not findings) or (code==0 and findings):
            raise RuntimeError('secret scan unavailable: inconsistent worktree report')
        flagged=collections.defaultdict(set)
        for item in findings:
            try:
                file=Path(item['File']); name=str(file.relative_to(root) if file.is_absolute() else file); rule=item['RuleID']
            except (KeyError,TypeError,ValueError): raise RuntimeError('secret scan unavailable: invalid worktree finding')
            if name not in hashes or not isinstance(rule,str): raise RuntimeError('secret scan unavailable: unmatched worktree finding')
            flagged[name].add(rule)
        # Build from the same bytes whose digest was checked around the scan, not a later git add.
        records=[]
        for name in hashes:
            if name in flagged: continue
            try: content=(root/name).read_bytes()
            except OSError: raise WorkingFileChanged(name)
            if hashlib.sha256(content).digest()!=hashes[name]: raise WorkingFileChanged(name)
            if expected is not None:
                digest=hashlib.new(algorithm); digest.update(f'blob {len(content)}\0'.encode()); digest.update(content)
                current=('100755' if modes[name]&0o111 else '100644',digest.hexdigest())
                if current!=expected[name]: raise WorkingFileChanged(name)
            if not write: continue
            code,oid,_=git(path,'hash-object','-w','--stdin',env=env,data=content,timeout=120)
            if code: raise RuntimeError('cannot write checked object')
            mode='100755' if modes[name]&0o111 else '100644'
            records.append(mode.encode()+b' '+oid.strip()+b'\t'+os.fsencode(name)+b'\0')
        if records:
            code,_,_=git(path,'update-index','-z','--index-info',env=env,data=b''.join(records),timeout=120)
            if code: raise RuntimeError('cannot stage checked objects')
        return {name:sorted(rules) for name,rules in flagged.items()}

def snapshot_excludes(config):
    if not config.exists(): return []
    try: obj=json.loads(config.read_text())
    except (OSError,ValueError) as e: raise ValueError('invalid keeper config: '+str(e)) from e
    if not isinstance(obj,dict): raise ValueError('keeper config must be an object')
    patterns=obj.get('snapshot_exclude',[])
    if not isinstance(patterns,list) or not all(isinstance(x,str) and x for x in patterns):
        raise ValueError('snapshot_exclude must be a list of globs')
    return patterns

def plan_bulk(path, eligible, tracked, patterns, skipped):
    """Group untracked files at the first directory with no tracked descendants."""
    tracked_dirs=set()
    for name in tracked:
        parts=name.split('/')
        tracked_dirs.update('/'.join(parts[:i]) for i in range(1,len(parts)))
    groups=collections.defaultdict(list); sizes={}
    for name in eligible:
        try: size=(path/name).lstat().st_size
        except OSError: size=0
        sizes[name]=size
        if name in tracked: continue
        parts=name.split('/')
        group=next(('/'.join(parts[:i]) for i in range(1,len(parts)) if '/'.join(parts[:i]) not in tracked_dirs),name)
        groups[group].append(name)
    removed=set()
    for name in eligible:
        if name not in tracked and any(fnmatch.fnmatchcase(name,p) or any(fnmatch.fnmatchcase('/'.join(name.split('/')[:i]),p) for i in range(1,len(name.split('/')))) for p in patterns):
            removed.add(name); skipped.append({'path':nfc(name),'reason':'excluded by config','bytes':sizes[name],'count':1})
    remaining={group:[n for n in names if n not in removed] for group,names in groups.items()}
    def skip_group(group,names):
        removed.update(names)
        skipped.append({'path':nfc(group),'reason':'large data folder','bytes':sum(sizes[n] for n in names),'count':len(names)})
    for group,names in remaining.items():
        if names and group not in names and (len(names)>MAX_FOLDER_FILES or sum(sizes[n] for n in names)>MAX_FOLDER_BYTES): skip_group(group,names)
    total=sum(sizes[n] for n in eligible if n not in removed and n not in tracked)
    for group,names in sorted(remaining.items(),key=lambda item:(item[0] in item[1],-sum(sizes[n] for n in item[1]),item[0])):
        names=[n for n in names if n not in removed]
        if total<=MAX_SNAPSHOT_BYTES: break
        if names:
            skip_group(group,names); total-=sum(sizes[n] for n in names)
    return [n for n in eligible if n not in removed],sizes

def head_entries(path,head):
    if not head: return {}
    code,out,err=git(path,'ls-tree','-r','-z','--full-tree',head,timeout=120)
    if code: raise RuntimeError('cannot compare HEAD: '+err)
    entries={}
    for row in out.split(b'\0'):
        if not row: continue
        info,name=row.split(b'\t',1); mode,kind,oid=info.split()
        entries[os.fsdecode(name)]=(mode.decode(),oid.decode())
    return entries

def latest_snapshot(path):
    ident=hashlib.sha256(os.fsencode(str(path.resolve()))).hexdigest()[:12]
    prefix=f'refs/wip/{ident}/'
    code,out,err=git(path,'for-each-ref','--format=%(refname) %(objectname) %(symref)',prefix)
    if code: raise RuntimeError('cannot inspect previous snapshot: '+err)
    candidates=[]
    for line in out.decode('ascii').splitlines():
        fields=line.split()
        if len(fields)>=2 and re.fullmatch(re.escape(prefix)+r'\d{8}',fields[0]):
            if len(fields)!=2: continue  # Never follow a symbolic snapshot ref.
            candidates.append((fields[0],fields[1]))
    if not candidates: return None
    ref,oid=max(candidates)
    code,out,err=git(path,'rev-list','--parents','-n','1',oid)
    if code: raise RuntimeError('cannot inspect previous snapshot: '+err)
    parents=out.decode('ascii').split()
    if len(parents)!=2 or parents[0]!=oid: raise RuntimeError('invalid previous snapshot commit')
    return ref,head_entries(path,oid),head_entries(path,parents[1])

def work_entry(path,name,algorithm,expected_size=None):
    source=path/name
    with os.fdopen(os.open(source,os.O_RDONLY | getattr(os,'O_NOFOLLOW',0)),'rb') as f:
        before=os.fstat(f.fileno())
        if not stat.S_ISREG(before.st_mode): raise WorkingFileChanged(name)
        if expected_size is not None and before.st_size!=expected_size: raise WorkingFileChanged(name)
        h=hashlib.new(algorithm); h.update(f'blob {before.st_size}\0'.encode())
        while True:
            chunk=f.read(1024*1024)
            if not chunk: break
            h.update(chunk)
        after=os.fstat(f.fileno())
        if (before.st_ino,before.st_dev,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(after.st_ino,after.st_dev,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
            raise WorkingFileChanged(name)
        current=source.lstat()
        if (current.st_dev,current.st_ino)!=(after.st_dev,after.st_ino): raise WorkingFileChanged(name)
    return ('100755' if before.st_mode&0o111 else '100644',h.hexdigest())

def snapshot(path,when=None,dry_run=False,exclude=None):
    changed=set()
    for attempt in range(SNAPSHOT_CHANGE_RETRIES+1):
        try:
            return _snapshot_once(path,when=when,dry_run=dry_run,exclude=exclude)
        except WorkingFileChanged as e:
            changed.add(e.name)
            if attempt==SNAPSHOT_CHANGE_RETRIES:
                raise RuntimeError(f'working file changed during snapshot: {len(changed)} distinct changed file(s) observed across {attempt+1} attempts; snapshot not saved') from e
            time.sleep(SNAPSHOT_CHANGE_RETRY_DELAY)

def _snapshot_once(path,when=None,dry_run=False,exclude=None):
    path=Path(path)
    if path.is_symlink() or Path(gout(path,'rev-parse','--show-toplevel')).resolve()!=path.resolve():
        raise ValueError('snapshot path must be the actual checkout root')
    code,head_raw,head_error=git(path,'rev-parse','--verify','HEAD^{commit}')
    if code==0:
        head=head_raw.decode().strip()
    else:
        symcode,symraw,_=git(path,'symbolic-ref','--quiet','HEAD')
        symbolic=symraw.decode('utf-8','replace').strip()
        # Only an absent, valid branch is an unborn HEAD. Broken objects/refs fail closed.
        if symcode or not symbolic.startswith('refs/heads/') or git(path,'check-ref-format',symbolic)[0]!=0 or not absent_loose_branch(path,symbolic) or git(path,'show-ref','--verify','--quiet',symbolic)[0]!=1:
            raise RuntimeError('cannot establish HEAD or unborn branch: '+head_error)
        head=None
    gitdir=Path(gout(path,'rev-parse','--absolute-git-dir'))
    code,out,err=git(path,'ls-files','-z','--cached','--others','--exclude-standard',timeout=120)
    if code: raise RuntimeError(err)
    names=list(dict.fromkeys(os.fsdecode(x) for x in out.split(b'\0') if x))
    code,tracked_raw,err=git(path,'ls-files','-z','--cached',timeout=120)
    if code: raise RuntimeError(err)
    tracked={os.fsdecode(x) for x in tracked_raw.split(b'\0') if x}
    # NFC comparison detects ambiguous HFS+/APFS spellings, never merges collisions.
    norm=collections.defaultdict(list)
    for name in names: norm[nfc(name)].append(name)
    collisions={name for variants in norm.values() if len(set(variants))>1 for name in variants}
    skipped=[]; eligible=[]
    for name in names:
        f=path/name
        if name in collisions: skipped.append({'path':nfc(name),'reason':'unicode collision'}); continue
        if is_secret(name): skipped.append({'path':nfc(name),'reason':'secret name'}); continue
        try:
            if not f.is_symlink() and f.exists() and f.stat().st_size>MAX_FILE:
                skipped.append({'path':nfc(name),'reason':'over 50 MB'}); continue
        except OSError: skipped.append({'path':nfc(name),'reason':'unreadable'}); continue
        if not f.exists() and not f.is_symlink(): continue  # deleted in the worktree
        if name=='.gitleaks.toml': skipped.append({'path':name,'reason':'scanner configuration'}); continue
        if not stat.S_ISREG(f.lstat().st_mode): skipped.append({'path':nfc(name),'reason':'non-regular working file'}); continue
        eligible.append(name)
    # Git clean filters are arbitrary programs and can have side effects. Never run them.
    if eligible:
        raw=b'\0'.join(os.fsencode(x) for x in eligible)+b'\0'
        code,attrs,err=git(path,'check-attr','-z','--stdin','filter',data=raw,timeout=120)
        if code: raise RuntimeError('filter check failed: '+err)
        fields=attrs.split(b'\0'); filtered=set()
        for pos in range(0,len(fields)-2,3):
            if fields[pos+2] not in (b'unspecified',b'unset'):
                name=os.fsdecode(fields[pos]); filtered.add(name); skipped.append({'path':nfc(name),'reason':'git clean filter'})
        eligible=[name for name in eligible if name not in filtered]
    eligible,work_sizes=plan_bulk(path,eligible,tracked,exclude or [],skipped)
    for item in skipped:
        if 'bytes' not in item:
            try: item['bytes']=(path/item['path']).lstat().st_size
            except OSError: item['bytes']=0
            item['count']=1
    # Start empty, so excluded tracked files never leak from HEAD into the snapshot tree.
    with tempfile.TemporaryDirectory(prefix='keeper-index-') as tmp:
        idx=str(Path(tmp)/'index'); env={'GIT_INDEX_FILE':idx, 'GIT_LITERAL_PATHSPECS':'1', 'GIT_AUTHOR_NAME':'Worktree Keeper','GIT_AUTHOR_EMAIL':'keeper@localhost','GIT_COMMITTER_NAME':'Worktree Keeper','GIT_COMMITTER_EMAIL':'keeper@localhost'}
        # Preserve the staged state as a parent commit, without changing the live index.
        live_index=Path(gout(path,'rev-parse','--git-path','index'))
        if not live_index.is_absolute(): live_index=path/live_index
        if live_index.exists(): shutil.copyfile(live_index,idx)
        else:
            code,_,err=git(path,'read-tree',head if head else '--empty',env=env)
            if code: raise RuntimeError(err)
        code,staged,err=git(path,'ls-files','--stage','-z',env=env,timeout=120)
        if code: raise RuntimeError(err)
        records=[]
        for row in staged.split(b'\0'):
            if not row: continue
            info,raw=row.split(b'\t',1); mode,oid,stage=info.split()
            if stage!=b'0': raise RuntimeError('unmerged index; snapshot skipped')
            records.append((os.fsdecode(raw),oid.decode(),mode))
        size_map={}
        if records:
            code,sizes,err=git(path,'cat-file','--batch-check=%(objectname) %(objectsize)',env=env,data=('\n'.join(r[1] for r in records)+'\n').encode(),timeout=120)
            if code: raise RuntimeError('staged object size check failed: '+err)
            for line in sizes.splitlines():
                bits=line.split()
                if len(bits)!=2 or not bits[1].isdigit(): raise RuntimeError('staged object unavailable')
                size_map[bits[0].decode()]=int(bits[1])
        remove=[]; submodules=set()
        for name,oid,mode in records:
            reason='secret name' if is_secret(name) else 'unicode collision' if name in collisions else 'over 50 MB' if size_map.get(oid,MAX_FILE+1)>MAX_FILE else None
            if mode==b'160000': reason='submodule'; submodules.add(name)
            if reason: remove.append(name); skipped.append({'path':nfc(name),'reason':'staged '+reason,'bytes':size_map.get(oid,0),'count':1})
        if remove:
            raw=b'\0'.join(os.fsencode(x) for x in remove)+b'\0'
            code,_,err=git(path,'update-index','--force-remove','-z','--stdin',env=env,data=raw,timeout=120)
            if code: raise RuntimeError('staged exclusion failed: '+err)
        baseline=head_entries(path,head)
        algorithm=gout(path,'rev-parse','--show-object-format')
        if algorithm not in ('sha1','sha256'): raise RuntimeError('unsupported object format')
        staged_entries={name:(mode.decode(),oid) for name,oid,mode in records if name not in remove}
        eligible=[name for name in eligible if name not in submodules]
        working_entries={name:work_entry(path,name,algorithm,work_sizes[name]) for name in eligible}
        changed_stage={n:v for n,v in staged_entries.items() if baseline.get(n)!=v}
        changed_work={n:v for n,v in working_entries.items() if baseline.get(n)!=v}
        scan_idx=str(Path(tmp)/'scan-index'); scan_env=dict(env,GIT_INDEX_FILE=scan_idx)
        code,_,err=git(path,'read-tree','--empty',env=scan_env)
        if code: raise RuntimeError(err)
        scan_records=[mode.encode()+b' '+oid.encode()+b'\t'+os.fsencode(name)+b'\0' for name,(mode,oid) in changed_stage.items()]
        if scan_records:
            code,_,err=git(path,'update-index','-z','--index-info',env=scan_env,data=b''.join(scan_records),timeout=120)
            if code: raise RuntimeError(err)
        stage_findings=scan_index(path,scan_idx)
        work_idx=str(Path(tmp)/'work-index'); work_env=dict(env,GIT_INDEX_FILE=work_idx)
        code,_,err=git(path,'read-tree','--empty',env=work_env)
        if code: raise RuntimeError(err)
        work_findings=prescan_worktree(path,list(changed_work),work_env,skipped,write=not dry_run,expected=changed_work,algorithm=algorithm)
        for name,entry in working_entries.items():
            if work_entry(path,name,algorithm,work_sizes[name])!=entry: raise WorkingFileChanged(name)
        findings=collections.defaultdict(set)
        for matches in (stage_findings,work_findings):
            for name,rules in matches.items(): findings[name].update(rules)
        for name in findings:
            staged_entries.pop(name,None); working_entries.pop(name,None)
        for name,rules in sorted(findings.items()):
            skipped.append({'path':name,'reason':'secret scan','rules':sorted(rules),'bytes':work_sizes.get(name,0),'count':1})
        scanned_stage_count=len(changed_stage); scanned_work_count=len(changed_work)
        changed_stage={n:v for n,v in changed_stage.items() if n not in findings}
        changed_work={n:v for n,v in changed_work.items() if n not in findings}
        plan={'path':str(path),'dry_run':dry_run,'eligible_count':len(working_entries),
              'eligible_bytes':sum(work_sizes[n] for n in working_entries),
              'eligible':[{'path':nfc(n),'bytes':work_sizes[n]} for n in working_entries],
              'staged_changed':sorted(changed_stage),'working_changed':sorted(changed_work),
              'staged_paths':[{'path':nfc(n),'bytes':size_map[v[1]]} for n,v in sorted(changed_stage.items())],
              'working_paths':[{'path':nfc(n),'bytes':work_sizes[n]} for n in sorted(changed_work)],
              'staged_changed_count':len(changed_stage),'staged_changed_bytes':sum(size_map[v[1]] for v in changed_stage.values()),
              'working_changed_count':len(changed_work),'working_changed_bytes':sum(work_sizes[n] for n in changed_work),
              'staged_scanned_count':scanned_stage_count,'working_scanned_count':scanned_work_count,
              'staged_deleted':sorted(set(baseline)-set(staged_entries)),
              'working_deleted':sorted(set(baseline)-set(working_entries)),'skipped':skipped}
        previous=latest_snapshot(path)
        if previous and working_entries==previous[1] and staged_entries==previous[2]:
            plan['status']='unchanged since '+previous[0]; return plan
        if head and staged_entries==baseline and working_entries==baseline:
            plan['status']='nothing beyond HEAD'; return plan
        if dry_run: return plan
        remove_index_paths(path,env,findings)
        code,stage_tree,err=git(path,'write-tree',env=env)
        if code: raise RuntimeError(err)
        unchanged=[(n,v) for n,v in working_entries.items() if n not in changed_work]
        index_records=[mode.encode()+b' '+oid.encode()+b'\t'+os.fsencode(name)+b'\0' for name,(mode,oid) in unchanged]
        if index_records:
            code,_,err=git(path,'update-index','-z','--index-info',env=work_env,data=b''.join(index_records),timeout=120)
            if code: raise RuntimeError(err)
        remove_index_paths(path,work_env,findings)
        code,tree,err=git(path,'write-tree',env=work_env)
        if code: raise RuntimeError(err)
        parents=['-p',head] if head else []
        code,stage_commit,err=git(path,'commit-tree',stage_tree.strip().decode(),*parents,'-m','Worktree keeper staged snapshot',env=env)
        if code: raise RuntimeError(err)
        code,commit,err=git(path,'commit-tree',tree.strip().decode(),'-p',stage_commit.strip().decode(),'-m','Worktree keeper snapshot',env=env)
        if code: raise RuntimeError(err)
        date=(when or dt.date.today()).strftime('%Y%m%d')
        ident=hashlib.sha256(os.fsencode(str(path.resolve()))).hexdigest()[:12]
        ref=f'refs/wip/{ident}/{date}'
        code,_,err=git(path,'-c','core.hooksPath=/dev/null','update-ref','--no-deref',ref,commit.strip().decode())
        if code: raise RuntimeError(err)
        code,refs,err=git(path,'for-each-ref','--format=%(refname) %(objectname)',f'refs/wip/{ident}/')
        if code: raise RuntimeError(err)
        expired_records=sorted(line.split() for line in refs.decode().splitlines())[:-7]
        expired=[record[0] for record in expired_records]
        for old,old_object in expired_records:
            code,_,err=git(path,'-c','core.hooksPath=/dev/null','update-ref','--no-deref','-d',old,old_object)
            if code: raise RuntimeError('snapshot saved but old ref prune failed: '+err)
    return {'path':str(path),'ref':ref,'commit':commit.decode().strip(),'skipped':skipped,'pruned':expired}

def moved_roots():
    roots=[]
    try:
        for line in MOVED.read_text().splitlines():
            match=MOVED_LINE.match(line)
            if match:
                p=HOME/match.group(1)
                if p.is_dir() and git(p,'rev-parse','--show-toplevel')[0]==0 and Path(gout(p,'rev-parse','--show-toplevel')).resolve()==p.resolve(): roots.append(p)
    except OSError: pass
    return list(dict.fromkeys(roots))

def main(argv=None):
    ap=argparse.ArgumentParser(prog='keeper'); sub=ap.add_subparsers(dest='cmd',required=True)
    p=sub.add_parser('new'); p.add_argument('repo'); p.add_argument('task'); p.add_argument('--owner',required=True); p.add_argument('--until',required=True); p.add_argument('--root',type=Path,default=ROOT)
    p=sub.add_parser('adopt'); p.add_argument('path'); p.add_argument('--owner',required=True); p.add_argument('--task',required=True); p.add_argument('--until',required=True)
    p=sub.add_parser('check'); p.add_argument('--root',type=Path,default=ROOT); p.add_argument('--dry-run',action='store_true'); p.add_argument('--close',action='store_true'); p.add_argument('--state-dir',type=Path,default=STATE); p.add_argument('--board',type=Path,default=BOARD); p.add_argument('--active-json',type=Path,default=None)
    p=sub.add_parser('snapshot'); p.add_argument('paths',nargs='*'); p.add_argument('--root',type=Path,default=ROOT); p.add_argument('--state-dir',type=Path,default=STATE); p.add_argument('--dry-run',action='store_true')
    p=sub.add_parser('push-check'); p.add_argument('paths',nargs='*'); p.add_argument('--root',type=Path,default=ROOT); p.add_argument('--state-dir',type=Path,default=STATE); p.add_argument('--policy',type=Path,default=None); p.add_argument('--active-json',type=Path,default=None); p.add_argument('--dry-run',action='store_true'); p.add_argument('--notify',action='store_true')
    p=sub.add_parser('mirror'); p.add_argument('paths',nargs='*'); p.add_argument('--root',type=Path,default=ROOT); p.add_argument('--state-dir',type=Path,default=STATE); p.add_argument('--mount',type=Path,default=MYBOOK_MOUNT); p.add_argument('--dry-run',action='store_true'); p.add_argument('--apply',action='store_true'); p.add_argument('--verify',action='store_true')
    p=sub.add_parser('offload'); p.add_argument('--state-dir',type=Path,default=STATE); p.add_argument('--mount',type=Path,default=MYBOOK_MOUNT); p.add_argument('--days',type=int,default=14); p.add_argument('--dry-run',action='store_true'); p.add_argument('--apply',action='store_true'); p.add_argument('--hf-link-plan',action='store_true')
    p=sub.add_parser('auto-commit'); p.add_argument('--root',type=Path,default=ROOT); p.add_argument('--state-dir',type=Path,default=STATE); p.add_argument('--active-json',type=Path,default=None); p.add_argument('--nudge-hours',type=float,default=24); p.add_argument('--autosave-hours',type=float,default=72); p.add_argument('--dry-run',action='store_true'); p.add_argument('--nudge',action='store_true'); p.add_argument('--apply',action='store_true')
    p=sub.add_parser('close-idle-sessions'); p.add_argument('--dry-run',action='store_true'); p.add_argument('--apply',action='store_true'); p.add_argument('--hours',type=float,default=None); p.add_argument('--state-dir',type=Path,default=STATE); p.add_argument('--ledger',type=Path,default=None); p.add_argument('--inbox-log',type=Path,default=None); p.add_argument('--roles-json',type=Path,default=None); p.add_argument('--agents-md',type=Path,default=None); p.add_argument('--view-json',type=Path,default=None); p.add_argument('--no-inbox-log',action='store_true')
    a=ap.parse_args(argv)
    try:
        if a.cmd=='new':
            path=new(a.repo,a.task,a.owner,a.until,a.root); print(path)
            registration=owner_for(path).get('awo',{})
            if registration.get('state')=='registered': print(f"keeper: AWO task {registration['project']}/{registration['task_id']}",file=sys.stderr)
            else: print('keeper: AWO task not registered: '+registration.get('reason','unknown'),file=sys.stderr)
            return 0
        if a.cmd=='adopt':
            result=adopt(a.path,a.owner,a.task,a.until); print(result)
            registration=owner_for(Path(a.path)).get('awo',{})
            if registration.get('state')=='registered': print(f"keeper: AWO task {registration['project']}/{registration['task_id']}",file=sys.stderr)
            else: print('keeper: AWO task not registered: '+registration.get('reason','unknown'),file=sys.stderr)
            return 0
        if a.cmd=='check':
            report=check(a.root,main_paths=primary_roots(a.state_dir/'config.json'))
            if a.close:
                config=a.state_dir/'config.json'
                try: cfg=json.loads(config.read_text())
                except (OSError,ValueError): cfg={}
                try: configured_after=dt.date.fromisoformat(cfg.get('auto_close_after','2026-11-20'))
                except (ValueError,TypeError): configured_after=dt.date.max
                if a.dry_run or cfg.get('auto_close') is not True or dt.date.today()<max(AUTO_AFTER,configured_after): report['close']='disabled (dry-run, date, or config)'
                else:
                    report['closed']=[]
                    for item in report['items']:
                        if item['classification']=='A':
                            ok,why=safe_close(item,a.root); report['closed'].append({'path':item['path'],'closed':ok,'reason':why})
            if not a.dry_run: write_report(report,a.state_dir,a.board,active_path=a.active_json)
            print(json.dumps(report,ensure_ascii=False,indent=2)); return 0 if report['context_complete'] else 2
        if a.cmd=='push-check':
            pm=_sibling('push_monitor')
            roots=[Path(x) for x in a.paths] if a.paths else list(dict.fromkeys(moved_roots()+primary_roots(a.state_dir/'config.json')))
            effective_dry_run=bool(a.dry_run or not a.notify)
            kwargs={'roots':roots,'state_dir':a.state_dir,'policy_path':a.policy,'dry_run':effective_dry_run,'notify':bool(a.notify)}
            if a.active_json is not None: kwargs['active_path']=a.active_json
            report=pm.run_push_check(**kwargs)
            print(json.dumps(report,ensure_ascii=False,indent=2))
            return 1 if report.get('notify_status')=='error' else 0
        if a.cmd=='mirror':
            ml=_sibling('mybook_lifecycle')
            roots=[Path(x) for x in a.paths] if a.paths else list(dict.fromkeys(moved_roots()+primary_roots(a.state_dir/'config.json')))
            effective_dry_run=bool(a.dry_run or not a.apply)
            result=ml.run_mirror(repos=roots,mount=a.mount,state_dir=a.state_dir,dry_run=effective_dry_run,verify=bool(a.verify))
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return 0 if result.get('ok') else 1
        if a.cmd=='offload':
            ml=_sibling('mybook_lifecycle')
            effective_apply=bool(a.apply and not a.dry_run)
            effective_dry_run=not effective_apply
            result=ml.run_offload(mount=a.mount,state_dir=a.state_dir,days=a.days,dry_run=effective_dry_run,apply=effective_apply,hf_link_plan=bool(a.hf_link_plan))
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return 0 if result.get('ok') else 1
        if a.cmd=='auto-commit':
            ac=_sibling('auto_commit')
            effective_nudge=bool(a.nudge and not a.dry_run)
            effective_apply=bool(a.apply and not a.dry_run)
            effective_dry_run=bool(a.dry_run or not (a.nudge or a.apply))
            kwargs={'root':a.root,'state_dir':a.state_dir,'nudge_hours':a.nudge_hours,'autosave_hours':a.autosave_hours,'dry_run':effective_dry_run,'apply':effective_apply,'nudge':effective_nudge}
            if a.active_json is not None: kwargs['active_path']=a.active_json
            result=ac.run_auto_commit(**kwargs)
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return 1 if any(r.get('status') in ('error','nudge-error','scan-unavailable') for r in result.get('results',[])) else 0
        if a.cmd=='close-idle-sessions':
            idle=_sibling('idle_sessions')
            effective_apply=bool(a.apply and not a.dry_run)
            effective_dry_run=not effective_apply
            kwargs={'hours':a.hours,'dry_run':effective_dry_run,'apply':effective_apply,'state_dir':a.state_dir,'no_inbox_log':bool(a.no_inbox_log)}
            if a.ledger is not None: kwargs['ledger_path']=a.ledger
            if a.inbox_log is not None: kwargs['inbox_log']=a.inbox_log
            if a.roles_json is not None: kwargs['roles_json']=a.roles_json
            if a.agents_md is not None: kwargs['agents_md']=a.agents_md
            if a.view_json is not None: kwargs['view_json']=a.view_json
            result=idle.run_close_idle_sessions(**kwargs)
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return 0 if result.get('ok') else 1
        excludes=snapshot_excludes(a.state_dir/'config.json')
        paths=[Path(x) for x in a.paths] if a.paths else inventory(a.root)+moved_roots()+primary_roots(a.state_dir/'config.json')
        if not a.paths:
            for candidate in list(paths):
                if candidate.is_symlink(): continue
                code,out,_=git(candidate,'worktree','list','--porcelain','-z')
                if code==0 and out.startswith(b'worktree '):
                    paths.append(Path(os.fsdecode(out.split(b'\0',1)[0][9:])))
        paths=list(dict.fromkeys(paths))
        # Broken/shared metadata are excluded to prevent use of the wrong worktree index.
        paths=[p for p in paths if not p.is_symlink()]
        known=list(dict.fromkeys(paths+inventory(a.root)))
        counts=collections.Counter(str(metadata(p)) for p in known if not p.is_symlink() and metadata(p))
        results=[]
        for path in paths:
            m=metadata(path)
            if m and (counts[str(m)]>1 or not m.exists()): results.append({'path':str(path),'error':'shared or broken metadata'}); continue
            if m:
                try:
                    if Path((m/'gitdir').read_text().strip()).resolve() != (path/'.git').resolve():
                        results.append({'path':str(path),'error':'metadata reverse pointer mismatch'}); continue
                except OSError:
                    results.append({'path':str(path),'error':'metadata reverse pointer unavailable'}); continue
            try: results.append(snapshot(path,dry_run=a.dry_run,exclude=excludes))
            except (OSError,RuntimeError,ValueError) as e: results.append({'path':str(path),'error':str(e)})
        if not a.dry_run:
            atomic_json(a.state_dir/'snapshot-latest.json',{'timestamp':iso(),'results':results})
            try:
                _sibling('mybook_lifecycle').rotate_log(a.state_dir/'snapshot.log',max_bytes=SNAPSHOT_LOG_MAX_BYTES,keep=SNAPSHOT_LOG_KEEP)
            except Exception:
                pass
        print(json.dumps(results,ensure_ascii=False,indent=2)); return 1 if any('error' in x for x in results) else 0
    except (OSError,RuntimeError,ValueError) as e:
        print(f'keeper: {e}',file=sys.stderr); return 1

if __name__=='__main__': sys.exit(main())
