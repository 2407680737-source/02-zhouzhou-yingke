"""Keep a POSIX recorder bounded when its owning GUI disappears.

The private command is delivered once over stdin. EOF on that pipe is a stop
request, so a crashed GUI cannot leave a live recorder consuming the disk.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading


def run(command: list[str]) -> int:
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=sys.stdout.buffer,
                               stderr=sys.stderr.buffer, bufsize=0)
    stopping = threading.Event()

    def watch_owner():
        try:
            for line in sys.stdin:
                if line.strip() == "q":
                    break
        finally:
            stopping.set()

    threading.Thread(target=watch_owner, daemon=True).start()
    try:
        while process.poll() is None:
            if stopping.wait(.2):
                try:
                    process.stdin.write(b"q\n")
                    process.stdin.flush()
                    process.wait(timeout=8)
                except (OSError, subprocess.TimeoutExpired):
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
                break
        return process.returncode
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        process.stdin.close()


def main():
    try:
        data = json.loads(sys.stdin.readline(1024 * 1024))
        command = data["command"]
        if not isinstance(command, list) or not command or not all(isinstance(v, str) for v in command):
            raise ValueError()
        return run(command)
    except Exception:
        # Do not disclose a private source URL from a subprocess exception.
        print("Recorder component could not start.", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
