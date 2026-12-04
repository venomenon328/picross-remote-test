"""Publish or retire one current production job. Run as python -m tools.work_publish."""
import argparse
import base64
from hashlib import sha1
from contextlib import contextmanager, nullcontext
from copy import deepcopy
import json
import os
import re
from pathlib import Path
import subprocess
from tools.production_workspace import processes
import tempfile
from urllib.parse import urlencode
from uuid import uuid4

from . import publish_git as transport, production_git_workspace as workspace
from .production_worktree_publish import Publication, JOURNAL, previous_operation
from .app_products import PRODUCTS
from . import production_remote_reader as pr_reader, work_refs
from .puzzle_production import current_authoring as current, current_delivery, catalog_io as io, github_rest, work_assets
from .puzzle_production.contract import digest
from .puzzle_production.writer_wait import acquisition, admit_mutation, BusyTimeout, io_timeout, resolving_claim, REMOTE, validate as check_request
from .puzzle_production.authoring_builder import authoring_writer, index_value, write_new, writer
from .puzzle_production.authoring_package import require
from .production_workspace.sources import GitSource
from .production_workspace import release_catalog

REPO = work_assets.REPOSITORY
MIB = 1024**2


OPERATIONS = ('publish', 'resume', 'retire')
AUTH_SOURCES = ('env', 'GH_TOKEN', 'GITHUB_TOKEN', 'gh')


def select_token(auth):
    require(auth in AUTH_SOURCES, 'Unknown publisher authentication context')
    if auth == 'env':
        return github_rest.publisher_environment_token()
    if auth != 'gh':
        return os.environ.get(auth, '').strip()
    env = {k: v for k, v in os.environ.items() if k.upper() not in (*github_rest.TOKEN_NAMES, 'GH_DEBUG')}
    try:
        return processes.check_output(['gh', 'auth', 'token', '--hostname', 'github.com'], env=env,
                                       stderr=subprocess.PIPE, timeout=15).decode('ascii').strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise github_rest.Failure('auth', 'Selected gh login unavailable; check the active github.com login') from None


@contextmanager
def publisher_auth(auth, token=None):
    require(auth in AUTH_SOURCES, 'Unknown publisher authentication context')
    token = select_token(auth) if token is None else token
    with github_rest.use_publisher_token(token), transport.use_remote_token(token), work_refs.asset_auth(token):
        yield


def request(endpoint, method, *, value=None, data=None, upload=False, origin=None):
    token = work_refs.asset_credential(origin) if origin else github_rest.publisher_token()
    require(token, 'Publisher authentication context is missing')
    headers = {'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28',
               'Cache-Control': 'no-cache', 'User-Agent': 'picross-work-publish'}
    url = 'https://api.github.com/repos/' + origin.repository if origin else github_rest.API
    if upload:
        url = url.replace('api.github.com', 'uploads.github.com')
        headers['Content-Type'] = 'application/octet-stream'
    elif value is not None:
        headers['Content-Type'] = 'application/json'
        data = json.dumps(value).encode()
    url += '/' + endpoint if endpoint else ''
    try:
        with github_rest.open_api(url, headers, timeout=io_timeout(90 if upload else 15), token=token,
                                  data=data, method=method, upload=upload, **({'origin': origin} if origin else {})) as response:
            # A Git blob JSON envelope can contain a base64-encoded 32 MiB puzzle original.
            limit = 48 * MIB if method == 'GET' and re.fullmatch(r'git/blobs/[a-f0-9]{40}', endpoint) else 4 * MIB
            raw = response.read(limit + 1)
        require(len(raw) <= limit, 'GitHub response exceeds the publisher byte limit')
        try:
            return json.loads(raw) if raw.strip() else None
        except ValueError:
            raise ValueError(f'{method} {endpoint or REPO}: invalid GitHub JSON; check the operation before retrying') from None
    except github_rest.Failure as exc:
        if exc.kind == 'network':
            io_timeout()
        if exc.kind == 'rate_limit':
            detail = str(exc)
        elif exc.kind == 'auth':
            detail = 'authentication failed; check the selected credential'
        elif exc.status in (409, 422):
            detail = 'operation rejected; inspect the bound generation and request before retrying'
        elif exc.kind == 'access':
            detail = 'operation unavailable in the selected context; check this endpoint and its concrete access'
        else:
            detail = 'transport or service error; check connectivity'
        status = f' (HTTP {exc.status})' if exc.status else ''
        recovery = '; read back the work ref and release before retrying' if method != 'GET' else ''
        raise github_rest.Failure(exc.kind, f'{method} {endpoint or REPO}{status}: {detail}{recovery}',
                                  exc.status) from None


def api(path, method='GET', value=None):
    return request(path, method, value=value)


def repository_check(repository):
    require(repository == REPO, 'Publisher repository does not match the requested repository')
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        require(os.environ.get('GITHUB_REPOSITORY', '').casefold() == REPO,
                'Actions repository differs from the publisher repository')
    info = api('')
    require(isinstance(info, dict) and isinstance(info.get('full_name'), str) and info['full_name'].casefold() == REPO,
            'GitHub returned a different publisher repository')
    require(info.get('id') == pr_reader.REPOSITORIES[repository], 'Different work repository identity')


def asset_api(origin, path, method='GET', value=None):
    if origin is None:
        return api(path, method, value) if method != 'GET' or value is not None else api(path)
    return request(path, method, value=value, origin=origin)


def asset_head(root, ref, origin):
    if origin is None:
        return transport.remote_head(root, ref)
    return transport.remote_head(root, ref, asset_origin=origin)


def asset_catalog(origin, job, binding):
    if origin is None:
        return catalog()
    tag = 'work-prod-' + job
    release_id = binding.get('id') if binding else None
    endpoint = 'releases/' + str(release_id) if release_id else 'releases/tags/' + tag
    try:
        return [asset_api(origin, endpoint)], 0
    except github_rest.Failure as exc:
        if exc.status != 404:
            raise
    # A token-scoped 404 alone is ambiguous. Check the bound repository's
    # public metadata and release inventory with the selected asset credential.
    info = asset_api(origin, '')
    require(info.get('full_name') == origin.repository and info.get('id') == origin.repository_id
            and info.get('private') is False, 'Unknown external release visibility')
    page = 1
    while True:
        batch = asset_api(origin, f'releases?per_page=100&page={page}')
        require(isinstance(batch, list) and all(row['tag_name'] != tag and row['id'] != release_id
                                               for row in batch), 'Inconsistent external release visibility')
        if len(batch) < 100:
            return [], 0
        page += 1


def check_asset_access(root, origin):
    if origin is not None:
        game = api('')
        require(game.get('full_name') == REPO and game.get('id') == 1381196633,
                'Different work repository identity for external assets')
        info = asset_api(origin, '')
        require(info.get('private') is False and info.get('full_name') == origin.repository and type(info.get('id')) is int
                and info['id'] == origin.repository_id, 'Different asset repository identity')
        if os.environ.get('GITHUB_ACTIONS') != 'true':
            require(info.get('permissions', {}).get('push') is True,
                    'Selected local credential lacks asset repository access')
        # Public Git and metadata also succeed for an unrelated credential.
        # This protected read proves access on this role without probing a write.
        settings = asset_api(origin, 'actions/permissions')
        require(isinstance(settings, dict) and type(settings.get('enabled')) is bool,
                'Asset administration read access could not be confirmed')
        commit = asset_api(origin, 'git/commits/' + origin.anchor)
        head = asset_head(root, 'refs/heads/main', origin)
        require(commit.get('sha') == origin.anchor and head and transport.SHA.fullmatch(head),
                'Missing asset repository anchor or Git main')
        if head != origin.anchor:
            compared = asset_api(origin, f'compare/{origin.anchor}...{head}')
            require(compared['merge_base_commit']['sha'] == origin.anchor, 'Unreachable asset repository anchor')


def creation_setting(origin=None):
    try:
        settings = asset_api(origin, 'immutable-releases')
    except github_rest.Failure as exc:
        if exc.kind != 'access' or exc.status != 404:
            raise
        # GitHub hides settings behind 404 as well as using that status for
        # disabled. Prove Administration(read) with the same token and repo.
        access = asset_api(origin, 'actions/permissions')
        if isinstance(access, dict) and type(access.get('enabled')) is bool:
            return 'disabled'
        return 'unknown'
    if origin and isinstance(settings, dict) and settings.get('enforced_by_owner') is not False:
        return 'unknown'
    if isinstance(settings, dict) and type(settings.get('enabled')) is bool:
        return 'enabled' if settings['enabled'] else 'disabled'
    return 'unknown'


def require_creation_setting(origin=None):
    try:
        setting = creation_setting(origin) if origin else creation_setting()
    except github_rest.Failure as exc:
        raise github_rest.Failure(exc.kind, 'New release setting unknown. ' + str(exc), exc.status) from None
    require(setting == 'disabled', f'New release setting {setting}; creation requires confirmed disabled immutability')
    return setting


