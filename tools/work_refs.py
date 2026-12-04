"""Closed production and explicitly selected synthetic Git origins."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
import re
import sys

TEST_REPO = 'venomenon328/picross-remote-test'
TEST_ID = 1470169013
TEST_JOB = 'pz-remote-t02'


def fixture_job(job):
    return job in (TEST_JOB, 'pz-reliability-b-t02', 'pz-reliability-b-qualified', 'pz-reliability-b-final-t02',
                   'pz-recovery-t02-a', 'pz-recovery-t02-b', 'pz-final-t02-a', 'pz-final-t02-b')


FIXTURE = not getattr(sys, 'frozen', False) and (os.environ.get('PICROSS_PW_REMOTE_TEST') == '1' or
           os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_REPOSITORY') == TEST_REPO and
           os.environ.get('GITHUB_REPOSITORY_ID') == str(TEST_ID))
REPOSITORY = TEST_REPO if FIXTURE else 'venomenon328/picross'
CLEAN_MAIN = ('7d045d1ca5b49a44c1cc6eb28ddba756b8f0b69d' if FIXTURE else
              '9f23a7f9e2d0d4c64b96cd1bc5b709e63f8ccfb0')


@dataclass(frozen=True)
class AssetOrigin:
    repository: str
    repository_id: int
    anchor: str

    def binding(self):
        return dict(repository=self.repository, repository_id=self.repository_id, anchor=self.anchor)


# Both identities are program bindings. Only the admission of a *new* job
# changes at cutover. The fixture repository has no production asset role.
EXTERNAL_ASSETS = None if FIXTURE else AssetOrigin(
    'venomenon328/picross-production-assets', 1480862642, 'dfc702e374ee07961dea8a3a8fb0fa1571154736')
EXTERNAL_NEW_JOBS = True
_asset_tokens = ContextVar('asset_tokens', default=None)

RETIRED_JOB = 'pz-isolation-b-t02'


def require_new_job(job):
    if job == RETIRED_JOB:
        raise ValueError('The retired T02 job ID is reserved')


def new_asset_origin(job):
    require_new_job(job)
    if EXTERNAL_NEW_JOBS and not FIXTURE:
        return external_assets()
    return None


def external_assets():
    origin = EXTERNAL_ASSETS
    if not isinstance(origin, AssetOrigin) or origin.repository == REPOSITORY or not (
            re.fullmatch(r'[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9._-]*', origin.repository)
            and type(origin.repository_id) is int and origin.repository_id > 0
            and re.fullmatch(r'[0-9a-f]{40}', origin.anchor)):
        raise ValueError('External production asset role is not provisioned')
    return origin


@contextmanager
def asset_auth(work_token):
    # Capture once, before subprocesses start. A nested writer inherits the
    # same pair, including a missing Actions credential on legacy jobs.
    if _asset_tokens.get() is not None:
        if _asset_tokens.get()[0] != work_token:
            raise ValueError('Work credential changed during asset operation')
        yield
        return
    separate = os.environ.get('GITHUB_ACTIONS') == 'true'
    supplied = os.environ.pop('PW_ASSET_TOKEN', '').strip() if separate else None
    token = supplied if separate else work_token
    if separate and token == work_token:
        raise ValueError('Actions asset and work credentials must be distinct')
    scope = _asset_tokens.set((work_token, token))
    try:
        yield
    finally:
        _asset_tokens.reset(scope)


def asset_credential(origin):
    if origin != external_assets():
        raise ValueError('Unbound asset credential')
    pair = _asset_tokens.get()
    if not pair or not pair[1] or not re.fullmatch(r'[A-Za-z0-9._~+/\-]+=*', pair[1]):
        raise ValueError('Missing or invalid credential for the bound asset repository')
    return pair[1]


def asset_role(binding):
    if binding is None or set(binding) == {'id', 'anchor'}:
        return None
    origin = external_assets()
    if (set(binding) not in (set(origin.binding()), set(origin.binding()) | {'id'})
            or type(binding.get('repository_id')) is not int
            or any(binding[k] != v for k, v in origin.binding().items())):
        raise ValueError('Different production asset origin')
    return origin
