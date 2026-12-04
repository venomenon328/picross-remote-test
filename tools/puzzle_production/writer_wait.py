"""One acquisition deadline for nested PW locks, independent of the mutation time."""
from contextlib import contextmanager
from contextvars import ContextVar
import sys
from time import monotonic, sleep

LIMIT = 300
LOCAL = 'lokalen Schreibzugriff'
REMOTE = 'andere Veröffentlichung'
_deadline = ContextVar('pw_acquisition_deadline', default=None)
_active_io = ContextVar('pw_acquisition_io', default=None)
_observer = ContextVar('pw_wait_observer', default=None)


class BusyTimeout(ValueError):
    """The bound request can resume after ordinary contention."""


class Contended(BusyTimeout):
    """Only raised after a writer actually observed another holder."""
    def __init__(self, step):
        self.step = step
        super().__init__(f'{step} belegt/Timeout. Identischen Auftrag mit gesichertem Stand fortsetzen.')


class AdmissionStopped(Exception):
    """Stop before a new acquisition. Already admitted mutations drain normally."""


_cooperative = ContextVar('pw_cooperative_acquisition', default=None)


@contextmanager
def cooperative(stopped=lambda: False, lock_status=None):
    """At confirmed contention, yield the scheduler slot instead of sleeping in it."""
    token = _cooperative.set((stopped, lock_status))
    try:
        yield
    finally:
        _cooperative.reset(token)


@contextmanager
def observe(*, status=None, check=None, timings=None):
    outer_status, outer_check, outer_timings = _observer.get() or (None, None, None)
    if outer_check and check:
        inner_check = check
        def check():
            outer_check()
            inner_check()
    token = _observer.set((status or outer_status, check or outer_check,
                           timings if timings is not None else outer_timings))
    try:
        yield
    finally:
        _observer.reset(token)


@contextmanager
def checking(check):
    with observe(check=check):
        yield


def validate():
    observer = _observer.get()
    if observer and observer[1]:
        observer[1]()


def report(message):
    observer = _observer.get()
    if observer and observer[0]:
        observer[0](message)
    else:
        print(message, file=sys.stderr, flush=True)


def io_timeout(maximum=None):
    phase = _active_io.get()
    if phase is None:
        return maximum
    deadline, step = phase
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise BusyTimeout(f'{step} belegt/Timeout. Identischen Auftrag mit gesichertem Stand fortsetzen.')
    return remaining if maximum is None else min(remaining, maximum)


@contextmanager
def resolving_claim():
    """Owned nonce readback and conditional release may outlive admission."""
    token = _active_io.set(None)
    try:
        yield
    finally:
        _active_io.reset(token)


def admit_mutation():
    """Linearization point before dispatch. Owned transactions still drain their readbacks and release."""
    policy = _cooperative.get()
    if policy and policy[0]():
        raise AdmissionStopped()


@contextmanager
def acquisition(step, resource=None):
    admit_mutation()
    policy = _cooperative.get()
    lock_status = policy[1] if policy else None
    deadline = _deadline.get()
    token = None
    if deadline is None:
        deadline = monotonic() + LIMIT
        token = _deadline.set(deadline)
    phase = _active_io.set((deadline, step))
    started = None

    def busy():
        nonlocal started
        now = monotonic()
        if started is None:
            started = now
            report(f'Wartet auf {step}.')
        if policy:
            if lock_status:
                lock_status(step, resource or step, False)
            raise Contended(step)
        remaining = deadline - now
        if remaining > 0:
            sleep(min(2 if step == REMOTE else 0.2, remaining))
        if monotonic() >= deadline:
            raise Contended(step)

    def record_wait():
        nonlocal started
        if started is not None:
            elapsed = monotonic() - started
            observer = _observer.get()
            if observer and observer[2] is not None:
                timings = observer[2]
                timings['wait'] = (timings.get('wait') or 0) + elapsed
            started = None
            report(f'Wartezeit für {step}: {elapsed:.3f} s.')

    def acquired():
        record_wait()
        io_timeout()
        admit_mutation()
        if lock_status:
            lock_status(step, resource or step, True)
        _active_io.set(None)

    try:
        yield busy, acquired
    finally:
        _active_io.reset(phase)
        if token is not None:
            _deadline.reset(token)
        record_wait()
