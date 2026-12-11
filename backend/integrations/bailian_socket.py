"""Open Bailian speech sockets directly, with one system-proxy fallback."""
from contextlib import AsyncExitStack, asynccontextmanager
import errno
from importlib.util import find_spec
import socket
import ssl
from urllib.request import getproxies

from websockets.exceptions import InvalidProxyStatus, ProxyError
from websockets.proxy import get_proxy
from websockets.uri import parse_uri


_NETWORK_ERRNOS = {
    errno.ECONNABORTED, errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT,
    errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTDOWN, errno.EHOSTUNREACH,
    errno.EADDRNOTAVAIL, errno.EPIPE,
}


def _route_failed(exc):
    if isinstance(exc, ssl.SSLError):
        return False
    if isinstance(exc, InvalidProxyStatus):
        return exc.response.status_code in (502, 503, 504)
    return isinstance(exc, (socket.gaierror, TimeoutError, ConnectionError, ProxyError)) or (
        isinstance(exc, OSError) and exc.errno in _NETWORK_ERRNOS
    )


@asynccontextmanager
async def open_bailian_socket(connect, uri, **options):
    async with AsyncExitStack() as opened:
        try:
            ws = await opened.enter_async_context(connect(uri, proxy=None, **options))
        except (OSError, ProxyError) as exc:
            if not _route_failed(exc):
                raise
            proxy = get_proxy(parse_uri(uri))
            if proxy and proxy.startswith("socks") and find_spec("python_socks") is None:
                # macOS can advertise both SOCKS and HTTPS. The base environment
                # supports HTTP CONNECT without installing an optional SOCKS client.
                https_proxy = getproxies().get("https", "")
                proxy = https_proxy if https_proxy.startswith(("http://", "https://")) else None
            if not proxy:
                raise
            ws = await opened.enter_async_context(connect(uri, proxy=proxy, **options))
        # Media frames, task commands and close errors are outside the retry boundary.
        yield ws
