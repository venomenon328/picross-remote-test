"""Offline Step 5 continuation and Package CI reader for GitHub originals."""
import argparse
from base64 import b64decode
from datetime import datetime, timedelta, timezone
from hashlib import file_digest, sha1, sha256
import json
from pathlib import Path
import re
import stat
from urllib.parse import urlencode
from zipfile import BadZipFile, ZipFile

REPOSITORIES = {'venomenon328/picross': 1381196633, 'venomenon328/picross-remote-test': 1470169013}
WORKFLOW = 'ci-modular.yml'
WORKFLOW_PATH = '.github/workflows/' + WORKFLOW
PREFLIGHT_STEP = 'Read capabilities and trigger before image setup'
PUBLISH_STEP = 'Execute and acknowledge bound operation'
PAIR_MARKER = 'PW-Step5-Candidate: '
SHA = re.compile('[0-9a-f]{40}')
DIGEST = re.compile('[0-9a-f]{64}')
JOB = re.compile(r'pz-[a-z0-9][a-z0-9-]{0,59}')
RECOVERY = 'pw-step5-recovery-v1'


def require(ok, message):
    if not ok:
        raise ValueError(message)


# Deliberately independent: this reader also ships alone in offline deliveries.
EXTERNAL_ASSET_ORIGIN = ('venomenon328/picross-production-assets', 1480862642,
                         'dfc702e374ee07961dea8a3a8fb0fa1571154736')


def asset_repository(record, work_repo, originals, tag_row, release, anchor):
    binding = record['work_release']
    expected = {'id': release['id'], 'anchor': anchor}
    if record.get('format') == 'picross-authoring-current-v4':
        require(work_repo == 'venomenon328/picross' and EXTERNAL_ASSET_ORIGIN is not None, 'External asset reader is not provisioned')
        repository, repository_id, trusted_anchor = EXTERNAL_ASSET_ORIGIN
        expected.update(repository=repository, repository_id=repository_id)
        info = originals.get('asset_repository')
        require(isinstance(info, dict) and type(info.get('id')) is int
                and type(release['id']) is int and release['id'] > 0
                and type(binding.get('repository_id')) is int and type(binding.get('id')) is int
                and anchor == trusted_anchor and info == {'full_name': repository, 'id': repository_id},
                'Different asset repository identity')
        prefix = 'https://api.github.com/repos/' + repository
        require(tag_row.get('url') == prefix + '/git/refs/tags/work-prod-' + record['puzzle_id']
                and release.get('url') == prefix + '/releases/' + str(binding['id']),
                'Different asset original source')
    else:
        require('asset_repository' not in originals, 'Unexpected external asset original')
        repository = work_repo
    require(binding == expected, 'Different work release generation')
    return repository


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


def execution_binding(req, ref, commit, invocation, basis):
    """Derive a closed phase proof from an independently checked request and invocation."""
    origin = req['main']
    require(req['tools'] == origin and all(isinstance(s, str) and SHA.fullmatch(s)
            for s in (origin, invocation['execution'], basis, commit)), 'Invalid execution revision')
    prefix = 'refs/heads/work-prod-control/remote/' + req['job'] + '/'
    require(JOB.fullmatch(req['job']) and ref in {prefix + digest({'request': req, 'mode': mode})
            for mode in ('preflight', 'execute')} and invocation.get('ref', ref) == ref
            and invocation.get('commit', commit) == commit, 'Invalid execution ref or commit')
    keys = ('repository_id', 'trigger', 'trigger_attempt', 'worker', 'worker_attempt')
    require(all(type(invocation[k]) is int and 0 < invocation[k] < 2**53 for k in keys)
            and invocation['repository_id'] == REPOSITORIES[req['repository']], 'Different execution identity')
    return {'format': 'pw-remote-execution/v1', **{k: invocation[k] for k in keys}, 'ref': ref,
            'commit': commit, 'request_digest': digest(req), 'origin': origin,
            'execution': invocation['execution'], 'basis': basis}


def fresh_execution(proof, main):
    require(isinstance(main, str) and SHA.fullmatch(main), 'Missing current Main observation')
    return digest({'binding': proof, 'current_main': main})


def product_branch(job):
    return 'content/integrate-' + job


def marker(job, owner):
    return f'<!-- picross-production {job} {owner} -->'


def draft_metadata(req, owner):
    job = req['job']
    issue = req['issue']
    body = marker(job, owner) + '\n\nProduktintegration für ' + job + '.'
    if issue is not None:
        body += '\n\nZugeordnetes Issue: #' + str(issue) + '.'
    return {'head': product_branch(job), 'base': 'main', 'draft': True,
            'title': 'Rätsel integrieren · ' + job, 'body': body}


def pr_query(repository, job):
    return 'pulls?' + urlencode({'head': repository.split('/')[0] + ':' + product_branch(job),
                                 'state': 'all', 'per_page': 2})


def pr_slot(rows):
    require(isinstance(rows, list) and len(rows) <= 1, 'Ambiguous product PR ownership')
    return rows[0] if rows else None


def product_pr_identity(req, pr, head, owner, repository_id):
    repository = req['repository']
    marks = [line for line in (pr.get('body') or '').splitlines()
             if line.strip().startswith('<!-- picross-production')]
    require(type(pr.get('number')) is int and pr['number'] > 0 and
            (req.get('pr') is None or req['pr'] == pr['number']) and
            all(pr[side]['repo']['full_name'] == repository and
                (repository_id is None or pr[side]['repo']['id'] == repository_id) for side in ('head', 'base')) and
            pr['head']['ref'] == product_branch(req['job']) and pr['head']['sha'] == head and
            pr['base']['ref'] == 'main' and marks == [marker(req['job'], owner)],
            'Foreign product PR or changed head')


def recovery_pr_slot(req, pr, head, owner, repository_id):
    # Main is read separately before publishing. Until the PR head is synchronized,
    # GitHub can still report its previous base SHA for the same open slot.
    product_pr_identity(req, pr, head, owner, repository_id)
    require(pr['state'] == 'open', 'Expected the original product PR to remain open')


class BaseChanged(ValueError):
    """The otherwise bound, open PR or protection read names a different main commit."""


def same_base(observed, expected):
    require(SHA.fullmatch(observed or ''), 'Invalid main commit')
    if observed != expected:
        raise BaseChanged('Product PR basis changed')


def associated(req, pr, head, owner, *, merged=False, draft=False, repository_id=None, basis=None):
    product_pr_identity(req, pr, head, owner, repository_id)
    if merged:
        require(pr['state'] == 'closed' and pr['merged'] is True and pr['merged_at']
                and SHA.fullmatch(pr.get('merge_commit_sha') or ''), 'Verified merged product PR required')
    else:
        require(pr['state'] == 'open', 'Product PR closed or basis changed')
        same_base(pr['base']['sha'], basis or req['main'])
        require(not draft or pr.get('draft') is True, 'Expected the associated draft PR')
    return pr


def commit_parents(row, sha, parents):
    require(SHA.fullmatch(sha) and row['sha'] == sha and [p['sha'] for p in row['parents']] == parents,
            'Different Git commit or parents')


def owner(row, sha, parent):
    commit_parents(row, sha, [parent])
    match = re.fullmatch(r'.+\n\nPW-Remote: ([a-f0-9]{64})\n?', row['message'])
    require(match, 'Commit is not bound to this remote operation')
    return match[1]


