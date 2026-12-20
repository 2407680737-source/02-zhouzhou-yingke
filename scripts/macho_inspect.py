"""Read ARM64 Mach-O metadata on any build host; never execute the binary."""
from pathlib import Path
import struct

ARM64 = 0x0100000C


def version(value):
    return (value >> 16, (value >> 8) & 255, value & 255)


def inspect(path: Path):
    data = path.read_bytes()
    offset = 0
    architectures = []
    if data[:4] in {b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"}:
        count = struct.unpack_from(">I", data, 4)[0]
        stride = 20 if data[:4] == b"\xca\xfe\xba\xbe" else 32
        for index in range(count):
            start = 8 + index * stride
            cpu = struct.unpack_from(">I", data, start)[0]
            architectures.append(cpu)
            if cpu == ARM64:
                offset = struct.unpack_from(">I" if stride == 20 else ">Q", data, start + 8)[0]
        if ARM64 not in architectures:
            return {"architectures": architectures}
    elif data[:4] == b"\xcf\xfa\xed\xfe":
        architectures = [struct.unpack_from("<I", data, 4)[0]]
    else:
        return None
    if ARM64 not in architectures:
        return {"architectures": architectures}
    commands = struct.unpack_from("<I", data, offset + 16)[0]
    position = offset + 32
    result = {"architectures": architectures, "file_type": struct.unpack_from("<I", data, offset + 12)[0], "dependencies": [], "rpaths": [],
              "minimum_macos": (0, 0, 0), "has_code_signature": False}
    for _ in range(commands):
        command, size = struct.unpack_from("<II", data, position)
        if size < 8 or position + size > len(data):
            raise ValueError("Invalid Mach-O load command")
        if command in {0xC, 0x80000018, 0x8000001F, 0x80000023, 0x8000001C}:
            start = struct.unpack_from("<I", data, position + 8)[0]
            value = data[position + start:position + size].split(b"\0", 1)[0].decode()
            if command == 0x8000001C:
                result["rpaths"].append(value)
            else:
                result["dependencies"].append({"path": value, "weak": command == 0x80000018})
        elif command == 0x32:  # LC_BUILD_VERSION
            platform, minimum = struct.unpack_from("<II", data, position + 8)
            if platform == 1:
                result["minimum_macos"] = version(minimum)
        elif command == 0x24:  # LC_VERSION_MIN_MACOSX
            result["minimum_macos"] = version(struct.unpack_from("<I", data, position + 8)[0])
        elif command == 0x1D:  # LC_CODE_SIGNATURE; presence is not validity.
            result["has_code_signature"] = True
        position += size
    return result


def check_dependencies(root: Path):
    files, problems = {}, []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix in {".py", ".pyc", ".png", ".icns", ".svg", ".ttf"}:
            continue
        with path.open("rb") as stream:
            magic = stream.read(4)
        if magic not in {b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"}:
            continue
        files[path.resolve()] = inspect(path)
    python = root / "Contents/Resources/runtime/bin/python3.12"
    maximum = (0, 0, 0)
    for path, info in files.items():
        if ARM64 not in info["architectures"]:
            problems.append({"file": str(path.relative_to(root)), "error": "missing_arm64"})
            continue
        maximum = max(maximum, info["minimum_macos"])
        executable = path if info["file_type"] == 2 else python
        def expand(value):
            return Path(value.replace("@loader_path", str(path.parent)).replace("@executable_path", str(executable.parent))).resolve()
        rpaths = [expand(value) for value in info["rpaths"]]
        for dependency in info["dependencies"]:
            name = dependency["path"]
            if name.startswith(("/usr/lib/", "/System/Library/")):
                continue
            if name.startswith("@rpath/"):
                suffix = name[7:]
                candidates = [rpath / suffix for rpath in rpaths]
            elif name.startswith(("@loader_path/", "@executable_path/")):
                candidates = [expand(name)]
            else:
                candidates = []
            if not any(candidate.is_file() for candidate in candidates) and not dependency["weak"]:
                problems.append({"file": str(path.relative_to(root)), "dependency": name, "error": "unresolved_dependency"})
    return {"mach_o_files": len(files), "minimum_macos": list(maximum), "problems": problems}
