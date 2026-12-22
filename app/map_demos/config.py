"""Where the MAP credential comes from, and the development transport modes."""
import os
from dataclasses import dataclass
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent.parent
RELAY_HOST = '10.121.193.100:8766' if APP_DIR.name.endswith('_cam2') else '10.105.161.100:8766'


def transport_mode():
    relay = os.environ.get('MAP_DEV_RELAY') == 'usb' or (APP_DIR / 'usb_relay.enabled').is_file()
    mock = os.environ.get('MAP_DEV_MOCK') == '1' or (APP_DIR / 'mock_relay.enabled').is_file()
    if mock and not relay:
        raise RuntimeError('Mock mode requires USB relay mode')
    if mock:
        return 'mock'
    return 'usb' if relay else 'direct'


def relay_enabled():
    return transport_mode() != 'direct'


def mock_enabled():
    return transport_mode() == 'mock'


@dataclass(frozen=True)
class Credentials:
    api_key: str
    signer: object = None      # a devsig.DeviceKey when the key is a bound DEVICE key: every request must be signed with it
    account: str = ''          # the MAP account shown as "已绑定账号 …"


def credentials():
    """Relay mode: nothing (the key lives in the PC relay). MODELBEST_API_KEY: a plain account key for development,
    no signature. Otherwise the key MAP issued to this board by the binding flow, together with the board's private
    key. Raises RuntimeError when there is none: the caller offers the binding flow instead."""
    if relay_enabled():
        return Credentials('')
    value = os.environ.get('MODELBEST_API_KEY', '').strip()
    if value:
        return Credentials(value)
    from .binding import Store
    store = Store()
    bound = store.load_bound()
    if bound is not None:
        if not store.key_path.is_file():
            store.clear_binding()          # the identity this key was bound to is gone: it can never be proven again
            raise RuntimeError('The device key file is missing; the board must be bound again')
        from .devsig import DeviceKey
        return Credentials(bound.api_key, DeviceKey.load_or_create(store.key_path), bound.account)
    raise RuntimeError('No MAP credential: bind this board to a MAP account, or set MODELBEST_API_KEY')


def has_credentials():
    """Is there a key to use? Only reads files: the screen asks this on every redraw, and credentials() starts openssl."""
    if relay_enabled() or os.environ.get('MODELBEST_API_KEY', '').strip():
        return True
    from .binding import Store
    store = Store()
    return store.load_bound() is not None and store.key_path.is_file()


def api_key():
    return credentials().api_key
