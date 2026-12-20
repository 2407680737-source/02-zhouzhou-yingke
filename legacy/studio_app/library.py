"""Keep recovery state private and publish one verified MP4 per broadcast."""
from datetime import datetime, timezone
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import uuid
import hashlib

from recorder_app.media import APP_MARKER, MediaError, _SessionLock, _WindowsJob, _safe_name, _write_manifest
from .vlc_media import VlcRecorder, finalize_session, probe, run_worker
from .vlc_worker import _quoted_path

_MERGES = threading.Semaphore(2)


def private_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
        kernel.GetFileAttributesW.restype = ctypes.c_uint32
        kernel.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        attributes = kernel.GetFileAttributesW(str(path))
        if attributes != 0xffffffff:
            kernel.SetFileAttributesW(str(path), attributes | 2)


def merge_clips(directory, paths, output, transcode=False):
    playlist = output.with_suffix(".m3u8")
    playlist.write_text("#EXTM3U\n" + "\n".join(path.resolve().as_uri() for path in paths) + "\n", encoding="utf-8")
    conversion = "transcode{vcodec=h264,venc=x264{preset=veryfast,profile=high},acodec=mp4a,ab=128,channels=2,samplerate=48000}:" if transcode else ""
    command = [str(directory / "vlc.exe"), "--intf=dummy", "--ignore-config", "--quiet", "--no-plugins-scan",
               "--no-one-instance", "--play-and-exit", "--no-metadata-network-access", "--sout-keep",
               f"--sout=#{conversion}gather:std{{access=file,mux=mp4,dst={_quoted_path(output)}}}", str(playlist)]
    job = _WindowsJob()
    process = None
    try:
        with _MERGES:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            job.attach(process)
            if process.wait(timeout=300):
                raise MediaError("整场录像合并未完成，已有内容已保留。")
    except subprocess.TimeoutExpired:
        raise MediaError("整场录像保存超时，已有内容已保留。") from None
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        job.close()


