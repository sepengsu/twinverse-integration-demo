"""UNIST PC에서만 실행하는 작업자 콘솔. Unity에는 승인 UI나 작업 상태를 두지 않습니다."""

import argparse
import asyncio
import os
import sys

from unist.tcp_protocol import local_command


def read_key() -> str:
    """명령 입력 중에도 작업 종료와 승인 취소를 화면에 반영합니다."""
    if os.name == "nt":
        import msvcrt
        return msvcrt.getwch().lower() if msvcrt.kbhit() else ""
    import select
    if select.select([sys.stdin], [], [], 0)[0]:
        line = sys.stdin.readline()
        if not line:
            raise EOFError()
        return line.strip().lower()
    return ""


async def console(port: int, once: bool) -> None:
    shown = None
    while True:
        state = await local_command(port, "status")
        job, pose = state.get("job"), state.get("pose")
        current = (state["instances"], (job or {}).get("ticket"), (job or {}).get("phase"))
        fresh = current != shown
        if fresh or once:
            print(f"\nUnity 연결 {state['instances']}개 / {state['executor']} / {state['phase']}")
            if pose:
                print(f"TCP {pose['tcp']} mm / 갠트리 {pose['gantry']} mm / 대기점 {pose['pending']} / {pose['rpm']} rpm")
                print(f"작업 원점 {state['origin'] or '다음 승인 시 현재 위치로 설정'}")
            if not job and (last := state.get("last")):
                print(f"최근 작업 {last['request_id']} / {last['phase']} / {last['message']}")
                if last.get("stop_confirmed") is not None:
                    label = "정지 확인" if last["stop_confirmed"] else "정지 미확인 · 현장 확인 필요"
                    pending, rpm, error = (last[k] if last[k] is not None else "—" for k in
                                           ("pending_after_stop", "rpm_after_stop", "final_error_mm"))
                    print(f"{label} / 대기점 {pending} / {rpm} rpm / 오차 {error} mm")
            if job:
                print(f"작업 {job['request_id']} / 경로 {job['path_id']} / {job['count']}점")
                print(f"원점 {job['origin_tcp_mm']} mm / 상대 좌표 범위 X,Y,Z {job['bounds_mm']}")
                print(f"길이 {job['path_length_mm']} mm / 이송 {job['feed_rate_mm_min']} mm/min / 스핀들 {job['spindle_speed_rpm']} rpm")
                print(f"최소 관절 여유 {job['min_joint_margin_deg']}도 / {job['message']}")
                for line in job["notes"]:
                    print("  ", line)
            shown = current
        if once:
            return
        if job and job["phase"] in ("waiting_approval", "running"):
            waiting = job["phase"] == "waiting_approval"
            if fresh:
                print("이 원점과 경로로 트윈 실행 [y 승인 / n 거절 / s 중지]" if waiting else "실행 중 [s 중지]")
                if os.name != "nt":
                    print("키를 입력하고 Enter를 누르세요.")
            answer = read_key()
            op = {"y": "approve", "n": "reject", "s": "stop"}.get(answer)
            if op and (waiting or op == "stop"):
                result = await local_command(port, op, request_id=job["request_id"], ticket=job["ticket"])
                print("접수됨" if result["ok"] else result["error"])
        elif job:
            read_key()  # 승인 대기 전에 입력한 키를 다음 작업으로 넘기지 않습니다.
        elif sys.stdin.isatty():
            read_key()
        await asyncio.sleep(.35)


def main():
    parser = argparse.ArgumentParser(description="UNIST TCP 트윈 작업자 콘솔")
    parser.add_argument("--port", type=int, default=int(os.environ.get("UNIST_UNITY_TCP_PORT", "9103")))
    parser.add_argument("--status", action="store_true", help="한 번만 현재 상태를 표시합니다.")
    parser.add_argument("--reset-origin", action="store_true", help="대기 중 저장한 원점을 해제합니다.")
    args = parser.parse_args()
    try:
        if args.reset_origin:
            result = asyncio.run(local_command(args.port, "reset_origin"))
            print(result.get("message") or result["error"])
        else:
            asyncio.run(console(args.port, args.status))
    except (KeyboardInterrupt, EOFError):
        pass
    except (OSError, ValueError, asyncio.IncompleteReadError) as exc:
        raise SystemExit(f"UNIST 에이전트 세션과 포트를 확인하세요. {exc}") from exc


if __name__ == "__main__":
    main()
