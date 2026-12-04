"""Read back PW requests, Actions attempts and public publication evidence."""
from datetime import datetime, timezone
import json
import re
from urllib.parse import urlencode

from . import production_remote as remote, production_remote_delivery as delivery, work_refs, work_publish as pw
from .production_workspace.sources import check_commit
from .puzzle_production import current_authoring as current, github_rest
from .puzzle_production.authoring_package import require
from .puzzle_production.contract import exact_keys

BLOCKS = {'input_schema', 'main_changed', 'request_changed'}
PHASES = ('preparation', 'ref_check', 'commit_create', 'commit_readback', 'ref_create', 'ref_readback')
FAILURES = {'platform_blocked', 'input_schema', 'provider', 'transport', 'unknown'}
GATE_STEPS = {"Resolve asset role from the request's verified predecessor",
              'Verify request and current sources'}
DELIVERY_PHASES = {
    'Load pinned drawing resources for cell and clue inspection': 'render_preparation',
    'Restore exactly the pinned editor archive': 'render_preparation',
    'Stage only requested originals and views': 'read_render',
    'Stage explicitly requested results': 'read_render',
    'Save the verified editor archive': 'render_cache',
    'Deliver review originals': 'upload',
    'Read back the actual uploaded archive': 'verification',
}
VERIFY_STEP = 'Read back the actual uploaded archive'
ACK_STEP = 'Confirm current delivery and acknowledge only the request ref'


class Incomplete(ValueError):
    """The provider returned insufficient or inconsistent data to establish a result."""


def row_id(row):
    return remote.public_id(row['id'])


def pages(get, path, key=None, **filters):
    """Read the whole collection or report that it could not be enumerated."""
    seen, total, prior_page, page = set(), None, None, 1
    while True:
        response = get(path + '?' + urlencode(dict(filters, per_page=100, page=page)))
        if key:
            count = response['total_count']
            if type(count) is not int or count < 0 or total not in (None, count):
                raise Incomplete('Collection size changed or was not provided')
            total = count
        rows = response[key] if key else response
        if not isinstance(rows, list) or len(rows) > 100:
            raise Incomplete('Invalid collection page')
        if not key and rows and rows == prior_page:
            raise Incomplete('Repeated collection page')
        prior_page = rows
        for row in rows:
            if key:
                identity = row_id(row)
                if identity in seen:
                    raise Incomplete('Repeated row or overlapping collection pages')
                seen.add(identity)
            yield row
        if total is not None and len(seen) == total:
            return
        if len(rows) < 100:
            if total is not None:
                raise Incomplete('Collection ended before its reported total')
            return
        page += 1


def ref_head(get, ref):
    # The prefix endpoint yields [] for absence. A permission-scoped 404 on an
    # individual ref is not evidence that the ref is missing.
    matches = get('git/matching-refs/' + ref.removeprefix('refs/'))
    if not isinstance(matches, list):
        raise Incomplete('Invalid ref response')
    exact = [row['object'] for row in matches if row['ref'] == ref]
    if not exact:
        return None
    if len(exact) != 1 or exact[0]['type'] != 'commit':
        raise Incomplete('Ambiguous ref or unexpected object type')
    return check_commit(exact[0]['sha'])


def repository(get):
    info = get('')
    if info.get('full_name') != pw.REPO or info.get('id') != delivery.REPOSITORIES[pw.REPO]:
        raise Incomplete('Repository name or ID differs')
    return info['id']


def commit_row(get, sha):
    row = get('git/commits/' + sha)
    if row['sha'] != sha:
        raise Incomplete('Requested commit identity differs')
    return row


def workflow_id(get, filename):
    row = get('actions/workflows/' + filename)
    if row['path'] != '.github/workflows/' + filename:
        raise Incomplete('Workflow identity differs')
    return row_id(row)


def is_run(row, repo_id, filename, workflow, event, branch, *, sha=None):
    if (row['path'] != '.github/workflows/' + filename or row['workflow_id'] != workflow
            or row['event'] != event or row['head_branch'] != branch
            or any(owner['id'] != repo_id or owner['full_name'] != pw.REPO
                   for owner in (row['repository'], row['head_repository']))):
        return False
    row_id(row)
    remote.public_id(row['run_attempt'])
    check_commit(row['head_sha'])
    return sha is None or row['head_sha'] == sha


