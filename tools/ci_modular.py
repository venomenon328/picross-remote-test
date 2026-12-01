"""Package-selected CI. Originals are verified in the producing job, not archived by default."""
from __future__ import annotations

import argparse
from datetime import date
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

from ci_paths import content_path
import ci_production_plan as production_plan

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PLAN_PATH = production_plan.PLAN_PATH
FORMAT = 'development-ci-plan/v1'
NATIVE = ('core', 'history', 'catalog', 'completion', 'adapters', 'graphics', 'export')
PRODUCTION = ('solver', 'images', 'adapter', 'catalog')
MODULES = ('tools', 'preflight', 'delivery', 'sync.server', *(f'native.{g}' for g in NATIVE),
           *(f'production.{g}' for g in PRODUCTION))
CORE_PATHS = {Path(__file__).resolve().relative_to(ROOT).as_posix(), 'tools/test_ci_modular.py',
              '.github/workflows/ci-modular.yml', 'tools/build_main_player.py', 'tools/ci_paths.py',
              'tools/ci_production_plan.py'}
SOFT_SECONDS = 600
GRAPHICS_ORIGINALS = PurePosixPath('native/groups/graphics/hs186')
WEB_REVIEW_FILE = 'web-review.zip'


def strict_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('Duplicate JSON key: ' + key)
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=pairs,
                      parse_constant=lambda value: (_ for _ in ()).throw(ValueError('Non-finite JSON number')))


def text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Missing ' + name)
    return value


def selected_modules(value):
    if (not isinstance(value, list) or any(not isinstance(v, str) or v not in MODULES for v in value)
            or len(value) != len(set(value))):
        raise ValueError('Unknown or duplicate CI module')
    return [module for module in MODULES if module in value]


def validate_package(plan, changed, *, repository, today=None):
    if (not isinstance(plan, dict) or set(plan) != {'format', 'issue', 'package', 'modules', 'purpose',
            'omitted', 'test_changes', 'core_change', 'evidence'} or plan['format'] != FORMAT):
        raise ValueError('Missing or unsupported package plan')
    if not re.fullmatch(r'https://github\.com/' + re.escape(repository) + r'/issues/[1-9][0-9]*', plan['issue']):
        raise ValueError('Issue must belong to this repository')
    for name in ('package', 'purpose', 'omitted'):
        text(plan[name], name)
    selected_modules(plan['modules'])
    if CORE_PATHS.intersection(changed):
        text(plan['core_change'], 'reason for a core change')
    elif plan['core_change'] is not None and not isinstance(plan['core_change'], str):
        raise ValueError('Invalid core change')
    rows = plan['test_changes']
    if not isinstance(rows, list):
        raise ValueError('Missing test lifecycle decisions')
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {'path', 'disposition', 'reason'}
                or row['disposition'] not in {'core', 'change-scoped', 'temporary', 'remove'}):
            raise ValueError('Invalid test lifecycle decision')
        path = text(row['path'], 'test path')
        if path in seen or path not in changed:
            raise ValueError('Duplicate or unchanged lifecycle path: ' + path)
        seen.add(path)
        text(row['reason'], 'test purpose/retirement')
    required = {p for p in changed if re.search(r'(^|/)(test_[^/]+\.py|[^/]*_test\.py)$', p)
                or p.startswith('game/tests/')}
    if required - seen:
        raise ValueError('Missing lifecycle decisions: ' + ', '.join(sorted(required - seen)))
    evidence = plan['evidence']
    if not isinstance(evidence, dict) or set(evidence) != ({'mode', 'purpose', 'expires'} if evidence.get('mode') == 'none' else {'mode', 'purpose', 'expires', 'files'}):
        raise ValueError('Missing evidence lifecycle')
    if evidence['mode'] == 'none':
        if evidence['purpose'] is not None or evidence['expires'] is not None:
            raise ValueError('Unused evidence must not declare retention')
    elif evidence['mode'] in {'failure', 'review'}:
        text(evidence['purpose'], 'evidence recipient and purpose')
        files = evidence['files']
        parts = {'player', 'source', *plan['modules']}
        if not isinstance(files, dict) or not files or set(files) - parts:
            raise ValueError('Select exact review files by execution part')
        for paths in files.values():
            if (not isinstance(paths, list) or not paths or
                    any(not isinstance(p, str) or not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9._/-]*', p)
                        or any(part in ('', '.', '..') for part in p.split('/')) for p in paths)
                    or len(set(paths)) != len(paths)):
                raise ValueError('Select unique relative filenames without patterns')
        expires = date.fromisoformat(text(evidence['expires'], 'evidence deadline'))
        if expires.isoformat() != evidence['expires'] or expires <= (today or date.today()):
            raise ValueError('Expired evidence request')
    else:
        raise ValueError('Unknown evidence mode')
    return plan


