"""
数据模型定义模块
定义统一的账单数据结构（兼容旧版 Transaction / BankStatement 与 V2 无损原始模型）
"""
from dataclasses import dataclass, field
from typing import Optional


class StatementLockedError(Exception):
    """账单文件已加密且未提供有效密码时抛出。"""

    def __init__(self, file_path: str, institution: str = "", account_name: str = "", message: str = ""):
        self.file_path = file_path
        self.institution = institution
        self.account_name = account_name
        super().__init__(message or f"文件已加密，需要密码解锁: {file_path}")


@dataclass
class StatementPeriod:
    """账单覆盖区间或信用卡账期元数据。"""

    period_start: Optional[str] = None
    period_end: Optional[str] = None
    billing_period: Optional[str] = None
    statement_date: Optional[str] = None


@dataclass
class RawRecord:
    """V2 无损原始流水记录（所有金额以整数分存储）。"""

    source_row_no: int
    institution: str
    account_name: str
    tx_date: str
    raw_tx_date: Optional[str] = None
    tx_time: Optional[str] = None
    post_date: Optional[str] = None
    billing_period: Optional[str] = None
    direction: str = "OUT"  # 'OUT' | 'IN' | 'NEUTRAL'
    amount_cents: int = 0
    raw_sign: int = 1  # +1 | -1 | 0
    balance_after_cents: Optional[int] = None
    card_last4: Optional[str] = None
    order_id: Optional[str] = None
    parent_order_id: Optional[str] = None
    merchant_order_id: Optional[str] = None
    payment_method: Optional[str] = None
    raw_status: Optional[str] = None
    raw_category: Optional[str] = None
    counterparty: Optional[str] = None
    product_desc: Optional[str] = None
    extra_json: Optional[str] = None


@dataclass
class RawStatement:
    """V2 无损账单容器。"""

    institution: str
    account_name: str
    periods: list[StatementPeriod] = field(default_factory=list)
    records: list[RawRecord] = field(default_factory=list)
    balance_check_ok: Optional[bool] = None
    balance_check_note: str = ""


@dataclass
class Transaction:
    """
    交易记录数据模型（旧版两阶段转换兼容）
    """
    date: str
    category: str
    subcategory: str
    account: str
    amount: float
    description: str
    transaction_type: str = "支出"
    transfer_to_account: Optional[str] = None  # 转账目标账户（仅转账类型使用）
    merchant: Optional[str] = None  # 商户名称（用于退款匹配）
    tx_time: Optional[str] = None  # 真实发生时间 HH:MM:SS（无则留空，不伪造时间）

    def to_dict(self) -> dict:
        """
        转换为字典格式
        """
        return {
            "date": self.date,
            "category": self.category,
            "subcategory": self.subcategory,
            "account": self.account,
            "amount": self.amount,
            "description": self.description,
            "transaction_type": self.transaction_type,
            "transfer_to_account": self.transfer_to_account,
            "merchant": self.merchant
        }


@dataclass
class BankStatement:
    """
    银行账单数据模型（旧版两阶段转换兼容）
    """
    bank_name: str
    account_name: str
    account_number: str
    statement_period: str
    transactions: list[Transaction]

    def add_transaction(self, transaction: Transaction):
        """
        添加交易记录
        """
        self.transactions.append(transaction)

    def get_transaction_count(self) -> int:
        """
        获取交易记录数量
        """
        return len(self.transactions)
