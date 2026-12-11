"""常驻会话：每个会话为 A、B 各维持一个长驻 direct worker 进程，
零点与会话同生命周期；支持在线挂/卸修正库与“试挂”（独立进程试测，
超时或崩溃拒收回收、不改现态）。

关键语义（见 README/需求）：
  - 会话隔离：A、B 零点各自维护、互不影响，可查存活 PID 与映射库；
  - 去皮：下发基座 probe_tare，并把零点记入会话；
  - 挂修正库：在长驻 worker 内 dlopen，换算改走修正库，换算返回
    实调基座 Build ID 与修正库 Build ID；
  - 卸修正库：dlclose 后清零库析构会把基座零点归 0，服务层随即把
    会话维护的零点重新下发（re-tare），因此会话语义下零点“保住”；
  - 试挂：以独立一次性 worker 复刻当前挂载状态，试取开测零点；
    采纳 = 在主 worker 重放挂载（递进库计数从 1 起算），
    超时/崩溃 = 杀死试挂进程并回收，主会话零点、映射完全不变。
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .direct import (
    CORRECTION_LIBS,
    DirectWorker,
    resolve_correction,
    start_direct_worker,
)
from .runner import ValidationError, WorkerError

# 试挂默认/上限超时（秒）
DEFAULT_TRIAL_TIMEOUT = 5.0
MAX_TRIAL_TIMEOUT = 30.0


class SessionError(WorkerError):
    """常驻会话执行失败。"""


@dataclass
class ChannelSession:
    channel: str
    worker: DirectWorker
    lock: threading.RLock = field(default_factory=threading.RLock)
    zero: int = 0                       # 会话维护的零点（去皮原码）
    correction: str | None = None       # 当前挂载的修正库白名单名
    correction_build_id: str | None = None
    correction_path: str | None = None

    def reassert_zero(self) -> None:
        """卸库可能触发清零库析构把基座零点归 0，这里重新下发会话零点。"""
        self.worker.op("tare", self.zero)


class Session:
    def __init__(self, worker_bin: Path, lib_dir: Path) -> None:
        self.session_id = uuid.uuid4().hex
        self.worker_bin = worker_bin
        self.lib_dir = lib_dir
        self.created = True
        self.channels: dict[str, ChannelSession] = {}
        for ch in ("A", "B"):
            base = lib_dir / f"libprobe_{ch.lower()}.so"
            if not base.is_file():
                raise SessionError(f"通道 {ch} 的基座库不存在: {base}")
            dw = start_direct_worker(worker_bin, ch, base)
            self.channels[ch] = ChannelSession(channel=ch, worker=dw)
        self.closed = False

    # ---------- 基础操作 ----------

    def _alive(self, cs: ChannelSession) -> bool:
        return cs.worker.proc.poll() is None

    def operate(self, channel: str, operation: str, raw_code: int) -> dict:
        cs = self._check(channel)
        with cs.lock:
            if operation == "tare":
                msg = cs.worker.op("tare", raw_code)
                cs.zero = raw_code  # 会话保住零点
            else:
                msg = cs.worker.op("convert", raw_code)
            msg["zero"] = cs.zero
            return msg

    def maps(self, channel: str) -> dict:
        cs = self._check(channel)
        with cs.lock:
            msg = cs.worker.maps()
            msg["alive"] = self._alive(cs)
            msg["zero"] = cs.zero
            msg["correction"] = cs.correction
            return msg

    def status(self) -> dict:
        channels = {}
        for ch, cs in self.channels.items():
            with cs.lock:
                maps = cs.worker.maps()
                channels[ch] = {
                    "pid": cs.worker.proc.pid,
                    "alive": self._alive(cs),
                    "zero": cs.zero,
                    "base_build_id": cs.worker.ready["base_library"]["build_id"],
                    "correction": cs.correction,
                    "correction_build_id": cs.correction_build_id,
                    "mapped_libraries": [m["path"] for m in maps["maps"]],
                }
        return {"session_id": self.session_id, "status": "ok", "channels": channels}

    # ---------- 修正库挂/卸 ----------

    def mount(self, channel: str, library: str, delay_ms: int = 0) -> dict:
        cs = self._check(channel)
        with cs.lock:
            if cs.correction is not None:
                raise ValidationError(
                    f"通道 {channel} 已挂修正库 {cs.correction}，请先卸载")
            path = resolve_correction(self.lib_dir, library)
            msg = cs.worker.load(str(path), delay_ms)
            cs.correction = library
            cs.correction_path = str(path)
            cs.correction_build_id = msg["build_id"]
            return {"event": "mount", "channel": channel, "library": library,
                    "path": str(path), "build_id": msg["build_id"],
                    "pid": cs.worker.proc.pid, "zero": cs.zero}

    def unmount(self, channel: str) -> dict:
        cs = self._check(channel)
        with cs.lock:
            if cs.correction is None:
                raise ValidationError(f"通道 {channel} 当前未挂修正库")
            msg = cs.worker.unload()
            dropped = cs.correction
            dropped_path = cs.correction_path
            cs.correction = None
            cs.correction_path = None
            cs.correction_build_id = None
            # 清零库析构已把基座零点归 0；会话把维护中的零点重新下发
            cs.reassert_zero()
            maps = cs.worker.maps()
            return {
                "event": "unmount", "channel": channel, "library": dropped,
                "path": dropped_path,
                "still_mapped": msg["still_mapped"],
                "mapped_after": [m["path"] for m in maps["maps"]],
                "zero": cs.zero,  # 会话保住的零点
                "pid": cs.worker.proc.pid,
            }

    # ---------- 试挂 ----------

    def trial_mount(self, channel: str, library: str, operations: list[dict],
                    delay_ms: int = 0, timeout: float = DEFAULT_TRIAL_TIMEOUT) -> dict:
        """在独立一次性 worker 上试挂并试测；任何失败都不触碰主会话。"""
        cs = self._check(channel)
        if not isinstance(operations, list) or not operations:
            raise ValidationError("operations 必须是非空数组")
        for i, op in enumerate(operations):
            if (not isinstance(op, dict)
                    or op.get("operation") not in ("tare", "convert")
                    or not isinstance(op.get("raw_code"), int)
                    or isinstance(op.get("raw_code"), bool)):
                raise ValidationError(
                    f"operations[{i}] 须为 tare/convert 且 raw_code 为整数")
        timeout = min(float(timeout), MAX_TRIAL_TIMEOUT)

        with cs.lock:
            start_zero = cs.zero          # 试取开测零点
            base = self.lib_dir / f"libprobe_{channel.lower()}.so"
            corr = resolve_correction(self.lib_dir, library)

        trial = start_direct_worker(self.worker_bin, channel, base)
        trial_pid = trial.proc.pid
        verdict: dict
        try:
            # 复刻开测零点（独立进程，不影响主 worker）
            trial.op("tare", start_zero)
            trial.load(str(corr), delay_ms)
            trial_results = []
            timed_out = False
            for i, op in enumerate(operations):
                try:
                    msg = trial.op(op["operation"], op["raw_code"], timeout=timeout)
                except Exception as exc:  # 超时/崩溃都走拒收
                    timed_out = True
                    verdict = {
                        "verdict": "rejected",
                        "reason": "timeout" if "超时" in str(exc) else "crash",
                        "detail": str(exc),
                        "completed_steps": trial_results,
                    }
                    break
                trial_results.append({"seq": i, **msg})
            else:
                maps = trial.maps()
                verdict = {
                    "verdict": "pending",
                    "reason": None,
                    "trial_zero": start_zero,
                    "results": trial_results,
                    "trial_maps": [m["path"] for m in maps["maps"]],
                }
        finally:
            # 无论结果如何，试挂进程都被回收；主会话状态原封不动
            trial.close()

        verdict.update({
            "session_id": self.session_id,
            "channel": channel,
            "library": library,
            "trial_pid": trial_pid,
            "start_zero": start_zero,
            "current_zero": cs.zero,
            "current_correction": cs.correction,
        })
        return verdict

    def trial_accept(self, channel: str, library: str,
                     delay_ms: int = 0) -> dict:
        """采纳试挂：在主 worker 正式挂载（计数等修正库状态从全新装载起算）。"""
        cs = self._check(channel)
        with cs.lock:
            if cs.correction is not None:
                raise ValidationError(
                    f"通道 {channel} 已挂修正库 {cs.correction}，请先卸载")
            path = resolve_correction(self.lib_dir, library)
            msg = cs.worker.load(str(path), delay_ms)
            cs.correction = library
            cs.correction_path = str(path)
            cs.correction_build_id = msg["build_id"]
            # 主 worker 零点与会话零点保持一致，不重新去皮
            return {"event": "trial_accepted", "channel": channel,
                    "library": library, "build_id": msg["build_id"],
                    "pid": cs.worker.proc.pid, "zero": cs.zero}

    # ---------- 生命周期 ----------

    def _check(self, channel: str) -> ChannelSession:
        if self.closed:
            raise SessionError("会话已关闭")
        if channel not in self.channels:
            raise ValidationError("channel 必须是 A 或 B")
        cs = self.channels[channel]
        if not self._alive(cs):
            raise SessionError(
                f"通道 {channel} 的常驻 worker 已终止（pid={cs.worker.proc.pid}）")
        return cs

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for cs in self.channels.values():
            cs.worker.close()


class SessionRegistry:
    """进程内会话表（线程安全）。"""

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self, worker_bin: Path, lib_dir: Path) -> Session:
        sess = Session(worker_bin, lib_dir)
        with self._lock:
            self._sessions[sess.session_id] = sess
        return sess

    def get(self, session_id: str) -> Session:
        with self._lock:
            sess = self._sessions.get(session_id)
        if sess is None:
            raise ValidationError(f"会话不存在或已关闭: {session_id}")
        if sess.closed:
            raise ValidationError(f"会话已关闭: {session_id}")
        return sess

    def drop(self, session_id: str) -> None:
        with self._lock:
            sess = self._sessions.pop(session_id, None)
        if sess:
            sess.close()

    def all(self) -> list[Session]:
        with self._lock:
            return list(self._sessions.values())
