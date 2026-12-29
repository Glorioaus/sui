"""
支付宝（Alipay）解析器
解析支付宝交易明细CSV格式，支持动态表头定位、V2 无损入库与退款父单号提取
"""
import csv
import re
from typing import List, Optional, Tuple
import pandas as pd
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class AlipayParser(BaseParser):
    """
    支付宝解析器
    支持CSV格式的支付宝交易明细
    """

    INSTITUTION = "alipay"
    BANK_KEYWORDS = ["银行", "信用卡"]
    WALLET_METHODS = ["余额", "余额宝", "花呗", "借呗"]
    SKIP_STATUS = ["交易关闭"]
    REFUND_STATUS = ["退款成功"]
    SUCCESS_STATUS = ["交易成功", "等待确认收货", "还款成功", "支付成功"]
    REQUIRED_COLUMNS = {"交易时间", "交易分类", "交易对方", "收/支", "金额", "交易状态"}

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "余额宝"

    def _detect_header_and_meta(self, file_path: str) -> Tuple[int, str, Optional[str], Optional[str]]:
        """
        动态扫描前 40 行定位必需表头行，并尝试提取头部起止日期。
        返回: (header_0based_idx, encoding, period_start, period_end)
        """
        encoding = "gbk"
        lines: List[str] = []
        for enc in ("gbk", "utf-8-sig", "gb18030"):
            try:
                with open(file_path, "r", encoding=enc) as f:
                    lines = [f.readline() for _ in range(45)]
                encoding = enc
                break
            except UnicodeDecodeError:
                continue

        if not lines:
            raise ValueError(f"无法读取支付宝 CSV 文件: {file_path}")

        period_start, period_end = self._extract_period_dates(file_path, lines)

        header_idx = None
        for idx, line in enumerate(lines):
            cols = {c.strip() for c in next(csv.reader([line]), []) if c.strip()}
            if self.REQUIRED_COLUMNS.issubset(cols):
                header_idx = idx
                break

        if header_idx is None:
            raise ValueError("未找到支付宝账单必需表头列（交易时间/交易分类/交易对方/收/支/金额/交易状态）")

        return header_idx, encoding, period_start, period_end

    def _extract_period_dates(self, file_path: str, head_lines: List[str]) -> Tuple[Optional[str], Optional[str]]:
        """优先从文件名提取账单区间，其次从头部说明行提取。"""
        m = re.search(r"\((\d{8})-(\d{8})\)", file_path)
        if m:
            s, e = m.group(1), m.group(2)
            return f"{s[:4]}-{s[4:6]}-{s[6:8]}", f"{e[:4]}-{e[4:6]}-{e[6:8]}"
        for line in head_lines[:25]:
            m2 = re.search(r"(\d{4}-\d{2}-\d{2}).*?至.*?(\d{4}-\d{2}-\d{2})", line)
            if m2:
                return m2.group(1), m2.group(2)
        return None, None

    def _read_dataframe(self, file_path: str) -> Tuple[pd.DataFrame, Optional[str], Optional[str]]:
        header_idx, encoding, p_start, p_end = self._detect_header_and_meta(file_path)
        df = pd.read_csv(file_path, encoding=encoding, skiprows=header_idx, dtype=str, keep_default_na=False)
        cleaned_cols = []
        keep_indices = []
        for i, col in enumerate(df.columns):
            c = str(col).strip()
            if c and not c.startswith("Unnamed:"):
                cleaned_cols.append(c)
                keep_indices.append(i)
        df = df.iloc[:, keep_indices]
        df.columns = cleaned_cols
        return df, p_start, p_end

    @staticmethod
    def _clean_text(val) -> str:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return ""
        return str(val).strip().strip("\t").strip()

    @staticmethod
    def _split_datetime(val: str) -> Tuple[Optional[str], Optional[str]]:
        s = AlipayParser._clean_text(val)
        m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:\s+(\d{1,2}:\d{2}:\d{2}))?", s)
        if not m:
            return None, None
        date_str = f"{m.group(1)}-{m.group(2).zfill(2)}-{m.group(3).zfill(2)}"
        time_str = m.group(4) if m.group(4) else None
        return date_str, time_str

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：保留全部有效流水行（含不计收支退款、银行卡支付、交易关闭、小荷包）。
        """
        df, p_start, p_end = self._read_dataframe(file_path)
        records: List[RawRecord] = []

        for row_idx, row in df.iterrows():
            tx_date, tx_time = self._split_datetime(row.get("交易时间", ""))
            if not tx_date:
                continue

            trade_category = self._clean_text(row.get("交易分类", ""))
            counterparty = self._clean_text(row.get("交易对方", ""))
            product = self._clean_text(row.get("商品说明", ""))
            income_expense = self._clean_text(row.get("收/支", ""))
            status = self._clean_text(row.get("交易状态", ""))
            payment_method = self._clean_text(row.get("收/付款方式", ""))
            order_id = self._clean_text(row.get("交易订单号", ""))
            merchant_order_id = self._clean_text(row.get("商家订单号", ""))

            amount_cents, _ = self.parse_cents(row.get("金额", "0"))
            is_refund = ("退款" in status) or ("退款" in trade_category)

            if income_expense == "支出":
                direction = "OUT"
                raw_sign = -1
            elif income_expense == "收入":
                direction = "IN"
                raw_sign = 1
            else:
                direction = "NEUTRAL"
                raw_sign = 1 if is_refund else 0

            parent_order_id = None
            if order_id and "_" in order_id and is_refund:
                parent_order_id = order_id.split("_", 1)[0]

            card_last4 = None
            m_card = re.search(r"\((\d{4})\)", payment_method)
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
                parent_order_id=parent_order_id,
                merchant_order_id=merchant_order_id or None,
                payment_method=payment_method or None,
                raw_status=status or None,
                raw_category=trade_category or None,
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
            balance_check_note="支付宝 CSV 无逐笔余额列",
        )

    def parse(self, file_path: str) -> BankStatement:
        """
        解析支付宝CSV账单文件（旧版两阶段转换兼容，已修复退款被不计收支提前跳过与非法分类）。
        """
        print(f"开始解析支付宝账单：{file_path}")
        raw_stmt = self.parse_raw(file_path)

        statement_period = ""
        if raw_stmt.periods and raw_stmt.periods[0].period_start and raw_stmt.periods[0].period_end:
            p = raw_stmt.periods[0]
            statement_period = f"{p.period_start} 至 {p.period_end}"

        transactions: List[Transaction] = []
        skipped_closed = 0
        skipped_bank = 0
        refund_as_income = 0
        family_pay_count = 0

        # 第一遍：收集钱包消费记录用于旧版单文件内退款匹配
        expense_records = {}
        for r in raw_stmt.records:
            if (r.raw_status or "") in self.SUCCESS_STATUS and r.direction == "OUT":
                key = (r.counterparty or "", round(r.amount_cents / 100.0, 2))
                if key not in expense_records:
                    expense_records[key] = r
                if r.order_id:
                    expense_records[("oid", r.order_id)] = r

        # 第二遍：处理所有交易
        for r in raw_stmt.records:
            status = r.raw_status or ""
            payment_method = r.payment_method or ""
            is_bank_payment = self._is_bank_payment(payment_method)

            if status in self.SKIP_STATUS:
                skipped_closed += 1
                continue

            # 修复：退款状态优先于 '不计收支' 判定
            if status in self.REFUND_STATUS:
                if is_bank_payment:
                    skipped_bank += 1
                    continue
                matched = False
                if r.parent_order_id and ("oid", r.parent_order_id) in expense_records:
                    matched = True
                    expense_records.pop(("oid", r.parent_order_id), None)
                else:
                    key = (r.counterparty or "", round(r.amount_cents / 100.0, 2))
                    if key in expense_records:
                        matched = True
                        del expense_records[key]
                if not matched and r.amount_cents > 0:
                    transactions.append(Transaction(
                        date=r.tx_date,
                        category="其他收入",
                        subcategory="退款",
                        account=self.account_name,
                        amount=r.amount_cents / 100.0,
                        description=f"退款 {r.counterparty or ''}".strip(),
                        transaction_type="收入",
                        merchant=r.counterparty or "",
                    ))
                    refund_as_income += 1
                continue

            if r.direction == "NEUTRAL" or r.amount_cents == 0:
                continue

            trade_type = r.raw_category or ""
            counterparty = r.counterparty or ""
            product = r.product_desc or ""
            is_family_pay = "亲友代付" in trade_type

            if is_family_pay and r.direction == "OUT":
                bank_name = self._extract_bank_name(payment_method) if is_bank_payment else None
                user_name = counterparty if counterparty else "亲友"
                transactions.append(Transaction(
                    date=r.tx_date,
                    category="__FAMILY_CARD__",
                    subcategory=user_name,
                    account=bank_name or "__ANY_BANK__",
                    amount=r.amount_cents / 100.0,
                    description=f"亲友代付 {user_name} {product}".strip(),
                    transaction_type="__MARKER__",
                    merchant=user_name,
                ))
                family_pay_count += 1
                continue

            if is_bank_payment and r.direction == "OUT":
                skipped_bank += 1
                continue

            is_income = r.direction == "IN"
            transaction_type = "收入" if is_income else "支出"

            description = product if product else trade_type
            if counterparty and counterparty != "/":
                description = f"{counterparty} {description}".strip()

            category, subcategory = self._apply_alipay_rules(trade_type, counterparty, product, is_income)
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
        print(f"  - 跳过交易关闭：{skipped_closed} 条")
        print(f"  - 跳过银行卡支付：{skipped_bank} 条（避免重复）")
        print(f"  - 退款转收入：{refund_as_income} 条")
        print(f"  - 亲友代付标记：{family_pay_count} 条")

        return BankStatement(
            bank_name="支付宝",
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
        if "信用卡" in payment_method:
            match = re.match(r"(.+?)银行信用卡", payment_method)
            if match:
                return f"{match.group(1)}信用卡"
        elif "储蓄卡" in payment_method:
            match = re.match(r"(.+?)银行", payment_method)
            if match:
                return match.group(1)
        return None

    def _apply_alipay_rules(self, trade_type: str, counterparty: str,
                            product: str, is_income: bool) -> Tuple[Optional[str], Optional[str]]:
        text = f"{trade_type} {counterparty} {product}".lower()

        if is_income:
            if "红包" in text:
                return "其他收入", "抢红包"
            if "退款" in text:
                return "其他收入", "退款"
            if "转账" in text:
                return "其他收入", "支付宝转账收入"
            if "余额宝" in text or "理财" in text:
                return "职业收入", "余额宝收入"
        else:
            if "红包" in text or "转账" in text:
                return "人情往来", "送礼请客"
            if "外卖" in text or "饿了么" in text or "美团" in text:
                return "食品酒水", "早午晚餐"
            if "淘宝" in text or "天猫" in text:
                return "居家物业", "日常用品"
            if "话费" in text or "充值" in text:
                return "交流通讯", "手机费"
            if "电费" in text or "水费" in text or "燃气" in text:
                return "居家物业", "水电煤气"

        return None, None

    def get_supported_extensions(self) -> List[str]:
        return [".csv"]