def git(*args, root=ROOT):
    return subprocess.check_output(['git', *args], cwd=root).decode('utf-8').strip()


def player_requirement(paths, modules, *, event, nonregular=()):
    """Exempt only actual documents/inert puzzle output, never mixed code changes."""
    if event == 'workflow_dispatch':
        return {'required': True, 'reason': 'Explicit manual build'}
    if any(m == 'preflight' or m == 'delivery' or m.startswith('native.') for m in modules):
        return {'required': True, 'reason': 'Explicit player/toolchain module'}
    def document(path):
        suffix = PurePosixPath(path).suffix.lower()
        return (suffix == '.md' and (path.startswith(('docs/', 'game/', 'tools/', '.github/')) or '/' not in path)
                or path.startswith('docs/') and suffix in {'.html', '.css', '.txt', '.png', '.jpg', '.jpeg', '.svg', '.webp', '.pdf'})
    server = any(p.startswith('server/') for p in paths)
    if server and not nonregular and all(p == PLAN_PATH or document(p) or
            re.fullmatch(r'server/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+', p)
            and not {'.', '..'}.intersection(p.split('/')) for p in paths):
        return {'required': False, 'reason': 'Only regular server files, documents and package plan'}
    if (paths and not nonregular and all(p == PLAN_PATH or content_path(p) or document(p) for p in paths)):
        return {'required': False, 'reason': 'Only documents and/or inert puzzle production; no player build'}
    return {'required': True, 'reason': 'Development changes or no safely classifiable diff'}


def changed_metadata(base, head, *, root):
    return production_plan.changed_metadata(base, head, root=root)


def load_plan(base, head, event, *, modules='', repository='venomenon328/picross', branch=None, root=ROOT):
    for sha in (base, head):
        if not re.fullmatch('[0-9a-f]{40}', sha):
            raise ValueError('A full base/head SHA is required')
    if event not in {'pull_request', 'push', 'workflow_dispatch'}:
        raise ValueError('Unsupported CI event')
    checkout = git('rev-parse', 'HEAD', root=root)
    changed = changed_metadata(base, head, root=root)
    nonregular = [p for p, modes in changed.items() if set(modes[:2]) - {'000000', '100644'}]
    if event == 'pull_request':
        # Read the PR head, never a working file or an inherited plan on main.
        raw = git('show', f'{head}:{PLAN_PATH}', root=root)
        previous = subprocess.run(['git', 'show', f'{base}:{PLAN_PATH}'], cwd=root,
                                  capture_output=True, text=True)
        if previous.returncode == 0 and raw == previous.stdout.strip():
            raise ValueError('Inherited package plan: update .ci/package.json for this PR')
        candidate = strict_json(raw)
        if isinstance(candidate, dict) and candidate.get('format') == production_plan.FORMAT:
            def read(path, *, old=False, raw=False):
                sha = base if old else head
                data = subprocess.check_output(['git', 'show', f'{sha}:{path}'], cwd=root)
                return data if raw else strict_json(data)

            package = production_plan.validate(candidate, changed, branch, read)
        else:
            package = validate_package(candidate, changed, repository=repository)
        selected = selected_modules(package['modules'])
        if modules:
            raise ValueError('PR modules come exclusively from its package plan')
    else:
        if event == 'push' and modules:
            raise ValueError('Main push runs only the core')
        selected = selected_modules(modules.split(',') if modules else [])
        # A dispatch is an explicit selection, not permission to reuse old review uploads.
        package = {'package': 'manual' if event == 'workflow_dispatch' else 'main',
                   'purpose': 'Explicit module dispatch' if selected else 'Core integration',
                   'evidence': {'mode': 'none', 'purpose': None, 'expires': None}}
        raw = json.dumps(package, sort_keys=True)
    return {'format': 'development-ci-run/v1', 'source_head': head, 'base_commit': base,
            'tested_checkout': checkout, 'event': event, 'run_id': os.environ.get('GITHUB_RUN_ID', 'local'),
            'run_attempt': os.environ.get('GITHUB_RUN_ATTEMPT', '1'), 'modules': selected,
            'player': player_requirement(changed, selected, event=event, nonregular=nonregular),
            'package': package, 'plan_sha256': hashlib.sha256(raw.encode()).hexdigest()}


