"""Fetch a public web page as visible text, with SSRF defences.

Every hop (the first URL and each redirect) is resolved and checked: all of the
host's addresses must be public. The request then goes to the checked address
itself, with the original name kept in the Host header and in TLS SNI and
certificate checks, so DNS cannot answer differently between check and connect.
"""

import ipaddress
import socket
import time
from dataclasses import dataclass

import httpx

from app.tools.errors import ToolError
from app.tools.sanitize import visible_text

MAX_REDIRECTS = 3
TIMEOUT_SECONDS = 10
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_TEXT_CHARS = 8000
ALLOWED_CONTENT_TYPES = frozenset({"text/html", "text/plain"})
ALLOWED_SCHEMES = frozenset({"http", "https"})
USER_AGENT = "AgentFlowFetcher/1.0"

type IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class PublicTarget:
    url: httpx.URL  # as given, with the host name
    ip: IPAddress  # the checked address the request must go to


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


def resolve_public(url: str | httpx.URL) -> PublicTarget:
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
        try:
            infos = socket.getaddrinfo(host, parsed.port, type=socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError) as error:
            raise ToolError(f"could not resolve host {host!r}: {error}") from None
        # Scope ids ("fe80::1%eth0") are not part of the address.
        addresses = [ipaddress.ip_address(str(info[4][0]).split("%")[0]) for info in infos]
    if not addresses:
        raise ToolError(f"could not resolve host {host!r}")
    blocked = [str(ip) for ip in addresses if not is_public(ip)]
    if blocked:
        raise ToolError(f"host {host!r} resolves to an address that is not public: {blocked[0]}")
    return PublicTarget(url=parsed, ip=addresses[0])


def assert_public_url(url: str) -> None:
    """Raise ToolError unless `url` is http(s) and every address of its host is public."""
    resolve_public(url)


def pinned_request(client: httpx.Client, target: PublicTarget) -> httpx.Request:
    url = target.url
    host_header = url.netloc.decode("ascii").rpartition("@")[2]
    extensions = {"sni_hostname": url.host} if url.scheme == "https" else {}
    return client.build_request(
        "GET",
        url.copy_with(host=str(target.ip)),
        headers={"Host": host_header},
        extensions=extensions,
    )


def media_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";")[0].strip().lower()


def read_limited(response: httpx.Response, deadline: float) -> bytes:
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ToolError("response is larger than 2 MB")
    body = bytearray()
    for chunk in response.iter_bytes():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            raise ToolError("response is larger than 2 MB")
        if time.monotonic() > deadline:
            raise ToolError(f"page took longer than {TIMEOUT_SECONDS} s to download")
    return bytes(body)


def fetch_page(url: str, *, transport: httpx.BaseTransport | None = None) -> str:
    """Visible text of a public http(s) page, at most 8000 characters."""
    deadline = time.monotonic() + TIMEOUT_SECONDS
    current: str | httpx.URL = url
    with httpx.Client(
        transport=transport,
        timeout=TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,  # an environment proxy would bypass the pinned address
        headers={"User-Agent": USER_AGENT, "Accept": "text/html, text/plain;q=0.9"},
    ) as client:
        for _hop in range(MAX_REDIRECTS + 1):
            target = resolve_public(current)
            try:
                response = client.send(pinned_request(client, target), stream=True)
                try:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise ToolError("redirect without a Location header")
                        current = target.url.join(location)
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
            return text[:MAX_TEXT_CHARS]
    raise ToolError(f"more than {MAX_REDIRECTS} redirects")
