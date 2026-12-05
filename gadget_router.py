#!/usr/bin/env python3
"""A loopback HTTP/WebSocket gateway to named Unix-domain sockets."""

import argparse
import asyncio
import html
import ipaddress
import logging
import os
from pathlib import Path
import re
import socket
import struct

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, UnixConnector, WSMsgType, web
from multidict import CIMultiDict
from yarl import URL

LOG = logging.getLogger("gadget-router")
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
}
WS_HEADERS = {
    "sec-websocket-key", "sec-websocket-version", "sec-websocket-accept",
    "sec-websocket-extensions", "sec-websocket-protocol",
}
CONFIG = web.AppKey("config", dict)


def make_favicon():
    """Build a 16x16 ICO with a cyan branching network on a dark background."""
    pixels = bytearray()
    for y in reversed(range(16)):
        for x in range(16):
            node = (2 <= x <= 5 and 6 <= y <= 9) or (
                10 <= x <= 13 and (2 <= y <= 5 or 10 <= y <= 13)
            )
            branch = (5 <= x <= 8 and 7 <= y <= 8) or (
                7 <= x <= 8 and 3 <= y <= 12
            ) or (8 <= x <= 10 and (3 <= y <= 4 or 11 <= y <= 12))
            red, green, blue = (56, 189, 248) if node or branch else (23, 32, 48)
            pixels.extend((blue, green, red, 255))
    mask = bytes(4 * 16)  # ICO transparency mask: opaque, rows padded to 32 bits.
    bitmap = struct.pack("<IiiHHIIiiII", 40, 16, 32, 1, 32, 0,
                         len(pixels) + len(mask), 0, 0, 0, 0) + pixels + mask
    return (struct.pack("<HHH", 0, 1, 1)
            + struct.pack("<BBBBHHII", 16, 16, 0, 0, 1, 32, len(bitmap), 22)
            + bitmap)


FAVICON = make_favicon()


async def favicon(request):
    return web.Response(body=FAVICON, content_type="image/x-icon")


def filtered_headers(headers, *, websocket=False):
    excluded = HOP_HEADERS.copy()
    for value in headers.getall("Connection", []):
        excluded.update(part.strip().lower() for part in value.split(","))
    if websocket:
        excluded.update(WS_HEADERS)
    return CIMultiDict((key, value) for key, value in headers.items()
                        if key.lower() not in excluded)


def unavailable(name):
    return web.Response(status=503, content_type="text/html", headers={"Retry-After": "1"}, text="""<!doctype html>
<html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="gadget-router-error" content="unavailable">
<title>Gadget unavailable</title>
<style>
html,body{margin:0;width:100%;height:100%;overflow:hidden;background:transparent}
body{display:grid;place-items:center;color:#eee;font:12px sans-serif}
.waiting{display:flex;flex-direction:column;align-items:center;gap:8px}
.spinner{box-sizing:border-box;width:min(48px,55vmin);height:min(48px,55vmin);
  border:clamp(1px,5vmin,3px) solid rgba(160,160,160,.35);border-top-color:#eee;
  border-radius:50%;filter:drop-shadow(0 1px 2px rgba(0,0,0,.65));
  animation:spin 1s linear infinite}
.label{display:none;margin:0;line-height:1;white-space:nowrap;
  text-shadow:0 1px 3px #000}
@keyframes spin{to{transform:rotate(360deg)}}
@media(min-width:120px) and (min-height:96px){.label{display:block}}
@media(prefers-reduced-motion:reduce){.spinner{animation-duration:3s}}
</style>
<main class="waiting" role="status" aria-label="__SERVICE__ の起動待機中" title="__SERVICE__">
<div class="spinner" aria-hidden="true"></div>
<p class="label" aria-hidden="true">待機中</p>
</main>
<script>
(() => {
  const key = 'gadget-router-retry:' + location.href;
  let attempt = 0;
  try {
    const state = JSON.parse(sessionStorage.getItem(key));
    if (state && Date.now() - state.time < 120000) attempt = state.attempt;
  } catch (_) {}
  const seconds = Math.min(30, Math.pow(2, Math.min(attempt, 5)));
  try { sessionStorage.setItem(key, JSON.stringify({attempt: attempt + 1, time: Date.now()})); } catch (_) {}
  setTimeout(() => location.reload(), seconds * 1000);
})();
</script></html>""".replace("__SERVICE__", html.escape(name)))


