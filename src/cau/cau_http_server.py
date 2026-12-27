"""중앙대 LLM Agent를 주소로 부를 수 있게 하는 작은 서버입니다.

중앙대 프로그램이 원래 돌아가던 파이썬에서 실행합니다. 추가로 설치할 것은 없습니다.

    python src/cau/cau_http_server.py 모듈이름:함수이름 --folder C:/중앙대/프로그램/폴더

함수는 thread_id와 message를 받아 messages, metadata, table이 든 dict를 돌려줘야 합니다.
이 창과 `python -m super_agent.site.run cau --aws --configured` 창을 함께 켜 둡니다. 켜는 순서는 상관없습니다.
"""

import argparse
import asyncio
import importlib
import inspect
import json
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def plain(value):
    """LangChain 메시지, pandas 표, numpy 숫자를 JSON으로 보낼 수 있는 값으로 바꿉니다."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain(item) for item in value]
    if hasattr(value, "to_dict") and hasattr(value, "columns"):
        return plain(value.to_dict("records"))
    if hasattr(value, "content"):
        return {"type": getattr(value, "type", "ai"), "content": plain(value.content)}
    if hasattr(value, "model_dump"):
        return plain(value.model_dump())
    if hasattr(value, "tolist"):
        return plain(value.tolist())
    return str(value)


def make_server(function, port, host="127.0.0.1"):
    # 한 번에 하나씩, 같은 이벤트 루프에서 부릅니다.
    lock, loop = threading.Lock(), asyncio.new_event_loop()

    def ask(thread_id, message):
        with lock:
            answer = function(thread_id=thread_id, message=message)
            return plain(loop.run_until_complete(answer) if inspect.isawaitable(answer) else answer)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.reply(200, {"status": "ok"})

        def do_POST(self):
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                answer = ask(body["thread_id"], body["message"])
            except Exception as exc:
                traceback.print_exc()
                self.reply(500, {"error": f"{type(exc).__name__}: {exc}"})
                return
            self.reply(200, answer)

        def reply(self, status, data):
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return ThreadingHTTPServer((host, port), Handler)


def main():
    parser = argparse.ArgumentParser(description="중앙대 LLM Agent를 HTTP로 엽니다.")
    parser.add_argument("target", help="모듈이름:함수이름")
    parser.add_argument("--folder", default=".", help="중앙대 프로그램이 있는 폴더")
    parser.add_argument("--port", type=int, default=8100)
    args = parser.parse_args()
    sys.path.insert(0, args.folder)
    module, _, name = args.target.partition(":")
    server = make_server(getattr(importlib.import_module(module), name), args.port)
    print("준비됐습니다. 이 창을 켜 두세요. 끝내려면 Ctrl+C.", flush=True)
    if args.port != 8100:
        print(f"포트를 바꿨으므로 site.env에 CAU_LLM_TARGET=http://127.0.0.1:{args.port} 를 적으세요.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
