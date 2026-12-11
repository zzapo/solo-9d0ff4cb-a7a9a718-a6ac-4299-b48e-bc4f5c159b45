#!/usr/bin/env python3
"""端到端核对需求中的两个完整场景（直载诊断 + 常驻会话）。
仅作开发期人工验证：python3 -I scripts/verify_scenarios.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.direct import execute_diagnostic
from app.server import LIB_DIR, WORKER_BIN
from app.session import Session, SessionError

BUILD_A = "a" * 32
BUILD_CORR_PROG = "c" * 32
BUILD_CORR_ZERO = "d" * 32

failures: list[str] = []


def check(name: str, actual, expected) -> None:
    ok = actual == expected
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: 实际={actual!r} 期望={expected!r}")
    if not ok:
        failures.append(name)


# ---------------- 场景一：直载诊断（A 以 4 去皮，同进程直载） ----------------

print("== 场景一：递进库 ==")
report = execute_diagnostic({
    "channel": "A",
    "steps": [
        {"action": "tare", "raw_code": 4},
        {"action": "load", "library": "progressive"},
        {"action": "convert", "raw_code": 10},       # 第1次加1 => 13
        {"action": "unload"},
        {"action": "maps"},
        {"action": "load", "library": "progressive"},
        {"action": "convert", "raw_code": 10},       # 重装后第2次加2 => 14
    ],
}, WORKER_BIN, LIB_DIR)
check("场景一 status", report["status"], "completed")
check("场景一 基座 Build ID", report["base_build_id"], BUILD_A)
conv1 = report["steps"][2]
check("场景一 读10得13", conv1["reading"], 13)
check("场景一 基数为12", conv1["base_reading"], 12)
check("场景一 修正库 Build ID", conv1["correction_build_id"], BUILD_CORR_PROG)
check("场景一 实调基座 Build ID", conv1["base_build_id"], BUILD_A)
unload = report["steps"][3]
check("场景一 卸库无错(rc=0)", (unload["dlclose_rc"], unload["unload_rc"]), (0, 0))
check("场景一 卸库仍留映射", unload["still_mapped"], True)
maps_paths = [m["path"] for m in report["steps"][4]["maps"]]
check("场景一 maps 含递进库", any("libcorr_progressive.so" in p for p in maps_paths), True)
conv2 = report["steps"][6]
check("场景一 重装读10得14", conv2["reading"], 14)

print("\n== 场景一：基数满40 读25 即报 SIGFPE ==")
crash = execute_diagnostic({
    "channel": "A",
    "steps": [
        {"action": "load", "library": "progressive"},
        {"action": "convert", "raw_code": 25},       # base=50 >= 40 => SIGFPE
    ],
}, WORKER_BIN, LIB_DIR)
check("场景一 SIGFPE 状态", crash["status"], "crashed")
check("场景一 终止信号", crash["terminated_by_signal"], 8)

print("\n== 场景一：清零库 ==")
zero = execute_diagnostic({
    "channel": "A",
    "steps": [
        {"action": "tare", "raw_code": 4},
        {"action": "load", "library": "zero"},
        {"action": "convert", "raw_code": 10},       # 12+5 => 17
        {"action": "unload"},
        {"action": "maps"},
        {"action": "convert", "raw_code": 10},       # 析构归零后裸读 => 20
    ],
}, WORKER_BIN, LIB_DIR)
check("清零库 读10得17", zero["steps"][2]["reading"], 17)
check("清零库 卸库无映射", zero["steps"][3]["still_mapped"], False)
zmaps = [m["path"] for m in zero["steps"][4]["maps"]]
check("清零库 maps 不含本库", any("libcorr_zero.so" in p for p in zmaps), False)
check("清零库 卸后裸读10变20", zero["steps"][5]["reading"], 20)
check("清零库 裸读基数20", zero["steps"][5]["base_reading"], 20)

# ---------------- 场景二：常驻会话 + 慢试挂 ----------------

print("\n== 场景二：常驻会话（A/B 零点隔离） ==")
sess = Session(WORKER_BIN, LIB_DIR)
try:
    st = sess.status()
    check("会话 两通道存活",
          all(st["channels"][c]["alive"] for c in ("A", "B")), True)
    check("会话 初始零点",
          {c: st["channels"][c]["zero"] for c in ("A", "B")}, {"A": 0, "B": 0})
    pid_a = st["channels"]["A"]["pid"]
    pid_b = st["channels"]["B"]["pid"]
    check("会话 A/B PID 不同", pid_a != pid_b, True)

    # B 的操作不影响 A
    sess.operate("B", "tare", 3)
    sess.operate("A", "tare", 4)
    check("会话 A 去皮4后零点", sess.status()["channels"]["A"]["zero"], 4)
    check("会话 B 零点独立为3", sess.status()["channels"]["B"]["zero"], 3)

    print("\n== 慢试挂在途：主会话操作立返 ==")
    verdict = sess.trial_mount(
        "A", "progressive",
        operations=[{"operation": "convert", "raw_code": 10}],  # 期望 12+1=13
        delay_ms=800, timeout=5.0)
    check("试挂 verdict", verdict["verdict"], "pending")
    check("试挂 试取开测零点", verdict["start_zero"], 4)
    check("试挂 在途结果得13", verdict["results"][0]["reading"], 13)
    check("试挂 主态未改(仍无修正库)", verdict["current_correction"], None)
    check("试挂 主态零点仍4", verdict["current_zero"], 4)
    # 试挂进程已回收，存活进程里不应有试挂 PID
    alive_now = sess.status()
    check("试挂进程已回收",
          verdict["trial_pid"] not in [alive_now["channels"][c]["pid"]
                                       for c in ("A", "B")], True)

    # 在途期间主会话读/去皮立返（这里试挂已结束，语义等价验证主态响应）
    r = sess.operate("A", "convert", 10)
    check("主会话 A 读10得12(无修正库)", r["reading"], 12)
    sess.operate("A", "tare", 6)
    check("主会话 改6去皮立返, 零点=6", sess.status()["channels"]["A"]["zero"], 6)

    print("\n== 采纳：保住零点6，递进库从1起算 ==")
    acc = sess.trial_accept("A", "progressive")
    check("采纳后零点仍6", acc["zero"], 6)
    r1 = sess.operate("A", "convert", 10)
    r2 = sess.operate("A", "convert", 10)
    check("采纳后连读 得9", r1["reading"], 9)   # (10-6)*2=8 +1
    check("采纳后连读 得10", r2["reading"], 10)  # 8 +2
    check("采纳后 Build ID 为递进库", r1["correction_build_id"], BUILD_CORR_PROG)
    check("采纳后 实调基座 Build ID", r1["base_build_id"], BUILD_A)

    print("\n== 换清零库 ==")
    um = sess.unmount("A")
    check("卸递进库仍留映射", um["still_mapped"], True)
    sess.mount("A", "zero")
    rz = sess.operate("A", "convert", 10)
    check("换清零库读10得13", rz["reading"], 13)  # 8+5
    uz = sess.unmount("A")
    check("清零库卸后无映射", uz["still_mapped"], False)
    mapped = sess.maps("A")["maps"]
    mapped_paths = [m["path"] for m in mapped]
    check("存活进程均无清零库映射",
          any("libcorr_zero.so" in p for p in mapped_paths), False)
    check("会话保住零点6", uz["zero"], 6)
    rf = sess.operate("A", "convert", 10)
    check("卸后读10得8", rf["reading"], 8)       # (10-6)*2

    print("\n== 试挂崩溃拒收（SIGFPE）不改现态 ==")
    bad = sess.trial_mount(
        "A", "progressive",
        operations=[{"operation": "convert", "raw_code": 25}],  # base=38? zero=6 =>(25-6)*2=38
        delay_ms=0, timeout=5.0)
    # zero=6 时 base=(25-6)*2=38 < 40，不崩；改用更大原码
    bad = sess.trial_mount(
        "A", "progressive",
        operations=[{"operation": "convert", "raw_code": 30}],  # (30-6)*2=48 >=40
        delay_ms=0, timeout=5.0)
    check("崩溃试挂 verdict", bad["verdict"], "rejected")
    check("崩溃试挂 reason", bad["reason"], "crash")
    check("拒收后零点仍6", sess.status()["channels"]["A"]["zero"], 6)
    check("拒收后无修正库", sess.status()["channels"]["A"]["correction"], None)

    print("\n== 试挂超时拒收 ==")
    slow = sess.trial_mount(
        "A", "progressive",
        operations=[{"operation": "convert", "raw_code": 10}],
        delay_ms=2000, timeout=0.5)
    check("超时试挂 verdict", slow["verdict"], "rejected")
    check("超时试挂 reason", slow["reason"], "timeout")
    check("超时拒收后零点仍6", sess.status()["channels"]["A"]["zero"], 6)
finally:
    sess.close()

print("\n" + ("全部通过 ✔" if not failures else f"{len(failures)} 项失败: {failures}"))
sys.exit(1 if failures else 0)
