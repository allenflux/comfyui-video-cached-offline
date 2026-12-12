import base64
import functools
import importlib
import json
import shutil
import socket
import ssl
import subprocess
import threading
from contextlib import contextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest


@pytest.fixture
def module(node_module):
    return importlib.import_module(f"{node_module.__package__}.safe_proxy")


def _request(proxy_url, target, authorization=None, method="GET"):
    if authorization is None:
        token = urlsplit(proxy_url).password
        authorization = b"Basic " + base64.b64encode(f"u:{token}".encode("ascii"))
    with socket.create_connection(("127.0.0.1", urlsplit(proxy_url).port), timeout=2) as client:
        headers = f"{method} {target} HTTP/1.1\r\n".encode("ascii")
        if authorization:
            headers += b"Proxy-Authorization: " + authorization + b"\r\n"
        client.sendall(headers + b"\r\n")
        return client.recv(4096)


@pytest.mark.parametrize("bad_auth", [b"", b"Basic AAAA"])
def test_proxy_requires_authentication(module, monkeypatch, bad_auth):
    validate = Mock()
    monkeypatch.setattr(module, "assert_safe_url", validate)
    with module.SafeProxy() as proxy:
        assert b" 407 " in _request(proxy.url, "http://media.example/", bad_auth)
        assert not proxy.blocked
    validate.assert_not_called()


@pytest.mark.parametrize(("target", "method"), [
    ("http://127.0.0.1/", "GET"),
    ("[::1]:443", "CONNECT"),
    ("file:///fixture", "GET"),
])
def test_proxy_rejects_policy_targets_before_connecting(module, monkeypatch, target, method):
    connect = Mock()
    monkeypatch.setattr(module, "_connect", connect)
    with module.SafeProxy() as proxy:
        assert b" 403 " in _request(proxy.url, target, method=method)
        assert proxy.blocked
    connect.assert_not_called()


def test_proxy_reports_dns_failure(module, monkeypatch):
    monkeypatch.setattr(module, "assert_safe_url", Mock(side_effect=OSError("resolution failed")))
    with module.SafeProxy() as proxy:
        assert b" 502 " in _request(proxy.url, "http://media.example/")
        assert not proxy.blocked


def test_pinned_connection_falls_back_and_verifies_peer(module, monkeypatch):
    good = Mock()
    good.getpeername.return_value = ("8.8.8.8", 443)
    connect = Mock(side_effect=[OSError(), good])
    monkeypatch.setattr(module.socket, "create_connection", connect)
    assert module._connect(["1.1.1.1", "8.8.8.8"], 443) is good
    assert [call.args[0] for call in connect.call_args_list] == [("1.1.1.1", 443), ("8.8.8.8", 443)]

    connect.side_effect = None
    connect.return_value = good
    with pytest.raises(module.UnsafeURLError):
        module._connect(["1.1.1.1"], 443)
    good.close.assert_called_once()