def remote_record(commit, job):
    name = current.path(job)
    value = api(f'contents/{name}?ref={commit}')
    require(isinstance(value, dict) and value.get('type') == 'file' and value.get('path') == name and
            value.get('encoding') == 'base64' and type(value.get('size')) is int and
            0 < value['size'] <= MIB and isinstance(value.get('content'), str),
            'Invalid production record response at the expected commit')
    try:
        raw = base64.b64decode(''.join(value['content'].splitlines()), validate=True)
    except ValueError:
        raise ValueError('Invalid production record encoding') from None
    blob = sha1(f'blob {len(raw)}\0'.encode() + raw).hexdigest()
    require(len(raw) == value['size'] and value.get('sha') == blob, 'Production record bytes differ from the Git blob')
    return raw


def bound_record(raw, job):
    record = current.validate(io.json_bytes(raw, MIB))
    require(record['puzzle_id'] == job and record['format'] in current.PUBLISHED_FORMATS,
            'Published record does not match the requested job')
    return record


def published_asset_role(expected, job, *, checksum=None):
    raw = remote_record(expected, job)
    if checksum is not None:
        require(io.checksum(raw) == checksum, 'Different request record')
    return work_refs.asset_role(bound_record(raw, job)['work_release'])


def release_signature(release, origin=None):
    if release is None:
        return None
    generation = (origin.binding(), release['id']) if origin else release['id']
    return (generation, sorted((a['id'], a['name'], a['size'], a['state'], a.get('label'), a.get('digest'))
                                  for a in release['assets']))


def fresh_generation(rows, job, anchor, binding, *, origin=None):
    tag = 'work-prod-' + job
    listed = release_for(rows, tag)
    if listed is None:
        require(binding is None, 'Bound work release is missing; restore or recover the bound generation')
        require(anchor is None, 'Work tag is occupied without an owned release; inspect the tag')
        return None
    release_id = listed.get('id')
    require(type(release_id) is int and release_id > 0, 'Invalid work release ID')
    if binding is not None:
        require(binding['id'] == release_id and binding['anchor'] == anchor,
                'Work release generation changed; refresh the bound record')
    latest = owned_release(asset_api(origin, 'releases/' + str(release_id)), job)
    require(latest.get('id') == release_id and transport.SHA.fullmatch(anchor or '') and
            latest.get('target_commitish') == anchor, 'Work tag or release anchor changed; read back the generation')
    if origin:
        require(anchor == origin.anchor, 'Different trusted asset tag anchor')
    require(isinstance(latest.get('assets'), list), 'Invalid work release assets')
    return latest


def check_first_refs(root, refs, *, checked_separately=(), origin=None):
    # The exact work head, catalog lease and external tag have separate ownership checks.
    # Their ancestors and descendants still conflict, including on recovery.
    blocked = set(refs) - set(checked_separately)
    for ref in refs:
        parts = ref.split('/')
        blocked.update('/'.join(parts[:end]) for end in range(2, len(parts)))
    patterns = [*sorted(blocked), *(ref + '/*' for ref in refs)]
    descendants = tuple(ref.encode() + b'/' for ref in refs)
    exact = {name.encode() for name in blocked}
    for line in transport.remote_refs(root, *patterns, asset_origin=origin).splitlines():
        _, name = line.split(b'\t')
        # ls-remote patterns can also match at a slash inside an unrelated ref.
        require(name not in exact and not name.startswith(descendants), 'First-publication ref namespace occupied')


def first_namespace(root, main, job, origin):
    """Reject occupied job names across both repositories."""
    source = GitSource(root)
    index = index_value(source.read(main, current.INDEX, 8*MIB))
    runtime = io.json_bytes(source.read(main, current.content.RUNTIME, current.content.RUNTIME_LIMIT), current.content.RUNTIME_LIMIT)
    require(job not in source.puzzle_ids(main) and
            not any(row['id'] == job for row in runtime['entries']) and
            not any(row['puzzle_id'] == job for row in index['entries']) and
            not workspace.git(root, 'ls-tree', main, '--', 'content/authoring/' + job),
            'Production name occupied in the main catalog or authoring tree')
    branch = 'content/pw/' + job
    query = urlencode({'state': 'open', 'head': REPO.split('/')[0] + ':' + branch})
    require(api('pulls?' + query) == [], 'Open PR occupies the production work branch')
    require(api(pr_reader.pr_query(REPO, job)) == [], 'Production product PR slot occupied')
    work = 'refs/heads/' + branch
    product = 'refs/heads/' + pr_reader.product_branch(job)
    controls = ['refs/heads/work-prod-control/' + action + '/' + job for action in ('remote', 'remove')]
    tag = 'work-prod-' + job
    tag_ref = 'refs/tags/' + tag
    lease = 'refs/heads/' + job_branch(job)
    check_first_refs(root, [work, product, tag_ref, lease, *controls], checked_separately=[work, lease])
    check_first_refs(root, [tag_ref], checked_separately=[tag_ref], origin=origin)
    github_rest.require_free_release_tag(REPO, pr_reader.REPOSITORIES[REPO], tag)


def observe(root, operation, job, expected, repository, auth, *, read_record=None, result_delivery=False, publication_snapshot=None, draft_origin=None, first_claim=None, prior=None, diagnose=False):
    current.path(job)
    require(operation in OPERATIONS and (
        operation == 'publish' and expected is None or isinstance(expected, str) and transport.SHA.fullmatch(expected)),
        'Operation requires the expected full work commit (new only for first publication)')
    first = operation == 'publish' and expected is None
    if first:
        work_refs.require_new_job(job)
    repository_check(repository)
    require(not work_refs.FIXTURE or work_refs.fixture_job(job), 'Isolated fixture job required')
    main = transport.remote_head(root, 'refs/heads/main')
    require(main is not None, 'Remote main missing; check the Git repository and selected credential')
    api_main = api('git/ref/heads/main')
    remote_object = api_main.get('object') if isinstance(api_main, dict) else None
    require(isinstance(remote_object, dict) and api_main.get('ref') == 'refs/heads/main' and
            remote_object.get('type') == 'commit' and remote_object.get('sha') == main,
            'Git and REST main differ; refresh both in the selected context')
    actual = transport.remote_head(root, 'refs/heads/content/pw/' + job)
    reader = read_record if read_record is not None else remote_record
    if operation == 'publish' and actual != expected:
        first_owner = prior or first_claim
        require(actual, 'Expected work ref is missing; refresh the bound record')
        commit = api('git/commits/' + actual)
        parents = commit.get('parents') if isinstance(commit, dict) else None
        require(isinstance(parents, list) and len(parents) == 1 and isinstance(parents[0], dict) and
                commit.get('sha') == actual and parents[0].get('sha') == (expected or (first_owner['parent'] if first_owner else main)),
                'Work ref changed; resume from the current record')
    elif operation == 'resume':
        require(actual == expected, 'Work ref changed; resume from the current record')
    elif operation == 'retire':
        require(actual in (expected, None), 'Different production generation; refresh the retirement target')
    binding = bound_record(reader(expected, job), job)['work_release'] if expected else None
    if operation == 'publish' and actual != expected:
        recovered = bound_record(reader(actual, job), job)['work_release']
        require(binding in (None, recovered), 'Work release generation changed; refresh the bound record')
        binding = recovered
    origin = work_refs.asset_role(binding) if binding else draft_origin
    if first and actual is None:
        require(origin == work_refs.new_asset_origin(job),
                'New production draft differs from the active creation policy')
    if first and origin and actual:
        owner = prior or first_claim
        require(owner and owner['target'] == actual, 'First work ref is occupied outside this publication')
    if draft_origin is not None:
        require(draft_origin == origin, 'Draft and predecessor asset roles differ')
    check_asset_access(root, origin)
    tag = 'work-prod-' + job
    anchor = asset_head(root, 'refs/tags/' + tag, origin)
    reading_result = result_delivery and operation == 'publish' and actual != expected
    if reading_result:
        rows, elapsed = [asset_api(origin, 'releases/' + str(binding['id']))], 0
    else:
        rows, elapsed = asset_catalog(origin, job, binding)
    listed = release_for(rows, tag)
    if operation == 'retire' and listed is None:
        require(anchor in (None, binding['anchor']) and not any(row.get('id') == binding['id'] for row in rows),
                'Retirement release or tag generation differs; inspect remote state')
        release = None
        release_state = 'absent (retirement may already have removed it)'
    else:
        release = fresh_generation(rows, job, anchor, binding, origin=origin)
        release_state = 'existing mutable generation' if release else require_creation_setting(origin)
    if first and origin:
        if actual is None or first_claim is not None:
            check_first_release(first_claim, release, tag)
        if actual is None and release is None:
            owner = prior or first_claim
            require(owner is None or owner['parent'] == main,
                    'Main changed before the first release; refresh the unpublished operation')
        if diagnose:
            with tempfile.TemporaryDirectory(prefix='pw-preflight-') as directory:
                temp = Path(directory)
                transport.git(temp, 'init', '--bare', '--quiet')
                transport.git(temp, 'fetch', '--depth=1', '--no-tags', '--no-write-fetch-head', '--', transport.REMOTE, main)
                first_namespace(temp, main, job, origin)
        else:
            transport.git(root, 'fetch', '--no-tags', '--no-write-fetch-head', '--', transport.REMOTE, main)
            first_namespace(root, main, job, origin)
    if publication_snapshot is not None:
        publication_snapshot.update(work=actual, tag=anchor, release=release_signature(release, origin))
    if operation == 'publish' and not reading_result and origin is None:
        release_catalog.capacity(rows, elapsed, tag, 0, reserved_apps=len(PRODUCTS))
    capabilities = {'git_refs': {'read': 'checked', 'write': 'unverified' if operation != 'resume' else 'not required'},
                    'release_assets': {'metadata': 'checked', 'originals': 'verify at use',
                                       'write': 'unverified' if operation != 'resume' else 'not required'},
                    'product_pr': 'outside this operation'}
    if origin:
        capabilities['asset_repository'] = {**origin.binding(), 'git_read': 'checked',
                                            'git_write': 'unverified', 'rest_read': 'checked', 'rest_write': 'unverified'}
    return {'repository': REPO, 'operation': operation, 'job': job, 'expected': expected,
            'auth': auth, 'main': main, 'work_head': actual, 'tag_anchor': anchor,
            'release_id': release['id'] if release else None, 'release_state': release_state,
            'capabilities': capabilities}