async def relay(source, destination):
    async for message in source:
        if message.type == WSMsgType.TEXT:
            await destination.send_str(message.data)
        elif message.type == WSMsgType.BINARY:
            await destination.send_bytes(message.data)
        elif message.type == WSMsgType.ERROR:
            break


async def proxy_websocket(request, session, url, headers):
    protocols = tuple(p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip())
    async with session.ws_connect(url, headers=headers, protocols=protocols,
                                  max_msg_size=0, compress=0) as upstream:
        downstream = web.WebSocketResponse(
            protocols=(upstream.protocol,) if upstream.protocol else (), max_msg_size=0,
        )
        await downstream.prepare(request)
        tasks = [asyncio.create_task(relay(downstream, upstream)),
                 asyncio.create_task(relay(upstream, downstream))]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (ClientError, OSError, asyncio.TimeoutError) as exc:
            LOG.warning("WebSocket relay failed: %s", exc)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            code = upstream.close_code or downstream.close_code or 1000
            if code == 1006:
                code = 1011
            await upstream.close(code=code)
            await downstream.close(code=code)
        return downstream


def valid_service_name(name):
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name)) and ".." not in name


async def service_index(request):
    names = []
    for path in request.app[CONFIG]["socket_dir"].glob("*.sock"):
        name = path.name[:-5]
        if not valid_service_name(name) or len(os.fsencode(path)) >= 108:
            continue
        try:
            if path.is_socket():
                names.append(name)
        except OSError:
            # A gadget can remove its socket while the directory is scanned.
            continue
    links = "".join(f'<li><a href="/{html.escape(name)}/">{html.escape(name)}</a></li>'
                    for name in sorted(names))
    content = f"<ul>{links}</ul>" if links else "<p>サービスはありません。</p>"
    return web.Response(content_type="text/html", text="""<!doctype html>
<html lang="ja"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>gadget-router</title>
<style>body{font:16px sans-serif;max-width:48rem;margin:2rem auto;padding:0 1rem}
li{margin:.75rem 0}a{overflow-wrap:anywhere}</style>
<h1>gadget-router</h1>
<p>ソケットが存在するサービス一覧です。接続確認は行っていません。</p>
""" + content + "</html>")


async def route(request):
    config = request.app[CONFIG]
    # Validate the raw segment, rejecting encoded separators and ambiguous names.
    raw_path, _, query = request.raw_path.partition("?")
    parts = raw_path.split("/", 2)
    name = parts[1]
    if not valid_service_name(name):
        raise web.HTTPBadRequest(text="Invalid service name\n")
    socket_path = config["socket_dir"] / (name + ".sock")
    if len(os.fsencode(socket_path)) >= 108:
        raise web.HTTPBadRequest(text="Service socket path is too long\n")
    if len(parts) == 2:
        raise web.HTTPPermanentRedirect(location=f"/{name}/" + ("?" + query if query else ""))
    if config["debug_cors"] and request.method == "OPTIONS":
        return web.Response(status=204)
    path = "/" + parts[2] + ("?" + query if query else "")
    url = URL("http://localhost" + path, encoded=True)
    websocket = request.headers.get("Upgrade", "").lower() == "websocket"
    headers = filtered_headers(request.headers, websocket=websocket)
    # No conditional requests: all resources should be fetched anew.
    for key in ("If-Modified-Since", "If-None-Match", "Forwarded",
                "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto",
                "X-Forwarded-Prefix"):
        headers.popall(key, None)
    headers["X-Forwarded-For"] = request.remote or "127.0.0.1"
    headers["X-Forwarded-Host"] = request.host
    headers["X-Forwarded-Proto"] = "http"
    headers["X-Forwarded-Prefix"] = f"/{name}"
    timeout = ClientTimeout(total=None, connect=config["connect_timeout"])
    # Each incoming request opens a new UDS connection, including after restart.
    async with ClientSession(connector=UnixConnector(path=str(socket_path)),
                             timeout=timeout, auto_decompress=False,
                             cookie_jar=DummyCookieJar()) as session:
        downstream = None
        try:
            if websocket:
                return await proxy_websocket(request, session, url, headers)
            async with session.request(request.method, url, headers=headers,
                                       data=request.content.iter_any(),
                                       allow_redirects=False) as upstream:
                response_headers = filtered_headers(upstream.headers)
                location = response_headers.get("Location")
                if location and location.startswith("/") and not location.startswith("//"):
                    response_headers["Location"] = f"/{name}" + location
                downstream = web.StreamResponse(status=upstream.status,
                                                reason=upstream.reason,
                                                headers=response_headers)
                await downstream.prepare(request)
                async for chunk in upstream.content.iter_any():
                    await downstream.write(chunk)
                await downstream.write_eof()
                return downstream
        except (ClientError, OSError, asyncio.TimeoutError) as exc:
            # A response already in progress cannot be replaced by a 503.
            if downstream is not None and downstream.prepared:
                if request.transport is not None:
                    request.transport.close()
                return downstream
            LOG.warning("Service %s: %s", name, exc)
            return unavailable(name)


