"""直载诊断编排：每次诊断启动全新 direct worker，按脚本在线 dlopen/dlclose
修正库，结束即回收进程。

与常驻会话（app/session.py）的区别：
  - 直载诊断是“跑完即退”的一次性进程，零点不跨诊断保留；
  - 修正库在库内的自钉扎/析构归零等行为按原生语义原样暴露
    （递进库卸库仍留映射、清零库卸库无映射且基座零点归 0）。

worker 行协议见 native/worker.c 的 direct 模式：
  OP<TAB>通道<TAB>tare|convert<TAB>原码 / LOAD / UNLOAD / MAPS / QUIT
"""
from __future__ import annotations

import json
import select
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .runner import WorkerError

VALID_DIRECT_OPS = ("tare", "convert")
# 修正库目录（仅允许按文件名选择，杜绝路径穿越）
CORRECTION_LIBS = {
    "progressive": "libcorr_progressive.so",  # 递进库：第 k 次加 k、自钉扎
    "zero": "libcorr_zero.so",                # 清零库：固定加 5、卸库归零
}


class DirectError(WorkerError):
    """直载诊断执行失败（含 worker 被信号终止，如库内 SIGFPE）。"""


@dataclass
class DirectWorker:
    channel: str
    proc: subprocess.Popen
    ready: dict

    def _readline(self, timeout: float) -> bytes:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        ready, _, _ = select.select([fd], [], [], timeout)
        if not ready:
            raise DirectError(f"通道 {self.channel} 的直载 worker 响应超时")
        line = self.proc.stdout.readline()
        if not line:
            rc = self.proc.poll()
            tail = ""
            if self.proc.stderr:
                tail = self.proc.stderr.read().strip()
            raise DirectError(
                f"直载 worker 提前退出（returncode={rc}）"
                + (f"：{tail}" if tail else ""))
        return line

    def _roundtrip(self, line: str, timeout: float) -> dict:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line)
        self.proc.stdin.flush()
        raw = self._readline(timeout).rstrip("\n")
        kind, _, payload = raw.partition("\t")
        try:
            msg = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise DirectError(f"worker 返回了无法解析的行: {raw!r}") from exc
        if kind == "ERROR":
            raise DirectError(f"worker 错误[{msg.get('stage')}]: {msg.get('message')}")
        if kind != "RESULT":
            raise DirectError(f"worker 返回了意外的消息类型: {kind!r}")
        return msg

    def op(self, operation: str, raw_code: int, timeout: float = 10.0) -> dict:
        return self._roundtrip(
            f"OP\t{self.channel}\t{operation}\t{raw_code}\n", timeout)

    def load(self, path: str, delay_ms: int, timeout: float = 10.0) -> dict:
        return self._roundtrip(f"LOAD\t{path}\t{delay_ms}\n", timeout)

    def unload(self, timeout: float = 10.0) -> dict:
        return self._roundtrip("UNLOAD\n", timeout)

    def maps(self, timeout: float = 10.0) -> dict:
        return self._roundtrip("MAPS\n", timeout)

    def close(self) -> None:
        if self.proc.stdin and not self.proc.stdin.closed:
            try:
                self.proc.stdin.write("QUIT\n")
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            try:
                self.proc.stdin.close()
            except BrokenPipeError:
                pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.proc.stderr:
            self.proc.stderr.close()
        if self.proc.stdout:
            self.proc.stdout.close()