def preflight(root, operation, job, expected, *, repository=REPO, auth='env', token=None):
    """Read-only transport and generation diagnosis, independent of a local checkout."""
    with publisher_auth(auth, token):
        origin, claim, prior = None, None, None
        if operation == 'publish' and expected is None:
            origin = work_refs.new_asset_origin(job)
            raw = io.read(root, current.path(job), MIB, missing=True)
            if raw:
                draft = current.validate(io.json_bytes(raw, MIB))
                require(draft['puzzle_id'] == job, 'Different production identity')
                origin = work_refs.asset_role(draft.get('asset_origin') or draft.get('work_release'))
                if origin:
                    prior = previous_operation(root, job, expected)
                    claim = first_release_claim(root, origin, job, draft)
        return observe(root, operation, job, expected, repository, auth, draft_origin=origin,
                       first_claim=claim, prior=prior, diagnose=True)


def catalog():
    return release_catalog.catalog(api)


def owned_release(row, job):
    require(isinstance(row, dict) and row.get('tag_name') == 'work-prod-' + job and
            row.get('body') == 'Picross production job ' + job and row.get('prerelease') is True and
            row.get('draft') is False, 'Foreign work release; verify the job and tag ownership')
    require(row.get('immutable') is False, 'Work release is immutable or mutability is unknown; inspect this generation')
    return row


def delete_ref(root, ref, expected):
    if transport.remote_head(root, ref) == expected:
        transport.git(root, 'push', '--no-follow-tags', '--no-verify', '--recurse-submodules=no',
                      '--force-with-lease=' + ref + ':' + expected, '--', transport.REMOTE, ':' + ref)
    observed = transport.remote_head(root, ref)
    if ref == 'refs/heads/' + release_catalog.LOCK_BRANCH or ref.startswith('refs/heads/work-prod-control/job/'):
        require(observed != expected, 'Conditional catalog lease removal not confirmed')
    else:
        require(observed is None, 'Conditional ref removal not confirmed')


CATALOG_OWNER = 'work-production-catalog-owner'
CLAIM_FORMAT = 'pw-catalog-claim-v2'


def job_branch(job):
    current.path(job)
    return f'work-prod-control/job/{pr_reader.REPOSITORIES[REPO]}/{job}'


def job_claim_file(job):
    current.path(job)
    return 'pw-job-claim-' + job + '.json'


def pending_claim(state, job):
    return any(io.safe(state, path).exists() for path in (CATALOG_OWNER, job_claim_file(job)))


JOB_CLAIM = 'pw-job-claim-v1'


def catalog_claim(state, owner, *, filename=CATALOG_OWNER):
    raw = io.read(state, filename, 8192, missing=True)
    if raw is None:
        return None
    if transport.SHA.fullmatch(raw.decode('ascii', errors='replace')):
        value = {'owner': None, 'nonce': raw.decode('ascii')}
    else:
        value = io.json_bytes(raw, 8192)
    require(isinstance(value, dict) and value.get('owner') == owner,
            'Different operation owns the local catalog nonce; resume its original request')
    require(isinstance(value.get('nonce'), str) and transport.SHA.fullmatch(value['nonce']),
            'Invalid local catalog owner identity')
    if filename == CATALOG_OWNER and set(value) == {'owner', 'nonce'}:
        return {**value, 'state': 'legacy'}
    fields = {'format', 'owner', 'nonce', 'state'}
    form = CLAIM_FORMAT
    if filename != CATALOG_OWNER:
        fields.add('proof')
        form = JOB_CLAIM
        require(isinstance(value.get('proof'), str) and re.fullmatch('[a-f0-9]{32}', value['proof']),
                'Invalid private job claim')
    require(set(value) == fields and value['format'] == form and
            value['state'] in ('claiming', 'acquired', 'releasing'), 'Invalid local catalog claim')
    return value


def check_catalog_owner(root, owner):
    """Only private state can constrain recovery before the atomic acquisition."""
    catalog_claim(workspace.gitdir(root), owner)


def catalog_writer(root, main, *, owner=None):
    return claim_writer(root, main, release_catalog.LOCK_BRANCH, CATALOG_OWNER, owner)


def job_owner(owner, binding, *, request=None, product=None):
    return dict(owner, repository_id=pr_reader.REPOSITORIES[REPO], assets=binding, request_id=request,
                product=product)


class BasisAdvanced(ValueError):
    """The publisher observed a new Main at an admission check before asset/ref publication."""


def require_basis(actual, expected, message):
    if actual != expected:
        raise BasisAdvanced(message)


@contextmanager
def production_writer(root, main, owner, binding, *, request=None, product=None):
    """The work ref is shared independently of the release generation or calling process."""
    job = owner['job']
    origin = work_refs.asset_role(binding)
    state = workspace.gitdir(root)
    catalog_raw = io.read(state, CATALOG_OWNER, 8192, missing=True)
    if catalog_raw:
        # Legacy publishers share a catalog guard even in an unbound full checkout.
        # Only a matching new-format job journal identifies a current legacy writer.
        old = io.json_bytes(catalog_raw, 8192) if catalog_raw.startswith(b'{') else {}
        prior = old.get('owner') or {}
        prior_job = prior.get('job') if isinstance(prior, dict) else None
        companion = io.read(state, job_claim_file(prior_job), 8192, missing=True) if prior_job else None
        supported = io.json_bytes(companion, 8192) if companion else {}
        current_legacy = (old.get('format') == CLAIM_FORMAT and supported.get('format') == JOB_CLAIM and
                          prior.get('job_nonce') == supported['nonce'] and
                          all(supported['owner'].get(k) == v for k, v in prior.items() if k != 'job_nonce') and
                          work_refs.asset_role(supported['owner']['assets']) is None)
        require(current_legacy or io.read(state, CATALOG_OWNER, 8192, missing=True) is None,
                'Old catalog claim present; resolve with its original writer')
    def catalog_pending(job_nonce):
        raw = io.read(state, CATALOG_OWNER, 8192, missing=True)
        if not raw or not raw.startswith(b'{'):
            return False
        nested_owner = io.json_bytes(raw, 8192).get('owner')
        return nested_owner == dict(owner, job_nonce=job_nonce)

    claim = job_owner(owner, binding, request=request, product=product)
    with claim_writer(root, main, job_branch(job), job_claim_file(job), claim,
                      dependent=catalog_pending if origin is None else None) as nonce:
        if owner['operation'] != 'remove':
            prefix = 'refs/heads/work-prod-control/remove/' + job + '/'
            require(not transport.remote_refs(root, prefix + '*'), 'Confirmed removal request pending')
        if origin is None:
            with catalog_writer(root, main, owner=dict(owner, job_nonce=nonce)):
                yield
        else:
            yield


def verify_job_nonce(root, claim):
    message = workspace.git(root, 'show', '-s', '--format=%B', claim['nonce'])
    require('PW-Job-Owner: ' + digest([claim['owner'], claim['proof']]) in message.splitlines(),
            'Private operation does not own the recorded job nonce')


