"""试跑 HTTP 服务（仅依赖 Python 标准库）。

路由：
  GET  /healthz                  健康检查 + 基座/修正库 Build ID 清单
  POST /api/runs                 提交一轮试跑（原接口，跑完即退，保持不变）
  POST /api/diagnostic           直载诊断（一次性 direct worker，跑完即退）
  POST /api/sessions             创建常驻会话（A、B 各一个长驻 worker）
  GET  /api/sessions/<id>        会话状态：存活 PID、零点、映射库
  POST /api/sessions/<id>/ops    会话内去皮/换算（在线保住零点）
  POST /api/sessions/<id>/mount  挂载修正库
  POST /api/sessions/<id>/unmount 卸载修正库（会话重新保住零点）
  POST /api/sessions/<id>/trials 试挂（独立进程试测，超时/崩溃拒收回收）
  POST /api/sessions/<id>/accept 采纳试挂
  DELETE /api/sessions/<id>      关闭并回收会话
  GET  /                         服务说明
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .build_id import ElfError, read_build_id
from .direct import CORRECTION_LIBS, execute_diagnostic
from .runner import ValidationError, WorkerError, execute_run
from .session import DEFAULT_TRIAL_TIMEOUT, SessionRegistry

BASE_DIR = Path(__file__).resolve().parent.parent
WORKER_BIN = Path(os.environ.get("PROBE_WORKER_BIN", BASE_DIR / "bin" / "probe_worker"))
LIB_DIR = Path(os.environ.get("PROBE_LIB_DIR", BASE_DIR / "lib"))
MAX_BODY = 256 * 1024

# 题目规定的两路基座插件换算倍率，仅用于 /healthz 自描述
PROBE_FACTORS = {"A": 2, "B": 3}

# 进程内常驻会话注册表
REGISTRY = SessionRegistry()


class TrialHandler(BaseHTTPRequestHandler):
    server_version = "ProbeTrial/2.0"

    def _send_json(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:  # 统一带时间戳的访问日志
        print(f"[{self.log_date_time_string()}] {self.address_string()} {fmt % args}", flush=True)

    def _read_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "Content-Length 非法"})
            return None
        if length <= 0 or length > MAX_BODY:
            self._send_json(400, {"error": f"请求体长度需在 1..{MAX_BODY} 字节之间"})
            return None
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"请求体不是合法 JSON: {exc}"})
            return None
        if not isinstance(payload, dict):
            self._send_json(400, {"error": "请求体必须是 JSON 对象"})
            return None
        return payload

    # ---------------- GET ----------------

    def do_GET(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler 命名)
        if self.path == "/healthz":
            self._handle_healthz()
        elif self.path == "/":
            self._handle_root()
        elif self.path.startswith("/api/sessions/"):
            session_id = self.path.rsplit("/", 1)[-1]
            try:
                sess = REGISTRY.get(session_id)
                self._send_json(200, sess.status())
            except ValidationError as exc:
                self._send_json(404, {"error": str(exc)})
        else:
            self._send_json(404, {"error": f"未知路径 {self.path}"})

    def _handle_healthz(self) -> None:
        libs = {}
        for ch in ("A", "B"):
            so = LIB_DIR / f"libprobe_{ch.lower()}.so"
            try:
                libs[ch] = {
                    "library": str(so),
                    "factor": PROBE_FACTORS[ch],
                    "build_id": read_build_id(so),
                }
            except (OSError, ElfError) as exc:
                libs[ch] = {"library": str(so), "error": str(exc)}
        corrections = {}
        for name, fname in CORRECTION_LIBS.items():
            so = LIB_DIR / fname
            try:
                corrections[name] = {"library": str(so), "build_id": read_build_id(so)}
            except (OSError, ElfError) as exc:
                corrections[name] = {"library": str(so), "error": str(exc)}
        self._send_json(200, {
            "status": "ok",
            "worker": str(WORKER_BIN),
            "worker_exists": WORKER_BIN.is_file(),
            "libraries": libs,
            "correction_libraries": corrections,
            "active_sessions": len(REGISTRY.all()),
        })

    def _handle_root(self) -> None:
        self._send_json(200, {
            "service": "拉压台测力探头试跑/直载/常驻会话服务",
            "api": {
                "POST /api/runs": "提交试跑（原接口，跑完即退）",
                "POST /api/diagnostic": "直载诊断：同进程在线挂/卸修正库",
                "POST /api/sessions": "创建常驻会话",
                "GET /api/sessions/<id>": "会话状态：存活 PID、零点、映射库",
                "POST /api/sessions/<id>/ops": "会话内去皮/换算",
                "POST /api/sessions/<id>/mount": "挂载修正库",
                "POST /api/sessions/<id>/unmount": "卸载修正库",
                "POST /api/sessions/<id>/trials": "试挂（超时/崩溃拒收回收）",
                "POST /api/sessions/<id>/accept": "采纳试挂",
                "DELETE /api/sessions/<id>": "关闭会话",
                "GET /healthz": "健康检查",
            },
            "correction_libraries": CORRECTION_LIBS,
        })

    # ---------------- POST ----------------

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/api/runs":
            payload = self._read_body()
            if payload is None:
                return
            try:
                report = execute_run(payload, WORKER_BIN, LIB_DIR)
            except ValidationError as exc:
                self._send_json(400, {"error": str(exc)})
            except WorkerError as exc:
                self._send_json(500, {"error": f"试跑执行失败: {exc}"})
            else:
                self._send_json(200, report)
            return

        if self.path == "/api/diagnostic":
            payload = self._read_body()
            if payload is None:
                return
            try:
                report = execute_diagnostic(payload, WORKER_BIN, LIB_DIR)
            except ValidationError as exc:
                self._send_json(400, {"error": str(exc)})
            except WorkerError as exc:
                # 库内 SIGFPE 等崩溃已在报告中体现；其它故障回 500
                self._send_json(500, {"error": f"直载诊断失败: {exc}"})
            else:
                self._send_json(200, report)
            return

        if self.path == "/api/sessions":
            payload = self._read_body()
            if payload is None:
                return
            try:
                sess = REGISTRY.create(WORKER_BIN, LIB_DIR)
                body = sess.status()
                body["created"] = True
                self._send_json(201, body)
            except WorkerError as exc:
                self._send_json(500, {"error": f"创建会话失败: {exc}"})
            return

        if self.path.startswith("/api/sessions/"):
            self._handle_session_post()
            return

        self._send_json(404, {"error": f"未知路径 {self.path}"})

    def _handle_session_post(self) -> None:
        parts = self.path.strip("/").split("/")
        # /api/sessions/<id>[/ops|mount|unmount|trials|accept]
        if len(parts) < 3 or parts[0] != "api" or parts[1] != "sessions":
            self._send_json(404, {"error": f"未知路径 {self.path}"})
            return
        session_id = parts[2]
        sub = parts[3] if len(parts) > 3 else ""
        try:
            sess = REGISTRY.get(session_id)
        except ValidationError as exc:
            self._send_json(404, {"error": str(exc)})
            return

        payload = self._read_body()
        if payload is None:
            return
        try:
            if sub == "ops":
                channel = payload.get("channel")
                operation = payload.get("operation")
                raw_code = payload.get("raw_code")
                if channel not in ("A", "B"):
                    raise ValidationError("channel 必须是 A 或 B")
                if operation not in ("tare", "convert"):
                    raise ValidationError("operation 必须是 tare 或 convert")
                if not isinstance(raw_code, int) or isinstance(raw_code, bool):
                    raise ValidationError("raw_code 必须是整数")
                self._send_json(200, sess.operate(channel, operation, raw_code))
            elif sub == "mount":
                self._send_json(200, sess.mount(
                    payload.get("channel", ""),
                    payload.get("library", ""),
                    payload.get("delay_ms", 0)))
            elif sub == "unmount":
                self._send_json(200, sess.unmount(payload.get("channel", "")))
            elif sub == "trials":
                self._send_json(200, sess.trial_mount(
                    payload.get("channel", ""),
                    payload.get("library", ""),
                    payload.get("operations", []),
                    payload.get("delay_ms", 0),
                    payload.get("timeout", DEFAULT_TRIAL_TIMEOUT)))
            elif sub == "accept":
                self._send_json(200, sess.trial_accept(
                    payload.get("channel", ""),
                    payload.get("library", ""),
                    payload.get("delay_ms", 0)))
            else:
                self._send_json(404, {"error": f"未知路径 {self.path}"})
        except ValidationError as exc:
            self._send_json(400, {"error": str(exc)})
        except WorkerError as exc:
            self._send_json(500, {"error": f"会话操作失败: {exc}"})

    # ---------------- DELETE ----------------

    def do_DELETE(self) -> None:  # noqa: N802
        if self.path.startswith("/api/sessions/"):
            session_id = self.path.rsplit("/", 1)[-1]
            try:
                REGISTRY.get(session_id)
            except ValidationError as exc:
                self._send_json(404, {"error": str(exc)})
                return
            REGISTRY.drop(session_id)
            self._send_json(200, {"session_id": session_id, "closed": True})
        else:
            self._send_json(404, {"error": f"未知路径 {self.path}"})


def main() -> None:
    host = os.environ.get("PROBE_HOST", "0.0.0.0")
    port = int(os.environ.get("PROBE_PORT", "8080"))
    if not WORKER_BIN.is_file():
        raise SystemExit(f"找不到 worker ELF: {WORKER_BIN}，请先执行 make")
    httpd = ThreadingHTTPServer((host, port), TrialHandler)
    httpd.daemon_threads = True
    print(f"试跑/直载/会话服务监听 http://{host}:{port} "
          f"(worker={WORKER_BIN}, lib_dir={LIB_DIR})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for sess in REGISTRY.all():
            sess.close()
        httpd.server_close()


if __name__ == "__main__":
    main()
