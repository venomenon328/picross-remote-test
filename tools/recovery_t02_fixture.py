"""REC-A-T02 harness on the synthetic GitHub repository only."""
import os
from time import monotonic, sleep
from unittest.mock import patch

from tools import production_remote as remote, work_refs


def run(root, req, *args, **kwargs):
    if req["operation"] != "step5" or req["job"] != "pz-recovery-t02-a":
        return original_run(root, req, *args, **kwargs)
    assert work_refs.FIXTURE and req["repository"] == work_refs.TEST_REPO
    assert os.environ["GITHUB_REPOSITORY_ID"] == str(work_refs.TEST_ID)
    publish = remote.pw.push_job

    def wait_after_publish(path, job, expected, **options):
        work = publish(path, job, expected, **options)
        product = options["remote_request"]["product"]
        assert remote.git.remote_head(root, "refs/heads/content/pw/" + job) == work
        assert remote.git.remote_head(root, "refs/heads/content/integrate-" + job) == product
        print(f"REC-A-T02 double push confirmed: {work} {product}; waiting for independent merge", flush=True)
        deadline = monotonic() + 300
        while monotonic() < deadline:
            head = remote.git.remote_head(root, "refs/heads/main")
            if head != req["main"]:
                print(f"REC-A-T02 independent Main change: {req['main']} -> {head}", flush=True)
                return work
            sleep(2)
        raise ValueError("Synthetic independent merge did not occur in the allotted interval")

    with patch.object(remote.pw, "push_job", wait_after_publish):
        return original_run(root, req, *args, **kwargs)


original_run = remote.run
with patch.object(remote, "run", run):
    remote.main()
