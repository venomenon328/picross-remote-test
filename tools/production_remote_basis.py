"""Check the immutable Git histories between request origin, worker tools and phase basis."""
from base64 import b64decode
import re

from . import ci_paths, ci_production_plan as plans, production_remote_reader as reader
from .puzzle_production import authoring_builder, catalog_io as io, current_authoring as current
from .puzzle_production import puzzle_catalog, puzzle_record
from .production_workspace.sources import check_commit

require = reader.require
PLANNING = frozenset({'tools/plan_web/chapters.json', 'tools/plan_web/candidates.json',
                      'tools/plan_web/puzzles.json'})


class History:
    """Cache only addressed Git objects. Mutable refs and repository facts are always read live."""
    def __init__(self, get):
        self.get = get
        self.commits = {}
        self.trees = {}

    def commit(self, oid):
        check_commit(oid)
        if oid not in self.commits:
            row = self.get('git/commits/' + oid)
            require(row['sha'] == oid and isinstance(row['parents'], list), 'Missing Git commit ' + oid)
            self.commits[oid] = (check_commit(row['tree']['sha']),
                                 tuple(check_commit(p['sha']) for p in row['parents']))
        return self.commits[oid]

    def tree(self, oid):
        if oid is None:
            return {}
        if oid not in self.trees:
            row = self.get('git/trees/' + check_commit(oid))
            require(row['sha'] == oid and row['truncated'] is False, 'Incomplete Git tree ' + oid)
            entries = {}
            for entry in row['tree']:
                name, mode = entry['path'], entry['mode']
                require(name and name not in entries and '/' not in name and '\0' not in name
                        and name not in ('.', '..'), 'Invalid Git tree member')
                kind = {'040000': 'tree', '160000': 'commit'}.get(mode, 'blob')
                require(entry['type'] == kind, 'Invalid Git object type')
                entries[name] = (mode, check_commit(entry['sha']))
            require(reader.tree_id(entries) == oid, 'Git tree differs from its object ID: ' + oid)
            self.trees[oid] = entries
        return self.trees[oid]

    def member(self, commit, path):
        member = ('040000', self.commit(commit)[0])
        for name in path.split('/'):
            if member is None:
                return None
            require(member[0] == '040000', 'Expected directory at ' + path)
            member = self.tree(member[1]).get(name)
        return member

    def read(self, commit, name, limit, missing=False):
        entry = self.member(commit, name)
        if missing and entry is None:
            return None
        require(entry is not None and entry[0] == '100644', 'Missing regular file ' + name)
        oid = entry[1]
        row = self.get('git/blobs/' + oid)
        require(row['sha'] == oid and row['encoding'] == 'base64' and 0 <= row['size'] <= limit,
                'Invalid Git blob at ' + name)
        raw = b64decode(''.join(row['content'].splitlines()), validate=True)
        require(len(raw) == row['size'] and reader.object_id('blob', raw) == oid, 'Changed blob at ' + name)
        return raw

    def changes(self, before, after, prefix=''):
        left, right = self.tree(before), self.tree(after)
        for name in sorted(left.keys() | right.keys()):
            old, new = left.get(name), right.get(name)
            if old == new:
                continue
            path = prefix + name
            if all(item is None or item[0] == '040000' for item in (old, new)):
                yield from self.changes(old and old[1], new and new[1], path + '/')
            else:
                require(all(item is None or item[0] == '100644' for item in (old, new)),
                        'Nonregular or replaced Git path: ' + path)
                yield path

    def introduced(self, base, tip):
        if base == tip:
            return []
        def comparison(start, end):
            return self.get(f'compare/{start}...{end}?per_page=1&page=1')
        compared = comparison(base, tip)
        require(compared['status'] == 'ahead' and compared['base_commit']['sha'] == base
                and compared['merge_base_commit']['sha'] == base, f'Divergent Main history {base}..{tip}')
        count = compared['total_commits']
        require(type(count) is int and count > 0 and compared['ahead_by'] == count, 'Incomplete commit comparison')
        # Walk actual parent links, including side histories. The compare endpoint's file list is capped.
        pending, seen, boundary = [tip], set(), {base}
        while pending:
            oid = pending.pop()
            if oid in seen or oid in boundary:
                continue
            tree, parents = self.commit(oid)
            # Side histories may fork before the origin. Prove an older boundary independently.
            if oid != tip:
                relation = comparison(base, oid)
                require(relation['base_commit']['sha'] == base, 'Different comparison base')
                if relation['status'] == 'behind' and relation['merge_base_commit']['sha'] == oid:
                    boundary.add(oid)
                    continue
            require(parents and len(seen) < count, 'Missing or inconsistent Main history at ' + oid)
            seen.add(oid)
            pending.extend(parents)
        require(len(seen) == count, 'Incomplete introduced history')
        return sorted(seen)

    def runtime(self, commit):
        directory = self.member(commit, puzzle_record.DIRECTORY)
        require(directory is None or directory[0] == '040000', 'Invalid puzzle record inventory')
        ids = set()
        for name, (mode, _) in self.tree(directory and directory[1]).items():
            identifier = name.removesuffix('.json')
            require(mode == '100644' and puzzle_record.path(identifier) == puzzle_record.DIRECTORY + '/' + name,
                    'Invalid puzzle record inventory: ' + name)
            ids.add(identifier)
        return puzzle_catalog.index(lambda name, limit: self.read(commit, name, limit), ids)

    def classify(self, before, after, req, protected):
        paths = set(self.changes(self.commit(before)[0], self.commit(after)[0]))
        require(not paths.intersection(protected), 'Bound source changed: ' + ', '.join(sorted(paths & protected)))
        classes = set()
        planning = {p for p in paths if p in PLANNING or ci_paths.idea_request_path(p)}
        if planning:
            classes.add('planning')
        paths -= planning
        carried_plan = plans.PLAN_PATH in paths
        paths.discard(plans.PLAN_PATH)
        if plans.RUNTIME in paths or any(p.startswith(('content/puzzles/', 'game/')) for p in paths):
            classes.update(self.foreign_products(before, after, req['job'], paths))
        if current.INDEX in paths:
            def index(oid):
                return {r['record']: r for r in authoring_builder.index_value(
                    self.read(oid, current.INDEX, 8 * current.LIMIT))['entries']}
            left, right = index(before), index(after)
            for path in left.keys() ^ right.keys():
                require(path in paths and (self.member(before, path) is None) == (path not in left)
                        and (self.member(after, path) is None) == (path not in right)
                        and path == current.path((left.get(path) or right[path])['puzzle_id']),
                        'Unbound authoring index edit: ' + path)
            require(left.keys() != right.keys(), 'Unexplained authoring index change')
            paths.remove(current.INDEX)
        for path in sorted(paths):
            match = re.fullmatch(r'content/authoring/(pz-[a-z0-9][a-z0-9-]{0,59})/current/record\.json', path)
            require(match and match[1] != req['job'], 'Unqualified Main change: ' + path)
            for revision in (before, after):
                raw = self.read(revision, path, current.LIMIT, missing=True)
                if raw is not None:
                    record = current.validate(io.json_bytes(raw, current.LIMIT))
                    require(record['puzzle_id'] == match[1], 'Foreign authoring record at ' + path)
            classes.add('foreign-authoring')
        require(not carried_plan or classes, 'Unaccompanied package plan: ' + plans.PLAN_PATH)
        return classes

    def foreign_products(self, before, after, own_job, paths):
        old_catalog, old = self.runtime(before)
        catalog, new = self.runtime(after)
        require(old_catalog == catalog, 'Changed categories: ' + plans.RUNTIME)
        old_rows = {r['id']: r for r in old['entries']}
        new_rows = {r['id']: r for r in new['entries']}
        qualified = set()
        for identifier in old_rows.keys() | new_rows.keys():
            old_row, new_row = old_rows.get(identifier), new_rows.get(identifier)
            names = {puzzle_record.path(identifier), 'game/data/content/' + identifier + '.json'}
            for directory, suffixes in (('content', ('.png', '.svg', '.txt')),
                                        ('backgrounds', ('.png', '.txt')), ('catalog', ('-ui100.png', '-ui125.png'))):
                names.update('game/art/' + directory + '/' + identifier + suffix for suffix in suffixes)
            touched = names & paths
            if old_row == new_row and not touched:
                continue
            require(identifier != own_job and touched, 'Foreign integration collides with reserved identity or path: ' + identifier)
            deliveries = []
            for commit, row in ((before, old_row), (after, new_row)):
                if row is None:
                    deliveries.append(set())
                    continue
                require(row['key'] == row['save_slot'] == identifier and
                        row['definition'] == 'data/content/' + identifier + '.json' and
                        row['reveal'] in ('art/content/' + identifier + '.png', 'art/content/' + identifier + '.svg'),
                        'Unexpected foreign delivery paths: ' + identifier)
                def read(name, limit, missing=False):
                    return self.read(commit, name, limit, missing)
                delivery = puzzle_catalog.delivery(read, identifier, catalog, row)
                files = {path for path, ref in delivery['files'].items() if ref is not None}
                require(files <= names, 'Noncanonical foreign delivery: ' + identifier)
                deliveries.append(files)
            previous, following = deliveries
            require(touched <= previous | following and (previous ^ following) <= touched and
                    all(self.member(before, p) is None for p in following - previous) and
                    all(self.member(after, p) is None for p in previous - following),
                    'Incomplete or occupied foreign delivery: ' + identifier)
            qualified.update(touched)
        if plans.RUNTIME in paths:
            require(qualified and old_rows != new_rows, 'Unexplained runtime edit: ' + plans.RUNTIME)
            paths.remove(plans.RUNTIME)
        paths.difference_update(qualified)
        return {'foreign-integration'} if qualified else set()

    def check_product_parent(self, req, parent, basis):
        protected = self.request_paths(req)
        for oid in self.introduced(parent, basis):
            _, parents = self.commit(oid)
            self.classify(parents[0], oid, req, protected)

    def request_paths(self, req):
        raw = self.read(req['expected'], current.path(req['job']), current.LIMIT)
        require(io.checksum(raw) == req['record_sha256'], 'Different origin record bytes')
        record = current.validate(io.json_bytes(raw, current.LIMIT))
        require(record['puzzle_id'] == req['job'] and record['format'] in current.PUBLISHED_FORMATS,
                'Different request source generation')
        return {r['file'] for r in current.references(record)} | {current.path(req['job'])}

    def compatible(self, req, execution, basis, protected):
        repo = self.get('')
        require(repo['full_name'] == req['repository'] and repo['id'] == reader.REPOSITORIES[req['repository']]
                and repo['default_branch'] == 'main', 'Different Main repository')
        classes = set()
        for oid in (req['main'], execution, basis):
            self.commit(oid)
        for base, tip in ((req['main'], execution), (execution, basis)):
            for oid in self.introduced(base, tip):
                _, parents = self.commit(oid)
                try:
                    classes.update(self.classify(parents[0], oid, req, protected))
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f'Main conflict at {oid}: {exc}') from exc
        return sorted(classes)
