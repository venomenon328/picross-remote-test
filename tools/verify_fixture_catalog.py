"""Validate the fixture using the authoritative reader from the CAT-CONS delivery."""
from contextlib import contextmanager
import json
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = '27fd63c5dda480d8fac1876a4d6371fa1b251a39'


@contextmanager
def pinned_reader():
    with tempfile.TemporaryDirectory(prefix='fixture-catalog-') as temporary:
        reader = Path(temporary)
        def git(*args):
            subprocess.run(['git', '-C', str(reader), *args], check=True)
        git('init', '-q')
        git('remote', 'add', 'origin', 'https://github.com/venomenon328/picross.git')
        git('config', 'remote.origin.promisor', 'true')
        git('config', 'remote.origin.partialclonefilter', 'blob:none')
        git('fetch', '--quiet', '--no-tags', '--depth=1', '--filter=blob:none', 'origin', SOURCE)
        git('checkout', '-q', 'FETCH_HEAD', '--', 'tools')
        yield reader


def production_plan(root, base, head, branch):
    with pinned_reader() as reader:
        result = subprocess.check_output([sys.executable, '-I', '-c', """
import sys, json
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / 'tools'))
from ci_modular import load_plan
result = load_plan(sys.argv[3], sys.argv[4], 'pull_request', repository='venomenon328/picross-remote-test',
                   branch=sys.argv[5], root=Path(sys.argv[2]))
print(json.dumps(result))
""", str(reader), str(root.resolve()), base, head, branch], text=True)
        return json.loads(result)


def verify(root):
    with pinned_reader() as reader:
        # Use isolated mode so no fixture module or environment path shadows the pinned reader.
        subprocess.run([sys.executable, '-I', '-c', """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tools.production_workspace.sources import GitSource
from tools.puzzle_production import puzzle_catalog
source = GitSource(Path(sys.argv[2]))
read = lambda name, limit, missing=False: source.read(sys.argv[3], name, limit, missing=missing)
ids = source.puzzle_ids(sys.argv[3])
cats, registry = puzzle_catalog.index(read, ids)
for row in registry['entries']:
    puzzle_catalog.delivery(read, row['id'], cats, row)
print('Verified synthetic records, runtime projection and original asset hashes:', len(ids))
""", str(reader), str(root.resolve()), subprocess.check_output(
            ['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()], check=True)
