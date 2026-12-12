"""Per-process-invocation HTTP proxy for the media downloader."""

import base64
import hmac
import os
import re
import secrets
import select
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .safe_fetch import UnsafeURLError, _ip_address, _is_public_ip, assert_safe_url

MAX_CONNECTIONS = 32
MAX_HEADERS = 64 * 1024
CHUNK_SIZE = 16 * 1024
CONNECT_TIMEOUT = 5
IO_TIMEOUT = 15
TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
AUTH_HEADER = b"proxy-authorization"
PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy")
YTDLP_PROTOCOL_FILTER = "[protocol~='^(m3u8(_native)?|https?)$']"
MEDIA_TOOL_WRAPPER = """\
import os
import sys

binary, tool, *args = sys.argv[1:]
filtered = []
arguments = iter(args)
for arg in arguments:
    if arg == '-protocol_whitelist':
        next(arguments, None)
        continue
    if arg == '-i':
        filtered.extend(('-protocol_whitelist', 'file,pipe'))
    filtered.append(arg)
if tool == 'ffprobe' and '-i' not in filtered and any(
    flag in filtered for flag in ('-show_streams', '-show_format', '-show_entries')
):
    filtered[-1:-1] = ['-protocol_whitelist', 'file,pipe']
os.execv(binary, [binary, *filtered])
"""


def _reply(sock, status):
    challenge = 'Proxy-Authenticate: Basic realm="media downloader"\r\n' if status.startswith("407 ") else ""
    sock.sendall(f"HTTP/1.1 {status}\r\n{challenge}Connection: close\r\nContent-Length: 0\r\n\r\n".encode("ascii"))


def _close(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


def _read_head(sock):
    """Read one bounded HTTP header block and preserve bytes already received after it."""
    deadline = time.monotonic() + IO_TIMEOUT
    data = bytearray()
    while len(data) <= MAX_HEADERS:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        sock.settimeout(remaining)
        chunk = sock.recv(CHUNK_SIZE)
        if not chunk:
            break
        data.extend(chunk)
        separator = data.find(b"\r\n\r\n")
        if 0 <= separator <= MAX_HEADERS:
            sock.settimeout(IO_TIMEOUT)
            lines = bytes(data[:separator]).split(b"\r\n")
            return lines[0], lines[1:], bytes(data[separator + 4:])
    raise ValueError("Invalid HTTP headers")


def _headers(lines):
    result = []
    for line in lines:
        name, separator, value = line.partition(b":")
        if not separator or not TOKEN.fullmatch(name) or any(
            char < 32 and char != 9 or char == 127 for char in value
        ):
            raise ValueError("Invalid HTTP header")
        result.append((name.lower(), value.strip(b" \t")))
    return result


def _connect(addresses, port):
    deadline = time.monotonic() + CONNECT_TIMEOUT
    for address in addresses:
        if not _is_public_ip(_ip_address(address)):
            raise UnsafeURLError()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            sock = socket.create_connection((address, port), timeout=remaining)
        except OSError:
            continue
        try:
            peer = _ip_address(sock.getpeername()[0])
            if peer != _ip_address(address) or not _is_public_ip(peer):
                raise UnsafeURLError()
            sock.settimeout(IO_TIMEOUT)
            return sock
        except (ValueError, OSError):
            _close(sock)
            raise UnsafeURLError() from None
    raise ConnectionError("Upstream connection failed")


def _tunnel(client, upstream):
    peers = {client: upstream, upstream: client}
    while peers:
        ready, _, _ = select.select(list(peers), [], [], IO_TIMEOUT)
        if not ready:
            return
        for source in ready:
            target = peers[source]
            chunk = source.recv(CHUNK_SIZE)
            if chunk:
                target.sendall(chunk)
            else:
                peers.pop(source)
                try:
                    target.shutdown(socket.SHUT_WR)
                except OSError:
                    pass


def _send_http(client, upstream, method, parsed, headers, buffered):
    # Exactly one upstream HTTP message per client connection. Never forward a
    # second pipelined request or an ambiguous content length/transfer coding.
    lengths = [value for name, value in headers if name == b"content-length"]
    length = int(lengths[0]) if lengths else 0
    ignored = {b"host", b"connection", b"proxy-connection", AUTH_HEADER, b"keep-alive", b"upgrade", b"te", b"trailer"}
    for name, value in headers:
        if name == b"connection":
            ignored.update(part.strip().lower() for part in value.split(b","))
    ignored.discard(b"content-length")
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    upstream.sendall(b"".join([
        method + b" " + path.encode("ascii") + b" HTTP/1.1\r\n",
        b"Host: " + parsed.netloc.encode("ascii") + b"\r\n",
        *(name + b": " + value + b"\r\n" for name, value in headers if name not in ignored),
        b"Connection: close\r\n\r\n",
    ]))
    upstream.sendall(buffered[:length])
    remaining = max(0, length - len(buffered))
    while remaining:
        data = client.recv(min(CHUNK_SIZE, remaining))
        if not data:
            return
        upstream.sendall(data)
        remaining -= len(data)

    line, response_headers, data = _read_head(upstream)
    if not line.startswith((b"HTTP/1.0 ", b"HTTP/1.1 ")):
        raise ValueError("Invalid upstream HTTP response")
    response_headers = _headers(response_headers)
    client.sendall(b"".join([
        line + b"\r\n",
        *(name + b": " + value + b"\r\n" for name, value in response_headers
          if name not in (b"connection", b"keep-alive", b"proxy-connection")),
        b"Connection: close\r\n\r\n",
        data,
    ]))
    while chunk := upstream.recv(CHUNK_SIZE):
        client.sendall(chunk)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        try:
            self._handle_request(client)
        except (OSError, ValueError):
            # In-flight sockets may have been closed during proxy shutdown.
            return

    def _handle_request(self, client):
        try:
            line, lines, buffered = _read_head(client)
            headers = _headers(lines)
            method, target, version = line.split(b" ")
            if not TOKEN.fullmatch(method) or version not in (b"HTTP/1.0", b"HTTP/1.1"):
                raise ValueError("Invalid HTTP request")
            target = target.decode("ascii")
        except ValueError:
            _reply(client, "400 Bad Request")
            return

        supplied = [value for name, value in headers if name == AUTH_HEADER]
        if len(supplied) != 1 or not hmac.compare_digest(supplied[0], self.server.authorization):
            _reply(client, "407 Proxy Authentication Required")
            return

        try:
            connect = method == b"CONNECT"
            url = f"https://{target}/" if connect else target
            parsed = urlsplit(url)
            port = parsed.port
            if connect:
                if port is None or parsed.netloc != target:
                    raise UnsafeURLError()
            elif parsed.scheme != "http" or parsed.fragment:
                raise UnsafeURLError()
            else:
                lengths = [value for name, value in headers if name == b"content-length"]
                invalid_length = len(lengths) > 1 or any(
                    len(value) > 18 or not value.isdigit() for value in lengths
                )
                if invalid_length or any(name in (b"transfer-encoding", b"expect") for name, _ in headers):
                    _reply(client, "400 Bad Request")
                    return
            addresses = assert_safe_url(url)
            upstream = _connect(addresses, port if connect else (port or 80))
        except (UnsafeURLError, ValueError):
            self.server.blocked.set()
            _reply(client, "403 Forbidden")
            return
        except OSError:
            _reply(client, "502 Bad Gateway")
            return

        with self.server.active(upstream) as available:
            if not available:
                return
            if connect:
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                upstream.sendall(buffered)
                _tunnel(client, upstream)
            else:
                _send_http(client, upstream, method, parsed, headers, buffered)


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, authorization, blocked):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.authorization = authorization
        self.blocked = blocked
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.lock = threading.Lock()
        self.connections = set()
        self.stopping = False

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            with self.active(request) as available:
                if available:
                    super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    @contextmanager
    def active(self, sock):
        with self.lock:
            available = not self.stopping
            if available:
                self.connections.add(sock)
        try:
            yield available
        finally:
            _close(sock)
            with self.lock:
                self.connections.discard(sock)

    def close_connections(self):
        with self.lock:
            self.stopping = True
            connections = tuple(self.connections)
        for sock in connections:
            _close(sock)

    def handle_error(self, request, client_address):
        # Default socketserver tracebacks can include request-derived data.
        pass


