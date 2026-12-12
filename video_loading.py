"""Video frames and source audio on one timeline, independent of VHS."""

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from fractions import Fraction

import numpy as np
import torch


# Spatial alignment, frame count divisor, frame count remainder.
FORMATS = {
    "None": (1, 1, 0),
    "AnimateDiff": (8, 1, 0),
    "Mochi": (8, 6, 1),
    "LTXV": (32, 8, 1),
    "Hunyuan": (16, 4, 1),
    "Cosmos": (16, 8, 1),
    "Wan": (16, 4, 1),
    "H3": (32, 17, 5),
}
SAFE_CODECS = {"h264", "h265", "hevc", "vp8", "vp9", "mpeg4", "mjpeg", "gif", "png", "mjpeg2000"}


class FloatOrInt(str):
    """A FLOAT widget accepting both common numeric output types."""
    def __ne__(self, other):
        return other not in ("FLOAT", "INT")


class MediaDecodeError(ValueError):
    """A media/selection error must not delete an otherwise valid download."""


def _binary(name):
    binary = shutil.which(name)
    if not binary:
        raise MediaDecodeError(f"{name} is required by Load Video From URL (Cached). Install FFmpeg and ffprobe.")
    return binary


def _run(args, timeout=300):
    try:
        result = subprocess.run(args, capture_output=True, timeout=timeout, check=True)
    except subprocess.CalledProcessError as exc:
        raise MediaDecodeError(exc.stderr.decode(errors="replace")[-8000:]) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaDecodeError(f"Media command failed: {exc}") from exc
    return result.stdout