def run_url(run_id):
    return f'https://github.com/{pw.REPO}/actions/runs/{run_id}'


def glance(row):
    return {'id': row['id'], 'attempt': row['run_attempt'], 'status': row['status'],
            'conclusion': row['conclusion'], 'head': row['head_sha'],
            'url': f'{run_url(row["id"])}/attempts/{row["run_attempt"]}'}


def job_evidence(get, worker):
    jobs = list(pages(get, f'actions/runs/{worker["id"]}/attempts/{worker["run_attempt"]}/jobs', 'jobs'))
    invocations, blocked, results = [], set(), {}
    for job in jobs:
        cid = row_id(job)
        if (job['run_id'] != worker['id'] or job['run_attempt'] != worker['run_attempt']
                or job['head_sha'] != worker['head_sha'] or job['name'] in results
                or job['check_run_url'] != f'https://api.github.com/repos/{pw.REPO}/check-runs/{cid}'):
            raise Incomplete('Job does not belong to this worker attempt')
        results[job['name']] = {'conclusion': job['conclusion'],
                                'steps': [{'name': step['name'], 'conclusion': step['conclusion']}
                                          for step in job['steps']],
                                'acknowledged': any(step['name'] == 'Execute and acknowledge bound operation'
                                                    and step['conclusion'] == 'success' for step in job['steps']),
                                'url': f'{run_url(worker["id"])}/job/{cid}'}
        if job['conclusion'] == 'skipped':
            continue
        for note in pages(get, f'check-runs/{cid}/annotations'):
            msg = note['message']
            if msg.startswith('PW-Execution: '):
                item = exact_keys(json.loads(msg.removeprefix('PW-Execution: ')), {'phase', 'binding'})
                require(item['phase'] in ('request', 'preflight', 'publication', 'publication-readback', 'inspect-stage', 'inspect-verify',
                                          'inspect-ack', 'continuation', 'acknowledgment'), 'Unknown worker phase')
                results[job['name']].setdefault('executions', []).append(item)
            if msg.startswith(remote.INVOCATION_MARKER):
                invocations.append(json.loads(msg.removeprefix(remote.INVOCATION_MARKER)))
            if msg.startswith(remote.BLOCK_MARKER) and job['name'] == 'request':
                blocked.add(msg.removeprefix(remote.BLOCK_MARKER))
    if len(blocked) > 1 or blocked - BLOCKS:
        raise Incomplete('Conflicting request gate evidence')
    return invocations, next(iter(blocked), None), results