@contextmanager
def claim_writer(root, main, branch, filename, owner, *, dependent=None):
    state = workspace.gitdir(root)
    pending = io.safe(state, filename)
    ref = 'refs/heads/' + branch
    job_scoped = filename != CATALOG_OWNER
    def read_claim():
        return catalog_claim(state, owner, filename=filename)

    proof = None

    def save(nonce, status):
        value = {'format': JOB_CLAIM if job_scoped else CLAIM_FORMAT, 'owner': owner, 'nonce': nonce, 'state': status}
        if job_scoped:
            value['proof'] = proof
        current._atomic(state, filename, current.encoded(value))
        return value

    with writer(state / (filename + '.lock' if job_scoped else 'work-production.lock'), wait=True), acquisition(REMOTE, branch) as (busy, acquired):
        claim = read_claim()
        if job_scoped and claim:
            proof = claim['proof']
            verify_job_nonce(root, claim)

        def release(held):
            nonce = held['nonce']
            require(read_claim() == held and transport.remote_head(root, ref) == nonce,
                    'Owned catalog lease changed before release; inspect own journal')
            releasing = save(nonce, 'releasing')
            try:
                delete_ref(root, ref, nonce)
            except (transport.PushUnconfirmed, ConnectionError, TimeoutError):
                if transport.remote_head(root, ref) == nonce:
                    raise
            require(read_claim() == releasing, 'Local catalog claim changed before release readback')
            pending.unlink()

        try:
            while True:
                actual = transport.remote_head(root, ref)
                if claim and claim['state'] == 'releasing':
                    if actual == claim['nonce']:
                        release(claim)
                    else:
                        pending.unlink()
                    claim = None
                    continue
                if claim and actual == claim['nonce']:
                    break
                if claim and claim['state'] == 'acquired':
                    raise ValueError('Owned catalog lease changed; inspect the original publication journal')
                if actual is not None:
                    busy()
                    continue
                io_timeout()
                check_request()
                require_basis(transport.remote_head(root, 'refs/heads/main'), main, 'Main changed before catalog acquisition')
                if not claim:
                    tree = transport.git(root, 'rev-parse', main + '^{tree}').decode().strip()
                    message = 'Production writer ' + uuid4().hex
                    if job_scoped:
                        proof = uuid4().hex
                        message += '\n\nPW-Job-Owner: ' + digest([owner, proof])

                    if owner and owner.get('operation') == 'publish':
                        current.path(owner['job'])
                        parent = owner['expected'] or 'new'
                        require(parent == 'new' or transport.SHA.fullmatch(parent), 'Invalid catalog parent')
                        message += f"\n\nPW-Catalog-Publish: {owner['job']} {parent}"
                    nonce = transport.git(root, '-c', 'user.name=PW writer', '-c', 'user.email=pw@users.noreply.github.com',
                                          'commit-tree', tree, '-p', main, '-m', message).decode().strip()
                    claim = save(nonce, 'claiming')
                nonce = claim['nonce']
                io_timeout()
                admit_mutation()
                try:
                    transport.publish(root, branch, nonce, None)
                except (transport.RefAccessDenied, PermissionError, FileNotFoundError):
                    # A failed readback may follow a successful push. Keep the claim
                    # unless we can independently exclude our nonce at the remote.
                    if transport.remote_head(root, ref) != nonce and read_claim() == claim:
                        pending.unlink()
                    raise
                except (transport.RefConflict, transport.PushUnconfirmed, ConnectionError, TimeoutError) as exc:
                    require(read_claim() == claim, 'Local catalog claim changed during acquisition')
                    actual = transport.remote_head(root, ref)
                    if actual == nonce:
                        break
                    if actual is None and not isinstance(exc, transport.RefConflict):
                        raise
                    # A foreign ref plus an explicit CAS rejection proves we lost.
                    # After an interrupted response require two matching foreign observations.
                    if not isinstance(exc, transport.RefConflict):
                        require(transport.remote_head(root, ref) == actual, 'Unclear catalog acquisition; inspect own journal')
                    pending.unlink()
                    claim = None
                    busy()
                    continue
                require(transport.remote_head(root, ref) == nonce, 'Catalog lease acquisition not confirmed')
                break
            require(read_claim() == claim, 'Local catalog claim changed')
            held = save(claim['nonce'], 'acquired')
        except BusyTimeout:
            # A timed-out push or readback can already have created our ref.
            with resolving_claim():
                if claim:
                    require(read_claim() == claim, 'Local catalog claim changed')
                    actual = transport.remote_head(root, ref)
                    if actual == claim['nonce']:
                        if dependent is None or not dependent(actual):
                            release(save(actual, 'acquired'))
                    else:
                        raise ValueError('Catalog acquisition timed out with an unresolved private claim; '
                                         'inspect the original publication journal before retrying') from None
            raise
        try:
            check_request()
            require_basis(transport.remote_head(root, 'refs/heads/main'), main, 'Main changed after catalog acquisition')
            acquired()
            yield held['nonce']
        finally:
            with resolving_claim():
                # The exact request resumes the outer lease before resolving its child.
                if dependent is None or not dependent(held['nonce']):
                    release(held)


def metadata_commit(root, parent, files, message, *, commit_tree=None):
    """Construct from the expected remote tree. Never stage the actor's worktree."""
    with tempfile.TemporaryDirectory(prefix='work-index-', dir=workspace.gitdir(root)) as directory:
        env = {**os.environ, 'GIT_INDEX_FILE': str(Path(directory) / 'index')}
        def git(*args, data=None):
            return processes.check_output(['git', '-C', str(root), *args], input=data, env=env).decode().strip()
        git('read-tree', parent)
        for name, raw in files.items():
            blob = git('hash-object', '-w', '--stdin', data=raw)
            git('update-index', '--add', '--cacheinfo', '100644', blob, name)
        tree = git('write-tree')
        return commit_tree(tree) if commit_tree else git('commit-tree', tree, '-p', parent, '-m', message)


def upload(release_id, tag, asset_name, data, *, origin=None):
    query = urlencode({'name': asset_name, 'label': 'picross-original:' + tag})
    request(f'releases/{release_id}/assets?{query}', 'POST', data=data, upload=True, **({'origin': origin} if origin else {}))


def release_for(rows, tag):
    require(all(isinstance(row, dict) and isinstance(row.get('tag_name'), str) for row in rows),
            'Invalid release catalog entries')
    matches = [r for r in rows if r['tag_name'] == tag]
    require(len(matches) <= 1, 'Duplicate work release')
    return matches[0] if matches else None


def push_job(root, job, expected, *, repository=REPO, auth='env', token=None, remote_request=None):
    with publisher_auth(auth, token), current.qualification.operation():
        return _push_job(io.external(root), job, expected, repository, auth, remote_request)


def _push_job(root, job, expected, repository, auth, remote_request=None):
    if expected is None:
        work_refs.require_new_job(job)
    binding = workspace.read_binding(root)
    if binding is None:
        require(remote_request is None, 'Remote requests require a managed job worktree')
        with authoring_writer(root, [job]):
            return _publish_draft(root, job, expected, repository, auth)
    require(binding['role'] == 'job' and binding['job'] == job, 'Wrong publication worktree')
    name = current.path(job)
    before = io.file_hash(root, name, MIB)
    main = transport.remote_head(root, 'refs/heads/main')
    with authoring_writer(root, [job]):
        require(io.file_hash(root, name, MIB) == before and workspace.read_binding(root) == binding,
                'Local draft or worktree changed during acquisition')
        require_basis(transport.remote_head(root, 'refs/heads/main'), main, 'Main changed during acquisition')
        if remote_request and 'draft_sha256' in remote_request:
            prior = previous_operation(root, job, expected)
            require((prior['draft'] if prior else before) == remote_request['draft_sha256'],
                    'Activated draft changed before publication')
        return _publish_draft(root, job, expected, repository, auth, managed=True, remote_request=remote_request)


def asset_journal_owner(origin, job, expected, draft):
    return dict(format='pw-asset-publish-v1', work_repository=REPO, asset_origin=origin.binding(),
                job=job, expected=expected, draft=io.checksum(current.encoded(draft)))


def verify_asset_journal(raw, owner, release_id):
    saved = io.json_bytes(raw, 8192)
    require(isinstance(saved, dict) and 'release_id' in saved, 'Different private asset publication')
    generation = saved['release_id']
    require(type(generation) is int and generation > 0 and generation == release_id
            and current.encoded(saved) == current.encoded({**owner, 'release_id': generation}),
            'Different private asset publication')


def asset_journal_name(job):
    return 'pw-local-asset-' + job + '.json'