def original_plan():
    event = os.environ.get('GITHUB_EVENT_NAME', '')
    payload = strict_json(Path(os.environ['GITHUB_EVENT_PATH']).read_text())
    repository = text(payload.get('repository', {}).get('full_name'), 'repository identity')
    branch = None
    if event == 'pull_request':
        branch = payload['pull_request']['head'].get('ref')
        base, head = payload['pull_request']['base']['sha'], payload['pull_request']['head']['sha']
        modules = ''
    else:
        head = os.environ['GITHUB_SHA']
        base = payload.get('before') or head
        if base == '0' * 40:
            base = head
        modules = payload.get('inputs', {}).get('modules', '') if event == 'workflow_dispatch' else ''
    if git('rev-parse', 'HEAD') != os.environ['GITHUB_SHA']:
        raise ValueError('Checkout differs from the original event SHA')
    if event == 'pull_request':
        parents = git('show', '-s', '--format=%P', 'HEAD').split()
        if parents != [base, head]:
            raise ValueError('Test merge does not bind the original base and head')
    elif event == 'push' and base != head:
        present = subprocess.run(['git', 'cat-file', '-e', base + '^{commit}'], cwd=ROOT,
                                 capture_output=True)
        if present.returncode:
            # Multi-commit pushes may put the original before-SHA outside depth=2.
            git('fetch', '--no-tags', '--depth=1', 'origin', base)
    return load_plan(base, head, event, modules=modules, repository=repository, branch=branch)


def summary(message):
    print(message, flush=True)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
            stream.write(message + '\n')


def command(args, name, work, rows, *, cwd=ROOT, env=None):
    started = time.monotonic()
    log = work / (name + '.log')
    with log.open('w', encoding='utf-8') as stream:
        process = subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, bufsize=1)
        try:
            for line in process.stdout:
                stream.write(line)
                print(line, end='', flush=True)
            result = process.wait()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    rows.append({'module': name, 'exit_code': result, 'seconds': round(time.monotonic() - started, 3)})
    if result:
        raise ValueError(f'{name} failed with exit {result}')


def legacy_binding(plan):
    import native_contract
    import production_contract
    native = [g for g in NATIVE if 'native.' + g in plan['modules']]
    production = [g for g in PRODUCTION if 'production.' + g in plan['modules']]
    return {**plan, 'native_groups': native, 'native_expected': native_contract.coverage(native),
            'production_groups': production, 'production_expected': production_contract.coverage(production)}


def copy_file(source, destination):
    if source.is_symlink() or not source.is_file():
        raise ValueError('Unsafe diagnostic file: ' + str(source))
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def extract_player(archive, destination):
    with zipfile.ZipFile(archive) as zipped:
        names = zipped.namelist()
        if len(names) != len(set(names)):
            raise ValueError('Duplicate player members')
        for info in zipped.infolist():
            path = PurePosixPath(info.filename)
            if (path.is_absolute() or '..' in path.parts or '\\' in info.filename
                    or (info.external_attr >> 16) & 0o170000 == 0o120000):
                raise ValueError('Unsafe player archive')
        # The native archive also contains its technical product report.
        # Reuse only runtime files, user guidance and licenses in the download.
        for info in zipped.infolist():
            if (info.filename in {'picross-p1.exe', 'picross-p1.console.exe',
                                  'picross-p1.pck', 'README.txt', 'SPIELANLEITUNG.md'}
                    or info.filename.startswith('licenses/')):
                zipped.extract(info, destination)
    required = ('picross-p1.exe', 'picross-p1.console.exe', 'picross-p1.pck')
    if not all((destination / p).is_file() and (destination / p).stat().st_size > 0 for p in required):
        raise ValueError('Missing or empty Windows player exports')


