"""
V2.2 三态导入批次管理单元测试（模拟超时阻断、部分成功仅补导缺失项、已核对批次重跑零新增）
"""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, ".agents", "skills", "sui-bill-converter", "scripts"))

from ledger import LedgerStore
from models import RawRecord, RawStatement, StatementPeriod
from reconcile import Reconciler


class TestImportBatches(unittest.TestCase):
    def test_three_state_lifecycle_timeout_partial_and_verified_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            out_dir = os.path.join(tmp, "out")
            with LedgerStore(db) as store:
                store.ingest_statement(
                    "wx1", "wx.dat", "primary",
                    RawStatement("wechat", "微信", [StatementPeriod("2026-05-01", "2026-05-31")], [
                        RawRecord(1, "wechat", "微信", "2026-05-02", direction="OUT", amount_cents=1000, raw_sign=-1, order_id="W1", payment_method="零钱", product_desc="午餐1"),
                        RawRecord(2, "wechat", "微信", "2026-05-03", direction="OUT", amount_cents=2000, raw_sign=-1, order_id="W2", payment_method="零钱", product_desc="午餐2"),
                        RawRecord(3, "wechat", "微信", "2026-05-04", direction="OUT", amount_cents=3000, raw_sign=-1, order_id="W3", payment_method="零钱", product_desc="午餐3"),
                    ]),
                )
                Reconciler(store).run()

                # 1. 创建批次（PENDING_IMPORT）
                b1 = store.create_import_batch("2026-05", out_dir)
                self.assertEqual(b1["entry_count"], 3)
                bid = b1["batch_id"]

                # 2. 发送前标记 PENDING_VERIFY（模拟中途断网/超时）
                store.mark_batch_pending_verify(bid)
                with self.assertRaises(RuntimeError):
                    store.create_import_batch("2026-05", out_dir)

                # 3. 核实结果：假设第 3 条缺失，仅释放缺失项
                entry_ids = [r[0] for r in store.conn.execute("SELECT id FROM ledger_entries WHERE batch_id=? ORDER BY id", (bid,)).fetchall()]
                v1 = store.verify_batch(bid, missing_entry_ids=[entry_ids[2]])
                self.assertEqual(v1["verified"], 2)
                self.assertEqual(v1["released_missing"], 1)

                # 4. 重新生成批次 -> 仅包含缺失的那 1 条（30.00 元）
                b2 = store.create_import_batch("2026-05", os.path.join(tmp, "out2"))
                self.assertEqual(b2["entry_count"], 1)
                self.assertEqual(b2["expense_cents"], 3000)

                # 5. 补导核实完成后，重跑 reconcile + preview -> 0 条待导入（仍写出报告）
                store.mark_batch_pending_verify(b2["batch_id"])
                store.verify_batch(b2["batch_id"])
                Reconciler(store).run()
                b3 = store.create_import_batch("2026-05", os.path.join(tmp, "out3"))
                self.assertEqual(b3["entry_count"], 0)
                self.assertTrue(os.path.isfile(b3["report_path"]))
                self.assertTrue(os.path.isfile(b3["pending_path"]))

    def test_preview_decide_updates_and_verify_guards_and_sha_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            out_dir = os.path.join(tmp, "out")
            with LedgerStore(db) as store:
                store.ingest_statement(
                    "wx2", "wx2.dat", "primary",
                    RawStatement("wechat", "微信", [StatementPeriod("2026-05-01", "2026-05-31")], [
                        RawRecord(1, "wechat", "微信", "2026-05-05", direction="OUT", amount_cents=5000, raw_sign=-1, order_id="WX_A", payment_method="零钱", counterparty="某小店", product_desc="消费"),
                    ]),
                )
                Reconciler(store).run()
                b1 = store.create_import_batch("2026-05", out_dir)
                self.assertEqual(b1["entry_count"], 1)
                self.assertTrue(os.path.isfile(b1["manifest_path"]))

                # 未 mark-submitting 前直接 verify 必须拒绝
                with self.assertRaises(RuntimeError):
                    store.verify_batch(b1["batch_id"])

                # 预览后人工改分类 -> 重跑 reconcile -> 重新 preview 必须生效
                eid = store.conn.execute("SELECT id FROM business_events WHERE order_id='WX_A'").fetchone()[0]
                import json
                store.conn.execute(
                    "INSERT INTO review_decisions (decision_key, decision_type, payload_json, note, created_at) VALUES (?, ?, ?, ?, ?)",
                    ("cls-1", "CLASSIFY_EVENT", json.dumps({"event_id": eid, "category_l1": "休闲娱乐", "category_l2": "旅游度假"}), "改分类", "2026-12-29T00:00:00+00:00"),
                )
                store.conn.commit()
                Reconciler(store).run()
                b2 = store.create_import_batch("2026-05", out_dir)
                cat = store.conn.execute("SELECT category_l1, category_l2 FROM ledger_entries WHERE batch_id=?", (b2["batch_id"],)).fetchone()
                self.assertEqual((cat[0], cat[1]), ("休闲娱乐", "旅游度假"))

                # 批次导出文件哈希被修改 -> mark_batch_pending_verify 必须拒绝
                with open(b2["excel_path"], "ab") as f:
                    f.write(b"tamper")
                with self.assertRaises(RuntimeError):
                    store.mark_batch_pending_verify(b2["batch_id"])

                # 重生成干净批次并验证错误 missing_ids 被拒绝
                Reconciler(store).run()
                b3 = store.create_import_batch("2026-05", out_dir)
                store.mark_batch_pending_verify(b3["batch_id"])
                with self.assertRaises(ValueError):
                    store.verify_batch(b3["batch_id"], missing_entry_ids=[999999])
                res = store.verify_batch(b3["batch_id"])
                self.assertEqual(res["verified"], 1)


if __name__ == "__main__":
    unittest.main()
