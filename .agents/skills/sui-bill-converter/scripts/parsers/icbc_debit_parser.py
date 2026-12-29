"""
工商银行储蓄卡（ICBC Debit）PDF 解析器
支持内存密码解锁、倾斜水印字符过滤与逐笔相邻余额连续性校验
"""
import os
import re
from typing import List, Optional, Tuple
import pdfplumber
from base_parser import BaseParser
from models import (
    Transaction,
    BankStatement,
    RawRecord,
    RawStatement,
    StatementPeriod,
    StatementLockedError,
)


class ICBCDebitParser(BaseParser):
    """
    工商银行储蓄卡历史明细 PDF 解析器

    密码仅从显式参数 password 或环境变量 SUI_ICBC_PASSWORD 读取，
    绝不落盘、绝不写入日志。未提供密码或密码错误时抛出 StatementLockedError。
    """

    INSTITUTION = "icbc_debit"
    LINE_TX_RE = re.compile(
        r"^(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}:\d{2}))?\s+(.+?)\s+([+-][\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s*(.*)$"
    )

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "工商储蓄卡"

    def _open_pdf(self, file_path: str, password: Optional[str]):
        pwd = password if password is not None else os.environ.get("SUI_ICBC_PASSWORD")
        try:
            return pdfplumber.open(file_path, password=pwd or "")
        except Exception as exc:
            cls_name = exc.__class__.__name__
            if "Password" in cls_name or "password" in str(exc).lower():
                raise StatementLockedError(file_path, self.INSTITUTION, self.account_name) from exc
            raise

    def _parse_header(self, text: str) -> Tuple[Optional[str], Optional[StatementPeriod]]:
        card_last4 = None
        period: Optional[StatementPeriod] = None
        m_card = re.search(r"(?:卡号|账号)[:：]?\s*(\d{10,})", text)
        if m_card:
            card_last4 = self.extract_last4(m_card.group(1))
        m_p = re.search(r"(\d{4}-\d{2}-\d{2})\s*[—–\-至到]+\s*(\d{4}-\d{2}-\d{2})", text)
        if m_p:
            period = StatementPeriod(period_start=m_p.group(1), period_end=m_p.group(2))
        return card_last4, period

    def _extract_from_tables(self, clean_pages, card_last4: Optional[str]) -> List[RawRecord]:
        records: List[RawRecord] = []
        col_map = {}

        for page in clean_pages:
            for table in (page.extract_tables() or []):
                for row in table:
                    if not row:
                        continue
                    cells = [str(c or "").replace("\n", "").strip() for c in row]
                    if not col_map:
                        has_date = any("交易日期" in c for c in cells)
                        has_bal = any("余额" in c for c in cells)
                        has_amt = any(("收入/支出" in c or "发生额" in c or "记账金额" in c or "交易金额" in c) for c in cells)
                        if has_date and has_bal and has_amt:
                            for idx, c in enumerate(cells):
                                if "交易日期" in c:
                                    col_map["date"] = idx
                                elif "摘要" in c:
                                    col_map["summary"] = idx
                                elif "收入/支出" in c or "发生额" in c or "记账金额" in c or "交易金额" in c:
                                    col_map["amount"] = idx
                                elif "余额" in c:
                                    col_map["balance"] = idx
                                elif "对方户名" in c:
                                    col_map["counterparty"] = idx
                                elif "交易场所" in c or "附言" in c:
                                    col_map["place"] = idx
                            continue
                    if not col_map:
                        continue
                    d_idx = col_map["date"]
                    if d_idx >= len(cells):
                        continue
                    d_cell = cells[d_idx]
                    m_d = re.search(r"(\d{4}-\d{2}-\d{2})", d_cell)
                    if not m_d:
                        continue
                    tx_date = m_d.group(1)
                    m_t = re.search(r"(\d{2}:\d{2}:\d{2})", d_cell)
                    tx_time = m_t.group(1) if m_t else None

                    amt_raw = cells[col_map["amount"]] if col_map["amount"] < len(cells) else "0"
                    bal_raw = cells[col_map["balance"]] if col_map["balance"] < len(cells) else ""
                    amount_cents, raw_sign = self.parse_cents(amt_raw)
                    bal_cents, bal_sign = self.parse_cents(bal_raw)
                    if bal_sign < 0:
                        bal_cents = -bal_cents

                    summary = cells[col_map["summary"]] if "summary" in col_map and col_map["summary"] < len(cells) else ""
                    place = cells[col_map["place"]] if "place" in col_map and col_map["place"] < len(cells) else ""
                    cp = cells[col_map["counterparty"]] if "counterparty" in col_map and col_map["counterparty"] < len(cells) else ""
                    desc = " ".join(p for p in (summary, place, cp) if p and p != "-").strip()
                    direction = "IN" if raw_sign > 0 else ("OUT" if raw_sign < 0 else "NEUTRAL")

                    records.append(RawRecord(
                        source_row_no=len(records) + 1,
                        institution=self.INSTITUTION,
                        account_name=self.account_name,
                        tx_date=tx_date,
                        raw_tx_date=tx_date,
                        tx_time=tx_time,
                        post_date=None,
                        billing_period=None,
                        direction=direction,
                        amount_cents=amount_cents,
                        raw_sign=raw_sign,
                        balance_after_cents=(bal_cents if bal_raw else None),
                        card_last4=card_last4,
                        raw_category=summary or None,
                        counterparty=(cp if cp and cp != "-" else None),
                        product_desc=desc,
                    ))
        return records

    def _extract_from_text(self, clean_pages, card_last4: Optional[str]) -> List[RawRecord]:
        records: List[RawRecord] = []
        for page in clean_pages:
            text = page.extract_text() or ""
            for line in text.split("\n"):
                m = self.LINE_TX_RE.match(line.strip())
                if not m:
                    continue
                tx_date = m.group(1)
                tx_time = m.group(2)
                summary = m.group(3).strip()
                amount_cents, raw_sign = self.parse_cents(m.group(4))
                bal_cents, bal_sign = self.parse_cents(m.group(5))
                if bal_sign < 0:
                    bal_cents = -bal_cents
                tail = m.group(6).strip()
                desc = f"{summary} {tail}".strip()
                direction = "IN" if raw_sign > 0 else ("OUT" if raw_sign < 0 else "NEUTRAL")
                records.append(RawRecord(
                    source_row_no=len(records) + 1,
                    institution=self.INSTITUTION,
                    account_name=self.account_name,
                    tx_date=tx_date,
                    raw_tx_date=tx_date,
                    tx_time=tx_time,
                    post_date=None,
                    billing_period=None,
                    direction=direction,
                    amount_cents=amount_cents,
                    raw_sign=raw_sign,
                    balance_after_cents=bal_cents,
                    card_last4=card_last4,
                    raw_category=summary or None,
                    counterparty=tail or None,
                    product_desc=desc,
                ))
        return records

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：内存解密 -> 过滤倾斜水印 -> 表格/行式提取 -> 余额连续性校验。
        """
        with self._open_pdf(file_path, password) as pdf:
            clean_pages = [self.strip_diagonal_watermarks(page) for page in pdf.pages]
            first_text = clean_pages[0].extract_text() or "" if clean_pages else ""
            card_last4, period = self._parse_header(first_text)

            records = self._extract_from_tables(clean_pages, card_last4)
            if not records:
                records = self._extract_from_text(clean_pages, card_last4)

        bal_ok, bal_note = self.verify_adjacent_balances(records)
        periods = [period] if period else []
        if not periods and records:
            dates = [r.tx_date for r in records]
            periods.append(StatementPeriod(period_start=min(dates), period_end=max(dates)))

        return RawStatement(
            institution=self.INSTITUTION,
            account_name=self.account_name,
            periods=periods,
            records=records,
            balance_check_ok=bal_ok,
            balance_check_note=bal_note,
        )

    def parse(self, file_path: str) -> BankStatement:
        """解析工商银行储蓄卡 PDF（旧版两阶段转换兼容）。"""
        print(f"开始解析工商银行储蓄卡账单：{file_path}")
        raw_stmt = self.parse_raw(file_path)

        transactions: List[Transaction] = []
        for r in raw_stmt.records:
            if r.amount_cents == 0:
                continue
            is_income = r.raw_sign > 0
            desc = r.product_desc or ""
            category, subcategory = self.match_category(desc, is_income=is_income)
            transactions.append(Transaction(
                date=r.tx_date,
                category=category,
                subcategory=subcategory,
                account=self.account_name,
                amount=r.amount_cents / 100.0,
                description=desc,
                transaction_type="收入" if is_income else "支出",
            ))

        statement_period = ""
        if raw_stmt.periods and raw_stmt.periods[0].period_start and raw_stmt.periods[0].period_end:
            p = raw_stmt.periods[0]
            statement_period = f"{p.period_start} 至 {p.period_end}"

        print(f"解析完成，共 {len(transactions)} 条交易记录")
        return BankStatement(
            bank_name="工商银行",
            account_name=self.account_name,
            account_number="",
            statement_period=statement_period,
            transactions=transactions,
        )

    def get_supported_extensions(self) -> List[str]:
        return [".pdf"]
