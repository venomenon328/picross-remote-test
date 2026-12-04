"""Run one closed PW request using trusted main tools. The request is data, never a command."""
import argparse
from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import monotonic

from . import work_refs, production_remote_delivery as delivery
from . import production_git_workspace as ws, production_remote_pr as prs, publish_git as git, work_publish as pw
from .production_workspace.sources import check_commit
from .puzzle_production import catalog_io as io, current_authoring as current, github_rest, writer_wait
from .puzzle_production.authoring_package import require, sha
from .puzzle_production.contract import digest, exact_keys, integer

WORKFLOW = 'pw-remote.yml'
LIMIT = 60000
TOOLS = Path(__file__).resolve().parents[1]


def validate_approved(change, path):
    approved = change['approved']
    require(isinstance(approved, list) and 1 <= len(approved) <= 8,
            path + ': expected 1..8 approved parameter alternatives')
    for index, value in enumerate(approved):
        try:
            current.findings.validate_parameters({'proposed': [], 'approved': [value]})
        except (ValueError, KeyError, TypeError) as exc:
            detail = str(exc) if isinstance(exc, ValueError) else 'Invalid parameter field type'
            raise ValueError(f'{path}[{index}]: {detail}') from None


def validate_editorial(data):
    if 'choice' in data:
        change = exact_keys(data['choice'], {'candidate', 'motif_sha256', 'approved', 'declaration'})
        sha(change['motif_sha256'])
        decision = change['declaration']
        optional = {'crop_protection'} & decision.keys() if isinstance(decision, dict) else set()
        exact_keys(decision, {'actor', 'statement', 'timestamp_utc'} | optional)
        current.human(decision)
        if optional:
            protection = decision['crop_protection']
            require(isinstance(protection, dict) and 0 < len(protection) <= 20,
                    'input.choice.declaration.crop_protection: expected 1..20 mask bindings')
            for source, mask in protection.items():
                sha(source)
                sha(mask)
        validate_approved(change, 'input.choice.approved')
    else:
        change = exact_keys(data['assessment'], {'candidate', 'definition_sha256', 'preview_sha256', 'review',
                                                'observations', 'ready'})
        for key in ('definition_sha256', 'preview_sha256'):
            sha(change[key])
        current.findings.check_summaries(change['review'], current.CRITERIA['raster'])
        require(type(change['ready']) is bool and isinstance(change['observations'], list), 'Invalid raster inspection')
    current.identifier(change['candidate'])


def request(value):
    common = {'format', 'repository', 'job', 'operation', 'expected', 'record_sha256', 'tools', 'main', 'input'}
    require(isinstance(value, dict), 'Expected PW remote request')
    op = value.get('operation')
    if op == 'recover-step5':
        from .production_remote_reader import recovery_input
        require(value.get('repository') == pw.REPO and len(current.encoded(value)) <= LIMIT,
                'Different repository or oversized recovery request')
        return recovery_input(value)
    require(op in ('step3', 'step4', 'step5', 'status', 'retire', 'continue', *delivery.READS), 'Unknown PW operation')
    v2 = value.get('format') == delivery.WIRE_V2
    extra = {'product', 'pr'} if op in ('inspect-product', 'status', 'retire') else {'issue'} if op == 'step5' else set()
    if v2 and op in ('step3', 'step4') and 'delivery' in value:
        extra.add('delivery')
    exact_keys(value, common | extra)
    require((value['format'] == 'pw-remote-v1' and op != 'continue'
             or v2 and op in ('inspect', 'step3', 'step4', 'step5', 'continue'))
            and value['repository'] == pw.REPO, 'Different format or repository')
    require(len(current.encoded(value)) <= LIMIT, 'Oversized remote request')
    current.path(value['job'])
    for field in ('expected', 'tools', 'main'):
        check_commit(value[field])
    require(value['tools'] == value['main'], 'Worker tools must be the bound main revision')
    sha(value['record_sha256'])
    data = value['input']
    if 'product' in extra:
        check_commit(value['product'])
        integer(value['pr'], 1, 2**53-1, 'product PR')
    if op in delivery.READS:
        delivery.selectors(value)
    elif op == 'step3' and isinstance(data, dict) and set(data) in ({'choice'}, {'assessment'}):
        validate_editorial(data)
    elif op == 'step3' and isinstance(data, dict) and len(data) == 1:
        from .production_remote_raster import validate
        validate(data)
        require(v2 or 'protection' not in data.get('fixed', {}), 'Combined protection requires pw-remote-v2')
    elif op == 'step3':
        exact_keys(data, {'motif_sha256', 'design', 'profile', 'label'})
        sha(data['motif_sha256'])
        require(data['profile'] in ('line', 'paired'), 'Unknown proof profile')
        current.text(data['label'], 'raster label', 512)
        from .puzzle_production.image_design import validate_design
        try:
            design = validate_design(data['design'])
        except ValueError as exc:
            raise ValueError(f'input.design: {exc}') from exc
        require(len(design['variants']) == 1, 'One explicitly selected candidate per attempt')
        if 'delivery' in value:
            current.identifier(design['variants'][0]['id'])
    elif op == 'step4':
        require(isinstance(data, dict) and set(data) in ({'prepare'}, {'assessment'}), 'Expected background preparation or assessment')
        if 'prepare' in data:
            ids = data['prepare']
            require(isinstance(ids, list) and 0 < len(ids) <= 100, 'Expected offered background IDs')
            for candidate in ids:
                current.identifier(candidate)
            require(len(set(ids)) == len(ids), 'Duplicate background candidate')
        else:
            change = exact_keys(data['assessment'], {'candidate', 'original_sha256', 'sha256', 'profile', 'review', 'observations'})
            current.identifier(change['candidate'])
            sha(change['original_sha256'])
            sha(change['sha256'])
            current.findings.check_summaries(change['review'], current.CRITERIA['background'])
            require(isinstance(change['observations'], list), 'Invalid background observations')
    elif op == 'continue':
        exact_keys(data, {'kind', 'trigger', 'worker'})
        require(data['kind'] in ('publication', 'ci') and
                (data['trigger'] is None) == (data['worker'] is None), 'Invalid continuation source')
        if data['worker'] is not None:
            for key in ('trigger', 'worker'):
                integer(data[key], 1, 2**53-1, key + ' run')
    elif op == 'step5':
        if not v2 or value['issue'] is not None:
            integer(value['issue'], 1, 2**53-1, 'product issue')
        require(isinstance(data, dict), 'Expected finalization input')
        optional = {'finding_decisions'} & data.keys()
        exact_keys(data, {'background', 'decisions'} | optional)
        declarations = data.get('finding_decisions', [])
        require(isinstance(declarations, list) and len(declarations) <= 128, 'Invalid finding declarations')
        seen = set()
        for row in declarations:
            exact_keys(row, {'target', 'id', 'expected', 'action', 'treatment', 'actor', 'timestamp_utc', 'statement'})
            sha(row['expected'])
            require(isinstance(row['target'], str) and isinstance(row['id'], str) and
                    (row['target'], row['id']) not in seen and row['action'] == 'accept', 'Invalid finding acceptance')
            seen.add((row['target'], row['id']))
            current.human(row)
        if data['background'] not in (None, 'none', 'standard'):
            current.identifier(data['background'])
        require(isinstance(data['decisions'], list) and len(data['decisions']) <= 3, 'Invalid final decisions')
        scopes = set()
        for d in data['decisions']:
            exact_keys(d, {'scope', 'actor', 'timestamp_utc', 'statement'} | ({'binding'} & d.keys()))
            require(d['scope'] in ('background', 'final', 'integration') and d['scope'] not in scopes,
                    'Unexpected final decision scope')
            scopes.add(d['scope'])
            if 'binding' in d:
                sha(d['binding'])
            current.human(d)
    else:
        exact_keys(data, set())
    if 'delivery' in value:
        delivery.result_selection(value)
    return value


