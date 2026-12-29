"""
V2.3 月度自动化入口、加密快照备份/恢复、防篡改与冲突双留单元测试（纯虚构数据）
"""
import argparse
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, ".agents", "skills", "sui-bill-converter", "scripts"))

import backup
import cli
from ledger import LedgerStore
from models import RawRecord, RawStatement, StatementPeriod
from reconcile import Reconciler


class TestMonthlyRunAndBackup(unittest.TestCase):
    def _seed_sample_db(self, db_path: str) -> None:
        with LedgerStore(db_path) as store:
            store.ingest_statement(
                "ali_s", "ali.dat", "primary",
                RawStatement("alipay", "余额宝", [StatementPeriod("2026-05-01", "2026-08-31")], [
                    RawRecord(1, "alipay", "余额宝", "2026-05-05", direction="OUT", amount_cents=4000, raw_sign=-1, order_id="O_MAY", payment_method="余额宝", raw_status="交易成功", counterparty="餐馆"),
                    RawRecord(2, "alipay", "余额宝", "2026-07-10", direction="OUT", amount_cents=300000, raw_sign=-1, order_id="T_DEP", raw_status="交易成功", counterparty="小荷包测试"),
                    RawRecord(3, "alipay", "余额宝", "2026-08-05", direction="IN", amount_cents=80000, raw_sign=1, order_id="T_RET", raw_status="提现成功", counterparty="小荷包测试"),
                    RawRecord(4, "alipay", "余额宝", "2026-06-10", direction="NEUTRAL", amount_cents=1000, raw_sign=1, order_id="BAD*1_R", parent_order_id="BAD*1", raw_status="退款成功", raw_category="退款"),
                ]),
            )
            store.ingest_statement(
                "boc_s", "boc.dat", "primary",
                RawStatement("boc_debit", "宁波银行", [StatementPeriod("2026-05-01", "2026-08-31")], [
                    RawRecord(1, "boc_debit", "宁波银行", "2026-08-05", direction="IN", amount_cents=80000, raw_sign=1, balance_after_cents=180000, product_desc="支付宝提现"),
                ]),
            )
            Reconciler(store).run()
            b = store.create_import_batch("2026-05", os.path.join(os.path.dirname(db_path), "may"))
            store.mark_batch_pending_verify(b["batch_id"])
            store.verify_batch(b["batch_id"])

    def test_encrypted_backup_restore_empty_dir_and_rerun_zero_dup(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "orig.db")
            key_file = os.path.join(tmp, "backup.key")
            bkp_dir = os.path.join(tmp, "backups")
            self._seed_sample_db(db)

            bk = backup.create_encrypted_backup(db, out_dir=bkp_dir, key_path=key_file, upload_gdrive=False)
            self.assertTrue(os.path.isfile(bk["enc_path"]))
            self.assertEqual(bk["counts"]["verified_batches"], 1)

            # 恢复到全新空目录
            empty_dir = os.path.join(tmp, "fresh")
            restored_db = os.path.join(empty_dir, "restored.db")
            rs = backup.restore_encrypted_backup(bk["enc_path"], restored_db, key_path=key_file)
            self.assertEqual(rs["status"], "RESTORED")
            self.assertTrue(os.path.isfile(restored_db))

            # 验证共同旅行分组、已核对批次与未完成待审项均完整保留，同月重跑 0 新增
            with LedgerStore(restored_db) as store:
                tg = store.conn.execute("SELECT COUNT(*) FROM match_groups WHERE group_type='COLLECTIVE_TRAVEL'").fetchone()[0]
                self.assertEqual(tg, 1)
                vb = store.conn.execute("SELECT COUNT(*) FROM import_batches WHERE status='VERIFIED'").fetchone()[0]
                self.assertEqual(vb, 1)
                nr = store.conn.execute("SELECT COUNT(*) FROM business_events WHERE reconcile_disposition='NEEDS_REVIEW'").fetchone()[0]
                self.assertEqual(nr, 1)
                Reconciler(store).run()
                b_again = store.create_import_batch("2026-05", os.path.join(empty_dir, "out_may"))
                self.assertEqual(b_again["entry_count"], 0)

    def test_tampered_ciphertext_rejected_and_conflict_keeps_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "orig.db")
            key_file = os.path.join(tmp, "backup.key")
            bkp_dir = os.path.join(tmp, "backups")
            self._seed_sample_db(db)

            bk = backup.create_encrypted_backup(db, out_dir=bkp_dir, key_path=key_file, upload_gdrive=False)
            tampered = os.path.join(tmp, "tampered.enc")
            with open(bk["enc_path"], "rb") as f:
                data = bytearray(f.read())
            data[-1] ^= 0xFF
            with open(tampered, "wb") as f:
                f.write(data)
            with self.assertRaises(ValueError):
                backup.restore_encrypted_backup(tampered, os.path.join(tmp, "x.db"), key_path=key_file)

            # 相同库恢复 -> IDENTICAL_NOOP
            rs_same = backup.restore_encrypted_backup(bk["enc_path"], db, key_path=key_file)
            self.assertEqual(rs_same["status"], "IDENTICAL_NOOP")

            # 本地库产生新变更后再恢复旧备份 -> CONFLICT_KEPT_BOTH，原库不被覆盖
            with LedgerStore(db) as store:
                store.conn.execute(
                    "INSERT INTO review_decisions (decision_key, decision_type, payload_json, note, created_at) VALUES (?, ?, ?, ?, ?)",
                    ("new-local", "IGNORE_EVENT", '{"event_id": 1}', "本地新增", "2026-12-29T00:00:00+00:00"),
                )
                store.conn.commit()
            rs_conf = backup.restore_encrypted_backup(bk["enc_path"], db, key_path=key_file)
            self.assertEqual(rs_conf["status"], "CONFLICT_KEPT_BOTH")
            self.assertNotEqual(rs_conf["restored_path"], db)
            self.assertTrue(os.path.isfile(rs_conf["restored_path"]))
            with LedgerStore(db) as store:
                cnt = store.conn.execute("SELECT COUNT(*) FROM review_decisions WHERE decision_key='new-local'").fetchone()[0]
                self.assertEqual(cnt, 1)

    def test_monthly_run_idempotent_and_offline_gdrive_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = os.path.join(tmp, "input")
            os.makedirs(in_dir)
            db = os.path.join(tmp, "m.db")
            out_dir = os.path.join(tmp, "out")
            bkp_dir = os.path.join(tmp, "backups")
            key_file = os.path.join(tmp, "backup.key")
            with LedgerStore(db) as store:
                store.ingest_statement(
                    "wx_m", "wx.dat", "primary",
                    RawStatement("wechat", "微信", [StatementPeriod("2026-05-01", "2026-05-31")], [
                        RawRecord(1, "wechat", "微信", "2026-05-08", direction="OUT", amount_cents=2500, raw_sign=-1, order_id="WM1", payment_method="零钱", counterparty="咖啡店"),
                    ]),
                )

            with patch("backup._run_gdrive", side_effect=RuntimeError("offline")):
                rc1 = cli.main([
                    "monthly-run", "--month", "2026-05", "--input", in_dir, "--db", db,
                    "--out-dir", out_dir, "--upload-gdrive", "--backup-dir", bkp_dir, "--key-file", key_file,
                ])
                rc2 = cli.main([
                    "monthly-run", "--month", "2026-05", "--input", in_dir, "--db", db,
                    "--out-dir", out_dir, "--backup", "--backup-dir", bkp_dir, "--key-file", key_file,
                ])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            enc_files = [f for f in os.listdir(bkp_dir) if f.endswith(".enc")]
            self.assertGreaterEqual(len(enc_files), 1)
            with LedgerStore(db) as store:
                cnt = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE SUBSTR(entry_date,1,7)='2026-05'").fetchone()[0]
                self.assertEqual(cnt, 1)


if __name__ == "__main__":
    unittest.main()
