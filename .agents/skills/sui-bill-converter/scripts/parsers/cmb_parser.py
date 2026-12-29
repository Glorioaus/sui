"""
招商银行信用卡（CMB）解析器
解析招商银行信用卡PDF格式账单（修复千分位逗号、单日期还款行与跨年年份）
"""
import calendar
import re
from datetime import date, timedelta
from typing import List, Optional, Tuple
import pdfplumber
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class CMBParser(BaseParser):
    """
    招商银行信用卡解析器
    支持PDF格式的信用卡月账单
    """

    INSTITUTION = "cmb_credit"
    # 支持可选交易日（单日期还款行仅有记账日）及千分位金额
    TX_RE = re.compile(
        r"^(?:(\d{1,2}/\d{1,2})\s+)?(\d{1,2}/\d{1,2})\s+(.+?)\s+([+-]?[\d,]+\.\d{2})\s+(\d{4})\s*(.*)?$"
    )

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "招商信用卡"

    def _extract_pdf_text(self, file_path: str) -> List[str]:
        all_lines = []
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    all_lines.extend(text.split("\n"))
        return all_lines

    def _parse_period(self, lines: List[str]) -> Tuple[int, int, Optional[StatementPeriod]]:
        stmt_year = 2026
        stmt_month = 1
        found_ym = False
        stmt_day: Optional[int] = None

        for line in lines[:20]:
            m_full = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", line)
            if m_full and not stmt_day:
                y, mo, d = int(m_full.group(1)), int(m_full.group(2)), int(m_full.group(3))
                if not found_ym:
                    stmt_year, stmt_month, found_ym = y, mo, True
                if y == stmt_year and mo == stmt_month:
                    stmt_day = d
            m_ym = re.search(r"(\d{4})年(\d{1,2})月", line)
            if m_ym and not found_ym:
                stmt_year = int(m_ym.group(1))
                stmt_month = int(m_ym.group(2))
                found_ym = True

        period: Optional[StatementPeriod] = None
        if found_ym:
            bp = f"{stmt_year}-{str(stmt_month).zfill(2)}"
            if stmt_day:
                end_d = date(stmt_year, stmt_month, stmt_day)
                if stmt_month == 1:
                    py, pm = stmt_year - 1, 12
                else:
                    py, pm = stmt_year, stmt_month - 1
                prev_d = date(py, pm, min(stmt_day, calendar.monthrange(py, pm)[1]))
                start_d = prev_d + timedelta(days=1)
                period = StatementPeriod(
                    period_start=start_d.isoformat(),
                    period_end=end_d.isoformat(),
                    billing_period=bp,
                    statement_date=end_d.isoformat(),
                )
            else:
                period = StatementPeriod(billing_period=bp)

        return stmt_year, stmt_month, period

    @staticmethod
    def _resolve_mmdd(mmdd: str, stmt_year: int, stmt_month: int) -> str:
        m_str, d_str = mmdd.split("/")
        mm, dd = int(m_str), int(d_str)
        if stmt_month == 1 and mm == 12:
            year = stmt_year - 1
        elif stmt_month == 12 and mm == 1:
            year = stmt_year + 1
        else:
            year = stmt_year
        return f"{year}-{str(mm).zfill(2)}-{str(dd).zfill(2)}"

    def _parse_raw_rows(self, lines: List[str], stmt_year: int, stmt_month: int, billing_period: Optional[str]) -> List[dict]:
        rows = []
        for line in lines:
            s = line.strip()
            match = self.TX_RE.match(s)
            if not match:
                continue
            trans_mmdd = match.group(1)  # 单日期还款行为 None
            post_mmdd = match.group(2)
            description = match.group(3).strip()
            amount_str = match.group(4)
            card_last4 = match.group(5)

            post_date = self._resolve_mmdd(post_mmdd, stmt_year, stmt_month)
            raw_tx_date = self._resolve_mmdd(trans_mmdd, stmt_year, stmt_month) if trans_mmdd else None
            tx_date = raw_tx_date if raw_tx_date else post_date

            amount_cents, raw_sign = self.parse_cents(amount_str)
            rows.append({
                "tx_date": tx_date,
                "raw_tx_date": raw_tx_date,
                "post_date": post_date,
                "billing_period": billing_period,
                "card_last4": card_last4,
                "description": description,
                "amount_cents": amount_cents,
                "raw_sign": raw_sign,
                "original_line": s,
            })
        return rows

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：保留全部消费、退款、返现及单日期还款记录。
        """
        lines = self._extract_pdf_text(file_path)
        stmt_year, stmt_month, period = self._parse_period(lines)
        bp = period.billing_period if period else None
        raw_rows = self._parse_raw_rows(lines, stmt_year, stmt_month, bp)

        records: List[RawRecord] = []
        for idx, row in enumerate(raw_rows, 1):
            desc = row["description"]
            raw_sign = row["raw_sign"]
            direction = "IN" if raw_sign < 0 else "OUT"
            records.append(RawRecord(
                source_row_no=idx,
                institution=self.INSTITUTION,
                account_name=self.account_name,
                tx_date=row["tx_date"],
                raw_tx_date=row["raw_tx_date"],
                tx_time=None,
                post_date=row["post_date"],
                billing_period=row["billing_period"],
                direction=direction,
                amount_cents=row["amount_cents"],
                raw_sign=raw_sign,
                balance_after_cents=None,
                card_last4=row["card_last4"],
                counterparty=self._extract_merchant(desc) or None,
                product_desc=desc,
            ))

        return RawStatement(
            institution=self.INSTITUTION,
            account_name=self.account_name,
            periods=[period] if period else [],
            records=records,
            balance_check_ok=None,
            balance_check_note=f"招商信用卡 {bp or ''} 共 {len(records)} 笔",
        )

    def parse(self, file_path: str) -> BankStatement:
        """解析招商信用卡PDF账单文件（旧版两阶段转换兼容）。"""
        print(f"开始解析招商信用卡账单：{file_path}")
        lines = self._extract_pdf_text(file_path)
        stmt_year, stmt_month, period = self._parse_period(lines)
        bp = period.billing_period if period else ""
        raw_rows = self._parse_raw_rows(lines, stmt_year, stmt_month, bp or None)

        legacy_raw = [
            {
                "date": r["post_date"],
                "description": r["description"],
                "amount": (r["raw_sign"] * r["amount_cents"]) / 100.0,
                "original_line": r["original_line"],
            }
            for r in raw_rows
        ]
        transactions = self._process_refunds(legacy_raw)
        print(f"解析完成，共 {len(transactions)} 条交易记录（已对冲退款）")

        return BankStatement(
            bank_name="招商银行",
            account_name=self.account_name,
            account_number="",
            statement_period=bp,
            transactions=transactions,
        )

    def _process_refunds(self, raw_transactions: List[dict]) -> List[Transaction]:
        expenses = []
        refunds = []
        incomes = []
        skip_count = 0

        for tx in raw_transactions:
            desc = tx["description"]
            amount = tx["amount"]

            if "还款" in desc:
                skip_count += 1
                continue

            if amount < 0:
                if any(k in desc for k in ["优惠", "红包", "抵扣", "返现", "奖励"]):
                    incomes.append(tx)
                else:
                    refunds.append(tx)
                continue

            expenses.append(tx)

        matched_expense_indices = set()
        matched_refund_indices = set()

        for ri, refund in enumerate(refunds):
            refund_amount = abs(refund["amount"])
            refund_merchant = self._extract_merchant(refund["description"])
            for ei, expense in enumerate(expenses):
                if ei in matched_expense_indices:
                    continue
                expense_merchant = self._extract_merchant(expense["description"])
                if (
                    abs(expense["amount"] - refund_amount) < 0.01
                    and refund_merchant
                    and expense_merchant
                    and refund_merchant == expense_merchant
                ):
                    matched_expense_indices.add(ei)
                    matched_refund_indices.add(ri)
                    break

        result = []
        for i, exp in enumerate(expenses):
            if i not in matched_expense_indices:
                category, subcategory = self._categorize(exp["description"], False)
                result.append(Transaction(
                    date=exp["date"],
                    category=category,
                    subcategory=subcategory,
                    account=self.account_name,
                    amount=abs(exp["amount"]),
                    description=exp["description"],
                    transaction_type="支出",
                ))

        for i, ref in enumerate(refunds):
            if i not in matched_refund_indices:
                result.append(Transaction(
                    date=ref["date"],
                    category="其他收入",
                    subcategory="退款",
                    account=self.account_name,
                    amount=abs(ref["amount"]),
                    description=ref["description"] + " (未匹配退款)",
                    transaction_type="收入",
                ))

        for inc in incomes:
            result.append(Transaction(
                date=inc["date"],
                category="其他收入",
                subcategory="抢红包",
                account=self.account_name,
                amount=abs(inc["amount"]),
                description=inc["description"],
                transaction_type="收入",
            ))

        print(f"  跳过还款: {skip_count} 笔")
        print(f"  对冲退款: {len(matched_refund_indices)} 笔")
        print(f"  优惠收入: {len(incomes)} 笔")
        return result

    def _extract_merchant(self, description: str) -> str:
        for prefix in ["财付通-", "支付宝-", "微信支付-", "云闪付-"]:
            if prefix in description:
                description = description.replace(prefix, "")
                break
        if "掌上生活优惠商户" in description:
            match = re.search(r"】(.+)$", description)
            if match:
                description = match.group(1)
        description = re.sub(r"退款|退货|撤销", "", description)
        return description.strip()

    def _categorize(self, description: str, is_income: bool) -> Tuple[str, str]:
        desc_lower = description.lower()
        if not is_income:
            if any(k in desc_lower for k in ["肯德基", "麦当劳", "kfc", "manner", "coffee", "咖啡",
                                             "饿了么", "美团", "叮咚", "盒马", "买菜", "餐", "食"]):
                return "食品酒水", "早午晚餐"
            if any(k in desc_lower for k in ["停车", "加油", "滴滴", "高德", "打车", "出行", "地铁", "公交"]):
                return "行车交通", "停车费" if "停车" in desc_lower else "打车租车"
            if any(k in desc_lower for k in ["淘宝", "天猫", "京东", "拼多多", "小红书"]):
                return "居家物业", "日常用品"
            if any(k in desc_lower for k in ["会员", "vip", "订阅"]):
                return "休闲娱乐", "会员"
        return self.match_category(description, is_income)

    def get_supported_extensions(self) -> List[str]:
        return [".pdf"]
