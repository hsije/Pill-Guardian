"""Cooperation with the pineapi2-ota updater installed under /maixapp/modelbest.

Contract (pineapi2-ota contract/CONTRACT.md section 5 step 9, device/updater/runtime_state.py):
- While the app uses the camera, the microphone or a model session it writes its own PID to the
  busy file and removes the file when done, then runs `boot.py resume` once so an update that was
  waiting for an idle device can install.
- A PID that no longer runs counts as idle, so a crash cannot block updates.
- After the app has started and reached its main screen it calls updater.mark_started(): that is
  the local health check which turns a freshly installed release into "succeeded".

Everything here is best effort and never raises: the demo must keep working, and on a development
machine without /maixapp/modelbest every helper is a no-op. Only file names and the CLI are shared
with the updater; none of its code is imported except the `updater` module that the home-screen
shell has already loaded.
"""
import os
import subprocess
import sys
from pathlib import Path


def _root():
    return Path(os.environ.get('MODELBEST_ROOT', '/maixapp/modelbest'))


def _busy_file():
    return Path(os.environ.get('MODELBEST_BUSY_FILE', str(_root() / 'run' / 'busy')))


def _enabled():
    return _root().is_dir() or _busy_file().parent.is_dir()


def write_busy():
    """Mark this process as using the camera/microphone/model. Returns True if written."""
    if not _enabled():
        return False
    path = _busy_file()
    tmp = path.with_name(path.name + '.' + str(os.getpid()))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(str(os.getpid()))
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def clear_busy():
    """Remove the busy file, but only if it still holds this process's PID."""
    path = _busy_file()
    try:
        if path.read_text().strip() != str(os.getpid()):
            return False
        path.unlink()
        return True
    except OSError:
        return False


def resume_updater():
    """Tell the updater the device may be idle now. Detached: the app never waits for it."""
    boot = _root() / 'boot.py'
    if not boot.is_file():
        return False
    try:
        subprocess.Popen([sys.executable, str(boot), 'resume'],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except OSError:
        return False


def mark_started():
    """Local health check passed. Uses the `updater` module the shell already loaded via boot.py."""
    try:
        import updater
    except ImportError:
        return False
    try:
        updater.mark_started()
        return True
    except Exception:
        return False


class busy_guard:
    """with busy_guard(): ...  holds the busy file for the duration of one media task."""

    def __enter__(self):
        write_busy()
        return self

    def __exit__(self, *exc):
        if clear_busy():
            resume_updater()
        return False
