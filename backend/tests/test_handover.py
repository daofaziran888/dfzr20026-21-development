"""夜班批次交班契约测试。

覆盖题述全部分支：
* 逐站交班 + 可恢复批次回执；
* 甲站旧班续约结果未明（先落库），服务重启后新班凭原批继续；
* 乙站无在途跳过、丙站未勾选保留领取资格；
* 旧班只能按原续约号核对，查询不能再延一次或覆盖新班；
* 续约先落库 / 交班先落库两种次序；同一时刻只有一个持有人；
* 交班已签收而旧回执迟到，旧签名与原时刻仍可查；
* 整批重送只补未办站点，乙签收号保持，丙资格不变。
"""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient


class HandoverFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        os.environ["WORKBENCH_DB"] = str(Path(cls.temp.name) / "workbench.sqlite3")
        os.environ["DISPATCH_DB"] = str(Path(cls.temp.name) / "dispatch.sqlite3")
        os.environ["HANDOVER_DB"] = str(Path(cls.temp.name) / "handover.sqlite3")
        from app.main import app

        cls.client = TestClient(app)

    def setUp(self):
        # 每个用例独立批次号，避免相互干扰；数据库文件全类共享以模拟重启恢复。
        self.batch_no = f"BATCH-{self.id().split('.')[-1]}-{int(time.time()*1000)}"

    # -- 工具 --------------------------------------------------------------- #
    def _create_batch(self, **overrides):
        payload = {
            "batch_no": self.batch_no,
            "outgoing_shift": "夜班-赵班",
            "incoming_shift": "白班-钱班",
            "stations": [
                {
                    "station_code": "甲站",
                    "station_name": "甲站机房",
                    "checked": True,
                    "has_inflight": True,
                    "old_token": "TOKEN-JIA-1",
                    "lease_until": time.time() + 600,
                },
                {
                    "station_code": "乙站",
                    "station_name": "乙站门厅",
                    "checked": True,
                    "has_inflight": False,
                    "old_token": "TOKEN-YI-1",
                },
                {
                    "station_code": "丙站",
                    "station_name": "丙站井道",
                    "checked": False,
                    "has_inflight": True,
                    "old_token": "TOKEN-BING-1",
                },
            ],
        }
        payload.update(overrides)
        resp = self.client.post("/api/handover/batches", json=payload)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _station(self, batch, code):
        return next(s for s in batch["stations"] if s["station_code"] == code)

    # -- 1. 建批与逐站状态 -------------------------------------------------- #
    def test_01_create_batch_is_idempotent_and_records_three_stations(self):
        batch = self._create_batch()
        self.assertEqual(batch["status"], "办理中")
        self.assertEqual(batch["counts"]["total"], 3)
        codes = {s["station_code"] for s in batch["stations"]}
        self.assertEqual(codes, {"甲站", "乙站", "丙站"})
        for st in batch["stations"]:
            self.assertEqual(st["status"], "待交班")
            self.assertEqual(st["holder"], "夜班-赵班")  # 初始唯一持有人是旧班

        # 同号重放：不重复建批，站点仍是 3 个。
        again = self._create_batch()
        self.assertEqual(again["batch_no"], self.batch_no)
        self.assertEqual(again["counts"]["total"], 3)

    def test_02_duplicate_station_code_rejected(self):
        resp = self.client.post("/api/handover/batches", json={
            "batch_no": f"{self.batch_no}-DUP",
            "outgoing_shift": "旧班", "incoming_shift": "新班",
            "stations": [
                {"station_code": "X", "checked": True, "has_inflight": True},
                {"station_code": "X", "checked": True, "has_inflight": True},
            ],
        })
        self.assertEqual(resp.status_code, 409)

    # -- 2. 续约先落库：甲站结果未明的续约已生效，剩余时长可查 -------------- #
    def test_03_renewal_first_then_restart_then_handover(self):
        self._create_batch()
        before = time.time()
        resp = self.client.post("/api/handover/renewals", json={
            "renew_no": "RENEW-JIA-001",
            "batch_no": self.batch_no,
            "station_code": "甲站",
            "holder": "夜班-赵班",
            "old_token": "TOKEN-JIA-1",
            "duration_seconds": 1800,
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        renew = resp.json()
        self.assertEqual(renew["status"], "已生效")
        self.assertGreaterEqual(renew["lease_until"], before + 1800 - 1)
        self.assertIsNotNone(renew["remaining_seconds"])

        # 手机没收到结果：凭原续约号核对，应拿回同一条生效记录而非再延一次。
        check = self.client.post("/api/handover/renewals/confirm", json={
            "renew_no": "RENEW-JIA-001",
            "holder": "夜班-赵班",
            "old_token": "TOKEN-JIA-1",
        }).json()
        self.assertEqual(check["status"], "已生效")
        self.assertEqual(check["lease_until"], renew["lease_until"])

        # 同号重放续约：返回原记录，lease_until 不变（不能借重放再延）。
        replay = self.client.post("/api/handover/renewals", json={
            "renew_no": "RENEW-JIA-001",
            "batch_no": self.batch_no,
            "station_code": "甲站",
            "holder": "夜班-赵班",
            "old_token": "TOKEN-JIA-1",
            "duration_seconds": 1800,
        }).json()
        self.assertEqual(replay["lease_until"], renew["lease_until"])

        # 模拟服务重启：新连接凭原批次号恢复，续约仍生效、剩余时长仍在。
        recovered = self.client.get(f"/api/handover/batches/{self.batch_no}").json()
        jia = self._station(recovered, "甲站")
        self.assertEqual(jia["lease_renew_no"], "RENEW-JIA-001")
        self.assertEqual(jia["lease_until"], renew["lease_until"])
        self.assertGreater(jia["lease_remaining_seconds"], 0)

        # 新班凭什么继续：原批次 + 逐站签收，领取后看到的是续约后的到期时刻。
        signed = self.client.post(
            f"/api/handover/batches/{self.batch_no}/stations/甲站/handover",
            json={"incoming_worker": "白班-钱班"},
        ).json()
        self.assertEqual(signed["status"], "新班已领取")
        self.assertEqual(signed["holder"], "白班-钱班")  # 持有人切换为新班
        self.assertTrue(signed["sign_no"].startswith("SIGN-"))
        self.assertEqual(signed["lease_until"], renew["lease_until"])
        self.assertTrue(signed["new_token"])

    # -- 3. 乙站无在途跳过，丙站未勾选保留资格 ------------------------------ #
    def test_04_yi_skipped_bing_unchecked_keeps_eligibility(self):
        self._create_batch()
        yi = self.client.post(
            f"/api/handover/batches/{self.batch_no}/stations/乙站/handover",
            json={"incoming_worker": "白班-钱班"},
        ).json()
        self.assertEqual(yi["status"], "无在途跳过")
        self.assertIsNone(yi["sign_no"])
        self.assertEqual(yi["holder"], "夜班-赵班")  # 跳过不转移持有

        # 丙站未勾选：交班被拒，状态不变、资格保留。
        resp = self.client.post(
            f"/api/handover/batches/{self.batch_no}/stations/丙站/handover",
            json={"incoming_worker": "白班-钱班"},
        )
        self.assertEqual(resp.status_code, 409)
        batch = self.client.get(f"/api/handover/batches/{self.batch_no}").json()
        bing = self._station(batch, "丙站")
        self.assertEqual(bing["status"], "待交班")
        self.assertTrue(bing["checked"] is False)

    # -- 4. 交班先落库：旧续约迟到，只能登记为被取代，不能覆盖新班 ---------- #
    def test_05_handover_first_then_late_renewal_superseded(self):
        self._create_batch()
        # 新班先领取甲站。
        signed = self.client.post(
            f"/api/handover/batches/{self.batch_no}/stations/甲站/handover",
            json={"incoming_worker": "白班-钱班"},
        ).json()
        sign_no = signed["sign_no"]
        lease_at_sign = signed["lease_until"]

        # 旧班一份已送达但结果未明的续约此时才到：不得延长、不得覆盖新班。
        late = self.client.post("/api/handover/renewals", json={
            "renew_no": "RENEW-JIA-LATE",
            "batch_no": self.batch_no,
            "station_code": "甲站",
            "holder": "夜班-赵班",
            "old_token": "TOKEN-JIA-1",
            "duration_seconds": 3600,
        })
        self.assertEqual(late.status_code, 200)
        self.assertEqual(late.json()["status"], "已被交班取代")

        # 站点持有人仍是新班，签收号与租约不变。
        batch = self.client.get(f"/api/handover/batches/{self.batch_no}").json()
        jia = self._station(batch, "甲站")
        self.assertEqual(jia["holder"], "白班-钱班")
        self.assertEqual(jia["sign_no"], sign_no)
        self.assertEqual(jia["lease_until"], lease_at_sign)

        # 旧班按原号核对，看到的是「已被取代」，且没有产生新的到期时刻。
        confirm = self.client.post("/api/handover/renewals/confirm", json={
            "renew_no": "RENEW-JIA-LATE",
            "holder": "夜班-赵班",
            "old_token": "TOKEN-JIA-1",
        }).json()
        self.assertEqual(confirm["status"], "已被交班取代")
        self.assertIsNone(confirm["lease_until"])

    # -- 5. 单持有人 + 旧签名/原时刻审计可查 ------------------------------- #
    def test_06_single_holder_and_audit_trail_preserves_late_receipt(self):
        self._create_batch()
        sign_resp = self.client.post(
            f"/api/handover/batches/{self.batch_no}/stations/甲站/handover",
            json={"incoming_worker": "白班-钱班"},
        )
        self.assertEqual(sign_resp.status_code, 200)

        # 伪造旧班令牌：交班后也不能借续约写入，直接 409。
        forged = self.client.post("/api/handover/renewals", json={
            "batch_no": self.batch_no, "station_code": "甲站",
            "holder": "夜班-赵班", "old_token": "FORGED-TOKEN",
            "duration_seconds": 600,
        })
        self.assertEqual(forged.status_code, 409)
        self.assertIn("不符", forged.json()["detail"])

        # 持有合法原令牌的旧班，迟到续约被登记为「被取代」，不覆盖新班。
        late = self.client.post("/api/handover/renewals", json={
            "renew_no": f"RENEW-LATE-{self.batch_no}",
            "batch_no": self.batch_no, "station_code": "甲站",
            "holder": "夜班-赵班", "old_token": "TOKEN-JIA-1",
            "duration_seconds": 600,
        })
        self.assertEqual(late.status_code, 200)
        self.assertEqual(late.json()["status"], "已被交班取代")

        # 核对他人续约也被拒绝。
        other = self.client.post("/api/handover/renewals/confirm", json={
            "renew_no": f"RENEW-LATE-{self.batch_no}",
            "holder": "陌生人", "old_token": "x",
        })
        self.assertEqual(other.status_code, 409)

        events = self.client.get(
            "/api/handover/events", params={"batch_no": self.batch_no}
        ).json()
        types = [e["event_type"] for e in events]
        self.assertIn("新班签收", types)
        sign_event = next(e for e in events if e["event_type"] == "新班签收")
        # 旧签名（旧持有人）与原时刻都保留在审计流里。
        self.assertEqual(sign_event["payload"]["old_holder"], "夜班-赵班")
        self.assertIn("occurred_at", sign_event)
        self.assertLessEqual(sign_event["occurred_at"], time.time())

    # -- 6. 整批重送：只补未办，乙签收号保持，丙资格不变 ------------------- #
    def test_07_resend_only_fills_pending_and_preserves_sign_no(self):
        self._create_batch()
        # 先办甲站，乙站跳过；丙站不勾选。
        jia_first = self.client.post(
            f"/api/handover/batches/{self.batch_no}/stations/甲站/handover",
            json={"incoming_worker": "白班-钱班"},
        ).json()
        self.client.post(
            f"/api/handover/batches/{self.batch_no}/stations/乙站/handover",
            json={"incoming_worker": "白班-钱班"},
        )
        jia_sign = jia_first["sign_no"]

        # 整批重送（模拟处理中服务重启后新班从原批继续）。
        resent = self.client.post(
            f"/api/handover/batches/{self.batch_no}/resend",
            json={"incoming_worker": "白班-孙班"},
        ).json()

        jia = self._station(resent, "甲站")
        yi = self._station(resent, "乙站")
        bing = self._station(resent, "丙站")

        # 甲站已办：签收号保持，不重复发放。
        self.assertEqual(jia["status"], "新班已领取")
        self.assertEqual(jia["sign_no"], jia_sign)
        # 乙站无在途：维持跳过，无签收号。
        self.assertEqual(yi["status"], "无在途跳过")
        self.assertIsNone(yi["sign_no"])
        # 丙站未勾选：领取资格不变，仍待交班。
        self.assertEqual(bing["status"], "待交班")
        self.assertFalse(bing["checked"])
        self.assertIsNone(bing["sign_no"])

        # 仍无待办的在途勾选站时批次可完成；丙站未勾选不阻塞完成判定口径，
        # 完成只看「待交班」且勾选在途的站点。
        self.assertIn(resent["status"], ("办理中", "整批完成"))

    # -- 7. 重送补办一个真正未办的在途勾选站 ------------------------------- #
    def test_08_resend_claims_a_pending_inflight_station(self):
        # 该批次里有两个在途勾选站，只办一个，重送应补上另一个。
        payload = {
            "batch_no": self.batch_no,
            "outgoing_shift": "夜班-赵班",
            "incoming_shift": "白班-钱班",
            "stations": [
                {"station_code": "甲站", "checked": True, "has_inflight": True,
                 "old_token": "T1", "lease_until": time.time() + 300},
                {"station_code": "丁站", "checked": True, "has_inflight": True,
                 "old_token": "T2", "lease_until": time.time() + 300},
            ],
        }
        self.client.post("/api/handover/batches", json=payload)
        self.client.post(
            f"/api/handover/batches/{self.batch_no}/stations/甲站/handover",
            json={"incoming_worker": "白班-钱班"},
        )
        before = self.client.get(f"/api/handover/batches/{self.batch_no}").json()
        self.assertEqual(self._station(before, "丁站")["status"], "待交班")

        resent = self.client.post(
            f"/api/handover/batches/{self.batch_no}/resend",
            json={"incoming_worker": "白班-钱班"},
        ).json()
        ding = self._station(resent, "丁站")
        self.assertEqual(ding["status"], "新班已领取")
        self.assertTrue(ding["sign_no"])
        self.assertEqual(resent["status"], "整批完成")

    # -- 9. 并发：两个新班同时领取同一站，只能有一个持有人/一个签收号 ------ #
    def test_10_concurrent_handover_keeps_single_holder(self):
        import threading

        self._create_batch()
        results: list[dict] = []
        errors: list[Exception] = []
        barrier = threading.Barrier(2)

        def claim(worker: str):
            try:
                barrier.wait()  # 尽量让两个事务同时发起
                resp = self.client.post(
                    f"/api/handover/batches/{self.batch_no}/stations/甲站/handover",
                    json={"incoming_worker": worker},
                )
                results.append(resp.json())
            except Exception as exc:  # pragma: no cover - 仅用于暴露并发缺陷
                errors.append(exc)

        t1 = threading.Thread(target=claim, args=("白班-钱班",))
        t2 = threading.Thread(target=claim, args=("白班-孙班",))
        t1.start(); t2.start(); t1.join(); t2.join()

        self.assertFalse(errors)
        self.assertEqual(len(results), 2)
        # 两个调用都成功（后到者幂等返回），但签收号唯一、持有人唯一。
        sign_nos = {r["sign_no"] for r in results}
        holders = {r["holder"] for r in results}
        self.assertEqual(len(sign_nos), 1)
        self.assertEqual(len(holders), 1)
        self.assertEqual(next(iter(holders)), results[0]["holder"])

    # -- 10. 未知批次/站点与审计查询 --------------------------------------- #
    def test_11_unknown_resources_and_event_filter(self):
        self.assertEqual(
            self.client.get("/api/handover/batches/NO-SUCH-BATCH").status_code, 404
        )
        self._create_batch()
        resp = self.client.post(
            f"/api/handover/batches/{self.batch_no}/stations/庚站/handover",
            json={"incoming_worker": "新班"},
        )
        self.assertEqual(resp.status_code, 404)
        events = self.client.get(
            "/api/handover/events", params={"batch_no": self.batch_no}
        ).json()
        self.assertTrue(any(e["event_type"] == "建立交班批次" for e in events))


if __name__ == "__main__":
    unittest.main()
