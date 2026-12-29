"""
招商银行储蓄卡（CMB Debit）PDF 解析器
解析招商银行交易流水 PDF（含朝朝宝内部划转保留与逐笔相邻余额连续性校验）
"""
import re
from typing import List, Optional, Tuple
import pdfplumber
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class CMBDebitParser(BaseParser):
    """
    招商银行储蓄卡 PDF 解析器
    主行格式: YYYY-MM-DD CNY ±金额 联机余额 交易摘要 对手信息
    """

    INSTITUTION = "cmb_debit"
    TX_RE = re.compile(
        r"^(\d{4}-\d{2}-\d{2})\s+([A-Z]{3})\s+([+-]?[\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+(.*)$"
    )
    SKIP_PREFIXES = (
        "招商银行", "记账日期", "Date", "申请时间", "Verification",
        "名", "户", "账", "开", "币", "第", "页", "温暖提示", "温馨提示",
        "Transaction Statement", "Account", "Balance", "Currency", "————", "---",
        "合", "支", "收",
    )

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "招商储蓄卡"

    def _extract_lines(self, file_path: str) -> List[str]:
        lines: List[str] = []
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                text = page.extract_text() or ""
                for l in text.split("\n"):
                    s = l.strip()
                    if s:
                        lines.append(s)
        return lines

    def _parse_header(self, lines: List[str]) -> Tuple[Optional[str], Optional[StatementPeriod]]:
        account_number = ""
        period: Optional[StatementPeriod] = None
        for line in lines[:20]:
            if not account_number:
                m_acc = re.search(r"账\s*号[:：]\s*(\d+)", line)
                if m_acc:
                    account_number = m_acc.group(1)
            if period is None:
                m_p = re.search(r"(\d{4}-\d{2}-\d{2})\s*--\s*(\d{4}-\d{2}-\d{2})", line)
                if m_p:
                    period = StatementPeriod(period_start=m_p.group(1), period_end=m_p.group(2))
        return self.extract_last4(account_number), period

    NOISE_SUBSTRINGS = (
        "Transaction Amount",
        "应付利息-应付个人活期存款利",
        "应付利息-应付个人活期",
        "提交系统验真",
        "和“明细项”信息",
    )

    def _is_noise_line(self, line: str) -> bool:
        if any(s in line for s in self.NOISE_SUBSTRINGS):
            return True
        if re.match(r"^\d+\s*/\s*\d+$", line.strip()):
            return True
        return False

    def _strip_noise_tail(self, text: str) -> str:
        s = (text or "").strip()
        for tok in self.NOISE_SUBSTRINGS:
            if tok in s:
                s = s.split(tok, 1)[0].strip()
        s = re.sub(r"\s*\d+\s*/\s*\d+\s*$", "", s).strip()
        return s

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：完整保留全部交易流水（含朝朝宝转入/转出）并校验逐笔余额连续性。
        """
        lines = self._extract_lines(file_path)
        card_last4, period = self._parse_header(lines)

        entries: List[dict] = []
        for line in lines:
            if self._is_noise_line(line):
                continue
            m = self.TX_RE.match(line)
            if m:
                tx_date = m.group(1)
                amount_cents, raw_sign = self.parse_cents(m.group(3))
                bal_cents, bal_sign = self.parse_cents(m.group(4))
                if bal_sign < 0:
                    bal_cents = -bal_cents
                rest = self._strip_noise_tail(m.group(5).strip())
                parts = rest.split(None, 1)
                summary = parts[0] if parts else ""
                counterparty = self._strip_noise_tail(parts[1].strip()) if len(parts) > 1 else ""
                entries.append({
                    "tx_date": tx_date,
                    "amount_cents": amount_cents,
                    "raw_sign": raw_sign,
                    "balance_after_cents": bal_cents,
                    "summary": summary,
                    "counterparty": counterparty,
                })
                continue

            # 短续行追加到上一笔对手信息（排除页眉/页脚/页码噪声）
            if (
                entries
                and len(line) <= 40
                and not any(line.startswith(p) for p in self.SKIP_PREFIXES)
                and not re.match(r"^\d{4}-\d{2}-\d{2}\s*--", line)
                and not self._is_noise_line(line)
            ):
                entries[-1]["counterparty"] = self._strip_noise_tail(
                    f"{entries[-1]['counterparty']} {line}".strip()
                )

        records: List[RawRecord] = []
        for idx, item in enumerate(entries, 1):
            raw_sign = item["raw_sign"]
            direction = "IN" if raw_sign > 0 else ("OUT" if raw_sign < 0 else "NEUTRAL")
            desc = f"{item['summary']} {item['counterparty']}".strip()
            records.append(RawRecord(
                source_row_no=idx,
                institution=self.INSTITUTION,
                account_name=self.account_name,
                tx_date=item["tx_date"],
                raw_tx_date=item["tx_date"],
                tx_time=None,
                post_date=None,
                billing_period=None,
                direction=direction,
                amount_cents=item["amount_cents"],
                raw_sign=raw_sign,
                balance_after_cents=item["balance_after_cents"],
                card_last4=card_last4,
                raw_category=item["summary"] or None,
                counterparty=item["counterparty"] or None,
                product_desc=desc,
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
        """解析招商银行储蓄卡 PDF（旧版两阶段转换兼容，跳过朝朝宝内部划转）。"""
        print(f"开始解析招商银行储蓄卡账单：{file_path}")
        raw_stmt = self.parse_raw(file_path)

        transactions: List[Transaction] = []
        for r in raw_stmt.records:
            if r.amount_cents == 0:
                continue
            summary = r.raw_category or ""
            if "朝朝宝转入" in summary or "朝朝宝转出" in summary:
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
            bank_name="招商银行",
            account_name=self.account_name,
            account_number="",
            statement_period=statement_period,
            transactions=transactions,
        )

    def get_supported_extensions(self) -> List[str]:
        return [".pdf"]