def first_release_claim(root, origin, job, draft):
    state = workspace.gitdir(root)
    raw = io.read(state, asset_journal_name(job), 8192, missing=True)
    if raw is None:
        return None
    claim = io.json_bytes(raw, 8192)
    require(isinstance(claim, dict) and claim.get('format') == 'pw-asset-publish-v2',
            'First release journal uses an earlier writer; resolve with the original writer')
    creation_id, release_id = claim.get('creation_id'), claim.get('release_id')
    parent, target = claim.get('parent'), claim.get('target')
    owner = asset_journal_owner(origin, job, None, current.compact(draft))
    require(isinstance(creation_id, str) and re.fullmatch(r'[0-9a-f]{32}', creation_id)
            and (release_id is None or type(release_id) is int and release_id > 0)
            and isinstance(parent, str) and transport.SHA.fullmatch(parent)
            and (target is None or release_id and isinstance(target, str) and transport.SHA.fullmatch(target))
            and claim == {**owner, 'format': 'pw-asset-publish-v2', 'creation_id': creation_id,
                          'release_id': release_id, 'parent': parent, 'target': target},
            'Different private first release publication')
    return claim


def first_release_name(tag, claim):
    return tag + ' (' + claim['creation_id'] + ')'


def check_first_release(claim, release, tag):
    if release is None:
        require(claim is None or claim['release_id'] is None, 'Owned first release is missing; inspect remote state')
    else:
        require(claim is not None and release.get('name') == first_release_name(tag, claim) and
                claim['release_id'] in (None, release['id']),
                'Unowned or different first release; inspect remote state')


def _publish_draft(root, job, expected, repository, auth, *, managed=False, remote_request=None):
    prior = previous_operation(root, job, expected) if managed else None
    raw = io.read(root, current.path(job), MIB, missing=True)
    draft = io.json_bytes(raw, MIB) if raw else {}
    origin = None
    if draft.get('format') in current.findings.V4:
        current.validate(draft)
        origin = work_refs.asset_role(draft.get('asset_origin') or draft.get('work_release'))
    state = workspace.gitdir(root)
    saved = io.read(state, asset_journal_name(job), 8192, missing=True)
    first_external = origin is not None and expected is None
    claim = first_release_claim(root, origin, job, draft) if first_external else None
    snapshot = {}
    report = observe(root, 'publish', job, expected, repository, auth, publication_snapshot=snapshot,
                     draft_origin=origin, first_claim=claim, prior=prior)
    main = report['main']
    if saved is not None and not first_external:
        require(origin is not None, 'Different private asset publication')
        owner = asset_journal_owner(origin, job, expected, current.compact(draft))
        verify_asset_journal(saved, owner, report['release_id'])
    binding = draft.get('asset_origin')
    if expected:
        parent_record = bound_record(remote_record(expected, job), job)
        binding = parent_record['work_release']
        require(work_refs.asset_role(parent_record['work_release']) == origin,
                'Draft and predecessor asset roles differ')
    authority = dict(request=remote_request['id'], product=remote_request.get('product')) if remote_request else {}
    if remote_request:
        require_basis(main, remote_request['main'], 'Main changed before publication')
        if 'release_sha256' in remote_request:
            require(digest(snapshot['release']) == remote_request['release_sha256'], 'Release changed since worker preflight')
    recover_pushed = remote_request and remote_request.get('recover_pushed')
    if recover_pushed:
        require(prior and expected and report['work_head'] != expected and prior['target'] == report['work_head'],
                'Pushed successor does not match the owned publication journal')
    operation = None
    if prior and prior['confirmed'] and report['work_head'] != expected and not (workspace.gitdir(root) / JOURNAL).exists():
        actual = report['work_head']
        require(actual == prior['target'] == workspace.git(root, 'rev-parse', 'HEAD') and
                workspace.git(root, 'write-tree') == workspace.git(root, 'rev-parse', actual + '^{tree}'),
                'Different work generation after completed publication')
        workspace.check_work(root, job)
        source = GitSource(root)
        require(io.read(root, current.path(job), MIB) == source.read(actual, current.path(job), MIB),
                'Local draft changed; publish with the current work SHA')
        return actual
    if managed and prior:
        operation = Publication(root, job, expected, main, report['work_head'])
        if operation.value['confirmed']:
            require(operation.target == report['work_head'], 'Confirmed remote commit changed')
            return operation.finish(operation.target)
        if recover_pushed:
            owner = {'operation': 'publish', 'job': job, 'expected': expected, 'draft': operation.value['draft']}
            with production_writer(root, main, owner, binding, **authority):
                operation.verify()
                finish_pushed_request(operation, main, remote_request=True)
            return operation.finish(operation.target)
    name = current.path(job)
    raw = io.read(root, name, MIB)
    draft = current.compact(current.validate(io.json_bytes(raw, MIB)))
    require(draft['puzzle_id'] == job, 'Different production identity')
    require(not work_refs.FIXTURE or draft['test_only'] is True, 'Isolated fixture requires test-only data')
    if expected:
        current.qualification._published(bound_record(remote_record(expected, job), job))
    current.qualification._published(draft)
    checked = current.Checked(draft, lambda n, limit: io.read(root, n, limit))
    transport.git(root, 'fetch', '--no-tags', '--', transport.REMOTE, main)
    transport.git(root, 'merge-base', '--is-ancestor', transport.CLEAN_MAIN, main)
    require_basis(transport.remote_head(root, 'refs/heads/main'), main, 'Main advanced; refresh before acquiring the catalog lease')
    if origin:
        transport.git(root, 'merge-base', '--is-ancestor', draft['source_commit'], main)
    if managed and operation is None:
        operation = Publication(root, job, expected, main, report['work_head'])
    owner = {'operation': 'publish', 'job': job, 'expected': expected,
             'draft': operation.value['draft'] if operation else io.checksum(raw)}
    with production_writer(root, main, owner, binding, **authority):
        require(io.read(root, name, MIB) == raw, 'Local draft changed before publication')
        if operation:
            operation.verify()
        checked.recheck()
        actual = publish_locked(root, job, expected, main, checked, operation, remote_request, snapshot)
        if operation:
            require(actual == operation.bind(actual), 'Different published work commit')
    return operation.finish(actual) if operation else actual


