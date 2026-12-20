"""Isolated libVLC worker. Signed media libraries; private URLs arrive by pipe."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import sys
import threading
import time


def emit(value):
    print(json.dumps(value, ensure_ascii=True), flush=True)


def load_vlc(directory: Path):
    directory = directory.resolve(strict=True)
    os.environ["PYTHON_VLC_LIB_PATH"] = str(directory / "libvlc.dll")
    os.environ["PYTHON_VLC_MODULE_PATH"] = str(directory)
    os.environ["VLC_PLUGIN_PATH"] = str(directory / "plugins")
    # Explicit dependency loading also preserves the system's App Control result.
    ctypes.CDLL(str(directory / "libvlc.dll"))
    import vlc
    return vlc


def track_info(vlc, media):
    """Copy tracks while their native allocation is alive, then release it."""
    # libVLC 3 declares these three pointers as a C union. python-vlc's
    # generated MediaTrack lays them out consecutively; use the native ABI.
    class Specific(ctypes.Union):
        _fields_ = [("audio", ctypes.POINTER(vlc.AudioTrack)),
                    ("video", ctypes.POINTER(vlc.VideoTrack)), ("subtitle", ctypes.c_void_p)]
    class Track(ctypes.Structure):
        _fields_ = [("codec", ctypes.c_uint32), ("original_fourcc", ctypes.c_uint32),
                    ("id", ctypes.c_int), ("type", ctypes.c_int), ("profile", ctypes.c_int),
                    ("level", ctypes.c_int), ("specific", Specific), ("bitrate", ctypes.c_uint),
                    ("language", ctypes.c_char_p), ("description", ctypes.c_char_p)]
    allocation = ctypes.POINTER(vlc.MediaTrack)()
    count = vlc.libvlc_media_tracks_get(media, ctypes.byref(allocation))
    pointer = ctypes.cast(allocation, ctypes.POINTER(ctypes.POINTER(vlc.MediaTrack)))
    info = {}
    try:
        for index in range(count):
            track = ctypes.cast(pointer[index], ctypes.POINTER(Track)).contents
            codec = int(track.codec).to_bytes(4, "little").decode("ascii", "replace").strip("\x00 ")
            if track.type == vlc.TrackType.video.value and track.specific.video:
                video = track.specific.video.contents
                info.update(width=video.width, height=video.height, video_codec=codec,
                            fps=video.frame_rate_num / max(1, video.frame_rate_den))
            if track.type == vlc.TrackType.audio.value and track.specific.audio:
                audio = track.specific.audio.contents
                info.update(audio_codec="aac" if codec == "mp4a" else codec,
                            audio_sample_rate=audio.rate, audio_channels=audio.channels)
    finally:
        if count:
            vlc.libvlc_media_tracks_release(pointer, count)
    return info


def _quoted_path(path):
    return "'" + Path(path).resolve().as_posix().replace("'", "\\'") + "'"


def run(request, directory):
    vlc = load_vlc(directory)
    mode = request["mode"]
    instance = vlc.Instance("--intf=dummy", "--ignore-config", "--quiet", "--no-video-title-show",
                            "--no-plugins-scan",  # Official, precomputed portable plugin registry.
                            "--no-snapshot-preview", "--no-media-library", "--no-metadata-network-access")
    if instance is None:
        emit({"error": "component_unavailable"})
        return 2
    media = player = None
    try:
        if mode in {"probe", "remux", "verify", "convert"}:
            media = instance.media_new_path(str(Path(request["input"]).resolve()))
        else:
            media = instance.media_new_location(request["input"])
        if mode == "probe":
            media.parse_with_options(vlc.MediaParseFlag.local, 15000)
            deadline = time.monotonic() + 17
            while time.monotonic() < deadline:
                state = media.get_parsed_status()
                if state == vlc.MediaParsedStatus.done:
                    info = track_info(vlc, media)
                    info["duration"] = max(0, media.get_duration()) / 1000
                    emit({"result": info})
                    return 0 if info.get("width") and info.get("audio_channels") else 3
                if state in {vlc.MediaParsedStatus.failed, vlc.MediaParsedStatus.timeout}:
                    break
                time.sleep(.05)
            emit({"error": "unreadable_media"})
            return 3
        if mode in {"record", "remux", "convert"}:
            mux = "ts" if mode == "record" else "mp4"
            transcode = "transcode{vcodec=h264,venc=x264{preset=veryfast,profile=high},acodec=mp4a,ab=128,channels=2,samplerate=48000}:" if mode == "convert" else ""
            media.add_option(f":sout=#{transcode}std{{access=file,mux={mux},dst={_quoted_path(request['output'])}}}")
            media.add_option(":sout-all")
            media.add_option(":sout-mux-caching=0")
            media.add_option(":no-sout-keep")
            if mode in {"remux", "convert"}:
                media.add_option(":clock-synchro=0")
            for key, value in request.get("headers", {}).items():
                if any(c in str(value) for c in "\r\n\x00"):
                    raise ValueError("invalid header")
                option = {"user-agent": "http-user-agent", "referer": "http-referrer"}.get(key.lower())
                if option:
                    media.add_option(f":{option}={value}")
            media.add_option(":network-caching=1000")
            media.add_option(":http-reconnect")
        if mode == "inspect":
            media.add_option(":sout=#dummy")
            media.add_option(":network-caching=500")
            for key, value in request.get("headers", {}).items():
                option = {"user-agent": "http-user-agent", "referer": "http-referrer"}.get(key.lower())
                if option and not any(c in str(value) for c in "\r\n\x00"):
                    media.add_option(f":{option}={value}")
        player = instance.media_player_new()
        player.set_media(media)
        verification = None
        if mode == "verify":
            verification = attach_verification(vlc, player, media)
            if request.get("start_seconds", 0) > 0:
                media.add_option(f":start-time={float(request['start_seconds']):.3f}")
            media.add_option(":clock-synchro=0")
            media.add_option(":no-drop-late-frames")
            media.add_option(":no-skip-frames")
        stop = threading.Event()
        def read_commands():
            for line in sys.stdin:
                if line.strip() == "q":
                    stop.set()
                    break
        if mode == "record":
            threading.Thread(target=read_commands, daemon=True).start()
        if player.play() == -1:
            emit({"error": "connection_failed"})
            return 4
        emit({"ready": True, "version": vlc.libvlc_get_version().decode()})
        started = time.monotonic()
        last = -1
        info = {}
        while not stop.wait(.2):
            state = player.get_state()
            milliseconds = max(0, player.get_time())
            if milliseconds != last:
                info = track_info(vlc, media)
                emit({"milliseconds": milliseconds, "media": info})
                last = milliseconds
            if mode == "inspect" and info.get("width") and info.get("height") and info.get("audio_channels") and info.get("audio_sample_rate"):
                emit({"result": info})
                return 0
            if state == vlc.State.Error:
                emit({"error": "connection_failed"})
                return 4
            if state == vlc.State.Ended:
                if mode == "inspect":
                    emit({"error": "missing_av"})
                    return 3
                break
            timeout = request.get("timeout", 300 if mode == "remux" else 90)
            if mode != "record" and time.monotonic() - started > timeout:
                emit({"error": "timeout"})
                return 5
        if verification is not None:
            emit({"result": verification["result"]()})
        else:
            emit({"result": info, "ended": not stop.is_set()})
        return 0
    finally:
        if player:
            player.stop()
            player.release()
        if media:
            media.release()
        instance.release()


def attach_verification(vlc, player, media):
    """Fast complete decode through VLC's supported raw-memory stream output."""
    import audioop
    import math
    stats = {"frames": 0, "samples": 0, "squares": 0, "peak": 0, "audio_seconds": 0,
             "video_pts": []}
    buffers = {"video": None, "audio": None}
    pre_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_size_t)
    video_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_size_t, ctypes.c_int64)
    audio_type = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
                                 ctypes.c_uint, ctypes.c_uint, ctypes.c_size_t, ctypes.c_int64)
    def allocate(kind, planes, size):
        if buffers[kind] is None or ctypes.sizeof(buffers[kind]) < size:
            buffers[kind] = ctypes.create_string_buffer(size)
        planes[0] = ctypes.cast(buffers[kind], ctypes.c_void_p)
    @pre_type
    def video_pre(_opaque, planes, size):
        allocate("video", planes, size)
    @pre_type
    def audio_pre(_opaque, planes, size):
        allocate("audio", planes, size)
    @video_type
    def video_post(_opaque, _data, _width, _height, _pitch, _size, pts):
        stats["frames"] += 1
        stats["video_pts"].append(pts)
    @audio_type
    def audio_post(_opaque, data, channels, rate, samples, bits, size, _pts):
        if bits == 16 and channels and rate and size:
            pcm = ctypes.string_at(data, size)
            count = size // 2
            stats["samples"] += count
            stats["squares"] += audioop.rms(pcm, 2) ** 2 * count
            stats["peak"] = max(stats["peak"], audioop.max(pcm, 2))
            stats["audio_seconds"] += samples / rate
    def address(callback):
        return ctypes.cast(callback, ctypes.c_void_p).value
    options = ",".join(f"{name}-callback={address(callback)}" for name, callback in (
        ("video-prerender", video_pre), ("video-postrender", video_post),
        ("audio-prerender", audio_pre), ("audio-postrender", audio_post)))
    media.add_option(":sout=#transcode{vcodec=RV24,width=160,height=90,acodec=s16l}:smem{no-time-sync," + options + "}")
    media.add_option(":sout-all")
    def result():
        count = stats["samples"]
        rms = math.sqrt(stats["squares"] / max(1, count)) / 32768
        peak = stats["peak"] / 32768
        pts = stats["video_pts"]
        gaps = [(after - before) / 1_000_000 for before, after in zip(pts, pts[1:])]
        return {"decoded_video_frames": stats["frames"], "decoded_audio_samples": count,
                "rms_db": round(20 * math.log10(max(1e-12, rms)), 3),
                "peak_db": round(20 * math.log10(max(1e-12, peak)), 3),
                "decoded_audio_seconds": round(stats["audio_seconds"], 3),
                "max_video_gap_seconds": round(max(gaps, default=0), 6),
                "video_gaps_over_half_second": sum(gap > .5 for gap in gaps),
                "nonincreasing_video_timestamps": sum(gap <= 0 for gap in gaps)}
    return {"callbacks": (video_pre, video_post, audio_pre, audio_post), "buffers": buffers, "result": result}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--vlc-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        request = json.loads(sys.stdin.readline(1024 * 1024))
        return run(request, args.vlc_dir)
    except OSError as exc:
        emit({"error": "component_blocked" if getattr(exc, "winerror", None) in {4551, 577}
              else "component_unavailable"})
        return 7
    except SystemExit:
        emit({"error": "component_unavailable"})
        return 7
    except Exception:
        # Native/network exceptions can contain signed stream URLs.
        emit({"error": "worker_failed"})
        return 6


if __name__ == "__main__":
    raise SystemExit(main())
