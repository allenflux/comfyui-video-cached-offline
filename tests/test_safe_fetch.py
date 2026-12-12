import importlib.util
import io
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests


@pytest.fixture
def fetcher():
    path = Path(__file__).resolve().parents[1] / "safe_fetch.py"
    spec = importlib.util.spec_from_file_location("safe_fetch", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rejects_mixed_dns_answers(fetcher, monkeypatch):
    def resolve(*args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("1.1.1.1", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("fd00::1", 443, 0, 0)),
        ]

    monkeypatch.setattr(fetcher.socket, "getaddrinfo", resolve)
    with pytest.raises(fetcher.UnsafeURLError, match="URL 不允许"):
        fetcher.assert_safe_url("https://media.example/")


def test_rejects_loopback_before_request(fetcher, monkeypatch):
    request = Mock()
    monkeypatch.setattr(requests.Session, "request", request)

    with pytest.raises(fetcher.UnsafeURLError, match="URL 不允许"):
        fetcher.safe_get("http://127.0.0.1/")
    request.assert_not_called()


def test_http_head_rechecks_each_redirect(fetcher, monkeypatch):
    response = Mock(status_code=302, url=None, headers={"Location": "https://cdn.example/video"})
    close = response.close
    final = Mock(status_code=200)
    request = Mock(side_effect=[response, final])
    validate = Mock(return_value=["1.1.1.1"])
    monkeypatch.setattr(fetcher, "assert_safe_url", validate)
    monkeypatch.setattr(requests.Session, "request", request)

    assert fetcher.safe_head("https://media.example/video", timeout=2) is final
    assert [call.args[0] for call in validate.call_args_list] == [
        "https://media.example/video", "https://cdn.example/video",
    ]
    assert [call.args[0] for call in request.call_args_list] == ["HEAD", "HEAD"]
    assert all(not call.kwargs["allow_redirects"] for call in request.call_args_list)
    close.assert_called_once_with()


def test_five_redirect_limit(fetcher, monkeypatch):
    responses = [Mock(status_code=302, url=None, headers={"Location": "/next"}) for _ in range(6)]
    closes = [response.close for response in responses]
    request = Mock(side_effect=responses)
    monkeypatch.setattr(fetcher, "assert_safe_url", Mock(return_value=["1.1.1.1"]))
    monkeypatch.setattr(requests.Session, "request", request)

    with pytest.raises(fetcher.UnsafeURLError, match="URL 不允许"):
        fetcher.safe_get("https://media.example/start")
    assert request.call_count == 6
    for close in closes:
        close.assert_called_once()


@pytest.mark.parametrize("peer", ["1.1.1.1", "8.8.8.8", None])
def test_connection_checks_peer_before_using_socket(fetcher, monkeypatch, peer):
    sock = Mock()
    if peer is None:
        sock.getpeername.side_effect = OSError
    else:
        sock.getpeername.return_value = (peer, 443)
    connect = Mock(return_value=sock)
    monkeypatch.setattr(fetcher.connection, "create_connection", connect)
    with requests.Session() as session:
        adapter = fetcher._PinnedAdapter(["1.1.1.1"])
        session.mount("https://", adapter)
        conn = adapter.poolmanager.connection_from_url("https://media.example/video")._new_conn()
        assert conn.host == "media.example"
        if peer == "1.1.1.1":
            assert conn._new_conn() is sock
            sock.close.assert_not_called()
        else:
            with pytest.raises(fetcher.UnsafeURLError, match="URL 不允许"):
                conn._new_conn()
            sock.close.assert_called_once_with()

    assert connect.call_args.args[0] == ("1.1.1.1", 443)


@pytest.mark.parametrize("target", [
    "http://127.0.0.1/", "http://localhost/", "http://[::1]/",
    "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/", "http://2130706433/",
    "http://10.0.0.1/", "http://169.254.169.254/", "http://100.100.100.200/",
    "file:///etc/hostname", "gopher://example.com/", "dict://example.com/",
    "ftp://example.com/", "https://user:pass@media.example/",
    "https://:pass@media.example/", "https://bad host.example/",
    "https://bad\\host.example/", "https:// bad.example/", "h ttps://media.example/",
    "https://media.example/a\tb", "https://media.example/a\rb",
    "https://media.example/a\nb", "http://[64:ff9b::a00:1]/",
    "http://[64:ff9b:1::1]/", "http://[2002:a00:1::]/", "http://[2002:0808:0808::1]/",
    "http://[2001:0:808:808:0:ffff:f5ff:fffe]/",
])
def test_rejects_forbidden_url_without_dns(fetcher, monkeypatch, target):
    resolve = Mock()
    monkeypatch.setattr(fetcher.socket, "getaddrinfo", resolve)
    with pytest.raises(fetcher.UnsafeURLError, match="URL 不允许"):
        fetcher.assert_static_url(target)
    resolve.assert_not_called()


def test_missing_redirect_location_is_rejected(fetcher, monkeypatch):
    response = Mock(status_code=302, headers={})
    close = response.close
    monkeypatch.setattr(fetcher, "assert_safe_url", Mock(return_value=["1.1.1.1"]))
    monkeypatch.setattr(requests.Session, "request", Mock(return_value=response))

    with pytest.raises(fetcher.UnsafeURLError):
        fetcher.safe_get("https://media.example/")
    close.assert_called_once_with()


@pytest.mark.parametrize("location", ["http://127.0.0.1/", "file:///etc/hostname"])
def test_rejects_redirect_before_sending_next_request(fetcher, monkeypatch, location):
    url = "https://media.example/"
    response = Mock(status_code=302, url=url, headers={"Location": location})
    close = response.close
    send = Mock(return_value=response)
    monkeypatch.setattr(requests.Session, "request", send)
    monkeypatch.setattr(fetcher, "assert_safe_url", Mock(return_value=["1.1.1.1"]))

    with pytest.raises(fetcher.UnsafeURLError):
        fetcher.safe_get(url)
    send.assert_called_once()
    close.assert_called_once()


@pytest.mark.parametrize("location", [
    "http://media.example/file", "https://cdn.example/file", "https://media.example:8443/file",
])
def test_cross_origin_redirect_strips_sensitive_headers(fetcher, monkeypatch, location):
    url = "https://media.example/"
    redirect = Mock(status_code=302, url=url, headers={"Location": location})
    send = Mock(side_effect=[redirect, Mock(status_code=200)])
    monkeypatch.setattr(requests.Session, "request", send)
    monkeypatch.setattr(fetcher, "assert_safe_url", Mock(return_value=["1.1.1.1"]))
    headers = {"authorization": "fixture", "Cookie": "fixture", "Proxy-Authorization": "fixture", "Accept": "video/*"}

    fetcher.safe_get(url, headers=headers).close()

    assert send.call_args_list[0].kwargs["headers"]["Authorization"] == "fixture"
    assert dict(send.call_args_list[1].kwargs["headers"]) == {"Accept": "video/*"}
    assert len(headers) == 4


def test_session_lives_through_streaming_response(fetcher, monkeypatch):
    response = requests.Response()
    response.status_code = 200
    response.raw = io.BytesIO(b"fixture")
    close = Mock()
    monkeypatch.setattr(fetcher._SingleHopSession, "close", close)
    monkeypatch.setattr(requests.Session, "request", Mock(return_value=response))
    monkeypatch.setattr(fetcher, "assert_safe_url", Mock(return_value=["1.1.1.1"]))

    with fetcher.safe_get("https://media.example/", stream=True) as result:
        assert b"".join(result.iter_content(3)) == b"fixture"
        close.assert_not_called()

    result.close()
    close.assert_called_once()


def test_https_uses_original_hostname_for_tls(fetcher, monkeypatch, tmp_path):
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
         "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def handle_one_request(self):
            try:
                super().handle_one_request()
            except ConnectionResetError:
                # Older urllib3 closes here when hostname verification fails.
                pass

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"fixture")

        def log_message(self, *args):
            pass

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.set_servername_callback(lambda sock, name, ctx: seen.append(name))
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    monkeypatch.setattr(fetcher, "assert_safe_url", lambda url: ["127.0.0.1"])
    monkeypatch.setattr(fetcher, "_is_public_ip", lambda ip: ip.is_loopback)
    try:
        with fetcher.safe_get(
            f"https://localhost:{server.server_port}/", verify=str(cert), timeout=2, stream=True,
        ) as response:
            assert b"".join(response.iter_content(3)) == b"fixture"
        assert seen == ["localhost"]
        with pytest.raises(requests.exceptions.SSLError):
            fetcher.safe_get(f"https://127.0.0.1:{server.server_port}/", verify=str(cert), timeout=2)
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_non_streaming_response_releases_session_before_return(fetcher, monkeypatch):
    fixture = requests.Response()
    fixture.status_code = 200
    fixture.headers["Content-Type"] = "text/plain"
    fixture.encoding = "utf-8"
    fixture.raw = io.BytesIO(b"fixture")
    close = Mock()
    monkeypatch.setattr(fetcher._SingleHopSession, "close", close)
    monkeypatch.setattr(requests.Session, "request", Mock(return_value=fixture))
    monkeypatch.setattr(fetcher, "assert_safe_url", Mock(return_value=["1.1.1.1"]))

    response = fetcher.safe_get("https://media.example/", stream=False)

    close.assert_called_once()
    assert response.content == b"fixture"
    assert response.text == "fixture"
    assert response.headers["Content-Type"] == "text/plain"
    assert response.status_code == 200
    response.close()
    close.assert_called_once()