def actions(get, repo_id, ref, commit, *, trigger, worker):
    name = remote.request_name(ref)
    push_id = workflow_id(get, remote.TRIGGER_WORKFLOW)
    reader_id = workflow_id(get, remote.WORKFLOW)

    def push(row):
        return is_run(row, repo_id, remote.TRIGGER_WORKFLOW, push_id, 'push', name, sha=commit)

    def worker_run(row):
        return (row['display_title'] == 'PW remote ' + name
                and is_run(row, repo_id, remote.WORKFLOW, reader_id, 'workflow_run', 'main'))

    # The push query is commit-and-ref scoped. The worker head is the tool
    # checkout, so its independent search never uses the request as a head filter.
    filters = {'branch': name, 'event': 'push'}
    if commit is not None:
        filters['head_sha'] = commit
    pushes = {row['id']: row for row in pages(get, f'actions/workflows/{push_id}/runs', 'workflow_runs', **filters)
              if push(row)}
    candidates = {row['id']: row for row in pages(get, f'actions/workflows/{reader_id}/runs', 'workflow_runs')
                  if worker_run(row)}
    hints = {}
    for key, hint, check in (('trigger', trigger, push), ('worker', worker, worker_run)):
        if hint is not None:
            hinted = get(f'actions/runs/{hint}')
            if row_id(hinted) != hint:
                raise Incomplete('Hint endpoint returned a different run')
            matching = check(hinted) and (commit is not None or key == 'worker')
            hints[key] = 'candidate' if matching else 'unmatched'
            if matching:
                (pushes if key == 'trigger' else candidates)[hint] = hinted

    bound, unverified = [], []
    for latest in candidates.values():
        latest_view = glance(latest)
        invocations, blocked, jobs = job_evidence(get, latest)
        if not invocations:
            unverified.append(latest_view)
            continue
        proof = invocations[0]
        if any(other != proof for other in invocations[1:]):
            raise Incomplete('Worker jobs disagree on invocation identity')
        expected = {'format': 'pw-request-invocation/v1', 'repository_id': repo_id, 'ref': ref,
                    'commit': commit,
                    'worker': latest['id'], 'worker_attempt': latest['run_attempt'], 'execution': latest['head_sha']}
        exact_keys(proof, set(expected) | {'trigger', 'trigger_attempt'}, error=Incomplete)
        check_commit(proof['commit'])
        if commit is None:
            # Records from earlier runs are observations only. They cannot
            # supply a missing result of the caller's commit/ref mutation.
            expected['commit'] = proof['commit']
        if any(proof[key] != value for key, value in expected.items()):
            unverified.append(latest_view)
            continue
        trigger_id, attempt = remote.public_id(proof['trigger']), remote.public_id(proof['trigger_attempt'])
        invoked = get(f'actions/runs/{trigger_id}/attempts/{attempt}')
        if (not push(invoked) or row_id(invoked) != trigger_id or invoked['head_sha'] != proof['commit']
                or invoked['run_attempt'] != attempt or (invoked['status'], invoked['conclusion']) != ('completed', 'success')):
            unverified.append(latest_view)
            continue
        push_now = get(f'actions/runs/{trigger_id}')
        if (not push(push_now) or push_now['id'] != trigger_id or push_now['head_sha'] != proof['commit']
                or push_now['run_attempt'] < attempt):
            raise Incomplete('Current push attempt is inconsistent with invocation')
        still_current = get(f'actions/runs/{latest["id"]}')
        if not worker_run(still_current) or glance(still_current) != latest_view:
            raise Incomplete('Worker changed while reading its attempt')
        bound.append({**latest_view, 'invocation': proof, 'trigger': glance(invoked), 'block': blocked,
                      'jobs': jobs, 'current_trigger': glance(push_now)})
    if hints.get('worker') == 'candidate' and any(row['id'] == worker for row in bound):
        hints['worker'] = 'bound'
    if hints.get('trigger') == 'candidate' and any(row['trigger']['id'] == trigger for row in bound):
        hints['trigger'] = 'bound'
    return {'pushes': [glance(row) for row in pushes.values()] if commit else [],
            'workers': bound if commit else [], 'unverified_workers': unverified,
            'historical_candidates': [glance(row) for row in pushes.values()] + bound if commit is None else [],
            'hints': hints}


def release_evidence(get, req, record):
    """Read the exact release, tag and currently bound asset metadata."""
    binding = record['work_release']
    origin = work_refs.asset_role(binding)
    asset_get = (lambda path: pw.asset_api(origin, path)) if origin is not None else get
    if origin is not None:
        info = asset_get('')
        require(info['id'] == origin.repository_id and info['full_name'] == origin.repository,
                'Different asset repository identity')
    tag = 'work-prod-' + req['job']
    release = pw.owned_release(asset_get(f'releases/{binding["id"]}'), req['job'])
    require(release['id'] == binding['id'] and release['target_commitish'] == binding['anchor']
            and ref_head(asset_get, 'refs/tags/' + tag) == binding['anchor'], 'Different release generation')
    assets = {row_id(a): a for a in release['assets']}
    required = {ref['asset']['asset_id']: ref for ref in current.references(record) if 'asset' in ref}
    require(len(assets) == len(release['assets']), 'Duplicate release asset')
    for ident, ref in required.items():
        row = assets.get(ident)
        require(row and row['name'] == 'original-' + ref['sha256'] and row['size'] == ref['bytes']
                and row['state'] == 'uploaded' and row.get('digest') in (None, 'sha256:' + ref['sha256']),
                'Missing or different bound asset')
    return release, assets, required


