import socket
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest


PUBLIC_URL = "https://media.example/fixture.m3u8"
PUBLIC_ANSWERS = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("1.1.1.1", 443))]


@pytest.mark.parametrize("stage", ["probe", "download"])
def test_video_rejects_unsafe_ytdlp_destination(node_module, monkeypatch, tmp_path, stage):
    node = node_module.LoadVideoFromURLCached()
    run = Mock()
    monkeypatch.setattr(node_module.subprocess, "run", run)

    with pytest.raises(node_module.UnsafeURLError):
        if stage == "probe":
            node._estimate_size_bytes("http://127.0.0.1/fixture.m3u8")
        else:
            monkeypatch.setattr(node, "_estimate_size_bytes", Mock(return_value=1))
            node._download_with_yt_dlp("http://127.0.0.1/fixture.m3u8", tmp_path / "out.mp4", "mp4")
    run.assert_not_called()


def test_video_checks_destination_before_both_ytdlp_calls(node_module, monkeypatch, tmp_path):
    node = node_module.LoadVideoFromURLCached()
    dns = Mock(return_value=PUBLIC_ANSWERS)
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        assert dns.call_count == len(commands)
        if "-J" in command:
            return subprocess.CompletedProcess(command, 0, stdout='{"filesize": 7}', stderr="")
        temporary = Path(command[command.index("-o") + 1].replace("%(ext)s", "mp4"))
        temporary.write_bytes(b"fixture")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(node_module.subprocess, "run", run)
    target = tmp_path / "out.mp4"
    assert node._download_with_yt_dlp(PUBLIC_URL, target, "mp4")
    assert target.read_bytes() == b"fixture"
    assert len(commands) == 2
    for command in commands:
        assert command[0] == "yt-dlp"
        assert "--ignore-config" in command and "--no-playlist" in command
        assert "--enable-file-urls" not in command
        assert command[-2:] == ["--", PUBLIC_URL]


@pytest.mark.parametrize(("status", "stderr", "expected"), [
    (1, "STDERR_FIXTURE", "failed to download video"),
    (0, "STDERR_FIXTURE", "produced no video file"),
    (1, "max filesize STDERR_FIXTURE", "max filesize limit"),
    (0, "file_size_limit_exceeded STDERR_FIXTURE", "max filesize limit"),
])
def test_video_ytdlp_errors_do_not_echo_output(node_module, monkeypatch, tmp_path, capsys, status, stderr, expected):
    node = node_module.LoadVideoFromURLCached()
    monkeypatch.setattr(node, "_estimate_size_bytes", Mock(return_value=7))
    monkeypatch.setattr(socket, "getaddrinfo", Mock(return_value=PUBLIC_ANSWERS))

    output = tmp_path / "downloads"
    output.mkdir()

    def run(command, **kwargs):
        template = command[command.index("-o") + 1]
        Path(template + ".part").write_bytes(b"")
        if status:
            raise subprocess.CalledProcessError(status, command, output="STDOUT_FIXTURE", stderr=stderr)
        return subprocess.CompletedProcess(command, status, stdout="STDOUT_FIXTURE", stderr=stderr)

    monkeypatch.setattr(node_module.subprocess, "run", run)

    with pytest.raises(RuntimeError, match=expected) as error:
        node._download_with_yt_dlp(PUBLIC_URL, output / "out.mp4", "mp4")

    assert "FIXTURE" not in str(error.value)
    assert "FIXTURE" not in capsys.readouterr().out
    assert not list(output.iterdir())
