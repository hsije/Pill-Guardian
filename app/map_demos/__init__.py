"""Small MAP adapters shared by MaixCAM-Pro and MaixCAM2."""

from .config import api_key
from .speech import synthesize_wav
from .vision import describe_jpeg

__all__ = ['api_key', 'describe_jpeg', 'synthesize_wav']
