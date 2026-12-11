"""Direct-first HTTP for the application's Bailian calls and signed audio downloads."""
import asyncio
import ssl
from contextlib import AsyncExitStack, asynccontextmanager
from urllib import request as system

import httpx


# A slow route should leave time to try the currently configured network proxy.
DIRECT_CONNECT_SECONDS = 3.0
CONNECT_FAILURE = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError)


def direct_timeout(timeout):
    value = httpx.Timeout(timeout)
    if value.connect is None or value.connect > DIRECT_CONNECT_SECONDS:
        value.connect = DIRECT_CONNECT_SECONDS
    return value


def current_proxy(url):
    target = httpx.URL(url)
    routes = system.getproxies()
    route = routes.get(target.scheme) or routes.get("all")
    if not route or system.proxy_bypass(target.netloc.decode("ascii")):
        return None
    return route if "://" in route else "http://" + route


class BailianClient:
    def __init__(self, *, timeout=45, limits=None):
        # Use the platform's CA paths, including SSL_CERT_FILE/SSL_CERT_DIR.
        # trust_env=False on HTTPX below only opts out of its cached proxy map.
        self.ssl = ssl.create_default_context()
        self.options = {"verify": self.ssl, "trust_env": False}
        if limits is not None:
            self.options["limits"] = limits
        self.timeout = timeout
        self.direct = httpx.AsyncClient(timeout=direct_timeout(timeout), **self.options)

    async def __aenter__(self):
        await self.direct.__aenter__()
        return self

    async def __aexit__(self, *exc):
        return await self.direct.__aexit__(*exc)

    @asynccontextmanager
    async def stream(self, method, url, **kwargs):
        # Scope the retry to opening the connection. After headers arrive the
        # caller owns the stream, so body errors and cancellations never replay it.
        direct_options = kwargs
        if "timeout" in kwargs:
            direct_options = {**kwargs, "timeout": direct_timeout(kwargs["timeout"])}
        async with AsyncExitStack() as cleanup:
            try:
                response = await cleanup.enter_async_context(self.direct.stream(method, url, **direct_options))
            except CONNECT_FAILURE:
                route = await asyncio.to_thread(current_proxy, url)
                if route is None:
                    raise
                # Read macOS/environment settings only after a direct failure. This
                # one-shot pool cannot retain a previous VPN port after a reconnect.
                try:
                    proxy_client = httpx.AsyncClient(proxy=route, timeout=self.timeout, **self.options)
                except (ImportError, httpx.InvalidURL, ValueError) as exc:
                    raise httpx.ProxyError("系统代理配置不可用") from exc
                await cleanup.enter_async_context(proxy_client)
                response = await cleanup.enter_async_context(proxy_client.stream(method, url, **kwargs))
            yield response

    async def post(self, url, **kwargs):
        async with self.stream("POST", url, **kwargs) as response:
            await response.aread()
            return response

    async def head(self, url, **kwargs):
        async with self.stream("HEAD", url, **kwargs) as response:
            await response.aread()
            return response