def publication(get, req, work):
    result = {'state': 'unconfirmed', 'publisher': 'unknown', 'work': work, 'record': None}
    if not work:
        return result
    raw = pw.remote_record(work, req['job'])
    record = pw.bound_record(raw, req['job'])
    result['record'] = {'sha256': current.io.checksum(raw), 'phase': record['state'],
                        'budgets': record['budgets']}
    expected = req['expected']
    if work == expected:
        require(result['record']['sha256'] == req['record_sha256'], 'Different pinned work record')
        result['state'] = 'predecessor'
        return result
    after = commit_row(get, work)
    if ([parent['sha'] for parent in after['parents']] != [expected]
            or 'PW-Remote: ' + remote.digest(req) not in after['message'].splitlines()):
        result['state'] = 'different_generation'
        return result
    before_bytes = pw.remote_record(expected, req['job'])
    before, _, binding = delivery.publication(req, commit_row(get, expected), after, before_bytes, raw)
    result.update(state='published', result=binding)
    try:
        release, assets, required = release_evidence(get, req, record)
        lease = ref_head(get, 'refs/heads/' + pw.job_branch(req['job']))
        own_claim = bool(lease and f'PW-Catalog-Publish: {req["job"]} {expected}'
                         in commit_row(get, lease)['message'].splitlines())
        require(ref_head(get, 'refs/heads/content/pw/' + req['job']) == work, 'Work changed during readback')
        prior = {ref['asset']['asset_id'] for ref in current.references(before) if 'asset' in ref}
        extra = assets.keys() - required.keys()
        result.update(publisher='open' if own_claim or extra & prior else 'unknown' if extra else 'clear',
                      own_claim=own_claim, predecessor_assets=sorted(extra & prior), unbound_assets=sorted(extra - prior),
                      release_id=release['id'])
    except (ValueError, KeyError, TypeError, OSError) as exc:
        result['publisher_issue'] = issue(exc)
    return result


def issue(exc):
    if isinstance(exc, github_rest.Failure):
        return {'kind': 'access' if exc.kind in ('auth', 'access') else 'transport',
                'http_status': exc.status, 'message': str(exc)}
    if isinstance(exc, OSError):
        return {'kind': 'transport', 'message': type(exc).__name__}
    return {'kind': 'incomplete', 'message': str(exc) if isinstance(exc, ValueError) else 'Missing or invalid response fields'}


def checked_phases(get, req, worker, current_main):
    from .production_remote_basis import History
    from .production_remote_reader import execution_binding
    history = History(get)
    inv = worker['invocation']
    phases = []
    paths = None
    for job, result in worker['jobs'].items():
        for item in result.get('executions', []):
            proof = item['binding']
            require(proof == execution_binding(req, inv['ref'], inv['commit'], inv, proof['basis']),
                    'Different phase execution binding')
            if paths is None:
                paths = history.request_paths(req)
            classes = history.compatible(req, inv['execution'], proof['basis'], paths)
            phases.append(dict(job=job, phase=item['phase'], binding=proof, classes=classes))
    if phases:
        try:
            classes = history.compatible(req, inv['execution'], current_main, paths)
            for phase in phases:
                history.introduced(phase['binding']['basis'], current_main)
        except (ValueError, KeyError) as exc:
            return phases, dict(state='conflict', detail=str(exc))
        from .production_remote_reader import fresh_execution
        for phase in phases:
            phase['fresh'] = fresh_execution(phase['binding'], current_main)
        return phases, dict(state='compatible', classes=classes)
    return [], None


def delivery_status(get, req, commit, mode, worker, invocation, published):
    if mode == 'execute' and (req['operation'] in ('continue', 'recover-step5')
                              or req['operation'] == 'step5' and req['format'] == delivery.WIRE_V2):
        return {'state': 'continuation_reader_required'}
    required = mode == 'execute' and (req['operation'] in delivery.READS or 'delivery' in req)
    if not required:
        return {'state': 'not_required'}
    if worker is None:
        return {'state': 'open'}
    trigger = worker['trigger']
    staged = [p['binding'] for p in worker.get('phases', []) if p['phase'] == 'inspect-stage'
              and p['job'] == ('result' if 'delivery' in req else 'request')]
    require(len(staged) <= 1, 'Ambiguous staged execution')
    context = delivery.context(req, commit, worker['id'], worker['attempt'], trigger['id'],
                               trigger['attempt'], published.get('result'), execution=staged[0] if staged else None) if (
        'delivery' not in req or published['state'] == 'published') else None
    if not context:
        return {'state': 'open'}
    matches = [row for row in pages(get, f'actions/runs/{worker["id"]}/artifacts', 'artifacts')
               if row['name'] == delivery.artifact_name(context)]
    if not matches:
        return {'state': 'open'}
    if len(matches) > 1:
        raise Incomplete('Multiple delivery artifacts match this attempt')
    row, = matches
    artifact_id = row_id(row)
    if row['expired'] is True:
        return {'state': 'expired', 'id': artifact_id}
    row = delivery.metadata(get(f'actions/artifacts/{artifact_id}'), context, artifact_id, datetime.now(timezone.utc))
    # The worker head in this metadata must match its actual execution revision.
    require(context.get('tool_commit', context['main']) == invocation['execution'], 'Delivery execution does not match the request')
    return {'state': 'found', 'id': artifact_id, 'name': row['name'], 'digest': row['digest'],
            'bytes': row['size_in_bytes'], 'expires_at': row['expires_at'],
            'url': f'{run_url(worker["id"])}/artifacts/{artifact_id}'}


