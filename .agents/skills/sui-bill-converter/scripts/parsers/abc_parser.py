"""
农业银行（ABC）解析器
解析农业银行PDF格式账单（修复千分位大额负数截断，提取余额与可选时间）
"""
import re
from typing import List, Optional, Tuple
import pdfplumber
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class ABCParser(BaseParser):
    """
    农业银行解析器
    支持PDF格式的个人活期交易明细清单
    """

    INSTITUTION = "abc_debit"
    AMOUNT_BAL_RE = re.compile(r"([+-][\d,]+\.\d{2})\s+([\d,]+\.\d{2})")

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "农业银行"

    def _extract_pdf_text(self, file_path: str) -> List[str]:
        all_lines = []
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    all_lines.extend(text.split("\n"))
        return all_lines

    def _parse_header(self, lines: List[str]) -> Tuple[str, Optional[StatementPeriod]]:
        account_number = ""
        period: Optional[StatementPeriod] = None

        for line in lines[:15]:
            if not account_number:
                m_acc = re.search(r"账户[：:]\s*(\d+)", line)
                if m_acc:
                    account_number = m_acc.group(1)
            if period is None:
                m_p = re.search(r"(\d{8})-(\d{8})", line)
                if m_p:
                    s, e = m_p.group(1), m_p.group(2)
                    period = StatementPeriod(
                        period_start=f"{s[:4]}-{s[4:6]}-{s[6:8]}",
                        period_end=f"{e[:4]}-{e[4:6]}-{e[6:8]}",
                    )

        return account_number, period

    HEADER_FOOTER_KEYWORDS = (
        "该交易明细因不可预测",
        "中国农业银行账户活期交易明细清单",
        "户名：",
        "起止日期：",
        "交易日期",
        "电子流水号：",
        "汇钞标识：",
    )

    def _is_header_footer_line(self, line: str) -> bool:
        if any(kw in line for kw in self.HEADER_FOOTER_KEYWORDS):
            return True
        if re.match(r"^第\s*\d+\s*页\s*[，,]\s*共\s*\d+\s*页", line):
            return True
        return False

    def _merge_transaction_lines(self, lines: List[str]) -> List[str]:
        merged = []
        current_line = ""
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if self._is_header_footer_line(line):
                continue
            if re.match(r"^\d{8}\s", line):
                if current_line:
                    merged.append(current_line)
                current_line = line
            elif current_line:
                current_line += " " + line
        if current_line:
            merged.append(current_line)
        return merged

    def _parse_raw_line(self, line: str, row_no: int, card_last4: Optional[str]) -> Optional[dict]:
        date_match = re.match(r"^(\d{8})", line)
        if not date_match:
            return None

        date_str = date_match.group(1)
        tx_date = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
        rest = line[8:].strip()

        tx_time: Optional[str] = None
        time_match = re.match(r"^(\d{6})\s+", rest)
        if time_match:
            t_raw = time_match.group(1)
            tx_time = f"{t_raw[:2]}:{t_raw[2:4]}:{t_raw[4:6]}"
            rest = rest[time_match.end():].strip()

        # 联合匹配带符号金额（支持千分位逗号）与交易后余额
        m_amt = self.AMOUNT_BAL_RE.search(rest)
        if not m_amt:
            # 兜底：仅有单个带符号金额
            m_single = re.search(r"([+-][\d,]+\.\d{2})", rest)
            if not m_single:
                return None
            amount_cents, raw_sign = self.parse_cents(m_single.group(1))
            bal_cents = None
            summary = rest[:m_single.start()].strip()
            after = rest[m_single.end():].strip()
        else:
            amount_cents, raw_sign = self.parse_cents(m_amt.group(1))
            bal_cents, bal_sign = self.parse_cents(m_amt.group(2))
            if bal_sign < 0:
                bal_cents = -bal_cents
            summary = rest[:m_amt.start()].strip()
            after = rest[m_amt.end():].strip()

        description = f"{summary} {after}".strip()
        return {
            "source_row_no": row_no,
            "tx_date": tx_date,
            "tx_time": tx_time,
            "summary": summary,
            "description": description,
            "amount_cents": amount_cents,
            "raw_sign": raw_sign,
            "balance_after_cents": bal_cents,
            "card_last4": card_last4,
        }

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：保留全部流水、千分位精度、时间与交易后余额，并执行相邻余额校验。
        """
        raw_lines = self._extract_pdf_text(file_path)
        account_number, period = self._parse_header(raw_lines)
        card_last4 = self.extract_last4(account_number)
        merged_lines = self._merge_transaction_lines(raw_lines)

        records: List[RawRecord] = []
        for idx, line in enumerate(merged_lines, 1):
            parsed = self._parse_raw_line(line, idx, card_last4)
            if not parsed:
                continue
            raw_sign = parsed["raw_sign"]
            direction = "IN" if raw_sign > 0 else ("OUT" if raw_sign < 0 else "NEUTRAL")
            records.append(RawRecord(
                source_row_no=parsed["source_row_no"],
                institution=self.INSTITUTION,
                account_name=self.account_name,
                tx_date=parsed["tx_date"],
                raw_tx_date=parsed["tx_date"],
                tx_time=parsed["tx_time"],
                post_date=None,
                billing_period=None,
                direction=direction,
                amount_cents=parsed["amount_cents"],
                raw_sign=raw_sign,
                balance_after_cents=parsed["balance_after_cents"],
                card_last4=parsed["card_last4"],
                raw_category=parsed["summary"] or None,
                product_desc=parsed["description"],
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
        """解析农业银行PDF账单文件（旧版两阶段转换兼容）。"""
        print(f"开始解析农业银行账单：{file_path}")
        raw_lines = self._extract_pdf_text(file_path)
        account_number, period = self._parse_header(raw_lines)
        merged_lines = self._merge_transaction_lines(raw_lines)

        transactions: List[Transaction] = []
        for idx, line in enumerate(merged_lines, 1):
            parsed = self._parse_raw_line(line, idx, self.extract_last4(account_number))
            if not parsed:
                continue
            is_income = parsed["raw_sign"] > 0
            transaction_type = "收入" if is_income else "支出"
            amount = parsed["amount_cents"] / 100.0
            category, subcategory = self._apply_special_rules(
                parsed["summary"], parsed["description"], is_income
            )
            if category is None:
                category, subcategory = self.match_category(parsed["description"], is_income)
            transactions.append(Transaction(
                date=parsed["tx_date"],
                category=category,
                subcategory=subcategory,
                account=self.account_name,
                amount=amount,
                description=parsed["description"],
                transaction_type=transaction_type,
            ))

        statement_period = ""
        if period and period.period_start and period.period_end:
            statement_period = f"{period.period_start} 至 {period.period_end}"

        print(f"解析完成，共 {len(transactions)} 条交易记录")
        return BankStatement(
            bank_name="农业银行",
            account_name=self.account_name,
            account_number=account_number,
            statement_period=statement_period,
            transactions=transactions,
        )

    def _apply_special_rules(self, summary: str, description: str, is_income: bool) -> Tuple[Optional[str], Optional[str]]:
        text = (summary + " " + description).lower()
        if is_income:
            if "工资" in text or "代发" in text or "薪" in text:
                return "职业收入", "工资收入"
            if "公积金" in text or "gjj" in text:
                return "职业收入", "公积金转出"
            if "利息" in text or "结息" in text:
                return "职业收入", "利息收入"
            if "退款" in text or "退还" in text:
                return "其他收入", "退款"
            if "报销" in text:
                return "其他收入", "报销"
            if "张颖" in text or "小张" in text:
                return "张颖转入", "其他"
        else:
            if "39602057400003997" in text:
                return "金融保险", "按揭还款"
            if "贷款" in text or "按揭" in text or "房贷" in text:
                return "金融保险", "按揭还款"
            if "公积金" in text or "gjj" in text:
                if "住房公积金" in text and ("代扣" in text or "还款" in text):
                    return "金融保险", "按揭还款"
                return "居家物业", "五险一金"
            if "微信" in text:
                return "账单导入", "微信账单导入"
            if "支付宝" in text:
                return "账单导入", "支付宝账单导入"
            if "短信费" in text:
                return "交流通讯", "手机费"
            if "手续费" in text:
                return "金融保险", "银行手续"
        return None, None

    def get_supported_extensions(self) -> List[str]:
        return [".pdf"]
