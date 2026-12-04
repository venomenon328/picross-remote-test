"""Transfer a checked, pre-publication draft between attempts of its Main worker."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zipfile import ZipFile

from . import production_git_workspace as ws, production_remote_delivery as delivery, publish_git as git, work_publish as pw
from .production_workspace.sources import GitSource, check_commit
from .puzzle_production import authoring_package as ap, catalog_io as io, current_authoring as current, current_content as content, current_delivery
from .puzzle_production.authoring_package import require
from .puzzle_production.contract import digest, exact_keys


UPLOAD_STEP = 'Retain checked draft after acquisition timeout'
PAUSE_STEP = 'Pause until the bound worker is retried'
FORMAT = 'pw-remote-timeout-v1'


class Checkpoint:
    def __init__(self, root, req, source, run, attempt, *, execution=None, mark_required=lambda: None):
        self.root = root
        self.req = req
        self.binding = {'request': digest(req), 'commit': check_commit(source), 'run': run, 'main': req['main'],
                        'repository_id': delivery.REPOSITORIES[req['repository']], 'operation': 'timeout'}
        self.execution = execution
        self.attempt = attempt
        self.mark_required = mark_required

    def context(self, attempt):
        return {**self.binding, 'attempt': attempt}

    def previous(self):
        """Require positive evidence before computing again on a fresh runner."""
        from .production_remote_inspect import download_uploaded
        from .production_remote_reader import PUBLISH_STEP
        run = self.binding['run']
        for attempt in range(self.attempt - 1, 0, -1):
            jobs = pw.api(f'actions/runs/{run}/attempts/{attempt}/jobs?per_page=100')
            require(jobs['total_count'] == len(jobs['jobs']), 'Incomplete prior worker job list')
            workers = [j for j in jobs['jobs'] if j['name'] == 'worker']
            if not workers:
                continue  # Only other jobs may have been rerun.
            worker, = workers
            require(worker['run_id'] == run and worker['head_sha'] == (self.execution.invocation['execution'] if self.execution else self.req['main']), 'Foreign prior worker')
            if self.execution:
                require(worker['run_attempt'] == attempt, 'Different checkpoint worker attempt')
            require(worker['status'] == 'completed', 'Previous worker has no terminal state')
            if worker['conclusion'] == 'skipped':
                continue
            steps = {s['name']: s for s in worker['steps']}
            require(UPLOAD_STEP in steps and PAUSE_STEP in steps, 'Incomplete timeout steps of prior worker')
            upload = steps[UPLOAD_STEP]
            if upload['conclusion'] == steps[PAUSE_STEP]['conclusion'] == 'skipped':
                step = steps.get(PUBLISH_STEP)
                require(step and step['status'] == 'completed' and step['conclusion'] == 'skipped',
                        'Prior worker mutation outcome unresolved. Preserve the request and its original private owner; '
                        'verify work, product, release and claim before continuing.')
                continue
            require(upload['conclusion'] == 'success',
                    'Timeout draft transfer unconfirmed. Preserve the request and inspect the original attempt.')
            ctx = self.context(attempt)
            if self.execution:
                ctx['tool_commit'] = self.execution.invocation['execution']
            name = delivery.artifact_name(ctx)
            rows = pw.api(f'actions/runs/{run}/artifacts?name={name}')
            require(rows['total_count'] == len(rows['artifacts']) == 1, 'Required timeout draft missing or expired')
            row, = rows['artifacts']
            delivery.metadata(row, ctx, row['id'], datetime.now(timezone.utc))
            created = delivery.expiry(row['created_at'])
            require(delivery.expiry(upload['started_at']) <= created < delivery.expiry(upload['completed_at']) + timedelta(seconds=1),
                    'Timeout artifact belongs to a different upload step')
            require(row['size_in_bytes'] <= ap.MAX_TOTAL + 4 * current.LIMIT, 'Timeout archive too large')
            archive = io.safe(self.root, 'pw-timeout-input.zip')
            download_uploaded(row['id'], archive, size=row['size_in_bytes'])
            require(io.file_hash(self.root, archive.name, row['size_in_bytes']) == row['digest'][7:],
                    'Timeout archive digest differs')
            if self.execution:
                from .production_remote_status import pages
                job_id = worker['id']
                require(worker['check_run_url'] == f'https://api.github.com/repos/{pw.REPO}/check-runs/{job_id}',
                        'Different checkpoint check run')
                notes = pages(pw.api, f'check-runs/{job_id}/annotations')
                prefix = 'PW-Execution: '
                phases = [io.json_bytes(note['message'][len(prefix):].encode(), 4096)
                          for note in notes if note['message'].startswith(prefix)]
                ctx['publication_proofs'] = [phase['binding'] for phase in phases if phase['phase'] == 'publication']
                require(ctx['publication_proofs'], 'No independently observed checkpoint publication phase')
            return archive, ctx
        return None

    def save(self, data, intent, release):
        req, job = self.req, self.req['job']
        state = ws.gitdir(data)
        expected = req['expected']
        basis = req['main']
        if self.execution:
            from .production_remote import validate_private_intent
            validate_private_intent(intent, req, self.execution)
            basis = intent['main']
        else:
            require(intent == {'id': digest(req), 'main': basis, 'product': intent['product']}, 'Different legacy intent')
        require(io.json_bytes(io.read(state, 'pw-remote-intent.json', 4096), 4096) == intent,
                'Different private timeout intent')
        require(ws.git(data, 'rev-parse', 'HEAD') == expected and
                ws.git(data, 'write-tree') == ws.git(data, 'rev-parse', expected + '^{tree}') and
                git.remote_head(data, 'refs/heads/content/pw/' + job) == expected and
                not pw.pending_claim(state, job) and
                not io.safe(state, 'pw-local-asset-' + job + '.json').exists(), 'Unresolved publication requires its private owner')
        raw = io.read(data, current.path(job), current.LIMIT)
        journal = pw.previous_operation(data, job, expected)
        if journal:
            require(journal['target'] is None and journal['confirmed'] is False and journal['parent'] == expected and
                    journal['draft'] == io.checksum(raw) and journal['index'] == io.file_hash(data, current.INDEX, 8 * current.LIMIT),
                    'Only an unpublished, pre-mutation draft can be transferred')
        ws.check_work(data, job)
        before = predecessor(data, req)
        require(release_digest(data, before, job) == release, 'Release changed before timeout transfer')
        draft = current.validate(io.json_bytes(raw, current.LIMIT))
        require(draft['puzzle_id'] == job and draft['format'] not in current.PUBLISHED_FORMATS and
                current.encoded(draft) == raw, 'Expected canonical local timeout draft')
        current.check_transition(before, draft)
        ctx = self.context(self.attempt)
        if self.execution:
            ctx.update(tool_commit=self.execution.invocation['execution'], execution_binding=self.execution.proof(basis))
        target = io.safe(self.root, 'pw-timeout-output')
        target.mkdir(mode=0o700)
        total = 0
        members = set()
        def put(name, payload):
            nonlocal total
            if name not in members:
                members.add(name)
                require(len(members) <= ap.MAX_FILES, 'Too many timeout members')
                total += len(payload)
                require(total <= ap.MAX_TOTAL, 'Timeout draft exceeds the package budget')
                current._create(target, name, payload)
        put('record.json', raw)
        retained = {r['sha256'] for r in current.references(before) if current.own(job, r['file'])}
        for name, ref in changed_originals(job, before, draft).items():
            if ref['sha256'] in retained:
                continue
            payload = io.read(data, name, ap.MAX_FILE)
            require(io.checksum(payload) == ref['sha256'] and len(payload) == ref['bytes'], 'Changed draft original')
            put(ref['sha256'], payload)
        product = None
        require((intent['product'] is not None) == (req['operation'] == 'step5'), 'Unbound timeout product')
        if intent['product']:
            product = save_product(data, req, draft, intent['product'], put, basis=basis)
        meta = {'format': 'pw-remote-timeout-v3' if self.execution else checkpoint_format(before), 'context': ctx, 'record': io.checksum(raw), 'product': product,
                'release': release}
        put('binding.json', current.encoded(meta))
        return delivery.artifact_name(ctx)

    def restore(self, source, data, paths, hydrated):
        archive, ctx = source
        ctx = dict(ctx)
        proofs = ctx.pop('publication_proofs', []) if self.execution else []
        req, job = self.req, self.req['job']
        expected_context = self.context(ctx['attempt'])
        if self.execution:
            expected_context['tool_commit'] = self.execution.invocation['execution']
        require(ctx == expected_context and ctx['attempt'] < self.attempt, 'Foreign timeout attempt')
        before = predecessor(data, req)
        require(hydrated == pw.local_record(before), 'Fresh worker predecessor differs')
        with ZipFile(archive) as z:
            infos = z.infolist()
            names = {i.filename for i in infos}
            require(len(names) == len(infos) <= ap.MAX_FILES and sum(i.file_size for i in infos) <= ap.MAX_TOTAL and
                    all(not i.is_dir() and i.file_size <= ap.MAX_FILE for i in infos), 'Invalid timeout archive inventory')
            members = {}
            def get(name, limit):
                require(name in names and z.getinfo(name).file_size <= limit, 'Missing or oversized timeout entry')
                if name not in members:
                    members[name] = z.read(name)
                return members[name]
            meta = exact_keys(io.json_bytes(get('binding.json', current.LIMIT), current.LIMIT),
                              {'format', 'context', 'record', 'product', 'release'})
            raw = get('record.json', current.LIMIT)
            basis = req['main']
            if self.execution:
                from .production_remote_reader import execution_binding
                proof = meta['context']['execution_binding']
                basis = proof['basis']
                inv = {**self.execution.invocation, 'worker_attempt': ctx['attempt']}
                require(proof in proofs and proof == execution_binding(req, inv['ref'], inv['commit'], inv, basis),
                        'Foreign checkpoint execution')
                protected = {r['file'] for r in current.references(before)} | {current.path(job)}
                self.execution.history.compatible(req, inv['execution'], basis, protected)
                self.execution.history.introduced(basis, self.execution.check())
                ctx = {**ctx, 'execution_binding': proof}
            version = 'pw-remote-timeout-v3' if self.execution else checkpoint_format(before)
            require(meta['format'] == version and meta['context'] == ctx and meta['release'] == release_digest(data, before, job) and
                    io.checksum(raw) == meta['record'],
                    'Timeout draft binding differs')
            draft = current.validate(io.json_bytes(raw, current.LIMIT))
            require(draft['puzzle_id'] == job and draft['format'] not in current.PUBLISHED_FORMATS and
                    current.encoded(draft) == raw, 'Foreign or noncanonical timeout draft')
            current.check_transition(before, draft)
            files = {}
            retained = {r['sha256']: r['file'] for r in current.references(hydrated) if current.own(job, r['file'])}
            for name, ref in changed_originals(job, before, draft).items():
                old_name = retained.get(ref['sha256'])
                payload = io.read(data, old_name, ref['bytes']) if old_name else get(ref['sha256'], ref['bytes'])
                require(len(payload) == ref['bytes'] and io.checksum(payload) == ref['sha256'], 'Different draft bytes')
                files[name] = payload
            require((meta['product'] is not None) == (req['operation'] == 'step5'), 'Unexpected timeout product')
            product = restore_product(paths, req, draft, meta['product'], get, basis=basis) if meta['product'] is not None else None
            require(members.keys() == names, 'Unexpected timeout archive entries')
        if product is not None:
            tree = Path(paths['integration'])
            require(ws.git(tree, 'rev-parse', 'HEAD') == paths['main'] and not ws.changes(tree), 'Changed restore target')
            ws.git(tree, 'reset', '--keep', product)
        # Fresh, request-private worktree. Only remove a superseded, verified predecessor original.
        wanted = {r['file'] for r in current.references(draft)}
        for ref in current.references(hydrated):
            name = ref['file']
            if current.own(job, name) and name not in wanted:
                existing = io.read(data, name, ap.MAX_FILE, missing=True)
                if existing is not None:
                    require(io.checksum(existing) == ref['sha256'], 'Superseded original differs')
                    io.safe(data, name).unlink()
        for name, payload in files.items():
            current._atomic(data, name, payload)
        current._atomic(data, current.path(job), raw)
        ws.check_work(data, job)
        if product and basis != paths['main']:
            from .production_remote_steps import reproject
            product = reproject(req, data, paths, product, paths['main'])
        return product


def predecessor(data, req):
    raw = GitSource(data).read(req['expected'], current.path(req['job']), current.LIMIT)
    require(io.checksum(raw) == req['record_sha256'], 'Different timeout predecessor')
    return pw.bound_record(raw, req['job'])


def checkpoint_format(record):
    return 'pw-remote-timeout-v2' if record['format'] == current.findings.PUBLISHED_V4 else FORMAT


def release_digest(data, before, job):
    binding = before['work_release']
    origin = pw.work_refs.asset_role(binding)
    row = pw.owned_release(pw.asset_api(origin, 'releases/' + str(binding['id'])), job)
    require(row['id'] == binding['id'] and row['target_commitish'] == binding['anchor'] ==
            pw.asset_head(data, 'refs/tags/work-prod-' + job, origin), 'Different timeout release generation')
    return digest(pw.release_signature(row, origin))


def changed_originals(job, before, draft):
    old = {r['file']: r['sha256'] for r in current.references(before)}
    return {r['file']: r for r in current.references(draft)
            if current.own(job, r['file']) and old.get(r['file']) != r['sha256']}


def product_paths(draft):
    return {n for n, ref in draft['integration']['result']['files'].items() if ref} | {content.RUNTIME, '.ci/package.json'}


def save_product(data, req, draft, oid, put, *, basis=None):
    basis = basis or req['main']
    ws.check_product(data, req['job'], oid)
    require(req['operation'] == 'step5' and draft['integration']['commit'] == oid and
            ws.git(data, 'show', '-s', '--format=%P', oid) == basis and
            ws.git(data, 'show', '-s', '--format=%B', oid) == 'Integrate ' + req['job'] + '\n\nPW-Remote: ' + digest(req),
            'Different prepared product commit')
    changed = git.git(data, 'diff', '--name-only', '--no-renames', '-z', basis, oid).split(b'\0')[:-1]
    allowed = product_paths(draft)
    source = GitSource(data)
    require(current_delivery.from_source(source, oid, req['job']) == draft['integration']['result'],
            'Prepared product differs from the completed draft')
    rows = {}
    for path in changed:
        name = path.decode()
        require(name in allowed and git.git(data, 'ls-tree', oid, '--', name).startswith(b'100644 blob '),
                'Unbound product file in timeout draft')
        if name == '.ci/package.json':
            from .production_remote_steps import package
            payload = current.encoded(package(req))
            require(git.git(data, 'hash-object', '--stdin', data=payload).decode().strip() ==
                    ws.git(data, 'rev-parse', oid + ':' + name), 'Foreign product package plan')
        else:
            payload = source.read(oid, name, ap.MAX_FILE)
        rows[name] = io.checksum(payload)
        put(rows[name], payload)
    commit = git.git(data, 'cat-file', 'commit', oid)
    put('product.commit', commit)
    return rows


def restore_product(paths, req, draft, rows, get, *, basis=None):
    basis = basis or req['main']
    product = Path(paths['integration'])
    oid = check_commit(draft['integration']['commit'])
    require(req['operation'] == 'step5' and isinstance(rows, dict) and rows.keys() <= product_paths(draft) and
            ws.git(product, 'rev-parse', 'HEAD') == paths['main'] and not ws.changes(product), 'Foreign product basis')
    files = {}
    for name, checksum in rows.items():
        payload = get(ap.sha(checksum), ap.MAX_FILE)
        require(io.checksum(payload) == checksum, 'Product blob differs')
        files[ap.relative(name)] = payload
    commit = get('product.commit', 16384)
    require(git.git(product, 'hash-object', '-t', 'commit', '--stdin', data=commit).decode().strip() == oid,
            'Product commit differs')
    tree_commit = pw.metadata_commit(product, basis, files, 'Verify timeout product tree')
    git.git(product, 'hash-object', '-w', '-t', 'commit', '--stdin', data=commit)
    require(ws.git(product, 'rev-parse', tree_commit + '^{tree}') == ws.git(product, 'rev-parse', oid + '^{tree}') and
            ws.git(product, 'show', '-s', '--format=%P', oid) == basis and
            ws.git(product, 'show', '-s', '--format=%B', oid) == 'Integrate ' + req['job'] + '\n\nPW-Remote: ' + digest(req),
            'Product tree, parent or request differs')
    return oid
