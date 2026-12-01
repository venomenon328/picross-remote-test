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


@contextmanager
def observe(*, status=None, check=None, timings=None):
    token = _observer.set((status, check, timings))
    try:
        yield
    finally:
        _observer.reset(token)


@contextmanager
def checking(check):
    status, prior, timings = _observer.get() or (None, None, None)
    def validate_both():
        if prior:
            prior()
        check()
    with observe(status=status, check=validate_both, timings=timings):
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


@contextmanager
def acquisition(step):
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
        remaining = deadline - now
        if remaining > 0:
            sleep(min(2 if step == REMOTE else 0.2, remaining))
        if monotonic() >= deadline:
            raise BusyTimeout(f'{step} belegt/Timeout. Identischen Auftrag mit gesichertem Stand fortsetzen.')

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
        _active_io.set(None)

    try:
        yield busy, acquired
    finally:
        _active_io.reset(phase)
        if token is not None:
            _deadline.reset(token)
        record_wait()