def step_evidence(job, name):
    matches = [step for step in job.get('steps', []) if step['name'] == name]
    if len(matches) != 1:
        return 'unconfirmed'
    conclusion = matches[0]['conclusion']
    if conclusion == 'success' and job.get('conclusion') == 'success':
        return 'confirmed'
    if conclusion in ('failure', 'cancelled', 'timed_out', 'action_required', 'startup_failure'):
        return 'failed'
    return 'pending' if conclusion is None else 'unconfirmed'


def request_failure(worker, report):
    """Only a marker on a failed ingress gate establishes a pre-computation block."""
    for name in ('request', 'result'):
        job = worker['jobs'].get(name, {})
        if job.get('conclusion') != 'failure':
            continue
        failed = [step['name'] for step in job.get('steps', []) if step['conclusion'] == 'failure']
        if len(failed) == 1 and failed[0] in DELIVERY_PHASES:
            report['failure'] = {'job': name, 'step': failed[0], 'phase': DELIVERY_PHASES[failed[0]]}
            return 'delivery_failed'
        if name == 'request' and worker['block'] and len(failed) == 1 and failed[0] in GATE_STEPS:
            report['failure'] = {'job': name, 'step': failed[0], 'phase': 'request_gate',
                                 'reason': worker['block']}
            return 'blocked_before_computation'
        report['failure'] = {'job': name, 'steps': failed, 'phase': 'unknown'}
        return 'request_failure_unknown' if name == 'request' else 'delivery_failure_unknown'
    return None


def confirm_delivery_sources(get, req, report, worker):
    """Fresh public bindings, not an archive or a substitute for the original reader."""
    from . import production_remote_reader as reader
    pub = report['publication']
    result = 'delivery' in req
    require(pub['state'] == ('published' if result else 'predecessor'), 'Different work generation')
    if result:
        require(pub['publisher'] == 'clear', 'Publisher state not clear')
    job, work = req['job'], pub['work']
    raw = pw.remote_record(work, job)
    require(current.io.checksum(raw) == pub['record']['sha256'], 'Different work record')
    record = pw.bound_record(raw, job)
    require(record['test_only'] is work_refs.FIXTURE and
            (not work_refs.FIXTURE or work_refs.fixture_job(job)), 'Wrong production/test boundary')
    if result:
        before, after, binding = delivery.publication(
            req, commit_row(get, req['expected']), commit_row(get, work),
            pw.remote_record(req['expected'], job), raw)
        require(binding == pub['result'] and delivery.result_available(req, before, after),
                'Requested result not confirmed')
        fresh = publication(get, req, work)
        require(fresh['state'] == 'published' and fresh['publisher'] == 'clear'
                and fresh['result'] == pub['result'], 'Publisher or successor changed')
    else:
        require(work == req['expected'] and current.io.checksum(raw) == req['record_sha256'],
                'Different pinned work record')
        release_evidence(get, req, record)
    delivery.sources(req, record)
    if req['operation'] == 'inspect-product':
        product = req['product']
        row = commit_row(get, product)
        parent = req['main']
        if worker.get('phases'):
            from .production_remote_basis import History
            require(report['compatibility']['state'] == 'compatible' and len(row['parents']) == 1,
                    'Product basis or generation changed')
            parent = row['parents'][0]['sha']
            History(get).check_product_parent(req, parent, report['main'])
        work_row = commit_row(get, work)
        require(len(work_row['parents']) == 1 and record['state'] == 'registered'
                and record['integration']['commit'] == product
                and reader.owner(row, product, parent) ==
                reader.owner(work_row, work, work_row['parents'][0]['sha'])
                and ref_head(get, 'refs/heads/' + reader.product_branch(job)) == product,
                'Different product or work owner')
        reader.associated(req, get('pulls/' + str(req['pr'])), product,
                          reader.product_origin(row, job)[1], repository_id=delivery.REPOSITORIES[pw.REPO],
                          basis=report['main'] if worker.get('phases') else None)
    if worker.get('phases'):
        require(report['compatibility']['state'] == 'compatible', 'Current Main conflicts with the execution')
    basis = report['main'] if worker.get('phases') else req['main']
    require((worker.get('phases') or req['main'] == worker['head']) and ref_head(get, 'refs/heads/main') == basis
            and ref_head(get, 'refs/heads/content/pw/' + job) == work
            and ref_head(get, report['request_ref']['ref']) is None, 'Stale main, work or acknowledgment')
    for run in (worker, worker['current_trigger']):
        require(glance(get(f'actions/runs/{run["id"]}')) == {key: run[key] for key in
                ('id', 'attempt', 'status', 'conclusion', 'head', 'url')}, 'Current run changed')


