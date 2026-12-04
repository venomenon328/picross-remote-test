"""Prepare owned, revision-bound sparse worktrees for one production job."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from . import publish_git as transport
from .puzzle_production import authoring_rulebook, catalog_io as io, current_authoring as current
from .puzzle_production import current_content as content, current_registration as registration
from .puzzle_production.authoring_builder import git_root, job_writer, index_value, publish_directory, writer, write_new
from .puzzle_production.authoring_package import require
from .production_workspace.sources import GitSource, check_commit

from .work_refs import REPOSITORY as REPO
OWNER = 'pw-local-owner.json'
BINDING = 'pw-local-worktree.json'
RESUME_JOURNAL = 'pw-local-resume.json'
GIT_PATH_OVERRIDES = frozenset({
    'GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
    'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE', 'GIT_GRAFT_FILE', 'GIT_SHALLOW_FILE',
})
NORMS = ('AGENTS.md', *authoring_rulebook.PATHS, 'docs/tools/PW_B_CONTRACT.md',
         'docs/tools/PRODUCTION_GIT_WORKSPACE.md', 'docs/production/ZA1_ADAPTER.md',
         'docs/production/PUZZLE_INTEGRATION.md', 'docs/production/PUZZLE_PRODUCTION.md',
         'docs/production/PAIRED_LINES.md', 'docs/production/FIXED_RASTER.md',
         'docs/production/PUZZLE_BACKGROUNDS.md', 'docs/production/REVEAL_TRANSPARENCY.md',
         'docs/production/PUZZLE_INTEGRATION_SINGLE_PATH.md', 'docs/difficulty/SD2_INTEGRATION.md',
         'docs/difficulty/SD2_ANALYZER.md', 'docs/difficulty/SD2_CALIBRATION.md',
         'docs/tools/GIT_PUBLICATION.md', 'docs/tools/PUZZLE_EDITOR.md', 'tools/puzzle_production/README.md')


def git(root, *args):
    return transport.git(root, '-c', 'core.hooksPath=' + os.devnull, *args).decode().strip()


def gitdir(root):
    return io.external(git(root, 'rev-parse', '--absolute-git-dir'))


def store_for(root, repository):
    root = io.external(root)
    require(root.is_dir() and repository == REPO, 'Expected existing work root and matching repository')
    base = io.safe(root, 'picross-production')
    owner = {'format': 'pw-local-store-v1', 'root': str(root), 'repository': repository}
    if not base.exists():
        with tempfile.TemporaryDirectory(dir=root, prefix='.pw-bootstrap-') as tmp:
            stage = Path(tmp) / 'store'
            stage.mkdir()
            write_new(stage / OWNER, current.encoded(owner))
            git(stage, 'init', '-q', '--bare', 'objects.git')
            db = stage / 'objects.git'
            git(db, 'config', 'extensions.worktreeConfig', 'true')
            git(db, 'config', '--worktree', 'core.bare', 'true')
            git(db, 'config', '--unset', 'core.bare')
            git(db, 'config', 'core.autocrlf', 'false')
            git(db, 'remote', 'add', 'origin', transport.REMOTE)
            (stage / 'tmp').mkdir()
            try:
                publish_directory(stage, base)
            except FileExistsError:
                pass  # A concurrent bootstrap won; validate its complete store below.
    require(io.read(base, OWNER, 4096) == current.encoded(owner), 'Foreign production workspace')
    db = io.safe(base, 'objects.git')
    require(gitdir(db) == db and git(db, 'rev-parse', '--is-bare-repository') == 'true'
            and git(db, 'remote', 'get-url', 'origin') == transport.REMOTE, 'Foreign production Git store')
    return base, db


def read_binding(root):
    if io.safe(root, '.git').is_dir():
        return None  # Managed worktrees always have a gitfile.
    state = gitdir(root)
    raw = io.read(state, BINDING, current.LIMIT, missing=True)
    if raw is None:
        return None
    value = io.json_bytes(raw, current.LIMIT)
    require(isinstance(value, dict) and set(value) == {'path', 'repository', 'store', 'role', 'job', 'branch', 'patterns'}
            and value['role'] in ('job', 'tools', 'integration') and isinstance(value['patterns'], list),
            'Unexpected worktree binding; inspect the owned workspace')
    store = io.external(value['store'])
    require(value['path'] == str(root) and value['repository'] == REPO
            and git_root(root) == store and state.parent == store / 'worktrees', 'Worktree ownership differs')
    return value


@contextmanager
def qualification(root, job, *, verify_parent=False):
    """Reuse the published parent of a managed draft after checking the actual ref."""
    if current.qualification.active() and not verify_parent:
        yield
        return
    with current.qualification.operation():
        binding = read_binding(root) if (root / '.git').is_file() else None
        if binding and binding['role'] == 'job':
            require(binding['job'] == job, 'Different qualification worktree')
            head = git(root, 'rev-parse', 'HEAD')
            raw = GitSource(root).read(head, current.path(job), current.LIMIT, missing=True)
            if raw:
                record = current.validate(io.json_bytes(raw, current.LIMIT))
                if record.get('qualification') or verify_parent:
                    require(record['format'] in current.PUBLISHED_FORMATS, 'Expected published PW parent')
                    origin = current.work_assets.work_refs.asset_role(record['work_release'])
                    require(transport.remote_head(root, 'refs/heads/content/pw/' + job) == head and
                            transport.remote_head(root, 'refs/tags/work-prod-' + job, **({'asset_origin': origin} if origin else {})) == record['work_release']['anchor'],
                            'Published qualification source changed')
                    require(record['puzzle_id'] == job, 'Different qualification subject')
                    if origin:
                        info = io.json_bytes(current.work_assets.get('', current.LIMIT, origin=origin), current.LIMIT)
                        require(info.get('full_name') == origin.repository and info.get('id') == origin.repository_id,
                                'Different qualification repository identity')
                    refs = [ref for ref in current.references(record) if 'asset' in ref]
                    release = io.json_bytes(current.work_assets.get('/releases/tags/work-prod-' + job, 4*current.LIMIT,
                                                **({'origin': origin} if origin else {})), 4*current.LIMIT)
                    require(release['id'] == record['work_release']['id'] and release['tag_name'] == 'work-prod-' + job
                            and (not origin or release['target_commitish'] == origin.anchor)
                            and release['prerelease'] and not release['draft'], 'Different qualification release')
                    assets = {asset['id']: asset for asset in release['assets']}
                    for ref in refs:
                        asset = assets.get(ref['asset']['asset_id'])
                        require(asset and asset['name'] == 'original-' + ref['sha256'] and asset['size'] == ref['bytes']
                                and asset['state'] == 'uploaded', 'Different qualification original')
                    current.qualification._published(record)
            elif verify_parent:
                require(transport.remote_head(root, 'refs/heads/content/pw/' + job) is None, 'PW work ref advanced')
        yield


def profile(db, commit, job, role):
    names = set(NORMS)
    if role == 'tools':
        # Imports and method freezes resolve relative to the trusted modules.
        return names | {'tools/*.py', 'tools/puzzle_production/', 'tools/production_workspace/',
                        'content/difficulty-method.json', 'content/categories.json'}
    names.update((*registration.SHARED, current.INDEX, current.path(job), '.gitattributes', '.gitignore'))
    source = GitSource(db)
    index = index_value(source.read(commit, current.INDEX, 8 * current.LIMIT))
    names.update(row['record'] for row in index['entries'])
    raw = source.read(commit, current.path(job), current.LIMIT, missing=True)
    if raw is not None:
        record = current.validate(io.json_bytes(raw, current.LIMIT))
        require(record['puzzle_id'] == job, 'Wrong job record')
        for ref in current.references(record):
            if 'asset' not in ref:
                names.add(ref['file'])
    from tools.puzzle_production import puzzle_catalog
    def selected(name, limit, *, missing=False):
        names.add(name)
        return source.read(commit,name,limit,missing)
    cats,runtime = puzzle_catalog.index(selected,source.puzzle_ids(commit))
    row = next((r for r in runtime['entries'] if r['id']==job),None)
    if row is not None:
        puzzle_catalog.delivery(selected,job,cats,row)
    return names


def changes(root):
    rows = transport.git(root, '--no-optional-locks', '-c', 'core.fsmonitor=false', 'status', '--porcelain=v1', '-z', '--no-renames',
                         '--untracked-files=all', '--ignored=traditional').split(b'\0')
    return [(row[:2], row[3:].decode()) for row in rows if row]


def check_resume_complete(root):
    require(not io.safe(gitdir(root), RESUME_JOURNAL).exists(),
            'Local resume interrupted; rerun the bound PW-LOCAL entry before editing or publishing')


def check_work(root, job, *, resumed=False):
    """Every exceptional local byte belongs to the current draft or its named originals."""
    check_resume_complete(root)
    name = current.path(job)
    raw = io.read(root, name, current.LIMIT, missing=True)
    refs = {}
    if raw:
        record = current.validate(io.json_bytes(raw, current.LIMIT))
        require(record['puzzle_id'] == job, 'Foreign local draft')
        refs = {r['file']: r for r in current.references(record) if current.own(job, r['file'])}
    for status, path in changes(root):
        require((status[:1] in (b' ', b'?', b'!') or resumed and path in (name, current.INDEX))
                and path in {name, current.INDEX, *refs},
                'Unknown staged, modified or untracked path: ' + path)
        if path in refs:
            ref = refs[path]
            require(io.file_hash(root, path, ref['bytes']) == ref['sha256'], 'Changed local original: ' + path)
    if not resumed:
        tree = GitSource(root)
        head = git(root, 'rev-parse', 'HEAD')
        before = tree.read(head, current.INDEX, 8 * current.LIMIT)
        after = io.read(root, current.INDEX, 8 * current.LIMIT)
        if before != after:
            index = index_value(before)
            index['entries'] = sorted([e for e in index['entries'] if e['record'] != name] +
                                      [{'puzzle_id': job, 'revision': 'current', 'record': name}],
                                      key=lambda r: (r['puzzle_id'], r['revision']))
            require(raw and after == current.encoded(index), 'Foreign authoring index edit')


def sparse_lines(db, commit, job, role):
    lines = set()
    for name in profile(db, commit, job, role):
        if role != 'tools':
            name = name.replace('[', r'\[').replace('*', r'\*').replace('?', r'\?')
        lines.add('/' + name)
    return sorted(lines)


def sparse_path(root):
    return io.external(git(root, 'rev-parse', '--path-format=absolute', '--git-path', 'info/sparse-checkout'))


def check_sparse_extension(root, commit, name, *, integration):
    target = io.safe(root, name)
    if not target.exists():
        return
    message = 'Occupied sparse extension: ' + name
    require(integration and target.is_file(), message)
    entry = transport.git(root, '--literal-pathspecs', 'ls-tree', '-z', commit, '--', name)
    raw_name = name.encode()
    require(entry.count(b'\0') == 1 and entry.endswith(b'\t' + raw_name + b'\0'), message)
    mode, kind, oid = entry.split(b'\t', 1)[0].split()
    require(mode in (b'100644', b'100755') and kind == b'blob', message)
    index = transport.git(root, '--literal-pathspecs', 'ls-files', '--stage', '-z', '--', name)
    require(index == b' '.join((mode, oid, b'0')) + b'\t' + raw_name + b'\0', message)
    if git(root, 'config', '--bool', 'core.filemode') == 'true':
        require(bool(target.stat().st_mode & stat.S_IXUSR) == (mode == b'100755'), message)
    raw = io.read(root, name, content.LIMIT)
    require(transport.git(root, 'hash-object', '--stdin', data=raw).strip() == oid, message)


def open_tree(base, db, leaf, commit, job, role, branch=None):
    path = io.safe(base, leaf)
    binding = {'repository': REPO, 'store': str(db), 'path': str(path), 'role': role,
               'job': job if role != 'tools' else None, 'branch': branch}
    if path.exists():
        owner = read_binding(path) if (path / '.git').is_file() else None
        require(owner and {k: owner.get(k) for k in binding} == binding, 'Foreign or incomplete worktree: ' + str(path))
        require(git(path, 'rev-parse', 'HEAD') == commit and
                git(path, 'rev-parse', '--abbrev-ref', 'HEAD') == (branch or 'HEAD'), 'Different worktree revision or branch')
        require(git(path, 'config', '--worktree', '--bool', 'core.sparseCheckout') == 'true', 'Expected sparse worktree')
        if role == 'job':
            check_work(path, job)
        else:
            require(not changes(path), 'Unexpected files in ' + role + ' worktree')
        active = sparse_path(path).read_text(encoding='utf-8').splitlines()
        needed = sparse_lines(db, commit, job, role)
        prior = owner['patterns']
        expanded = sorted(set(prior) | set(needed))
        require(sorted(active) in (prior, expanded), 'Sparse profile changed outside this workspace')
        if expanded != prior:
            # A committed registration can already have materialized new paths.
            # Only exact integration bytes at the checked commit may be adopted.
            additions = sorted(set(expanded) - set(prior))
            extending = sorted(active) == prior
            if extending or role == 'integration':
                for line in additions:
                    name = line[1:].replace(r'\[', '[').replace(r'\*', '*').replace(r'\?', '?')
                    check_sparse_extension(path, commit, name, integration=role == 'integration')
            if extending:
                transport.git(path, 'sparse-checkout', 'add', '--stdin', data=('\n'.join(additions) + '\n').encode())
            require(sorted(sparse_path(path).read_text(encoding='utf-8').splitlines()) == expanded,
                    'Sparse extension not confirmed')
            owner['patterns'] = expanded
            current._atomic(gitdir(path), BINDING, current.encoded(owner))
        return path
    lines = sparse_lines(db, commit, job, role)
    with writer(io.safe(base, 'administration.lock'), wait=True):
        git(db, 'worktree', 'add', '--no-checkout', *(['-b', branch] if branch else ['--detach']), str(path), commit)
    require(git_root(path) == db, 'Different common Git directory')
    git(path, 'config', '--worktree', 'core.sparseCheckout', 'true')
    git(path, 'config', '--worktree', 'core.sparseCheckoutCone', 'false')
    sparse = sparse_path(path)
    sparse.parent.mkdir(exist_ok=True)
    write_new(sparse, ('\n'.join(lines) + '\n').encode())
    git(path, 'read-tree', '-mu', 'HEAD')
    write_new(gitdir(path) / BINDING, current.encoded({**binding, 'patterns': lines}))
    return path


def inbox_job_leaf(base, db, job, parent):
    # Legacy replacement leaves remain independently owned by this job.
    from .production_worktree_publish import JOURNAL
    canonical = io.safe(base, 'job-' + job)
    prefix = 'inbox-' + job + '.'
    candidates = []
    for path in (canonical, *sorted(base.glob(prefix + '*'))):
        if not path.exists():
            continue
        if path != canonical:
            check_commit(path.name[len(prefix):])
        path = io.safe(base, path.name)
        owner = read_binding(path) if io.safe(path, '.git').is_file() else None
        require(owner and owner['store'] == str(db) and owner['job'] == job and owner['role'] == 'job'
                and owner['branch'] is None and git(path, 'rev-parse', '--abbrev-ref', 'HEAD') == 'HEAD',
                'Fremder Import-Arbeitsbaum. Vorhandene Dateien prüfen.')
        require(not io.safe(gitdir(path), JOURNAL).exists(),
                'Offene Publikation zuerst im ursprünglichen Empfangsauftrag klären.')
        head = git(path, 'rev-parse', 'HEAD')
        if head == parent:
            return path.name
        try:
            git(path, 'merge-base', '--is-ancestor', head, parent)
        except subprocess.CalledProcessError:
            continue
        distance = int(git(path, 'rev-list', '--count', head + '..' + parent))
        candidates.append((distance, path.name))
    require(candidates or canonical.exists() or not any(base.glob(prefix + '*')),
            'No owned Import worktree on the published lineage; preserve the existing worktrees')
    return min(candidates)[1] if candidates else canonical.name


def prepare(root, job, tools_commit, main, expected, *, integration=None, integration_head=None,
            originals=False, repository=REPO, inbox=False, abandoned=None):
    current.path(job)
    require(not GIT_PATH_OVERRIDES.intersection(os.environ),
            'Git workspace overrides are active; clear the Git path overrides and retry')
    require(not originals or expected, 'Originals require an exact published work commit')
    for oid in (tools_commit, main, expected, integration_head):
        if oid is not None:
            check_commit(oid)
    require(integration_head is None or integration is not None, 'Expected integration branch')
    if integration is not None:
        require(integration.startswith('content/') and not integration.startswith('content/pw/'),
                'Expected separate content integration branch')
    base, db = store_for(root, repository)
    with job_writer(db, job):
        def check_refs():
            require(transport.remote_head(db, 'refs/heads/main') == main and
                    transport.remote_head(db, 'refs/heads/content/pw/' + job) == expected,
                    'Main or work ref changed; refresh pinned commits')
            if integration:
                git(db, 'check-ref-format', 'refs/heads/' + integration)
                require(transport.remote_head(db, 'refs/heads/' + integration) == integration_head,
                        'Integration ref changed; bind its actual head')
        check_refs()
        transport.git(db, 'fetch', '--no-tags', '--no-write-fetch-head', '--', transport.REMOTE,
                      *sorted({main, tools_commit, expected or main, integration_head or main}))
        check_refs()
        with writer(io.safe(base, 'administration.lock'), wait=True):
            tracking = 'refs/remotes/origin/main'
            old_main = git(db, 'for-each-ref', '--format=%(objectname)', tracking)
            if old_main != main:
                if old_main:
                    git(db, 'merge-base', '--is-ancestor', old_main, main)
                git(db, 'update-ref', tracking, main, old_main or '0' * 40)
        if integration_head:
            git(db, 'merge-base', '--is-ancestor', main, integration_head)
        from . import production_worktree_publish as publication, production_worktree_resume as resume
        leaf = inbox_job_leaf(base, db, job, expected or main) if inbox else 'job-' + job
        data = io.safe(base, leaf)

        from . import work_publish as publisher

        def check_resume_refs():
            check_refs()
            require(not publisher.pending_claim(gitdir(data), job),
                    'Own catalog operation pending; resume its original publisher')

        if data.exists():
            owner = read_binding(data)
            require(owner and owner['store'] == str(db) and owner['role'] == 'job' and owner['job'] == job and
                    owner['branch'] is None and git(data, 'rev-parse', '--abbrev-ref', 'HEAD') == 'HEAD',
                    'Foreign worktree or wrong job branch; use the owned detached workspace')
            state = gitdir(data)
            if io.safe(state, publication.JOURNAL).exists():
                require(not inbox, 'Open Inbox publication; retry its original activated order')
                publication.recover(data, job, expected, main, check_refs)
            head = git(data, 'rev-parse', 'HEAD')
            pending = io.safe(state, RESUME_JOURNAL).exists()
            if expected is not None and (originals or head != expected or pending):
                try:
                    resume.resume(data, job, expected, originals=originals, check_refs=check_resume_refs)
                except resume.UnsecuredWork:
                    if not (inbox and not pending and head != expected and
                            abandoned == {'leaf': leaf, 'parent': head}):
                        raise
                    # A specifically revoked stale build remains intact.
                    leaf = 'inbox-' + job + '.' + expected
                    check_refs()
                    data = open_tree(base, db, leaf, expected, job, 'job')
                    if originals:
                        resume.resume(data, job, expected, originals=True, check_refs=check_resume_refs)
            else:
                data = open_tree(base, db, leaf, expected or main, job, 'job')
        else:
            data = open_tree(base, db, leaf, expected or main, job, 'job')
            if originals:
                resume.resume(data, job, expected, originals=True, check_refs=check_resume_refs)
        check_refs()
        with writer(io.safe(db, 'tools-' + tools_commit + '.lock'), wait=True):
            toolbox = open_tree(base, db, 'tools-' + tools_commit, tools_commit, job, 'tools')
        result = {'store': str(db), 'tools': str(toolbox), 'tool_commit': tools_commit, 'job': str(data),
                  'data_commit': expected or main, 'main': main, 'temporary': str(io.safe(base, 'tmp'))}
        if integration:
            result['integration'] = str(open_tree(base, db, 'integration-' + job, integration_head or main,
                                                  job, 'integration', integration))
        return result


def recovery_target(base, db, job, main):
    """Open one reusable clean, detached target in the existing PW store."""
    check_commit(main)
    leaf = 'recovery-' + job
    target = io.safe(base, leaf)
    if target.exists():
        old = git(target, 'rev-parse', 'HEAD')
        open_tree(base, db, leaf, old, job, 'integration')
        git(db, 'merge-base', '--is-ancestor', old, main)
        if old != main:
            git(target, 'checkout', '--detach', main)
    return open_tree(base, db, leaf, main, job, 'integration')


def check_product(root, job, commit):
    binding = read_binding(root)
    if binding is None:
        return
    require(binding['role'] == 'job' and binding['job'] == job, 'Wrong completion worktree')
    product = io.safe(Path(binding['store']).parent, 'integration-' + job)
    owner = read_binding(product)
    require(owner and owner['store'] == binding['store'] and owner['role'] == 'integration'
            and owner['job'] == job and git(product, 'rev-parse', 'HEAD') == commit and
            git(product, 'rev-parse', '--abbrev-ref', 'HEAD') == owner['branch'] and not changes(product),
            'Completion requires the clean committed product worktree of this job')


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('job')
    cli.add_argument('--root', type=Path, required=True)
    cli.add_argument('--tools', required=True)
    cli.add_argument('--main', required=True)
    cli.add_argument('--expected', required=True, help='Full work commit or new')
    cli.add_argument('--originals', action='store_true', help='Reconstruct the pinned local draft and its originals')
    cli.add_argument('--integration', help='Owned content integration branch')
    cli.add_argument('--integration-head', help='Full head of an existing integration ref')
    cli.add_argument('--auth', choices=('env', 'GH_TOKEN', 'GITHUB_TOKEN', 'gh'), help='Explicit Git and original-read credential')
    args = cli.parse_args()
    try:
        from contextlib import nullcontext
        from . import work_publish
        from .puzzle_production.github_rest import TOKEN_NAMES
        auth = nullcontext()
        if args.auth:
            token = work_publish.select_token(args.auth)
            for key in TOKEN_NAMES:
                os.environ.pop(key, None)
            auth = work_publish.publisher_auth(args.auth, token)
        with auth:
            result = prepare(args.root, args.job, args.tools, args.main,
                             None if args.expected == 'new' else args.expected,
                             integration=args.integration, integration_head=args.integration_head, originals=args.originals)
        print(json.dumps(result))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        cli.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
