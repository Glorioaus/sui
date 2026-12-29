"""
随手记导入模板契约与导出门禁单元测试（纯虚构数据 + 只读校验 input/template.xls）
"""
import os
import sys
import tempfile
import unittest
import openpyxl
import xlrd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, ".agents", "skills", "sui-bill-converter", "scripts"))

from excel_generator import ExcelGenerator
from ledger import LedgerStore
from models import RawRecord, RawStatement, StatementPeriod, Transaction
from reconcile import Reconciler


class TestImportContract(unittest.TestCase):
    def test_headers_match_latest_template_xls(self):
        tpl_path = os.path.join(ROOT, "input", "template.xls")
        if not os.path.exists(tpl_path):
            self.skipTest("input/template.xls 不存在")
        book = xlrd.open_workbook(tpl_path)
        self.assertEqual(book.sheet_names(), ["支出", "收入", "转账"])
        expected = [
            ExcelGenerator.EXPENSE_COLUMNS,
            ExcelGenerator.INCOME_COLUMNS,
            ExcelGenerator.TRANSFER_COLUMNS,
        ]
        for sheet, cols in zip(book.sheets(), expected):
            self.assertEqual(sheet.ncols, len(cols))
            self.assertEqual(sheet.row_values(0), cols)

    def test_strict_contract_blocks_invalid_rows(self):
        gen = ExcelGenerator(strict_contract=True)
        gen._create_workbook()

        bad_cases = [
            # 未知账户（支付宝未映射为余额宝）
            Transaction("2026-05-05", "食品酒水", "早午晚餐", "支付宝", 20.0, "午餐", "支出"),
            # 未知通用信用卡账户
            Transaction("2026-05-05", "转账", "", "农业银行", 100.0, "还款", "转账", "信用卡"),
            # 同账户转账
            Transaction("2026-05-05", "转账", "", "微信", 100.0, "互转", "转账", "微信"),
            # 非法分类组合
            Transaction("2026-05-05", "理财", "基金投资", "余额宝", 50.0, "买基金", "支出"),
            # 内部标记残留
            Transaction("2026-05-05", "__REPAYMENT__", "还款", "中信信用卡", 100.0, "标记", "收入"),
            # 零/负金额
            Transaction("2026-05-05", "食品酒水", "早午晚餐", "微信", 0.0, "零元", "支出"),
        ]
        for tx in bad_cases:
            with self.assertRaises(ValueError):
                gen.add_transaction(tx)

    def test_date_time_precision_and_no_needs_review_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            out_dir = os.path.join(tmp, "out")
            with LedgerStore(db) as store:
                store.ingest_statement(
                    "h1", "wx.dat", "primary",
                    RawStatement("wechat", "微信", [StatementPeriod("2026-05-01", "2026-05-31")], [
                        RawRecord(1, "wechat", "微信", "2026-05-05", tx_time="12:34:56", direction="OUT", amount_cents=2500, raw_sign=-1, order_id="W1", payment_method="零钱", raw_category="商户消费", product_desc="午餐"),
                    ]),
                )
                store.ingest_statement(
                    "h2", "spdb.dat", "primary",
                    RawStatement("spdb_credit", "浦发信用卡", [StatementPeriod("2026-05-03", "2026-06-02", "2026-06")], [
                        RawRecord(1, "spdb_credit", "浦发信用卡", "2026-05-06", tx_time=None, direction="OUT", amount_cents=5000, raw_sign=1, product_desc="打车"),
                    ]),
                )
                # 一条父单号遮蔽退款 -> NEEDS_REVIEW，不应混入 Excel
                store.ingest_statement(
                    "h3", "ali.dat", "primary",
                    RawStatement("alipay", "余额宝", [StatementPeriod("2026-05-01", "2026-05-31")], [
                        RawRecord(1, "alipay", "余额宝", "2026-05-07", direction="NEUTRAL", amount_cents=1000, raw_sign=1, order_id="X*1_1", parent_order_id="X*1", payment_method="余额宝", raw_status="退款成功", raw_category="退款"),
                    ]),
                )
                Reconciler(store).run()
                res = store.create_import_batch("2026-05", out_dir)
                self.assertEqual(res["expense_count"], 2)
                self.assertEqual(res["income_count"], 0)
                self.assertEqual(res["needs_review_count"], 1)

                wb = openpyxl.load_workbook(res["excel_path"], read_only=True)
                self.assertEqual(wb.sheetnames, ["支出", "收入", "转账"])
                ws = wb["支出"]
                rows = list(ws.iter_rows(values_only=True))
                self.assertEqual(list(rows[0]), ExcelGenerator.EXPENSE_COLUMNS)
                self.assertEqual(rows[1][1], "2026-05-05 12:34:56")
                self.assertEqual(rows[2][1], "2026-05-06")  # 无时间，绝不伪造
                self.assertIsInstance(rows[1][5], (int, float))
                wb.close()


if __name__ == "__main__":
    unittest.main()