def workflow(name):
    row = pw.api('actions/workflows/' + name)
    require(row['path'] == '.github/workflows/' + name and row['state'] == 'active'
            and type(row['id']) is int and row['id'] > 0, 'Required workflow unavailable: ' + name)
    return row['id']


def owner(commit, *, parent=None):
    row = pw.api('git/commits/' + commit)
    require(row['sha'] == commit and len(row['parents']) == 1 and
            (parent is None or row['parents'][0]['sha'] == parent), 'Different work or product generation')
    match = re.fullmatch(r'.+\n\nPW-Remote: ([a-f0-9]{64})\n?', row['message'])
    require(match, 'Commit is not bound to this remote operation')
    return match[1]


def verified_parent(req, product, execution):
    if execution is None:
        return req['main']
    _, parents = execution.history.commit(product)
    require(len(parents) == 1, 'Expected one product integration parent')
    parent, = parents
    if req['operation'] in ('status', 'inspect-product'):
        execution.history.check_product_parent(req, parent, execution.basis)
    else:
        execution.history.introduced(req['main'], parent)
        execution.history.introduced(parent, execution.basis)
    return parent


def preflight(root, req, auth, *, publication_snapshot=None, execution=None):
    basis = execution.check() if execution else req['main']
    tool = execution.invocation['execution'] if execution else req['tools']
    op, job, expected = req['operation'], req['job'], req['expected']
    if op == 'recover-step5':
        from .production_recovery import inspect
        result = inspect(root, req, auth)
        result['tool_commit'] = tool
        return result
    if op in delivery.READS:
        from .production_remote_inspect import bound
        bound(root, req, execution=execution)
        return {'request': digest(req), 'work_head': expected, 'main': basis, 'operation': op}
    require(git.remote_head(root, 'refs/heads/main') == basis, 'Stale main or tool binding')
    operation = 'retire' if op == 'retire' else 'resume' if op == 'status' else 'publish'
    observed = pw.observe(root, operation, job, expected, pw.REPO, auth, result_delivery='delivery' in req,
                          publication_snapshot=publication_snapshot)
    require(observed['main'] == basis, 'Stale main')
    original = pw.remote_record(expected, job)
    require(sha256(original).hexdigest() == req['record_sha256'], 'Pinned record hash differs')
    record = pw.bound_record(original, job)
    require(not work_refs.FIXTURE or work_refs.fixture_job(job) and record['test_only'] is True,
            'Expected the bound test-only fixture')
    work = observed['work_head']
    request_id = digest(req)
    product = git.remote_head(root, 'refs/heads/' + prs.product_branch(job))
    lock = git.remote_head(root, 'refs/heads/' + pw.job_branch(job))
    ci = workflow(prs.WORKFLOW) if op not in ('step3', 'step4') else None
    worker = workflow(WORKFLOW)
    if op in ('step3', 'step4', 'step5') and work != expected:
        require(work and owner(work, parent=expected) == request_id, 'Work changed outside this request')
        record = pw.bound_record(pw.remote_record(work, job), job)
    if op == 'step3' and 'design' in req['input']:
        data = req['input']
        motif = next((a for a in record['assets'] if a['id'] == record['selected']['motif']), None)
        require(motif and motif['file']['sha256'] == data['motif_sha256'], 'Selected motif bytes changed')
    if op == 'step3' and work == expected and not {'assessment', 'choice', 'design'}.intersection(req['input']):
        from .production_remote_raster import check_published
        check_published(next(iter(req['input'].values())), record)
    if op == 'step5':
        if record['format'] in current.findings.FORMATS:
            qualification = record.get('qualification')
            require(qualification is not None and all(current.qualification.documented(row)
                    for row in qualification['facts'].values()),
                    'Bound candidate qualification missing. Complete the affected production phase first.')
        if req['issue'] is not None:
            issue = pw.api('issues/' + str(req['issue']))
            require(issue['number'] == req['issue'] and 'pull_request' not in issue, 'Expected production issue')
        existing = prs.lookup(job)
        if work == expected:
            require(product is None and existing is None, 'Occupied product branch or PR')
        else:
            require(record['state'] == 'registered' and product == record['integration']['commit']
                    and owner(product, parent=verified_parent(req, product, execution)) == request_id, 'Different completed product')
            if existing:
                prs.associated(req, existing, product, request_id, basis=basis)
    if op in ('status', 'retire'):
        require(record['state'] == 'registered' and record['integration']['commit'] == req['product']
                and (product == req['product'] or op == 'retire' and product is None),
                'Work record and expected product generation differ')
        owner(req['product'], parent=verified_parent(req, req['product'], execution) if op == 'status' else None)
        pr_owner = prs.pr_owner(req)
        prs.associated(req, pw.api('pulls/' + str(req['pr'])), req['product'], pr_owner, merged=op == 'retire', basis=basis)
    return {**observed, 'auth_source': os.environ.get('PW_REMOTE_AUTH_KIND') or auth,
            'request': request_id, 'record_sha256': req['record_sha256'], 'tool_commit': tool,
            'product': product, 'worker': worker, 'package_ci': ci, 'job_lease': 'occupied' if lock else 'free',
            'transport': {'invocation': 'expected-new request ref; verify upstream push and Main worker',
                          'originals': 'bound Git and release assets; hashes checked at resume',
                          'refs': 'Git expected-ref push and readback', 'product_pr': 'GitHub REST; write unverified',
                          'ci': 'PR Package CI; actual attempt required', 'retirement': 'generation-bound release and Git refs'}}


