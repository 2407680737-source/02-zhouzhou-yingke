"""Apple-silicon media backend and one-file broadcast publication.

Native tools run only on macOS. Local tests replace the process boundary;
they never attempt to execute the Mac binaries on another operating system.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import shutil
import sys
import threading

from recorder_app.media import (APP_MARKER, MediaError, MediaRecorder, _SessionLock,
                                _finalize_parts, _managed_run)
from .library import BroadcastLibrary

_MERGES = threading.Semaphore(2)


def _require_macos():
    if sys.platform != "darwin":
        raise MediaError("Mac 录制组件需要在 Apple 芯片 Mac 上运行。")


def _run(command, timeout):
    _require_macos()
    return _managed_run([str(value) for value in command], timeout)


def probe_file(ffprobe: Path, path: Path):
    result = _run([ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe",
                   "-show_streams", "-show_format", "-show_data_hash", "sha256", "-of", "json", path], 25)
    if result.returncode:
        raise MediaError("录像暂时无法读取，原始内容已保留。")
    try:
        data = json.loads(result.stdout)
        video = next(s for s in data["streams"] if s.get("codec_type") == "video")
        audio = next(s for s in data["streams"] if s.get("codec_type") == "audio")
        duration = float(data["format"]["duration"])
        width, height = int(video["width"]), int(video["height"])
        sample_rate, channels = int(audio["sample_rate"]), int(audio["channels"])
        if not math.isfinite(duration) or duration <= 0 or min(width, height, sample_rate, channels) <= 0:
            raise ValueError()
        video_fields = ("codec_name", "profile", "level", "pix_fmt", "width", "height",
                        "sample_aspect_ratio", "time_base", "r_frame_rate", "extradata_hash")
        audio_fields = ("codec_name", "profile", "sample_rate", "channels", "channel_layout",
                        "time_base", "extradata_hash")
        signature = json.dumps([{k: video.get(k) for k in video_fields},
                                {k: audio.get(k) for k in audio_fields}], sort_keys=True)
        return {"width": width, "height": height, "duration": duration,
                "video_codec": video["codec_name"], "audio_codec": audio["codec_name"],
                "audio_sample_rate": sample_rate, "audio_channels": channels,
                "codec_signature": signature,
                "codec_headers_measured": bool(video.get("extradata_hash") and audio.get("extradata_hash"))}
    except (ValueError, KeyError, TypeError, StopIteration):
        raise MediaError("录像缺少可确认的画面或声音，原始内容已保留。") from None


def verify_file(ffmpeg: Path, path: Path):
    # Frame hashes prove that both streams decoded actual media. A declared
    # audio/video track or a successful muxer exit alone is insufficient.
    result = _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror",
                   "-protocol_whitelist", "file,pipe", "-sseof", "-5", "-i", path,
                   "-map", "0:v:0", "-map", "0:a:0", "-vf", "scale=160:90",
                   "-c:v", "rawvideo", "-pix_fmt", "rgb24", "-c:a", "pcm_s16le",
                   "-f", "framemd5", "-"], 30)
    decoded = set()
    for line in result.stdout.decode("utf-8", errors="replace").splitlines():
        if line.startswith("#"):
            continue
        columns = line.split(",")
        try:
            if len(columns) == 6 and int(columns[4]) > 0:
                decoded.add(int(columns[0]))
        except ValueError:
            continue
    if result.returncode or not {0, 1}.issubset(decoded):
        raise MediaError("MP4 的画面或声音未通过播放检查，原始内容已保留。")


def _concat_list(paths, target):
    lines = ["ffconcat version 1.0"]
    for path in paths:
        value = str(path.resolve())
        if any(c in value for c in "\r\n\x00"):
            raise MediaError("保存路径含有不支持的换行字符，请更换保存文件夹。")
        lines.append("file '" + value.replace("\\", "\\\\").replace("'", "'\\''") + "'")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def _copy_concat(ffmpeg, paths, target, video_codec):
    playlist = target.with_suffix(".ffconcat")
    _concat_list(paths, playlist)
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
               "-fflags", "+genpts", "-f", "concat", "-safe", "0",
               "-protocol_whitelist", "file,pipe", "-i", playlist,
               "-map", "0:v:0", "-map", "0:a:0", "-c", "copy"]
    if video_codec == "hevc":
        command += ["-tag:v", "hvc1"]
    command += ["-avoid_negative_ts", "make_zero", "-f", "mp4", target]
    if _run(command, 300).returncode:
        raise MediaError("整场录像合并未完成，原始片段已保留。")


def _normalize(ffmpeg, ffprobe, source, target, info, width, height):
    bitrate = max(1_500_000, min(20_000_000, int(width * height * 30 * .12)))
    filters = (f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
               f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p")
    common = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
              "-protocol_whitelist", "file,pipe", "-i", source, "-map", "0:v:0", "-map", "0:a:0",
              "-vf", filters]
    timeout = max(300, math.ceil(info["duration"] * 3 + 60))
    for encoder in (["-c:v", "h264_videotoolbox", "-b:v", str(bitrate), "-allow_sw", "1"],
                    ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-threads", "2"]):
        command = common + encoder + ["-g", "60", "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                    "-af", "aresample=async=1:first_pts=0,apad", "-shortest", "-video_track_timescale", "90000",
                    "-avoid_negative_ts", "make_zero", "-f", "mp4", target]
        try:
            if _run(command, timeout).returncode:
                continue
            measured = probe_file(ffprobe, target)
            if measured["duration"] < info["duration"] - 1:
                continue
            verify_file(ffmpeg, target)
            return
        except MediaError:
            continue
    raise MediaError("重连片段的格式统一未完成，所有原始片段已保留。")


def merge_clips(ffmpeg, ffprobe, paths, target, measured):
    expected = sum(info["duration"] for info in measured)
    tolerance = max(1.5, len(paths) * .5)

    def validate():
        info = probe_file(ffprobe, target)
        if info["duration"] < expected - tolerance:
            raise MediaError("整场 MP4 时长未通过检查，原始片段已保留。")
        verify_file(ffmpeg, target)

    with _MERGES:
        needed = sum(path.stat().st_size for path in paths) + 16 * 1024 * 1024
        if shutil.disk_usage(target.parent).free < needed:
            raise MediaError("磁盘空间不足以保存整场 MP4，已有录制已保留。")
        compatible = all(info.get("codec_headers_measured") for info in measured) and len(
            {info["codec_signature"] for info in measured}) == 1
        if compatible:
            try:
                _copy_concat(ffmpeg, paths, target, measured[0]["video_codec"])
                validate()
                return
            except MediaError:
                pass
        # Different stream headers/resolutions cannot safely be packet-copied
        # into one QuickTime track. Normalize private copies, keeping originals.
        canvas = max(measured, key=lambda info: info["width"] * info["height"])
        width, height = max(2, canvas["width"] // 2 * 2), max(2, canvas["height"] // 2 * 2)
        bitrate = max(1_500_000, min(20_000_000, int(width * height * 30 * .12)))
        needed = int(expected * (bitrate + 128_000) / 8 * 2.6) + 32 * 1024 * 1024
        if shutil.disk_usage(target.parent).free < needed:
            raise MediaError("磁盘空间不足以整理格式变化的片段，原始录制已保留。")
        normalized = []
        for index, (source, info) in enumerate(zip(paths, measured)):
            converted = target.parent / f".normalized_{index:05d}.mp4"
            _normalize(ffmpeg, ffprobe, source, converted, info, width, height)
            normalized.append(converted)
        _copy_concat(ffmpeg, normalized, target, "h264")
        validate()
        for path in normalized:
            path.unlink(missing_ok=True)


class PublishingMediaRecorder(MediaRecorder):
    def __init__(self, ffmpeg, ffprobe, output, on_finalized):
        super().__init__(ffmpeg, ffprobe, output, segment_seconds=0,
                         output_verifier=lambda path: verify_file(Path(ffmpeg), path))
        self.on_finalized = on_finalized

    def start(self, source, anchor_name):
        _require_macos()
        return super().start(source, anchor_name)

    def finalize(self):
        _require_macos()
        outputs = super().finalize()
        verified, duration = [], 0.0
        for path in outputs:
            info = probe_file(self.ffprobe, path)
            verify_file(self.ffmpeg, path)
            verified.append(path)
            duration += info["duration"]
        if verified:
            self._recorded_us = int(duration * 1_000_000)
            self.on_finalized(verified)
        return []  # Only the final broadcast MP4 enters the public file list.


class FfmpegBroadcastLibrary(BroadcastLibrary):
    def __init__(self, ffmpeg, ffprobe, output, name):
        super().__init__(Path(ffmpeg).parent, output, name)
        self.ffmpeg, self.ffprobe = Path(ffmpeg), Path(ffprobe)

    def _make_recorder(self):
        return PublishingMediaRecorder(self.ffmpeg, self.ffprobe, self.group, self.add_parts)

    def _probe(self, path):
        return probe_file(self.ffprobe, path)

    def _verify(self, path, info):
        verify_file(self.ffmpeg, path)

    def _merge(self, paths, output, measured):
        merge_clips(self.ffmpeg, self.ffprobe, paths, output, measured)

    def _recover_session(self, folder, metadata):
        if metadata.get("app") != APP_MARKER or metadata.get("schema") != 1:
            raise MediaError("内部录制清单无法确认，已有文件已保留。")
        _require_macos()
        outputs, error = _finalize_parts(self.ffmpeg, self.ffprobe, folder, metadata,
                                         output_verifier=lambda path: verify_file(self.ffmpeg, path))
        if metadata.get("pending_parts"):
            raise MediaError(error or "仍有片段需要恢复，原始录制已保留。")
        for path in outputs:
            self._verify(path, self._probe(path))
        return outputs

    def finish(self):
        # Never mark a broadcast complete while a failed session still holds
        # unprocessed TS media. Retry safely, keeping the same broadcast group.
        if self.group:
            for folder in self.group.iterdir():
                manifest = folder / ".session.json"
                if not folder.is_dir() or folder.is_symlink() or not manifest.is_file():
                    continue
                metadata = json.loads(manifest.read_text(encoding="utf-8"))
                uncollected = any(path not in self.parts for path in folder.glob("part_*.mp4"))
                if metadata.get("state") in {"recording", "needs_recovery"} or uncollected:
                    lock = _SessionLock(folder)
                    try:
                        self.add_parts(self._recover_session(folder, metadata))
                    finally:
                        lock.close()
        return super().finish()
