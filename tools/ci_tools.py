"""Select and account for the existing Python tool suites in Package CI."""
from collections import Counter
from dataclasses import dataclass
import argparse
import importlib
import os
from pathlib import Path
import sys
import unittest

TOOLS_DIR = Path(__file__).resolve().parent
FULL_TOOLS = 'tools'


@dataclass(frozen=True)
class ToolGroup:
    files: tuple[str, ...]
    images: bool = False
    cryptography: bool = False


TOOL_GROUPS = {
    'tools.plan_web.generator': ToolGroup((
        'test_plan_web.py',
    )),
    'tools.plan_web.writes': ToolGroup((
        'test_plan_web_writes.py',
    )),
    'tools.pw.remote': ToolGroup((
        'test_production_remote.py',
        'test_production_remote_reader.py',
    ), images=True),
    'tools.pw.workspace': ToolGroup((
        'test_production_workspace.py',
        'test_production_inbox.py',
        'test_production_removal.py',
        'test_workspace_deliveries.py',
        'test_production_launcher.py',
        'test_pw_github_rest.py',
        'test_authoring_sheet.py',
    ), images=True),
    'tools.pw.publication': ToolGroup((
        'test_work_publish.py',
        'test_production_final.py',
    ), images=True),
    'tools.editor': ToolGroup((
        'test_puzzle_editor.py',
    ), images=True),
    'tools.updates': ToolGroup((
        'test_production_installer.py',
        'test_editor_installer.py',
        'test_game_installer.py',
        'test_app_updates.py',
        'test_update_verifier.py',
        'test_pg_launcher_smoke.py',
    ), images=True, cryptography=True),
    'tools.production': ToolGroup((
        'test_catalog_difficulty.py',
        'test_categories.py',
        'test_content_registry.py',
        'test_background_import.py',
        'test_background_web_contract.py',
    ), images=True),
    'tools.ci': ToolGroup((
        'test_at_evidence.py',
        'test_book_lifecycle.py',
        'test_build_main_player.py',
        'test_check_docs.py',
        'test_ci2_a.py',
        'test_ci2_c.py',
        'test_ci_a.py',
        'test_ci_b.py',
        'test_ci_c.py',
        'test_ci_chromium.py',
        'test_ci_growth.py',
        'test_ci_lifecycle.py',
        'test_ci_modular.py',
        'test_ci_scope.py',
        'test_ci_tools.py',
        'test_ea_product.py',
        'test_hs186_evidence.py',
        'test_kat2_product.py',
        'test_native_delivery.py',
        'test_p14_integration.py',
        'test_p1_evidence.py',
        'test_p1_preflight.py',
        'test_p1_product.py',
        'test_perf_b.py',
        'test_production_ci.py',
        'test_project_paths.py',
        'test_vs2_delivery.py',
        'test_web_delivery.py',
        'test_web_storage_contract.py',
        'test_z2_delivery.py',
        'test_za1_product.py',
        'test_zs2_evidence.py',
        'test_publish_connector.py',
    ), images=True),
}

# These guards already exist in the tests. Other skips (including missing
# dependencies or unavailable filesystem features on the runner) are errors.
WINDOWS_ONLY = {
    'test_editor_installer.EditorInstallerTests.test_pe_product_wide_liveness':
        'Windows liveness event',
    'test_production_inbox.InboxTests.test_confirmed_cleanup_deletes_only_opened_file':
        'Windows file disposition',
    'test_production_installer.InstallerContractTests.test_idle_versus_held_kernel_mutex_without_touching_real_msi':
        'Actual Windows kernel mutex regression',
    'test_work_publish.PublisherTransportTests.test_windowed_unredirected_stderr_has_its_own_handle':
        'Windows windowed handles',
}


def discoverable_files(directory):
    """Match discovery's file pattern and its descent into Python packages."""
    for entry in directory.iterdir():
        if entry.is_dir() and entry.name.isidentifier() and (entry / '__init__.py').is_file():
            for child in discoverable_files(entry):
                yield f'{entry.name}/{child}'
        elif (entry.is_file() and entry.name.startswith('test_')
              and entry.suffix == '.py' and entry.stem.isidentifier()):
            yield entry.name


def validate_inventory(directory, groups):
    assigned = Counter(file for group in groups.values() for file in group.files)
    discovered = set(discoverable_files(directory))
    unassigned = sorted(discovered - assigned.keys())
    absent = sorted(assigned.keys() - discovered)
    duplicates = sorted(name for name, count in assigned.items() if count > 1)
    if unassigned or absent or duplicates:
        raise ValueError(f'Invalid tool test inventory: unassigned={unassigned}, '
                         f'absent={absent}, duplicate={duplicates}')


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def load_suite(files, directory):
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    expected = []
    for file in files:
        path = directory / file
        if not path.is_file():
            raise ValueError(f'Missing selected tool test file: {file}')
        name = path.stem
        module = importlib.import_module(name)
        if Path(module.__file__).resolve() != path.resolve():
            raise ValueError(f'Tool tests imported from an unexpected path: {module.__file__}')
        loaded = loader.loadTestsFromModule(module)
        if loader.errors:
            raise ValueError('\n'.join(loader.errors))
        items = list(cases(loaded))
        if not items:
            raise ValueError(f'Empty tool test suite: {file}')
        for test in items:
            if type(test).__module__ != name:
                raise ValueError(f'Foreign test in {file}: {test.id()}')
            expected.append(test.id())
        suite.addTest(loaded)
    if not expected or len(expected) != len(set(expected)):
        raise ValueError('Empty tool selection or duplicate test IDs')
    return suite, expected


class ToolResult(unittest.TextTestResult):
    def __init__(self, *args):
        super().__init__(*args)
        self.started = []
        self.succeeded = []

    def startTest(self, test):
        super().startTest(test)
        self.started.append(test.id())

    def addSuccess(self, test):
        super().addSuccess(test)
        self.succeeded.append(test.id())


def execute_suite(suite, expected, *, stream=None):
    result = unittest.TextTestRunner(stream=stream, verbosity=2, resultclass=ToolResult).run(suite)
    if not result.wasSuccessful():
        raise ValueError('Tool test execution failed')
    skipped = []
    for test, reason in result.skipped:
        test_id = test.id()
        if os.name == 'nt' or WINDOWS_ONLY.get(test_id) != reason:
            raise ValueError(f'Unpermitted tool test skip: {test_id}: {reason}')
        skipped.append(test_id)
    if (Counter(result.started) != Counter(expected)
            or Counter(result.succeeded + skipped) != Counter(expected)):
        raise ValueError('Started tests or recorded results differ from the selected tool test IDs')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('module', choices=[FULL_TOOLS, *TOOL_GROUPS])
    module = parser.parse_args().module
    if str(TOOLS_DIR.parent) not in sys.path:
        sys.path.insert(1, str(TOOLS_DIR.parent))
    try:
        if module in (FULL_TOOLS, 'tools.ci'):
            validate_inventory(TOOLS_DIR, TOOL_GROUPS)
        groups = TOOL_GROUPS.values() if module == FULL_TOOLS else (TOOL_GROUPS[module],)
        files = sorted(file for group in groups for file in group.files)
        suite, expected = load_suite(files, TOOLS_DIR)
        result = execute_suite(suite, expected)
        print(f'{module}: {len(expected)} collected, {result.testsRun} executed, '
              f'{len(result.succeeded)} passed, {len(result.skipped)} declared platform exceptions')
    except (ImportError, OSError, ValueError) as exc:
        parser.exit(1, f'{module}: {exc}\n')


if __name__ == '__main__':
    main()
