"""
建设银行信用卡（CCB Credit）解析器
解析建设银行信用卡PDF及原始 .eml HTML 账单邮件（支持千分位、双日期与 V2 无损入库）
"""
import email
import os
import re
from email import policy
from html.parser import HTMLParser
from typing import List, Optional, Tuple
import pdfplumber
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class _HTMLTableRowExtractor(HTMLParser):
    """提取 HTML 邮件中的所有 <tr><td> 文本行。"""

    def __init__(self):
        super().__init__()
        self.rows: List[List[str]] = []
        self._cur: List[str] = []
        self._in_cell = False
        self._buf: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._cur = []
        elif tag in ("td", "th"):
            self._in_cell = True
            self._buf = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._in_cell:
            cell_text = " ".join("".join(self._buf).split())
            self._cur.append(cell_text)
            self._in_cell = False
        elif tag == "tr" and self._cur:
            self.rows.append(self._cur)

    def handle_data(self, data):
        if self._in_cell:
            self._buf.append(data)


class CCBCreditParser(BaseParser):
    """
    建设银行信用卡解析器
    支持PDF格式与原始 .eml HTML 电子账单邮件
    """

    INSTITUTION = "ccb_credit"
    PDF_TX_RE = re.compile(
        r"^(\d{4}-\d{2}-\d{2})\s+(\d{4}-\d{2}-\d{2})\s+(\d{4})\s+(.+?)\s+CNY\s+([+-]?[\d,]+\.\d{2})\s+CNY\s+([+-]?[\d,]+\.\d{2})$"
    )

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "建行信用卡"

    def _extract_pdf_data(self, file_path: str) -> Tuple[Optional[StatementPeriod], List[dict]]:
        raw_lines = []
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    raw_lines.extend(text.split("\n"))

        period: Optional[StatementPeriod] = None
        for line in raw_lines:
            m = re.search(r"Statement Cycle\s+(\d{4})/(\d{2})/(\d{2})-(\d{4})/(\d{2})/(\d{2})", line)
            if not m:
                m = re.search(r"(\d{4})/(\d{2})/(\d{2})-(\d{4})/(\d{2})/(\d{2})", line)
            if m:
                p_start = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
                p_end = f"{m.group(4)}-{m.group(5)}-{m.group(6)}"
                period = StatementPeriod(
                    period_start=p_start,
                    period_end=p_end,
                    billing_period=f"{m.group(4)}-{m.group(5)}",
                    statement_date=p_end,
                )
                break

        rows = []
        in_section = False
        for line in raw_lines:
            if "[人民币账户]" in line or "RMB Account" in line:
                in_section = True
                continue
            if "结束" in line and "End" in line:
                break
            if not in_section:
                continue
            m = self.PDF_TX_RE.match(line.strip())
            if m:
                amount_cents, raw_sign = self.parse_cents(m.group(5))
                rows.append({
                    "tx_date": m.group(1),
                    "post_date": m.group(2),
                    "card_last4": m.group(3),
                    "description": m.group(4).strip(),
                    "amount_cents": amount_cents,
                    "raw_sign": raw_sign,
                    "original_line": line,
                })
        return period, rows

    def _extract_eml_data(self, file_path: str) -> Tuple[Optional[StatementPeriod], List[dict]]:
        with open(file_path, "rb") as f:
            msg = email.message_from_binary_file(f, policy=policy.default)

        html_body = ""
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() == "text/html":
                    payload = part.get_payload(decode=True)
                    charset = part.get_content_charset() or "utf-8"
                    html_body = payload.decode(charset, errors="replace")
                    break
        else:
            payload = msg.get_payload(decode=True)
            charset = msg.get_content_charset() or "utf-8"
            html_body = payload.decode(charset, errors="replace") if payload else ""

        if not html_body:
            raise ValueError(f"建行信用卡 .eml 邮件不含 HTML 正文: {file_path}")

        ext = _HTMLTableRowExtractor()
        ext.feed(html_body)

        period: Optional[StatementPeriod] = None
        rows: List[dict] = []
        for r in ext.rows:
            joined = " ".join(r)
            if period is None:
                m_cyc = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})\s*[-~至到]\s*(\d{4})[-/](\d{2})[-/](\d{2})", joined)
                if m_cyc and ("账单周期" in joined or "Statement" in joined):
                    p_start = f"{m_cyc.group(1)}-{m_cyc.group(2)}-{m_cyc.group(3)}"
                    p_end = f"{m_cyc.group(4)}-{m_cyc.group(5)}-{m_cyc.group(6)}"
                    period = StatementPeriod(
                        period_start=p_start,
                        period_end=p_end,
                        billing_period=f"{m_cyc.group(4)}-{m_cyc.group(5)}",
                        statement_date=p_end,
                    )
            if (
                len(r) >= 8
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r[0])
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r[1])
                and re.fullmatch(r"\d{4}", r[2])
            ):
                amount_cents, raw_sign = self.parse_cents(r[5])
                rows.append({
                    "tx_date": r[0],
                    "post_date": r[1],
                    "card_last4": r[2],
                    "description": r[3].strip(),
                    "amount_cents": amount_cents,
                    "raw_sign": raw_sign,
                    "original_line": joined,
                })

        return period, rows

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：支持建行信用卡 PDF 与原始 .eml HTML 邮件。
        """
        ext = os.path.splitext(file_path)[1].lower()
        if ext == ".eml":
            period, raw_rows = self._extract_eml_data(file_path)
        else:
            period, raw_rows = self._extract_pdf_data(file_path)

        bp = period.billing_period if period else None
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
                billing_period=bp,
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
            balance_check_note=f"建行信用卡 {bp or ''} ({ext}) 共 {len(records)} 笔",
        )

    def parse(self, file_path: str) -> BankStatement:
        """解析建行信用卡PDF/EML账单文件（旧版两阶段转换兼容）。"""
        print(f"开始解析建行信用卡账单：{file_path}")
        ext = os.path.splitext(file_path)[1].lower()
        if ext == ".eml":
            period, raw_rows = self._extract_eml_data(file_path)
        else:
            period, raw_rows = self._extract_pdf_data(file_path)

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
            bank_name="建设银行",
            account_name=self.account_name,
            account_number="",
            statement_period=(period.billing_period if period else "") or "",
            transactions=transactions,
        )

    def _process_refunds(self, raw_transactions: List[dict]) -> List[Transaction]:
        expenses = []
        refunds = []
        skip_count = 0

        for tx in raw_transactions:
            desc = tx["description"]
            amount = tx["amount"]
            if amount < 0 and "还款" in desc:
                skip_count += 1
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
                merchant = self._extract_merchant(exp["description"])
                result.append(Transaction(
                    date=exp["date"],
                    category=category,
                    subcategory=subcategory,
                    account=self.account_name,
                    amount=abs(exp["amount"]),
                    description=exp["description"],
                    transaction_type="支出",
                    merchant=merchant,
                ))

        for i, ref in enumerate(refunds):
            if i not in matched_refund_indices:
                merchant = self._extract_merchant(ref["description"])
                result.append(Transaction(
                    date=ref["date"],
                    category="其他收入",
                    subcategory="退款",
                    account=self.account_name,
                    amount=abs(ref["amount"]),
                    description=ref["description"] + " (未匹配退款)",
                    transaction_type="收入",
                    merchant=merchant,
                ))

        print(f"  跳过还款: {skip_count} 笔")
        print(f"  对冲退款: {len(matched_refund_indices)} 笔")
        return result

    def _extract_merchant(self, description: str) -> str:
        for prefix in ["支付宝-支付宝-消费-", "支付宝-", "微信支付-", "财付通-", "云闪付-"]:
            if prefix in description:
                description = description.split(prefix)[-1]
                break
        match = re.search(r"(?:跨行消费|消费)\s+(.+)$", description)
        if match:
            description = match.group(1)
        description = re.sub(r"退款|退货|撤销", "", description)
        return description.strip()

    def _categorize(self, description: str, is_income: bool) -> Tuple[str, str]:
        desc_lower = description.lower()
        if not is_income:
            if any(k in desc_lower for k in ["饿了么", "拉扎斯", "美团", "三快", "叮咚", "盒马", "买菜", "餐", "食品"]):
                return "食品酒水", "早午晚餐"
            if any(k in desc_lower for k in ["滴滴", "高德", "打车", "出行", "地铁", "公交"]):
                return "行车交通", "打车租车"
            if any(k in desc_lower for k in ["淘宝", "天猫", "京东", "拼多多", "小红书"]):
                return "居家物业", "日常用品"
            if any(k in desc_lower for k in ["药房", "药店", "医院", "诊所"]):
                return "医疗保健", "药品费"
            if "加油" in desc_lower:
                return "行车交通", "油费"
            if any(k in desc_lower for k in ["汽车", "车用"]):
                return "行车交通", "私家车费用"
        return self.match_category(description, is_income)

    def get_supported_extensions(self) -> List[str]:
        return [".pdf", ".eml"]
