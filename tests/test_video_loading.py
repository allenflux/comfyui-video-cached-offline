import hashlib
import json
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path

import numpy as np
import pytest


def run(*args):
    return subprocess.run(args, check=True, capture_output=True)


def probe(path):
    return json.loads(run('ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)).stdout)


@pytest.fixture(scope='module')
def media(tmp_path_factory):
    root = tmp_path_factory.mktemp('media')
    for name, codec, audio, seconds, rate, suffix in (
        ('voiced', 'libx264', True, 2, 32, 'mp4'),
        ('silent', 'libx264', False, 2, 32, 'mp4'),
        ('long', 'libx264', True, 6.4, 25, 'mp4'),
        ('transcode', 'ffv1', True, 2, 32, 'mkv'),
    ):
        args = ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc2=size=160x96:rate={rate}:duration={seconds}']
        if audio:
            args += ['-f', 'lavfi', '-i', f"aevalsrc=sin(2*PI*if(lt(t\\,1)\\,440\\,880)*t):s=48000:d={seconds}"]
        args += ['-c:v', codec]
        if audio:
            args += ['-c:a', 'pcm_s16le' if suffix == 'mkv' else 'aac']
        args += [str(root / (name + '.' + suffix))]
        run(*args)
    class Handler(SimpleHTTPRequestHandler):
        gets = 0
        def do_GET(self):
            Handler.gets += 1
            super().do_GET()
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Handler, directory=str(root)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield root, f'http://127.0.0.1:{server.server_port}', Handler
    server.shutdown()
    thread.join()


@pytest.fixture
def node_module(node_module, monkeypatch):
    # Allow the local HTTP fixture only in these video-processing tests.
    fetcher = import_module(f"{node_module.__package__}.safe_fetch")
    is_public = fetcher._is_public_ip
    monkeypatch.setattr(fetcher, '_is_public_ip', lambda ip: str(ip) == '127.0.0.1' or is_public(ip))
    return node_module


def load(node_module, media, filename, **options):
    return node_module.LoadVideoFromURLCached().load_video(media[1] + '/' + filename, **options)


def test_appends_outputs_without_moving_existing_slots(node_module):
    cls = node_module.LoadVideoFromURLCached
    assert cls.RETURN_TYPES == ('STRING', 'IMAGE', 'MASK', 'AUDIO', 'FLOAT', 'INT', 'VHS_VIDEOINFO')
    assert cls.RETURN_NAMES == ('video_path', 'frames', 'mask', 'audio', 'fps', 'frame_count', 'video_info')


@pytest.mark.parametrize('filename,has_audio', [('voiced.mp4', True), ('silent.mp4', False)])
def test_real_url_load_at_25_fps(node_module, media, filename, has_audio):
    result = load(node_module, media, filename, force_rate=25)
    path, frames, mask, audio, fps, count, info = result
    assert tuple(frames.shape) == (50, 96, 160, 3)
    assert tuple(mask.shape) == (50, 96, 160)
    assert str(frames.dtype) == 'torch.float32'
    assert 0 <= float(frames.min()) <= float(frames.max()) <= 1
    assert fps == 25 and count == 50
    assert info['source_fps'] == 32 and info['loaded_duration'] == 2
    assert (audio is not None) == has_audio
    if has_audio:
        assert type(audio) is dict
        assert audio['sample_rate'] == 48000
        assert tuple(audio['waveform'].shape) == (1, 1, 96000)
    assert Path(path).read_bytes() == (media[0] / filename).read_bytes()


def test_unlimited_really_loads_more_than_150(node_module, media):
    result = load(node_module, media, 'long.mp4', frame_limit=0, force_rate=25)
    assert result[5] == 160
    assert result[6]['loaded_duration'] == pytest.approx(6.4)
    assert result[3]['waveform'].shape[-1] == 307200


def test_skip_sampling_cap_and_audio_use_same_timeline(node_module, media):
    result = load(node_module, media, 'voiced.mp4', force_rate=25, skip_first_frames=25,
                  select_every_nth=2, frame_limit=5, custom_height=48)
    assert result[4] == 12.5 and result[5] == 5
    assert tuple(result[1].shape) == (5, 48, 80, 3)
    wave = result[3]['waveform'][0, 0].numpy()
    assert len(wave) == 19200
    spectrum = np.abs(np.fft.rfft(wave[1000:]))
    peak = np.fft.rfftfreq(len(wave[1000:]), 1 / 48000)[spectrum.argmax()]
    assert peak == pytest.approx(880, abs=4)


def test_transcode_keeps_original_and_reuses_video_only_copy(node_module, media):
    result = load(node_module, media, 'transcode.mkv', force_rate=25)
    original = Path(result[0])
    assert original.read_bytes() == (media[0] / 'transcode.mkv').read_bytes()
    streams = probe(original)['streams']
    assert any(s['codec_type'] == 'audio' for s in streams)
    assert next(s for s in streams if s['codec_type'] == 'video')['codec_name'] == 'ffv1'
    copies = list((original.parent / '.video_decode').glob('*.mp4'))
    assert len(copies) == 1
    copied_streams = probe(copies[0])['streams']
    assert len(copied_streams) == 1 and copied_streams[0]['codec_name'] == 'h264'
    stamp = copies[0].stat().st_mtime_ns
    again = load(node_module, media, 'transcode.mkv', force_rate=20)
    assert again[3] is not None and again[5] == 40
    assert copies[0].stat().st_mtime_ns == stamp


def test_cache_hit_still_extracts_audio_and_changes_sampling(node_module, media):
    first = load(node_module, media, 'voiced.mp4', force_rate=25)
    gets = media[2].gets
    second = load(node_module, media, 'voiced.mp4', force_rate=20)
    assert first[0] == second[0]
    assert media[2].gets == gets
    assert second[5] == 40 and second[3] is not None


def test_h3_preset_trims_frames_and_audio_together(node_module, media):
    result = load(node_module, media, 'voiced.mp4', format='H3')
    assert result[5] == 56
    assert result[3]['waveform'].shape[-1] == 84000
    assert result[6]['loaded_duration'] == 1.75


def test_bad_selection_preserves_cached_source(node_module, media):
    first = load(node_module, media, 'voiced.mp4')
    digest = hashlib.sha256(Path(first[0]).read_bytes()).hexdigest()
    with pytest.raises(ValueError, match='No frames'):
        load(node_module, media, 'voiced.mp4', skip_first_frames=999)
    assert hashlib.sha256(Path(first[0]).read_bytes()).hexdigest() == digest


def test_two_dimensions_center_crop(node_module, media):
    result = load(node_module, media, 'silent.mp4', custom_width=80, custom_height=80)
    assert tuple(result[1].shape) == (64, 80, 80, 3)


def test_original_fps_and_legacy_cap(node_module, media):
    result = load(node_module, media, 'voiced.mp4', frame_limit=16)
    assert result[4] == 32 and result[5] == 16
    assert result[6]['loaded_duration'] == .5
    assert result[3]['waveform'].shape[-1] == 24000


def test_short_and_delayed_stereo_audio_keep_video_timeline(node_module, media):
    source = media[0] / 'delayed.mp4'
    run('ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
        'testsrc2=size=160x96:rate=25:duration=2', '-itsoffset', '0.5',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=44100:duration=0.5',
        '-c:v', 'libx264', '-c:a', 'aac', '-ac', '2', str(source))
    result = load(node_module, media, source.name)
    assert result[5] == 50
    audio = result[3]
    assert audio['sample_rate'] == 44100 and tuple(audio['waveform'].shape) == (1, 2, 88200)
    wave = audio['waveform'][0, 0]
    assert float(wave[:17640].abs().max()) < .001
    assert float(wave[26460:35280].abs().max()) > .02
    assert float(wave[52920:].abs().max()) < .001


def test_fractional_rate_and_force_rate_int_connection(node_module, media):
    input_type = node_module.LoadVideoFromURLCached.INPUT_TYPES()['optional']['force_rate'][0]
    assert not 'INT' != input_type and not 'FLOAT' != input_type
    result = load(node_module, media, 'voiced.mp4', force_rate=29.97)
    assert result[4] == 29.97 and result[5] == 60
    assert result[3]['waveform'].shape[-1] == round(60 / 29.97 * 48000)
