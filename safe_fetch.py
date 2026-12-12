import ipaddress
import socket
import time
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from urllib3 import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
from urllib3.util import connection

MAX_REDIRECTS = 5
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
SENSITIVE_HEADERS = ("Authorization", "Cookie", "Proxy-Authorization")
NAT64_NETWORKS = tuple(map(ipaddress.IPv6Network, ("64:ff9b::/96", "64:ff9b:1::/48")))
IPV6_TRANSITION_NETWORKS = tuple(map(ipaddress.IPv6Network, ("2002::/16", "2001::/32")))


class UnsafeURLError(ValueError):
    """Abort the download without retrying or returning response content."""

    def __init__(self):
        super().__init__("URL 不允许")


def _ip_address(value):
    ip = ipaddress.ip_address(value)
    if ip.version == 6 and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def _is_public_ip(ip):
    if not ip.is_global or (
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_multicast or ip.is_reserved or ip.is_unspecified
    ):
        return False
    if ip.version == 6:
        if ip.sixtofour is not None and not _is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None and not all(_is_public_ip(address) for address in ip.teredo):
            return False
        # Python releases differ on the outer flags for transition addresses.
        if any(ip in network for network in NAT64_NETWORKS + IPV6_TRANSITION_NETWORKS):
            return False
    return True


def _has_control_characters(value):
    return any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)


def _literal_address(host):
    try:
        return _ip_address(host)
    except ValueError:
        # The system resolver also accepts non-canonical IPv4 literals.
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None


def assert_static_url(url):
    """Validate URL syntax and literal destinations without resolving DNS."""
    if _has_control_characters(url):
        raise UnsafeURLError()
    try:
        parsed = urlparse(url)
        port = parsed.port
        host = (parsed.hostname or "").rstrip(".")
    except ValueError:
        raise UnsafeURLError() from None
    origin_text = url.partition(":")[0] + parsed.netloc
    if (
        parsed.scheme not in ("http", "https") or not host or port == 0
        or parsed.username is not None or parsed.password is not None
        or "%" in host or host == "localhost" or host.endswith(".localhost")
        or "\\" in origin_text or any(char.isspace() for char in origin_text)
    ):
        raise UnsafeURLError()
    literal = _literal_address(host)
    if literal is not None and not _is_public_ip(literal):
        raise UnsafeURLError()
    return parsed


def assert_safe_url(url):
    """Return the DNS answers only if every address is public."""
    parsed = assert_static_url(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        answers = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(_ip_address(answer[4][0]) for answer in answers))
    except OSError:
        raise requests.exceptions.ConnectionError("DNS resolution failed") from None
    except ValueError:
        raise UnsafeURLError() from None
    if not ips:
        raise requests.exceptions.ConnectionError("DNS resolution failed")
    if any(not _is_public_ip(ip) for ip in ips):
        raise UnsafeURLError()
    return [str(ip) for ip in ips]


def _pinned_pool(pool_class, addresses):
    class PinnedConnection(pool_class.ConnectionCls):
        def _new_conn(self):
            # Keep the original hostname for HTTP Host, TLS SNI and certificate validation.
            last_error = None
            for address in addresses:
                try:
                    sock = connection.create_connection(
                        (address, self.port),
                        timeout=self.timeout,
                        source_address=self.source_address,
                        socket_options=self.socket_options,
                    )
                except OSError as error:
                    last_error = error
                    continue

                try:
                    peer = _ip_address(sock.getpeername()[0])
                    if peer == _ip_address(address) and _is_public_ip(peer):
                        return sock
                except (OSError, ValueError):
                    pass
                sock.close()
                raise UnsafeURLError()

            if isinstance(last_error, TimeoutError):
                raise ConnectTimeoutError(self, "Download connection timed out") from last_error
            raise NewConnectionError(self, "Could not connect to download host") from last_error

    class PinnedPool(pool_class):
        ConnectionCls = PinnedConnection

    return PinnedPool


class _PinnedAdapter(HTTPAdapter):
    def __init__(self, addresses):
        self.addresses = addresses
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _pinned_pool(HTTPConnectionPool, self.addresses),
            "https": _pinned_pool(HTTPSConnectionPool, self.addresses),
        }

    def proxy_manager_for(self, proxy, **kwargs):
        # An external proxy could resolve the target independently.
        raise UnsafeURLError()


class _SingleHopSession(requests.Session):
    def resolve_redirects(self, *args, **kwargs):
        # Do not let Requests read a redirect body just to populate Response.next.
        return iter(())


def _origin(parsed):
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def _close_with_session(response, session):
    close_response = response.close
    closed = False

    def close():
        nonlocal closed
        if not closed:
            closed = True
            try:
                close_response()
            finally:
                session.close()

    response.close = close


def safe_request(method, url, **kwargs):
    """Validate and pin each hop before sending the HTTP request."""
    kwargs.pop("allow_redirects", None)
    stream = kwargs.pop("stream", False)
    deadline = kwargs.pop("deadline", None)
    timeout = kwargs.pop("timeout", None)
    if kwargs.get("headers") is not None:
        kwargs["headers"] = CaseInsensitiveDict(kwargs["headers"])
    current = url
    for redirect_count in range(MAX_REDIRECTS + 1):
        addresses = assert_safe_url(current)
        parsed = urlparse(current)
        hop_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Download exceeded its time limit.")
            if isinstance(timeout, tuple):
                hop_timeout = tuple(remaining if value is None else min(remaining, value) for value in timeout)
            else:
                hop_timeout = remaining if timeout is None else min(remaining, timeout)
        session = _SingleHopSession()
        response = None
        try:
            session.trust_env = False
            session.mount(f"{parsed.scheme}://", _PinnedAdapter(addresses))
            response = session.request(
                method, current, allow_redirects=False, stream=True, timeout=hop_timeout, **kwargs,
            )
        finally:
            if response is None:
                session.close()
        _close_with_session(response, session)

        if response.status_code not in REDIRECT_STATUSES:
            if not stream:
                try:
                    response.content
                finally:
                    response.close()
            return response

        try:
            location = response.headers.get("Location")
            if not location or _has_control_characters(location) or redirect_count == MAX_REDIRECTS:
                raise UnsafeURLError()
            try:
                target = urljoin(response.url or current, location)
            except ValueError:
                raise UnsafeURLError() from None
            target_parsed = assert_static_url(target)
            if _origin(parsed) != _origin(target_parsed):
                headers = kwargs.get("headers")
                if headers is not None:
                    headers = headers.copy()
                    for name in SENSITIVE_HEADERS:
                        headers.pop(name, None)
                    kwargs["headers"] = headers
                kwargs.pop("auth", None)
                kwargs.pop("cookies", None)
            kwargs.pop("params", None)
            current = target
        finally:
            response.close()

    raise UnsafeURLError()


def safe_get(url, **kwargs):
    return safe_request("GET", url, **kwargs)


def safe_head(url, **kwargs):
    return safe_request("HEAD", url, **kwargs)
