"""Launch external Git/browser with the system DLL search, without a console."""
from contextlib import contextmanager
import os
import subprocess
import sys
import threading
import webbrowser

_launch_lock = threading.RLock()


def external_environment(env=None):
    env = dict(os.environ if env is None else env)
    env.pop('PW_ASSET_TOKEN', None)
    bundle = getattr(sys, '_MEIPASS', None)
    if bundle:
        env['PATH'] = os.pathsep.join(p for p in env.get('PATH', '').split(os.pathsep)
                                     if not os.path.normcase(p).startswith(os.path.normcase(bundle)))
    return env


@contextmanager
def system_dlls():
    # PyInstaller installs a process-wide DLL directory on Windows. Restore it
    # immediately after CreateProcess/ShellExecute, not after the child exits.
    with _launch_lock:
        if os.name != 'nt' or not getattr(sys, 'frozen', False):
            yield
            return
        import ctypes
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        buffer = ctypes.create_unicode_buffer(32768)
        kernel.GetDllDirectoryW(len(buffer), buffer)
        kernel.SetDllDirectoryW(None)
        try:
            yield
        finally:
            kernel.SetDllDirectoryW(buffer.value or None)


def check_output(arguments, **kwargs):
    return run(arguments, stdout=subprocess.PIPE, check=True, **kwargs).stdout


def run(arguments, *, timeout=30, env=None, input=None, capture_output=False, check=False, **kwargs):
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # A windowed Windows executable can have invalid native standard handles.
    # Preserve explicit pipes/files and give unredirected output a valid handle.
    if os.name == 'nt' and getattr(sys, 'frozen', False):
        for stream in ('stdout', 'stderr'):
            if kwargs.get(stream) is None:
                kwargs[stream] = subprocess.DEVNULL
    kwargs.setdefault('stdin', subprocess.PIPE if input is not None else subprocess.DEVNULL)
    with system_dlls():
        process = subprocess.Popen(arguments, env=external_environment(env),
                                   creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                                   **kwargs)
    try:
        out, err = process.communicate(input, timeout=timeout)
    except BaseException:
        process.kill()  # Only this exact child; never a PID taken from state.
        process.communicate()
        raise
    result = subprocess.CompletedProcess(arguments, process.returncode, out, err)
    if check:
        result.check_returncode()
    return result


def open_browser(url):
    # url is constructed by Runtime, never received from a control request.
    with system_dlls():
        if os.name == 'nt':
            os.startfile(url)
            return True
        return webbrowser.open(url)
