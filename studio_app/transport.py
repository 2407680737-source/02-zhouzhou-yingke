"""Locate a decodable H.264 start in this recorder's MPEG-TS output."""
from pathlib import Path
import re
import shutil

PACKET = 188


def payload(packet):
    kind = packet[3] >> 4 & 3
    start = 4 + (1 + packet[4] if kind in (2, 3) else 0)
    return packet[start:] if kind in (1, 3) and start < PACKET else b""


def first_keyframe(source: Path, limit=32 * 1024 * 1024):
    pmt = video = audio = None
    first_audio = group_time = None
    tables = {}
    group = bytearray()
    group_start = None
    def timestamp(data):
        b = data[9:14]
        return (((b[0] >> 1 & 7) << 30) | (b[1] << 22) | ((b[2] >> 1) << 15) | (b[3] << 7) | (b[4] >> 1)) / 90000
    def found():
        lead = max(0, group_time - first_audio) if group_time is not None and first_audio is not None else 0
        return group_start, b"".join(tables.values()), lead
    def usable():
        types = [value[0] & 31 for value in re.split(b"\x00\x00\x01", bytes(group))[1:] if value]
        return 5 in types and 7 in types and 8 in types
    with source.open("rb") as stream:
        for offset in range(0, limit, PACKET):
            packet = stream.read(PACKET)
            if len(packet) != PACKET or packet[0] != 0x47:
                break
            pid = (packet[1] & 31) << 8 | packet[2]
            data = payload(packet)
            if pid == 0 and packet[1] & 64 and data:
                tables.setdefault(pid, packet)
                section = data[1 + data[0]:]
                if len(section) >= 16 and section[0] == 0:
                    pmt = (section[10] & 31) << 8 | section[11]
            elif pid == pmt and packet[1] & 64 and data:
                tables.setdefault(pid, packet)
                section = data[1 + data[0]:]
                if len(section) >= 17 and section[0] == 2:
                    end = min(len(section), 3 + ((section[1] & 15) << 8 | section[2]) - 4)
                    index = 12 + ((section[10] & 15) << 8 | section[11])
                    while index + 5 <= end:
                        if section[index] == 0x1b:
                            video = (section[index + 1] & 31) << 8 | section[index + 2]
                        elif section[index] in (0x0f, 0x11, 0x03, 0x04):
                            audio = (section[index + 1] & 31) << 8 | section[index + 2]
                        index += 5 + ((section[index + 3] & 15) << 8 | section[index + 4])
            if pid == audio and first_audio is None and data[:3] == b"\0\0\1" and len(data) >= 14 and data[7] & 128:
                first_audio = timestamp(data)
            if video is None or pid != video:
                continue
            if packet[1] & 64 and data[:3] == b"\0\0\1":
                if group_start is not None and usable():
                    return found()
                group_start = offset
                group_time = timestamp(data) if len(data) >= 14 and data[7] & 128 else None
                group.clear()
                data = data[9 + data[8]:] if len(data) >= 9 else b""
            group.extend(data)
        if group_start is not None and usable():
            return found()
    return None


def prepare_transport(source: Path, destination: Path):
    start = first_keyframe(source)
    if start is None:
        raise ValueError("No decodable video keyframe was captured")
    offset, tables, leading_seconds = start
    with source.open("rb") as incoming, destination.open("wb") as output:
        incoming.seek(offset)
        from .timebase import align_start
        sample, clock_fix = align_start(incoming.read((2 * 1024 * 1024 // PACKET) * PACKET))
        next_counters = {}
        for index in range(0, len(sample) - PACKET + 1, PACKET):
            packet = sample[index:index + PACKET]
            pid = (packet[1] & 31) << 8 | packet[2]
            if packet[3] & 0x10:
                next_counters.setdefault(pid, packet[3] & 15)
        for index in range(0, len(tables), PACKET):
            packet = bytearray(tables[index:index + PACKET])
            pid = (packet[1] & 31) << 8 | packet[2]
            if pid in next_counters:
                packet[3] = packet[3] & 0xf0 | (next_counters[pid] - 1) & 15
            output.write(packet)
        output.write(sample)
        shutil.copyfileobj(incoming, output, 1024 * 1024)
    return {"first_clock_shift": clock_fix, "leading_bytes_skipped": offset, "leading_seconds_skipped": round(leading_seconds, 3)}
