"""
解析器修复与 SQLite 稳定 event_key 防重单元测试（100% 虚构合成数据）
"""
import os
import sys
import tempfile
import unittest
from email.message import EmailMessage
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, ".agents", "skills", "sui-bill-converter", "scripts"))

from base_parser import BaseParser
from ledger import LedgerStore
from models import RawRecord, RawStatement, StatementLockedError, StatementPeriod
from parsers import (
    ABCParser,
    AlipayParser,
    CCBCreditParser,
    CITICParser,
    CMBParser,
    ICBCDebitParser,
)


def _write_csv(path: str, prefix_lines: list[str], rows: list[str]) -> None:
    header = "交易时间,交易分类,交易对方,对方账号,商品说明,收/支,金额,收/付款方式,交易状态,交易订单号,商家订单号,备注"
    content = "\n".join(prefix_lines + [header] + rows)
    with open(path, "w", encoding="gbk") as f:
        f.write(content)


class TestStatementSources(unittest.TestCase):
    def test_alipay_dynamic_headers_refund_parent_and_status_transition(self):
        with tempfile.TemporaryDirectory() as tmp:
            f1 = os.path.join(tmp, "支付宝交易明细(20260501-20260531).csv")
            f2 = os.path.join(tmp, "支付宝交易明细(20260501-20260630).csv")
            db_path = os.path.join(tmp, "test.db")

            # 第 1 行表头：含等待确认收货订单 + 不计收支退款
            _write_csv(
                f1,
                [],
                [
                    "2026-05-10 12:00:00,日用百货,合成商户A,/,商品X,支出,100.00,余额宝,等待确认收货,202605100001,M001,/",
                    "2026-05-15 09:00:00,退款,合成商户A,/,退款X,不计收支,30.00,余额宝,退款成功,202605100001_1,M001,/",
                ],
            )
            # 第 24 行表头（前 23 行说明）：同一订单状态跃迁为交易成功
            _write_csv(
                f2,
                [f"说明行 {i}" for i in range(23)],
                [
                    "2026-05-10 12:00:00,日用百货,合成商户A,/,商品X,支出,100.00,余额宝,交易成功,202605100001,M001,/",
                    "2026-05-15 09:00:00,退款,合成商户A,/,退款X,不计收支,30.00,余额宝,退款成功,202605100001_1,M001,/",
                ],
            )

            parser = AlipayParser()
            s1 = parser.parse_raw(f1)
            self.assertEqual(s1.account_name, "余额宝")
            self.assertEqual(len(s1.records), 2)
            refund_rec = next(r for r in s1.records if r.raw_status == "退款成功")
            self.assertEqual(refund_rec.parent_order_id, "202605100001")
            self.assertEqual(refund_rec.amount_cents, 3000)

            with LedgerStore(db_path) as store:
                r1 = store.ingest_statement("sha1", "f1.csv", "historical", s1)
                self.assertEqual(r1.new_events, 2)
                s2 = parser.parse_raw(f2)
                r2 = store.ingest_statement("sha2", "f2.csv", "primary", s2)
                self.assertEqual(r2.new_events, 0)
                self.assertEqual(r2.updated_events, 2)
                evt_status = store.conn.execute(
                    "SELECT raw_status FROM business_events WHERE order_id = '202605100001'"
                ).fetchone()[0]
                self.assertEqual(evt_status, "交易成功")

            # 旧版 parse() 也应把退款识别进来而不是全部被不计收支丢弃
            legacy = parser.parse(f1)
            self.assertEqual(len(legacy.transactions), 1)
            self.assertEqual(legacy.transactions[0].transaction_type, "支出")

    def test_abc_large_negative_with_comma_and_reverse_balance(self):
        parser = ABCParser()
        # 农行倒序：最新一行在上面
        lines = [
            "20260502 100000 转支 -12,345.67 10,000.00 合成对手",
            "20260501 090000 工资 +2,345.67 22,345.67 合成单位",
        ]
        recs = []
        for idx, l in enumerate(lines, 1):
            p = parser._parse_raw_line(l, idx, "0001")
            self.assertIsNotNone(p)
            recs.append(RawRecord(
                source_row_no=idx,
                institution="abc_debit",
                account_name="农业银行",
                tx_date=p["tx_date"],
                tx_time=p["tx_time"],
                direction="IN" if p["raw_sign"] > 0 else "OUT",
                amount_cents=p["amount_cents"],
                raw_sign=p["raw_sign"],
                balance_after_cents=p["balance_after_cents"],
                card_last4=p["card_last4"],
                product_desc=p["description"],
            ))
        self.assertEqual(recs[0].amount_cents, 1234567)
        self.assertEqual(recs[0].raw_sign, -1)
        self.assertEqual(recs[0].direction, "OUT")
        ok, note = BaseParser.verify_adjacent_balances(recs)
        self.assertTrue(ok, note)
        self.assertIn("逆序", note)

    def test_cmb_credit_single_date_repayment_comma_and_cross_year(self):
        parser = CMBParser()
        lines = [
            "招商银行信用卡对账单（个人消费卡账户 2026年12月）（补）",
            "2026年12月16日",
            "12/01 12/02 财付通-合成商户A 2,500.00 0001 2,500.00(CN)",
            "12/05 自动还款 -1,234.50 0001 -1,234.50",
            "12/30 01/02 跨年测试商户 88.00 0001 88.00(CN)",
        ]
        stmt_year, stmt_month, period = parser._parse_period(lines)
        rows = parser._parse_raw_rows(lines, stmt_year, stmt_month, period.billing_period if period else None)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["amount_cents"], 250000)
        self.assertIsNone(rows[1]["raw_tx_date"])
        self.assertEqual(rows[1]["tx_date"], "2026-12-05")
        self.assertEqual(rows[1]["raw_sign"], -1)
        self.assertEqual(rows[1]["amount_cents"], 123450)
        self.assertEqual(rows[2]["tx_date"], "2026-12-30")
        self.assertEqual(rows[2]["post_date"], "2027-01-02")

    def test_citic_coordinate_clustering_prevents_bleed(self):
        parser = CITICParser()
        # 构造两笔相邻交易：第一笔描述折行在上下两行，第二笔描述在同一行
        words = [
            # 第一笔上半截描述
            {"text": "第一笔开头", "x0": 160, "x1": 210, "top": 100, "bottom": 108},
            # 第一笔锚点行（卡号与 CNY 之间为空）
            {"text": "20260501", "x0": 40, "x1": 80, "top": 110, "bottom": 118},
            {"text": "20260502", "x0": 90, "x1": 130, "top": 110, "bottom": 118},
            {"text": "0001", "x0": 135, "x1": 155, "top": 110, "bottom": 118},
            {"text": "CNY", "x0": 300, "x1": 320, "top": 110, "bottom": 118},
            {"text": "1,000.00", "x0": 325, "x1": 360, "top": 110, "bottom": 118},
            {"text": "CNY", "x0": 380, "x1": 400, "top": 110, "bottom": 118},
            {"text": "1,000.00", "x0": 405, "x1": 440, "top": 110, "bottom": 118},
            # 第一笔下半截描述（紧跟第一笔锚点 y=120，远于第二笔 y=140）
            {"text": "尾部", "x0": 160, "x1": 185, "top": 120, "bottom": 128},
            # 第二笔锚点行（y=140）
            {"text": "20260503", "x0": 40, "x1": 80, "top": 140, "bottom": 148},
            {"text": "20260504", "x0": 90, "x1": 130, "top": 140, "bottom": 148},
            {"text": "0001", "x0": 135, "x1": 155, "top": 140, "bottom": 148},
            {"text": "第二笔商户", "x0": 160, "x1": 210, "top": 140, "bottom": 148},
            {"text": "CNY", "x0": 300, "x1": 320, "top": 140, "bottom": 148},
            {"text": "50.00", "x0": 325, "x1": 350, "top": 140, "bottom": 148},
            {"text": "CNY", "x0": 380, "x1": 400, "top": 140, "bottom": 148},
            {"text": "50.00", "x0": 405, "x1": 430, "top": 140, "bottom": 148},
        ]
        rows = parser._cluster_page_rows(words, "2026-05")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["description"], "第一笔开头尾部")
        self.assertEqual(rows[0]["amount_cents"], 100000)
        self.assertEqual(rows[1]["description"], "第二笔商户")
        self.assertNotIn("尾部", rows[1]["description"])

    def test_ccb_credit_eml_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            eml_path = os.path.join(tmp, "建行信用卡(202605).eml")
            msg = EmailMessage()
            msg["Subject"] = "建行信用卡电子账单"
            msg["From"] = "noreply@example.com"
            msg["To"] = "user@example.com"
            html = """
            <html><body><table>
              <tr><td>账单周期 Statement Cycle: 2026/04/24-2026/05/23</td></tr>
              <tr>
                <td>2026-05-01</td><td>2026-05-02</td><td>0001</td>
                <td>合成咖啡店</td><td>CNY</td><td>25.00</td><td>CNY</td><td>25.00</td>
              </tr>
              <tr>
                <td>2026-05-03</td><td>2026-05-03</td><td>0001</td>
                <td>自动还款</td><td>CNY</td><td>-1,000.00</td><td>CNY</td><td>-1,000.00</td>
              </tr>
            </table></body></html>
            """
            msg.add_alternative(html, subtype="html")
            with open(eml_path, "wb") as f:
                f.write(bytes(msg))

            stmt = CCBCreditParser().parse_raw(eml_path)
            self.assertEqual(len(stmt.records), 2)
            self.assertEqual(stmt.periods[0].period_start, "2026-04-24")
            self.assertEqual(stmt.periods[0].period_end, "2026-05-23")
            self.assertEqual(stmt.records[1].amount_cents, 100000)
            self.assertEqual(stmt.records[1].raw_sign, -1)

    def test_icbc_watermark_filter_and_locked_error(self):
        class _FakePage:
            def __init__(self):
                self.kept = []

            def filter(self, fn):
                objs = [
                    {"object_type": "char", "text": "正", "upright": True, "matrix": (1, 0, 0, 1, 10, 10)},
                    {"object_type": "char", "text": "水", "upright": False, "matrix": (0.7, 0.7, -0.7, 0.7, 50, 50)},
                    {"object_type": "char", "text": "印", "upright": True, "matrix": (0.86, 0.5, -0.5, 0.86, 60, 60)},
                ]
                self.kept = [o for o in objs if fn(o)]
                return self.kept

        kept = BaseParser.strip_diagonal_watermarks(_FakePage())
        self.assertEqual([o["text"] for o in kept], ["正"])

        class _PDFPasswordIncorrect(Exception):
            pass

        with patch("parsers.icbc_debit_parser.pdfplumber.open", side_effect=_PDFPasswordIncorrect()):
            with self.assertRaises(StatementLockedError):
                ICBCDebitParser().parse_raw("dummy_icbc.pdf")

    def test_debit_same_day_same_amount_preserved_and_overlap_deduped(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "ledger.db")
            # 同日两笔 20.00 消费，余额依次递减 -> 必须保留 2 笔
            stmt_short = RawStatement(
                institution="boc_debit",
                account_name="宁波银行",
                periods=[StatementPeriod(period_start="2026-05-01", period_end="2026-05-10")],
                records=[
                    RawRecord(1, "boc_debit", "宁波银行", "2026-05-05", direction="OUT", amount_cents=2000, raw_sign=-1, balance_after_cents=98000, product_desc="消费"),
                    RawRecord(2, "boc_debit", "宁波银行", "2026-05-05", direction="OUT", amount_cents=2000, raw_sign=-1, balance_after_cents=96000, product_desc="消费"),
                ],
                balance_check_ok=None,
            )
            # 更长区间重叠文件，新增 1 笔 05-12 -> 仅新增 1 个事件
            stmt_long = RawStatement(
                institution="boc_debit",
                account_name="宁波银行",
                periods=[StatementPeriod(period_start="2026-05-01", period_end="2026-05-31")],
                records=[
                    RawRecord(1, "boc_debit", "宁波银行", "2026-05-05", direction="OUT", amount_cents=2000, raw_sign=-1, balance_after_cents=98000, product_desc="消费"),
                    RawRecord(2, "boc_debit", "宁波银行", "2026-05-05", direction="OUT", amount_cents=2000, raw_sign=-1, balance_after_cents=96000, product_desc="消费"),
                    RawRecord(3, "boc_debit", "宁波银行", "2026-05-12", direction="OUT", amount_cents=5000, raw_sign=-1, balance_after_cents=91000, product_desc="消费"),
                ],
                balance_check_ok=True,
            )
            with LedgerStore(db_path) as store:
                r1 = store.ingest_statement("h1", "old.pdf", "historical", stmt_short)
                self.assertEqual(r1.new_events, 2)
                r2 = store.ingest_statement("h2", "new.pdf", "primary", stmt_long)
                self.assertEqual(r2.new_events, 1)
                total = store.conn.execute("SELECT COUNT(*) FROM business_events").fetchone()[0]
                self.assertEqual(total, 3)


if __name__ == "__main__":
    unittest.main()