class BroadcastLibrary:
    def __init__(self, directory: Path, output: Path, name: str):
        self.directory, self.output, self.name = Path(directory), Path(output), name
        identity = hashlib.sha256(str(self.output.resolve()).encode()).hexdigest()[:12]
        self.work = self.output.parent / ".舟舟映刻工作文件" / identity
        self.group = None
        self.parts = []
        self.created_at = None

    def new_recorder(self):
        if self.group is None:
            private_directory(self.work.parent)
            self.work.mkdir(parents=True, exist_ok=True)
            self.group = self.work / ("broadcast_" + uuid.uuid4().hex[:12])
            self.group.mkdir()
            self.created_at = datetime.now().astimezone().isoformat()
            self._save("recording")
        return self._make_recorder()

    def _make_recorder(self):
        return VlcRecorder(self.directory, self.group, on_finalized=self.add_parts)

    def _probe(self, path):
        return probe(self.directory, path)

    def _merge(self, paths, output, measured):
        shapes = {(info["width"], info["height"], info["video_codec"], info["audio_sample_rate"], info["audio_channels"]) for info in measured}
        merge_clips(self.directory, paths, output, transcode=len(shapes) > 1)

    def _verify(self, path, info):
        decoded = run_worker(self.directory, {"mode": "verify", "input": str(path),
                             "start_seconds": max(0, info["duration"] - 5), "timeout": 25}, 30)
        if not decoded.get("decoded_video_frames") or not decoded.get("decoded_audio_samples"):
            raise MediaError("整场 MP4 的画面或声音未通过检查，原始内容已保留。")

    def _recover_session(self, folder, metadata):
        paths = []
        names = {p.name for p in folder.glob("part_*.ts")} | {p.with_suffix(".ts").name for p in folder.glob("part_*.mp4")}
        for name in sorted(names or {"part_00000.ts"}):
            paths.extend(finalize_session(self.directory, folder, metadata, name))
        return paths

    def _save(self, state, published=None):
        value = {"app": APP_MARKER, "schema": 1, "state": state, "name": self.name,
                 "created_at": self.created_at, "parts": [str(p.relative_to(self.group)) for p in self.parts]}
        if published:
            value["published_name"] = published.name
        target = self.group / ".broadcast.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)

    def add_parts(self, paths):
        for path in paths:
            if path not in self.parts:
                self.parts.append(path)
        self._save("recording")

    def finish(self):
        if self.group is None:
            return []
        if not self.parts:
            self._save("no_playable_media")
            self.group = None
            return []
        measured = [self._probe(path) for path in self.parts]
        if len(self.parts) == 1:
            final = self.parts[0]
        else:
            final = self.group / ".whole-broadcast.mp4"
            self._merge(self.parts, final, measured)
            info = self._probe(final)
            expected = sum(value["duration"] for value in measured)
            if info["duration"] < expected - max(1.5, len(self.parts) * .5):
                raise MediaError("整场 MP4 时长未通过检查，原始录制均已保留。")
        info = self._probe(final)
        self._verify(final, info)
        created = datetime.fromisoformat(self.created_at)
        self.output.mkdir(parents=True, exist_ok=True)
        name = f"{_safe_name(self.name)}_{created:%Y-%m-%d_%H-%M-%S}.mp4"
        target = self.output / name
        if target.exists():
            target = self.output / (target.stem + "_" + uuid.uuid4().hex[:6] + ".mp4")
        self._save("publishing", target)
        final.replace(target)
        self._save("complete", target)
        # Only verified app-owned private intermediates are removed.
        for path in self.parts:
            if path.exists() and path.resolve().is_relative_to(self.work.resolve()):
                path.unlink()
        self.group, self.parts = None, []
        return [target]

    def recover(self):
        self.output.mkdir(parents=True, exist_ok=True)
        private_directory(self.work.parent)
        self.work.mkdir(parents=True, exist_ok=True)
        recovered = []
        # Migrate previous app sessions as a whole, preserving every original.
        for folder in list(self.output.iterdir()):
            manifest = folder / ".session.json"
            if not folder.is_dir() or folder.is_symlink() or not manifest.is_file():
                continue
            if not folder.resolve().is_relative_to(self.output.resolve()):
                continue
            try:
                metadata = json.loads(manifest.read_text(encoding="utf-8"))
                if metadata.get("app") != APP_MARKER or metadata.get("schema") != 1:
                    continue
                lock = _SessionLock(folder)
                lock.close()
                group = self.work / ("legacy_" + uuid.uuid4().hex[:12])
                group.mkdir()
                destination = group / folder.name
                if not destination.resolve().is_relative_to(self.work.resolve()):
                    raise ValueError()
                folder.rename(destination)
                metadata["preserve_original"] = True
                _write_manifest(destination, metadata)
                self.group, self.parts = group, []
                self.created_at = metadata.get("created_at") or datetime.now(timezone.utc).isoformat()
                self.created_at = datetime.fromisoformat(self.created_at).astimezone().isoformat()
                self._save("recovering")
                try:
                    self.add_parts(self._recover_session(destination, metadata))
                    recovered.extend(self.finish())
                except (MediaError, OSError, ValueError):
                    self._save("needs_recovery")
                    self.group, self.parts = None, []
            except (MediaError, OSError, ValueError, TypeError):
                continue
        # Resume recovery groups left by a crash, excluding completed groups.
        for group in self.work.iterdir():
            manifest = group / ".broadcast.json"
            if not group.is_dir() or not manifest.is_file():
                continue
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
                if data.get("app") != APP_MARKER or data.get("state") in {"complete", "no_playable_media"}:
                    continue
                self.group, self.parts = group, []
                self.created_at = data["created_at"]
                published = data.get("published_name", "")
                if data.get("state") == "publishing" and published and Path(published).name == published:
                    target = self.output / published
                    if target.is_file():
                        info = self._probe(target)
                        self._verify(target, info)
                        self._save("complete", target)
                        recovered.append(target)
                        continue
                for folder in group.iterdir():
                    if not folder.is_dir() or not (folder / ".session.json").is_file():
                        continue
                    lock = None
                    try:
                        lock = _SessionLock(folder)
                        metadata = json.loads((folder / ".session.json").read_text(encoding="utf-8"))
                        self.add_parts(self._recover_session(folder, metadata))
                    finally:
                        if lock:
                            lock.close()
                recovered.extend(self.finish())
            except (MediaError, OSError, ValueError, KeyError, TypeError):
                if self.group:
                    self._save("needs_recovery")
            finally:
                self.group, self.parts = None, []
        return recovered
