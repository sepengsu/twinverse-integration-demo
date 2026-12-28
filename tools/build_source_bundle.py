"""메인 PC의 실행 파일과 예시 설정을 원래 경로로 묶습니다."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "dist" / "super-agent-source.zip"


def collect_files() -> list[Path]:
    files = [ROOT / name for name in (
        ".env.example", "site.env.example", ".gitignore", ".python-version", "README.md",
        "demo.cmd", "pyproject.toml", "uv.lock", "config/agents.yaml", "config/unist_visit.yaml",
    )]
    for folder in ("src", "tests", "tools"):
        files.extend(p for p in (ROOT / folder).rglob("*")
                     if p.is_file() and p.suffix in {".py", ".html", ".css", ".js", ".cjs", ".md"}
                     and "__pycache__" not in p.parts)
    for path in files:
        if not path.is_file() or not path.resolve().is_relative_to(ROOT):
            raise FileNotFoundError(path)
    return sorted(files)


def main() -> None:
    files = collect_files()
    ARCHIVE.parent.mkdir(exist_ok=True)
    with ZipFile(ARCHIVE, "w", compression=ZIP_DEFLATED) as archive:
        for file in files:
            archive.write(file, "twinverse-integration-demo/" + file.relative_to(ROOT).as_posix())
    print(f"{ARCHIVE} ({len(files)} files)")


if __name__ == "__main__":
    main()