def start_direct_worker(worker_bin: Path, channel: str, base_lib: Path) -> DirectWorker:
    try:
        proc = subprocess.Popen(
            [str(worker_bin), "direct", "--channel", channel,
             "--lib", str(base_lib.resolve())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        raise DirectError(f"无法启动直载 worker {worker_bin}: {exc}") from exc

    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    ready, _, _ = select.select([fd], [], [], 10.0)
    if not ready:
        proc.kill()
        raise DirectError("直载 worker 启动超时")
    line = proc.stdout.readline()
    if not line:
        err = proc.stderr.read() if proc.stderr else ""
        proc.wait()
        raise DirectError(f"直载 worker 启动失败：{err.strip() or '无输出'}")
    kind, _, payload = line.rstrip("\n").partition("\t")
    if kind == "ERROR":
        proc.wait()
        raise DirectError(f"直载 worker 初始化错误: {payload}")
    if kind != "READY":
        proc.kill()
        raise DirectError(f"直载 worker 未返回 READY，实际返回: {line!r}")
    try:
        info = json.loads(payload)
    except json.JSONDecodeError as exc:
        proc.kill()
        raise DirectError(f"READY 行无法解析: {line!r}") from exc
    return DirectWorker(channel=channel, proc=proc, ready=info)


def resolve_correction(lib_dir: Path, name_or_path: str) -> Path:
    """修正库只接受目录内白名单文件名，防止任意路径加载。"""
    from .runner import ValidationError
    if name_or_path in CORRECTION_LIBS:
        path = lib_dir / CORRECTION_LIBS[name_or_path]
    else:
        # 允许直接给 .so 文件名（仍限制在 lib_dir 内）
        candidate = Path(name_or_path).name
        if candidate != name_or_path or not candidate.endswith(".so"):
            raise ValidationError(
                f"修正库必须是白名单名 {sorted(CORRECTION_LIBS)} 或目录内 .so 文件名")
        path = lib_dir / candidate
    if not path.is_file():
        raise ValidationError(f"修正库不存在: {path}")
    return path.resolve()


def _validate_diagnostic(payload: dict) -> tuple[str, list[dict]]:
    if not isinstance(payload, dict):
        raise DirectError("请求体必须是 JSON 对象")
    channel = payload.get("channel")
    if channel not in ("A", "B"):
        raise DirectError("channel 必须是 A 或 B")
    steps = payload.get("steps")
    if not isinstance(steps, list) or not steps:
        raise DirectError("steps 必须是非空数组")
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("action") not in (
                "tare", "convert", "load", "unload", "maps"):
            raise DirectError(
                f"steps[{i}].action 必须是 tare/convert/load/unload/maps")
        action = step["action"]
        if action in ("tare", "convert"):
            raw = step.get("raw_code")
            if not isinstance(raw, int) or isinstance(raw, bool):
                raise DirectError(f"steps[{i}].raw_code 必须是整数")
        if action == "load":
            if not isinstance(step.get("library"), str):
                raise DirectError(f"steps[{i}].library 必须是修正库名")
            delay = step.get("delay_ms", 0)
            if not isinstance(delay, int) or isinstance(delay, bool) or delay < 0:
                raise DirectError(f"steps[{i}].delay_ms 必须是非负整数")
    return channel, steps


def execute_diagnostic(payload: dict, worker_bin: Path, lib_dir: Path) -> dict:
    """执行一次性直载诊断脚本，返回逐步结果与结束时的映射快照。"""
    from .runner import ValidationError  # 复用 400 类异常语义
    try:
        channel, steps = _validate_diagnostic(payload)
    except DirectError as exc:
        raise ValidationError(str(exc)) from exc

    base_lib = lib_dir / f"libprobe_{channel.lower()}.so"
    if not base_lib.is_file():
        raise DirectError(f"通道 {channel} 的基座库不存在: {base_lib}")

    dw = start_direct_worker(worker_bin, channel, base_lib)
    results: list[dict] = []
    crashed_during_steps = False
    crash_detail: str | None = None
    try:
        for seq, step in enumerate(steps):
            action = step["action"]
            try:
                if action == "tare":
                    msg = dw.op("tare", step["raw_code"])
                elif action == "convert":
                    msg = dw.op("convert", step["raw_code"])
                elif action == "load":
                    corr = resolve_correction(lib_dir, step["library"])
                    msg = dw.load(str(corr), step.get("delay_ms", 0))
                elif action == "unload":
                    msg = dw.unload()
                else:
                    msg = dw.maps()
            except DirectError as exc:
                # worker 被信号终止（如递进库基数满 40 的库内 SIGFPE）：
                # 保留已完成步骤，按崩溃报告返回
                if dw.proc.poll() is not None and dw.proc.returncode < 0:
                    crashed_during_steps = True
                    crash_detail = str(exc)
                    break
                raise
            item = {"seq": seq, "action": action, **msg}
            results.append(item)
    finally:
        # worker 可能已被库内 SIGFPE 终止；close 对死进程是安全的
        returncode = dw.proc.poll()
        dw.close()
        if returncode is None:
            returncode = dw.proc.returncode

    crashed = crashed_during_steps or (
        returncode is not None and returncode < 0)
    report = {
        "mode": "direct",
        "channel": channel,
        "pid": dw.ready["pid"],
        "base_build_id": dw.ready["base_library"]["build_id"],
        "steps": results,
        "worker_returncode": returncode,
        "terminated_by_signal": -returncode if (returncode is not None
                                                and returncode < 0) else None,
        "status": "crashed" if crashed else "completed",
    }
    if crash_detail:
        report["crash_detail"] = crash_detail
    return report