def product_origin(row, job):
    """Keep the original PR marker across independently owned recovery operations."""
    title = row['message'].split('\n', 1)[0]
    if title.startswith('Recover '):
        fields = title.split(' ', 4)
        require(len(fields) in (4, 5) and fields[1] == job and SHA.fullmatch(fields[2])
                and DIGEST.fullmatch(fields[3]), 'Invalid recovery product')
        if len(fields) == 5:
            previous = embedded_request(row)
            require(previous['job'] == job and previous['input']['origin_request'] == fields[2]
                    and row['message'].rstrip('\n') == pair_message(previous, fields[3]),
                    'Different embedded recovery request')
        return fields[2], fields[3]
    require(title == 'Integrate ' + job, 'Unknown product generation')
    return None, owner(row, row['sha'], row['parents'][0]['sha'])


def recovery_input(req):
    closed(req, {'format', 'operation', 'repository', 'job', 'expected', 'record_sha256',
                 'main', 'tools', 'issue', 'input'}, 'Unexpected recovery request')
    options = req['input']
    closed(options, {'origin_request', 'product', 'pr'}, 'Unexpected recovery input')
    require(req['format'] == RECOVERY and req['operation'] == 'recover-step5'
            and req['repository'] in REPOSITORIES and JOB.fullmatch(req['job'])
            and req['main'] == req['tools'] and DIGEST.fullmatch(req['record_sha256'])
            and all(SHA.fullmatch(oid) for oid in (req['expected'], req['main'], options['product'],
                                                   options['origin_request']))
            and all(n is None or type(n) is int and 0 < n < 2**53 for n in (req['issue'], options['pr'])),
            'Invalid recovery binding')
    return req


def pair_message(req, marker_id):
    return (f"Recover {req['job']} {req['input']['origin_request']} {marker_id} pair-v2 {canonical(req)}"
            f"\n\nPW-Remote: {digest(req)}")


def embedded_request(product):
    title = product['message'].split('\n', 1)[0].split(' ', 4)
    if len(title) == 5:
        require(title[4].startswith('pair-v2 '), 'Unknown recovery pair')
        return recovery_input(parse(title[4][8:]))
    return None


def pair_commit(tree, expected, message, timestamp):
    # The product supplies the time. A given product and approved work delta
    # therefore have exactly one possible work commit, including its metadata.
    identity = f'Picross Recovery <recovery@picross.invalid> {timestamp} +0000'
    return (f'tree {tree}\nparent {expected}\nauthor {identity}\ncommitter {identity}\n\n'
            f'{message}\n').encode()


def object_id(kind, raw):
    return sha1(f'{kind} {len(raw)}\0'.encode() + raw).hexdigest()


def tree_id(entries):
    # Git sorts directory names as though they end in a slash.
    ordered = sorted(entries, key=lambda k: (k + ('/' if entries[k][0] == '040000' else '')).encode())
    chunks = []
    for name in ordered:
        mode, oid = entries[name]
        chunks.append(mode.lstrip('0').encode() + b' ' + name.encode() + b'\0' + bytes.fromhex(oid))
    return object_id('tree', b''.join(chunks))


def replacement_tree(trees, path, old_blob, new_blob, root):
    """Rebuild only the ancestors of one regular blob, preserving every sibling and mode."""
    parts = path.split('/')
    require(len(trees) == len(parts), 'Incomplete record tree proof')
    before, after = old_blob, new_blob
    for level in reversed(range(len(parts))):
        entries = trees[level]
        name = parts[level]
        mode = '100644' if level == len(parts) - 1 else '040000'
        require(entries.get(name) == [mode, before], 'Different predecessor record path, mode or bytes')
        before = tree_id(entries)
        after = tree_id({**entries, name: [mode, after]})
    require(before == root, 'Different predecessor work tree')
    return after


def verify_pair(req, record, work, product, proof, marker_id):
    previous = embedded_request(product)
    legacy = previous is None
    fields = {'parent', 'trees'} | ({'invocation', 'basis', 'worker'} if legacy else set())
    closed(proof, fields, 'Incomplete recovery publication proof')
    if legacy:
        invocation = proof['invocation']
        envelope = parse(invocation['message'].partition('\n\n')[2])
        previous = recovery_input(envelope['request'])
        require(invocation['message'].rstrip('\n') == 'PW remote request v1\n\n' + canonical(
            {'mode': 'execute', 'request': previous}) and proof['basis']['sha'] == previous['main']
            and invocation['tree']['sha'] == proof['basis']['tree']['sha'], 'Different previous recovery invocation')
        commit_parents(invocation, proof['worker']['trigger']['head_sha'], [previous['main']])
    expected, head = previous['expected'], product['sha']
    generation = digest(previous)
    require(matching_fields(previous, {k: req[k] for k in ('repository', 'job', 'issue')})
            and previous['input']['origin_request'] == req['input']['origin_request']
            and owner(product, head, previous['main']) == owner(work, work['sha'], expected) == generation
            and work['message'] == product['message'] and proof['parent']['sha'] == expected,
            'Different previous recovery request or parents')
    encoded = (canonical(record) + '\n').encode()
    prior = {**record, 'integration': {**record['integration'], 'commit': previous['input']['product']}}
    old = (canonical(prior) + '\n').encode()
    require(record['integration']['commit'] == head and sha256(old).hexdigest() == previous['record_sha256'],
            'Recovery changed the approved record')
    path = f"content/authoring/{req['job']}/current/record.json"
    tree = replacement_tree(proof['trees'], path, blob_id(old), blob_id(encoded), proof['parent']['tree']['sha'])
    require(work['tree']['sha'] == tree, 'Different recovery work delta')
    if legacy:
        result = dict(request=generation, request_ref=f"work-prod-control/remote/{req['job']}/{digest(envelope)}",
                      work=work['sha'], head=head, published_record_sha256=sha256(encoded).hexdigest())
        connector_workflow(previous, result, invocation['sha'], proof['worker'], REPOSITORIES[req['repository']])
    else:
        message = pair_message(previous, marker_id)
        timestamp = int(expiry(product['committer']['date']).timestamp())
        require(product['message'].rstrip('\n') == message
                and object_id('commit', pair_commit(tree, expected, message, timestamp)) == work['sha'],
                'Different published recovery work commit')


