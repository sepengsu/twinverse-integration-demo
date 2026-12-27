"""Start an isolated local demonstration on Windows. Use only a fresh working copy."""

import argparse
import contextlib
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
import zipfile

import yaml

from super_agent.site import run

ROOT = Path(__file__).resolve().parents[1]
SCENE = Path("Assets/GantryRobotArm/Scenes/GantryRobotArm.unity")
SHOW_URL = "http://127.0.0.1:9010/dashboard/show"


def prepare(source: Path, temp: Path):
    dest = temp / "UNIST_TCP_Play"
    if source.is_dir():
        for name in ("Assets", "Packages", "ProjectSettings"):
            shutil.copytree(source / name, dest / name)
    else:
        with zipfile.ZipFile(source) as z:
            for info in z.infolist():
                name = info.filename
                if (not name.startswith(("UNIST_TCP_Play/Assets/", "UNIST_TCP_Play/ProjectSettings/",
                                         "UNIST_TCP_Play/Packages/")) or ".." in name.split("/")
                        or "\\" in name or ":" in name):
                    raise ValueError("UNIST_TCP_Play.zip의 구조를 확인하세요.")
            z.extractall(temp)
    if not (dest / SCENE).is_file() or not (dest / "Assets/GantryRobotArm/Scripts/agentnetwork/GantryTcpClient.cs").is_file():
        raise ValueError("실행 사본의 씬 또는 GantryTcpClient.cs가 없습니다.")
    (dest / "Assets/Editor").mkdir(exist_ok=True)
    shutil.copy2(ROOT / "tools/GantryShowCamera.cs", dest / "Assets/Editor/GantryShowCamera.cs")
    return dest


def configure(temp: Path):
    data = yaml.safe_load((ROOT / "config/unist_visit.yaml").read_text(encoding="utf-8"))
    data["supervisor"].update(port=9010, record_dir="logs/show")
    for name, port in (("skku_robot", 9011), ("cau_process", 9012), ("unist_task", 9013)):
        data["agents"][name]["a2a"].update(port=port, base_url=f"http://127.0.0.1:{port}")
    data["unist"]["unity_tcp_port"] = 9113
    cfg = temp / "show.yaml"
    cfg.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    # This process owns a fixed set of isolated ports. Never read the site broker.
    for key in tuple(os.environ):
        if key.startswith(("KAFKA_", "CAU_", "SKKU_", "SUPER_AGENT_", "UNIST_")):
            os.environ.pop(key)
    os.environ.update(TWINVERSE_CAMERA_KEY=secrets.token_hex(24), TWINVERSE_CAMERA_STOP=str(temp / "stop.camera"),
                      UNIST_UNITY_TCP_PORT="9113", NO_PROXY="127.0.0.1,localhost")
    return cfg


def choose_source():
    for p in [ROOT.parent / "저장/UNIST_TCP_Play", ROOT.parent / "UNIST_TCP_Play",
              ROOT.parent / "UNIST_TCP_Play.zip", ROOT.parent / "PC3_UNIST/UNIST_TCP_Play.zip",
              ROOT.parent.parent / "PC3_UNIST/UNIST_TCP_Play.zip"]:
        if p.exists():
            return p
    raise FileNotFoundError("공통 코드 옆에 UNIST_TCP_Play.zip을 두거나 --source 경로를 지정하세요.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--editor", type=Path, default=Path(r"C:\Program Files\Unity\Hub\Editor\2022.3.17f1\Editor\Unity.exe"))
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not args.editor.is_file():
        parser.error("Unity 2022.3 에디터 경로를 --editor로 지정하세요.")
    for port in (9010, 9011, 9012, 9013, 9113, 9114):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                parser.error(f"포트 {port} 사용 중. 기존 통합 시연을 확인하세요. {SHOW_URL}")
    temp = Path(tempfile.mkdtemp(prefix="Twinverse-show-"))
    print(f"임시 Unity 실행 사본 {temp}", flush=True)
    dest = prepare(args.source or choose_source(), temp)
    config = configure(temp)
    args_unity = [str(args.editor), "-projectPath", str(dest), "-batchmode", "-force-d3d11",
                  "-executeMethod", "GantryShowCamera.Begin", "-logFile", str(temp / "editor.log")]
    editor = subprocess.Popen(args_unity, cwd=dest, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    print(f"Unity Editor PID {editor.pid}. 통합 시연 {SHOW_URL}", flush=True)
    print(r"다른 창에서 .\demo.cmd show-operator 를 실행하세요. 종료 전에는 정지를 확인하세요.", flush=True)

    def watch():
        opened = args.no_browser
        while editor.poll() is None:
            if not opened:
                try:
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(SHOW_URL, timeout=1):
                        webbrowser.open(SHOW_URL)
                        opened = True
                except OSError:
                    pass
            time.sleep(1)
        print(f"Unity 종료 {editor.returncode}. {temp / 'editor.log'}", flush=True)

    threading.Thread(target=watch, daemon=True).start()
    try:
        return run.main(["main", "--config", str(config), "--env-file", str(temp/"empty.env"), "--no-browser"])
    finally:
        (temp / "stop.camera").touch()
        with contextlib.suppress(subprocess.TimeoutExpired):
            editor.wait(20)


if __name__ == "__main__":
    sys.exit(main())
