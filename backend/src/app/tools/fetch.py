"""Fetch a public web page as visible text, with SSRF defences.

Every hop (the first URL and each redirect) is resolved and checked: all of the
host's addresses must be public. The request then goes to a checked address
itself, with the original name kept in the Host header and in TLS SNI and
certificate checks, so DNS cannot answer differently between check and connect.

One deadline covers the whole call: DNS lookups, connects, redirects and the body.
The body is decoded here, not by httpx, so the 2 MB cap applies to the decoded
bytes and a small compressed body cannot expand without bound.
"""

import ipaddress
import socket
import threading
import time
import zlib
from dataclasses import dataclass

import httpx

from app.config import get_settings
from app.tools.errors import ToolError
from app.tools.sanitize import visible_text

MAX_REDIRECTS = 3
TIMEOUT_SECONDS = 10
MAX_BODY_BYTES = 2 * 1024 * 1024
ALLOWED_CONTENT_TYPES = frozenset({"text/html", "text/plain"})
ALLOWED_SCHEMES = frozenset({"http", "https"})
# Only encodings whose decoded size can be capped while decoding.
ACCEPT_ENCODING = "gzip, deflate"
ZLIB_ENCODINGS = frozenset({"gzip", "x-gzip", "deflate"})
ZLIB_AUTO_HEADER = 32 + zlib.MAX_WBITS  # accept a gzip or a zlib header
USER_AGENT = "AgentFlowFetcher/1.0"

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class PublicTarget:
    url: httpx.URL  # as given, with the host name
    ips: list[IPAddress]  # the checked addresses the request may go to