def prepared_pair(origin, invocation, work, product, evidence):
    """Bind the prepared pair to a trusted attempt without attributing the push to it."""
    closed(evidence, {'trigger', 'attempt', 'job', 'annotation', 'input_record'}, 'Unexpected prepared pair proof')
    repository, job = origin['repository'], origin['job']
    repository_id = REPOSITORIES[repository]
    branch = 'work-prod-control/remote/' + job + '/' + digest({'mode': 'execute', 'request': origin})
    trigger, attempt, worker = (evidence[k] for k in ('trigger', 'attempt', 'job'))
    require(run_source(trigger, repository, repository_id, event='push', branch=branch, head=invocation['sha'])
            and trigger['path'] == '.github/workflows/work-growth.yml'
            and matching_fields(trigger, {'status': 'completed', 'conclusion': 'success'}),
            'Different original Step 5 request trigger')
    tool = attempt['head_sha']
    require(run_source(attempt, repository, repository_id, event='workflow_run', branch='main', head=tool)
            and matching_fields(attempt, {'path': '.github/workflows/pw-remote.yml',
                                          'display_title': 'PW remote ' + branch, 'status': 'completed'})
            and matching_fields(worker, {'name': 'worker', 'run_id': attempt['id'], 'run_attempt': attempt['run_attempt'],
                'head_sha': tool, 'status': 'completed',
                'check_run_url': f'https://api.github.com/repos/{repository}/check-runs/{worker["id"]}'}),
            'Different prepared Step 5 worker attempt')
    note = evidence['annotation']
    require(note['annotation_level'] == 'notice' and note['message'].startswith(PAIR_MARKER),
            'Expected the original Step 5 candidate annotation')
    identity = dict(repository_id=repository_id, execution=tool, trigger=trigger['id'],
                    trigger_attempt=trigger['run_attempt'], worker=attempt['id'], worker_attempt=attempt['run_attempt'])
    parent = product['parents'][0]['sha']
    proof = execution_binding(origin, 'refs/heads/' + branch, invocation['sha'], identity, parent)
    require(parse(note['message'].removeprefix(PAIR_MARKER)) == {
        'format': 'pw-step5-candidate/v1', 'binding': proof, 'work': work['sha'], 'product': product['sha'],
    }, 'Prepared Step 5 candidate differs from the published pair')
    path = f'content/authoring/{job}/current/record.json'
    original = record_bytes(evidence['input_record'], repository, origin['expected'], path)
    before = parse(original)
    require(sha256(original).hexdigest() == origin['record_sha256'] and before['puzzle_id'] == job,
            'Different original Step 5 record')
    return proof, before['work_release']


def recovery_predecessor(req, prior, originals):
    recovery_input(req)
    repeated = product_origin(originals['product'], req['job'])[0] is not None
    closed(originals, {'origin', 'origin_main', 'work', 'product'} | ({'pair'} if repeated else set())
           | ({'execution_origin'} & originals.keys()),
           'Unexpected recovery originals')
    options = req['input']
    invocation = originals['origin']
    title, _, body = invocation['message'].rstrip('\n').partition('\n\n')
    envelope = parse(body)
    origin = envelope['request']
    if title == 'PW local final v1':
        closed(envelope, {'execution', 'request'}, 'Unexpected local final invocation')
        execution = envelope['execution']
        closed(execution, {'scope', 'actor', 'timestamp_utc'}, 'Unexpected local execution declaration')
        require(execution['scope'] in ('draft', 'integrate') and execution['actor'] == 'PW-Nutzer'
                and expiry(execution['timestamp_utc']), 'Different local execution declaration')
    else:
        require(title == 'PW remote request v1' and envelope == {'mode': 'execute', 'request': origin},
                'Different original Step 5 decision source')
    require(canonical(envelope) == body and origin['operation'] == 'step5'
            and origin['format'] in ('pw-remote-v1', 'pw-remote-v2')
            and origin['main'] == origin['tools'] == originals['origin_main']['sha']
            and invocation['tree']['sha'] == originals['origin_main']['tree']['sha']
            and matching_fields(origin, {k: req[k] for k in ('repository', 'job', 'issue')}),
            'Different original Step 5 decision source')
    commit_parents(invocation, options['origin_request'], [origin['main']])
    product, work = originals['product'], originals['work']
    base = product['parents'][0]['sha']
    parent = work['parents'][0]['sha']
    generation = owner(product, options['product'], base)
    require(owner(work, req['expected'], parent) == generation and prior['state'] == 'registered'
            and prior['puzzle_id'] == req['job'] and prior['integration']['commit'] == options['product'],
            'Different published predecessor')
    original_request, marker_id = product_origin(product, req['job'])
    advanced = original_request is None and base != origin['main']
    require(not advanced or 'execution_origin' in originals, 'Missing recovery origin proof')
    if 'execution_origin' in originals:
        ext = originals['execution_origin']
        require(advanced and title == 'PW remote request v1', 'Foreign recovery origin proof')
        if ext['format'] == 'pw-recovery-origin/v2':
            closed(ext, {'format', 'candidate'}, 'Incomplete prepared pair origin')
            _, release = prepared_pair(origin, invocation, work, product, ext['candidate'])
            require(release == prior['work_release'], 'Different prepared pair release generation')
        else:
            closed(ext, {'format', 'worker'}, 'Incomplete recovery execution origin')
            require(ext['format'] == 'pw-recovery-origin/v1', 'Different recovery origin form')
            evidence = ext['worker']
            job_row, = [j for j in pages(evidence['jobs'], 'jobs') if j['id'] == evidence['job_id']]
            row = worker_log_row(evidence['log'], job_row['steps'], PUBLISH_STEP, 'published_record_sha256')
            proof = row['execution_binding']
            require(proof['basis'] == base, 'Different original product parent')
            result = dict(execution_binding=proof, request=digest(origin), work=work['sha'], head=product['sha'],
                          request_ref='work-prod-control/remote/' + req['job'] + '/' + digest(envelope),
                          published_record_sha256=req['record_sha256'])
            connector_workflow(origin, result, invocation['sha'], evidence, REPOSITORIES[req['repository']], recovering=True)
    require(marker_id == digest(origin) and (
        original_request == options['origin_request'] and work['message'] == product['message']
        or original_request is None and parent == origin['expected']),
        'Different previous recovery or original publication')
    if repeated:
        verify_pair(req, prior, work, product, originals['pair'], marker_id)
    return marker_id


def ref(row, name):
    require(row['ref'] == 'refs/' + name and row['object']['type'] == 'commit'
            and SHA.fullmatch(row['object']['sha']), 'Different Git reference: ' + name)
    return row['object']['sha']


def record_bytes(row, repository, commit, path, *, directory=None):
    require(SHA.fullmatch(commit), 'Expected a pinned record commit')
    api = f'https://api.github.com/repos/{repository}'
    if directory is None:
        entry = row
        require(row['encoding'] == 'base64', 'Expected original REST record contents')
        raw = b64decode(''.join(row['content'].split()), validate=True)
    else:
        require(isinstance(directory, list), 'Expected original record directory listing')
        matches = [entry for entry in directory if entry['path'] == path]
        require(len(matches) == 1, 'Missing or ambiguous record path at pinned commit')
        entry = matches[0]
        require(row['encoding'] == 'utf-8' and row['sha'] == entry['sha']
                and row['display_url'] == f'https://github.com/{repository}/blob/{commit}/{path}',
                'Different connector record or pinned commit')
        raw = row['content'].encode('utf-8')
    require(entry['type'] == 'file' and entry['path'] == path
            and entry['url'] == f'{api}/contents/{path}?ref={commit}',
            'Expected exact record path at pinned commit')
    require(type(entry['size']) is int and len(raw) == entry['size']
            and sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest() == entry['sha'],
            'Record blob bytes differ')
    return raw

