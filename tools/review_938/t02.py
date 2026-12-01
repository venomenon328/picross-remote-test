"""One-time read-only recheck of the two published REC-A-T02 generations."""
from base64 import b64decode
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

root = Path(os.environ['RECOVERY_SOURCE']).resolve()
sys.path.insert(0, str(root))
from tools import production_recovery as recovery, production_remote_reader as reader, work_publish as pw

repository = 'venomenon328/picross-remote-test'
output = Path(os.environ['RECOVERY_OUTPUT'])
output.mkdir(exist_ok=True, parents=True)
def gh(*args):
    return subprocess.check_output(['gh', *args])
def api(endpoint):
    return json.loads(gh('api', ('repos/' + repository + '/' + endpoint).rstrip('/')))
def save(name, value):
    (output / name).write_bytes((reader.canonical(value) + '\n').encode())
ids = [15430449752, 15432507198, 15432312199, 15432620144, 15431438519, 15433640379]
def candidate_probe(req, record, marker, originals, base, slot):
    """Build the next pair from genuine T02 Git inputs in a disposable local clone."""
    from tempfile import TemporaryDirectory
    from tools import publish_git as transport
    def git(*args):
        return subprocess.check_output(['git', '-C', str(target), *args], text=True, encoding='utf-8').strip()
    def commit(oid):
        return dict(sha=oid, parents=[{'sha': git('rev-parse', oid+'^')}],
                    message=git('show','-s','--format=%B',oid), tree={'sha':git('rev-parse',oid+'^{tree}')},
                    committer={'date':git('show','-s','--format=%cI',oid)})
    with TemporaryDirectory() as area:
        target = Path(area)
        git('init','-q')
        git('config','core.autocrlf','false')
        git('config','user.name','REC-A-T02')
        git('config','user.email','fixture@example.invalid')
        transport.git(target,'fetch','--no-tags','--depth=2','--',transport.REMOTE,base,
                      req['expected'],req['input']['product'])
        git('checkout','-q','--detach',base)
        git('commit','--allow-empty','-qm','Independent synthetic main advance (runner only)')
        main=git('rev-parse','HEAD')
        req=dict(req,main=main,tools=main,input=dict(req['input'],pr=slot))
        report=dict(marker=marker,work_head=req['expected'],product=req['input']['product'])
        work, head=recovery.candidates(target,target,req,report,record)
        recovery.verify_candidates(target,req,report,record,work,head)
        after=reader.parse(transport.git(target,'show',work+':'+recovery.current.path(req['job'])))
        product=commit(head)
        proof=recovery.pair_originals(api,req,product)
        ready=dict(origin=originals['origin'],origin_main=originals['origin_main'],work=commit(work),
                   product=product,pair=proof)
        following=dict(req,expected=work,record_sha256=sha256(recovery.current.encoded(after)).hexdigest(),
                       main=base,tools=base,input=dict(req['input'],product=head))
        assert reader.recovery_predecessor(following,after,ready)==marker
        assert reader.continuation_format({'recovery_pair':proof}) == reader.PAIR_FORMAT
        save(req['job']+'-candidate.json', dict(scope='runner-local candidate; historical predecessor from GitHub',
             request=req, following=following, record=after, originals=ready, marker=marker))
        print('pair-v2 writer and reader, local pair on independent basis, real predecessor trees',
              req['job'], main, work, head, flush=True)

print('PW-RECOVERY-A / REC-A-B01 product 7b7eacfb9f5e74f7e7aa5b87e238f61a2f416b51', flush=True)
pins = {'tools/production_recovery.py': 'eceb9bffa7079765e29e183076a3b391010067e3', 'tools/production_remote_reader.py': '6d54f8625171b55c7b1ad588639aef2b60532b16', 'tools/production_remote_continuation.py': '9713efc505aebbb10093ccff4722ad8adffbab1a', 'tools/work_publish.py': '3712e053ec5dd1de662f54c4dd8a2676cc5caaf3'}
for name, oid in pins.items():
    assert reader.blob_id((root / name).read_bytes()) == oid
print(pins, flush=True)
with pw.publisher_auth('env' if 'GH_TOKEN' in os.environ else 'gh', None):
    assert pw.REPO == repository and api('')['id'] == 1470169013
    for aid in ids:
        meta = api(f'actions/artifacts/{aid}')
        data = gh('api', f'repos/{repository}/actions/artifacts/{aid}/zip')
        assert len(data) == meta['size_in_bytes'] and 'sha256:'+sha256(data).hexdigest() == meta['digest']
        path = output / (str(aid) + '.zip')
        path.write_bytes(data)
        with ZipFile(path) as z:
            m = json.loads(z.read('manifest.json'))
            originals = json.loads(z.read('originals.json'))
            assert all(len(z.read(f)) == val['bytes'] and sha256(z.read(f)).hexdigest()==val['sha256']
                       for f,val in m['files'].items())
        context = m['context']
        result = reader.evaluate_originals(originals, context)
        print(aid, result['status'], result.get('ci', {}).get('status'), result['work'], result['head'], flush=True)
        if aid not in (15430449752,15431438519): continue
        invocation = reader.parse(originals['request_commit']['message'].partition('\n\n')[2])['request']
        main = reader.ref(api('git/ref/heads/main'), 'heads/main')
        req = dict(invocation, main=main, tools=main, expected=result['work'],
                   record_sha256=result['published_record_sha256'],
                   input=dict(invocation['input'], product=result['head'], pr=result['pr']))
        record = reader.parse(b64decode(originals['completion_record']['content']))
        proof = recovery.predecessor_originals(api, req)
        marker = reader.recovery_predecessor(req, record, proof)
        assert marker == reader.product_origin(originals['product_commit'], req['job'])[1]
        candidate_probe(req, record, marker, proof, invocation['main'], result['pr'])
        save(f'{aid}-pair.json', dict(request=req, record=record, originals=proof, marker=marker))
        print('previous request, original worker, exact commit pair, record and tree verified', aid, flush=True)

from hashlib import file_digest
for f in sorted(output.iterdir()):
    if f.name != 't02.log':
        print(f.name, f.stat().st_size, sha256(f.read_bytes()).hexdigest())
