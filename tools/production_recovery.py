"""Rebind a published Step 5 delivery without repeating authoring or asset publication."""
from copy import deepcopy

from . import ci_production_plan as plans, production_git_workspace as ws
from . import production_remote_pr as prs, production_remote_reader as reader
from . import publish_git as git, work_publish as pw, work_refs
from .production_workspace.sources import GitSource
from .puzzle_production import catalog_integration, catalog_io as io, current_authoring as current
from .puzzle_production import current_delivery
from .puzzle_production.authoring_package import require

JOURNAL = 'pw-step5-recovery.json'


def journal(state):
    raw = io.read(state, JOURNAL, 8192, missing=True)
    if raw is None:
        return None
    saved = io.json_bytes(raw, 8192)
    reader.closed(saved, {'format', 'request', 'expected', 'previous_product', 'main', 'work', 'head'},
                  'Unexpected recovery journal')
    require(saved['format'] == 'pw-recovery-journal-v1' and reader.DIGEST.fullmatch(saved['request'])
            and all(reader.SHA.fullmatch(saved[k]) for k in ('expected', 'previous_product', 'main', 'work', 'head')),
            'Invalid private recovery journal')
    return saved


def claim_owner(job, saved):
    return dict(operation='publish', job=job, expected=saved['expected'], draft=saved['request'],
                previous_product=saved['previous_product'], basis=saved['main'])


def owned_pair(saved, work, product):
    return (work, product) in ((saved['expected'], saved['previous_product']), (saved['work'], saved['head']))


def pair_originals(api, req, product):
    previous = reader.embedded_request(product)
    proof = {}
    if previous is None:
        # Legacy work commits used the process's Git identity and clock.
        # Only the independently observed publication identifies that exact OID.
        from . import production_remote_continuation as continuation
        main = product['parents'][0]['sha']
        generation = reader.owner(product, product['sha'], main)
        trigger, worker = continuation.locate(api, main, req['job'], generation, None)
        proof['worker'] = continuation.worker_originals(api, trigger, worker, continuation.original_log)
        proof['invocation'] = api('git/commits/' + proof['worker']['trigger']['head_sha'])
        proof['basis'] = api('git/commits/' + main)
        previous = reader.recovery_input(continuation.invocation(proof['invocation']))
    parent = api('git/commits/' + previous['expected'])
    tree = parent['tree']['sha']
    trees = []
    for component in current.path(req['job']).split('/'):
        page = api('git/trees/' + tree)
        require(page['sha'] == tree and page['truncated'] is False, 'Incomplete recovery work tree')
        entries = {row['path']: [row['mode'], row['sha']] for row in page['tree']}
        require(len(entries) == len(page['tree']) and component in entries, 'Missing recovery record path')
        trees.append(entries)
        tree = entries[component][1]
    return {**proof, 'parent': parent, 'trees': trees}


def predecessor_originals(api, req):
    def commit(oid):
        return api('git/commits/' + oid)
    options = req['input']
    origin = commit(options['origin_request'])
    require(len(origin['parents']) == 1, 'Expected one original invocation parent')
    product = commit(options['product'])
    require(len(product['parents']) == 1, 'Expected one published product parent')
    originals = dict(origin=origin, origin_main=commit(origin['parents'][0]['sha']),
                     work=commit(req['expected']), product=product)
    if reader.product_origin(product, req['job'])[0] is None and product['parents'][0]['sha'] != origin['parents'][0]['sha']:
        from . import production_remote_continuation as continuation
        from .production_remote_basis import History
        original_req = continuation.invocation(origin)
        parent = product['parents'][0]['sha']
        history = History(api)
        prepared = continuation.prepared_pair_originals(api, original_req, origin, originals['work'], product)
        if prepared:
            evidence, proof = prepared
            history.compatible(original_req, proof['execution'], parent, history.request_paths(original_req))
            originals['execution_origin'] = {'format': 'pw-recovery-origin/v2', 'candidate': evidence}
        else:
            trigger, worker = continuation.locate(api, parent, req['job'], reader.digest(original_req), None)
            evidence = continuation.worker_originals(api, trigger, worker, continuation.original_log)
            history.compatible(original_req, evidence['run']['head_sha'], parent, history.request_paths(original_req))
            originals['execution_origin'] = {'format': 'pw-recovery-origin/v1', 'worker': evidence}
    if reader.product_origin(product, req['job'])[0] is not None:
        originals['pair'] = pair_originals(api, req, product)
    return originals


