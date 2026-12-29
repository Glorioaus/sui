"""
中信银行信用卡（CITIC）解析器
解析中信银行信用卡PDF格式账单（支持多账期合并版与坐标聚类防折行串行污染）
"""
import calendar
import re
from datetime import date, timedelta
from typing import List, Optional, Tuple
import pdfplumber
from base_parser import BaseParser
from models import Transaction, BankStatement, RawRecord, RawStatement, StatementPeriod


class CITICParser(BaseParser):
    """
    中信银行信用卡解析器
    支持PDF格式的单期或多期合并信用卡账单

    金额规则：
    - 正金额 = 支出（消费，增加应还款）
    - 负金额 = 还款/返现/优惠（减少应还款）
    """

    INSTITUTION = "citic_credit"
    ANCHOR_RE = re.compile(
        r"^(\d{8})\s+(\d{8})\s+(\d{4})\s*(.*?)\s*CNY\s*([+-]?[\d,]+\.\d{2})\s+CNY\s*([+-]?[\d,]+\.\d{2})$"
    )
    DESC_SKIP_TOKENS = {
        "交易描述", "Description", "交易日", "记账日", "卡号后四位",
        "Trans", "Date", "Post", "Card", "Trx.Amt", "Setl.Amt",
    }

    def __init__(self, config_path: str = None):
        super().__init__(config_path)
        self.account_name = "中信信用卡"

    @staticmethod
    def _build_period_from_stmt_date(stmt_date_str: str) -> StatementPeriod:
        """由账单日 YYYY-MM-DD 推导该期账单起止区间（上月同日次日 ~ 本月账单日）。"""
        stmt_d = date.fromisoformat(stmt_date_str)
        if stmt_d.month == 1:
            prev_y, prev_m = stmt_d.year - 1, 12
        else:
            prev_y, prev_m = stmt_d.year, stmt_d.month - 1
        max_day = calendar.monthrange(prev_y, prev_m)[1]
        prev_stmt_d = date(prev_y, prev_m, min(stmt_d.day, max_day))
        period_start = (prev_stmt_d + timedelta(days=1)).isoformat()
        return StatementPeriod(
            period_start=period_start,
            period_end=stmt_date_str,
            billing_period=stmt_date_str[:7],
            statement_date=stmt_date_str,
        )

    @staticmethod
    def _detect_statement_date(text: str) -> Optional[str]:
        """兼容同行 '账单日 2026-01-23' 与跨行 '账单日\n2026-01-23'。"""
        lines = [l.strip() for l in (text or "").split("\n") if l.strip()]
        for i, line in enumerate(lines[:25]):
            m = re.search(r"账单日[:：\s]*(\d{4}-\d{2}-\d{2})", line)
            if m:
                return m.group(1)
            if line == "账单日" and i + 1 < len(lines):
                m2 = re.fullmatch(r"\d{4}-\d{2}-\d{2}", lines[i + 1])
                if m2:
                    return lines[i + 1]
        return None

    def _cluster_page_rows(self, words: List[dict], current_billing_period: Optional[str]) -> List[dict]:
        """
        使用 pdfplumber word 坐标按双日期锚点行 Y 中心带聚类同行折行描述，
        从物理坐标上消除漏读与上下行串味。
        """
        if not words:
            return []

        words_sorted = sorted(words, key=lambda w: (round(w["top"], 1), w["x0"]))
        lines_by_y: List[List[dict]] = []
        for w in words_sorted:
            if not lines_by_y or abs(w["top"] - lines_by_y[-1][0]["top"]) > 2.5:
                lines_by_y.append([w])
            else:
                lines_by_y[-1].append(w)

        anchors = []
        for wl in lines_by_y:
            ws = sorted(wl, key=lambda x: x["x0"])
            line_text = " ".join(x["text"] for x in ws)
            m = self.ANCHOR_RE.match(line_text)
            if not m:
                continue
            cny_xs = [x["x0"] for x in ws if x["text"] == "CNY"]
            if not cny_xs:
                continue
            card_x1 = ws[2]["x1"]
            cny_x0 = min(cny_xs)
            y_mid = (ws[0]["top"] + ws[0]["bottom"]) / 2.0
            anchors.append((y_mid, card_x1, cny_x0, m.groups(), line_text))

        rows = []
        for idx_a, (ym, card_x1, cny_x0, grps, line_text) in enumerate(anchors):
            prev_ym = anchors[idx_a - 1][0] if idx_a > 0 else ym - 24.0
            next_ym = anchors[idx_a + 1][0] if idx_a + 1 < len(anchors) else ym + 24.0
            y_lo = max(ym - 14.0, (prev_ym + ym) / 2.0)
            y_hi = min(ym + 14.0, (ym + next_ym) / 2.0)

            desc_ws = [
                w for w in words
                if w["x0"] >= card_x1 - 1.0
                and w["x1"] <= cny_x0 + 2.0
                and y_lo <= (w["top"] + w["bottom"]) / 2.0 <= y_hi
                and w["text"] not in self.DESC_SKIP_TOKENS
                and not w["text"].startswith("CNY")
            ]
            desc_ws.sort(key=lambda w: (round(w["top"] / 3.0), w["x0"]))
            description = "".join(w["text"] for w in desc_ws).strip()
            if not description:
                description = grps[3].strip()

            tx_date = self.parse_date(grps[0])
            post_date = self.parse_date(grps[1])
            card_last4 = grps[2]
            amount_cents, raw_sign = self.parse_cents(grps[4])

            rows.append({
                "tx_date": tx_date,
                "post_date": post_date,
                "billing_period": current_billing_period,
                "card_last4": card_last4,
                "description": description,
                "amount_cents": amount_cents,
                "raw_sign": raw_sign,
                "original_line": line_text,
            })
        return rows

    def _extract_structured(self, file_path: str) -> Tuple[List[StatementPeriod], List[dict]]:
        periods: List[StatementPeriod] = []
        seen_billing_periods = set()
        current_bp: Optional[str] = None
        all_rows: List[dict] = []

        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                text = page.extract_text() or ""
                stmt_date = self._detect_statement_date(text)
                if stmt_date:
                    p = self._build_period_from_stmt_date(stmt_date)
                    current_bp = p.billing_period
                    if current_bp not in seen_billing_periods:
                        seen_billing_periods.add(current_bp)
                        periods.append(p)
                words = page.extract_words()
                all_rows.extend(self._cluster_page_rows(words, current_bp))

        return periods, all_rows

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析：按坐标聚类完整保留全部双日期交易行（消费、还款、返现、退款）。
        """
        periods, raw_rows = self._extract_structured(file_path)
        records: List[RawRecord] = []

        for idx, row in enumerate(raw_rows, 1):
            desc = row["description"]
            raw_sign = row["raw_sign"]
            # 中信规则：正金额=消费(OUT)，负金额=还款/返现(IN)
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
                order_id=None,
                parent_order_id=None,
                merchant_order_id=None,
                payment_method=None,
                raw_status=None,
                raw_category=None,
                counterparty=self._extract_merchant(desc) or None,
                product_desc=desc,
            ))

        return RawStatement(
            institution=self.INSTITUTION,
            account_name=self.account_name,
            periods=periods,
            records=records,
            balance_check_ok=None,
            balance_check_note=f"识别 {len(periods)} 个账期，{len(records)} 条双日期流水",
        )

    def parse(self, file_path: str) -> BankStatement:
        """
        解析中信信用卡PDF账单文件（旧版两阶段转换兼容）。
        """
        print(f"开始解析中信信用卡账单：{file_path}")
        periods, raw_rows = self._extract_structured(file_path)
        statement_period = periods[-1].billing_period if periods else ""

        legacy_raw = [
            {
                "date": row["post_date"],
                "description": row["description"],
                "amount": (row["raw_sign"] * row["amount_cents"]) / 100.0,
                "original_line": row["original_line"],
            }
            for row in raw_rows
        ]
        transactions = self._process_refunds(legacy_raw)
        print(f"解析完成，共 {len(transactions)} 条交易记录（已对冲退款）")

        return BankStatement(
            bank_name="中信银行",
            account_name=self.account_name,
            account_number="",
            statement_period=statement_period or "",
            transactions=transactions,
        )

    def _process_refunds(self, raw_transactions: List[dict]) -> List[Transaction]:
        expenses = []
        refunds = []
        incomes = []
        repayments = []
        skip_count = 0
        refund_keywords = ["退款", "退货", "撤销"]

        for tx in raw_transactions:
            desc = tx["description"]
            amount = tx["amount"]

            if "还款" in desc and "还款日" not in desc:
                if amount < 0:
                    repayments.append(tx)
                else:
                    skip_count += 1
                continue

            if amount < 0:
                incomes.append(tx)
                continue

            if amount > 0:
                if any(k in desc for k in refund_keywords):
                    refunds.append(tx)
                else:
                    expenses.append(tx)

        matched_expense_indices = set()
        matched_refund_indices = set()

        for ri, refund in enumerate(refunds):
            refund_amount = refund["amount"]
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
                    amount=ref["amount"],
                    description=ref["description"] + " (未匹配退款)",
                    transaction_type="收入",
                    merchant=merchant,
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

        for rep in repayments:
            result.append(Transaction(
                date=rep["date"],
                category="__REPAYMENT__",
                subcategory="还款",
                account=self.account_name,
                amount=abs(rep["amount"]),
                description=rep["description"],
                transaction_type="收入",
            ))

        print(f"  跳过还款: {skip_count} 笔")
        print(f"  保留还款记录: {len(repayments)} 笔（用于匹配）")
        print(f"  对冲退款: {len(matched_refund_indices)} 笔")
        print(f"  返现收入: {len(incomes)} 笔")
        return result

    def _extract_merchant(self, description: str) -> str:
        for prefix in ["支付宝－", "支付宝-", "财付通－", "财付通-", "微信支付－", "Huawei Pay-"]:
            if description.startswith(prefix):
                description = description[len(prefix):]
                break
        description = re.sub(r"退款|退货|撤销", "", description)
        return description.strip()

    def _categorize(self, description: str, is_income: bool) -> Tuple[str, str]:
        desc_lower = description.lower()
        if not is_income:
            if any(k in desc_lower for k in ["拉扎斯", "美团", "饿了么", "肯德基", "麦当劳", "kfc", "瑞幸", "咖啡", "coffee"]):
                return "食品酒水", "早午晚餐"
            if any(k in desc_lower for k in ["拼多多", "淘宝", "天猫", "京东"]):
                return "居家物业", "日常用品"
            if any(k in desc_lower for k in ["母婴", "babycare", "童心"]):
                return "居家物业", "日常用品"
        return self.match_category(description, is_income)

    def get_supported_extensions(self) -> List[str]:
        return [".pdf"]