@pytest.mark.parametrize("redirect", [False, True])
def test_prepared_request_quotes_path_and_query_spaces(fetcher, monkeypatch, redirect):
    target = "https://media.example/a b?name=first last"
    start = "https://media.example/start"
    prepared_urls = []

    def send(adapter, request, **kwargs):
        prepared_urls.append(request.url)
        response = requests.Response()
        response.url, response.status_code = request.url, 200
        response.raw = io.BytesIO(b"fixture")
        if request.url == start:
            response.status_code = 302
            response.headers["Location"] = "/a b?name=first last"
        return response

    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("1.1.1.1", 443))]
    monkeypatch.setattr(fetcher.socket, "getaddrinfo", Mock(return_value=addresses))
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)

    assert fetcher.safe_get(start if redirect else target).content == b"fixture"

    quoted = "https://media.example/a%20b?name=first%20last"
    assert prepared_urls == ([start, quoted] if redirect else [quoted])


def test_dns_error_is_retryable_and_does_not_send_request(fetcher, monkeypatch):
    resolve = Mock(side_effect=socket.gaierror(socket.EAI_AGAIN, "DNS_FIXTURE_DETAILS"))
    send = Mock()
    monkeypatch.setattr(fetcher.socket, "getaddrinfo", resolve)
    monkeypatch.setattr(requests.Session, "request", send)

    with pytest.raises(requests.exceptions.ConnectionError, match="^DNS resolution failed$") as error:
        fetcher.safe_get("https://media.example/")

    assert error.value.__suppress_context__
    resolve.assert_called_once()
    send.assert_not_called()