def progress(found, report, get, req, commit, mode):
    workers = found['workers']
    current_workers = [w for w in workers if w['trigger']['attempt'] == w['current_trigger']['attempt']]
    pushes = found['pushes']
    report['delivery'] = {'state': 'unknown'}
    if len(current_workers) > 1 or len(pushes) > 1 or current_workers and found['unverified_workers']:
        return 'ambiguous'
    if not current_workers:
        if found['unverified_workers']:
            return 'unverified_worker'
        if workers:
            return 'superseded_attempt'
        if not pushes:
            return 'trigger_not_visible'
        state = pushes[0]
        if state['status'] != 'completed':
            return 'trigger_pending'
        return 'worker_not_visible' if state['conclusion'] == 'success' else 'trigger_failed'
    worker, = current_workers
    report['current_worker'] = worker
    failed = request_failure(worker, report) if worker['status'] == 'completed' else None
    if report['validation']['state'] != 'valid':
        return 'blocked_before_computation' if failed == 'blocked_before_computation' else 'invalid_input'
    worker['phases'], report['compatibility'] = checked_phases(get, req, worker, report.get('main'))
    try:
        report['delivery'] = delivery_status(get, req, commit, mode, worker, worker['invocation'], report['publication'])
    except (ValueError, KeyError, TypeError, OSError) as exc:
        report['delivery'] = {'state': 'unknown', 'issue': issue(exc)}
    jobs = worker['jobs']
    required = mode == 'execute' and (req['operation'] in delivery.READS or 'delivery' in req)
    if required:
        verify_job = jobs.get('result' if 'delivery' in req else 'request', {})
        report['delivery']['verification'] = step_evidence(verify_job, VERIFY_STEP)
        ack = step_evidence(jobs.get('acknowledge', {}), ACK_STEP)
        report['delivery']['acknowledgment'] = ('open' if ack == 'confirmed'
                                               and report['request_ref']['state'] != 'absent' else ack)
    if worker['status'] != 'completed':
        return 'worker_running' if worker['status'] == 'in_progress' else 'worker_pending'
    if failed:
        return failed
    if jobs.get('worker', {}).get('conclusion') == 'failure':
        return 'writer_failed'
    if required and jobs.get('acknowledge', {}).get('conclusion') == 'failure':
        steps = [step['name'] for step in jobs['acknowledge'].get('steps', []) if step['conclusion'] == 'failure']
        report['failure'] = {'job': 'acknowledge', 'steps': steps,
                             'phase': 'acknowledgment' if steps == [ACK_STEP] else 'unknown'}
        return 'acknowledgment_failed'
    if worker['conclusion'] != 'success':
        return 'worker_failed'
    if (worker['current_trigger']['status'], worker['current_trigger']['conclusion']) != ('completed', 'success'):
        return 'superseded_attempt'
    if report['request_ref']['state'] != 'absent':
        return 'acknowledgment_open'
    pub = report['publication']
    if pub.get('publisher') == 'open':
        return 'publisher_open'
    if pub['state'] == 'published' and pub['publisher'] != 'clear':
        return 'publisher_unknown'
    acknowledged = (jobs.get('acknowledge', {}).get('conclusion') == 'success'
                    or jobs.get('worker', {}).get('acknowledged', False))
    if not acknowledged:
        return 'acknowledgment_unverified'
    if not required:
        return 'completed' if report['delivery']['state'] == 'not_required' else 'delivery_open'
    if report['delivery']['state'] == 'unknown':
        return 'delivery_binding_unknown'
    if (report['delivery']['state'] != 'found' or report['delivery']['verification'] != 'confirmed'
            or report['delivery']['acknowledgment'] != 'confirmed'):
        return 'delivery_open'
    try:
        confirm_delivery_sources(get, req, report, worker)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        report['delivery']['source_issue'] = issue(exc)
        return 'delivery_binding_unknown'
    report['delivery']['state'] = 'available'
    return 'completed'


