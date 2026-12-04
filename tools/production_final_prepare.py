"""Write-ahead state for the installed writer's unpublished first integration."""
import tempfile
from pathlib import Path

from . import production_git_workspace as ws, production_remote_steps as steps
from . import production_worktree_publish as publication, publish_git as git, work_publish as pw, work_refs
from . import production_recovery as recovery
from .production_workspace.sources import GitSource
from .puzzle_production import current_delivery
from .puzzle_production import catalog_integration, catalog_io as io, current_authoring as current
from .puzzle_production.authoring_package import require
from .puzzle_production.contract import digest

STAGE = 'pw-local-final-preparation-v1.json'


def layout(root, req):
    base, db = ws.store_for(root, pw.REPO)
    data = io.safe(base, 'job-' + req['job'])
    if data.exists():
        owner = ws.read_binding(data)
        require(owner and owner['role'] == 'job' and owner['job'] == req['job'] and owner['branch'] is None
                and Path(owner['store']) == db, 'Fremder Arbeitsbaum für die Schlussvorbereitung.')
    return base, db, data


def writer(root, req):
    _, db = ws.store_for(root, pw.REPO)
    return ws.job_writer(db, req['job'])


def saved(data, req):
    if not data.exists():
        return None
    raw = io.read(ws.gitdir(data), STAGE, 8 * current.LIMIT, missing=True)
    if raw is None:
        return None
    value = io.json_bytes(raw, 8 * current.LIMIT)
    require(value['request'] == digest(req) and value['expected'] == req['expected'] and value['main'] == req['main'],
            'Fremde private Schlussvorbereitung.')
    return value


def store(data, value):
    current._atomic(ws.gitdir(data), STAGE, current.encoded(value))


def predecessor(req):
    raw = pw.remote_record(req['expected'], req['job'])
    require(io.checksum(raw) == req['record_sha256'], 'Quellrecord der Schlussentscheidung verändert.')
    return pw.local_record(pw.bound_record(raw, req['job']))


def approval(req, before):
    return dict(format=current.REQUEST, record=steps.final_decisions(req, before),
                expected=io.checksum(current.encoded(before)), files=[])


def contents(record):
    return {k: v for k, v in record.items() if k != 'qualification'}


def adopt(base, db, data, req, before):
    """Recognize the prior writer's clean committed product even before its private intent."""
    job = req['job']
    legacy = io.safe(base, 'integration-' + job)
    if not data.exists() or not legacy.exists() or ws.git(data, 'rev-parse', 'HEAD') != req['expected']:
        return None
    private = ws.gitdir(data)
    raw = io.read(data, current.path(job), current.LIMIT)
    local = current.validate(io.json_bytes(raw, current.LIMIT))
    if local['format'] in current.PUBLISHED_FORMATS:
        return None
    approved = current.compact(approval(req, before)['record'])
    product = ws.git(legacy, 'rev-parse', 'HEAD')
    message = 'Integrate ' + job + '\n\nPW-Remote: ' + digest(req)
    if (product != req['main'] and ws.git(db, 'show', '-s', '--format=%B', product) != message
            and raw == current.encoded(before) and not (private / publication.JOURNAL).exists()):
        return None
    state = dict(request=digest(req), expected=req['expected'], main=req['main'], product=None, completion=None)
    if product == req['main']:
        # The old worktree may contain a partially applied transaction. Preserve it.
        # Only the independently hydrated, exact decision is reused in the detached target.
        require(contents(local) in (contents(before), contents(approved)), 'Fremder lokaler Arbeitsstand.')
        if contents(local) == contents(before):
            return None
    else:
        ws.check_product(data, job, product)
        require(ws.git(db, 'show', '-s', '--format=%B', product) == message,
                'Fremder lokaler Produktcommit.')
        recovery.product_diff(db, job, req['main'], product)
        state['product'] = product
        if local['state'] == 'registered':
            result = current_delivery.from_source(GitSource(db), product, job)
            completed = dict(approved, state='registered', blockers=[], integration=dict(commit=product, result=result))
            require(contents(local) == contents(completed), 'Fremde lokale Completion.')
            state['completion'] = dict(format=current.REQUEST, record=local, expected=io.checksum(raw), files=[])
        else:
            require(contents(local) == contents(approved), 'Fremde lokale Freigabe.')
    ws.check_work(data, job)
    checked = current.Checked(local, lambda n, limit: io.read(data, n, limit))
    require(local['qualification']['facts'] == checked.facts, 'Fremde lokale Qualifikation.')
    intent = io.read(private, 'pw-remote-intent.json', 4096, missing=True)
    if intent:
        require(io.json_bytes(intent, 4096) == dict(id=digest(req), main=req['main'], product=product),
                'Fremde lokale Publikationsabsicht.')
    store(data, state)
    return state


