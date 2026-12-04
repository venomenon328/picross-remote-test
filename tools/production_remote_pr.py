"""Read back a single job's product PR and its actual Package CI attempt."""
from urllib.parse import urlencode

from . import work_publish as pw
from .puzzle_production import writer_wait
from . import production_remote_reader as reader
from .production_remote_reader import WORKFLOW, associated, draft_metadata, product_branch, require


def lookup(job):
    return reader.pr_slot(pw.api(reader.pr_query(pw.REPO, job)))


def pr_owner(req):
    row = pw.api('git/commits/' + req['product'])
    generation = reader.owner(row, req['product'], row['parents'][0]['sha'])
    if row['message'].startswith('Recover '):
        return reader.product_origin(row, req['job'])[1]
    return generation


def product_pr(req, head, owner, *, create=False, actor=False, basis=None):
    branch = product_branch(req['job'])
    row = lookup(req['job'])
    if row is None:
        if actor:
            return None
        require(create, 'Expected product PR missing')
        # After a lost response, the lookup is authoritative. Never POST twice here.
        writer_wait.admit_mutation()
        try:
            pw.api('pulls', 'POST', draft_metadata(req, owner))
        except (ValueError, OSError):
            row = lookup(req['job'])
            if row is None:
                raise
        else:
            row = lookup(req['job'])
    require(row is not None, 'PR creation not confirmed; repeat the same request')
    return associated(req, pw.api('pulls/' + str(row['number'])), head, owner, basis=basis)


def create_bound(root, req, work, product, owner, binding, *, basis=None):
    basis = basis or req['main']
    job = req['job']
    pw.transport.git(root, 'fetch', '--no-tags', '--no-write-fetch-head', '--', pw.transport.REMOTE, basis)
    identity = dict(operation='product-pr', job=job, expected=work)
    with pw.production_writer(root, basis, identity, binding, request=owner, product=product):
        require(pw.transport.remote_head(root, 'refs/heads/content/pw/' + job) == work and
                pw.transport.remote_head(root, 'refs/heads/' + product_branch(job)) == product,
                'Product PR generation changed before creation')
        return product_pr(req, product, owner, create=True, basis=basis)


def ci_status(req, pr, workflow_id, *, recovered=False, validate=None, basis=None):
    if recovered or basis:
        from .production_remote_continuation import ci_originals
        evidence = ci_originals(pw.api, req['job'], pr, workflow_id)
        if validate is not None:
            validate(evidence)
        return reader.ci_status(req, pr, evidence, reader.REPOSITORIES[pw.REPO], workflow_id=workflow_id, basis=basis)
    if pr.get('mergeable') is False or pr.get('mergeable_state') == 'dirty':
        return reader.gate(req, pr)
    head = pr['head']['sha']
    query = urlencode({'event': 'pull_request', 'branch': product_branch(req['job']),
                       'head_sha': head, 'per_page': 1})
    runs = pw.api(f'actions/workflows/{workflow_id}/runs?' + query)['workflow_runs']
    if not runs:
        return reader.gate(req, pr)
    run = runs[0]
    reader.validate_run(req, head, workflow_id, run)
    # Retain the compatibility transport for older requests. The connector
    # adds verified commit parents and a fresh specific attempt to this gate.
    if run['status'] != 'completed' or run['conclusion'] == 'action_required' or not reader.SHA.fullmatch(
            pr.get('merge_commit_sha') or ''):
        return reader.gate(req, pr, run)
    path = f'actions/runs/{run["id"]}/attempts/{run["run_attempt"]}/jobs?per_page=100'
    jobs = pw.api(path)
    require(len(jobs['jobs']) == jobs['total_count'], 'Incomplete CI jobs')
    return reader.gate(req, pr, run, jobs['jobs'])