@contextmanager
def measured(timings, key):
    start = monotonic()
    prior_wait = timings['wait'] or 0
    try:
        yield
    finally:
        waited = (timings['wait'] or 0) - prior_wait
        timings[key] = round((timings[key] or 0) + max(0, monotonic() - start - waited), 3)


def retire(root, req, auth, token):
    # A fresh process needs the pinned Git objects, even after the work ref was removed.
    base, db = ws.store_for(root, pw.REPO)
    git.git(db, 'fetch', '--no-tags', '--', git.REMOTE, req['expected'], req['main'])
    pr = pw.api('pulls/' + str(req['pr']))
    prs.associated(req, pr, req['product'], prs.pr_owner(req), merged=True)
    ws.git(db, 'merge-base', '--is-ancestor', pr['merge_commit_sha'], req['main'])
    require(git.remote_head(db, 'refs/heads/main') == req['main'], 'Refresh confirmed main before retirement')
    with ws.job_writer(db, req['job']):
        require(git.remote_head(db, 'refs/heads/content/pw/' + req['job']) in (req['expected'], None),
                'Work changed before retirement')
        data = ws.open_tree(base, db, 'job-' + req['job'], req['expected'], req['job'], 'job')
    return pw.finish(data, req['job'], req['expected'], auth=auth, token=token)


def run(root, req, auth, token, *, diagnose=False, recover_delivery=False, check_invocation=lambda: None, checkpoint=None, execution=None):
    request(req)
    require(req['operation'] != 'continue', 'Send the continuation to the Actions reader')
    require(not recover_delivery or 'delivery' in req, 'Recovery requires the original v2 request with delivery')
    tool = execution.invocation['execution'] if execution else req['tools']
    require(ws.git(TOOLS, 'rev-parse', 'HEAD') == tool and not ws.changes(TOOLS),
            'Execute from the clean, explicitly pinned trusted tool checkout')
    def check_tools():
        check_invocation()
        require(ws.git(TOOLS, 'rev-parse', 'HEAD') == tool and not ws.changes(TOOLS),
                'Tool checkout changed during acquisition')
    return _execute(root, req, auth, token, diagnose=diagnose, recover_delivery=recover_delivery,
                    check_invocation=check_tools, checkpoint=checkpoint, shared_workspace=False, execution=execution)


def local_step5(root, req, auth, token, check_invocation):
    request(req)
    require(req['format'] == delivery.WIRE_V2 and req['operation'] == 'step5',
            'Only bound Step 5 requests may use the installed writer')
    check_invocation()
    from . import production_final_prepare as preparation
    with preparation.writer(root, req):
        return _execute(root, req, auth, token, diagnose=False, recover_delivery=False,
                        check_invocation=check_invocation, checkpoint=None, shared_workspace=True)


def validate_private_intent(intent, req, execution):
    exact_keys(intent, {'format', 'id', 'main', 'product', 'execution', 'expected', 'draft_sha256', 'release_sha256'})
    require(execution and intent['format'] == 'pw-remote-intent/v1' and intent['expected'] == req['expected']
            and intent['id'] == digest(req) and intent['execution'] == execution.proof(intent['main']),
            'Resume the original owner of the private intent')
    sha(intent['draft_sha256'])
    sha(intent['release_sha256'])
    execution.history.introduced(intent['main'], execution.check())


