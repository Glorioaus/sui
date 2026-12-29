"""
建设银行储蓄卡（CCB Debit）解析器
支持 7 列 PDF 与新版 9 列 XLS（个人活期账户全部交易明细），均含相邻余额连续性校验
"""
import os
import re
from typing import List, Optional, Tuple
import pdfplumber
import xlrd
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class CCBDebitParser(BaseParser):
    """
    建设银行储蓄卡解析器（PDF & XLS）
    """

    INSTITUTION = "ccb_debit"
    GIFT_KEYWORDS = ["礼金", "生日", "出生", "结婚", "份子", "满月", "升学"]

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "建行储蓄卡"

    def _parse_xls_raw(self, file_path: str) -> RawStatement:
        wb = xlrd.open_workbook(file_path)
        sheet = wb.sheet_by_index(0)

        account_number = ""
        p_start: Optional[str] = None
        p_end: Optional[str] = None
        header_exp_cents: Optional[int] = None
        header_inc_cents: Optional[int] = None
        header_row_idx: Optional[int] = None
        col_map = {}

        for r in range(min(15, sheet.nrows)):
            vals = [str(sheet.cell_value(r, c)).strip() for c in range(sheet.ncols)]
            joined = " ".join(v for v in vals if v)
            if not account_number:
                m_acc = re.search(r"账号[:：]\s*(\d+)", joined)
                if m_acc:
                    account_number = m_acc.group(1)
            if not p_start:
                m_s = re.search(r"起始日期[:：]\s*(\d{8})", joined)
                if m_s:
                    p_start = self.parse_date(m_s.group(1))
            if not p_end:
                m_e = re.search(r"结束日期[:：]\s*(\d{8})", joined)
                if m_e:
                    p_end = self.parse_date(m_e.group(1))
            if header_exp_cents is None:
                m_exp = re.search(r"总支出[:：]\s*([+-]?[\d,]+\.\d{2})", joined)
                if m_exp:
                    header_exp_cents, _ = self.parse_cents(m_exp.group(1))
            if header_inc_cents is None:
                m_inc = re.search(r"总收入[:：]\s*([+-]?[\d,]+\.\d{2})", joined)
                if m_inc:
                    header_inc_cents, _ = self.parse_cents(m_inc.group(1))

            if {"序号", "摘要", "交易日期", "交易金额", "账户余额"}.issubset(set(vals)):
                header_row_idx = r
                col_map = {name: i for i, name in enumerate(vals) if name}
                break

        if header_row_idx is None:
            raise ValueError(f"建行储蓄卡 XLS 未找到必需表头列: {file_path}")

        card_last4 = self.extract_last4(account_number)
        records: List[RawRecord] = []

        for r in range(header_row_idx + 1, sheet.nrows):
            seq_val = str(sheet.cell_value(r, col_map["序号"])).strip()
            if not re.fullmatch(r"\d+(?:\.0)?", seq_val):
                continue

            date_raw = str(sheet.cell_value(r, col_map["交易日期"])).strip()
            if re.fullmatch(r"\d{8}\.0", date_raw):
                date_raw = date_raw[:-2]
            tx_date = self.parse_date(date_raw)

            summary = str(sheet.cell_value(r, col_map["摘要"])).strip()
            amount_cents, raw_sign = self.parse_cents(sheet.cell_value(r, col_map["交易金额"]))
            bal_cents, bal_sign = self.parse_cents(sheet.cell_value(r, col_map["账户余额"]))
            if bal_sign < 0:
                bal_cents = -bal_cents

            loc_idx = col_map.get("交易地点/附言")
            cp_idx = col_map.get("对方账号与户名")
            location = str(sheet.cell_value(r, loc_idx)).strip() if loc_idx is not None else ""
            counterparty = str(sheet.cell_value(r, cp_idx)).strip() if cp_idx is not None else ""

            description = self._build_description(summary, location, counterparty)
            direction = "IN" if raw_sign > 0 else ("OUT" if raw_sign < 0 else "NEUTRAL")

            records.append(RawRecord(
                source_row_no=int(float(seq_val)),
                institution=self.INSTITUTION,
                account_name=self.account_name,
                tx_date=tx_date,
                raw_tx_date=tx_date,
                tx_time=None,
                post_date=None,
                billing_period=None,
                direction=direction,
                amount_cents=amount_cents,
                raw_sign=raw_sign,
                balance_after_cents=bal_cents,
                card_last4=card_last4,
                raw_category=summary or None,
                counterparty=(counterparty if counterparty and counterparty != "/" else None),
                product_desc=description,
            ))

        bal_ok, bal_note = self.verify_adjacent_balances(records)
        if header_exp_cents is not None and header_inc_cents is not None:
            sum_exp = sum(x.amount_cents for x in records if x.raw_sign < 0)
            sum_inc = sum(x.amount_cents for x in records if x.raw_sign > 0)
            totals_ok = (sum_exp == header_exp_cents) and (sum_inc == header_inc_cents)
            if bal_ok is None:
                bal_ok = totals_ok
            else:
                bal_ok = bal_ok and totals_ok
            bal_note = f"{bal_note}; 头部收支合计校验={'通过' if totals_ok else '不通过'}"

        periods: List[StatementPeriod] = []
        if p_start or p_end:
            periods.append(StatementPeriod(period_start=p_start, period_end=p_end))
        elif records:
            dates = [x.tx_date for x in records]
            periods.append(StatementPeriod(period_start=min(dates), period_end=max(dates)))

        return RawStatement(
            institution=self.INSTITUTION,
            account_name=self.account_name,
            periods=periods,
            records=records,
            balance_check_ok=bal_ok,
            balance_check_note=bal_note,
        )

    def _parse_pdf_header(self, file_path: str) -> Tuple[str, Optional[StatementPeriod]]:
        account_number = ""
        period: Optional[StatementPeriod] = None
        with pdfplumber.open(file_path) as pdf:
            text = pdf.pages[0].extract_text() or ""
            for line in text.split("\n"):
                if not account_number:
                    m = re.search(r"账号[:：]\s*(\d+)", line)
                    if m:
                        account_number = m.group(1)
                if period is None:
                    m = re.search(r"起止日期[:：]\s*(\d{8})-(\d{8})", line)
                    if m:
                        s, e = m.group(1), m.group(2)
                        period = StatementPeriod(
                            period_start=f"{s[:4]}-{s[4:6]}-{s[6:8]}",
                            period_end=f"{e[:4]}-{e[4:6]}-{e[6:8]}",
                        )
        return account_number, period

    def _extract_pdf_table_rows(self, file_path: str) -> List[list]:
        rows: List[list] = []
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                for table in (page.extract_tables() or []):
                    for r in table:
                        if not r or r[0] is None:
                            continue
                        first = str(r[0]).strip()
                        if first == "序号" or not re.match(r"^\d+$", first):
                            continue
                        rows.append(r)
        return rows

    def _parse_pdf_raw(self, file_path: str) -> RawStatement:
        account_number, period = self._parse_pdf_header(file_path)
        card_last4 = self.extract_last4(account_number)
        raw_rows = self._extract_pdf_table_rows(file_path)

        records: List[RawRecord] = []
        for idx, row in enumerate(raw_rows, 1):
            seq_str = str(row[0]).strip()
            summary = (row[1] or "").strip() if len(row) > 1 else ""
            date_raw = (row[2] or "").strip() if len(row) > 2 else ""
            tx_date = self.parse_date(date_raw) if date_raw else ""
            amount_cents, raw_sign = self.parse_cents(row[3] if len(row) > 3 else "0")
            bal_cents, bal_sign = self.parse_cents(row[4] if len(row) > 4 else None)
            if bal_sign < 0:
                bal_cents = -bal_cents
            has_bal = len(row) > 4 and str(row[4] or "").strip() != ""
            location = (row[5] or "").strip() if len(row) > 5 else ""
            counterparty = (row[6] or "").strip() if len(row) > 6 else ""

            description = self._build_description(summary, location, counterparty)
            direction = "IN" if raw_sign > 0 else ("OUT" if raw_sign < 0 else "NEUTRAL")

            records.append(RawRecord(
                source_row_no=int(seq_str) if seq_str.isdigit() else idx,
                institution=self.INSTITUTION,
                account_name=self.account_name,
                tx_date=tx_date,
                raw_tx_date=tx_date,
                tx_time=None,
                post_date=None,
                billing_period=None,
                direction=direction,
                amount_cents=amount_cents,
                raw_sign=raw_sign,
                balance_after_cents=(bal_cents if has_bal else None),
                card_last4=card_last4,
                raw_category=summary or None,
                counterparty=(counterparty if counterparty and counterparty != "/" else None),
                product_desc=description,
            ))

        bal_ok, bal_note = self.verify_adjacent_balances(records)
        periods = [period] if period else []
        if not periods and records:
            dates = [x.tx_date for x in records]
            periods.append(StatementPeriod(period_start=min(dates), period_end=max(dates)))

        return RawStatement(
            institution=self.INSTITUTION,
            account_name=self.account_name,
            periods=periods,
            records=records,
            balance_check_ok=bal_ok,
            balance_check_note=bal_note,
        )

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：按扩展名分发 9 列 XLS 与 7 列 PDF。
        """
        ext = os.path.splitext(file_path)[1].lower()
        if ext == ".xls":
            return self._parse_xls_raw(file_path)
        return self._parse_pdf_raw(file_path)

    def parse(self, file_path: str) -> BankStatement:
        """解析建设银行储蓄卡 PDF/XLS 账单文件（旧版两阶段转换兼容）。"""
        print(f"开始解析建设银行储蓄卡账单：{file_path}")
        raw_stmt = self.parse_raw(file_path)

        transactions: List[Transaction] = []
        for r in raw_stmt.records:
            if r.amount_cents == 0:
                continue
            is_income = r.raw_sign > 0
            summary = r.raw_category or ""
            cp = r.counterparty or ""
            desc = r.product_desc or ""
            category, subcategory = self._apply_rules(summary, desc, cp, is_income)
            if category is None:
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
            bank_name="建设银行",
            account_name=self.account_name,
            account_number="",
            statement_period=statement_period,
            transactions=transactions,
        )

    def _build_description(self, summary: str, location: str, counterparty: str) -> str:
        parts = [p for p in (summary, location, counterparty) if p and p != "/"]
        return " ".join(parts)

    def _apply_rules(self, summary: str, location: str,
                     counterparty: str, is_income: bool) -> Tuple[Optional[str], Optional[str]]:
        text = f"{summary} {location} {counterparty}".lower()
        if is_income:
            if "利息" in text:
                return "职业收入", "利息收入"
            return None, None
        if summary == "消费":
            merchant_text = f"{location} {counterparty}".lower()
            if any(k in merchant_text for k in (
                "美团", "饿了么", "拉扎斯", "肯德基", "麦当劳", "kfc",
                "瑞幸", "咖啡", "coffee", "叮咚", "盒马", "买菜", "外卖", "食堂",
            )):
                return "食品酒水", "早午晚餐"
            if any(k in merchant_text for k in ("淘宝", "天猫", "京东", "拼多多", "小红书")):
                return "居家物业", "日常用品"
            if any(k in merchant_text for k in ("滴滴", "高德", "打车", "出行", "地铁", "公交")):
                return "行车交通", "打车租车"
        if summary in ("跨行转出", "转出", "转账", "汇出") and any(k in text for k in self.GIFT_KEYWORDS):
            return "人情往来", "送礼请客"
        return None, None

    def get_supported_extensions(self) -> List[str]:
        return [".pdf", ".xls"]
