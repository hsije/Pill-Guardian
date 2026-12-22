"""HTTPS transport for MAP requests that were signed by devsig.

Rules from MAP's guide, enforced here and tested against real local HTTPS servers:
  - only https, only the host names of the configured environment (anything else is refused before a socket opens);
  - redirects are NOT followed (a 3xx comes back to the caller as a plain status);
  - the certificate is verified with the system CA store and the host name is checked (the default context);
  - the response size is capped, so a misbehaving server or a captive portal cannot fill the memory.
No header or body is ever written to a log by this module.
"""
import os
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlsplit

DEFAULT_TIMEOUT = 15
DEFAULT_MAX_BYTES = 1 << 20
_CA_BUNDLE = '/etc/ssl/certs/ca-certificates.crt'


def _default_context():
    """The system CA store plus hostname check. The bundle file is loaded explicitly instead of relying on a lazy
    hash-dir lookup, which intermittently failed with 'unable to get local issuer certificate'."""
    if os.path.isfile(_CA_BUNDLE):
        try:
            return ssl.create_default_context(cafile=_CA_BUNDLE)
        except (OSError, ssl.SSLError):
            pass
    return ssl.create_default_context()


class TransportError(OSError):
    """No usable HTTP response: DNS, connect, TLS, timeout, or an oversized body. `kind` is network | tls | size | refused."""

    def __init__(self, kind, text=''):
        super().__init__(f'{kind}: {text}' if text else kind)
        self.kind = kind


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError carrying the 3xx status


def open_no_redirect(request, timeout=DEFAULT_TIMEOUT):
    """A drop-in for urllib's urlopen that does not follow redirects. urllib's default forwards the Authorization header to
    whatever host a 3xx names, so a request carrying an API key must never use it. A 3xx raises HTTPError, like a 4xx."""
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_default_context()), _NoRedirect)
    return opener.open(request, timeout=timeout)


def send(request, allowed_hosts, *, timeout=DEFAULT_TIMEOUT, max_bytes=DEFAULT_MAX_BYTES, context=None):
    """Send one devsig.SignedRequest. Returns (status, body_bytes) for ANY HTTP response, including 4xx/5xx."""
    parts = urlsplit(request.url)
    if parts.scheme != 'https' or parts.netloc.lower() not in {h.lower() for h in allowed_hosts}:
        raise TransportError('refused', 'host is not part of the configured MAP environment')
    https = urllib.request.HTTPSHandler(context=context or _default_context())
    opener = urllib.request.build_opener(https, _NoRedirect)
    http_request = urllib.request.Request(request.url, data=request.body, method=request.method, headers=dict(request.headers))
    try:
        with opener.open(http_request, timeout=timeout) as response:
            status, body = response.status, response.read(max_bytes + 1)
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read(max_bytes + 1)
    except urllib.error.URLError as e:
        reason = e.reason
        raise TransportError('tls' if isinstance(reason, ssl.SSLError) else 'network', type(reason).__name__)
    except ssl.SSLError as e:
        raise TransportError('tls', type(e).__name__)
    except (OSError, TimeoutError) as e:
        raise TransportError('network', type(e).__name__)
    if len(body) > max_bytes:
        raise TransportError('size', 'response is larger than the allowed size')
    return status, body