def inspect(root, req, auth):
    from .production_remote import workflow
    expected, job, options = req['expected'], req['job'], req['input']
    identity = pw.api('')
    require(identity['id'] == reader.REPOSITORIES[req['repository']]
            and identity['full_name'] == req['repository'], 'Different recovery repository')
    snapshot = {}
    report = pw.observe(root, 'publish', job, expected, req['repository'], auth, publication_snapshot=snapshot)
    require(report['main'] == req['main'], 'Main advanced; bind a fresh recovery request')
    raw = pw.remote_record(expected, job)
    prior = pw.bound_record(raw, job)
    check_assets(prior, snapshot, job)
    require(io.checksum(raw) == req['record_sha256'] and prior['operation'] == 'production'
            and prior['test_only'] is work_refs.FIXTURE and prior.get('qualification')
            and all(current.qualification.documented(row) for row in prior['qualification']['facts'].values()),
            'Expected the qualified published production record')
    original = predecessor_originals(pw.api, req)
    marker = reader.recovery_predecessor(req, prior, original)
    work = report['work_head']
    branch = 'refs/heads/' + prs.product_branch(job)
    head = git.remote_head(root, branch)
    slot = prs.lookup(job)
    pr = pw.api('pulls/' + str(slot['number'])) if slot else None
    merged = bool(pr and pr.get('merged'))
    replay = work != expected
    if replay:
        generation = reader.digest(req)
        published = pw.remote_record(work, job)
        record = pw.bound_record(published, job)
        product = record['integration']['commit']
        after = deepcopy(prior)
        after['integration']['commit'] = product
        product_commit = pw.api('git/commits/' + product)
        work_commit = pw.api('git/commits/' + work)
        require(current.encoded(after) == published and reader.owner(work_commit, work, expected) == generation
                and reader.owner(product_commit, product, req['main']) == generation
                and work_commit['message'] == product_commit['message']
                and reader.product_origin(product_commit, job) == (options['origin_request'], marker),
                'Different recovery successor')
        reader.verify_pair(req, record, work_commit, product_commit, pair_originals(pw.api, req, product_commit), marker)
    else:
        product = options['product']
        require(original['product']['parents'][0]['sha'] != req['main'] or merged,
                'Published product already uses this basis; continue the existing request')
    require(head == product or merged and head is None, 'Product ref changed outside recovery')
    if pr:
        repository_id = reader.REPOSITORIES[pw.REPO]
        if merged:
            reader.associated(req, pr, product, marker, merged=True, repository_id=repository_id)
        else:
            reader.recovery_pr_slot(req, pr, product, marker, repository_id)
        require(options['pr'] == pr['number'] or replay and options['pr'] is None, 'Different expected PR slot')
    else:
        require(options['pr'] is None, 'Bound PR is missing')
    parent = expected if replay else original['work']['parents'][0]['sha']

    def private_claim(lease):
        base = io.safe(root, 'picross-production')
        data = io.safe(base, 'job-' + job)
        if not data.is_dir():
            return False
        binding = ws.read_binding(data)
        require(binding and binding['role'] == 'job' and binding['job'] == job and binding['branch'] is None
                and binding['store'] == str(io.safe(base, 'objects.git')), 'Foreign recovery worktree')
        state = ws.gitdir(data)
        saved = journal(state)
        if not saved or not owned_pair(saved, work, product):
            return False
        owner = pw.job_owner(claim_owner(job, saved), prior['work_release'])
        claim = pw.catalog_claim(state, owner, filename=pw.job_claim_file(job))
        if not claim or claim['nonce'] != lease:
            return False
        pw.verify_job_nonce(data, claim)
        return True

    pw.verify_published_assets(root, job, parent, work, pw.remote_record(work, job), private_claim=private_claim)
    return {**report, 'request': reader.digest(req), 'record_sha256': req['record_sha256'],
            'tool_commit': req['tools'], 'product': product, 'product_ref_head': head, 'marker': marker,
            'previous_base': original['product']['parents'][0]['sha'], 'pr': pr['number'] if pr else None,
            'origin_format': reader.parse(original['origin']['message'].split('\n\n', 1)[1])['request']['format'],
            'merge_commit': pr['merge_commit_sha'] if merged else None,
            'worker': workflow('pw-remote.yml'), 'package_ci': workflow(prs.WORKFLOW)}


