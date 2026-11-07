#!/usr/bin/env python3
"""Inventory WIP tree findings before optional, compare-and-delete ref removal."""
import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import re
import tempfile

import keeper as k

def repos(root, state):
    paths=k.inventory(root)+k.moved_roots()+k.primary_roots(state/'config.json')
    result={}; errors=[]
    for path in paths:
        if path.is_symlink() or not path.is_dir(): continue
        code,out,_=k.git(path,'rev-parse','--path-format=absolute','--git-common-dir')
        if code:
            errors.append({'path':str(path),'error':'git common directory unavailable'}); continue
        common=os.fsdecode(out).strip()
        if common not in result:
            code,worktrees,_=k.git(path,'worktree','list','--porcelain','-z')
            primary=Path(os.fsdecode(worktrees.split(b'\0',1)[0][9:])) if code==0 and worktrees.startswith(b'worktree ') else path
            result[common]=primary
    return list(result.values()),errors

def scan_ref(repo,ref,sha,cache=None,timeout=600):
    if cache is None: cache={}
    finding={}
    with tempfile.TemporaryDirectory(prefix='keeper-ref-index-') as tmp:
        idx=str(Path(tmp)/'index'); env={'GIT_INDEX_FILE':idx}
        revs=[sha]
        code,subject,_=k.git(repo,'log','-1','--format=%s',sha+'^')
        if code==0 and subject.strip()==b'Worktree keeper staged snapshot': revs.append(sha+'^')
        for rev in revs:
            code,tree,_=k.git(repo,'rev-parse',rev+'^{tree}')
            if code: raise RuntimeError('cannot identify snapshot tree')
            tree=tree.strip().decode()
            if tree in cache:
                for path,rules in cache[tree].items(): finding.setdefault(path,set()).update(rules)
                continue
            code,_,_=k.git(repo,'read-tree',rev,env=env,timeout=120)
            if code: raise RuntimeError('cannot read snapshot tree')
            result=k.scan_index(repo,idx,timeout=timeout); cache[tree]=result
            for path,rules in result.items(): finding.setdefault(path,set()).update(rules)
    code,headpaths,_=k.git(repo,'ls-tree','-r','--name-only','-z','HEAD',timeout=120)
    if code:
        symcode,symraw,_=k.git(repo,'symbolic-ref','--quiet','HEAD')
        symbolic=symraw.decode('utf-8','replace').strip()
        if (symcode or not symbolic.startswith('refs/heads/') or
            k.git(repo,'check-ref-format',symbolic)[0]!=0 or
            not k.absent_loose_branch(Path(repo),symbolic) or
            k.git(repo,'show-ref','--verify','--quiet',symbolic)[0]!=1):
            raise RuntimeError('cannot inspect HEAD paths')
        headpaths=b''
    tracked={os.fsdecode(x) for x in headpaths.split(b'\0') if x}
    return [{'path':p,'rules':sorted(r),'head_tracked':p in tracked} for p,r in sorted(finding.items())]

def scan_repo(repo,timeout=600):
    entry={'repository':str(repo),'refs':[],'remote':k.remote_push_check(repo)}
    code,out,_=k.git(repo,'for-each-ref','--format=%(refname) %(objectname)','refs/wip/',timeout=120)
    if code: entry['error']='cannot list refs'; return entry
    cache={}
    for line in out.decode('utf-8','replace').splitlines():
        ref,sha=line.split(' ',1); item={'ref':ref,'commit':sha,'findings':[],'status':'retained'}
        try: item['findings']=scan_ref(repo,ref,sha,cache,timeout=timeout)
        except (OSError,RuntimeError,ValueError) as e: item['status']='scan_failed'; item['error']=str(e)
        entry['refs'].append(item)
    return entry

