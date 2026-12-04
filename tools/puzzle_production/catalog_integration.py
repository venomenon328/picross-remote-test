"""One integration core shared by CLI, assistant and batch."""
from copy import deepcopy
from hashlib import sha1
from . import current_content as content, current_registration as transaction
from . import catalog_rating as rating, catalog_added as added, catalog_method, categories
from . import catalog_io as io, catalog_profiles, operation_diagnostics as diagnostic
from . import puzzle_record, puzzle_catalog
from .integration_input import Input, open_input
from .authoring_package import require


TEST_CATALOG = ('content/.picross-test-catalog', b'picross-synthetic-catalog-v1\n')


def check_test_catalog(root):
    name, marker = TEST_CATALOG
    if io.safe(root, '.git').exists():
        # The committed fixture marker also works when it is sparse-hidden.
        # A marker copied into a product working tree cannot authorize it.
        from tools.production_workspace.sources import git
        oid = sha1(f'blob {len(marker)}\0'.encode() + marker).hexdigest()
        expected = f'100644 blob {oid}\t{name}\0'.encode()
        allowed = git(root, 'ls-tree', '-z', 'HEAD', '--', name) == expected
    else:
        allowed = io.read(root, name, len(marker), missing=True) == marker
    require(allowed, "Test-only input cannot enter product catalog")


def rating_result(value):
    """Current assessment, excluding how the assessment was produced."""
    return {key: value[key] for key in ("current_source", "logic_binding", "production_mode")} | {"rating": value["rating"], "compact_analysis": value["compact_analysis"]}


def same(current, incoming):
    value = incoming.value
    return (current["entry"] == incoming.entry and current["definition"] == incoming.definition_raw and
            current["metadata"] == value["metadata"] and current["reveal_bytes"] == incoming.reveal["asset"] and
            current["notice"] == incoming.reveal["notice"] and
            current["record"]["background"]["status"] == value["background"]["status"] and
            (incoming.background is None or
             current.get("background_bytes") == incoming.background["asset"] and
             current.get("background_notice") == incoming.background["notice"]) and
            all(current["record"]["difficulty"][k] == incoming.checked[k] for k in ("rating","compact_analysis")))


@diagnostic.measured("Input/Plan")
def integrate(export_dir, root, *, apply=False, fail_step=None, publication_seconds=None, recovery_seconds=None):
    return Registration(export_dir).run(root, apply=apply, fail_step=fail_step,
        publication_seconds=publication_seconds, recovery_seconds=recovery_seconds)


class Registration:
    """A single intake, usable for a read-only plan followed by fresh registration."""
    def __init__(self, directory):
        self.incoming = directory if isinstance(directory, Input) else open_input(directory)
        self._profiles = None
        self.delivery_hashes = None

    def profiles(self, original):
        from .catalog_profiles import render_profiles
        from . import current_qualification as qualification
        if self._profiles is None:
            key = ('catalog-profiles', self.incoming.entry['id'], original['file'], original['sha256'])
            self._profiles = qualification.lookup(key)
            if self._profiles is None:
                self._profiles = render_profiles(self.incoming.entry["id"], original, self.incoming.reveal["asset"],
                                                 self.incoming.reveal_size)
                qualification.remember(key, self._profiles)
        return self._profiles

    def run(self, root, **options):
        self.incoming.recheck()
        return _register(self, root, **options)


def check_new_target(snapshot, entry, method):
    method_record = catalog_method.from_bytes(snapshot.raw[catalog_method.PATH])
    require(method == catalog_method.current(method_record)["method"], "New input requires current difficulty method")
    for old in snapshot.runtime["entries"]:
        for key in ("save_slot", "definition", "reveal"):
            require(old[key].rsplit(".", 1)[0].casefold() != entry[key].rsplit(".", 1)[0].casefold(),
                    "Occupied current " + key)


def project_registration(snapshot, record, changes):
    identifier = record["id"]
    definition = changes[record["definition"]["file"]]
    puzzle_record.validate(record, identifier, definition, category_catalog=snapshot.catalog)
    runtime = deepcopy(snapshot.runtime)
    runtime["entries"].append(puzzle_record.runtime_row(record))
    runtime["entries"].sort(key=lambda row: row["id"])
    if puzzle_record.path(identifier) not in changes:
        changes[puzzle_record.path(identifier)] = puzzle_record.encode(record)
    changes[content.RUNTIME] = content.encoded(runtime)
    return transaction.prepare(snapshot, changes)


def confirmed_registration(root, source, commit, job, result):
    """Replan the committed, selected delivery on this clean integration basis."""
    from . import current_delivery
    from .catalog_background import capability, image_profile
    identifier = job["puzzle_id"]
    if job["test_only"]:
        check_test_catalog(root)
    require(current_delivery.same(current_delivery.from_source(source, commit, identifier), result),
            "Published product differs from Completion")
    snapshot = transaction.Snapshot(root, identifier)
    require(snapshot.existing is None, "Registration ID already exists on the new basis")
    files = {}
    for path, ref in result["files"].items():
        require(ref and snapshot.read(path, missing=True) is None, "Missing original or occupied path: " + path)
        raw = source.read(commit, path, ref["bytes"])
        require(content.ref(path, raw) == ref, "Confirmed file changed: " + path)
        files[path] = raw
    record = puzzle_record.decode(files[puzzle_record.path(identifier)], identifier)
    bg = record["background"]
    capability(root, snapshot.raw, required=bg["status"] in ("none", "selected"),
               profile_id=image_profile(files[bg["asset"]["file"]]) if bg["asset"] else None)
    check_new_target(snapshot, puzzle_record.entry(record), result["runtime"]["difficulty"]["method"])
    project_registration(snapshot, record, files)
    return files