def product_diff(root, job, parent, product, *, legacy_request=None):
    require(ws.git(root, 'show', '-s', '--format=%P', product) == parent, 'Different integration basis')
    def read(name, *, old=False, raw=False):
        data = git.git(root, 'show', (parent if old else product) + ':' + name)
        return data if raw else io.json_bytes(data, current.LIMIT * 8)
    plan = read(plans.PLAN_PATH)
    if legacy_request is not None:
        from .production_remote_steps import package
        require(plan == package(legacy_request), 'Different original Step 5 plan')
        # Older Step 5 writers supplied an issue plan. The delivery diff must
        # still satisfy today's closed production path and projection checks.
        plan = plans.package(job)
    plans.validate(plan, plans.changed_metadata(parent, product, root=root), prs.product_branch(job), read)


def verify_candidates(data, req, report, record, work, head):
    expected, job = req['expected'], req['job']
    ws.check_commit(work)
    ws.check_commit(head)
    source = GitSource(data)
    message = reader.pair_message(req, report['marker'])
    published_legacy = (report['work_head'] == work and report['product'] == head
                        and ' pair-v2 ' not in ws.git(data, 'show', '-s', '--format=%s', head))
    if published_legacy:
        # inspect independently checked the original worker's exact pair.
        message = (f"Recover {job} {req['input']['origin_request']} {report['marker']}\n\n"
                   f"PW-Remote: {reader.digest(req)}")
    name = current.path(job)
    require(ws.git(data, 'show', '-s', '--format=%P', work) == expected
            and all(ws.git(data, 'show', '-s', '--format=%B', oid) == message for oid in (work, head))
            and plans.changed_metadata(expected, work, root=data) == {name: ('100644', '100644', 'M')},
            'Different candidate work, product or operation binding')
    if not published_legacy:
        timestamp = int(ws.git(data, 'show', '-s', '--format=%ct', head))
        tree = ws.git(data, 'rev-parse', work + '^{tree}')
        require(reader.object_id('commit', reader.pair_commit(tree, expected, message, timestamp)) == work,
                'Different candidate work identity')
    product_diff(data, job, req['main'], head)
    require(current_delivery.same(current_delivery.from_source(source, head, job), record['integration']['result']),
            'Recovered delivery differs from Completion')
    after = deepcopy(record)
    after['integration']['commit'] = head
    require(source.read(work, name) == current.encoded(after), 'Recovery changed the approved record')


def candidates(data, target, req, report, record):
    expected, job = req['expected'], req['job']
    old = req['input']['product']
    source = GitSource(data)
    result = record['integration']['result']
    changes = catalog_integration.confirmed_registration(target, source, old, record, result)
    changes[plans.PLAN_PATH] = current.encoded(plans.package(job))
    message = reader.pair_message(req, report['marker'])
    head = pw.metadata_commit(data, req['main'], changes, message)
    after = deepcopy(record)
    after['integration']['commit'] = head
    timestamp = int(ws.git(data, 'show', '-s', '--format=%ct', head))
    def work_commit(tree):
        raw = reader.pair_commit(tree, expected, message, timestamp)
        return git.git(data, 'hash-object', '-t', 'commit', '-w', '--stdin', data=raw).decode().strip()
    work = pw.metadata_commit(data, expected, {current.path(job): current.encoded(after)}, message,
                              commit_tree=work_commit)
    return work, head


