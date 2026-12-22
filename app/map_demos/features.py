"""Switches that decide what a build offers.

BINDING_ENABLED is False in a shipped build until MAP's binding flow has been exercised from a real board against
MAP's service (it is implemented and tested against a fake that follows the guide). The factory release 1.0.0 therefore
still answers "功能尚未开通"; flipping this constant is the change that goes out as 1.1.0 through OTA.

For bring-up on a development board, binding can be switched on without changing the code, in either of two ways:
  - the environment variable MAP_BINDING=1 (a shell session);
  - the empty file `binding.enabled` in the state directory (/root/.config/modelbest/, or MAP_STATE_DIR). The state
    directory is outside the OTA-managed release and is never part of the suite, so the file survives updates and can
    only be created by someone with root on the board. Delete it to switch binding off again.
"""
import os
from pathlib import Path

BINDING_ENABLED = True
MARKER = 'binding.enabled'


def state_dir():
    from .binding import DEFAULT_STATE_DIR
    return Path(os.environ.get('MAP_STATE_DIR', DEFAULT_STATE_DIR))


def binding_enabled():
    if BINDING_ENABLED or os.environ.get('MAP_BINDING') == '1':
        return True
    try:
        return (state_dir() / MARKER).is_file()
    except OSError:
        return False
