"""Which MAP environment this firmware talks to. Fixed at build/start time, never taken from a QR code.

From MAP's guide: "环境地址应写入固件构建配置。板端只向该环境允许的 HTTPS 地址发送请求，不跟随重定向，
使用系统信任的 CA 校验证书。" A QR code may repeat the model base URL, but only an exact match with the
configured one is accepted (see binding.parse_qr), so a hostile code cannot steer camera or microphone data
to another server.

The binding service (portal) and the model API are two origins in production and one in dev. The model base
URL has no /v1 and no trailing slash.
"""
import os
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Environment:
    name: str
    portal_origin: str   # where /api/device-bindings/maixcam/... lives
    api_origin: str      # where /v1/models and /v1/chat/completions live; this is the QR code's base_url

    @property
    def hosts(self):
        """Host names (with port if any) this environment may ever be contacted at."""
        return {urlsplit(self.portal_origin).netloc.lower(), urlsplit(self.api_origin).netloc.lower()}


PROD = Environment('prod', 'https://platform.modelbest.cn', 'https://api.modelbest.cn')
DEV = Environment('dev', 'https://platform-dev.modelbest.co', 'https://platform-dev.modelbest.co')
ENVIRONMENTS = {e.name: e for e in (PROD, DEV)}


def current():
    """MAP_ENV=dev selects the development service for bring-up; anything else unknown is an error, not a fallback."""
    name = os.environ.get('MAP_ENV', 'prod').strip().lower() or 'prod'
    try:
        return ENVIRONMENTS[name]
    except KeyError:
        raise RuntimeError(f'MAP_ENV must be one of {sorted(ENVIRONMENTS)}, got {name!r}')