class SafeProxy:
    """Bind and authenticate a loopback proxy for a single yt-dlp invocation."""

    def __enter__(self):
        self._secret = secrets.token_urlsafe(24)
        self._authorization = base64.b64encode(f"u:{self._secret}".encode("ascii"))
        self._blocked = threading.Event()
        self._server = _Server(b"Basic " + self._authorization, self._blocked)
        self.url = f"http://u:{self._secret}@127.0.0.1:{self._server.server_address[1]}"
        self._worker = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, name="safe-proxy",
        )
        try:
            self._worker.start()
        except BaseException:
            self._server.server_close()
            raise
        return self

    @property
    def blocked(self):
        return self._blocked.is_set()

    def __exit__(self, *exc):
        self._server.close_connections()
        self._server.shutdown()
        self._server.server_close()
        self._worker.join()
        del self._server, self._worker, self._secret, self._authorization, self.url

    def _redact(self, data):
        if not data:
            return data
        for secret in (self.url, self._secret, self._authorization.decode("ascii")):
            if isinstance(data, bytes):
                data = data.replace(secret.encode("ascii"), b"[redacted]")
            else:
                data = data.replace(secret, "[redacted]")
        return data


def _wrap_media_tools(directory):
    # yt-dlp can fall back to FFmpeg despite --downloader native, and some of
    # its ffprobe calls ignore --postprocessor-args entirely.
    for tool in ("ffmpeg", "ffprobe"):
        binary = shutil.which(tool)
        if binary is None:
            continue
        wrapper = Path(directory) / tool
        command = shlex.join([sys.executable, "-c", MEDIA_TOOL_WRAPPER, os.path.abspath(binary), tool])
        wrapper.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        wrapper.chmod(0o700)


def run_ytdlp(command, *, timeout, check=False):
    """Run the native HLS downloader and discard output whenever policy blocked a request."""
    with SafeProxy() as proxy, tempfile.TemporaryDirectory(prefix="ytdlp-tools-") as directory:
        _wrap_media_tools(directory)
        args = [
            command[0], "--proxy", proxy.url, "--downloader", "native",
            "--use-extractors", "generic", "--no-plugin-dirs",
            "--ffmpeg-location", directory,
            *command[1:],
        ]
        env = {name: value for name, value in os.environ.items() if name.lower() != "no_proxy"}
        for name in PROXY_VARIABLES:
            env[name] = env[name.upper()] = proxy.url
        error = None
        try:
            result = subprocess.run(
                args, env=env, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout, check=check,
            )
        except subprocess.CalledProcessError as exc:
            error = subprocess.CalledProcessError(
                exc.returncode, command[0], output=proxy._redact(exc.output), stderr=proxy._redact(exc.stderr),
            )
        except subprocess.TimeoutExpired as exc:
            error = subprocess.TimeoutExpired(command[0], exc.timeout)
        except OSError:
            error = OSError("Could not start yt-dlp")
        else:
            result.args = command[0]
            result.stdout = proxy._redact(result.stdout)
            result.stderr = proxy._redact(result.stderr)
    if proxy.blocked:
        raise UnsafeURLError()
    if error is not None:
        raise error
    return result
