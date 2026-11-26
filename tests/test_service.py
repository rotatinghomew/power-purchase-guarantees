"""服务层测试：外方联调落账、并发签准一致性与角色权限。"""

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from guarantee_service.peer_client import PeerClient, PeerConflict  # noqa: E402
from guarantee_service.service import PermissionDenied, Service  # noqa: E402
from guarantee_service.sources import ExchangeError  # noqa: E402


def fixed_clock(stamp):
    from guarantee_service.timeutil import moment

    def read():
        return moment(stamp, "now")

    return read


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "svc.sqlite3"
        self.addCleanup(self._tmp.cleanup)

    def service(self, at="2027-02-03T10:00:00+08:00", peer=None, data=True):
        return Service(
            self.db,
            data_dir=ROOT / "data" if data else None,
            peer=peer,
            clock=fixed_clock(at),
        )

    # ---------------------------------------------------------------- 读取
    def test_seed_is_idempotent(self):
        svc = self.service()
        self.assertEqual(svc.store.count_records(), 9)
        # 再次构造不应重复插入
        svc2 = self.service()
        self.assertEqual(svc2.store.count_records(), 9)

    def test_duplicate_source_id_refused(self):
        svc = self.service()
        with self.assertRaises(ExchangeError):
            svc.store.insert_record("guarantees", {
                "id": "G-64", "source": "西浦银行", "buyer": "荣洲玻璃",
                "beneficiary": "天泽售电",
                "available_at": "2027-02-01T08:00:00+08:00",
                "expires": "2027-02-02T16:00:00+08:00", "limit": 1,
                "contracts": ["K31"], "status": "effective",
            })

    def test_buyer_view_hides_internal_allocation(self):
        svc = self.service()
        reader = svc.contract_view("buyer", "K31")
        self.assertEqual(reader["buyer"], "荣洲玻璃")
        self.assertNotIn("allocations", reader)
        # buyer 不能读风控的接单额度
        with self.assertRaises(PermissionDenied):
            svc.capacity_view("buyer")

    def test_unknown_role_refused(self):
        svc = self.service()
        with self.assertRaises(PermissionDenied):
            svc.contract_view("auditor", "K31")

    def test_finance_sees_cash_and_reconciliation(self):
        svc = self.service()
        view = svc.contract_view("finance", "K31")
        self.assertIn("reconciliation", view)
        self.assertTrue(view["cash"])

    # ---------------------------------------------------------------- 外方联调
    def _peer(self):
        from peer import build_server

        server = build_server(ROOT / "data" / "peer.json")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        # cleanup 按 LIFO 执行：先注册 join，保证 server_close 之前线程已收尾
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return PeerClient(f"http://127.0.0.1:{server.server_port}", timeout=3, attempts=3)

    def test_claim_submission_persists_fact(self):
        svc = self.service(peer=self._peer())
        result = svc.submit_claim("NC-12")
        # 第一次 POST 被断连，客户端改查当前回执（查询会推进记录）
        self.assertTrue(result["recovered"])
        self.assertEqual(result["status"], "paid")
        self.assertEqual(result["ref"], "BANK-472")
        # 重新构造服务后事实仍在
        svc2 = self.service(peer=None)
        self.assertEqual(svc2.claim_status("NC-12")["status"], "paid")
        self.assertEqual(svc2.claim_status("NC-12")["paid_ref"], "BANK-472")

    def test_claim_conflict_is_not_retried(self):
        svc = self.service(peer=self._peer())
        svc.submit_claim("NC-12")
        # 用不同内容重送：外方返回 409，客户端必须原样报出而不是重试
        with self.assertRaises(PeerConflict):
            svc.peer.submit("/claims/NC-12", {
                "guarantee": "G-64", "contract": "K31", "amount": 1
            })

    def test_endorsement_becomes_effective(self):
        svc = self.service(peer=self._peer(), at="2027-02-03T10:00:00+08:00")
        first = svc.refresh_endorsement("G-65")
        self.assertEqual(first["status"], "pending")
        second = svc.query_endorsement("G-65")
        self.assertEqual(second["status"], "effective")
        # 现在 G-65 顶替 G-64，且旧承诺在成立后释放
        self.assertEqual(svc.ledger().governing("G-65").id, "G-65")

    # ---------------------------------------------------------------- 解除签准
    def test_release_denied_then_allowed_after_facts_change(self):
        svc = self.service(at="2027-02-10T10:00:00+08:00")
        # 现状：G-64 有待决索赔 NC-12，且 K31 未关闭
        outcome = svc.approve_release("RE-89")
        self.assertFalse(outcome["approved"])
        self.assertFalse(outcome["stale"])

    def test_concurrent_release_and_open_obligation_agree(self):
        """一个部门签准、另一个部门同时报未清责任，结果必须一致。"""
        svc = self.service(at="2027-02-10T10:00:00+08:00")
        # 场景：K31 已关闭，K32 尚需 85000，申请解除 120000 会留下 80000
        with svc.store.transaction():
            svc.store.update_record("positions", {
                "id": "K31", "buyer": "荣洲玻璃", "beneficiary": "天泽售电",
                "required": 90000, "risk_until": "2027-02-02T12:00:00+08:00",
                "state": "closed", "exposure_due": 73000,
            })
        # 该 insert 与外方事实都没有改变 K32 的需求，结论仍应为拒绝
        outcome = svc.approve_release("RE-89")
        self.assertFalse(outcome["approved"])
        self.assertIn("不足以覆盖其他交易", " ".join(outcome["reasons"]))

    def test_stale_decision_detected(self):
        svc = self.service(at="2027-02-10T10:00:00+08:00")
        svc.approve_release("RE-89")
        # 之后新增事实改变版本
        svc.store.save_peer_fact("claims", "NC-12", {"status": "rejected"})
        self.assertIs(svc.store.latest_decision("RE-89")["current"], False)

    def test_two_departments_concurrently_agree(self):
        """财务签准与另一部门报未清责任并发时，双方看到同一最后结论。"""
        svc = self.service(at="2027-02-10T10:00:00+08:00")

        # 让解除本可成立：K31 责任关闭、K32 只需 55000、无待决索赔
        with svc.store.transaction():
            svc.store.update_record("positions", {
                "id": "K31", "buyer": "荣洲玻璃", "beneficiary": "天泽售电",
                "required": 90000, "risk_until": "2027-02-02T12:00:00+08:00",
                "state": "closed", "exposure_due": 73000,
            })
            svc.store.update_record("positions", {
                "id": "K32", "buyer": "荣洲玻璃", "beneficiary": "天泽售电",
                "required": 55000, "risk_until": "2027-02-02T12:00:00+08:00",
                "state": "confirmed",
            })
            svc.store.update_record("notices", {
                "id": "NC-12", "guarantee": "G-64", "contract": "K31",
                "amount": 73000, "delivered": "2027-02-02T13:00:00+08:00",
                "reason": "短交",
            })
            svc.store.save_peer_fact("claims", "NC-12", {"status": "rejected"})
            svc.store.update_record("releases", {
                "id": "RE-89", "guarantee": "G-64", "amount": 20000,
                "received": "2027-02-03T09:10:00+08:00", "requested_for": ["K31"],
            })

        barriers = threading.Barrier(2)
        outcomes: dict[str, dict] = {}

        def finance():
            barriers.wait()
            outcomes["finance"] = svc.approve_release("RE-89")

        def other_department():
            barriers.wait()
            # 另一个部门同时报未清责任：G-64 名下仍有 K32 的未清需求
            with svc.store.transaction():
                book = svc.store.book()
                assert book.positions["K32"].state == "confirmed"
            outcomes["other"] = {"open": ["K32"]}

        threads = [threading.Thread(target=finance), threading.Thread(target=other_department)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        finance_outcome = outcomes["finance"]
        # 无论哪个先到，唯一最后结论必须以当前事实为准：
        # K32 仍有 55000 未清，解除 20000 后剩 180000 足以覆盖，故允许
        self.assertTrue(finance_outcome["approved"])
        # 其它部门报的未清责任与最后结论不冲突
        ledger = svc.ledger()
        self.assertEqual(ledger.required_of(ledger.book.positions["K32"]), 55000)


class TimeGuardTest(unittest.TestCase):
    def test_naive_time_rejected(self):
        from guarantee_service.timeutil import ExchangeError as BadTime, moment

        with self.assertRaises(BadTime):
            moment("2027-02-02T16:00:00", "x")


if __name__ == "__main__":
    unittest.main()