def _execute(root, req, auth, token, *, diagnose, recover_delivery, check_invocation, checkpoint, shared_workspace, execution=None):
    times = dict.fromkeys(('queue', 'bootstrap', 'fetch_originals', 'computation', 'publication', 'ci', 'wait'))
    def check_source():
        check_invocation()
        if execution is None:
            require(git.remote_head(root, 'refs/heads/main') == req['main'], 'Main changed during acquisition')

    with ExitStack() as locks, pw.publisher_auth(auth, token), current.qualification.operation(), writer_wait.observe(check=check_source, timings=times):
        with measured(times, 'fetch_originals'):
            snapshot = {} if execution or checkpoint else None
            report = preflight(root, req, auth, publication_snapshot=snapshot, execution=execution)
            if execution:
                report['execution_binding'] = execution.record('preflight')
        if diagnose:
            return {**report, 'seconds': times}
        require(req['operation'] not in delivery.READS, 'Submit a bound Actions request for binary delivery')
        job, expected, op = req['job'], req['expected'], req['operation']
        req_id = report['request']
        result = {'request': req_id, 'repository': pw.REPO, 'job': job, 'operation': op, 'expected': expected,
                  'main': report['main'], 'tools': report.get('tool_commit', req['tools']),
                  'record_sha256': req['record_sha256'], 'seconds': times}
        if execution:
            result['execution_binding'] = execution.proof()
        if op == 'recover-step5':
            from .production_recovery import execute
            recovered = execute(root, req, report, auth, check_source)
            if execution and recovered.get('published_record_sha256'):
                result['execution_binding'] = execution.record('publication', report['main'])
            return {**result, **recovered}
        if op == 'status':
            pr = pw.api('pulls/' + str(req['pr']))
            marker = prs.pr_owner(req)
            prs.associated(req, pr, req['product'], marker, basis=report['main'])
            with measured(times, 'ci'):
                result.update(prs.ci_status(req, pr, report['package_ci'],
                                            recovered=marker != owner(req['product'], parent=verified_parent(req, req['product'], execution)),
                                            basis=report['main'] if execution else None))
            return result
        # The private local root may recover its own nonce. A fresh runner cannot claim a remote lease.
        area = root if shared_workspace else io.safe(root, 'pw-' + req_id[:16])
        replay_delivery = 'delivery' in req and report['work_head'] != expected
        if not shared_workspace and not recover_delivery and not replay_delivery:
            try:
                area.mkdir(mode=0o700)
            except FileExistsError:
                pass
            else:
                from .puzzle_production.authoring_builder import write_new
                write_new(area / 'request-id', req_id.encode())
        if not shared_workspace and (area.exists() or recover_delivery or not replay_delivery):
            require(io.read(area, 'request-id', 64, missing=recover_delivery) == req_id.encode(),
                    'Original private request directory required')
        if not shared_workspace and area.is_dir():
            # Repeats of one remote request share its staged input and integration tree.
            # Cover computation, intent, pair publication and final local readback together.
            _, request_store = ws.store_for(area, pw.REPO)
            locks.enter_context(ws.job_writer(request_store, job))
            check_source()
            require(git.remote_head(request_store, 'refs/heads/content/pw/' + job) == report['work_head'],
                    'Work changed while waiting for the local request writer')
        if op == 'retire':
            with measured(times, 'publication'):
                check_invocation()
                status = retire(area, req, auth, token)
            return {**result, 'status': status, 'next': 'Retirement verified against confirmed main.'}
        work, product = report['work_head'], report['product']
        replay_step5 = op == 'step5' and req['format'] == delivery.WIRE_V2 and work != expected
        replay = replay_delivery or replay_step5
        intent = None
        local_preparation = shared_workspace and work == expected
        if shared_workspace:
            from . import production_final_prepare as preparation
        if local_preparation:
            data, intent = preparation.prepare(area, req, auth, token, check_source)
        elif shared_workspace and replay:
            preparation.finish_pair(area, req, req['main'], work, product)
        elif io.safe(area, 'picross-production').exists():
            base, db = ws.store_for(area, pw.REPO)
            data = io.safe(base, 'job-' + job)
            if data.exists():
                binding = ws.read_binding(data)
                require(binding and binding['role'] == 'job' and binding['job'] == job and Path(binding['store']) == db,
                        'Foreign local operation directory')
                state = ws.gitdir(data)
                pending = (state / pw.JOURNAL).exists()
                if not replay or pending:
                    raw = io.read(state, 'pw-remote-intent.json', 4096, missing=not pending or not replay)
                    if raw:
                        intent = io.json_bytes(raw, 4096)
                        if 'format' in intent:
                            validate_private_intent(intent, req, execution)
                        else:
                            exact_keys(intent, {'id', 'main', 'product'})
                            require(intent['main'] == req['main'], 'Different legacy intent basis')
                        require(intent['id'] == req_id
                                and (op == 'step5' or intent['product'] is None), 'Different private operation intent')
        require(not recover_delivery or replay_delivery and intent,
                'Resume the pushed successor with its original private intent and pending publisher journal')
        if intent:
            product = intent['product']
            if product is not None and not local_preparation:
                ws.check_product(data, job, product)
            with measured(times, 'publication'):
                check_invocation()
                publication = {**intent, 'recover_pushed': True} if replay else intent
                if execution and product is not None and not replay:
                    publication = {**publication, 'record_pair': execution.record_pair}
                work = pw.push_job(data, job, expected, auth=auth, token=token,
                                   remote_request=publication)
        elif work == expected:
            if execution:
                require(report['job_lease'] == 'free', 'Job claim is occupied; resolve it with the original private owner')
            saved = checkpoint.previous() if checkpoint else None
            with measured(times, 'bootstrap'):
                basis = execution.check() if execution else req['main']
                paths = ws.prepare(area, job, result['tools'], basis, expected,
                                   integration=prs.product_branch(job) if op == 'step5' else None)
            data = Path(paths['job'])
            with measured(times, 'fetch_originals'):
                pw.resume(data, job, expected, auth=auth, token=token)
            original = io.json_bytes(io.read(data, current.path(job), current.LIMIT), current.LIMIT)
            check_source()
            if execution:
                from .production_recovery import check_assets
                fresh = {}
                observed = pw.observe(root, 'resume', job, expected, req['repository'], auth,
                                      publication_snapshot=fresh)
                require(fresh == snapshot and observed['work_head'] == expected
                        and git.remote_head(root, 'refs/heads/' + prs.product_branch(job)) == product
                        and git.remote_head(root, 'refs/heads/' + pw.job_branch(job)) is None,
                        'Work, product, release or job claim changed; verify the original transaction before continuing')
                check_assets(pw.bound_record(pw.remote_record(expected, job), job), fresh, job)
                check_source()
            if saved:
                check_source()
                product = checkpoint.restore(saved, data, paths, original)
            else:
                from . import production_remote_steps as steps
                with measured(times, 'computation'), tempfile.TemporaryDirectory(dir=paths['temporary']) as tmp:
                    if op == 'step3':
                        result.update(steps.step3(req, original, data, Path(tmp)))
                    elif op == 'step4':
                        result.update(steps.step4(req, original, data, Path(tmp)))
                    else:
                        product = steps.step5(req, req_id, original, data, Path(paths['integration']), Path(tmp), basis=basis)
            if result.get('status') in ('no-op', 'diagnosed'):
                check_invocation()
                require(preflight(root, req, auth, execution=execution)['work_head'] == expected, 'Read-only raster source changed')
                return {**result, 'work': expected}
            with measured(times, 'publication'):
                check_invocation()
                deadline = monotonic() + writer_wait.LIMIT
                while True:
                    if execution:
                        publish_basis = execution.check()
                        if op == 'step5' and publish_basis != basis:
                            from .production_remote_steps import reproject
                            product = reproject(req, data, paths, product, publish_basis)
                        basis = publish_basis
                    intent = {'id': req_id, 'main': basis, 'product': product if op == 'step5' else None}
                    if execution:
                        intent.update(format='pw-remote-intent/v1', execution=execution.record('publication', basis),
                                      expected=expected, draft_sha256=io.checksum(io.read(data, current.path(job), current.LIMIT)),
                                      release_sha256=digest(snapshot['release']))
                        result.update(main=basis, execution_binding=intent['execution'])
                    state = ws.gitdir(data)
                    current._atomic(state, 'pw-remote-intent.json', current.encoded(intent))
                    publication = {**intent, 'release_sha256': digest(snapshot['release'])} if checkpoint else intent
                    if execution and op == 'step5':
                        publication = {**publication, 'record_pair': execution.record_pair}
                    try:
                        work = pw.push_job(data, job, expected, auth=auth, token=token, remote_request=publication)
                        break
                    except pw.BasisAdvanced:
                        if execution is None:
                            raise
                        latest = execution.check()
                        require(latest != basis and monotonic() < deadline, 'Admission ended; preserve the private draft')
                        require(not pw.pending_claim(state, job) and not (state / pw.asset_journal_name(job)).exists()
                                and git.remote_head(data, 'refs/heads/content/pw/' + job) == expected
                                and io.file_hash(data, current.path(job), current.LIMIT) == intent['draft_sha256'],
                                'Publication ownership or mutation outcome unresolved')
                        prior = pw.previous_operation(data, job, expected)
                        if prior:
                            require(not prior['target'] and not prior['confirmed'] and prior['parent'] == expected
                                    and prior['draft'] == intent['draft_sha256']
                                    and prior['index'] == io.file_hash(data, current.INDEX, 8 * current.LIMIT),
                                    'Original private journal required')
                            (state / pw.JOURNAL).unlink()
                    except writer_wait.BusyTimeout:
                        if checkpoint is None:
                            raise
                        checkpoint.mark_required()
                        check_source()
                        name = checkpoint.save(data, intent, publication['release_sha256'])
                        check_source()
                        return {**result, 'status': 'timeout', 'checkpoint': name,
                                'next': 'Within retention, rerun the failed worker jobs of this same Actions run.'}
        require(git.remote_head(root, 'refs/heads/content/pw/' + job) == work and
                owner(work, parent=expected) == req_id, 'Work publication not confirmed')
        published = pw.remote_record(work, job)
        if local_preparation:
            preparation.finish_pair(area, req, req['main'], work, product)
        pw.verify_published_assets(root, job, expected, work, published)
        result.update(work=work, published_record_sha256=sha256(published).hexdigest(), status='published',
                      next='Inspect the published raster offer.')
        if 'delivery' in req:
            prior = pw.bound_record(pw.remote_record(expected, job), job)
            record = pw.bound_record(published, job)
            result['deliver'] = delivery.result_available(req, prior, record)
        if op == 'step3' and 'choice' in req['input']:
            result['next'] = 'Read the approved motif and parameters for the raster design.'
        if op == 'step3' and 'assessment' in req['input']:
            result['next'] = 'Read the published assessments and present the current offers or inspection drafts.'
        if op == 'step3' and 'select' in req['input']:
            result['next'] = 'Continue with background offers in step 4.'
        if op == 'step4':
            result['next'] = ('Inspect the bound original and prepared PNG of each candidate.'
                              if 'prepare' in req['input'] else 'Read the current background assessments.')
        if op == 'step5':
            completed = pw.bound_record(published, job)
            require(completed['state'] == 'registered' and completed['integration']['commit'] == product,
                    'Published Completion does not bind the product commit')
            if execution:
                execution.check()
            parent = verified_parent(req, product, execution)
            require((execution is not None or git.remote_head(root, 'refs/heads/main') == parent) and
                    git.remote_head(root, 'refs/heads/' + prs.product_branch(job)) == product and
                    owner(product, parent=parent) == req_id, 'Product publication not confirmed on bound basis')
            if execution and replay_step5 and intent is None:
                result.update(main=execution.basis, execution_binding=execution.record('publication-readback'))
            if execution and parent != execution.basis:
                return {**result, 'status': 'recovery-required', 'head': product, 'product_parent': parent,
                        'next': 'Read back the committed pair and use recover-step5 with the original request commit.'}
            with measured(times, 'publication'):
                check_invocation()
                if req['format'] == delivery.WIRE_V2:
                    metadata = prs.draft_metadata(req, req_id)
                    pr = prs.product_pr(req, product, req_id, actor=True, basis=parent)
                    return {**result, 'status': 'pr-bound' if pr else 'pr-ready', 'head': product,
                            'pr': pr['number'] if pr else None, 'draft_pr': metadata,
                            'next': 'Read the published generation and bind the product PR through the connector.'}
                try:
                    _, db = ws.store_for(area, pw.REPO)
                    pr = prs.create_bound(db, req, work, product, req_id, completed['work_release'], basis=parent)
                except github_rest.Failure as exc:
                    if exc.status != 403 or os.environ.get('PW_REMOTE_AUTH_KIND') != 'workflow-token':
                        raise
                    return {**result, 'status': 'pr-access-required', 'head': product,
                            'next': 'The invoking actor must repeat this request with its authorized PR identity.'}
            with measured(times, 'ci'):
                result.update(prs.ci_status(req, pr, report['package_ci'], basis=parent if execution else None))
        return result