def publish_locked(root, job, expected, main, checked, operation=None, remote_request=None, snapshot=None):
    draft = checked.job
    branch = 'content/pw/' + job
    ref = 'refs/heads/' + branch
    actual = transport.remote_head(root, ref)
    if operation is not None:
        require(actual == expected or actual is not None and actual == operation.target,
                'Work ref changed outside this local publication')
    tag = 'work-prod-' + job
    source = GitSource(root)
    if actual:
        transport.git(root, 'fetch', '--no-tags', '--', transport.REMOTE, actual)
    origin = work_refs.asset_role(draft.get('asset_origin') or draft.get('work_release'))
    first_external = origin is not None and expected is None
    claim = first_release_claim(root, origin, job, draft) if first_external else None
    parent = operation.value['parent'] if operation else expected or (claim['parent'] if claim else main)
    if claim is not None:
        require(parent == claim['parent'], 'Different first publication parent')
    previous_raw = source.read(parent, current.path(job), MIB, missing=True)
    previous = current.validate(io.json_bytes(previous_raw, MIB)) if previous_raw else None
    if actual != expected:
        require(actual and transport.git(root, 'show', '-s', '--format=%P', actual).decode().strip() == parent,
                'Work ref changed; resume from the current record')
    if expected:
        require(previous and previous['puzzle_id'] == job and previous['format'] in current.PUBLISHED_FORMATS,
                'Expected work commit does not contain the published job')
    if previous:
        require(previous['test_only'] == draft['test_only'] and previous['operation'] == draft['operation']
                and all(draft['budgets']['used'][k] >= v for k,v in previous['budgets']['used'].items()),
                'Current work scope or budget changed')
        if any(draft['budgets']['limits'][k] > v for k,v in previous['budgets']['limits'].items()):
            require(any(d['scope'] == 'budget' for d in draft['decisions']), 'Budget increase lacks approval')
    current.check_transition(previous, draft)
    checked.check_new_previews(previous)
    check_asset_access(root, origin)
    rows, elapsed = asset_catalog(origin, job, previous.get('work_release') if previous else None)
    tag_ref = 'refs/tags/' + tag
    anchor = asset_head(root, tag_ref, origin)
    binding = previous.get('work_release') if previous else None
    if actual != expected:
        recovered = bound_record(source.read(actual, current.path(job), MIB), job)['work_release']
        require(binding in (None, recovered), 'Work release generation changed; refresh the bound record')
        binding = recovered
    release = fresh_generation(rows, job, anchor, binding, origin=origin)
    if snapshot is not None:
        require(snapshot == dict(work=actual, tag=anchor, release=release_signature(release, origin)),
                'Work ref or release assets changed during acquisition; inspect the bound job')
    if first_external:
        first_namespace(root, main, job, origin)
    if remote_request and remote_request.get('product'):
        product_ref = 'refs/heads/content/integrate-' + job
        require(transport.remote_head(root, product_ref) == (remote_request['product'] if actual != expected else None),
                'Product ref changed before publication')
    old = {r['sha256']:r for r in current.references(previous) if 'asset' in r} if previous else {}
    refs = current.references(draft)
    own = {r['sha256']:r for r in refs if current.own(job, r['file'])}
    present = {a['name'] for a in release['assets']} if release else set()
    additions = sum('original-' + h not in present for h in own)
    if origin is None:
        release_catalog.capacity(rows, elapsed, tag, additions, reserved_apps=len(PRODUCTS))
    require(transport.remote_head(root, ref) == actual and asset_head(root, tag_ref, origin) == anchor and
            transport.remote_head(root, 'refs/heads/main') == main,
            'Main, work ref or tag changed after preflight; refresh before mutating the release')
    generation_file = None
    if origin:
        state = workspace.gitdir(root)
        generation_file = asset_journal_name(job)
        journal = io.read(state, generation_file, 8192, missing=True)
        owner = asset_journal_owner(origin, job, expected, draft)
        if first_external:
            if actual is None:
                check_first_release(claim, release, tag)
                if claim is None:
                    claim = {**owner, 'format': 'pw-asset-publish-v2',
                             'creation_id': uuid4().hex, 'release_id': None, 'parent': parent, 'target': None}
                    write_new(state / generation_file, current.encoded(claim))
            elif claim is not None:
                check_first_release(claim, release, tag)
            owner = claim
        elif journal is not None:
            verify_asset_journal(journal, owner, release['id'])
        else:
            current._atomic(state, generation_file, current.encoded({**owner, 'release_id': binding['id']}))
    if release is None:
        require_creation_setting(origin)
        require(asset_head(root, tag_ref, origin) is None and transport.remote_head(root, ref) == expected and
                transport.remote_head(root, 'refs/heads/main') == main,
                'Main, work ref or tag changed before release creation; refresh the bindings')
        created = owned_release(asset_api(origin, 'releases', 'POST', {'tag_name': tag, 'target_commitish': origin.anchor if origin else main, 'name': first_release_name(tag, owner) if first_external else tag,
                               'body': 'Picross production job ' + job, 'draft': False, 'prerelease': True,
                               'make_latest': 'false'}), job)
        anchor = asset_head(root, tag_ref, origin)
        require(anchor == (origin.anchor if origin else main), 'New work tag differs from the expected anchor')
        release = fresh_generation([created], job, anchor, None, origin=origin)
        if first_external:
            check_first_release(owner, release, tag)
            require(not release['assets'], 'New external release contains unowned assets')
    if origin:
        require(anchor == origin.anchor, 'Different external tag anchor')
        if owner is not None:
            owner = {**owner, 'release_id': release['id']}
            current._atomic(state, generation_file, current.encoded(owner))
    else:
        transport.git(root, 'merge-base', '--is-ancestor', transport.CLEAN_MAIN, anchor)
        transport.git(root, 'merge-base', '--is-ancestor', anchor, main)
    attachments = {a['name']: a for a in release['assets']}
    if first_external and actual is None:
        allowed = {'original-' + sha for sha in own}
        require(len(attachments) == len(release['assets']) and
                all(name in allowed and asset.get('label') == 'picross-original:' + tag
                    for name, asset in attachments.items()), 'Foreign assets in the first release')
    result = deepcopy(draft)
    result['format'] = current.findings.PUBLISHED if draft['format'] in current.findings.FORMATS else work_assets.FORMAT
    result['work_release'] = {'id':release['id'],'anchor':anchor}
    if origin:
        result.pop('asset_origin', None)
        result['format'] = current.findings.PUBLISHED_V4
        result['work_release'].update(origin.binding())
    if draft['format'] in current.findings.FORMATS and draft['operation'] == 'production':
        result['qualification'] = {'format': current.qualification.FORMAT, 'facts': checked.facts}
    if previous and 'work_release' in previous:
        require(previous['work_release'] == result['work_release'], 'Work release generation changed')
    for r in current.references(result):
        if not current.own(job, r['file']):
            continue
        digest = r['sha256']
        if digest in old:
            identity = old[digest]['asset']
        else:
            asset_name = 'original-' + digest
            asset = attachments.get(asset_name)
            if asset is not None:
                require(asset.get('label') == 'picross-original:' + tag, 'Physical asset name already occupied')
                if asset['state'] == 'starter' and asset['size'] == 0:
                    require(actual == expected, 'Only the current transaction can recover an incomplete upload')
                    asset_api(origin, 'releases/assets/' + str(asset['id']), 'DELETE')
                    asset = None
            if asset is None:
                require(actual == expected, 'A competing record won publication')
                upload(release['id'], tag, asset_name, checked.raw[r['file']], **({'origin': origin} if origin else {}))
                latest = fresh_generation([release], job, asset_head(root, tag_ref, origin), result['work_release'], origin=origin)
                matches = [a for a in latest['assets'] if a['name'] == asset_name]
                require(len(matches) == 1, 'Uploaded original not confirmed; read back the work release before retrying')
                asset = matches[0]
                attachments[asset_name] = asset
            identity = {'repository':origin.repository if origin else REPO,'job':job,'release_id':release['id'],'asset_id':asset['id']}
        r['asset'] = identity
    # Exercise the public reader and verify active product files against the
    # exact Git parent that will back the production snapshot.
    current.Checked(result, lambda n, limit: source.read(parent, n, limit))
    encoded = current.encoded(result)
    checked.recheck()
    if actual != expected:
        require(source.read(actual,current.path(job),MIB) == encoded, 'Competing production publication')
    elif encoded != previous_raw:
        index = index_value(source.read(parent, current.INDEX, 8*MIB))
        index['entries'] = [e for e in index['entries'] if e['puzzle_id'] != job]
        index['entries'].append({'puzzle_id':job,'revision':'current','record':current.path(job)})
        index['entries'].sort(key=lambda e:(e['puzzle_id'],e['revision']))
        message = 'Publish current ' + job
        if remote_request:
            message += '\n\nPW-Remote: ' + remote_request['id']
        head = metadata_commit(root, parent, {current.path(job):encoded,current.INDEX:current.encoded(index)}, message)
        if operation:
            head = operation.bind(head)
        if first_external:
            target = owner['target']
            if target:
                require(workspace.git(root, 'rev-parse', target + '^{tree}') ==
                        workspace.git(root, 'rev-parse', head + '^{tree}'), 'Different first publication commit')
                head = target
            else:
                owner = {**owner, 'target': head}
                current._atomic(state, generation_file, current.encoded(owner))
        if remote_request and remote_request.get('product'):
            product = remote_request['product']
            require(draft['state'] == 'registered' and draft['integration']['commit'] == product,
                    'Product commit differs from current completion')
            record_pair = remote_request.get('record_pair')
            if record_pair:
                record_pair(main, head, product)
            actual = transport.publish_completion(root, job, head, expected, product, main)
        else:
            actual = transport.publish(root, branch, head, expected)
    require(actual and transport.remote_head(root, ref) == actual, 'Publication not confirmed')
    retained = {r['asset']['asset_id'] for r in current.references(result) if 'asset' in r}
    previous_ids = {r['asset']['asset_id'] for r in old.values() if r['asset']['release_id'] == release['id']}
    cleanup_obsolete(root, job, actual, release, result['work_release'], attachments.values(),
                     retained, previous_ids, remote_request)
    if generation_file and owner is not None:
        (state / generation_file).unlink()
    return actual


def finish_pushed_request(operation, main, *, remote_request):
    """Complete the transport of the exact successor already verified before push."""
    root, job, parent, actual = operation.root, operation.job, operation.expected, operation.target
    ref = 'refs/heads/content/pw/' + job
    tag_ref = 'refs/tags/work-prod-' + job
    previous = bound_record(remote_record(parent, job), job) if parent else None
    result = bound_record(remote_record(actual, job), job)
    binding = result['work_release']
    require(previous is None or binding == previous['work_release'], 'Changed release generation after publication')
    origin = work_refs.asset_role(binding)
    rows, _ = asset_catalog(origin, job, binding)
    release = fresh_generation(rows, job, asset_head(root, tag_ref, origin), binding, origin=origin)
    retained = {r['asset']['asset_id'] for r in current.references(result) if 'asset' in r}
    previous_ids = {r['asset']['asset_id'] for r in current.references(previous)
                    if 'asset' in r and r['asset']['release_id'] == binding['id']} if previous else set()
    require(retained <= {a['id'] for a in release['assets']}, 'Missing bound assets after publication')
    require(transport.remote_head(root, ref) == actual and transport.remote_head(root, 'refs/heads/main') == main,
            'Work ref or Main changed during publication recovery')
    name = asset_journal_name(job)
    saved = io.read(operation.state, name, 8192, missing=True)
    if saved is not None:
        raw = io.read(root, current.path(job), MIB)
        require(origin is not None and io.checksum(raw) == operation.value['draft'],
                'Different private asset publication draft')
        draft = current.compact(current.validate(io.json_bytes(raw, MIB)))
        if parent is None:
            claim = first_release_claim(root, origin, job, draft)
            require(claim is not None and claim['target'] == actual, 'Different private first publication target')
            check_first_release(claim, release, 'work-prod-' + job)
        else:
            verify_asset_journal(saved, asset_journal_owner(origin, job, parent, draft), binding['id'])
    cleanup_obsolete(root, job, actual, release, binding, release['assets'], retained, previous_ids, remote_request)
    if saved is not None:
        (operation.state / name).unlink()