def execute(root, req, report, auth, check):
    from .production_worktree_resume import resume
    job, expected, main = req['job'], req['expected'], req['main']
    base, db = ws.store_for(root, pw.REPO)
    old = req['input']['product']
    work, head = report['work_head'], report['product']
    git.git(db, 'fetch', '--no-tags', '--no-write-fetch-head', '--', git.REMOTE, main, expected, old, work, head)
    ws.git(db, 'merge-base', '--is-ancestor', report['previous_base'], main)
    source = GitSource(db)
    record = pw.bound_record(source.read(expected, current.path(job)), job)
    current.qualification._published(record)
    current.Checked(record, lambda name, limit: source.read(expected, name, limit))
    delivery = current_delivery.from_source(source, old, job)
    require(current_delivery.same(delivery, record['integration']['result']), 'Different confirmed product')
    legacy = dict(req, format='pw-remote-v1') if report['origin_format'] == 'pw-remote-v1' and (
        ws.git(db, 'show', '-s', '--format=%s', old) == 'Integrate ' + job) else None
    product_diff(db, job, report['previous_base'], old, legacy_request=legacy)
    integrated = job in source.puzzle_ids(main)
    if integrated:
        require(current_delivery.same(current_delivery.from_source(source, main, job), delivery),
                'Different delivery occupies the same ID on Main')
        merge = report['merge_commit']
        if merge:
            ws.git(db, 'merge-base', '--is-ancestor', merge, main)
            require(current_delivery.same(current_delivery.from_source(source, merge, job), delivery),
                    'Different merged delivery')
    else:
        require(not report['merge_commit'], 'Merged PR delivery missing on Main')
    remote_product = report['product_ref_head']

    def recheck():
        check()
        require(git.remote_head(db, 'refs/heads/content/pw/' + job) == work and
                git.remote_head(db, 'refs/heads/' + prs.product_branch(job)) == remote_product,
                'Recovery generation changed during local readback')

    with ws.job_writer(db, job):
        data = io.safe(base, 'job-' + job)
        if data.exists():
            binding = ws.read_binding(data)
            require(binding and binding['role'] == 'job' and binding['job'] == job and binding['branch'] is None
                    and binding['store'] == str(db) and ws.git(data, 'rev-parse', '--abbrev-ref', 'HEAD') == 'HEAD',
                    'Foreign job worktree')
            state = ws.gitdir(data)
            require(not (state / pw.JOURNAL).exists(), 'Resume the original private publication journal')
            local = ws.git(data, 'rev-parse', 'HEAD')
            if local not in (expected, work) or (state / ws.RESUME_JOURNAL).exists():
                resume(data, job, work, originals=False, check_refs=recheck)
        else:
            data = ws.open_tree(base, db, 'job-' + job, work, job, 'job')
        ws.check_work(data, job)
        local = ws.git(data, 'rev-parse', 'HEAD')
        require(io.read(data, current.path(job), current.LIMIT) == source.read(local, current.path(job)),
                'Local record contains unpublished work')
        state = ws.gitdir(data)
        intent = {'format': 'pw-recovery-journal-v1', 'request': reader.digest(req),
                  'expected': expected, 'previous_product': old, 'main': main}
        saved = journal(state)
        if saved and not reader.matching_fields(saved, intent):
            require(saved['main'] != main and owned_pair(saved, work, head),
                    'Resume the owning recovery request')
            ws.git(db, 'merge-base', '--is-ancestor', saved['main'], main)
            def recheck_old():
                recheck()
                require(journal(state) == saved, 'Previous recovery journal changed')
            if pw.pending_claim(state, job):
                with pw.production_writer(data, main, claim_owner(job, saved), record['work_release']):
                    recheck_old()
            recheck_old()
            (state / JOURNAL).unlink()
            saved = None
        lease_owner = claim_owner(job, intent)
        pw.catalog_claim(state, pw.job_owner(lease_owner, record['work_release']), filename=pw.job_claim_file(job))
        if integrated:
            recheck()
            return dict(status='integrated', main=main, head=head, work=work, pr=report['pr'], merge_commit=merge,
                        next='Verify the owning merged PR and existing retirement authority.')
        if work == expected:
            # A detached integration view of Main shares the job's object store.
            # The user's existing product checkout and its index are never reset.
            target = ws.recovery_target(base, db, job, main)
            if saved:
                work, head = saved['work'], saved['head']
            else:
                work, head = candidates(data, target, req, report, record)
            verify_candidates(data, req, report, record, work, head)
            if not saved:
                current._atomic(state, JOURNAL, current.encoded({**intent, 'work': work, 'head': head}))
            with pw.production_writer(data, main, lease_owner, record['work_release']):
                check()
                fresh = inspect_locked(data, req, report)
                require(fresh == expected, 'Published predecessor changed under lease')
                git.publish_completion(data, job, work, expected, head, main, previous_product=old)
        elif saved:
            require((work, head) == (saved['work'], saved['head']), 'Different published recovery')
            if pw.pending_claim(state, job):
                with pw.production_writer(data, main, lease_owner, record['work_release']):
                    check()
        if report['work_head'] != expected:
            verify_candidates(data, req, report, record, work, head)
        check()
        verified = inspect(root, req, auth)
        require((verified['work_head'], verified['product']) == (work, head), 'Recovery readback changed')
        remote_product = head
        resume(data, job, work, originals=False, check_refs=recheck)
        if (state / JOURNAL).exists():
            (state / JOURNAL).unlink()
    return dict(status='pr-bound' if verified['pr'] else 'pr-ready', head=head, work=work, pr=verified['pr'],
                draft_pr=prs.draft_metadata(req, report['marker']),
                published_record_sha256=io.checksum(pw.remote_record(work, job)),
                next='Read the current PR slot and collect fresh Package CI.')


