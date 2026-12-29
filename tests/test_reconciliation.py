"""
V2.1 全局对账、账期覆盖、退款守恒、双向转账、共同旅行小荷包与 AA 分摊单元测试（纯虚构数据）
"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, ".agents", "skills", "sui-bill-converter", "scripts"))

from ledger import LedgerStore
from models import RawRecord, RawStatement, StatementPeriod
from reconcile import Reconciler


class TestReconciliation(unittest.TestCase):
    def _ingest(self, store: LedgerStore, h: str, acct: str, inst: str, periods, records, role="primary"):
        stmt = RawStatement(institution=inst, account_name=acct, periods=periods, records=records)
        store.ingest_statement(h, f"{h}.dat", role, stmt)

    def test_coverage_and_spdb_combo_never_guesses_discount(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                # 浦发账单覆盖至 2026-12-02（有中间缺口 2026-06-03..2026-07-02）
                self._ingest(
                    store, "spdb", "浦发信用卡", "spdb_credit",
                    [
                        StatementPeriod("2026-05-03", "2026-06-02", "2026-06"),
                        StatementPeriod("2026-07-03", "2026-12-02", "2026-12"),
                    ],
                    [
                        RawRecord(1, "spdb_credit", "浦发信用卡", "2026-08-01", direction="OUT", amount_cents=9500, raw_sign=1, product_desc="支付宝-商户A"),
                        RawRecord(2, "spdb_credit", "浦发信用卡", "2026-09-01", direction="OUT", amount_cents=5000, raw_sign=1, product_desc="支付宝-商户B"),
                        RawRecord(3, "spdb_credit", "浦发信用卡", "2026-09-01", direction="OUT", amount_cents=5000, raw_sign=1, product_desc="支付宝-商户C"),
                    ],
                )
                self._ingest(
                    store, "ali", "余额宝", "alipay",
                    [StatementPeriod("2026-05-01", "2026-12-28")],
                    [
                        # 1) 超过截止日 -> DEFERRED_UNBILLED
                        RawRecord(1, "alipay", "余额宝", "2026-12-05", direction="OUT", amount_cents=3000, raw_sign=-1, order_id="A1", payment_method="浦发银行信用卡(0001)&立减", raw_status="交易成功", counterparty="商户D"),
                        # 2) 中间缺口 -> NEEDS_REVIEW
                        RawRecord(2, "alipay", "余额宝", "2026-06-15", direction="OUT", amount_cents=4000, raw_sign=-1, order_id="A2", payment_method="浦发银行信用卡(0001)&红包", raw_status="交易成功", counterparty="商户E"),
                        # 3) 优惠前 100 vs 银行实扣 95 -> 不猜差额，标 NEEDS_REVIEW
                        RawRecord(3, "alipay", "余额宝", "2026-08-01", direction="OUT", amount_cents=10000, raw_sign=-1, order_id="A3", payment_method="浦发银行信用卡(0001)&立减", raw_status="交易成功", counterparty="商户A"),
                        # 4) 同日同额多候选不唯一 -> NEEDS_REVIEW
                        RawRecord(4, "alipay", "余额宝", "2026-09-01", direction="OUT", amount_cents=5000, raw_sign=-1, order_id="A4", payment_method="浦发银行信用卡(0001)&积分", raw_status="交易成功", counterparty="未知商户"),
                    ],
                )
                rep = Reconciler(store, cutoff_date="2026-05-01").run()
                self.assertEqual(rep["unprocessed"], 0)
                st = {
                    r["order_id"]: r["reconcile_disposition"]
                    for r in store.conn.execute("SELECT order_id, reconcile_disposition FROM business_events WHERE order_id IS NOT NULL").fetchall()
                }
                self.assertEqual(st["A1"], "DEFERRED_UNBILLED")
                self.assertEqual(st["A2"], "NEEDS_REVIEW")
                self.assertEqual(st["A3"], "NEEDS_REVIEW")
                self.assertEqual(st["A4"], "NEEDS_REVIEW")
                # 银行实扣行 3 笔正常保留且不双记
                cc_exps = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE account_from='浦发信用卡' AND entry_type='支出'").fetchone()[0]
                self.assertEqual(cc_exps, 3)

    def test_refund_partial_multiple_masked_and_bank_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                self._ingest(
                    store, "ali", "余额宝", "alipay",
                    [StatementPeriod("2026-05-01", "2026-06-30")],
                    [
                        # 1000 元分两次退 200 和 100 -> 净支出 700
                        RawRecord(1, "alipay", "余额宝", "2026-05-10", direction="OUT", amount_cents=100000, raw_sign=-1, order_id="O1", payment_method="余额宝", raw_status="交易成功", counterparty="商店X"),
                        RawRecord(2, "alipay", "余额宝", "2026-05-12", direction="NEUTRAL", amount_cents=20000, raw_sign=1, order_id="O1_1", parent_order_id="O1", payment_method="余额宝", raw_status="退款成功", raw_category="退款"),
                        RawRecord(3, "alipay", "余额宝", "2026-06-01", direction="NEUTRAL", amount_cents=10000, raw_sign=1, order_id="O1_2", parent_order_id="O1", payment_method="余额宝", raw_status="退款成功", raw_category="退款"),
                        # 遮蔽父单号 -> NEEDS_REVIEW
                        RawRecord(4, "alipay", "余额宝", "2026-05-15", direction="NEUTRAL", amount_cents=5000, raw_sign=1, order_id="BAD*1_1", parent_order_id="BAD*1", payment_method="建设银行信用卡(0001)", raw_status="退款成功", raw_category="退款"),
                        # 银行卡消费 + 银行退回 + 平台退款 -> 只冲减一次
                        RawRecord(5, "alipay", "余额宝", "2026-05-20", direction="OUT", amount_cents=8000, raw_sign=-1, order_id="OB1", payment_method="浦发银行信用卡(0001)", raw_status="交易成功", counterparty="商户Z"),
                        RawRecord(6, "alipay", "余额宝", "2026-05-22", direction="NEUTRAL", amount_cents=8000, raw_sign=1, order_id="OB1_1", parent_order_id="OB1", payment_method="浦发银行信用卡(0001)", raw_status="退款成功", raw_category="退款"),
                    ],
                )
                self._ingest(
                    store, "spdb", "浦发信用卡", "spdb_credit",
                    [StatementPeriod("2026-05-03", "2026-06-02")],
                    [
                        RawRecord(1, "spdb_credit", "浦发信用卡", "2026-05-20", direction="OUT", amount_cents=8000, raw_sign=1, product_desc="支付宝-商户Z"),
                        RawRecord(2, "spdb_credit", "浦发信用卡", "2026-05-22", direction="IN", amount_cents=8000, raw_sign=-1, product_desc="支付宝-商户Z"),
                    ],
                )
                Reconciler(store).run()
                o1_amt = store.conn.execute("SELECT amount_cents FROM ledger_entries WHERE entry_type='支出' AND account_from='余额宝'").fetchall()
                self.assertEqual([r[0] for r in o1_amt], [70000])
                # OB1 全额退回，银行+平台只冲减一次 -> 净支出为 0，无浦发分录，无退款收入
                spdb_cnt = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE account_from='浦发信用卡'").fetchone()[0]
                self.assertEqual(spdb_cnt, 0)
                inc_cnt = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE entry_type='收入'").fetchone()[0]
                self.assertEqual(inc_cnt, 0)
                bad_disp = store.conn.execute("SELECT reconcile_disposition FROM business_events WHERE order_id='BAD*1_1'").fetchone()[0]
                self.assertEqual(bad_disp, "NEEDS_REVIEW")

    def test_transfers_no_double_topup_and_no_red_packet_repay_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                self._ingest(
                    store, "boc", "宁波银行", "boc_debit",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "boc_debit", "宁波银行", "2026-05-10", direction="OUT", amount_cents=100000, raw_sign=-1, balance_after_cents=900000, raw_category="转支", product_desc="转入微信零钱通"),
                    ],
                )
                self._ingest(
                    store, "wx", "微信", "wechat",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "wechat", "微信", "2026-05-10", direction="NEUTRAL", amount_cents=100000, raw_sign=0, order_id="WX1", payment_method="宁波银行储蓄卡(0001)", raw_category="转入零钱通-来自宁波银行(0001)"),
                        # 提现回宁波银行
                        RawRecord(2, "wechat", "微信", "2026-05-12", direction="NEUTRAL", amount_cents=20000, raw_sign=0, order_id="WX2", payment_method="零钱通", raw_category="零钱通转出-到宁波银行(0001)"),
                        # 与信用卡还款同日同额的普通红包 -> 绝不可抵消还款！
                        RawRecord(3, "wechat", "微信", "2026-05-15", direction="OUT", amount_cents=5000, raw_sign=-1, order_id="WX3", payment_method="零钱", raw_category="微信红包", counterparty="朋友"),
                    ],
                )
                self._ingest(
                    store, "boc2", "宁波银行", "boc_debit",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "boc_debit", "宁波银行", "2026-05-10", direction="OUT", amount_cents=100000, raw_sign=-1, balance_after_cents=900000, raw_category="转支", product_desc="转入微信零钱通"),
                        RawRecord(2, "boc_debit", "宁波银行", "2026-05-12", direction="IN", amount_cents=20000, raw_sign=1, balance_after_cents=920000, raw_category="银联入账", product_desc="财付通提现"),
                    ],
                )
                self._ingest(
                    store, "cmb", "招商信用卡", "cmb_credit",
                    [StatementPeriod("2026-04-17", "2026-05-16", "2026-05")],
                    [
                        RawRecord(1, "cmb_credit", "招商信用卡", "2026-05-15", direction="IN", amount_cents=5000, raw_sign=-1, product_desc="跨行还款"),
                    ],
                )
                Reconciler(store).run()
                topups = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE entry_type='转账' AND account_from='宁波银行' AND account_to='微信'").fetchone()[0]
                self.assertEqual(topups, 1)
                wds = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE entry_type='转账' AND account_from='微信' AND account_to='宁波银行'").fetchone()[0]
                self.assertEqual(wds, 1)
                # 红包必须保留为支出，不能与信用卡还款抵消
                rp_exp = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE entry_type='支出' AND account_from='微信' AND amount_cents=5000").fetchone()[0]
                self.assertEqual(rp_exp, 1)
                tr_repay = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE entry_type='转账' AND account_to='招商信用卡'").fetchone()[0]
                self.assertEqual(tr_repay, 0)

    def test_collective_travel_pool_and_aa_800_200_400_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                # 共同旅行小荷包：出资 3000 (2笔), 返还 831.63 (4笔) -> 净支出 2168.37
                self._ingest(
                    store, "ali", "余额宝", "alipay",
                    [StatementPeriod("2026-07-01", "2026-08-31")],
                    [
                        RawRecord(1, "alipay", "余额宝", "2026-07-10", direction="OUT", amount_cents=200000, raw_sign=-1, order_id="T1", raw_status="交易成功", counterparty="小荷包A"),
                        RawRecord(2, "alipay", "余额宝", "2026-07-12", direction="OUT", amount_cents=100000, raw_sign=-1, order_id="T2", raw_status="交易成功", counterparty="小荷包B"),
                        RawRecord(3, "alipay", "余额宝", "2026-08-01", direction="IN", amount_cents=20000, raw_sign=1, order_id="R1", raw_status="提现成功", counterparty="小荷包"),
                        RawRecord(4, "alipay", "余额宝", "2026-08-02", direction="IN", amount_cents=20000, raw_sign=1, order_id="R2", raw_status="提现成功", counterparty="小荷包"),
                        RawRecord(5, "alipay", "余额宝", "2026-08-03", direction="IN", amount_cents=20000, raw_sign=1, order_id="R3", raw_status="提现成功", counterparty="小荷包"),
                        RawRecord(6, "alipay", "余额宝", "2026-08-04", direction="IN", amount_cents=23163, raw_sign=1, order_id="R4", raw_status="提现成功", counterparty="小荷包"),
                        RawRecord(7, "alipay", "余额宝", "2026-07-15", direction="NEUTRAL", amount_cents=50000, raw_sign=0, order_id="I1", payment_method="支付宝小荷包(旅)", raw_status="交易成功"),
                        # 个人 AA 垫付 800（本人 200，应收 600）
                        RawRecord(8, "alipay", "余额宝", "2026-05-20", direction="OUT", amount_cents=80000, raw_sign=-1, order_id="AA_PAY", raw_status="交易成功", counterparty="聚餐店"),
                    ],
                )
                self._ingest(
                    store, "boc", "宁波银行", "boc_debit",
                    [StatementPeriod("2026-05-01", "2026-08-31")],
                    [
                        RawRecord(1, "boc_debit", "宁波银行", "2026-08-01", direction="IN", amount_cents=20000, raw_sign=1, balance_after_cents=120000, product_desc="支付宝提现"),
                        RawRecord(2, "boc_debit", "宁波银行", "2026-08-02", direction="IN", amount_cents=20000, raw_sign=1, balance_after_cents=140000, product_desc="支付宝提现"),
                        RawRecord(3, "boc_debit", "宁波银行", "2026-08-03", direction="IN", amount_cents=20000, raw_sign=1, balance_after_cents=160000, product_desc="支付宝提现"),
                        RawRecord(4, "boc_debit", "宁波银行", "2026-08-04", direction="IN", amount_cents=23163, raw_sign=1, balance_after_cents=183163, product_desc="支付宝提现"),
                        # 两人各转回 200（共 400），期末应收余额应为 200
                        RawRecord(5, "boc_debit", "宁波银行", "2026-05-21", direction="IN", amount_cents=20000, raw_sign=1, balance_after_cents=203163, product_desc="友人甲AA"),
                        RawRecord(6, "boc_debit", "宁波银行", "2026-05-22", direction="IN", amount_cents=20000, raw_sign=1, balance_after_cents=223163, product_desc="友人乙AA"),
                    ],
                )
                aa_exp_id = store.conn.execute("SELECT id FROM business_events WHERE order_id='AA_PAY'").fetchone()[0]
                pb1 = store.conn.execute("SELECT id FROM business_events WHERE product_desc='友人甲AA'").fetchone()[0]
                pb2 = store.conn.execute("SELECT id FROM business_events WHERE product_desc='友人乙AA'").fetchone()[0]
                dec_payload = {
                    "expense_event_id": aa_exp_id,
                    "self_cents": 20000,
                    "receivable_cents": 60000,
                    "category_l1": "休闲娱乐",
                    "category_l2": "腐败聚会",
                    "paybacks": [
                        {"event_id": pb1, "allocated_cents": 20000},
                        {"event_id": pb2, "allocated_cents": 20000},
                    ],
                }
                store.conn.execute(
                    "INSERT INTO review_decisions (decision_key, decision_type, payload_json, note, created_at) VALUES (?, ?, ?, ?, ?)",
                    ("aa-1", "SPLIT_SETTLEMENT", json.dumps(dec_payload), "测试AA", "2026-12-29T00:00:00+00:00"),
                )
                store.conn.commit()

                rep1 = Reconciler(store).run()
                rep2 = Reconciler(store).run()
                self.assertEqual(rep1["monthly"], rep2["monthly"])
                self.assertEqual(rep1["travel_summary"]["net_cents"], 216837)
                self.assertEqual(rep1["travel_summary"]["receivable_balance_cents"], 0)
                # 个人收入必须严格为 0
                inc_total = store.conn.execute("SELECT COALESCE(SUM(amount_cents),0) FROM ledger_entries WHERE entry_type='收入'").fetchone()[0]
                self.assertEqual(inc_total, 0)
                # 应收款项净流出 - 净流入 - 应收支出(旅行) = AA 待收 200 元
                rec_in = store.conn.execute("SELECT COALESCE(SUM(amount_cents),0) FROM ledger_entries WHERE entry_type='转账' AND account_to='应收款项'").fetchone()[0]
                rec_out = store.conn.execute("SELECT COALESCE(SUM(amount_cents),0) FROM ledger_entries WHERE entry_type='转账' AND account_from='应收款项'").fetchone()[0]
                rec_exp = store.conn.execute("SELECT COALESCE(SUM(amount_cents),0) FROM ledger_entries WHERE entry_type='支出' AND account_from='应收款项'").fetchone()[0]
                self.assertEqual(rec_in - rec_out - rec_exp, 20000)
                # 单次分摊决定不得自动升级为通用学习规则
                lr_cnt = store.conn.execute("SELECT COUNT(*) FROM learned_rules").fetchone()[0]
                self.assertEqual(lr_cnt, 0)

    def test_merged_checkout_d0_and_bijection_d2_and_zero_score_repay_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                self._ingest(
                    store, "spdb", "浦发信用卡", "spdb_credit",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        # D0 目标：两笔子单 30 + 20 合并实扣 50
                        RawRecord(1, "spdb_credit", "浦发信用卡", "2026-05-10", direction="OUT", amount_cents=5000, raw_sign=1, card_last4="0001", product_desc="支付宝合并"),
                        # D2 目标：同日同额 2 笔 15 元
                        RawRecord(2, "spdb_credit", "浦发信用卡", "2026-05-11", direction="OUT", amount_cents=1500, raw_sign=1, card_last4="0001", product_desc="支付宝A"),
                        RawRecord(3, "spdb_credit", "浦发信用卡", "2026-05-11", direction="OUT", amount_cents=1500, raw_sign=1, card_last4="0001", product_desc="支付宝B"),
                        # 还款：同日同额存在无转账语义的普通储蓄卡消费 -> 不得误吞
                        RawRecord(4, "spdb_credit", "浦发信用卡", "2026-05-20", direction="IN", amount_cents=8888, raw_sign=-1, card_last4="0001", product_desc="跨行还款"),
                    ],
                )
                self._ingest(
                    store, "ali", "余额宝", "alipay",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "alipay", "余额宝", "2026-05-10", tx_time="12:00:05", direction="OUT", amount_cents=3000, raw_sign=-1, order_id="M1", card_last4="0001", payment_method="浦发银行信用卡(0001)", raw_status="交易成功", counterparty="店1"),
                        RawRecord(2, "alipay", "余额宝", "2026-05-10", tx_time="12:00:05", direction="OUT", amount_cents=2000, raw_sign=-1, order_id="M2", card_last4="0001", payment_method="浦发银行信用卡(0001)", raw_status="交易成功", counterparty="店2"),
                        RawRecord(3, "alipay", "余额宝", "2026-05-11", tx_time="09:00:01", direction="OUT", amount_cents=1500, raw_sign=-1, order_id="K1", card_last4="0001", payment_method="浦发银行信用卡(0001)", raw_status="交易成功", counterparty="早餐1"),
                        RawRecord(4, "alipay", "余额宝", "2026-05-11", tx_time="18:00:01", direction="OUT", amount_cents=1500, raw_sign=-1, order_id="K2", card_last4="0001", payment_method="浦发银行信用卡(0001)", raw_status="交易成功", counterparty="晚餐2"),
                    ],
                )
                self._ingest(
                    store, "abc", "农业银行", "abc_debit",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "abc_debit", "农业银行", "2026-05-20", direction="OUT", amount_cents=8888, raw_sign=-1, balance_after_cents=100000, raw_category="消费", product_desc="超市购物"),
                    ],
                )
                rep = Reconciler(store).run()
                self.assertEqual(rep["unprocessed"], 0)
                st = {
                    r["order_id"]: r["reconcile_disposition"]
                    for r in store.conn.execute("SELECT order_id, reconcile_disposition FROM business_events WHERE order_id IS NOT NULL").fetchall()
                }
                self.assertEqual(st["M1"], "ENRICHED_BANK_TX")
                self.assertEqual(st["M2"], "ENRICHED_BANK_TX")
                self.assertEqual(st["K1"], "ENRICHED_BANK_TX")
                self.assertEqual(st["K2"], "ENRICHED_BANK_TX")
                # 零语义普通消费必须保留为支出，不能被还款吞掉
                tr_repay = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE entry_type='转账' AND account_to='浦发信用卡'").fetchone()[0]
                self.assertEqual(tr_repay, 0)
                abc_exp = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE entry_type='支出' AND account_from='农业银行' AND amount_cents=8888").fetchone()[0]
                self.assertEqual(abc_exp, 1)

    def test_frozen_transfer_partner_and_cross_month_travel_and_refund_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                # 共同旅行：7月出资 3000，8月返还 800（净支出 2200）
                self._ingest(
                    store, "ali", "余额宝", "alipay",
                    [StatementPeriod("2026-05-01", "2026-08-31")],
                    [
                        RawRecord(1, "alipay", "余额宝", "2026-07-10", direction="OUT", amount_cents=300000, raw_sign=-1, order_id="TD1", raw_status="交易成功", counterparty="小荷包X"),
                        RawRecord(2, "alipay", "余额宝", "2026-08-05", direction="IN", amount_cents=80000, raw_sign=1, order_id="TR1", raw_status="提现成功", counterparty="小荷包X"),
                        # 已核对原单 5 月消费 500
                        RawRecord(3, "alipay", "余额宝", "2026-05-10", direction="OUT", amount_cents=50000, raw_sign=-1, order_id="OLD_O1", raw_status="交易成功", counterparty="百货店"),
                    ],
                )
                self._ingest(
                    store, "boc", "宁波银行", "boc_debit",
                    [StatementPeriod("2026-05-01", "2026-08-31")],
                    [
                        RawRecord(1, "boc_debit", "宁波银行", "2026-08-05", direction="IN", amount_cents=80000, raw_sign=1, balance_after_cents=180000, product_desc="支付宝提现"),
                    ],
                )
                # 5月转账：储蓄卡 -> 信用卡还款
                self._ingest(
                    store, "abc", "农业银行", "abc_debit",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "abc_debit", "农业银行", "2026-05-15", direction="OUT", amount_cents=100000, raw_sign=-1, balance_after_cents=500000, raw_category="跨行转出", product_desc="中信信用卡还款"),
                    ],
                )
                self._ingest(
                    store, "citic", "中信信用卡", "citic_credit",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "citic_credit", "中信信用卡", "2026-05-15", direction="IN", amount_cents=100000, raw_sign=-1, product_desc="跨行还款"),
                    ],
                )
                Reconciler(store).run()
                # 核实冻结 5 月和 7 月批次
                for ym in ("2026-05", "2026-07"):
                    b = store.create_import_batch(ym, os.path.join(tmp, ym))
                    store.mark_batch_pending_verify(b["batch_id"])
                    store.verify_batch(b["batch_id"])

                # 6 月收到已冻结原单 OLD_O1 的新退款 -> 必须转 NEEDS_REVIEW，不能静默吞掉
                self._ingest(
                    store, "ali2", "余额宝", "alipay",
                    [StatementPeriod("2026-06-01", "2026-06-30")],
                    [
                        RawRecord(1, "alipay", "余额宝", "2026-06-02", direction="NEUTRAL", amount_cents=10000, raw_sign=1, order_id="OLD_O1_R", parent_order_id="OLD_O1", raw_status="退款成功", raw_category="退款"),
                    ],
                )
                rep = Reconciler(store).run()
                self.assertEqual(rep["unprocessed"], 0)
                # 1) 5月转账另一端（中信还款 IN）未再次生成收入/转账
                citic_dup = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE account_from='中信信用卡'").fetchone()[0]
                self.assertEqual(citic_dup, 0)
                # 2) 7月已冻结，8月返还与结算仍正常存在且不重复
                aug_tr = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE entry_type='转账' AND account_to='宁波银行' AND SUBSTR(entry_date,1,7)='2026-08'").fetchone()[0]
                aug_exp = store.conn.execute("SELECT amount_cents FROM ledger_entries WHERE entry_type='支出' AND account_from='应收款项' AND SUBSTR(entry_date,1,7)='2026-08'").fetchall()
                self.assertEqual(aug_tr, 1)
                self.assertEqual([r[0] for r in aug_exp], [220000])
                # 3) 已冻结原单退款 -> NEEDS_REVIEW
                rf_disp = store.conn.execute("SELECT reconcile_disposition FROM business_events WHERE order_id='OLD_O1_R'").fetchone()[0]
                self.assertEqual(rf_disp, "NEEDS_REVIEW")

    def test_ccb_backfill_post_date_refund_masked_bank_and_wx_exact_refund(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                # 1) 建行信用卡 2026-05 账期 4 月末消费补录进 2026-05 批次
                self._ingest(
                    store, "ccb", "建行信用卡", "ccb_credit",
                    [StatementPeriod("2026-04-24", "2026-05-23", "2026-05")],
                    [
                        RawRecord(1, "ccb_credit", "建行信用卡", "2026-04-23", post_date="2026-04-24", billing_period="2026-05", direction="OUT", amount_cents=94752, raw_sign=1, card_last4="0001", product_desc="消费A"),
                        RawRecord(2, "ccb_credit", "建行信用卡", "2026-05-10", post_date="2026-05-10", billing_period="2026-05", direction="IN", amount_cents=45097, raw_sign=-1, card_last4="0001", product_desc="支付宝退货"),
                    ],
                )
                # 2) 中信信用卡使用 post_date 记实际退款日
                self._ingest(
                    store, "citic", "中信信用卡", "citic_credit",
                    [StatementPeriod("2026-07-01", "2026-08-31", "2026-08")],
                    [
                        RawRecord(1, "citic_credit", "中信信用卡", "2026-07-08", post_date="2026-08-14", billing_period="2026-08", direction="IN", amount_cents=10800, raw_sign=-1, card_last4="0002", product_desc="退款"),
                    ],
                )
                # 3) 支付宝：遮蔽父单号但建行端有同额 IN + 中信跨月 post_date 退款
                self._ingest(
                    store, "ali", "余额宝", "alipay",
                    [StatementPeriod("2026-04-20", "2026-08-31")],
                    [
                        RawRecord(1, "alipay", "余额宝", "2026-05-10", direction="NEUTRAL", amount_cents=45097, raw_sign=1, order_id="MASK*1_R", parent_order_id="MASK*1", payment_method="建设银行信用卡(0001)", raw_status="退款成功", raw_category="退款"),
                        RawRecord(2, "alipay", "余额宝", "2026-07-08", direction="OUT", amount_cents=10800, raw_sign=-1, order_id="CT_P1", payment_method="中信银行信用卡(0002)", raw_status="交易成功", counterparty="商户C"),
                        RawRecord(3, "alipay", "余额宝", "2026-08-14", direction="NEUTRAL", amount_cents=10800, raw_sign=1, order_id="CT_P1_R", parent_order_id="CT_P1", payment_method="中信银行信用卡(0002)", raw_status="退款成功", raw_category="退款"),
                    ],
                )
                # 4) 微信钱包全额退款精确同额消歧（商户名略有不同且存在其他大额退款）
                self._ingest(
                    store, "wx", "微信", "wechat",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "wechat", "微信", "2026-05-02", direction="OUT", amount_cents=50000, raw_sign=-1, order_id="WX_BIG", payment_method="零钱通", raw_status="已全额退款", counterparty="其他商户"),
                        RawRecord(2, "wechat", "微信", "2026-05-17", direction="OUT", amount_cents=8700, raw_sign=-1, order_id="WX_O", payment_method="零钱通", raw_status="已全额退款", counterparty="美团"),
                        RawRecord(3, "wechat", "微信", "2026-05-17", direction="IN", amount_cents=8700, raw_sign=1, order_id="WX_R", payment_method="零钱通", raw_category="美团平台商户-退款", raw_status="已全额退款", counterparty="美团"),
                    ],
                )
                # 5) 银行卡未匹配原单的直接退款 -> 正常入账为 其他收入/退款
                self._ingest(
                    store, "abc", "农业银行", "abc_debit",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "abc_debit", "农业银行", "2026-05-20", direction="IN", amount_cents=23514, raw_sign=1, balance_after_cents=100000, raw_category="转存", product_desc="商户退款"),
                    ],
                )

                rep = Reconciler(store, cutoff_date="2026-05-01").run()
                self.assertEqual(rep["unprocessed"], 0)
                st = {
                    r["order_id"]: r["reconcile_disposition"]
                    for r in store.conn.execute("SELECT order_id, reconcile_disposition FROM business_events WHERE order_id IS NOT NULL").fetchall()
                }
                self.assertEqual(st["MASK*1_R"], "ENRICHED_BANK_TX")
                self.assertEqual(st["CT_P1_R"], "ENRICHED_BANK_TX")
                self.assertEqual(st["WX_R"], "OFFSET_BY_REFUND")

                # 建行 04-23 跨期补录进入 2026-05 批次
                b_may = store.create_import_batch("2026-05", os.path.join(tmp, "out_may"))
                ccb_may = store.conn.execute(
                    "SELECT entry_date, amount_cents FROM ledger_entries WHERE batch_id=? AND account_from='建行信用卡' AND entry_type='支出'",
                    (b_may["batch_id"],),
                ).fetchall()
                self.assertEqual([(r[0], r[1]) for r in ccb_may], [("2026-04-23", 94752)])

                # 农行未匹配直接退款入账为 其他收入/退款
                abc_inc = store.conn.execute(
                    "SELECT category_l1, category_l2, amount_cents FROM ledger_entries WHERE account_from='农业银行' AND entry_type='收入'",
                ).fetchone()
                self.assertEqual((abc_inc[0], abc_inc[1], abc_inc[2]), ("其他收入", "退款", 23514))

    def test_verified_bank_enrichment_and_partial_refund_rerun_zero_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                self._ingest(
                    store, "spdb", "浦发信用卡", "spdb_credit",
                    [StatementPeriod("2026-05-01", "2026-05-31", "2026-05")],
                    [
                        RawRecord(1, "spdb_credit", "浦发信用卡", "2026-05-10", direction="OUT", amount_cents=20000, raw_sign=1, card_last4="0001", product_desc="支付宝-商户A"),
                        RawRecord(2, "spdb_credit", "浦发信用卡", "2026-05-12", direction="IN", amount_cents=5000, raw_sign=-1, card_last4="0001", product_desc="支付宝-商户A退款"),
                    ],
                )
                self._ingest(
                    store, "ali", "余额宝", "alipay",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "alipay", "余额宝", "2026-05-10", direction="OUT", amount_cents=20000, raw_sign=-1, order_id="B_O1", card_last4="0001", payment_method="浦发银行信用卡(0001)", raw_status="交易成功", counterparty="商户A"),
                        RawRecord(2, "alipay", "余额宝", "2026-05-12", direction="NEUTRAL", amount_cents=5000, raw_sign=1, order_id="B_O1_R1", parent_order_id="B_O1", card_last4="0001", payment_method="浦发银行信用卡(0001)", raw_status="退款成功", raw_category="退款"),
                    ],
                )
                Reconciler(store).run()
                b = store.create_import_batch("2026-05", os.path.join(tmp, "out_may"))
                self.assertEqual(b["entry_count"], 1)
                self.assertEqual(b["expense_cents"], 15000)
                store.mark_batch_pending_verify(b["batch_id"])
                store.verify_batch(b["batch_id"])

                # 批次 VERIFIED 后重跑：不得新增 PENDING 分录，也不得把旧钱包单/旧退款打回 NEEDS_REVIEW
                rep1 = Reconciler(store).run()
                self.assertEqual(rep1["unprocessed"], 0)
                self.assertEqual(rep1["dispositions"].get("NEEDS_REVIEW", 0), 0)
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE export_status='PENDING'").fetchone()[0], 0)
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE export_status='VERIFIED'").fetchone()[0], 1)

                # 次月针对同一笔已冻结银行原单收到一笔全新退款 -> 仍须准确进入 NEEDS_REVIEW
                self._ingest(
                    store, "spdb2", "浦发信用卡", "spdb_credit",
                    [StatementPeriod("2026-06-01", "2026-06-30", "2026-06")],
                    [
                        RawRecord(1, "spdb_credit", "浦发信用卡", "2026-06-05", direction="IN", amount_cents=3000, raw_sign=-1, card_last4="0001", product_desc="支付宝-商户A退款2"),
                    ],
                )
                self._ingest(
                    store, "ali2", "余额宝", "alipay",
                    [StatementPeriod("2026-06-01", "2026-06-30")],
                    [
                        RawRecord(1, "alipay", "余额宝", "2026-06-05", direction="NEUTRAL", amount_cents=3000, raw_sign=1, order_id="B_O1_R2", parent_order_id="B_O1", card_last4="0001", payment_method="浦发银行信用卡(0001)", raw_status="退款成功", raw_category="退款"),
                    ],
                )
                rep2 = Reconciler(store).run()
                self.assertEqual(rep2["unprocessed"], 0)
                new_bank_rf = store.conn.execute("SELECT reconcile_disposition FROM business_events WHERE product_desc='支付宝-商户A退款2'").fetchone()[0]
                self.assertEqual(new_bank_rf, "NEEDS_REVIEW")
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE export_status='PENDING'").fetchone()[0], 0)

    def test_v24_closed_refund_star_poid_installment_and_offset(self):
        """覆盖交易关闭父单退款、购物金*后缀、分期对冲、信用卡商户合并退款、余额宝转出与跨卡OFFSET_GROUP。"""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                self._ingest(
                    store, "ccb", "建行信用卡", "ccb_credit",
                    [StatementPeriod("2026-05-01", "2026-05-31", "2026-05")],
                    [
                        RawRecord(1, "ccb_credit", "建行信用卡", "2026-05-10", direction="OUT", amount_cents=6000, raw_sign=1, card_last4="0001", product_desc="支付宝-商户M"),
                        RawRecord(2, "ccb_credit", "建行信用卡", "2026-05-10", direction="IN", amount_cents=6000, raw_sign=-1, card_last4="0001", product_desc="支付宝-支付宝-消费"),
                        RawRecord(3, "ccb_credit", "建行信用卡", "2026-05-12", direction="OUT", amount_cents=50000, raw_sign=1, card_last4="0001", product_desc="支付宝-购物金商户"),
                        RawRecord(4, "ccb_credit", "建行信用卡", "2026-05-12", direction="IN", amount_cents=45000, raw_sign=-1, card_last4="0001", product_desc="支付宝-购物金商户"),
                    ],
                )
                self._ingest(
                    store, "ali", "余额宝", "alipay",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "alipay", "余额宝", "2026-05-10", direction="OUT", amount_cents=6000, raw_sign=-1, order_id="CL1", card_last4="0001", payment_method="建设银行信用卡(0001)", raw_status="交易关闭", counterparty="店铺M"),
                        RawRecord(2, "alipay", "余额宝", "2026-05-10", direction="NEUTRAL", amount_cents=6000, raw_sign=1, order_id="CL1_R", parent_order_id="CL1", card_last4="0001", payment_method="建设银行信用卡(0001)", raw_status="退款成功", raw_category="退款"),
                        RawRecord(3, "alipay", "余额宝", "2026-05-12", direction="OUT", amount_cents=50000, raw_sign=-1, order_id="SC1", card_last4="0001", payment_method="建设银行信用卡(0001)", raw_status="交易成功", counterparty="购物金"),
                        RawRecord(4, "alipay", "余额宝", "2026-05-12", direction="NEUTRAL", amount_cents=45000, raw_sign=1, order_id="SC1*sub_R", parent_order_id="SC1*sub", card_last4="0001", payment_method="建设银行信用卡(0001)", raw_status="退款成功", raw_category="退款"),
                        RawRecord(5, "alipay", "余额宝", "2026-05-15", direction="NEUTRAL", amount_cents=1200, raw_sign=0, order_id="WD1", payment_method="农业银行储蓄卡(0002)", raw_status="交易成功", raw_category="投资理财", product_desc="余额宝-转出到银行卡"),
                    ],
                )
                self._ingest(
                    store, "abc", "农业银行", "abc_debit",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "abc_debit", "农业银行", "2026-05-15", direction="IN", amount_cents=1200, raw_sign=1, product_desc="银联入账 支付宝"),
                        RawRecord(2, "abc_debit", "农业银行", "2026-05-18", direction="IN", amount_cents=10200, raw_sign=1, product_desc="费用报销"),
                        RawRecord(3, "abc_debit", "农业银行", "2026-05-20", direction="IN", amount_cents=50000, raw_sign=1, product_desc="张颖转入"),
                        RawRecord(4, "abc_debit", "农业银行", "2026-05-22", direction="IN", amount_cents=10000, raw_sign=1, product_desc="其他 股权抛售款"),
                    ],
                )
                self._ingest(
                    store, "cmb_c", "招商信用卡", "cmb_credit",
                    [StatementPeriod("2026-05-01", "2026-05-31", "2026-05")],
                    [
                        RawRecord(1, "cmb_credit", "招商信用卡", "2026-05-16", direction="OUT", amount_cents=6968, raw_sign=1, product_desc="云闪付-京东平台商户"),
                        RawRecord(2, "cmb_credit", "招商信用卡", "2026-05-17", direction="IN", amount_cents=100, raw_sign=-1, product_desc="京东平台商户"),
                        RawRecord(3, "cmb_credit", "招商信用卡", "2026-05-17", direction="IN", amount_cents=6868, raw_sign=-1, product_desc="京东平台商户"),
                    ],
                )
                self._ingest(
                    store, "citic", "中信信用卡", "citic_credit",
                    [StatementPeriod("2026-05-01", "2026-05-31", "2026-05")],
                    [
                        RawRecord(1, "citic_credit", "中信信用卡", "2026-05-18", direction="OUT", amount_cents=10000, raw_sign=1, product_desc="网银在线-智谱"),
                        RawRecord(2, "citic_credit", "中信信用卡", "2026-05-19", direction="OUT", amount_cents=20000, raw_sign=1, product_desc="网银在线-某店"),
                        RawRecord(3, "citic_credit", "中信信用卡", "2026-05-19", direction="OUT", amount_cents=20000, raw_sign=1, product_desc="分期退货-银联"),
                        RawRecord(4, "citic_credit", "中信信用卡", "2026-05-19", direction="IN", amount_cents=20000, raw_sign=-1, product_desc="转分期-银联分3期"),
                    ],
                )
                # 写入跨卡 OFFSET_GROUP（含红包结余 2.00 元）和 TRANSFER_EVENT
                abc_reimb = store.conn.execute("SELECT id FROM business_events WHERE product_desc='费用报销'").fetchone()[0]
                abc_fam = store.conn.execute("SELECT id FROM business_events WHERE product_desc='张颖转入'").fetchone()[0]
                citic_zp = store.conn.execute("SELECT id FROM business_events WHERE product_desc='网银在线-智谱'").fetchone()[0]
                with store.conn:
                    store.conn.execute(
                        "INSERT INTO review_decisions (decision_key, decision_type, payload_json, note, created_at) VALUES (?, ?, ?, ?, ?)",
                        ("off1", "OFFSET_GROUP", json.dumps({"in_event_ids": [abc_reimb], "out_event_ids": [citic_zp], "bridge_account": "应收款项", "remainder_category_l1": "其他收入", "remainder_category_l2": "抢红包"}), "代垫报销", "2026-05-31T00:00:00Z"),
                    )
                    store.conn.execute(
                        "INSERT INTO review_decisions (decision_key, decision_type, payload_json, note, created_at) VALUES (?, ?, ?, ?, ?)",
                        ("tr1", "TRANSFER_EVENT", json.dumps({"event_id": abc_fam, "counter_account": "家庭支援"}), "家庭转入", "2026-05-31T00:00:00Z"),
                    )

                rep = Reconciler(store).run()
                self.assertEqual(rep["unprocessed"], 0)
                # 建行仅剩购物金净支出 50.00 元
                ccb_exps = store.conn.execute("SELECT amount_cents FROM ledger_entries WHERE account_from='建行信用卡' AND entry_type='支出'").fetchall()
                self.assertEqual([r[0] for r in ccb_exps], [5000])
                # 招商信用卡多笔合并退款完全冲抵 69.68
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE account_from='招商信用卡'").fetchone()[0], 0)
                # 中信分期退货与转分期对冲，保留 1 笔真实消费 200.00
                citic_exps = store.conn.execute("SELECT amount_cents FROM ledger_entries WHERE account_from='中信信用卡' AND entry_type='支出'").fetchall()
                self.assertEqual([r[0] for r in citic_exps], [20000])
                # 余额宝转出到卡记转账 余额宝 -> 农业银行
                wd_tr = store.conn.execute("SELECT COUNT(*) FROM ledger_entries WHERE entry_type='转账' AND account_from='余额宝' AND account_to='农业银行' AND amount_cents=1200").fetchone()[0]
                self.assertEqual(wd_tr, 1)
                # 股权抛售款归入 职业收入/投资收入（不得误命中 张颖转入/其他）
                eq = store.conn.execute("SELECT category_l1, category_l2 FROM ledger_entries WHERE primary_event_id=(SELECT id FROM business_events WHERE product_desc='其他 股权抛售款')").fetchone()
                self.assertEqual((eq[0], eq[1]), ("职业收入", "投资收入"))
                # 应收款项严格归零，红包差额 2.00 计入 其他收入/抢红包
                rec_bal = store.conn.execute("SELECT SUM(CASE WHEN account_to='应收款项' THEN amount_cents ELSE 0 END) - SUM(CASE WHEN account_from='应收款项' THEN amount_cents ELSE 0 END) FROM ledger_entries").fetchone()[0]
                self.assertEqual(rec_bal, 0)
                rem = store.conn.execute("SELECT category_l1, category_l2, amount_cents FROM ledger_entries WHERE entry_type='收入' AND amount_cents=200").fetchone()
                self.assertEqual((rem[0], rem[1], rem[2]), ("其他收入", "抢红包", 200))

    def test_classifier_guards_against_taocan_and_generic_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                from classifier import Classifier
                clf = Classifier(store.conn)
                self.assertEqual(
                    clf.classify({"raw_category": "转账", "counterparty": "AI订阅服务", "product_desc": "codex pro套餐"}, is_income=False)[:2],
                    ("休闲娱乐", "会员"),
                )
                self.assertEqual(
                    clf.classify({"raw_category": "其他", "counterparty": "某商户", "product_desc": "其他活动入账"}, is_income=True)[:2],
                    ("其他收入", "意外来钱"),
                )
                self.assertEqual(
                    clf.classify({"raw_category": "返现", "counterparty": "银行", "product_desc": "1元立返金"}, is_income=True)[:2],
                    ("其他收入", "抢红包"),
                )

    def test_unionpay_cc_repay_and_self_transfer_with_loan_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db) as store:
                self._ingest(
                    store, "abc", "农业银行", "abc",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "abc", "农业银行", "2026-05-10", direction="OUT", amount_cents=171205, raw_sign=1, raw_category="消费", product_desc="消费 马燥 X000000001"),
                        RawRecord(2, "abc", "农业银行", "2026-05-12", direction="OUT", amount_cents=100000, raw_sign=1, raw_category="转支", product_desc="转支 马燥 E000000002 掌上银行 招商贷款利息"),
                    ],
                )
                self._ingest(
                    store, "spdb", "浦发信用卡", "spdb_credit",
                    [StatementPeriod("2026-05-01", "2026-05-31", "2026-05")],
                    [
                        RawRecord(1, "spdb_credit", "浦发信用卡", "2026-05-10", direction="IN", amount_cents=171205, raw_sign=-1, product_desc="银联入账/马燥/6228****1970-银联代付"),
                    ],
                )
                self._ingest(
                    store, "cmb_debit", "招商储蓄卡", "cmb_debit",
                    [StatementPeriod("2026-05-01", "2026-05-31")],
                    [
                        RawRecord(1, "cmb_debit", "招商储蓄卡", "2026-05-12", direction="IN", amount_cents=100000, raw_sign=1, raw_category="汇入汇款", counterparty="马燥 6228480000000001970", product_desc="汇入汇款 马燥"),
                    ],
                )

                rep = Reconciler(store).run()
                self.assertEqual(rep["unprocessed"], 0)
                trs = store.conn.execute(
                    "SELECT entry_type, account_from, account_to, amount_cents FROM ledger_entries ORDER BY entry_date, amount_cents"
                ).fetchall()
                self.assertEqual(
                    [(r[0], r[1], r[2], r[3]) for r in trs],
                    [
                        ("转账", "农业银行", "浦发信用卡", 171205),
                        ("转账", "农业银行", "招商储蓄卡", 100000),
                    ],
                )

    def test_classifier_non_row_factory_and_new_keywords(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "t.db")
            with LedgerStore(db):
                pass
            import sqlite3
            raw_conn = sqlite3.connect(db)
            try:
                from classifier import Classifier
                clf = Classifier(raw_conn)
                self.assertEqual(
                    clf.classify({"raw_category": "转账", "counterparty": "某买家", "product_desc": "极氪极分94折发红包"}, is_income=True)[:2],
                    ("其他收入", "卖二手回血"),
                )
                self.assertEqual(
                    clf.classify({"raw_category": "商户消费", "counterparty": "兄弟鲜果", "product_desc": "美团外卖"}, is_income=False)[:2],
                    ("食品酒水", "水果零食"),
                )
                self.assertEqual(
                    clf.classify({"raw_category": "商户消费", "counterparty": "某果业", "product_desc": "淘宝闪购"}, is_income=False)[:2],
                    ("食品酒水", "水果零食"),
                )
                self.assertEqual(
                    clf.classify({"raw_category": "商户消费", "counterparty": "某店铺", "product_desc": "复合维生素b片"}, is_income=False)[:2],
                    ("医疗保健", "药品费"),
                )
            finally:
                raw_conn.close()


if __name__ == "__main__":
    unittest.main()