async def prepare_response(request, response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    for key in ("ETag", "Last-Modified"):
        response.headers.popall(key, None)
    if request.app[CONFIG]["debug_cors"]:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = request.headers.get("Access-Control-Request-Headers", "*")
        response.headers["Access-Control-Max-Age"] = "0"


def create_app(socket_dir, *, connect_timeout=3.0, debug_cors=False):
    app = web.Application()
    app[CONFIG] = {"socket_dir": Path(socket_dir), "connect_timeout": connect_timeout,
                   "debug_cors": debug_cors}
    app.on_response_prepare.append(prepare_response)
    app.router.add_get("/", service_index)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_route("*", "/{path:.*}", route)
    return app


def create_listening_socket(host, port):
    """リッスン用ソケットを作成してバインドする。

    IPv6 の場合 `IPV6_V6ONLY=0` を設定し、`::` をデュアルスタック (IPv4+IPv6) にする。
    asyncio は既定で IPv6 バインド時に `IPV6_V6ONLY=1` を立てるため、`::` だと
    IPv4 接続を受け付けなくなる。ここでのみソケットを自作し、`web.run_app(sock=...)`
    に渡すことで SockSite として維持する。(バインド後の V6ONLY 変更は Linux
    カーネルが拒否するため、バインド前に設定する必要がある。)
    """
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"cannot resolve host: {host!r}")
    family, socktype, proto, _canon, sockaddr = infos[0]
    sock = socket.socket(family, socktype, proto)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.bind(sockaddr)
        sock.listen(128)
    except OSError:
        sock.close()
        raise
    sock.setblocking(False)
    return sock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1",
                        help="Listen address (default: 127.0.0.1). Non-loopback addresses are accepted with a warning")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--socket-dir", type=Path)
    parser.add_argument("--connect-timeout", type=float, default=3.0)
    parser.add_argument("--debug-cors", action="store_true", help="Allow cross-origin HTTP requests for debugging")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        address = ipaddress.ip_address(args.host)
    except ValueError:
        parser.error("--host must be an IP address")
    if not address.is_loopback:
        logging.warning("--host %s is not a loopback address; the service is reachable from other hosts", args.host)
    if not 1 <= args.port <= 65535 or args.connect_timeout <= 0:
        parser.error("port must be 1..65535 and connect-timeout must be positive")
    if args.socket_dir is None:
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            parser.error("XDG_RUNTIME_DIR is unset; specify --socket-dir")
        args.socket_dir = Path(runtime) / "gadget-router"
    args.socket_dir = args.socket_dir.absolute()
    args.socket_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    sock = create_listening_socket(args.host, args.port)
    web.run_app(create_app(args.socket_dir, connect_timeout=args.connect_timeout,
                           debug_cors=args.debug_cors), sock=sock)


if __name__ == "__main__":
    main()
