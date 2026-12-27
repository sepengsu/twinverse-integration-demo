"""세 기관에 같은 방문용 코드만 배포할 수 있도록 재현 가능한 ZIP을 만듭니다."""

import argparse
import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "README.md", "pyproject.toml", "uv.lock", ".python-version", "site.env.example", ".gitignore",
    "tools/build_visit_bundle.py", "tools/rehearse_visit.py", "tools/visit_monitor.html", "tools/finish_visit.py",
    "tools/visit_lab.ps1", "demo.cmd", "START_3PC.md",
    "tools/GantryShowCamera.cs", "tools/run_show.py",
)
INCLUDE = {
    "src": {".py", ".md", ".cs", ".css", ".html", ".js"},
    "config": {".yaml"},
    "tests": {".py", ".cjs"},
}


def files():
    for name in FILES:
        yield ROOT / name
    for name, suffixes in INCLUDE.items():
        for path in (ROOT / name).rglob("*"):
            if path.suffix in suffixes and path.is_file() and not any(
                p.startswith(".") or p == "__pycache__" for p in path.relative_to(ROOT).parts
            ):
                yield path


def bundle(target: Path):
    with ZipFile(target, "x") as archive:
        for path in sorted(files(), key=lambda p: p.as_posix()):
            if path.resolve() != path or not path.is_file():
                raise ValueError(f"배포 경로 확인 필요 {path}")
            entry = ZipInfo("twinverse-integration-demo/" + path.relative_to(ROOT).as_posix())
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            content = path.read_bytes()
            if path.suffix == ".cmd":
                content = content.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            archive.writestr(entry, content, compress_type=ZIP_DEFLATED)
    with ZipFile(target) as archive:
        if archive.testzip() is not None:
            raise ValueError("ZIP 검사 실패")
    return hashlib.sha256(target.read_bytes()).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(bundle(args.output), args.output.name)
