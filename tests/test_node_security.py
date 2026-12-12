import io
import math
import socket
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
from PIL import Image


@pytest.fixture(params=[
    ("LoadImageFromURLCached", "load_image"),
    ("LoadVideoFromURLCached", "load_video"),
])
def loader(node_module, monkeypatch, request):
    name, entry = request.param
    head = Mock(headers={}, raise_for_status=Mock())
    monkeypatch.setattr(node_module, "safe_head", Mock(return_value=nullcontext(head)))
    return getattr(getattr(node_module, name)(), entry)


def test_unsafe_get_is_not_retried(loader, node_module, monkeypatch):
    request = Mock(side_effect=node_module.UnsafeURLError())
    monkeypatch.setattr(node_module, "safe_get", request)

    with pytest.raises(node_module.UnsafeURLError, match="URL 不允许"):
        loader("  https://media.example/asset  ")
    request.assert_called_once()
    assert request.call_args.args[0] == "https://media.example/asset"


def test_unsafe_url_cannot_reuse_existing_cache(loader, node_module, monkeypatch):
    check_cache = Mock()
    monkeypatch.setattr(loader.__self__, "_check_cache", check_cache)

    with pytest.raises(node_module.UnsafeURLError):
        loader("http://127.0.0.1/media")
    check_cache.assert_not_called()


def test_video_upstream_text_is_not_read_or_echoed(node_module, monkeypatch):
    loader = node_module.LoadVideoFromURLCached().load_video
    monkeypatch.setattr(node_module, "safe_head", Mock(return_value=nullcontext(Mock(headers={}))))
    body = Mock(side_effect=AssertionError("must not read upstream content"))
    response = Mock(
        status_code=200, headers={"Content-Type": "text/plain"}, iter_content=body,
        text="UPSTREAM_FIXTURE", content=b"UPSTREAM_FIXTURE",
    )
    monkeypatch.setattr(node_module, "safe_get", Mock(return_value=nullcontext(response)))

    with pytest.raises(RuntimeError, match="URL did not return") as error:
        loader("https://media.example/asset")
    assert "UPSTREAM_FIXTURE" not in str(error.value)
    body.assert_not_called()


def test_video_unsafe_head_does_not_fall_back_to_get(node_module, monkeypatch):
    head = Mock(side_effect=node_module.UnsafeURLError())
    get = Mock()
    monkeypatch.setattr(node_module, "safe_head", head)
    monkeypatch.setattr(node_module, "safe_get", get)

    with pytest.raises(node_module.UnsafeURLError):
        node_module.LoadVideoFromURLCached().load_video("https://media.example/video.mp4")
    head.assert_called_once()
    get.assert_not_called()


def test_video_hls_detection_by_get_content_type(node_module, monkeypatch):
    node = node_module.LoadVideoFromURLCached()
    monkeypatch.setattr(node_module, "safe_head", Mock(return_value=nullcontext(Mock(headers={}))))
    response = Mock(headers={"Content-Type": "application/vnd.apple.mpegurl"})
    monkeypatch.setattr(node_module, "safe_get", Mock(return_value=nullcontext(response)))
    download = Mock(side_effect=node_module.UnsafeURLError())
    monkeypatch.setattr(node, "_download_with_yt_dlp", download)

    with pytest.raises(node_module.UnsafeURLError):
        node.load_video("https://media.example/video")
    download.assert_called_once()
    response.iter_content.assert_not_called()


def test_image_cache_hit_does_not_require_network(node_module, monkeypatch):
    url = "https://media.example/image.png"
    node = node_module.LoadImageFromURLCached()
    target = Path(node._determine_final_path(url, "img")[0])
    Image.new("RGB", (3, 2)).save(target)
    request = Mock()
    monkeypatch.setattr(node_module, "safe_get", request)

    assert node.load_image(f"  {url}  ")[0] == str(target)
    request.assert_not_called()


@pytest.mark.parametrize("url", ["", None, "  "])
def test_is_changed_allows_empty_url(loader, url):
    assert math.isnan(loader.__self__.IS_CHANGED(url))
    with pytest.raises(ValueError, match="URL input cannot be empty"):
        loader(url)


def test_is_changed_keeps_existing_url_cache_behavior(loader):
    assert loader.__self__.IS_CHANGED("file:///fixture").startswith("nocache-")


def test_image_accepts_valid_image_with_mismatched_content_type(node_module, monkeypatch):
    fixture = io.BytesIO()
    Image.new("RGB", (3, 2)).save(fixture, "PNG")
    response = Mock(headers={"Content-Type": "text/plain"}, status_code=200)
    response.iter_content.return_value = iter([fixture.getvalue()])
    monkeypatch.setattr(node_module, "safe_get", Mock(return_value=nullcontext(response)))

    _, image, _ = node_module.LoadImageFromURLCached().load_image("https://media.example/image.png")
    assert tuple(image.shape) == (1, 2, 3, 3)


def test_transient_dns_error_reaches_node_retry(loader, node_module, monkeypatch):
    if loader.__name__ == "load_image":
        fixture = io.BytesIO()
        Image.new("RGB", (3, 2)).save(fixture, "PNG")
        contents, extension, content_type = fixture.getvalue(), "png", "image/png"
    else:
        monkeypatch.setattr(node_module, "probe_video", Mock())
        monkeypatch.setattr(node_module, "load_media", Mock(return_value=()))
        contents, extension, content_type = b"fixture", "mp4", "video/mp4"
    url = f"https://media.example/sample.{extension}"
    dns = Mock(side_effect=[
        socket.gaierror(socket.EAI_AGAIN, "temporary DNS error"),
        [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("1.1.1.1", 443))],
    ])
    response = requests.Response()
    response.url, response.status_code = url, 200
    response.headers["Content-Type"] = content_type
    response.raw = io.BytesIO(contents)
    send = Mock(return_value=response)
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(requests.Session, "request", send)
    monkeypatch.setattr(node_module.time, "sleep", Mock())

    assert Path(loader(url)[0]).read_bytes() == contents
    assert dns.call_count == 2
    send.assert_called_once()