def retain_evidence(evidence, success, *, today=None):
    if evidence['mode'] == 'none':
        return False
    if date.fromisoformat(evidence['expires']) <= (today or date.today()):
        return False
    return evidence['mode'] == 'review' or not success


def build_review_web(source_head, work, cache, rows):
    """Export the product head for manual review, independent of the CI test merge."""
    checkout = work / 'web-source'
    delivery = work / 'web-download'
    site = work / 'web-site'
    git('worktree', 'add', '--detach', str(checkout), source_head)
    try:
        if git('rev-parse', 'HEAD', root=checkout) != source_head:
            raise ValueError('Web review export checkout differs from source head')
        command([sys.executable, 'tools/build_web_player.py', '--cache-dir', str(cache),
                 '--output-dir', str(site)], 'web-review', work, rows, cwd=checkout)
        manifest = strict_json((site / 'build-manifest.json').read_text(encoding='utf-8'))
        if manifest['source_commit'] != source_head or manifest['kind'] != 'player':
            raise ValueError('Wrong web review build identity')
        delivery.mkdir()
        # The exporter writes its logs next to the site. Stage the validated
        # site itself in the download along with the local serving instructions.
        site.rename(delivery / 'site')
        shutil.copyfile(checkout / 'tools/web_tests/serve.py', delivery / 'serve.py')
        (delivery / 'README.txt').write_text(
            'Picross - manueller Web-Pruefbau\n'
            f'Produkt-Head: {source_head}\n'
            'ZIP entpacken und im entpackten Ordner ausfuehren:\n'
            '  python serve.py --build site --port 8765\n'
            'Im Testbrowser http://127.0.0.1:8765/ aufrufen.\n'
            'Ein separates Browserprofil fuer die Abnahme verwenden.\n'
            'Datei-Hashes und Toolchain stehen in site/build-manifest.json.\n',
            encoding='utf-8', newline='\n')
        shutil.make_archive(str(work / 'web-review'), 'zip', root_dir=delivery)
    finally:
        git('worktree', 'remove', str(checkout))


def execution_parts(plan):
    """Partition requested work without changing any module's proof obligations."""
    modules = selected_modules(plan['modules'])
    player = ['player'] if plan['player']['required'] and 'native.export' not in modules else []
    return player + modules or ['source']


def execution_plan(plan, part=None):
    if part is None:
        return plan
    if part not in execution_parts(plan):
        raise ValueError('Unrequested CI execution part: ' + part)
    return {**plan, 'modules': [part] if part in MODULES else [],
            'player': {**plan['player'], 'required': part in ('player', 'native.export')}}


def validate_sync_result(plan, result):
    binding = {key: plan[key] for key in ('source_head', 'base_commit', 'tested_checkout', 'run_id', 'run_attempt')}
    expected = {f'SYNC-A-{n:02}': 'passed' for n in range(1, 10)}
    if plan.get('package', {}).get('package') == 'KAMP-A':
        expected['KAMP-A-T02'] = 'passed'
    if result != {'binding': binding, 'results': expected}:
        raise ValueError('Missing, failed or incorrectly bound sync.server evidence')