def test_proxy_closes_active_tunnel_and_listener(module, monkeypatch):
    upstream, other_end = socket.socketpair()
    other_end.settimeout(2)
    monkeypatch.setattr(module, "assert_safe_url", Mock(return_value=["1.1.1.1"]))
    monkeypatch.setattr(module, "_connect", Mock(return_value=upstream))
    with other_end, module.SafeProxy() as proxy:
        port = urlsplit(proxy.url).port
        auth = base64.b64encode(f"u:{urlsplit(proxy.url).password}".encode())
        worker = proxy._worker
        server = proxy._server
        with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
            client.sendall(b"CONNECT media.example:443 HTTP/1.1\r\nProxy-Authorization: Basic " + auth + b"\r\n\r\n")
            assert b" 200 " in client.recv(4096)
            client.sendall(b"sample")
            assert other_end.recv(6) == b"sample"
            threads = tuple(server._threads)
            assert threads
        # The upstream stays active until context teardown, even after the
        # client closes its side of the tunnel.
    assert other_end.fileno() == -1
    assert upstream.fileno() == -1
    assert not worker.is_alive() and all(not thread.is_alive() for thread in threads)
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=0.2)


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
def test_blocked_flag_overrides_any_downloader_result(module, monkeypatch, outcome):
    monkeypatch.setattr(module, "assert_safe_url", Mock(side_effect=module.UnsafeURLError()))
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "media.example")
    monkeypatch.setenv("HTTP_PROXY", "http://media.example:9")

    def run(args, *, env, **kwargs):
        url = args[args.index("--proxy") + 1]
        assert "NO_PROXY" not in env and "no_proxy" not in env
        assert all(env[key] == url for key in ("http_proxy", "https_proxy", "all_proxy",
                                                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"))
        assert args[args.index("--downloader") + 1] == "native"
        has_incompatible_flag = "--no-js-runtimes" in args
        assert not has_incompatible_flag
        assert b" 403 " in _request(url, "http://blocked.example/")
        if outcome == "failure":
            raise subprocess.CalledProcessError(1, args, stderr=url)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(args, 0.1, stderr=url)
        return subprocess.CompletedProcess(args, 0, stdout=url, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(module.UnsafeURLError, match="^URL 不允许$") as error:
        module.run_ytdlp(["yt-dlp", "--", "https://media.example/"], timeout=0.1)
    assert error.value.__context__ is None


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
def test_downloader_never_returns_proxy_credentials(module, monkeypatch, outcome):
    secrets_observed = []

    def run(args, **kwargs):
        url = args[args.index("--proxy") + 1]
        secrets_observed.append(urlsplit(url).password)
        if outcome == "failure":
            raise subprocess.CalledProcessError(1, args, stderr=url)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(args, 0.1, stderr=url)
        return subprocess.CompletedProcess(args, 0, stdout=url, stderr=url)

    monkeypatch.setattr(subprocess, "run", run)
    command = ["yt-dlp", "--", "https://media.example/"]
    if outcome == "success":
        result = module.run_ytdlp(command, timeout=1)
        assert secrets_observed[0] not in repr(result)
    else:
        with pytest.raises((subprocess.CalledProcessError, subprocess.TimeoutExpired)) as error:
            module.run_ytdlp(command, timeout=1)
        assert secrets_observed[0] not in repr(error.value)
        assert error.value.__context__ is None


@contextmanager
def _fixture_server(directory, certificate=None, *, redirect=False):
    requests_seen = []
    names = []

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            requests_seen.append((self.path, self.headers.get("Proxy-Authorization")))
            if redirect and self.path == "/start.m3u8":
                self.send_response(302)
                self.send_header("Location", "/master.m3u8")
                self.end_headers()
                return
            super().do_GET()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(directory)))
    if certificate:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(*certificate)
        tls.set_servername_callback(lambda sock, name, ctx: names.append(name))
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    worker.start()
    try:
        yield server.server_port, requests_seen, names
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def _write_hls_fixture(tmp_path, kind):
    origin = tmp_path / "origin"
    origin.mkdir()
    flags = ["-hls_segment_type", kind] if kind != "aes128" else []
    if kind == "aes128":
        key = origin / "media.key"
        key.write_bytes(b"123456789abcdefg")
        key_info = tmp_path / "key-info"
        key_info.write_text(f"media.key\n{key}\n")
        flags = ["-hls_key_info_file", str(key_info)]
    for name, width in (("main", 80), ("small", 64)):
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={width}x48:rate=8:duration=1",
             "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-c:v", "libx264",
             "-threads", "1", "-c:a", "aac", "-f", "hls", *flags, str(origin / f"{name}.m3u8")],
            check=True, capture_output=True,
        )
    (origin / "master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=250000,RESOLUTION=80x48\nmain.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=100000,RESOLUTION=64x48\nsmall.m3u8\n"
    )
    return origin