def prepare(root, req, auth, token, check):
    job, main = req['job'], req['main']
    base, db, data = layout(root, req)
    state = saved(data, req)
    before = predecessor(req)
    name = current.path(job)
    if state is None:
        with ws.job_writer(db, req['job']):
            state = adopt(base, db, data, req, before)
    if state is None:
        ws.prepare(root, job, main, main, req['expected'])
        pw.resume(data, job, req['expected'], auth=auth, token=token)
        require(io.read(data, name, current.LIMIT) == current.encoded(before), 'Fremder lokaler Arbeitsstand.')
        state = dict(request=digest(req), expected=req['expected'], main=main, product=None, completion=None)
        store(data, state)
    require(ws.git(data, 'rev-parse', 'HEAD') == req['expected'], 'Lokaler Arbeitshead verändert.')
    check()
    with tempfile.TemporaryDirectory(dir=base / 'tmp') as tmp:
        if state['completion'] is None:
            current.build(approval(req, before), Path(tmp), data)
            output = Path(tmp) / 'export'
            incoming = current.prepare_input(data, name, output)
            if state['product'] is None:
                with ws.job_writer(db, req['job']):
                    check()
                    clean = ws.recovery_target(base, db, job, main)
                    operation = catalog_integration.Registration(incoming)
                    plan = operation.run(clean)
                    require(plan['status'] == 'planned', 'Erstregistrierung nicht mehr frei.')
                    def commit_files(changes):
                        require(set(changes) == {r['path'] for r in plan['changes']}, 'Lieferplan verändert.')
                        files = {**changes, '.ci/package.json': current.encoded(steps.package(req))}
                        candidate = pw.metadata_commit(db, main, files, 'Integrate ' + job + '\n\nPW-Remote: ' + digest(req))
                        steps.verify_delivery(db, job, main, candidate, {p: io.checksum(v) for p, v in files.items()})
                        return candidate
                    result = operation.run(clean, apply=True, commit_files=commit_files)
                    state['product'] = result['commit']
                    store(data, state)
            def verify(tree, identity, commit):
                require(tree == data and identity == job and saved(data, req)['product'] == commit and
                        ws.git(db, 'show', '-s', '--format=%P', commit) == main and
                        ws.git(db, 'show', '-s', '--format=%B', commit) == 'Integrate ' + job + '\n\nPW-Remote: ' + digest(req),
                        'Ungebundener lokaler Produktcommit.')
            def before_build(request):
                state['completion'] = request
                store(data, state)
            current.complete(data, name, state['product'], current_input=output,
                             verify_product=verify, before_build=before_build)
        else:
            pending = io.read(data, f'content/authoring/{job}/.current-operation.json', 20*current.LIMIT, missing=True)
            if pending or not (ws.gitdir(data) / publication.JOURNAL).exists():
                current.build(state['completion'], data, data)
    check()
    return data, dict(id=digest(req), main=main, product=state['product'])


def finish_pair(root, req, main, work, product):
    """Finish only this writer's local half after an independently confirmed atomic push."""
    base, db, data = layout(root, req)
    if not data.exists():
        return
    with ws.job_writer(db, req['job']):
        stage = saved(data, req)
        private = ws.gitdir(data)
        if (private / publication.JOURNAL).exists():
            op = publication.Publication(data, req['job'], req['expected'], main, work)
            require(op.target == work and git.remote_head(db, 'refs/heads/content/integrate-' + req['job']) == product,
                    'Publizierte Generation weicht vom privaten Auftrag ab.')
            if stage:
                require(stage['product'] == product, 'Anderer Produkthead im lokalen Journal.')
            if not op.value['confirmed']:
                git.git(db, 'fetch', '--no-tags', '--', git.REMOTE, main)
                owner = dict(operation='publish', job=req['job'], expected=req['expected'], draft=op.value['draft'])
                generation = pw.bound_record(pw.remote_record(req['expected'], owner['job']), owner['job'])['work_release']
                with pw.production_writer(data, main, owner, generation, request=digest(req), product=product):
                    pw.finish_pushed_request(op, main, remote_request=True)
            op.finish(work)
        if stage:
            require(stage['product'] == product and ws.git(data, 'rev-parse', 'HEAD') == work,
                    'Lokale Completion nicht bestätigt.')
            (private / STAGE).unlink()