PREFIX = 'work-prod-control/remote/'
TITLE = 'PW remote request v1'


REF_PATTERN = r'refs/heads/' + PREFIX + r'pz-[a-z0-9][a-z0-9-]{0,59}/[0-9a-f]{64}'
TRIGGER_WORKFLOW = 'work-growth.yml'
INVOCATION_MARKER = 'PW-Invocation: '
BLOCK_MARKER = 'PW-Request-Blocked: '


class RequestBlocked(ValueError):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def request_name(ref):
    require(isinstance(ref, str) and re.fullmatch(REF_PATTERN, ref), 'Expected the complete remote request ref')
    return ref.removeprefix('refs/heads/')


def encode_envelope(value):
    name = PREFIX + value['request']['job'] + '/' + digest(value)
    message = TITLE + '\n\n' + current.encoded(value).decode().rstrip('\n')
    require(len(message.partition('\n\n')[2].encode()) <= LIMIT, 'Oversized request envelope')
    return name, message


def prepare_request(req, mode):
    """Deterministic, stdlib-only validation and Git Data inputs. Performs no I/O."""
    request(req)
    require(mode in ('preflight', 'execute') and (req['operation'] != 'continue' or mode == 'execute'),
            'Invalid request mode')
    value = {'mode': mode, 'request': req}
    name, message = encode_envelope(value)
    return {'envelope': value, 'ref': 'refs/heads/' + name,
            'envelope_digest': name.rsplit('/', 1)[1], 'request_digest': digest(req),
            'commit_message': message, 'parent_sha': req['main'], 'tools': req['tools'],
            'work': req['expected'], 'record_sha256': req['record_sha256']}