@pytest.mark.parametrize("kind", ["mpegts", "fmp4", "aes128"])
def test_real_native_ytdlp_hls(module, node_module, monkeypatch, tmp_path, kind):
    if any(shutil.which(tool) is None for tool in ("yt-dlp", "ffmpeg", "ffprobe", "openssl")):
        pytest.skip("yt-dlp/FFmpeg/OpenSSL not installed")
    origin = _write_hls_fixture(tmp_path, kind)
    cert, private_key = tmp_path / "certificate.pem", tmp_path / "private.pem"
    tls = kind == "aes128"
    if tls:
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=media.example", "-addext", "subjectAltName=DNS:media.example",
             "-keyout", str(private_key), "-out", str(cert)], check=True, capture_output=True,
        )
        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    with _fixture_server(origin, (cert, private_key) if tls else None) as (port, seen, names):
        def fixture_addresses(url):
            parsed = urlsplit(url)
            if parsed.hostname != "media.example" or parsed.port != port:
                raise module.UnsafeURLError()
            return ["127.0.0.1"]

        monkeypatch.setattr(module, "assert_safe_url", fixture_addresses)
        monkeypatch.setattr(module, "_is_public_ip", lambda address: address.is_loopback)
        monkeypatch.setattr(node_module, "assert_safe_url", fixture_addresses)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,*")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        real_run = subprocess.run
        cli_results = []

        def run(args, **kwargs):
            if args[0] != "yt-dlp":
                return real_run(args, **kwargs)
            common = ["--verbose", "--compat-options", "no-certifi"]
            result = real_run([args[0], *common, *args[1:]], **kwargs)
            cli_results.append(result)
            return result

        monkeypatch.setattr(subprocess, "run", run)
        is_video = hasattr(node_module, "LoadVideoFromURLCached")
        node = node_module.LoadVideoFromURLCached() if is_video else node_module.LoadAudioFromURLCached()
        suffix = "mp4" if is_video else "mp3"
        output = tmp_path / f"out.{suffix}"
        url = f"{'https' if tls else 'http'}://media.example:{port}/master.m3u8"
        assert node._download_with_yt_dlp(url, output, suffix)
        assert any("hlsnative" in (result.stdout + result.stderr) for result in cli_results)
        assert seen and all(authorization is None for _, authorization in seen)
        if tls:
            assert "media.example" in names
            assert any(path == "/media.key" for path, _ in seen)

    probe = subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)])
    expected = {"audio", "video"} if is_video else {"audio"}
    assert {stream["codec_type"] for stream in json.loads(probe)["streams"]} == expected


def test_http_forwarding_uses_origin_form_and_one_body(module):
    client = Mock()
    client.recv.return_value = b"dy"
    upstream = Mock()
    upstream.recv.side_effect = [
        b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\nContent-Length: 2\r\n\r\nOK",
        b"",
    ]
    module._send_http(
        client, upstream, b"POST", urlsplit("http://media.example:8080/a?q=b"),
        [(b"host", b"wrong.example"), (b"proxy-authorization", b"credential"),
         (b"proxy-connection", b"keep-alive"), (b"content-length", b"4")], b"bo",
    )

    sent = b"".join(call.args[0] for call in upstream.sendall.call_args_list)
    assert sent.startswith(b"POST /a?q=b HTTP/1.1\r\nHost: media.example:8080\r\n")
    assert sent.endswith(b"Connection: close\r\n\r\nbody")
    assert b"credential" not in sent and b"wrong.example" not in sent
    assert b"Connection: close" in client.sendall.call_args.args[0]


def test_media_tool_wrappers_lock_each_input_to_local_protocols(module, monkeypatch, tmp_path):
    executable = tmp_path / "recorder"
    executable.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    executable.chmod(0o700)
    monkeypatch.setattr(module.shutil, "which", Mock(return_value=str(executable)))
    module._wrap_media_tools(tmp_path)
    for tool, arguments, expected in (
        ("ffmpeg", ["-i", "a.mp4", "-protocol_whitelist", "http", "-i", "b.mp4"], 2),
        ("ffprobe", ["-show_streams", "a.mp4"], 1),
        ("ffprobe", ["-show_entries", "format=duration", "a.mp4"], 1),
    ):
        args = subprocess.check_output([tmp_path / tool, *arguments], text=True).splitlines()
        assert args.count("-protocol_whitelist") == expected
        assert args.count("file,pipe") == expected
        assert "http" not in args