def cleanup_obsolete(root, job, actual, release, binding, attachments, retained, previous_ids, remote_request):
    tag = 'work-prod-' + job
    ref = 'refs/heads/content/pw/' + job
    tag_ref = 'refs/tags/' + tag
    origin = work_refs.asset_role(binding)
    obsolete = {asset['id'] for asset in attachments if asset['id'] not in retained and
                (asset['id'] in previous_ids or origin is None and not remote_request and asset.get('label') == 'picross-original:' + tag and
                 re.fullmatch(r'original-[0-9a-f]{64}', asset['name']))}
    if obsolete:
        try:
            require(transport.remote_head(root, ref) == actual, 'Work ref changed before asset cleanup')
            latest = fresh_generation([release], job, asset_head(root, tag_ref, origin), binding, origin=origin)
            for asset in latest['assets']:
                if asset['id'] in obsolete:
                    require(asset['id'] in previous_ids or (asset.get('label') == 'picross-original:' + tag and
                            re.fullmatch(r'original-[0-9a-f]{64}', asset['name'])),
                            'Obsolete asset no longer has the expected ownership')
                    asset_api(origin, 'releases/assets/' + str(asset['id']), 'DELETE')
                    obsolete.remove(asset['id'])
        except ValueError as exc:
            detail = f'Confirmed work commit {actual}; asset cleanup open for {sorted(obsolete)}. {exc}'
            if isinstance(exc, github_rest.Failure):
                raise github_rest.Failure(exc.kind, detail, exc.status) from None
            raise ValueError(detail) from None


def verify_published_assets(root, job, parent, head, raw, *, private_claim=None):
    """A committed successor alone does not acknowledge post-push cleanup."""
    previous = bound_record(remote_record(parent, job), job)
    current_record = bound_record(raw, job)
    binding = current_record['work_release']
    require(binding == previous['work_release'], 'Changed release generation after publication')
    origin = work_refs.asset_role(binding)
    release = owned_release(asset_api(origin, 'releases/' + str(binding['id'])), job)
    require(release['id'] == binding['id'] and release['target_commitish'] == binding['anchor'] and
            asset_head(root, 'refs/tags/work-prod-' + job, origin) == binding['anchor'] and
            isinstance(release.get('assets'), list), 'Published release generation changed')
    def identities(record):
        return {r['asset']['asset_id'] for r in current.references(record) if 'asset' in r}
    required = identities(current_record)
    actual = {a['id'] for a in release['assets']}
    require(transport.remote_head(root, 'refs/heads/content/pw/' + job) == head, 'Published work changed')
    require(not required - actual, f'Missing bound assets {sorted(required - actual)}; inspect release {release["id"]}')
    require(len(actual) == len(release['assets']), 'Duplicate published asset identity')
    extra = actual - required
    require(not extra, f'Confirmed work {head}; release {release["id"]} asset cleanup open. '
            f'Predecessor IDs {sorted(extra & identities(previous))}, unbound IDs {sorted(extra - identities(previous))}. '
            'Inspect unbound IDs separately. Resume the identical request from the original private publication journal.')
    lease = transport.remote_head(root, 'refs/heads/' + job_branch(job))
    if lease:
        # Read the immutable occupant once. A foreign handover during the read
        # does not invalidate the fully bound result of this job.
        commit = api('git/commits/' + lease)
        require(isinstance(commit, dict) and commit.get('sha') == lease and isinstance(commit.get('message'), str),
                'Cannot identify active catalog transaction')
        require(f'PW-Catalog-Publish: {job} {parent}' not in commit['message'].splitlines()
                or private_claim is not None and private_claim(lease),
                'Own publication still holds the catalog lease. Resume the original private publication journal.')


def finish(root, job, expected, *, confirmed=False, repository=REPO, auth='env', token=None):
    """Check the exact completed record against current main, then close its namespace."""
    with publisher_auth(auth, token):
        root = io.external(root)
        binding = workspace.read_binding(root)
        with authoring_writer(root, [job]):
            return _finish(root, job, expected, confirmed, repository, auth, binding)


def _finish(root, job, expected, confirmed, repository, auth, binding):
    if binding is not None:
        require(binding['role'] == 'job' and binding['job'] == job, 'Wrong retirement worktree')
        require(not (workspace.gitdir(root) / JOURNAL).exists(), 'Finish the pending publish before retirement')
        require(workspace.git(root, 'rev-parse', 'HEAD') == expected, 'Different local retirement generation')
        workspace.check_work(root, job)
        raw = GitSource(root).read(expected, current.path(job), MIB)
        local = io.read(root, current.path(job), MIB)
        require(local in (raw, current.encoded(local_record(bound_record(raw, job)))),
                'Unpublished local draft; reconcile it before retirement')
    # The pinned commit stays locally available after the remote branch is removed.
    def read_record(commit, job):
        source = GitSource(root, fetch_commit=lambda oid: transport.git(root, 'fetch', '--no-tags', '--', transport.REMOTE, oid))
        return source.read(commit, current.path(job), MIB)

    observed = observe(root, 'retire', job, expected, repository, auth, read_record=read_record)
    main = observed['main']
    if (observed['work_head'] is None and observed['tag_anchor'] is None and observed['release_id'] is None
            and not pending_claim(workspace.gitdir(root), job)):
        return 'no-op'
    transport.git(root,'fetch','--no-tags','--',transport.REMOTE,main)
    require(transport.remote_head(root, 'refs/heads/main') == main, 'Main advanced; refresh before retirement')
    owner = {'operation': 'retire', 'job': job, 'expected': expected, 'confirmed': confirmed}
    generation = bound_record(read_record(expected, job), job)['work_release']
    with production_writer(root, main, owner, generation):
        require(transport.remote_head(root, 'refs/heads/main') == main, 'Main changed before retirement')
        if binding:
            workspace.check_work(root, job)
            require(io.read(root, current.path(job), MIB) == local and workspace.git(root, 'rev-parse', 'HEAD') == expected,
                    'Local retirement record or HEAD changed')
        targets = remove_bound_release(root, job, expected, main, confirmed=confirmed)
        if targets is None:
            return 'no-op'
        branch, actual, tagref, anchor = targets
        origin = work_refs.asset_role(bound_record(read_record(expected, job), job)['work_release'])
        require(transport.remote_head(root, branch) in (actual, None) and
                asset_head(root, tagref, origin) in (anchor, None),
                'Different production generation after release removal')
        if anchor:
            delete_asset_tag(root, tagref, anchor, origin)
        if actual:
            delete_ref(root, branch, expected)
        require(transport.remote_head(root, branch) is None and asset_head(root, tagref, origin) is None,
                'Production branch or work tag absence not confirmed')
        return 'closed'


def delete_asset_tag(root, tagref, anchor, origin):
    if origin is None:
        return delete_ref(root, tagref, anchor)
    require(tagref.startswith('refs/tags/work-prod-') and anchor == origin.anchor,
            'Invalid asset tag retirement')
    if asset_head(root, tagref, origin) == anchor:
        transport.git(root, 'push', '--no-follow-tags', '--no-verify', '--recurse-submodules=no',
                      '--force-with-lease=' + tagref + ':' + anchor, '--',
                      'https://github.com/' + origin.repository + '.git', ':' + tagref, asset_origin=origin)
    require(asset_head(root, tagref, origin) is None, 'Asset tag retirement not confirmed')