def parse(raw):
    def unique(pairs):
        value = dict(pairs)
        require(len(value) == len(pairs), 'Duplicate JSON key')
        return value

    return json.loads(raw, object_pairs_hook=unique,
                      parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Non-finite JSON number')))


def binding(data):
    repository = data['repository']['full_name']
    repository_id = REPOSITORIES.get(repository)
    require(repository_id and data['repository']['id'] == repository_id
            and data['repository']['default_branch'] == 'main', 'Different repository identity')
    main = ref(data['main_ref'], 'heads/main')
    invocation = data['request_commit']
    prefix, sep, body = invocation['message'].rstrip('\n').partition('\n\n')
    envelope = parse(body)
    req = envelope['request']
    job, expected = req['job'], req['expected']
    request_id = digest(req)
    require(prefix == 'PW remote request v1' and sep and set(envelope) == {'mode', 'request'}
            and envelope['mode'] == 'execute' and canonical(envelope) == body
            and ((req['operation'] == 'step5' and req['format'] in ('pw-remote-v1', 'pw-remote-v2'))
                 or (req['operation'] == 'recover-step5' and req['format'] == RECOVERY))
            and req['main'] == req['tools'] and req['repository'] == repository
            and JOB.fullmatch(job), 'Different Step 5 request or main')
    execution = data.get('execution_binding')
    if execution:
        require(execution['basis'] == main and 'step5_worker' in data, 'Different integration basis')
    else:
        require(main == req['main'], 'Different Step 5 request or main')
    commit_parents(invocation, data['request_sha'], [req['main']])
    require(data['main_commit']['sha'] == req['main'] and invocation['tree']['sha'] == data['main_commit']['tree']['sha'],
            'Different request tree')
    path = f'content/authoring/{job}/current/record.json'
    work = ref(data['work_ref'], 'heads/content/pw/' + job)
    original = record_bytes(data['input_record'], repository, expected, path,
                            directory=data.get('input_record_directory'))
    completed = record_bytes(data['completion_record'], repository, work, path,
                             directory=data.get('completion_record_directory'))
    prior, record = parse(original), parse(completed)
    head = ref(data['product_ref'], 'heads/' + product_branch(job))
    require(owner(data['work_commit'], work, expected) == owner(data['product_commit'], head, main) == request_id
            and sha256(original).hexdigest() == req['record_sha256']
            and prior['puzzle_id'] == record['puzzle_id'] == job
            and record['state'] == 'registered' and record['integration']['commit'] == head
            and prior['work_release'] == record['work_release'], 'Different Completion or Step 5 owner')
    marker_id = request_id
    recovered = req['format'] == RECOVERY
    require(('recovery_predecessor' in data) == recovered, 'Missing or unexpected recovery originals')
    if recovered:
        marker_id = recovery_predecessor(req, prior, data['recovery_predecessor'])
        if embedded_request(data['product_commit']) is not None:
            require(embedded_request(data['product_commit']) == req and 'recovery_pair' in data,
                    'Expected the current recovery pair')
            verify_pair(req, record, data['work_commit'], data['product_commit'], data['recovery_pair'], marker_id)
        require(record == {**prior, 'integration': {**prior['integration'], 'commit': head}}
                and data['work_commit']['message'] == data['product_commit']['message']
                and product_origin(data['product_commit'], job) == (req['input']['origin_request'], marker_id),
                'Recovery modified approved production data')
    require(('recovery_pair' in data) == (recovered and embedded_request(data['product_commit']) is not None),
            'Unexpected recovery pair proof')
    release = data['release']
    tag = 'work-prod-' + job
    anchor = ref(data['work_tag'], 'tags/' + tag)
    asset_repo = asset_repository(record, repository, data, data['work_tag'], release, anchor)
    require(release['target_commitish'] == anchor and release['tag_name'] == tag
            and release['body'] == 'Picross production job ' + job
            and release['prerelease'] is True and release['draft'] is False and release['immutable'] is False,
            'Different work release generation')
    assets = {}
    def collect(value):
        if isinstance(value, list):
            for child in value:
                collect(child)
        elif isinstance(value, dict):
            if {'asset', 'file', 'bytes', 'sha256'} == value.keys() and isinstance(value['asset'], dict):
                asset = value['asset']
                require(asset['repository'] == asset_repo and asset['job'] == job
                        and asset['release_id'] == release['id'], 'Foreign original asset')
                expected = ('original-' + value['sha256'], value['bytes'])
                require(assets.setdefault(asset['asset_id'], expected) == expected, 'Conflicting original asset ID')
            for child in value.values():
                collect(child)
    collect(record)
    rows = release['assets']
    if 'release_asset_pages' in data:
        rows = [asset for page in data['release_asset_pages'] for asset in page]
        require(all(asset in rows for asset in release['assets']), 'Release and paged assets changed')
    require(len(rows) == len(assets) and {row['id']: (row['name'], row['size']) for row in rows} == assets
            and all(row['label'] == 'picross-original:' + tag and row['state'] == 'uploaded' for row in rows),
            'Incomplete or changed work release assets')
    diff = data['product_diff']
    require(diff['base_commit']['sha'] == diff['merge_base_commit']['sha'] == main
            and diff['total_commits'] == 1 and [c['sha'] for c in diff['commits']] == [head],
            'Different product comparison')
    delivery = {p for p, row in record['integration']['result']['files'].items() if row is not None}
    require(f'content/puzzles/{job}.json' in delivery, 'Missing registered puzzle record')
    expected_paths = delivery | {'game/data/registry.json', '.ci/package.json'}
    files = diff['files']
    require(len(files) == len(expected_paths) and {row['filename'] for row in files} == expected_paths
            and all(row['status'] == 'added' if row['filename'] not in
                    {'game/data/registry.json', '.ci/package.json'}
                    else row['status'] in ('modified', 'added') for row in files),
            'Incomplete or foreign product diff')
    row = pr_slot(data['pulls'])
    pr = data.get('pr')
    if row is None:
        require(pr is None, 'Unexpected PR readback')
    else:
        require(pr and row['number'] == pr['number'], 'Missing exact PR readback')
        associated(req, pr, head, marker_id, repository_id=repository_id, basis=main)
    if recovered and req['input']['pr'] is not None:
        require(pr and pr['number'] == req['input']['pr'], 'Different recovered PR')
    result = {'status': 'pr-bound' if pr else 'pr-ready', 'repository': repository, 'main': main,
              'head': head, 'work': work, 'published_record_sha256': sha256(completed).hexdigest(),
              'request': request_id, 'request_ref': f'work-prod-control/remote/{job}/{digest(envelope)}',
              'draft_pr': draft_metadata(req, marker_id), 'pr': pr['number'] if pr else None,
              'draft': pr['draft'] if pr else None}
    if execution:
        result['execution_binding'] = execution
    return req, pr, result


def run_query(job, head, page=1):
    return urlencode({'event': 'pull_request', 'branch': product_branch(job), 'head_sha': head,
                      'per_page': 100, 'page': page})


def pages(values, field):
    rows = [row for page in values for row in page[field]]
    require(values and all(page['total_count'] == len(rows) for page in values)
            and len({row['id'] for row in rows}) == len(rows), 'Incomplete or duplicate ' + field)
    return rows


def run_source(run, repository, repository_id, *, event, branch, head):
    return (run['event'] == event and run['head_sha'] == head and run['head_branch'] == branch
            and all(run[k]['full_name'] == repository and
                    (repository_id is None or run[k]['id'] == repository_id) for k in ('repository', 'head_repository'))
            and all(type(run[k]) is int and run[k] > 0 for k in ('id', 'run_attempt', 'workflow_id')))


def validate_run(req, head, workflow_id, run, *, repository_id=None):
    require(run['workflow_id'] == workflow_id and run['path'] == WORKFLOW_PATH
            and run_source(run, req['repository'], repository_id, event='pull_request',
                           branch=product_branch(req['job']), head=head), 'Foreign CI run or source')


def matching_fields(row, expected):
    return all(row.get(key) == value for key, value in expected.items())


def worker_log_row(log, steps, name, field, *, original=False):
    matches = [step for step in steps if step['name'] == name]
    require(len(matches) == 1 and matches[0]['status'] == 'completed'
            and matches[0]['conclusion'] == 'success', 'Missing successful Step 5 worker step: ' + name)
    step = matches[0]
    start, end = (datetime.fromisoformat(step[key]) for key in ('started_at', 'completed_at'))
    require(isinstance(log, str), 'Expected the original Step 5 worker log text')
    rows = []
    for line in log.splitlines():
        stamp, _, payload = line.partition(' ')
        if payload.startswith('{'):
            when = datetime.fromisoformat(stamp).replace(microsecond=0)
            if start <= when <= end:
                row = parse(payload)
                if isinstance(row, dict) and field in row:
                    rows.append(line if original else row)
    require(len(rows) == 1, 'Missing or ambiguous Step 5 worker log row: ' + field)
    return rows[0]


def connector_workflow(req, result, request_sha, evidence, repository_id, *, collection=None, recovering=False):
    """Use the active workflow checked by the published generation's Step 5 worker."""
    repository, main = req['repository'], req['main']
    request_ref = result['request_ref']
    trigger = evidence['trigger']
    require(run_source(trigger, repository, repository_id, event='push', branch=request_ref, head=request_sha)
            and trigger['path'] == '.github/workflows/work-growth.yml'
            and trigger['status'] == 'completed' and trigger['conclusion'] == 'success',
            'Different Step 5 request trigger')
    run, attempt = evidence['run'], evidence['attempt']
    jobs = pages(evidence['jobs'], 'jobs')
    proof = result.get('execution_binding')
    tool = proof['execution'] if proof else main

    def check_attempt(row, number, rows):
        failures = [job for job in rows if job['conclusion'] not in ('success', 'skipped')]
        # A failed downstream read job cannot undo the confirmed double push.
        read_failure = (len(failures) == 1 and failures[0]['name'] == 'continuation'
                        and failures[0]['status'] == 'completed'
                        and failures[0]['conclusion'] in ('failure', 'cancelled', 'timed_out'))
        require(run_source(row, repository, repository_id, event='workflow_run', branch='main', head=tool)
                and row['path'] == '.github/workflows/pw-remote.yml'
                and row['display_title'] == 'PW remote ' + request_ref
                and matching_fields(row, {'id': run['id'], 'workflow_id': run['workflow_id'], 'run_attempt': number})
                and (row['status'] == 'completed' and (row['conclusion'] == 'success'
                                                      or read_failure and row['conclusion'] in ('failure', 'cancelled', 'timed_out'))
                     or collection == (row['id'], row['run_attempt'])
                     and row['status'] == 'in_progress' and row['conclusion'] is None),
                'Different Step 5 worker run or request')
        require(all(matching_fields(job, {'run_id': run['id'], 'run_attempt': number, 'head_sha': tool})
                    for job in rows), 'Different Step 5 worker jobs')

    number = attempt['run_attempt']
    later = evidence.get('later_attempts', [])
    require(len(later) == run['run_attempt'] - number, 'Missing newer Step 5 attempts')
    if later:
        require(evidence['format'] == 'pw-step5-worker-originals/v2', 'Different worker originals format')
    for newer, item in zip(range(run['run_attempt'], number, -1), later):
        closed(item, {'attempt', 'jobs'}, 'Unexpected later Step 5 attempt originals')
        rows = pages(item['jobs'], 'jobs')
        require(any(row['name'] == 'continuation' for row in rows) and all(row['name'] != 'worker'
                or matching_fields(row, {'status': 'completed', 'conclusion': 'skipped'}) for row in rows),
                'Later Step 5 attempt does not show a downstream-only retry')
        check_attempt(item['attempt'], newer, rows)
    check_attempt(run, run['run_attempt'], pages(later[0]['jobs'], 'jobs') if later else jobs)
    check_attempt(attempt, number, jobs)
    workers = [job for job in jobs if job['name'] == 'worker']
    require(len(workers) == 1 and matching_fields(workers[0], {'id': evidence['job_id'],
            'status': 'completed', 'conclusion': 'success'}), 'Different Step 5 worker log job')
    steps, log = workers[0]['steps'], evidence['log']
    checked = worker_log_row(log, steps, PREFLIGHT_STEP, 'package_ci')
    published = worker_log_row(log, steps, PUBLISH_STEP, 'published_record_sha256')
    binding = {'request': result['request'], 'repository': repository, 'main': main, 'job': req['job'],
               'expected': req['expected'], 'record_sha256': req['record_sha256']}
    if proof:
        inv = dict(repository_id=repository_id, execution=run['head_sha'], trigger=trigger['id'],
                   trigger_attempt=trigger['run_attempt'], worker=run['id'], worker_attempt=number)
        for row in (checked, published):
            bound = execution_binding(req, 'refs/heads/' + request_ref, request_sha, inv, row['main'])
            require(row.get('execution_binding') == bound, 'Different original worker phase binding')
        require(proof == published['execution_binding'], 'Different published execution')
        binding.pop('main')
    require(matching_fields(checked, {**binding, 'tool_commit': tool, 'operation': 'publish',
                                      'worker': run['workflow_id']})
            and type(checked['package_ci']) is int and checked['package_ci'] > 0,
            'Different active Package CI workflow or Step 5 preflight')
    require(matching_fields(published, {**binding, 'tools': tool, 'operation': req['operation'],
                'head': result['head'], 'work': result['work'],
                'published_record_sha256': result['published_record_sha256']})
            and (published['status'] in ('pr-ready', 'pr-bound') or recovering and proof
                 and published['status'] == 'recovery-required' and published['product_parent'] == proof['basis']),
            'Different Step 5 publication result')
    return checked['package_ci']

class CIIncomplete(ValueError):
    """A successful, independently bound attempt still lacks visible evidence."""

    def __init__(self, result, missing):
        super().__init__('Missing bound CI ' + missing)
        self.binding = {key: result[key] for key in ('pr', 'head', 'base', 'test_merge', 'run', 'attempt')}
        self.missing = missing


def gate(req, pr, run=None, jobs=(), *, merge_commit=None, strict=False, basis=None):
    basis = basis or req['main']
    head = pr['head']['sha']
    merge = pr.get('merge_commit_sha')
    result = {'pr': pr['number'], 'url': f'https://github.com/{req["repository"]}/pull/{pr["number"]}',
              'head': head, 'base': basis, 'test_merge': merge, 'checks': {},
              'next': 'Read the bound product PR again after GitHub schedules its Package CI.'}
    if pr.get('mergeable') is False or pr.get('mergeable_state') == 'dirty':
        return {**result, 'status': 'conflict', 'next': 'Resolve the changed product basis.'}
    if run is None:
        return {**result, 'status': 'missing-ci'}
    result.update(run=run['id'], attempt=run['run_attempt'],
                  run_url=f'https://github.com/{req["repository"]}/actions/runs/{run["id"]}')
    if run['status'] in ('action_required', 'waiting', 'requested') or run['conclusion'] == 'action_required':
        return {**result, 'status': 'approval-or-start-pending', 'next': 'Inspect Actions approval and the PR trigger identity.'}
    if run['status'] != 'completed':
        return {**result, 'status': 'pending'}
    if not strict and not SHA.fullmatch(merge or ''):
        return {**result, 'status': 'pending'}
    if strict:
        require(merge is None or isinstance(merge, str) and SHA.fullmatch(merge), 'Invalid test merge')
        if merge_commit is not None:
            require(merge is not None, 'Invalid test merge')
            commit_parents(merge_commit, merge, [basis, head])
    require(all(j['run_id'] == run['id'] and j['head_sha'] == head
                and (not strict or j['run_attempt'] == run['run_attempt'] and j['status'] == 'completed')
                for j in jobs), 'Incomplete or foreign CI jobs')
    if strict and run['conclusion'] != 'success':
        return {**result, 'status': 'checks-incomplete', 'next': 'Inspect the unsuccessful Package CI run.'}
    if strict:
        calculating = pr.get('mergeable', False) is None and 'merge_commit_sha' in pr
        require(merge_commit is not None or calculating, 'Missing current test merge original')
        expected_jobs = {'docs', 'verify (source)', 'ci-required', 'review-attachment'}
        names = [j['name'] for j in jobs]
        require(len(names) == len(set(names)) and set(names) <= expected_jobs,
                'Unexpected or duplicate CI job')
        if set(names) < expected_jobs:
            require(all(j['conclusion'] == ('skipped' if j['name'] == 'review-attachment' else 'success')
                        for j in jobs), 'Unsuccessful bound CI job')
            # Contradictory checkout evidence must stop even if another job is absent.
            docs = next((j for j in jobs if j['name'] == 'docs'), None)
            if docs and not missing_checkout(docs):
                checkout_step(docs, pr['number'], head, basis, merge, strict)
            raise CIIncomplete(result, 'test merge' if merge_commit is None else 'jobs')
    attachment = [j for j in jobs if j['name'] == 'review-attachment']
    require(len(attachment) <= 1 and (not strict or len(attachment) == 1)
            and all(j['conclusion'] == 'skipped' for j in attachment),
            'Unexpected evidence delivery on the product PR')
    rows = [j for j in jobs if j['name'] != 'review-attachment']
    expected = {'docs', 'verify (source)', 'ci-required'}
    result['checks'] = {j['name']: j['conclusion'] for j in rows}
    if run['conclusion'] != 'success' or set(result['checks']) != expected or len(rows) != len(expected) or any(
            value != 'success' for value in result['checks'].values()):
        return {**result, 'status': 'checks-incomplete', 'next': 'Inspect the missing or unsuccessful Package CI jobs.'}
    docs = next(j for j in rows if j['name'] == 'docs')
    if strict and missing_checkout(docs):
        raise CIIncomplete(result, 'test merge' if merge_commit is None else 'steps')
    checkout_step(docs, pr['number'], head, basis, merge, strict)
    if strict and merge_commit is None:
        raise CIIncomplete(result, 'test merge')
    if strict and pr.get('mergeable') is not True:
        raise CIIncomplete(result, 'mergeability')
    return {**result, 'status': 'checks-passed', 'next': 'Review the complete product diff and actual merge authorization.'}


def missing_checkout(docs):
    steps = docs.get('steps')
    if steps is None or steps == []:
        return True
    # Only the successful, known setup prefix is evidence of a partial list.
    # An unexpected checkout, failure, or unrelated non-empty list stays a hard stop.
    names = [s['name'] for s in steps]
    return (names in (['Set up job'], ['Set up job', 'Start soft CI clock'])
            and all(s['status'] == 'completed' and s['conclusion'] == 'success' for s in steps))


def checkout_step(docs, number, head, base, merge, strict):
    prefix = f'PR {number} / {head} / {base} / '
    if strict and merge is None:
        # Check the visible checkout for contradictions while GitHub computes the
        # independent SHA. This path can only wait, never confirm the checkout.
        candidates = [s['name'] for s in docs['steps'] if s['name'].startswith(prefix)]
        require(len(candidates) == 1 and SHA.fullmatch(candidates[0][len(prefix):]),
                'Package CI did not check this PR, head, basis and test merge')
        step = candidates[0]
    else:
        step = prefix + str(merge)
    require((not strict or all(not s['name'].startswith('PR ') or s['name'] == step for s in docs['steps']))
            and sum(s['name'] == step for s in docs['steps']) == 1
            and any(s['name'] == step and s['conclusion'] == 'success'
                    and (not strict or s['status'] == 'completed') for s in docs['steps']),
            'Package CI did not check this PR, head, basis and test merge')


class CIChanged(ValueError):
    """Two reads of the same bound run crossed a state/attempt transition."""


def ci_status(req, pr, evidence, repository_id, *, workflow_id=None, basis=None):
    head = pr['head']['sha']
    if workflow_id is None:
        workflow = evidence['workflow']
        require(workflow['state'] == 'active' and workflow['path'] == WORKFLOW_PATH
                and type(workflow['id']) is int and workflow['id'] > 0, 'Different Package CI workflow')
        workflow_id = workflow['id']
        runs = pages(evidence['runs'], 'workflow_runs')
    else:
        runs = [run for run in pages(evidence['repository_runs'], 'workflow_runs')
                if run['workflow_id'] == workflow_id or run['path'] == WORKFLOW_PATH]
    for run in runs:
        validate_run(req, head, workflow_id, run, repository_id=repository_id)
        require(type(run['run_number']) is int and run['run_number'] > 0, 'Invalid run number')
    require(len({r['run_number'] for r in runs}) == len(runs), 'Ambiguous current PR run')
    if not runs:
        return gate(req, pr, basis=basis)
    selected = max(runs, key=lambda run: run['run_number'])
    current, attempt = evidence['run'], evidence['attempt']
    keys = ('id', 'run_number', 'run_attempt', 'status', 'conclusion')
    for row in (current, attempt):
        validate_run(req, head, workflow_id, row, repository_id=repository_id)
        require(any(row['id'] == r['id'] and row['run_number'] == r['run_number'] for r in runs),
                'Foreign CI run')
        require(all(p['number'] == pr['number'] for p in row['pull_requests']), 'Foreign PR in CI run')
    require(attempt['id'] == current['id'] == selected['id'] and
            attempt['run_attempt'] == selected['run_attempt'] and current['run_attempt'] >= selected['run_attempt'],
            'Changed CI run or attempt: foreign specific run or attempt')
    if any(row[k] != selected[k] for row in (current, attempt) for k in keys):
        raise CIChanged('Changed CI run or attempt; refresh the original reads')
    if attempt['status'] != 'completed' or attempt['conclusion'] == 'action_required':
        return gate(req, pr, attempt, basis=basis)
    return gate(req, pr, attempt, pages(evidence['jobs'], 'jobs'), merge_commit=evidence.get('test_merge'), strict=True, basis=basis)


def evaluate(data, *, collection=None):
    req, pr, result = binding(data)
    repository_id = REPOSITORIES[req['repository']]
    workflow_id = None
    if 'step5_worker' in data:
        workflow_id = connector_workflow(req, result, data['request_sha'], data['step5_worker'], repository_id,
                                         collection=collection)
        result['package_ci_workflow_id'] = workflow_id
    else:
        require('input_record_directory' not in data and 'completion_record_directory' not in data,
                'Read the bound Step 5 worker for connector originals')
    if 'active_workflow' in data:
        require(matching_fields(data['active_workflow'], {'path': WORKFLOW_PATH, 'state': 'active',
                                                         'id': workflow_id}), 'Package CI workflow changed')
    if 'ci' in data:
        require(pr is not None, 'Read the bound PR before its CI')
        result['ci'] = ci_status(req, pr, data['ci'], repository_id, workflow_id=workflow_id, basis=result['main'])
    return result


FORMAT = 'pw-remote-continuation-v1'
RECOVERED_FORMAT = 'pw-remote-continuation-v2'
PAIR_FORMAT = 'pw-remote-continuation-v3'


def continuation_format(data):
    predecessor = data.get('recovery_predecessor', {}).get('execution_origin', {})
    if 'later_attempts' in data.get('step5_worker', {}) or predecessor.get('format') == 'pw-recovery-origin/v2':
        return 'pw-remote-continuation-v6'
    if 'execution_binding' in data:
        return 'pw-remote-continuation-v5'
    if 'asset_repository' in data:
        return 'pw-remote-continuation-v4'
    if 'recovery_pair' in data or 'pair' in data.get('recovery_predecessor', {}):
        return PAIR_FORMAT
    return RECOVERED_FORMAT if 'recovery_predecessor' in data else FORMAT


PURPOSE = 'step5-pr-ci'
READER_FILE = 'production_remote_reader.py'
ORIGINALS_FILE = 'originals.json'
MEMBER_LIMITS = {'manifest.json': 16_384, READER_FILE: 131_072, ORIGINALS_FILE: 16 * 1024**2}
BASE_KEYS = {'repository', 'main_ref', 'main_commit', 'request_sha', 'request_commit', 'work_ref',
             'work_commit', 'input_record', 'completion_record', 'step5_worker', 'product_ref',
             'product_commit', 'product_diff', 'work_tag', 'release', 'release_asset_pages',
             'pulls', 'active_workflow', 'workflow_file'}


def artifact_name(context):
    return f'pw-continue-{context["job"]}-{context["request_sha"]}-{context["run"]}-{context["attempt"]}'


def blob_id(raw):
    return sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()


def closed(row, keys, message):
    require(isinstance(row, dict) and set(row) == keys, message)


def archive_contents(archive, artifact):
    limit = sum(MEMBER_LIMITS.values())
    require(0 < archive.stat().st_size == artifact['size_in_bytes'] <= limit + 65536,
            'Actions ZIP length differs or exceeds the continuation limit')
    with archive.open('rb') as stream:
        require('sha256:' + file_digest(stream, 'sha256').hexdigest() == artifact['digest'],
                'Actions ZIP digest differs')
        stream.seek(0)
        with ZipFile(stream) as bundle:
            entries = bundle.infolist()
            require(len(entries) == len(MEMBER_LIMITS)
                    and {row.orig_filename for row in entries} == MEMBER_LIMITS.keys()
                    and all(row.orig_filename == row.filename and not row.is_dir() and not row.flag_bits & 1
                            and stat.S_IFMT(row.external_attr >> 16) in (0, stat.S_IFREG)
                            and not row.external_attr & 0x410
                            and 0 < row.file_size <= MEMBER_LIMITS[row.filename] for row in entries),
                    'Unsafe, oversized, missing or extra continuation ZIP member')
            return {name: bundle.read(name) for name in MEMBER_LIMITS}


def expiry(value):
    result = datetime.fromisoformat(value)
    require(result.tzinfo is not None, 'Expected an explicit UTC offset')
    return result


def delivery_metadata(context, artifact, collection, now):
    run = artifact['workflow_run']
    require(type(artifact['id']) is int and artifact['id'] > 0
            and artifact['name'] == artifact_name(context) and artifact['expired'] is False
            and run['id'] == context['run'] and run['head_sha'] == context['tools']
            and run['head_branch'] == 'main'
            and run['repository_id'] == run['head_repository_id'] == context['repository_id'],
            'Different or expired Actions artifact')
    require(matching_fields(collection, {'id': context['run'], 'run_attempt': context['attempt'],
                                         'head_sha': context['tools'], 'head_branch': 'main',
                                         'path': '.github/workflows/pw-remote.yml',
                                         'status': 'completed', 'conclusion': 'success'})
            and collection['repository_id'] == context['repository_id'],
            'Read back the successful current collection run and attempt')
    created, expires = (expiry(artifact[k]) for k in ('created_at', 'expires_at'))
    require(created <= now < expires <= created + timedelta(days=1, minutes=5),
            'Expired or unexpected continuation retention')
    return expires


def evaluate_originals(data, context):
    optional = {'pr', 'ci', 'recovery_predecessor', 'recovery_pair', 'asset_repository', 'execution_binding'} & data.keys()
    closed(data, BASE_KEYS | optional, 'Unexpected continuation originals')
    evidence = data['step5_worker']
    extra = {'format', 'later_attempts'} if 'later_attempts' in evidence else set()
    closed(evidence, {'trigger', 'run', 'attempt', 'jobs', 'job_id', 'log'} | extra,
           'Unexpected Step 5 worker originals')
    require(len(evidence['log'].splitlines()) == 2, 'Expected only the two original worker evidence lines')
    req, pr, _ = binding(data)
    require(req['format'] in ('pw-remote-v2', RECOVERY) and req['job'] == context['job']
            and ('execution_binding' in data or req['main'] == context['tools']) and data['request_sha'] == context['request_sha']
            and REPOSITORIES[req['repository']] == context['repository_id']
            and ('ci' in data) == (context['kind'] == 'ci'), 'Different continuation scope')
    record_bytes(data['workflow_file'], req['repository'], context['tools'], WORKFLOW_PATH)
    if 'ci' in data:
        ci = data['ci']
        fields = {'repository_runs'}
        if ci['repository_runs'][0]['total_count']:
            fields |= {'run', 'attempt'}
            if ci['attempt']['status'] == 'completed' and ci['attempt']['conclusion'] != 'action_required':
                fields.add('jobs')
                if SHA.fullmatch(pr.get('merge_commit_sha') or ''):
                    fields.add('test_merge')
        closed(ci, fields, 'Unexpected Package CI originals')
    return evaluate(data, collection=(context['run'], context['attempt']))


def fresh_values(data, result):
    """Fixed scalar projections of volatile GitHub reads. No record or log transfer."""
    evidence = data['step5_worker']
    release = data['release']
    pr = data.get('pr')

    def attempt(row):
        return ':'.join(atom(row[k]) for k in ('id', 'run_attempt', 'status', 'conclusion'))

    def atom(value):
        return json.dumps(value) if value is None or isinstance(value, bool) else str(value)

    asset_rows = [asset for page in data['release_asset_pages'] for asset in page]
    assets = [':'.join(str(row[k]) for k in ('id', 'name', 'size', 'label', 'state')) for row in asset_rows]
    state = {'main': result['main'], 'work': result['work'], 'head': result['head'],
             'repository': str(data['repository']['id']), 'request-commit': data['request_sha'],
             'trigger': attempt(evidence['trigger']), 'worker': attempt(evidence['run'])
             if evidence['run']['status'] == 'completed' else
             f'{evidence["run"]["id"]}:{evidence["run"]["run_attempt"]}:completed:success',
             'tag': ref(data['work_tag'], 'tags/' + release['tag_name']),
             'release': ':'.join(str(x) for x in (release['id'], release['target_commitish'],
                                                 atom(release['draft']), atom(release['prerelease']),
                                                 atom(release['immutable']), release['tag_name'], release['body'])),
             'assets': ','.join(sorted(assets)) or 'empty',
             'workflow-file': data['workflow_file']['sha'],
             'slot': 'empty' if pr is None else str(pr['number'])}
    if 'execution_binding' in data:
        state['compatibility'] = fresh_execution(data['execution_binding'], result['main'])
    if 'asset_repository' in data:
        state['asset-repository'] = canonical(data['asset_repository'])
    if pr:
        state['pr'] = ':'.join(atom(x) for x in (pr['number'], pr['state'], atom(pr['draft']),
            atom(pr['mergeable']), pr.get('mergeable_state'), pr.get('merge_commit_sha'),
            pr['base']['sha'], pr['head']['sha'], next(line.split()[-2] for line in pr['body'].splitlines()
                                                      if line.startswith('<!-- picross-production '))))
    if 'ci' in data:
        ci = data['ci']
        state['ci'] = (str(ci['run']['workflow_id']) + ':' + attempt(ci['run'])) if 'run' in ci else 'missing'
    return state


def verify_continuation(archive, artifact, collection, *, tools, reader_blob, now=None, staging=False):
    now = now or datetime.now(timezone.utc)
    raw = archive_contents(archive, artifact)
    manifest = parse(raw['manifest.json'])
    closed(manifest, {'format', 'purpose', 'context', 'expires', 'files'}, 'Invalid continuation manifest')
    context = manifest['context']
    closed(context, {'repository_id', 'tools', 'job', 'request_sha', 'kind', 'run', 'attempt'},
           'Unexpected continuation context')
    require(manifest['format'] in (FORMAT, RECOVERED_FORMAT, PAIR_FORMAT, 'pw-remote-continuation-v4', 'pw-remote-continuation-v5',
                                  'pw-remote-continuation-v6') and manifest['purpose'] == PURPOSE
            and context['tools'] == tools and SHA.fullmatch(tools)
            and SHA.fullmatch(context['request_sha']) and JOB.fullmatch(context['job'])
            and context['kind'] in ('publication', 'ci')
            and all(type(context[k]) is int and context[k] > 0 for k in ('repository_id', 'run', 'attempt'))
            and blob_id(raw[READER_FILE]) == reader_blob,
            'Different continuation purpose, scope or trusted Reader Git blob')
    # The collector can verify the upload before its own run completes. Only the
    # actor can supply the successful independent run read for a continuation.
    metadata = collection
    if staging:
        metadata = {**collection, 'status': 'completed', 'conclusion': 'success'}
    expires = delivery_metadata(context, artifact, metadata, now)
    require(now < expiry(manifest['expires']) <= expires, 'Expired or different continuation manifest')
    expected_files = {name: {'bytes': len(raw[name]), 'sha256': sha256(raw[name]).hexdigest()}
                      for name in (ORIGINALS_FILE, READER_FILE)}
    require(manifest['files'] == expected_files, 'Different continuation member bytes')
    data = parse(raw[ORIGINALS_FILE])
    require(manifest['format'] == continuation_format(data),
            'Different recovery originals version')
    result = evaluate_originals(data, context)
    return {'context': context, 'artifact': artifact['id'], 'digest': artifact['digest'],
            'result': result, 'expected_fresh': fresh_values(data, result)}


def arguments(parser):
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--tools', required=True)
    parser.add_argument('--reader-blob', required=True)
    parser.add_argument('--artifact', nargs=12, required=True,
                        metavar=('ID', 'NAME', 'BYTES', 'SHA256', 'CREATED', 'EXPIRES',
                                 'RUN', 'HEAD', 'REPO', 'HEAD_REPO', 'BRANCH', 'EXPIRED'))
    parser.add_argument('--collection', nargs=8, required=True,
                        metavar=('RUN', 'ATTEMPT', 'HEAD', 'BRANCH', 'PATH', 'REPO', 'STATUS', 'CONCLUSION'))
    parser.add_argument('--fresh', nargs=2, action='append', default=[], metavar=('SOURCE', 'VALUE'))
    parser.add_argument('--expect-draft', action='store_true')


def confirm_fresh(result, values):
    fresh = dict(values)
    expected = result['expected_fresh']
    for key in sorted(set(expected) | set(fresh)):
        require(key in expected and fresh.get(key) == expected[key], 'Fresh Connector observation differs: ' + key)
    require(len(fresh) == len(values), 'Duplicate fresh observation')


def connector_metadata(args):
    ident, name, size, checksum, created, expires, run, head, repo, origin, branch, expired = args.artifact
    artifact = dict(id=int(ident), name=name, size_in_bytes=int(size), digest=checksum, created_at=created,
                    expires_at=expires, expired={'true': True, 'false': False}[expired],
                    workflow_run=dict(id=int(run), head_sha=head, head_branch=branch,
                                      repository_id=int(repo), head_repository_id=int(origin)))
    run, attempt, head, branch, path, repo, status, conclusion = args.collection
    collection = dict(id=int(run), run_attempt=int(attempt), head_sha=head, head_branch=branch,
                      path=path, repository_id=int(repo), status=status, conclusion=conclusion)
    return artifact, collection


def continuation(argv):
    parser = argparse.ArgumentParser(description='Verify an Actions continuation ZIP. Use fresh Connector reads.')
    arguments(parser)
    args = parser.parse_args(argv)
    try:
        artifact, collection = connector_metadata(args)
        result = verify_continuation(args.archive, artifact, collection, tools=args.tools, reader_blob=args.reader_blob)
        fresh = dict(args.fresh)
        if not fresh:
            # The first call identifies the required observations. It grants no
            # continuation and omits the draft mutation and CI gate output.
            print(json.dumps({'status': 'read-live', 'context': result['context'],
                              'sources': sorted(result['expected_fresh']),
                              'request': result['result']['request'], 'pr': result['result']['pr'],
                              'release': result['expected_fresh']['release'].split(':', 1)[0],
                              'trigger_run': result['expected_fresh']['trigger'].split(':', 1)[0],
                              'worker_run': result['expected_fresh']['worker'].split(':', 1)[0],
                              'package_ci_workflow_id': result['result']['package_ci_workflow_id']}, sort_keys=True))
            return
        confirm_fresh(result, args.fresh)
        del result['expected_fresh']
        require(not args.expect_draft or result['result']['draft'] is True, 'Expected associated draft PR')
        print(json.dumps(result, sort_keys=True))
    except (BadZipFile, KeyError, ValueError, TypeError, OSError) as exc:
        parser.exit(1, f'Continuation blocked: {exc}\n')


def main():
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == 'continuation':
        return continuation(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=argparse.FileType('rb'), help='JSON object of the original connector or REST responses')
    parser.add_argument('--expect-draft', action='store_true', help='Require draft on readback of a newly opened PR')
    args = parser.parse_args()
    try:
        result = evaluate(parse(args.input.read()))
        require(not args.expect_draft or result['draft'] is True, 'Expected the associated draft PR')
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    except (KeyError, ValueError, TypeError) as exc:
        parser.exit(1, f'PR/CI binding blocked: {exc}\n')


if __name__ == '__main__':
    main()