def test_real_ytdlp_surfaces_a_fixture_policy_denial(module, node_module, monkeypatch, tmp_path):
    if shutil.which("yt-dlp") is None:
        pytest.skip("yt-dlp not installed")
    allowed_by_preflight = Mock(return_value=["1.1.1.1"])
    rejected_by_proxy = Mock(side_effect=module.UnsafeURLError())
    monkeypatch.setattr(node_module, "assert_safe_url", allowed_by_preflight)
    monkeypatch.setattr(module, "assert_safe_url", rejected_by_proxy)
    is_video = hasattr(node_module, "LoadVideoFromURLCached")
    node = node_module.LoadVideoFromURLCached() if is_video else node_module.LoadAudioFromURLCached()
    url = "https://media.example/fixture.m3u8"
    with pytest.raises(module.UnsafeURLError, match="^URL 不允许$"):
        if is_video:
            node._estimate_size_bytes(url)
        else:
            node._download_with_yt_dlp(url, tmp_path / "out.mp3", "mp3")
    allowed_by_preflight.assert_called_once_with(url)
    rejected_by_proxy.assert_called()
    assert not list(tmp_path.glob("out.*"))


@pytest.mark.parametrize(("entry", "blocked_path", "kind"), [
    ("/start.m3u8", "/master.m3u8", "mpegts"),
    ("/master.m3u8", "/main0.ts", "mpegts"),
    ("/master.m3u8", "/media.key", "aes128"),
])
def test_real_ytdlp_surfaces_denial_after_initial_request(
    module, node_module, monkeypatch, tmp_path, entry, blocked_path, kind,
):
    if any(shutil.which(tool) is None for tool in ("yt-dlp", "ffmpeg")):
        pytest.skip("yt-dlp/FFmpeg not installed")
    origin = _write_hls_fixture(tmp_path, kind)
    denied = []
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,*")

    with _fixture_server(origin, redirect=entry == "/start.m3u8") as (port, seen, _):
        def fixture_addresses(url):
            parsed = urlsplit(url)
            if parsed.hostname != "media.example" or parsed.port != port:
                raise module.UnsafeURLError()
            return ["127.0.0.1"]

        def fixture_policy(url):
            addresses = fixture_addresses(url)
            path = urlsplit(url).path
            if path == blocked_path:
                denied.append(path)
                raise module.UnsafeURLError()
            return addresses

        # Use ordinary FFmpeg-generated media and deny one of its legitimate
        # routes in the test policy. No private target is needed to check that
        # the proxy intercepts subsequent requests and rejects the whole job.
        monkeypatch.setattr(node_module, "assert_safe_url", fixture_addresses)
        monkeypatch.setattr(module, "assert_safe_url", fixture_policy)
        monkeypatch.setattr(module, "_is_public_ip", lambda address: address.is_loopback)
        is_video = hasattr(node_module, "LoadVideoFromURLCached")
        node = node_module.LoadVideoFromURLCached() if is_video else node_module.LoadAudioFromURLCached()
        suffix = "mp4" if is_video else "mp3"
        target = tmp_path / f"out.{suffix}"
        with pytest.raises(module.UnsafeURLError, match="^URL 不允许$"):
            node._download_with_yt_dlp(f"http://media.example:{port}{entry}", target, suffix)

    assert set(denied) == {blocked_path}
    paths = {path for path, _ in seen}
    assert entry in paths
    assert blocked_path not in paths
    assert not list(tmp_path.glob("out.*"))
    assert not list(tmp_path.glob(".ytdlp_*"))


def test_real_ytdlp_keeps_local_file_input_disabled(module, tmp_path):
    if shutil.which("yt-dlp") is None:
        pytest.skip("yt-dlp not installed")
    fixture = tmp_path / "fixture.m3u8"
    marker = "LOCAL_MEDIA_FIXTURE_CONTENT"
    fixture.write_text(f"#EXTM3U\n#{marker}\n")
    output = tmp_path / "out.mp4"
    result = module.run_ytdlp([
        "yt-dlp", "--ignore-config", "--no-playlist", "-o", str(output), "--", fixture.as_uri(),
    ], timeout=5)
    assert result.returncode != 0
    assert "file://" in result.stderr
    assert "disabled" in result.stderr or "unsupported" in result.stderr.lower()
    assert marker not in result.stdout + result.stderr
    assert not output.exists()