def probe_video(path):
    data = json.loads(_run([
        _binary("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)
    ], timeout=30))
    if not any(s["codec_type"] == "video" for s in data.get("streams", [])):
        raise MediaDecodeError(f"No video stream in {path}")
    return data


def validate_options(frame_limit, force_rate, custom_width, custom_height, skip_first_frames, select_every_nth, format):
    if not math.isfinite(force_rate) or force_rate < 0:
        raise ValueError("force_rate must be finite and >= 0")
    for name, value, minimum in (
        ("frame_limit", frame_limit, 0), ("custom_width", custom_width, 0),
        ("custom_height", custom_height, 0), ("skip_first_frames", skip_first_frames, 0),
        ("select_every_nth", select_every_nth, 1),
    ):
        if not isinstance(value, int) or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    if format not in FORMATS:
        raise ValueError(f"Unknown video format preset: {format}")


def _decoder_path(source, codec, source_fps):
    if codec in SAFE_CODECS:
        return source
    # Keep the original container, timestamps and audio intact. Cache only a video
    # decoder copy, keyed by contents so a replacement source cannot reuse old frames.
    hasher = hashlib.sha256()
    with open(source, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    directory = Path(source).parent / ".video_decode"
    directory.mkdir(exist_ok=True)
    destination = directory / f"{digest}-h264.mp4"
    if destination.is_file() and destination.stat().st_size:
        return str(destination)
    fd, temporary = tempfile.mkstemp(suffix=".mp4", dir=directory)
    os.close(fd)
    try:
        _run([
            _binary("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-y", "-i", source,
            "-map", "0:v:0", "-vf", "setpts=PTS-STARTPTS,pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-r", str(source_fps), "-fps_mode", "cfr",
            "-c:v", "libx264", "-crf", "23", "-preset", "fast", "-pix_fmt", "yuv420p",
            "-an", temporary,
        ])
        probe_video(temporary)
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)
    return str(destination)


def _source_fps(video):
    for key in ("avg_frame_rate", "r_frame_rate"):
        try:
            rate = float(Fraction(video.get(key, "0/1")))
            if math.isfinite(rate) and rate > 0:
                return rate
        except (ValueError, ZeroDivisionError):
            pass
    raise MediaDecodeError("Video has no usable frame rate")


def _number(value, default=0):
    try:
        value = float(value)
        return value if math.isfinite(value) else default
    except (ValueError, TypeError):
        return default


def _size(video, custom_width, custom_height, alignment):
    width, height = int(video["width"]), int(video["height"])
    rotation = _number(video.get("tags", {}).get("rotate"))
    for side in video.get("side_data_list", []):
        if "rotation" in side:
            rotation = _number(side["rotation"])
    if round(rotation) % 180:
        width, height = height, width
    out_width = custom_width or (width * custom_height / height if custom_height else width)
    out_height = custom_height or (height * custom_width / width if custom_width else height)
    out_width = max(alignment, int(out_width / alignment + .5) * alignment)
    out_height = max(alignment, int(out_height / alignment + .5) * alignment)
    return width, height, out_width, out_height


def _read_frames(path, filters, width, height, frame_limit):
    args = [_binary("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-i", path,
            "-map", "0:v:0", "-an", "-sn", "-vf", ",".join(filters), "-fps_mode", "passthrough"]
    if frame_limit:
        args += ["-frames:v", str(frame_limit)]
    args += ["-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    frame_bytes = width * height * 3
    # Stream raw frames; avoid both a full stdout bytes object and per-frame float tensors.
    with tempfile.TemporaryFile() as errors:
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=errors)
        try:
            def frames():
                while True:
                    data = process.stdout.read(frame_bytes)
                    if not data:
                        return
                    if len(data) != frame_bytes:
                        raise MediaDecodeError("Incomplete frame from FFmpeg")
                    yield np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
            pixels = np.fromiter(frames(), dtype=np.dtype((np.uint8, (height, width, 3))))
            returncode = process.wait()
            errors.seek(0)
            error = errors.read().decode(errors="replace")
            if returncode:
                raise MediaDecodeError(f"Video decoding failed: {error[-8000:]}")
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
            process.wait()
    if len(pixels) == 0:
        raise MediaDecodeError("No frames selected; check skip_first_frames and the video duration")
    return pixels


def _read_audio(source, audio_stream, start, duration):
    if audio_stream is None:
        return None
    sample_rate = int(audio_stream["sample_rate"])
    channels = int(audio_stream["channels"])
    # Preserve the source timeline, including late audio starts. Pad short tracks to
    # the selected video duration so downstream -shortest muxing cannot cut frames.
    filters = (
        f"atrim=start={start:.12f}:end={start + duration:.12f},"
        f"asetpts=PTS-({start:.12f})/TB,aresample=async=1:first_pts=0,"
        f"apad,atrim=duration={duration:.12f}"
    )
    raw = _run([
        _binary("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-copyts", "-i", source,
        "-map", "0:a:0", "-vn", "-af", filters, "-ar", str(sample_rate), "-ac", str(channels),
        "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1",
    ])
    samples = np.frombuffer(raw, dtype="<f4").reshape(-1, channels)
    count = round(duration * sample_rate)
    # Also handles a selected interval entirely outside an existing audio stream.
    waveform = torch.zeros((1, channels, count), dtype=torch.float32)
    copy_count = min(count, len(samples))
    if copy_count:
        waveform[0, :, :copy_count] = torch.from_numpy(samples[:copy_count].T.copy())
    return {"waveform": waveform, "sample_rate": sample_rate}


def load_media(source, frame_limit=0, force_rate=0, custom_width=0, custom_height=0,
               skip_first_frames=0, select_every_nth=1, format="None"):
    validate_options(frame_limit, force_rate, custom_width, custom_height, skip_first_frames, select_every_nth, format)
    metadata = probe_video(source)
    video = next(s for s in metadata["streams"] if s["codec_type"] == "video")
    audio = next((s for s in metadata["streams"] if s["codec_type"] == "audio"), None)
    source_fps = _source_fps(video)
    base_fps = force_rate or source_fps
    fps = base_fps / select_every_nth
    alignment, divisor, remainder = FORMATS[format]
    source_width, source_height, width, height = _size(video, custom_width, custom_height, alignment)
    decoder = _decoder_path(source, video.get("codec_name"), source_fps)
    filters = ["setpts=PTS-STARTPTS", f"fps={base_fps:.12f}", f"trim=start_frame={skip_first_frames}",
               f"select=not(mod(n\\,{select_every_nth}))", f"setpts=N/({fps:.12f}*TB)",
               f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos",
               f"crop={width}:{height}", "setsar=1"]
    pixels = _read_frames(decoder, filters, width, height, frame_limit)
    count = len(pixels) - (len(pixels) - remainder) % divisor
    if count <= 0:
        raise MediaDecodeError(f"No frames satisfy format {format}; select more frames or use format None")
    frames = torch.from_numpy(pixels[:count].copy() if count != len(pixels) else pixels).to(torch.float32).div_(255)
    del pixels
    mask = torch.ones((1, height, width), dtype=torch.float32).expand(count, -1, -1)
    duration = count / fps
    start = _number(video.get("start_time")) + skip_first_frames / base_fps
    audio = _read_audio(source, audio, start, duration)
    source_duration = _number(video.get("duration"), _number(metadata.get("format", {}).get("duration")))
    source_count = int(_number(video.get("nb_frames"), round(source_duration * source_fps)))
    info = {
        "source_fps": source_fps, "source_frame_count": source_count, "source_duration": source_duration,
        "source_width": source_width, "source_height": source_height,
        "loaded_fps": fps, "loaded_frame_count": count, "loaded_duration": duration,
        "loaded_width": width, "loaded_height": height,
    }
    return frames, mask, audio, float(fps), count, info