def save(path,report):
    k.atomic_json(path,report)
    with path.open('rb') as f: os.fsync(f.fileno())
    fd=os.open(str(path.parent),os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--report',type=Path,required=True)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--resume',action='store_true')
    parser.add_argument('--retry-failed',action='store_true')
    parser.add_argument('--repo',type=Path,help='scan one repository root only')
    parser.add_argument('--scan-timeout',type=int,default=600,help='seconds per tree (default 600)')
    args=parser.parse_args()
    if args.scan_timeout<1: raise RuntimeError('scan timeout must be positive')
    if args.repo and (args.apply or args.resume or args.retry_failed):
        raise RuntimeError('--repo is only valid for a new inventory')
    if sum((args.apply,args.resume,args.retry_failed))>1:
        raise RuntimeError('choose one operation')
    if args.retry_failed:
        report=json.loads(args.report.read_text())
        if report.get('scan_complete') is not True:
            raise RuntimeError('complete inventory required before retry')
        report['review_status']='pending'; save(args.report,report)
        for repo in report['repositories']:
            cache={}
            for ref in repo['refs']:
                if ref['status']!='scan_failed': continue
                try:
                    ref['findings']=scan_ref(repo['repository'],ref['ref'],ref['commit'],cache,timeout=args.scan_timeout)
                    ref['status']='retained'; ref.pop('error',None)
                except (OSError,RuntimeError,ValueError) as e: ref['error']=str(e)
                save(args.report,report)
    elif args.apply:
        report=json.loads(args.report.read_text())
        if report.get('scan_complete') is not True:
            raise RuntimeError('complete evidence inventory required before deletion')
        if report.get('review_status') != 'PASS':
            raise RuntimeError('Antigravity PASS must be recorded before deletion')
        for repo in report['repositories']:
            for ref in repo['refs']:
                if ref['status']!='retained' or not ref['findings']: continue
                # The complete finding evidence is durable before the first deletion.
                if (not ref['ref'].startswith('refs/wip/') or
                    not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}',ref['commit'])):
                    ref['status']='delete_failed'; ref['error']='invalid ref or object id'; save(args.report,report); continue
                code,_,_=k.git(repo['repository'],'-c','core.hooksPath=/dev/null','update-ref','--no-deref','-d',ref['ref'],ref['commit'])
                ref['status']='deleted' if code==0 else 'delete_failed'
                save(args.report,report)
    else:
        if args.repo:
            if args.repo.is_symlink(): raise RuntimeError('repository symlink rejected')
            repo=args.repo.resolve()
            if Path(k.gout(repo,'rev-parse','--show-toplevel')).resolve()!=repo:
                raise RuntimeError('--repo must be a repository root')
            paths,errors=[repo],[]
        else: paths,errors=repos(k.ROOT,k.STATE)
        if args.resume:
            report=json.loads(args.report.read_text())
            known={str(p) for p in paths}
            done={entry['repository'] for entry in report['repositories']}
            if report.get('scan_complete') or report.get('expected_repositories')!=len(paths) or not done<=known:
                raise RuntimeError('cannot resume changed or complete inventory')
            paths=[p for p in paths if str(p) not in done]
            report['discovery_errors']=errors
            report['review_status']='pending'
        else:
            report={'timestamp':k.iso(),'discovery_errors':errors,'repositories':[],
                    'expected_repositories':len(paths),'scan_complete':False,'review_status':'pending'}
        save(args.report,report)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures=[pool.submit(scan_repo,path,args.scan_timeout) for path in paths]
            for future in concurrent.futures.as_completed(futures):
                report['repositories'].append(future.result())
                save(args.report,report)
        report['scan_complete']=True
        save(args.report,report)
    refs=[r for repo in report['repositories'] for r in repo['refs']]
    print(json.dumps({'repositories':len(report['repositories']),'refs':len(refs),
                      'deleted':sum(r['status']=='deleted' for r in refs),
                      'flagged':sum(bool(r['findings']) for r in refs),
                      'failed':sum(r['status'] in ('scan_failed','delete_failed') for r in refs),
                      'discovery_errors':len(report['discovery_errors'])}))

if __name__=='__main__': main()