def is_public(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def time_left(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ToolError(f"page took longer than {TIMEOUT_SECONDS} s to fetch")
    return remaining


def lookup(host: str, port: int | None, timeout: float) -> list[tuple]:
    """getaddrinfo, bounded: a lookup still running after `timeout` is abandoned."""
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["infos"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except BaseException as error:  # handed back to the caller below
            outcome["error"] = error

    worker = threading.Thread(target=run, name="fetch-dns", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise ToolError(f"DNS lookup for {host!r} timed out")
    error = outcome.get("error")
    if isinstance(error, socket.gaierror | UnicodeError):
        raise ToolError(f"could not resolve host {host!r}: {error}")
    if error is not None:
        raise error  # type: ignore[misc]
    return outcome["infos"]  # type: ignore[return-value]


def resolve_public(url: str | httpx.URL, timeout: float = TIMEOUT_SECONDS) -> PublicTarget:
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as error:
        raise ToolError(f"invalid URL: {error}") from None
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise ToolError(f"only http and https URLs can be fetched, not {parsed.scheme or 'none'!r}")
    host = parsed.host
    if not host:
        raise ToolError("URL has no host")
    if parsed.userinfo:
        raise ToolError("URLs with credentials are not fetched")

    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        infos = lookup(host, parsed.port, timeout)
        try:
            # Scope ids ("fe80::1%eth0") are not part of the address.
            addresses = [ipaddress.ip_address(str(info[4][0]).split("%")[0]) for info in infos]
        except ValueError:
            raise ToolError(f"host {host!r} resolved to an unusable address") from None
    if not addresses:
        raise ToolError(f"could not resolve host {host!r}")
    blocked = [str(ip) for ip in addresses if not is_public(ip)]
    if blocked:
        raise ToolError(f"host {host!r} resolves to an address that is not public: {blocked[0]}")
    return PublicTarget(url=parsed, ips=list(dict.fromkeys(addresses)))


def assert_public_url(url: str) -> None:
    """Raise ToolError unless `url` is http(s) and every address of its host is public."""
    resolve_public(url)


def pinned_request(
    client: httpx.Client, url: httpx.URL, ip: IPAddress, timeout: float
) -> httpx.Request:
    host_header = url.netloc.decode("ascii").rpartition("@")[2]
    extensions = {"sni_hostname": url.host} if url.scheme == "https" else {}
    return client.build_request(
        "GET",
        url.copy_with(host=str(ip)),
        headers={"Host": host_header},
        extensions=extensions,
        timeout=timeout,
    )


def open_response(client: httpx.Client, target: PublicTarget, deadline: float) -> httpx.Response:
    """Send to each checked address in turn until one accepts the connection."""
    for index, ip in enumerate(target.ips):
        request = pinned_request(client, target.url, ip, time_left(deadline))
        try:
            return client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if index == len(target.ips) - 1:
                raise
    raise AssertionError("unreachable: a target always has an address")


def media_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";")[0].strip().lower()


class BodyDecoder:
    """Undoes Content-Encoding, never producing more than `limit` + 1 bytes in total."""

    def __init__(self, content_encoding: str, limit: int) -> None:
        encoding = content_encoding.strip().lower()
        if encoding in ("", "identity"):
            self.inflater = None
        elif encoding in ZLIB_ENCODINGS:
            self.inflater = zlib.decompressobj(wbits=ZLIB_AUTO_HEADER)
        else:
            raise ToolError(f"unsupported content encoding {encoding!r}")
        self.limit = limit
        self.body = bytearray()

    def _append(self, data: bytes) -> None:
        self.body.extend(data)
        if len(self.body) > self.limit:
            raise ToolError("response is larger than 2 MB")

    def _room(self) -> int:
        return self.limit - len(self.body) + 1

    def feed(self, chunk: bytes) -> None:
        if self.inflater is None:
            self._append(chunk)
            return
        try:
            self._append(self.inflater.decompress(chunk, self._room()))
            while self.inflater.unconsumed_tail:
                self._append(self.inflater.decompress(self.inflater.unconsumed_tail, self._room()))
        except zlib.error as error:
            raise ToolError(f"could not decode compressed response: {error}") from None

    def finish(self) -> bytes:
        if self.inflater is not None:
            try:
                self._append(self.inflater.flush(self._room()))
            except zlib.error as error:
                raise ToolError(f"could not decode compressed response: {error}") from None
        return bytes(self.body)


def read_limited(response: httpx.Response, deadline: float) -> bytes:
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ToolError("response is larger than 2 MB")
    decoder = BodyDecoder(response.headers.get("content-encoding", ""), MAX_BODY_BYTES)
    received = 0
    for chunk in response.iter_raw():
        received += len(chunk)
        if received > MAX_BODY_BYTES:
            raise ToolError("response is larger than 2 MB")
        decoder.feed(chunk)
        time_left(deadline)
    return decoder.finish()


def fetch_page(url: str, *, transport: httpx.BaseTransport | None = None) -> str:
    """Visible text of a public http(s) page, at most TOOL_RESULT_MAX_CHARS characters."""
    deadline = time.monotonic() + TIMEOUT_SECONDS
    current: str | httpx.URL = url
    with httpx.Client(
        transport=transport,
        timeout=TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,  # an environment proxy would bypass the pinned address
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html, text/plain;q=0.9",
            "Accept-Encoding": ACCEPT_ENCODING,
        },
    ) as client:
        for _hop in range(MAX_REDIRECTS + 1):
            target = resolve_public(current, time_left(deadline))
            try:
                response = open_response(client, target, deadline)
                try:
                    # httpx counts a 3xx as a redirect only when it has a Location.
                    if response.is_redirect:
                        current = target.url.join(response.headers["location"])
                        continue
                    if response.status_code >= 400:
                        raise ToolError(f"HTTP {response.status_code} from {target.url.host}")
                    kind = media_type(response)
                    if kind not in ALLOWED_CONTENT_TYPES:
                        raise ToolError(f"unsupported content type {kind or 'none'!r}")
                    body = read_limited(response, deadline)
                    charset = response.charset_encoding or "utf-8"
                finally:
                    response.close()
            except httpx.TimeoutException:
                raise ToolError(f"request to {target.url.host} timed out") from None
            except httpx.HTTPError as error:
                raise ToolError(f"request to {target.url.host} failed: {error}") from None
            try:
                decoded = body.decode(charset, errors="replace")
            except LookupError:  # unknown charset name
                decoded = body.decode("utf-8", errors="replace")
            text = visible_text(decoded) if kind == "text/html" else decoded.strip()
            return text[: get_settings().tool_result_max_chars]
    raise ToolError(f"more than {MAX_REDIRECTS} redirects")