def rebind(root, req, main):
    """Release only provably unpublished preparation on the exact originating generation."""
    base, db, data = layout(root, req)
    job = req['job']
    def check():
        require(git.remote_head(db, 'refs/heads/main') == main and
                git.remote_head(db, 'refs/heads/content/pw/' + job) == req['expected'] and
                git.remote_head(db, 'refs/heads/content/integrate-' + job) is None,
                'Publikationsausgang nicht eindeutig. Erneut zurücklesen.')
    check()
    git.git(db, 'fetch', '--no-tags', '--', git.REMOTE, req['main'], main)
    ws.git(db, 'merge-base', '--is-ancestor', req['main'], main)
    before = predecessor(req)
    stage = saved(data, req)
    if not stage:
        with ws.job_writer(db, req['job']):
            if data.exists():
                private = ws.gitdir(data)
                pending = (publication.JOURNAL, pw.CATALOG_OWNER, pw.job_claim_file(job), 'pw-local-asset-' + job + '.json')
                if (io.read(data, current.path(job), current.LIMIT) == current.encoded(before)
                        and not any((private / path).exists() for path in pending)):
                    check()
                    return
            stage = adopt(base, db, data, req, before)
        if not stage:
            check()
            return
    private = ws.gitdir(data)
    approved = approval(req, before)
    builder = io.read(data, f'content/authoring/{job}/.current-operation.json', 20*current.LIMIT, missing=True)
    if builder:
        pending = io.json_bytes(builder, 20*current.LIMIT)
        request = stage['completion'] or approved
        require(pending['request_sha256'] == digest({**request, 'record':current.compact(request['record'])}), 'Fremde lokale Bauoperation.')
        current.build(request, data, data)
    with ws.job_writer(db, req['job']):
        check()
        require(saved(data, req) == stage and ws.git(data, 'rev-parse', 'HEAD') == req['expected'],
                'Lokale Vorbereitung verändert.')
        ws.check_work(data, job)
        raw = io.read(data, current.path(job), current.LIMIT)
        actual = io.json_bytes(raw, current.LIMIT)
        permitted = [before, current.compact(approved['record'])]
        if stage['completion']:
            permitted.append(stage['completion']['record'])
        require(any(contents(actual) == contents(v) for v in permitted), 'Ungesicherte fremde Recordänderung.')
        if raw != current.encoded(before):
            checked = current.Checked(actual, lambda n, limit: io.read(data, n, limit))
            require(actual['qualification']['facts'] == checked.facts, 'Ungesicherte fremde Qualifikation.')
        journal = private / publication.JOURNAL
        asset = 'pw-local-asset-' + job + '.json'
        if journal.exists() or pw.pending_claim(private, job) or (private / asset).exists():
            owner = dict(operation='publish', job=job, expected=req['expected'], draft=io.checksum(raw))
            generation = pw.bound_record(pw.remote_record(req['expected'], job), job)['work_release']
            with pw.production_writer(data, main, owner, generation, request=digest(req), product=stage['product']):
                check()
                if journal.exists():
                    op = publication.Publication(data, job, req['expected'], main, req['expected'])
                    require(not op.value['confirmed'] and op.value['draft'] == owner['draft'],
                            'Publikation bereits bestätigt.')
                asset_raw = io.read(private, asset, 8192, missing=True)
                if asset_raw:
                    prior = pw.bound_record(pw.remote_record(req['expected'], job), job)
                    origin = work_refs.asset_role(prior['work_release'])
                    require(origin is not None, 'Fremdes Assetjournal.')
                    pw.verify_asset_journal(asset_raw, pw.asset_journal_owner(origin, job, req['expected'],
                        current.compact(actual)), prior['work_release']['id'])
                    (private / asset).unlink()
                journal.unlink(missing_ok=True)
        check()
        require(io.read(data, current.path(job), current.LIMIT) == raw, 'Arbeitsrecord während Neubindung verändert.')
        current._atomic(data, current.path(job), current.encoded(before))
        (private / STAGE).unlink()