def execute(plan, output, cache, *, part=None):
    original = plan
    plan = execution_plan(plan, part)
    output.mkdir(parents=True, exist_ok=False)
    player, diagnostics = output / 'player', output / 'diagnostics'
    started, rows, success, error = time.monotonic(), [], False, None
    player_ready = False
    elapsed_before = max(0, time.time() - float(os.environ.get('CI_STARTED_AT', time.time())))
    warning = threading.Timer(max(0, SOFT_SECONDS - elapsed_before), lambda: print(
        '::warning::CI exceeded the 10 minute soft goal; verification continues.', flush=True))
    warning.daemon = True
    warning.start()
    package = plan['package']
    evidence = package['evidence']
    graphics_review = (evidence.get('files', {}).get('native.graphics', [])
                       if evidence['mode'] == 'review' and retain_evidence(evidence, True) else [])
    player_required = plan['player']['required']
    attempt = plan['run_attempt']
    os.environ.update(P1_PREFLIGHT_SOURCE_COMMIT=plan['source_head'], P1_BASE_COMMIT=plan['base_commit'],
                      RP1_SOURCE_HEAD=plan['source_head'], RP1_BASE_COMMIT=plan['base_commit'],
                      CI_SELECTION_ATTEMPT=attempt)
    try:
        with tempfile.TemporaryDirectory(prefix='picross-ci-', dir=output.parent) as temporary:
            work = Path(temporary)
            binding = legacy_binding(plan)
            try:
                # When required, build before optional tests so failures retain a usable player.
                if player_required and 'native.export' not in plan['modules']:
                    command([sys.executable, 'tools/build_main_player.py', '--cache-dir', str(cache),
                             '--output-dir', str(player)], 'windows-player', work, rows)
                    player_ready = True
                if 'tools' in plan['modules']:
                    command([sys.executable, '-m', 'unittest', 'discover', '-s', 'tools', '-p', 'test_*.py', '-v'],
                            'tools', work, rows)
                if 'sync.server' in plan['modules']:
                    result = work / 'sync.json'
                    args = [sys.executable, 'server/save_sync/test_integration.py', str(result)]
                    if package['package'] == 'KAMP-A':
                        args += ['--campaign-editor-cache', str(cache)]
                    command(args, 'sync.server', work, rows)
                    validate_sync_result(plan, strict_json(result.read_text(encoding='utf-8')))
                if 'preflight' in plan['modules']:
                    command([sys.executable, 'tools/p1_preflight.py', '--cache-dir', str(cache),
                             '--output-dir', str(work / 'preflight')], 'preflight', work, rows)
                if binding['native_groups']:
                    hs_originals = [path.name for name in graphics_review
                                    if (path := PurePosixPath(name)).parent == GRAPHICS_ORIGINALS
                                    and path.suffix == '.png']
                    native_options = {}
                    if hs_originals:
                        native_options['env'] = {**os.environ, 'P1_HS_REVIEW_ORIGINALS': json.dumps(hs_originals)}
                    command([sys.executable, 'tools/p1_product.py', '--cache-dir', str(cache),
                             '--output-dir', str(work / 'native'), '--groups', ','.join(binding['native_groups'])],
                            'native', work, rows, **native_options)
                    from native_results import validate_all
                    validate_all(binding, work / 'native/technical', work / 'native', {'product_attempt': attempt}, attempt)
                    if 'export' in binding['native_groups']:
                        extract_player(work / 'native/picross-p1-windows-x86_64.zip', player)
                        player_ready = True
                    if 'graphics' in binding['native_groups'] and WEB_REVIEW_FILE in graphics_review:
                        build_review_web(plan['source_head'], work, cache, rows)
                if binding['production_groups']:
                    command([sys.executable, 'tools/production_ci.py', '--groups', ','.join(binding['production_groups']),
                             '--output-dir', str(work / 'production')], 'production', work, rows)
                    from production_results import files, validate_all
                    # The reader consumes compact original evidence, as in the
                    # diagnostic transport, not mutable internal ZA checkouts.
                    evidence = work / 'production-check'
                    for row in files(work / 'production', staging=True):
                        copy_file(work / 'production' / row['file'], evidence / row['file'])
                    copy_file(work / 'production/production-result.json', evidence / 'production-result.json')
                    validate_all(binding, evidence, {'production_attempt': attempt}, attempt)
                if 'delivery' in plan['modules']:
                    command([sys.executable, 'tools/build_web_player.py', '--cache-dir', str(cache),
                             '--output-dir', str(work / 'web-player')], 'delivery-build', work, rows)
                    command([sys.executable, 'tools/web_tests/ssh_reference.py', '--build', str(work / 'web-player'),
                             '--output', str(work / 'delivery')], 'delivery', work, rows)
                if player_required and (not player_ready or not player.is_dir()):
                    raise ValueError('Mandatory Windows player missing')
                if git('status', '--porcelain') or git('rev-parse', 'HEAD') != plan['tested_checkout']:
                    raise ValueError('Tested sources changed during CI')
                success = True
            except Exception as exc:
                error = str(exc)
            finally:
                if retain_evidence(package['evidence'], success):
                    requested = package['evidence']['files']
                    parts = [part] if part else execution_parts(plan)
                    for item in parts:
                        for name in requested.get(item, []):
                            source = work / name
                            if source.resolve() != source.absolute() or not source.is_file():
                                raise ValueError('Selected review original missing or indirect: ' + name)
                            if evidence['mode'] == 'review':
                                with source.open('rb') as stream:
                                    digest = hashlib.file_digest(stream, 'sha256').hexdigest()
                                print('REVIEW ORIGINAL ' + json.dumps({
                                    'source_head': plan['source_head'], 'expires': evidence['expires'],
                                    'file': name, 'bytes': source.stat().st_size, 'sha256': digest,
                                }), flush=True)
                            copy_file(source, diagnostics / item / name)
    except Exception as exc:
        success, error = False, str(exc)
    finally:
        warning.cancel()
        seconds = round(time.monotonic() - started, 3)
        def size(directory):
            return sum(p.stat().st_size for p in directory.rglob('*') if p.is_file()) if directory.exists() else 0
        report = {'accepted': success, 'binding': original,
                  'execution': {'part': part, 'modules': plan['modules'], 'player': plan['player']},
                  'modules': rows, 'seconds': seconds,
                  'ci_seconds_before_upload': round(elapsed_before + seconds, 3),
                  'soft_goal_exceeded': elapsed_before + seconds > SOFT_SECONDS, 'player_bytes': size(player),
                  'diagnostic_bytes': size(diagnostics), 'error': error}
        # Compact metadata is an Actions log/summary, not an additional artifact.
        summary('## Modular CI result\n\n```json\n' + json.dumps(report, indent=2) + '\n```')
        if os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
                stream.write('player=' + str(player_ready).lower() + '\n')
                stream.write('diagnostics=' + str(diagnostics.is_dir()).lower() + '\n')
                if diagnostics.is_dir():
                    stream.write('retention=' + str(max(1, min(7, (date.fromisoformat(package['evidence']['expires']) - date.today()).days))) + '\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['plan', 'run'])
    parser.add_argument('--output-dir', type=Path)
    parser.add_argument('--cache-dir', type=Path)
    parser.add_argument('--part', help='One exact source-bound execution part; omitted runs the complete plan')
    args = parser.parse_args()
    try:
        plan = original_plan()
        selected = execution_plan(plan, args.part)
        if args.action == 'plan':
            summary('## CI selection\n\n```json\n' + json.dumps(plan, indent=2) + '\n```')
            if os.environ.get('GITHUB_OUTPUT'):
                with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
                    for key, value in {'parts': json.dumps(execution_parts(plan), separators=(',', ':')),
                                       'modules': ','.join(selected['modules']),
                                       'tools': str('tools' in selected['modules']).lower(),
                                       'player': str(selected['player']['required']).lower(),
                                       'toolchain': str(selected['player']['required'] or ('sync.server' in selected['modules'] and selected['package']['package'] == 'KAMP-A') or any(m == 'preflight' or m == 'delivery' or m.startswith('native.') for m in selected['modules'])).lower(),
                                       'images': str(selected['player']['required'] or any(m == 'tools' or m.startswith(('native.', 'production.')) for m in selected['modules'])).lower(),
                                       'delivery': str('delivery' in selected['modules']).lower()}.items():
                        stream.write(key + '=' + value + '\n')
            return 0
        if not args.output_dir or not args.cache_dir:
            parser.error('run requires output and cache directories')
        return 0 if execute(plan, args.output_dir.resolve(), args.cache_dir.resolve(), part=args.part)['accepted'] else 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        print('CI FAIL: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