def next_step(report):
    publication_state = report['publication']
    state = report['state']
    if state == 'unknown':
        return 'Check access or completeness and read the bound sources again before deciding whether to continue.'
    if report['validation']['state'] == 'invalid':
        return 'Correct the indicated input against the current contract before any new submission.'
    if state in ('trigger_not_visible', 'worker_not_visible', 'trigger_pending', 'worker_running',
                 'worker_pending', 'superseded_attempt', 'unverified_worker', 'ambiguous'):
        return 'Read the exact ref and runs again after visibility or attempt state changes.'
    if state == 'delivery_binding_unknown' or report['delivery'].get('issue'):
        return 'Check access and the exact delivery binding before deciding whether to continue.'
    if publication_state['state'] == 'different_generation':
        return 'Read the new work generation and verify ownership before deciding whether to continue.'
    worker = report.get('current_worker')
    if state == 'blocked_before_computation' and worker and worker['block'] == 'main_changed':
        return 'Check the original and current Main, tools and work bindings. This request is stale for execution.'
    if (worker and worker['block'] == 'request_changed') or report['request_ref']['state'] == 'different':
        return 'Read the exact request ref and current attempt before deciding how to continue.'
    if state == 'completed' and report['delivery']['state'] == 'available':
        return 'Open the existing artifact with the bound original reader and its fresh readbacks.'
    if publication_state['state'] == 'published':
        if publication_state['publisher'] == 'open':
            return 'Have the original publisher verify its private ownership and finish the bound transaction.'
        if publication_state['publisher'] != 'clear':
            return 'Verify the bound release and publisher state before using the published successor.'
        if state in ('delivery_failed', 'worker_failed') or (
                state == 'delivery_open' and report['delivery']['state'] in ('expired', 'open')
                and report['delivery'].get('verification') == 'confirmed'
                and report['delivery'].get('acknowledgment') == 'confirmed'):
            return 'Use a read-only Inspect of the confirmed successor after checking current bindings.'
    if state == 'completed':
        return 'Read the confirmed result of the current attempt.'
    return 'Read the current attempt and work ref to verify the outcome before any further operation.'


def request_status(ref, commit, *, trigger=None, worker=None, get=None):
    """One read-only snapshot of a published or previously published request."""
    remote.request_name(ref)
    check_commit(commit)
    return snapshot(ref, commit, None, trigger=trigger, worker=worker, get=get)


