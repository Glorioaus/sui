"""
宁波银行（BOC）储蓄卡 PDF 解析器
解析宁波银行「交易流水」PDF（行式格式，提取交易后余额并执行相邻余额连续性校验）
"""
import re
from typing import List, Optional, Tuple
import pdfplumber
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class BOCParser(BaseParser):
    """
    宁波银行储蓄卡 PDF 解析器（交易流水）
    """

    INSTITUTION = "boc_debit"
    TX_RE = re.compile(
        r"^(\d{4}-\d{2}-\d{2})\s+(\S+)\s+\S+\s+(-?[\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s*(.*)$"
    )
    SEPARATOR_RE = re.compile(r"^[—–\-\s]+$")
    SKIP_PREFIXES = (
        "宁波银行", "户 名", "户名", "币 种", "币种", "打印日期",
        "合并统计", "日期 摘要", "人民币 ", "第", "温馨提示",
        "本交易流水", "生成时间",
    )
    GIFT_KEYWORDS = ["礼金", "满月", "生日", "出生", "结婚", "份子", "送节", "过节"]

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "宁波银行"

    def _parse_header(self, file_path: str) -> Tuple[str, Optional[StatementPeriod]]:
        account_number = ""
        period: Optional[StatementPeriod] = None

        with pdfplumber.open(file_path) as pdf:
            text = pdf.pages[0].extract_text() or ""
            for line in text.split("\n"):
                if not account_number:
                    m = re.search(r"卡\s*号[:：]\s*(\d+)", line)
                    if m:
                        account_number = m.group(1)
                if period is None:
                    m = re.search(r"(\d{4}-\d{2}-\d{2})\s*[—–\-]+\s*(\d{4}-\d{2}-\d{2})", line)
                    if m:
                        period = StatementPeriod(period_start=m.group(1), period_end=m.group(2))

        return account_number, period

    def _extract_lines(self, file_path: str) -> List[str]:
        all_lines: List[str] = []
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                all_lines.extend((page.extract_text() or "").split("\n"))
        return [line.strip() for line in all_lines if line.strip()]

    def _merge_continuation(self, lines: List[str]) -> List[str]:
        merged: List[str] = []
        for line in lines:
            if self.SEPARATOR_RE.match(line):
                continue
            if self.TX_RE.match(line):
                merged.append(line)
                continue
            if any(line.startswith(p) for p in self.SKIP_PREFIXES):
                continue
            if merged and len(line) <= 10:
                merged[-1] = merged[-1].rstrip() + line
        return merged

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：保留全部流水与交易后余额，并做正序相邻余额连续性校验。
        """
        account_number, period = self._parse_header(file_path)
        card_last4 = self.extract_last4(account_number)
        lines = self._extract_lines(file_path)
        merged = self._merge_continuation(lines)

        records: List[RawRecord] = []
        for idx, line in enumerate(merged, 1):
            m = self.TX_RE.match(line)
            if not m:
                continue
            tx_date = m.group(1)
            summary = m.group(2)
            amount_cents, raw_sign = self.parse_cents(m.group(3))
            bal_cents, bal_sign = self.parse_cents(m.group(4))
            if bal_sign < 0:
                bal_cents = -bal_cents

            rest_tokens = self._clean_rest((m.group(5) or "").strip())
            description = self._build_description(summary, rest_tokens)
            counterparty = rest_tokens[0] if rest_tokens else None
            direction = "IN" if raw_sign > 0 else ("OUT" if raw_sign < 0 else "NEUTRAL")

            records.append(RawRecord(
                source_row_no=idx,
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
                raw_category=summary,
                counterparty=counterparty,
                product_desc=description,
            ))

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
        """解析宁波银行储蓄卡 PDF 账单文件（旧版两阶段转换兼容）。"""
        print(f"开始解析宁波银行账单：{file_path}")
        account_number, period = self._parse_header(file_path)
        lines = self._extract_lines(file_path)
        merged = self._merge_continuation(lines)

        transactions: List[Transaction] = []
        for line in merged:
            tx = self._parse_line(line)
            if tx:
                transactions.append(tx)

        statement_period = ""
        if period and period.period_start and period.period_end:
            statement_period = f"{period.period_start} 至 {period.period_end}"

        print(f"解析完成，共 {len(transactions)} 条交易记录")
        return BankStatement(
            bank_name="宁波银行",
            account_name=self.account_name,
            account_number=account_number,
            statement_period=statement_period,
            transactions=transactions,
        )

    def _parse_line(self, line: str) -> Optional[Transaction]:
        m = self.TX_RE.match(line)
        if not m:
            return None

        date_str = m.group(1)
        summary = m.group(2)
        amount_cents, raw_sign = self.parse_cents(m.group(3))
        if amount_cents == 0:
            return None

        rest_tokens = self._clean_rest((m.group(5) or "").strip())
        description = self._build_description(summary, rest_tokens)

        if summary == "银转证":
            return Transaction(
                date=date_str,
                category="转账",
                subcategory="",
                account=self.account_name,
                amount=amount_cents / 100.0,
                description=description,
                transaction_type="转账",
                transfer_to_account="股票账户",
            )

        is_income = raw_sign > 0
        category, subcategory = self._apply_rules(summary, rest_tokens, is_income)
        if category is None:
            category, subcategory = self.match_category(description, is_income=is_income)

        return Transaction(
            date=date_str,
            category=category,
            subcategory=subcategory,
            account=self.account_name,
            amount=amount_cents / 100.0,
            description=description,
            transaction_type="收入" if is_income else "支出",
        )

    def _clean_rest(self, rest: str) -> List[str]:
        tokens = []
        for tok in rest.split():
            if tok in ("--", "—", "-"):
                continue
            if re.fullmatch(r"\d{6,}", tok):
                continue
            tokens.append(tok)
        return tokens

    def _build_description(self, summary: str, rest_tokens: List[str]) -> str:
        return " ".join([summary, *rest_tokens]).strip()

    def _apply_rules(self, summary: str, rest_tokens: List[str],
                     is_income: bool) -> Tuple[Optional[str], Optional[str]]:
        text = f"{summary} {' '.join(rest_tokens)}".lower()
        if is_income:
            if "利息" in text:
                return "职业收入", "利息收入"
            if any(k in text for k in ("张颖", "小张")):
                return "张颖转入", "其他"
            if any(k in text for k in ("礼金", "满月", "生日", "结婚", "送节", "过节", "端午")):
                return "其他收入", "礼金收入"
            return None, None
        if any(k in text for k in self.GIFT_KEYWORDS):
            return "人情往来", "送礼请客"
        return None, None

    def get_supported_extensions(self) -> List[str]:
        return [".pdf"]