def envelope(req, mode):
    prepared = prepare_request(req, mode)
    return request_name(prepared['ref']), prepared['commit_message']


def submit(root, req, mode):
    name, message = envelope(req, mode)
    ref = 'refs/heads/' + name
    existing = git.remote_head(root, ref)
    if existing is None:
        require(git.remote_head(root, 'refs/heads/main') == req['main'], 'Request main changed')
        tree = ws.git(root, 'rev-parse', req['main'] + '^{tree}')
        candidate = git.git(root, 'commit-tree', tree, '-p', req['main'], data=message.encode()).decode().strip()
        git.publish(root, name, candidate, None)
    else:
        candidate = existing
    value, _ = historical_request(ref, candidate)
    require(value == {'mode': mode, 'request': req} and git.remote_head(root, ref) == candidate,
            'Different published request or ref')
    return {'status': 'submitted', 'ref': name, 'commit': candidate, 'request': digest(req),
            'next': 'Read request-status with the full ref and commit.'}


def historical_request(ref, source, *, get=None):
    """Check immutable request origin, independently of live refs and input validity."""
    name = request_name(ref)
    check_commit(source)
    get = get if get is not None else pw.api
    commit = get('git/commits/' + source)
    require(commit['sha'] == source and len(commit['parents']) == 1, 'Expected one request origin parent')
    main = commit['parents'][0]['sha']
    check_commit(main)
    parent = get('git/commits/' + main)
    tree = parent['tree']['sha']
    check_commit(tree)
    require(parent['sha'] == main and commit['tree']['sha'] == tree, 'Request tree differs from its origin tree')
    title, separator, body = commit['message'].partition('\n\n')
    require(title == TITLE and separator and len(body.encode()) <= LIMIT, 'Invalid request envelope')
    value = exact_keys(io.json_bytes(body.encode(), LIMIT), {'mode', 'request'})
    req = value['request']
    require(isinstance(req, dict) and req.get('main') == main and req.get('repository') == pw.REPO
            and req.get('job') == name.split('/')[-2], 'Different request origin, repository or job')
    canonical_name, canonical_message = encode_envelope(value)
    require(canonical_name == name and commit['message'].rstrip('\n') == canonical_message,
            'Request digest or canonical envelope differs')
    return value, tree


class WorkerExecution:
    """One trusted workflow attempt. A check can advance the phase basis, never its tools or owner."""
    def __init__(self, root, req, invocation, *, acknowledged=False):
        from .production_remote_basis import History
        self.root, self.req, self.invocation = root, req, invocation
        self.history = History(pw.api)
        self.acknowledged = acknowledged
        self.basis = None
        self.classes = []

    def check(self):
        inv = self.invocation
        if self.acknowledged:
            require(git.remote_head(self.root, inv['ref']) is None, 'Expected acknowledged publication')
        elif git.remote_head(self.root, inv['ref']) != inv['commit']:
            raise RequestBlocked('request_changed', 'Request withdrawn or replaced')
        return self.check_basis()

    def check_basis(self):
        inv, req = self.invocation, self.req
        require(ws.git(TOOLS, 'rev-parse', 'HEAD') == inv['execution'] and not ws.changes(TOOLS),
                'Worker checkout differs from the trusted execution revision')
        observed = git.remote_head(self.root, 'refs/heads/main')
        check_commit(observed)
        if observed != self.basis:
            try:
                paths = self.history.request_paths(req)
                self.classes = self.history.compatible(req, inv['execution'], observed, paths)
                if self.basis and observed != self.basis:
                    self.history.introduced(self.basis, observed)
            except github_rest.Failure:
                raise
            except (TypeError, KeyError, ValueError) as exc:
                raise RequestBlocked('main_changed', f'Main comparison {req["main"]} / {inv["execution"]} / '
                                     f'{observed}: {exc}') from exc
            self.basis = observed
        return self.basis

    def record(self, phase, basis=None):
        value = self.proof(basis)
        print('::notice::PW-Execution: ' + json.dumps({'phase': phase, 'binding': value},
                                                      sort_keys=True, separators=(',', ':')))
        return value

    def proof(self, basis=None):
        from .production_remote_reader import execution_binding
        inv = self.invocation
        return execution_binding(self.req, inv['ref'], inv['commit'], inv, basis or self.basis)

    def record_pair(self, basis, work, product):
        from .production_remote_reader import PAIR_MARKER
        candidate = {'format': 'pw-step5-candidate/v1', 'binding': self.proof(basis), 'work': work, 'product': product}
        print('::notice::' + PAIR_MARKER + json.dumps(candidate, sort_keys=True, separators=(',', ':')), flush=True)