def inspect_locked(root, req, report):
    """Recheck mutable inputs after acquisition without claiming our own lease again."""
    snapshot = {}
    observed = pw.observe(root, 'resume', req['job'], req['expected'], req['repository'], 'recovery',
                          publication_snapshot=snapshot)
    require(observed['main'] == req['main'] and observed['release_id'] == report['release_id']
            and observed['tag_anchor'] == report['tag_anchor']
            and git.remote_head(root, 'refs/heads/' + prs.product_branch(req['job'])) == req['input']['product'],
            'Recovery predecessor changed under lease')
    prior = pw.bound_record(pw.remote_record(req['expected'], req['job']), req['job'])
    check_assets(prior, snapshot, req['job'])
    slot = prs.lookup(req['job'])
    require((slot['number'] if slot else None) == report['pr'], 'Product PR slot changed')
    if slot:
        pr = pw.api('pulls/' + str(slot['number']))
        reader.recovery_pr_slot(req, pr, req['input']['product'], report['marker'], reader.REPOSITORIES[pw.REPO])
    return observed['work_head']


def check_assets(record, snapshot, job):
    assets = snapshot['release'][1]
    required = {(r['asset']['asset_id'], 'original-' + r['sha256'], r['bytes'])
                for r in current.references(record) if 'asset' in r}
    require(len(assets) == len(required) and {tuple(a[:3]) for a in assets} == required and
            all(a[3] == 'uploaded' and a[4] == 'picross-original:work-prod-' + job
                and a[5] in (None, 'sha256:' + a[1].removeprefix('original-')) for a in assets),
            'Published original generation changed')
