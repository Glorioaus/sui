"""
微信支付（WeChat）解析器
解析微信支付账单Excel格式，支持动态表头、V2 无损入库与银行卡退款防假收入修复
"""
import re
from datetime import datetime
from typing import List, Optional, Tuple
import pandas as pd
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class WeChatParser(BaseParser):
    """
    微信支付解析器
    支持Excel格式的微信支付账单流水
    """

    INSTITUTION = "wechat"
    BANK_KEYWORDS = ["银行", "信用卡"]
    WALLET_METHODS = ["零钱", "零钱通"]
    REQUIRED_COLUMNS = {"交易时间", "交易类型", "交易对方", "商品", "收/支", "金额(元)"}

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "微信"

    def _read_excel_with_detected_header(self, file_path: str) -> pd.DataFrame:
        """自动识别微信账单表头行（兼容第 1 行或说明行之后）。"""
        preview = pd.read_excel(file_path, header=None, nrows=40, dtype=str)
        header_row = None

        for idx, row in preview.iterrows():
            values = {
                str(value).strip()
                for value in row.tolist()
                if not pd.isna(value) and str(value).strip()
            }
            if self.REQUIRED_COLUMNS.issubset(values):
                header_row = idx
                break

        if header_row is None:
            raise ValueError("未找到微信账单表头，请确认文件包含交易时间、交易类型、收/支、金额(元)等列")

        df = pd.read_excel(file_path, skiprows=header_row, dtype=str)
        df.columns = [str(column).strip() for column in df.columns]
        return df

    @staticmethod
    def _clean_text(val) -> str:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return ""
        s = str(val).strip().strip("\t").strip()
        if s.lower() == "nan":
            return ""
        return s

    @staticmethod
    def _split_datetime(val) -> Tuple[Optional[str], Optional[str]]:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return None, None
        if isinstance(val, datetime):
            return val.strftime("%Y-%m-%d"), val.strftime("%H:%M:%S")
        s = str(val).strip()
        m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+(\d{1,2}:\d{2}:\d{2}))?", s)
        if not m:
            return None, None
        return f"{m.group(1)}-{m.group(2).zfill(2)}-{m.group(3).zfill(2)}", (m.group(4) or None)

    def _extract_period_dates(self, file_path: str) -> Tuple[Optional[str], Optional[str]]:
        match = re.search(r"\((\d{8})-(\d{8})\)", file_path)
        if match:
            s, e = match.group(1), match.group(2)
            return f"{s[:4]}-{s[4:6]}-{s[6:8]}", f"{e[:4]}-{e[4:6]}-{e[6:8]}"
        return None, None

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：保留全部有效流水行（含银行卡支出/退款、零钱通充值/提现、亲属卡）。
        """
        df = self._read_excel_with_detected_header(file_path)
        p_start, p_end = self._extract_period_dates(file_path)
        records: List[RawRecord] = []

        for row_idx, row in df.iterrows():
            tx_date, tx_time = self._split_datetime(row.get("交易时间", ""))
            if not tx_date:
                continue

            trade_type = self._clean_text(row.get("交易类型", ""))
            counterparty = self._clean_text(row.get("交易对方", ""))
            product = self._clean_text(row.get("商品", ""))
            income_expense = self._clean_text(row.get("收/支", ""))
            amount_str = self._clean_text(row.get("金额(元)", ""))
            payment_method = self._clean_text(row.get("支付方式", ""))
            status = self._clean_text(row.get("当前状态", ""))
            order_id = self._clean_text(row.get("交易单号", ""))
            merchant_order_id = self._clean_text(row.get("商户单号", ""))

            amount_cents, _ = self.parse_cents(amount_str)

            if income_expense == "支出":
                direction = "OUT"
                raw_sign = -1
            elif income_expense == "收入":
                direction = "IN"
                raw_sign = 1
            else:
                direction = "NEUTRAL"
                raw_sign = 0

            card_last4 = None
            m_card = re.search(r"\((\d{4})\)", payment_method)
            if not m_card:
                m_card = re.search(r"\((\d{4})\)", trade_type)
            if m_card:
                card_last4 = m_card.group(1)

            records.append(RawRecord(
                source_row_no=int(row_idx) + 1,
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
                balance_after_cents=None,
                card_last4=card_last4,
                order_id=order_id or None,
                parent_order_id=None,
                merchant_order_id=merchant_order_id or None,
                payment_method=payment_method or None,
                raw_status=status or None,
                raw_category=trade_type or None,
                counterparty=counterparty or None,
                product_desc=product or None,
            ))

        periods: List[StatementPeriod] = []
        if p_start or p_end:
            periods.append(StatementPeriod(period_start=p_start, period_end=p_end))
        elif records:
            dates = [r.tx_date for r in records]
            periods.append(StatementPeriod(period_start=min(dates), period_end=max(dates)))

        return RawStatement(
            institution=self.INSTITUTION,
            account_name=self.account_name,
            periods=periods,
            records=records,
            balance_check_ok=None,
            balance_check_note="微信账单无逐笔余额列",
        )

    def parse(self, file_path: str) -> BankStatement:
        """
        解析微信支付Excel账单文件（旧版两阶段转换兼容，已拦截银行卡渠道退款假收入）。
        """
        print(f"开始解析微信支付账单：{file_path}")
        raw_stmt = self.parse_raw(file_path)

        statement_period = ""
        if raw_stmt.periods and raw_stmt.periods[0].period_start and raw_stmt.periods[0].period_end:
            p = raw_stmt.periods[0]
            statement_period = f"{p.period_start} 至 {p.period_end}"

        transactions: List[Transaction] = []
        skipped_bank = 0
        transfer_count = 0

        for r in raw_stmt.records:
            if r.amount_cents == 0:
                continue

            trade_type = r.raw_category or ""
            counterparty = r.counterparty or ""
            product = r.product_desc or ""
            payment_method = r.payment_method or ""
            is_bank_payment = self._is_bank_payment(payment_method)
            is_transfer_to_wallet = "转入零钱通" in trade_type or "转入零钱" in trade_type
            is_family_card = "亲属卡" in trade_type

            if is_family_card and r.direction == "OUT":
                bank_name = self._extract_bank_name(payment_method) if is_bank_payment else None
                user_name = counterparty if counterparty and counterparty != "/" else "亲属"
                transactions.append(Transaction(
                    date=r.tx_date,
                    category="__FAMILY_CARD__",
                    subcategory=user_name,
                    account=bank_name or "__ANY_BANK__",
                    amount=r.amount_cents / 100.0,
                    description=f"亲属卡交易 {user_name}".strip(),
                    transaction_type="__MARKER__",
                    merchant=user_name,
                ))
                continue

            # 跳过银行卡支出与银行卡退款收入（避免与银行账单重复或产生假收入）
            if is_bank_payment and r.direction == "OUT":
                skipped_bank += 1
                continue
            if is_bank_payment and r.direction == "IN" and "退款" in trade_type:
                skipped_bank += 1
                continue

            if is_transfer_to_wallet and is_bank_payment:
                source_bank = self._extract_bank_name(payment_method)
                transactions.append(Transaction(
                    date=r.tx_date,
                    category="转账",
                    subcategory="转入微信",
                    account=source_bank or payment_method,
                    amount=r.amount_cents / 100.0,
                    description=trade_type.strip(),
                    transaction_type="转账",
                    transfer_to_account="微信",
                    merchant="",
                ))
                transfer_count += 1
                continue

            if r.direction == "OUT":
                transaction_type = "支出"
                is_income = False
            elif r.direction == "IN":
                transaction_type = "收入"
                is_income = True
            else:
                continue

            description = trade_type
            if product and product != "/":
                description += f" {product}"
            if counterparty and counterparty != "/":
                description = f"{counterparty} {description}".strip()

            category, subcategory = self._apply_wechat_rules(trade_type, counterparty, product, is_income)
            if category is None:
                category, subcategory = self.match_category(description, is_income)

            transactions.append(Transaction(
                date=r.tx_date,
                category=category,
                subcategory=subcategory,
                account=self.account_name,
                amount=r.amount_cents / 100.0,
                description=description,
                transaction_type=transaction_type,
                merchant=counterparty if counterparty != "/" else "",
            ))

        print(f"解析完成：{len(transactions)} 条记录")
        print(f"  - 跳过银行卡支付/退款：{skipped_bank} 条（避免重复）")
        print(f"  - 识别为转账：{transfer_count} 条")

        return BankStatement(
            bank_name="微信支付",
            account_name=self.account_name,
            account_number="",
            statement_period=statement_period,
            transactions=transactions,
        )

    def _is_bank_payment(self, payment_method: str) -> bool:
        if not payment_method or payment_method == "/":
            return False
        return any(keyword in payment_method for keyword in self.BANK_KEYWORDS)

    def _extract_bank_name(self, payment_method: str) -> Optional[str]:
        if "储蓄卡" in payment_method:
            match = re.match(r"(.+?)储蓄卡", payment_method)
            if match:
                return match.group(1)
        elif "信用卡" in payment_method:
            match = re.match(r"(.+?)银行信用卡", payment_method)
            if match:
                return f"{match.group(1)}信用卡"
        return None

    def _apply_wechat_rules(self, trade_type: str, counterparty: str,
                            product: str, is_income: bool) -> Tuple[Optional[str], Optional[str]]:
        text = f"{trade_type} {counterparty} {product}".lower()
        if is_income:
            if "红包" in text:
                return "其他收入", "抢红包"
            if "退款" in text:
                return "其他收入", "退款"
            if "转账" in text:
                return "其他收入", "微信转账收入"
        else:
            if "红包" in text or "转账" in text:
                return "人情往来", "送礼请客"
            if "食堂" in text or "餐" in text:
                return "食品酒水", "早午晚餐"
            if "停车" in text:
                return "行车交通", "停车费"
            if "滴滴" in text or "出行" in text or "打车" in text:
                return "行车交通", "打车租车"
            if "美团" in text or "饿了么" in text or "外卖" in text:
                return "食品酒水", "早午晚餐"
        return None, None

    def get_supported_extensions(self) -> List[str]:
        return [".xlsx", ".xls"]