def verify_live_request(root, ref, source, main, value, *, execution=None):
    req, mode = value['request'], value['mode']
    try:
        prepare_request(req, mode)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else 'Invalid request field type or shape'
        raise RequestBlocked('input_schema', detail) from None
    if git.remote_head(root, ref) != source:
        raise RequestBlocked('request_changed', 'Request withdrawn or replaced; read the exact ref and attempt')
    observed = git.remote_head(root, 'refs/heads/main')
    if execution is not None:
        execution.check()
    elif req['main'] != main or observed != main:
        raise RequestBlocked('main_changed', f'Request main is stale: origin {req["main"]}, '
                             f'execution {main}, current Main {observed}. Recheck source bindings')
    return req, mode


def verify_request(root, name, source, main):
    ref = 'refs/heads/' + name
    check_commit(main)
    value, _ = historical_request(ref, source)
    return verify_live_request(root, ref, source, main, value)


def confirm_worker_result(root, req, result, execution):
    basis = execution.check()
    if 'published_record_sha256' in result:
        head = result['work']
        raw = pw.remote_record(head, req['job'])
        require(io.checksum(raw) == result['published_record_sha256'], 'Different published record at acknowledgment')
        pw.verify_published_assets(root, req['job'], req['expected'], head, raw)
        product = result.get('head')
        if product:
            require(git.remote_head(root, 'refs/heads/' + prs.product_branch(req['job'])) == product
                    and pw.bound_record(raw, req['job'])['integration']['commit'] == product,
                    'Product pair changed before acknowledgment')
            if result['status'] in ('pr-ready', 'pr-bound') and result['main'] != basis:
                result.update(status='recovery-required', product_parent=result['main'],
                              next='Use recover-step5 with the confirmed pair and original request commit.')
    elif req['operation'] != 'retire':
        observed = git.remote_head(root, 'refs/heads/content/pw/' + req['job'])
        require(observed == result.get('work_head', req['expected']), 'Work changed before acknowledgment')
    execution.record('acknowledgment', basis)


def public_id(value):
    return integer(value, 1, 2**53 - 1, 'public Actions identity')