def _register(operation, root, *, apply=False, fail_step=None, publication_seconds=None, recovery_seconds=None, commit_files=None):
    diagnostic.seconds(publication_seconds); diagnostic.seconds(recovery_seconds)
    require(apply or publication_seconds is None and recovery_seconds is None, "Publication budgets require writing")
    incoming = operation.incoming
    if incoming.value["test_only"]:
        check_test_catalog(io.external(root))
    entry = incoming.entry
    snapshot = transaction.Snapshot(root, entry["id"])
    from .catalog_background import capability, image_profile
    capability(snapshot.root, snapshot.raw, required=incoming.value["background"]["status"] in ("none", "selected"),
               profile_id=image_profile(incoming.background["asset"]) if incoming.background else None)
    category = categories.lookup(snapshot.catalog, incoming.value["metadata"]["category_id"])
    if snapshot.existing is not None:
        require(same(snapshot.delivery, incoming), "Occupied ID differs; use the explicit revision operation")
        incoming.recheck(); snapshot.recheck()
        return {"status": "no-op", "registered": True, "id": entry["id"], "changes": [], "category": category}
    if snapshot.tracked.names is not None:
        from tools import production_git_workspace as workspace
        binding = workspace.read_binding(snapshot.root)
        if binding is not None:
            require(binding['role'] == 'integration' and binding['job'] == entry['id'] and
                    not workspace.changes(snapshot.root), 'Registration requires a clean bound integration worktree')
    check_new_target(snapshot, entry, rating.method(incoming.checked))
    raw = incoming.definition_raw
    original = content.ref("game/"+entry["reveal"], incoming.reveal["asset"])
    bg = {"image_revision":1, "status":incoming.value["background"]["status"],
          "asset":content.ref("game/art/backgrounds/"+entry["id"]+".png",incoming.background["asset"]) if incoming.background else None}
    changes = {"game/"+entry["definition"]:raw, original["file"]:incoming.reveal["asset"],
               content.notice_path(entry):incoming.reveal["notice"]}
    if incoming.background:
        changes["game/art/backgrounds/"+entry["id"]+".png"] = incoming.background["asset"]
        changes["game/art/backgrounds/"+entry["id"]+".txt"] = incoming.background["notice"]
    record_name = puzzle_record.path(entry["id"])
    profile_names = {catalog_profiles.path(entry["id"],label) for label,_,_ in catalog_profiles.PROFILES}
    planned_names = set(changes) | profile_names | {record_name,content.RUNTIME}
    for name in planned_names - {content.RUNTIME}:
        require(snapshot.read(name, missing=True) is None, "Occupied current path: "+name)
    incoming.recheck(); snapshot.recheck()
    plan = {"status":"planned", "registered":False, "id":entry["id"], "category":category,
            "changes":[{"path":n,"operation":"replace" if n == content.RUNTIME else "add"} for n in sorted(planned_names)],
            "user_saves_modified":False}
    # A bound source already supplies the qualified geometry. Profile names
    # are fixed, so a read-only plan can check every collision before rendering.
    if not apply and incoming.recheck_source is not None:
        return plan
    catalog, profiles = operation.profiles(original)
    require(set(profiles) == profile_names, 'Catalog profile paths differ from plan')
    if not apply:
        return plan
    date = added.registration(entry["id"])
    active = rating.active_record(incoming.checked)
    record = {"format":puzzle_record.FORMAT, **{k:entry[k] for k in ("id","save_slot","mode","visible","category_id")},
              "name":incoming.value["metadata"]["name"], "definition":content.ref("game/"+entry["definition"],raw),
              "added":{k:date[k] for k in ("added_at","provenance")},
              "difficulty":puzzle_catalog.difficulty_fields(active), "background":bg,
              "reveal":{"image_revision":1,"asset":original,"catalog":{k:v for k,v in catalog.items() if k != "source_sha256"}}}
    changes.update(profiles)
    incoming.recheck(); snapshot.recheck()
    journal = project_registration(snapshot, record, changes)
    incoming.recheck()
    if commit_files is not None:
        # Atomic Git-object publication of exactly the transaction prepared above.
        # The checked basis and its worktree remain available after an interrupted write.
        require(apply and fail_step is None, "A checked registration is required")
        product = commit_files(changes)
        incoming.recheck()
        snapshot.recheck()
        return {**plan, 'status': 'registered', 'commit': product}
    result = transaction.execute(snapshot, journal, publication_seconds=publication_seconds,
                                 recovery_seconds=recovery_seconds, fail_step=fail_step, source_check=incoming.recheck)
    operation.delivery_hashes = {path: io.checksum(raw) for path, raw in changes.items()}
    return {**plan, **result}


def reached(export_dir, root):
    """Batch completion and resume use the same selected-ID validation."""
    result = integrate(export_dir, root)
    return result["status"] == "no-op"
