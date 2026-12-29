"""
浦发银行信用卡（SPDB）解析器
解析浦发银行信用卡PDF格式账单（保留双日期、千分位金额、精确账期与首页账务平衡校验）
"""
import calendar
import re
from datetime import date, timedelta
from typing import List, Optional, Tuple
import pdfplumber
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class SPDBParser(BaseParser):
    """
    浦发银行信用卡解析器
    支持PDF格式的信用卡月账单
    """

    INSTITUTION = "spdb_credit"
    TX_RE = re.compile(
        r"^(\d{8})\s+(\d{8})\s+(.+?)\s+(\d{4})\s+[¥￥]?([+-]?[\d,]+\.\d{2})\s+([+-]?[\d,]+\.\d{2})\(CNY\)"
    )

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "浦发信用卡"

    def _extract_pdf_text(self, file_path: str) -> List[str]:
        all_lines = []
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    all_lines.extend(text.split("\n"))
        return all_lines

    def _parse_period(self, lines: List[str]) -> Optional[StatementPeriod]:
        bp: Optional[str] = None
        stmt_day: Optional[int] = None

        for line in lines[:20]:
            if not bp:
                m = re.search(r"(\d{6}).*账单", line)
                if m:
                    p = m.group(1)
                    bp = f"{p[:4]}-{p[4:6]}"
            if stmt_day is None:
                m2 = re.search(r"账单日[:：\s]*(\d{1,2})\b", line)
                if m2:
                    d_val = int(m2.group(1))
                    if 1 <= d_val <= 31:
                        stmt_day = d_val

        if not bp:
            return None
        y, mo = int(bp[:4]), int(bp[5:7])
        if stmt_day:
            end_d = date(y, mo, min(stmt_day, calendar.monthrange(y, mo)[1]))
            if mo == 1:
                py, pm = y - 1, 12
            else:
                py, pm = y, mo - 1
            prev_d = date(py, pm, min(stmt_day, calendar.monthrange(py, pm)[1]))
            start_d = prev_d + timedelta(days=1)
            return StatementPeriod(
                period_start=start_d.isoformat(),
                period_end=end_d.isoformat(),
                billing_period=bp,
                statement_date=end_d.isoformat(),
            )
        return StatementPeriod(billing_period=bp)

    def _check_summary_equation(self, lines: List[str]) -> Tuple[Optional[bool], str]:
        """校验首页：本期应还款总额 == 上期应还款余额 - 已还款金额/其他入账 + 新签金额/其他费用。"""
        for i, line in enumerate(lines[:35]):
            if "Last Statement Balance" in line and "New Charges" in line:
                for nxt in lines[i + 1 : i + 4]:
                    amts = re.findall(r"[¥￥]?\s*([+-]?[\d,]+\.\d{2})", nxt)
                    if len(amts) == 4:
                        vals = [self.parse_cents(a) for a in amts]
                        total_c = vals[0][0] * vals[0][1]
                        last_c = vals[1][0] * vals[1][1]
                        paid_c = vals[2][0] * vals[2][1]
                        new_c = vals[3][0] * vals[3][1]
                        if last_c - paid_c + new_c == total_c:
                            return True, "首页账务平衡式校验通过"
                        return False, "首页账务平衡式校验不通过"
        return None, "未提取到首页账务平衡式"

    def _parse_raw_rows(self, lines: List[str], billing_period: Optional[str]) -> List[dict]:
        rows = []
        for line in lines:
            s = line.strip()
            match = self.TX_RE.match(s)
            if not match:
                continue
            tx_date = self.parse_date(match.group(1))
            post_date = self.parse_date(match.group(2))
            description = match.group(3).strip()
            card_last4 = match.group(4)
            amount_cents, raw_sign = self.parse_cents(match.group(5))
            rows.append({
                "tx_date": tx_date,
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
        V2 无损解析：保留双日期与全部消费、还款、退款、红包抵扣行。
        """
        lines = self._extract_pdf_text(file_path)
        period = self._parse_period(lines)
        bp = period.billing_period if period else None
        raw_rows = self._parse_raw_rows(lines, bp)
        check_ok, check_note = self._check_summary_equation(lines)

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
                raw_tx_date=row["tx_date"],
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
            balance_check_ok=check_ok,
            balance_check_note=check_note,
        )

    def parse(self, file_path: str) -> BankStatement:
        """解析浦发信用卡PDF账单文件（旧版两阶段转换兼容）。"""
        print(f"开始解析浦发信用卡账单：{file_path}")
        lines = self._extract_pdf_text(file_path)
        period = self._parse_period(lines)
        bp = period.billing_period if period else ""
        raw_rows = self._parse_raw_rows(lines, bp or None)

        legacy_raw = [
            {
                "date": r["tx_date"],
                "description": r["description"],
                "amount": (r["raw_sign"] * r["amount_cents"]) / 100.0,
                "original_line": r["original_line"],
            }
            for r in raw_rows
        ]
        transactions = self._process_refunds(legacy_raw)
        print(f"解析完成，共 {len(transactions)} 条交易记录（已对冲退款）")

        return BankStatement(
            bank_name="浦发银行",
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
            if amount < 0 and ("分润金" in desc or "抵扣" in desc):
                incomes.append(tx)
                continue
            if amount > 0 and "分润" in desc and "退还" in desc:
                expenses.append(tx)
                continue
            if amount > 0:
                expenses.append(tx)
            else:
                refunds.append(tx)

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
        print(f"  红包收入: {len(incomes)} 笔")
        return result

    def _extract_merchant(self, description: str) -> str:
        for prefix in ["支付宝-", "微信支付-", "财付通-", "云闪付-"]:
            if prefix in description:
                description = description.replace(prefix, "")
                break
        description = re.sub(r"退款|退货|撤销", "", description)
        return description.strip()

    def _categorize(self, description: str, is_income: bool) -> Tuple[str, str]:
        desc_lower = description.lower()
        if not is_income:
            if any(k in desc_lower for k in ["饿了么", "美团", "叮咚", "盒马", "买菜", "餐", "食"]):
                return "食品酒水", "早午晚餐"
            if any(k in desc_lower for k in ["滴滴", "高德", "打车", "出行", "地铁", "公交"]):
                return "行车交通", "打车租车"
            if any(k in desc_lower for k in ["淘宝", "天猫", "京东", "拼多多", "小红书"]):
                return "居家物业", "日常用品"
            if any(k in desc_lower for k in ["会员", "vip", "订阅"]):
                return "休闲娱乐", "会员"
        return self.match_category(description, is_income)

    def get_supported_extensions(self) -> List[str]:
        return [".pdf"]