def snapshot(ref, commit, prepared, *, trigger, worker, get):
    get = get if get is not None else pw.api
    if trigger is not None:
        remote.public_id(trigger)
    if worker is not None:
        remote.public_id(worker)
    report = {'repository': pw.REPO, 'request_ref': {'ref': ref, 'state': 'unknown', 'url': None},
              'request_commit': None, 'observed_commit': commit, 'origin': None, 'main': None, 'validation': {'state': 'unknown'},
              'publication': {'state': 'unknown'}, 'actions': None, 'delivery': {'state': 'unknown'},
              'state': 'unknown', 'issue': None, 'next': None}
    stage = 'repository'
    try:
        rid = repository(get)
        stage = 'ref_readback'
        actual = ref_head(get, ref)
        report['request_ref'].update(state='absent' if actual is None else 'present' if commit in (None, actual)
                                     else 'different', head=actual,
                                     url=f'https://github.com/{pw.REPO}/tree/{remote.request_name(ref)}' if actual else None)
        report['main'] = ref_head(get, 'refs/heads/main')
        require(report['main'], 'Main ref unavailable')
        if prepared and commit not in (None, actual) and actual is not None:
            report.update(state='different_binding', next='Verify the ref occupant before any further action.')
            return report
        source = commit or actual
        if source:
            stage = 'request_origin'
            value, tree = remote.historical_request(ref, source, get=get)
            if prepared:
                require(value == prepared['envelope'], 'Ref or commit contains a different envelope')
            report['request_commit'] = source
            report['origin'] = {'main': value['request']['main'], 'tree': tree,
                                'url': f'https://github.com/{pw.REPO}/commit/{source}'}
        else:
            value = prepared['envelope']
        req, mode = value['request'], value['mode']
        try:
            remote.prepare_request(req, mode)
            report['validation'] = {'state': 'valid'}
            report['bindings'] = {'operation': req['operation'], 'mode': mode, 'tools': req['tools'],
                                  'main': req['main'], 'expected_work': req['expected'],
                                  'record_sha256': req['record_sha256'], 'request_digest': remote.digest(req)}
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            report['validation'] = {'state': 'invalid', 'message': str(exc) if isinstance(exc, ValueError)
                                    else 'Invalid request field type or shape'}
        if prepared:
            report['submission'] = ('matching_request' if actual else 'commit_without_ref' if source else 'ref_absent')
        stage = 'work_readback'
        work = ref_head(get, 'refs/heads/content/pw/' + req['job'])
        valid = report['validation']['state'] == 'valid'
        if valid:
            report['publication'] = publication(get, req, work)
            if work:
                report['publication']['url'] = f'https://github.com/{pw.REPO}/blob/{work}/{current.path(req["job"])}'
        stage = 'actions'
        report['actions'] = actions(get, rid, ref, source, trigger=trigger, worker=worker)
        report['state'] = (progress(report['actions'], report, get, req, source, mode)
                           if source else 'ref_absent')
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        report['issue'] = {'phase': stage, **issue(exc)}
        if (stage == 'request_origin' and prepared and isinstance(exc, ValueError)
                and not isinstance(exc, (github_rest.Failure, Incomplete))):
            report['state'] = 'different_binding'
            report['request_ref']['state'] = 'different' if actual else 'absent'
    report['next'] = next_step(report)
    return report


def caller_observation(value):
    keys = {'class', 'last_confirmed_phase', 'operation', 'message', 'observed_at',
            'http_status', 'error_code', 'request_id', 'unpublished_approvals'}
    if value is None:
        return dict.fromkeys(keys)
    exact_keys(value, keys)
    require(value['class'] in FAILURES and value['last_confirmed_phase'] in (None, *PHASES),
            'Invalid caller observation or last confirmed phase')
    for key, limit in (('operation', 128), ('observed_at', 40), ('message', 2048),
                       ('error_code', 128), ('request_id', 128)):
        field = value[key]
        require(field is None or isinstance(field, str) and len(field) <= limit and field.isprintable(),
                'Invalid or non-redacted observation field: ' + key)
        if field:
            require(not re.search(r'(?i)gh[pousr]_|github_pat_|authorization\s*:|bearer\s+|private key', field),
                    'Remove credentials from the caller observation')
    require(value['class'] != 'platform_blocked' or value['message'], 'Expected the explicit external block message')
    code = value['http_status']
    require(code is None or type(code) is int and 100 <= code <= 599, 'Invalid observed HTTP status')
    scopes = value['unpublished_approvals']
    require(scopes is None or isinstance(scopes, list) and len(scopes) <= 8 and all(
        scope in ('motif', 'parameters', 'raster', 'background', 'final', 'integration') for scope in scopes),
        'Expected actually declared but unpublished approval scopes')
    return value


def diagnose_request(req, mode, *, commit=None, observation=None, trigger=None, worker=None, get=None):
    """Read the deterministic ref after an interrupted submission, with or without a known commit."""
    prepared = remote.prepare_request(req, mode)
    if commit is not None:
        check_commit(commit)
    observed = caller_observation(observation)
    result = snapshot(prepared['ref'], commit, prepared, trigger=trigger, worker=worker, get=get)
    result['observation'] = observed
    if observed['class'] == 'platform_blocked':
        result['next'] = ('Stop the affected operation. Preserve the confirmed record and declared approvals. '
                          'Clarify the external block with the platform provider before any further write.')
    elif result['state'] == 'different_binding':
        result['next'] = 'Verify the different binding before any further operation.'
    elif result.get('submission') in ('commit_without_ref', 'ref_absent'):
        result['next'] = ('Read back the exact ref and bound record before further action. Ref absence leaves '
                          'unreferenced Git objects and earlier run outcomes open.')
    return result