def remove_bound_release(root, job, expected, main, *, confirmed, before_delete=None):
    """Under the catalog lease, validate the Git record and remove only its release."""
    branch = 'refs/heads/content/pw/' + job
    actual = transport.remote_head(root, branch)
    require(actual in (expected,None), 'Different production generation')
    tag = 'work-prod-' + job
    tagref = 'refs/tags/' + tag
    if actual:
        transport.git(root,'fetch','--no-tags','--',transport.REMOTE,actual)
    source = GitSource(root)
    record = current.validate(io.json_bytes(source.read(expected,current.path(job),MIB),MIB))
    require(record['format'] in current.PUBLISHED_FORMATS and record['puzzle_id'] == job, 'Unexpected work record')
    binding = record['work_release']
    origin = work_refs.asset_role(binding)
    check_asset_access(root, origin)
    rows, _ = asset_catalog(origin, job, binding)
    release = release_for(rows, tag)
    anchor = asset_head(root, tagref, origin)
    require(not any(row['id'] == binding['id'] and row['tag_name'] != tag for row in rows),
            'Bound release has a different tag')
    if actual is None and release is None and anchor is None:
        return None
    base = transport.git(root, 'merge-base', main, expected).decode().strip()
    scope = transport.git(root, 'diff', '--no-renames', '--name-only', '-z', base, expected).split(b'\0')
    require(set(scope) <= {b'', current.INDEX.encode(), current.path(job).encode()},
            'Work ref also contains unrelated changes')
    index = index_value(source.read(expected, current.INDEX, 8*MIB))
    base_index = index_value(source.read(base, current.INDEX, 8*MIB))
    require([r for r in index['entries'] if r['puzzle_id'] != job] ==
            [r for r in base_index['entries'] if r['puzzle_id'] != job] and
            [r for r in index['entries'] if r['puzzle_id'] == job] ==
            [{'puzzle_id':job,'record':current.path(job),'revision':'current'}],
            'Unexpected work index; preserve other work')
    if not confirmed:
        require(record['state'] == 'registered' and record['integration'], 'Registration required')
        result = current_delivery.from_source(source,main,job)
        require(current_delivery.same(result, record['integration']['result']), 'Different confirmed main result')
    require(anchor is None or anchor == binding['anchor'], 'Different work tag generation')
    require(release is None or release['id'] == binding['id'], 'Different release generation')
    refs = [r['asset'] for r in current.references(record) if 'asset' in r]
    if release:
        release = fresh_generation(rows, job, anchor, binding, origin=origin)
        require(all(r['release_id'] == release['id'] for r in refs)
                and {a['id'] for a in release['assets']} == {r['asset_id'] for r in refs},
                'Unexpected release contents; preserve other work')
        if not confirmed:
            with current.qualification.operation():
                current.qualification._published(record)
                checked = current.Checked(record, lambda n, limit: source.read(expected, n, limit), technical=False)
                checked.matches(result)
    if anchor and origin is None:
        transport.git(root,'merge-base','--is-ancestor',transport.CLEAN_MAIN,anchor)
        transport.git(root,'merge-base','--is-ancestor',anchor,main)
    if before_delete is not None:
        before_delete()
    if release:
        require(transport.remote_head(root, branch) == actual and
                asset_head(root, tagref, origin) == anchor and
                transport.remote_head(root, 'refs/heads/main') == main,
                'Main, production branch or work tag changed during retirement')
        asset_api(origin, 'releases/' + str(release['id']), 'DELETE')
    remaining, _ = asset_catalog(origin, job, binding)
    require(not any(row['tag_name'] == tag or row['id'] == binding['id'] for row in remaining),
            'Release removal not confirmed')
    return branch, actual, tagref, anchor


def resume(root, job, expected, *, repository=REPO, auth='env', token=None):
    """Reopen a pinned publication for the existing local builder/finalizer."""
    with publisher_auth(auth, token), current.qualification.operation():
        return _resume(io.external(root), job, expected, repository, auth)


def _resume(root, job, expected, repository, auth):
    observed = observe(root, 'resume', job, expected, repository, auth)
    require(expected and transport.remote_head(root, 'refs/heads/content/pw/' + job) == expected,
            'Refresh the current work ref')
    require(transport.git(root, 'rev-parse', 'HEAD').decode().strip() == expected,
            'Use a dedicated worktree at the selected work commit')
    with authoring_writer(root, [job]):
        require(transport.remote_head(root, 'refs/heads/main') == observed['main'] and
                transport.remote_head(root, 'refs/heads/content/pw/' + job) == expected and
                workspace.git(root, 'rev-parse', 'HEAD') == expected, 'Main or work ref changed during resume')
        binding = workspace.read_binding(root)
        if binding is not None:
            require(binding['role'] == 'job' and binding['job'] == job, 'Wrong resume worktree')
            require(not (workspace.gitdir(root) / JOURNAL).exists(), 'Finish the pending publish first')
            workspace.check_work(root, job)
        published = remote_record(expected, job)
        require(published == GitSource(root).read(expected, current.path(job), MIB), 'Different pinned qualification record')
        current.qualification._published(bound_record(published, job))
        def check_sources():
            require(transport.remote_head(root, 'refs/heads/main') == observed['main'] and
                    transport.remote_head(root, 'refs/heads/content/pw/' + job) == expected and
                    workspace.git(root, 'rev-parse', 'HEAD') == expected, 'Resume source changed')
            record = bound_record(published, job)
            origin = work_refs.asset_role(record['work_release'])
            release = owned_release(asset_api(origin, 'releases/' + str(observed['release_id'])), job)
            require(release['id'] == record['work_release']['id'] and
                    release['target_commitish'] == observed['tag_anchor'] ==
                    asset_head(root, 'refs/tags/work-prod-' + job, origin), 'Resume release generation changed')
            return release_signature(release, origin)
        generation = check_sources()
        def recheck():
            require(check_sources() == generation, 'Bound assets changed during resume')
        return hydrate(root, job, expected, recheck)


def local_record(record):
    draft = deepcopy(record)
    draft['format'] = current.findings.LOCAL if record['format'] == current.findings.PUBLISHED else current.FORMAT
    if record['format'] == current.findings.PUBLISHED_V4:
        draft['asset_origin'] = work_refs.asset_role(record['work_release']).binding()
        draft['format'] = current.findings.LOCAL_V4
    del draft['work_release']
    for ref in current.references(draft):
        ref.pop('asset', None)
    return draft


def hydrate(root, job, expected, recheck):
    """Reconstruct a pinned draft using Git objects and the verified original reader."""
    name = current.path(job)
    raw = GitSource(root).read(expected, name, MIB)
    record = current.validate(io.json_bytes(raw, MIB))
    require(record['format'] in current.PUBLISHED_FORMATS and record['puzzle_id'] == job, 'Bound external record required')
    checked = current.Checked(record, lambda n, limit: io.read(root,n,limit))
    draft = local_record(record)
    assets = [ref for ref in current.references(record) if 'asset' in ref]
    local = io.read(root, name, MIB)
    previous_draft = {k: v for k, v in draft.items() if k != 'qualification'}
    require(local in (raw, current.encoded(draft), current.encoded(previous_draft)), 'Local record changed')
    for ref in assets:
        data = io.read(root, ref['file'], ref['bytes'], missing=True)
        require(data in (None, checked.raw[ref['file']]), 'Local original changed')
    recheck()
    for ref in assets:
        dest = io.safe(root, ref['file'])
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            current._create(root, ref['file'], checked.raw[ref['file']])
    require(io.read(root, name, MIB) == local, 'Local record changed during resume')
    recheck()
    if local != current.encoded(draft):
        current._atomic(root, name, current.encoded(draft))
    return name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['preflight', *OPERATIONS])
    parser.add_argument('job')
    parser.add_argument('--for', dest='planned', choices=OPERATIONS, help='Operation to diagnose with preflight')
    parser.add_argument('--repository', default=REPO, help='Expected publisher repository')
    parser.add_argument('--auth', choices=AUTH_SOURCES, default='env',
                        help='Use the selected token source for REST, Git and original reads')
    parser.add_argument('--expected', required=True, help='Full published work commit (new only for first publication)')
    parser.add_argument('--workspace', type=Path, help='Data worktree when run from the trusted tools checkout')
    args = parser.parse_args()
    diagnose = args.operation == 'preflight'
    if diagnose != (args.planned is not None):
        parser.error('--for is required with preflight and only with preflight')
    operation = args.planned if diagnose else args.operation
    expected = None if args.expected == 'new' else args.expected
    if expected is None and operation != 'publish' or expected is not None and not transport.SHA.fullmatch(expected):
        parser.error('use --expected with a full commit SHA (new only for first publication)')
    root = args.workspace or Path.cwd()
    try:
        token = select_token(args.auth)
        # The selected token is passed explicitly to REST and only the required
        # Git network subprocesses. Local Git and unrelated children need none.
        for key in github_rest.TOKEN_NAMES:
            os.environ.pop(key, None)
        options = {'repository': args.repository, 'auth': args.auth, 'token': token}
        if diagnose:
            result = preflight(root, operation, args.job, expected, **options)
            print(json.dumps(result, sort_keys=True))
        else:
            execute = {'publish': push_job, 'resume': resume, 'retire': finish}[operation]
            print(execute(root, args.job, expected, **options))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        binding = f'Expected work commit {args.expected}.'
        state = ('Only read operations attempted.' if diagnose else
                 'If a write was attempted, check the work ref, tag and release before retrying in the same context.')
        parser.exit(1, f'{args.operation} ({operation}) {args.job}: {detail}. {binding} {state}\n')


if __name__ == '__main__':
    main()
