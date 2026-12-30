"""Build the local source ZIP from a fixed list. Run from any directory."""

import argparse
import hashlib
import io
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "app"))
from release_info import RUNTIME_FILES, VERSION

FILES = (
    ".gitattributes", ".gitignore", "Install.cmd", "LICENSE", "README.md", "Setup.ps1",
    "Uninstall.cmd", "build_release.py", "tests/test_release.py", "tests/test_switch.py", "tests/windows_lifecycle.ps1",
    *("app/" + name for name in RUNTIME_FILES),
)


def build(out):
    name = "codex-quota-resume-" + VERSION
    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for item in sorted(FILES):
            source = ROOT / item
            if source.is_symlink() or source.resolve() != source or not source.is_file():
                raise ValueError(f"Expected a regular source file: {item}")
            data = source.read_bytes()
            data.decode("utf-8")
            if source.suffix == ".cmd":
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            info = ZipInfo(name + "/" + item, (2000, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    payload = buffer.getvalue()
    digest = hashlib.sha256(payload).hexdigest()
    out.mkdir(parents=True, exist_ok=True)
    zipped = out / (name + ".zip")
    checksum = out / (name + ".sha256")
    expected = (digest + "  " + zipped.name + "\n").encode("ascii")
    for path, content in ((zipped, payload), (checksum, expected)):
        if path.exists() and path.read_bytes() != content:
            raise ValueError(f"Another build already exists at {path}")
    for path, content in ((zipped, payload), (checksum, expected)):
        if not path.exists():
            with path.open("xb") as file:
                file.write(content)
    return zipped, digest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    target, sha = build(parser.parse_args().output.resolve())
    print(f"{sha}  {target}")