def event_request(root, *, report_invocation=False, with_execution=False):
    require(os.environ.get('GITHUB_EVENT_NAME') == 'workflow_run' and os.environ.get('GITHUB_REPOSITORY') == pw.REPO
            and os.environ.get('GITHUB_REF') == 'refs/heads/main'
            and os.environ.get('GITHUB_WORKFLOW_REF') == f'{pw.REPO}/.github/workflows/{WORKFLOW}@refs/heads/main',
            'Trusted default-branch worker required')
    event = io.json_bytes(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes(), 1024 * 1024)
    run = event['workflow_run']
    main = os.environ['GITHUB_SHA']
    check_commit(main)
    repository_id = delivery.REPOSITORIES[pw.REPO]
    require(event['action'] == 'completed' and all(
            row['full_name'] == pw.REPO and row['id'] == repository_id
            for row in (event['repository'], run['repository'], run['head_repository']))
            and run['path'] == '.github/workflows/' + TRIGGER_WORKFLOW and run['event'] == 'push'
            and run['conclusion'] == 'success' and main == os.environ['GITHUB_WORKFLOW_SHA'], 'Unexpected worker trigger')
    ref, source = 'refs/heads/' + run['head_branch'], run['head_sha']
    value, _ = historical_request(ref, source)
    invocation = {'format': 'pw-request-invocation/v1', 'repository_id': repository_id,
                      'ref': ref, 'commit': source, 'trigger': public_id(run['id']),
                      'trigger_attempt': public_id(run['run_attempt']),
                      'worker': public_id(int(os.environ['GITHUB_RUN_ID'])),
                      'worker_attempt': public_id(int(os.environ['GITHUB_RUN_ATTEMPT'])), 'execution': main}
    execution = WorkerExecution(root, value['request'], invocation)
    if report_invocation:
        print('::notice::' + INVOCATION_MARKER + json.dumps(invocation, sort_keys=True, separators=(',', ':')))
    try:
        req, mode = verify_live_request(root, ref, source, main, value, execution=execution)
        execution.record('request')
    except RequestBlocked as exc:
        if report_invocation:
            print('::notice::' + BLOCK_MARKER + exc.kind)
        raise
    result = req, mode, ref, source
    return (*result, execution) if with_execution else result

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('preflight', 'execute', 'recover', 'submit', 'worker', 'worker-preflight',
                                          'asset-role', 'route', 'inspect-stage', 'inspect-verify', 'inspect-ack',
                                          'prepare-request', 'request-status', 'request-diagnose'))
    parser.add_argument('--root', type=Path, default=Path.cwd(), help='Existing private work root for this actor')
    parser.add_argument('--auth', choices=pw.AUTH_SOURCES, default='env')
    parser.add_argument('--diagnose-only', action='store_true', help='Submit a read-only capability request')
    parser.add_argument('--ref', help='Full refs/heads/work-prod-control/remote/... ref')
    parser.add_argument('--commit', help='Observed request commit SHA')
    parser.add_argument('--trigger', type=int, help='Known push run ID to check')
    parser.add_argument('--worker', type=int, help='Known worker run ID to check')
    parser.add_argument('--observation', type=Path, help='Optional redacted caller observation JSON')
    args = parser.parse_args()
    try:
        if args.action == 'prepare-request':
            req = io.json_bytes(sys.stdin.buffer.read(LIMIT + 1), LIMIT)
            print(json.dumps(prepare_request(req, 'preflight' if args.diagnose_only else 'execute'), sort_keys=True))
            return
        token = pw.select_token(args.auth)
        for key in github_rest.TOKEN_NAMES:
            os.environ.pop(key, None)
        if args.action in ('request-status', 'request-diagnose'):
            from .production_remote_status import request_status, diagnose_request
            with pw.publisher_auth(args.auth, token):
                hints = {'trigger': args.trigger, 'worker': args.worker}
                if args.action == 'request-status':
                    report = request_status(args.ref, args.commit, **hints)
                else:
                    req = io.json_bytes(sys.stdin.buffer.read(LIMIT + 1), LIMIT)
                    observation = io.json_bytes(args.observation.read_bytes(), 16384) if args.observation else None
                    report = diagnose_request(req, 'preflight' if args.diagnose_only else 'execute',
                                              commit=args.commit, observation=observation, **hints)
            print(json.dumps(report, sort_keys=True))
            return
        root = io.external(args.root)
        require(root.is_dir(), 'Existing private work root required')
        with pw.publisher_auth(args.auth, token):
            if args.action not in ('preflight', 'execute', 'recover', 'submit'):
                req, mode, ref, source, execution = event_request(root, report_invocation=True, with_execution=True)
                if args.action == 'asset-role':
                    role = pw.published_asset_role(req['expected'], req['job'], checksum=req['record_sha256'])
                    outputs({'external': str(role is not None).lower()})
                    return
                diagnose = args.action == 'worker-preflight' or mode == 'preflight'
                check_invocation = execution.check
                if args.action == 'route' or args.action.startswith('inspect-'):
                    from . import production_remote_inspect as inspect
                    require(ws.git(TOOLS, 'rev-parse', 'HEAD') == execution.invocation['execution'] and not ws.changes(TOOLS),
                            'Clean pinned tool checkout required')
                    if args.action == 'route':
                        if req['operation'] == 'continue':
                            require(mode == 'execute', 'Continuation is already read-only')
                            outputs({'route': 'continue'})
                            print(json.dumps({'route': 'continue'}, sort_keys=True))
                            return
                        reading = req['operation'] in delivery.READS
                        if reading:
                            _, record, _ = inspect.bound(root, req, execution=execution)
                        result = {'route': 'read' if reading else 'write', 'mode': mode}
                        if reading and mode == 'execute':
                            result['artifact'] = delivery.artifact_name(inspect.github_context(req, source))
                            derived = {spec['derive'] for spec in delivery.sources(req, record)}
                            result['images'] = str(bool(derived - {None})).lower()
                            result['cells'] = str('cells-clues' in derived).lower()
                            if result['cells'] == 'true':
                                from .production_remote_view import cache_key
                                result['editor_key'] = cache_key(req['repository'])
                        outputs(result)
                    else:
                        result = inspect.process(args.action, root, req, mode, ref, source, check_invocation, execution=execution)
                        if args.action == 'inspect-stage' and 'delivery' in req:
                            outputs({'artifact': result['artifact']})
                    print(json.dumps(result, sort_keys=True))
                    return
                require(req['operation'] not in (*delivery.READS, 'continue'), 'Reader request sent to the product writer')
                checkpoint = None
                if (args.action == 'worker' and not diagnose
                        and req['operation'] in ('step3', 'step4', 'step5')):
                    from .production_remote_checkpoint import Checkpoint
                    checkpoint = Checkpoint(root, req, source, int(os.environ['GITHUB_RUN_ID']),
                                            int(os.environ['GITHUB_RUN_ATTEMPT']),
                                            execution=execution, mark_required=lambda: outputs({'timeout_required': 'true'}))
                result = run(root, req, args.auth, token, diagnose=diagnose, check_invocation=check_invocation,
                             checkpoint=checkpoint, execution=execution)
                if args.action == 'worker-preflight':
                    images = (mode == 'execute' and req['operation'] != 'status'
                              and not (('delivery' in req or req['operation'] == 'step5'
                                        and req['format'] == delivery.WIRE_V2)
                                       and result['work_head'] != req['expected']))
                    outputs({'images': str(images).lower()})
                elif result.get('status') == 'timeout':
                    outputs({'checkpoint': result['checkpoint']})
                else:
                    handoff = result.get('deliver', False)
                    if handoff:
                        cells = any(i['role'] == 'cells-clues' for i in req['delivery'])
                        values = {'deliver': 'true', 'cells': str(cells).lower()}
                        if cells:
                            from .production_remote_view import cache_key
                            values['editor_key'] = cache_key(req['repository'])
                        outputs(values)
                        result['next'] = 'Publication confirmed. Verify delivery in this run or rerun the bound request.'
                    else:
                        confirm_worker_result(root, req, result, execution)
                        pw.delete_ref(TOOLS, ref, source)
                        result['request_ref_removed'] = True
                        if (mode == 'execute' and (req['operation'] == 'recover-step5'
                                or req['operation'] == 'step5' and req['format'] == delivery.WIRE_V2)
                                and result.get('status') in ('pr-ready', 'pr-bound')):
                            outputs({'continuation': 'true'})
                        if 'delivery' in req and mode == 'execute':
                            result['next'] = 'No requested result was published. Inspect an existing candidate separately.'
            else:
                req = request(io.json_bytes(sys.stdin.buffer.read(LIMIT + 1), LIMIT))
                if args.action == 'submit':
                    pw.repository_check(pw.REPO)
                    result = submit(TOOLS, req, 'preflight' if args.diagnose_only else 'execute')
                else:
                    require(req['operation'] != 'continue' and (args.action != 'execute' or 'delivery' not in req),
                            'Submit result delivery through Actions')
                    result = run(root, req, args.auth, token, diagnose=args.action == 'preflight',
                                 recover_delivery=args.action == 'recover')
        print(json.dumps(result, sort_keys=True))
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        if isinstance(exc, RequestBlocked):
            phase, next_step = exc.kind, {
                'input_schema': 'Correct the input against the current contract before any new submission',
                'main_changed': 'Read the original and current source bindings before deciding how to continue',
                'request_changed': 'Read the exact request ref and current attempt',
            }[exc.kind]
        elif isinstance(exc, github_rest.Failure) or isinstance(exc, (OSError, subprocess.SubprocessError)):
            phase, next_step = 'access_or_transport', 'Check the reported operation and use readback to establish its outcome'
        elif args.action in ('prepare-request', 'submit'):
            phase, next_step = 'preparation_or_submission', 'Confirm the last successful phase and check the bound request'
        else:
            phase, next_step = 'operation', 'Read the bound work and current attempt to establish what completed'
        parser.exit(1, f'PW remote blocked [{phase}]: {message}. {next_step}.\n')


def outputs(values):
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as out:
        for key, value in values.items():
            print(key + '=' + value, file=out)


if __name__ == '__main__':
    main()
