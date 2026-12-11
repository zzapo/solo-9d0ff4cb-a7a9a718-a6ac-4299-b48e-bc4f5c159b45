"""直载诊断、常驻会话与试挂的端到端测试。
直接运行：python3 -m unittest tests.test_session -v
"""
from __future__ import annotations

import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from app.direct import execute_diagnostic
from app.server import LIB_DIR, WORKER_BIN, TrialHandler
from app.session import Session

BUILD_A = "a" * 32
BUILD_B = "b" * 32
BUILD_PROG = "c" * 32
BUILD_ZERO = "d" * 32


class CorrectionArtifactsTest(unittest.TestCase):
    def test_correction_libs_are_elf_with_fixed_build_ids(self):
        from app.build_id import read_build_id
        elf_magic = b"\x7fELF"
        for fname, bid in (("libcorr_progressive.so", BUILD_PROG),
                           ("libcorr_zero.so", BUILD_ZERO)):
            path = LIB_DIR / fname
            self.assertTrue(path.is_file(), f"缺少交付物 {path}")
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(4), elf_magic)
            self.assertEqual(read_build_id(path), bid)


class DirectDiagnosticTest(unittest.TestCase):
    def test_progressive_tare4_first_read_13(self):
        report = execute_diagnostic({
            "channel": "A",
            "steps": [
                {"action": "tare", "raw_code": 4},
                {"action": "load", "library": "progressive"},
                {"action": "convert", "raw_code": 10},
            ],
        }, WORKER_BIN, LIB_DIR)
        self.assertEqual(report["status"], "completed")
        conv = report["steps"][2]
        self.assertEqual(conv["base_reading"], 12)
        self.assertEqual(conv["reading"], 13)
        self.assertEqual(conv["base_build_id"], BUILD_A)
        self.assertEqual(conv["correction_build_id"], BUILD_PROG)
        self.assertEqual(conv["function_build_id"], BUILD_PROG)

    def test_progressive_unload_keeps_mapping_reload_continues_counter(self):
        report = execute_diagnostic({
            "channel": "A",
            "steps": [
                {"action": "tare", "raw_code": 4},
                {"action": "load", "library": "progressive"},
                {"action": "convert", "raw_code": 10},
                {"action": "unload"},
                {"action": "maps"},
                {"action": "load", "library": "progressive"},
                {"action": "convert", "raw_code": 10},
            ],
        }, WORKER_BIN, LIB_DIR)
        self.assertEqual(report["steps"][2]["reading"], 13)
        unload = report["steps"][3]
        self.assertEqual((unload["unload_rc"], unload["dlclose_rc"]), (0, 0))
        self.assertTrue(unload["still_mapped"])  # 卸库无错仍留映射
        maps_paths = [m["path"] for m in report["steps"][4]["maps"]]
        self.assertTrue(any("libcorr_progressive.so" in p for p in maps_paths))
        self.assertEqual(report["steps"][6]["reading"], 14)  # k=2

    def test_base_reading_40_triggers_real_sigfpe_on_raw_25_report(self):
        # 无去皮：raw 25 => 基数 (25-0)*2 = 50 >= 40，读 25 即报
        report = execute_diagnostic({
            "channel": "A",
            "steps": [
                {"action": "load", "library": "progressive"},
                {"action": "convert", "raw_code": 25},
            ],
        }, WORKER_BIN, LIB_DIR)
        self.assertEqual(report["status"], "crashed")
        self.assertEqual(report["terminated_by_signal"], 8)  # SIGFPE
        self.assertEqual(report["worker_returncode"], -8)

    def test_base_reading_below_40_does_not_crash(self):
        # A 去皮 4：raw 23 => 基数 38，补 1 得 39
        report = execute_diagnostic({
            "channel": "A",
            "steps": [
                {"action": "tare", "raw_code": 4},
                {"action": "load", "library": "progressive"},
                {"action": "convert", "raw_code": 23},
            ],
        }, WORKER_BIN, LIB_DIR)
        self.assertEqual(report["status"], "completed")
        self.assertEqual(report["steps"][2]["reading"], 39)

    def test_zero_lib_add5_unload_unmaps_and_resets_base_zero(self):
        report = execute_diagnostic({
            "channel": "A",
            "steps": [
                {"action": "tare", "raw_code": 4},
                {"action": "load", "library": "zero"},
                {"action": "convert", "raw_code": 10},   # 12+5=17
                {"action": "unload"},
                {"action": "maps"},
                {"action": "convert", "raw_code": 10},   # 零点归0裸读=20
            ],
        }, WORKER_BIN, LIB_DIR)
        self.assertEqual(report["steps"][2]["reading"], 17)
        self.assertFalse(report["steps"][3]["still_mapped"])  # 卸后无映射
        maps_paths = [m["path"] for m in report["steps"][4]["maps"]]
        self.assertFalse(any("libcorr_zero.so" in p for p in maps_paths))
        bare = report["steps"][5]
        self.assertEqual(bare["reading"], 20)
        self.assertIsNone(bare["correction_build_id"])
        self.assertEqual(bare["function_build_id"], BUILD_A)

    def test_b_channel_uses_b_base_build_id(self):
        report = execute_diagnostic({
            "channel": "B",
            "steps": [{"action": "convert", "raw_code": 10}],
        }, WORKER_BIN, LIB_DIR)
        self.assertEqual(report["base_build_id"], BUILD_B)
        self.assertEqual(report["steps"][0]["reading"], 30)

    def test_invalid_payload_rejected(self):
        from app.runner import ValidationError
        with self.assertRaises(ValidationError):
            execute_diagnostic({"channel": "C", "steps": []}, WORKER_BIN, LIB_DIR)
        with self.assertRaises(ValidationError):
            execute_diagnostic({
                "channel": "A",
                "steps": [{"action": "convert", "raw_code": "x"}]},
                WORKER_BIN, LIB_DIR)


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.sess = Session(WORKER_BIN, LIB_DIR)

    def tearDown(self):
        self.sess.close()

    def test_session_keeps_isolated_zeros_and_reports_pids_maps(self):
        st = self.sess.status()
        self.assertTrue(all(st["channels"][c]["alive"] for c in ("A", "B")))
        self.assertNotEqual(st["channels"]["A"]["pid"],
                            st["channels"]["B"]["pid"])
        self.sess.operate("A", "tare", 4)
        self.sess.operate("B", "tare", 1)
        st = self.sess.status()
        self.assertEqual(st["channels"]["A"]["zero"], 4)
        self.assertEqual(st["channels"]["B"]["zero"], 1)
        # 映射库里含各自基座，且不含任何修正库
        self.assertTrue(any("libprobe_a.so" in p
                            for p in st["channels"]["A"]["mapped_libraries"]))
        self.assertFalse(any("libcorr" in p
                             for p in st["channels"]["A"]["mapped_libraries"]))

    def test_full_slow_trial_accept_and_switch_flow(self):
        # 前置：A 去皮 4
        self.sess.operate("A", "tare", 4)

        # 慢试挂递进库测 10（得 13）在途
        verdict = self.sess.trial_mount(
            "A", "progressive",
            operations=[{"operation": "convert", "raw_code": 10}],
            delay_ms=500, timeout=5.0)
        self.assertEqual(verdict["verdict"], "pending")
        self.assertEqual(verdict["start_zero"], 4)       # 试取开测零点
        self.assertEqual(verdict["results"][0]["reading"], 13)
        self.assertIsNone(verdict["current_correction"])  # 现态未改
        self.assertEqual(verdict["current_zero"], 4)

        # 在途时 A 读 10 得 12、改 6 去皮均立返
        self.assertEqual(self.sess.operate("A", "convert", 10)["reading"], 12)
        self.sess.operate("A", "tare", 6)
        self.assertEqual(self.sess.status()["channels"]["A"]["zero"], 6)

        # 采纳：保住零点 6，递进库从 1 起算
        acc = self.sess.trial_accept("A", "progressive")
        self.assertEqual(acc["zero"], 6)
        self.assertEqual(self.sess.operate("A", "convert", 10)["reading"], 9)
        self.assertEqual(self.sess.operate("A", "convert", 10)["reading"], 10)

        # 换清零库读 10 得 13
        um = self.sess.unmount("A")
        self.assertTrue(um["still_mapped"])  # 递进库自钉扎留映射
        self.sess.mount("A", "zero")
        self.assertEqual(self.sess.operate("A", "convert", 10)["reading"], 13)

        # 卸清零库：存活进程均无其映射，读 10 得 8
        uz = self.sess.unmount("A")
        self.assertFalse(uz["still_mapped"])
        maps_paths = [m["path"] for m in self.sess.maps("A")["maps"]]
        self.assertFalse(any("libcorr_zero.so" in p for p in maps_paths))
        self.assertEqual(uz["zero"], 6)                      # 零点保住
        self.assertEqual(self.sess.operate("A", "convert", 10)["reading"], 8)

    def test_trial_crash_is_rejected_and_reaped_without_state_change(self):
        self.sess.operate("A", "tare", 6)
        before = self.sess.status()["channels"]["A"]
        verdict = self.sess.trial_mount(
            "A", "progressive",
            operations=[{"operation": "convert", "raw_code": 30}],  # 基数48=>SIGFPE
            delay_ms=0, timeout=5.0)
        self.assertEqual(verdict["verdict"], "rejected")
        self.assertEqual(verdict["reason"], "crash")
        after = self.sess.status()["channels"]["A"]
        self.assertEqual(after["zero"], before["zero"])
        self.assertIsNone(after["correction"])
        self.assertTrue(after["alive"])  # 主 worker 存活

    def test_trial_timeout_is_rejected_without_state_change(self):
        self.sess.operate("A", "tare", 4)
        verdict = self.sess.trial_mount(
            "A", "progressive",
            operations=[{"operation": "convert", "raw_code": 10}],
            delay_ms=2000, timeout=0.4)
        self.assertEqual(verdict["verdict"], "rejected")
        self.assertEqual(verdict["reason"], "timeout")
        self.assertEqual(self.sess.status()["channels"]["A"]["zero"], 4)
        self.assertIsNone(self.sess.status()["channels"]["A"]["correction"])

    def test_trial_worker_pid_is_reaped(self):
        verdict = self.sess.trial_mount(
            "A", "zero",
            operations=[{"operation": "convert", "raw_code": 10}])
        trial_pid = verdict["trial_pid"]
        # 试挂结束后该 PID 不应等于任何存活通道 PID
        live = {self.sess.status()["channels"][c]["pid"] for c in ("A", "B")}
        self.assertNotIn(trial_pid, live)

    def test_mount_validation(self):
        from app.runner import ValidationError
        self.sess.mount("A", "zero")
        with self.assertRaises(ValidationError):
            self.sess.mount("A", "zero")  # 重复挂载
        with self.assertRaises(ValidationError):
            self.sess.mount("A", "../../etc/passwd")  # 路径穿越
        self.sess.unmount("A")
        with self.assertRaises(ValidationError):
            self.sess.unmount("A")  # 未挂卸库


class SessionHttpApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), TrialHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _req(self, method: str, path: str, body: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        payload = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, payload

    def test_healthz_lists_correction_build_ids(self):
        status, data = self._req("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(data["correction_libraries"]["progressive"]["build_id"],
                         BUILD_PROG)
        self.assertEqual(data["correction_libraries"]["zero"]["build_id"],
                         BUILD_ZERO)

    def test_session_lifecycle_and_trial_over_http(self):
        status, data = self._req("POST", "/api/sessions", {})
        self.assertEqual(status, 201)
        sid = data["session_id"]

        status, data = self._req("POST", f"/api/sessions/{sid}/ops",
                                 {"channel": "A", "operation": "tare",
                                  "raw_code": 4})
        self.assertEqual(status, 200)
        self.assertEqual(data["zero"], 4)

        # 慢试挂
        status, data = self._req("POST", f"/api/sessions/{sid}/trials",
                                 {"channel": "A", "library": "progressive",
                                  "operations": [{"operation": "convert",
                                                  "raw_code": 10}],
                                  "delay_ms": 300})
        self.assertEqual(status, 200)
        self.assertEqual(data["verdict"], "pending")
        self.assertEqual(data["results"][0]["reading"], 13)

        # 主态立返
        status, data = self._req("POST", f"/api/sessions/{sid}/ops",
                                 {"channel": "A", "operation": "tare",
                                  "raw_code": 6})
        self.assertEqual(status, 200)
        status, data = self._req("POST", f"/api/sessions/{sid}/accept",
                                 {"channel": "A", "library": "progressive"})
        self.assertEqual(status, 200)
        self.assertEqual(data["zero"], 6)

        status, data = self._req("GET", f"/api/sessions/{sid}")
        self.assertEqual(status, 200)
        self.assertEqual(data["channels"]["A"]["correction"], "progressive")
        self.assertTrue(data["channels"]["A"]["alive"])

        status, data = self._req("DELETE", f"/api/sessions/{sid}")
        self.assertEqual(status, 200)
        self.assertTrue(data["closed"])
        status, _ = self._req("GET", f"/api/sessions/{sid}")
        self.assertEqual(status, 404)

    def test_diagnostic_endpoint_reports_sigfpe(self):
        status, data = self._req("POST", "/api/diagnostic", {
            "channel": "A",
            "steps": [
                {"action": "load", "library": "progressive"},
                {"action": "convert", "raw_code": 25},
            ],
        })
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "crashed")
        self.assertEqual(data["terminated_by_signal"], 8)

    def test_original_runs_api_still_works(self):
        status, data = self._req("POST", "/api/runs", {
            "mode": "isolated", "load_order": ["A", "B"],
            "operations": [
                {"channel": "A", "operation": "convert", "raw_code": 10},
                {"channel": "B", "operation": "convert", "raw_code": 10},
            ],
        })
        self.assertEqual(status, 200)
        self.assertEqual([o["reading"] for o in data["operations"]], [20, 30])

    def test_diagnostic_and_mount_validation_return_400(self):
        # 直载诊断非法载荷
        status, data = self._req("POST", "/api/diagnostic",
                                 {"channel": "C", "steps": []})
        self.assertEqual(status, 400)
        self.assertIn("error", data)
        # 会话挂载路径穿越
        status, created = self._req("POST", "/api/sessions", {})
        self.assertEqual(status, 201)
        sid = created["session_id"]
        status, data = self._req("POST", f"/api/sessions/{sid}/mount",
                                 {"channel": "A", "library": "../../etc/passwd"})
        self.assertEqual(status, 400)
        self.assertIn("error", data)
        status, _ = self._req("DELETE", f"/api/sessions/{sid}")
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
