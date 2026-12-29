"""
Excel生成器模块
将账单数据生成随手记可导入的Excel文件（严格对齐最新 input/template.xls）
支持三个分页：支出、收入、转账
"""
import os
import sys
from typing import Dict, List, Optional
import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from classifier import Classifier
from models import BankStatement, Transaction


INTERNAL_MARKERS = {"__REPAYMENT__", "__FAMILY_CARD__", "__MARKER__", "__ANY_BANK__"}


def validate_transaction_contract(tx: Transaction, classifier: Classifier) -> None:
    """
    导出刚性契约门禁：
    - 金额必须为正数
    - 账户必须属于 config/accounts.json 白名单
    - 禁止内部标记残留
    - 转账禁止同账户互转
    - 支出/收入一级分类与二级分类必须合法且不能重名
    """
    if tx.transaction_type not in ("支出", "收入", "转账"):
        raise ValueError(f"非法交易类型: {tx.transaction_type}")
    if tx.amount is None or float(tx.amount) <= 0:
        raise ValueError(f"交易金额必须大于 0: {tx.date} {tx.account} {tx.amount}")
    if (
        tx.account in INTERNAL_MARKERS
        or tx.category in INTERNAL_MARKERS
        or tx.subcategory in INTERNAL_MARKERS
        or (tx.transfer_to_account and tx.transfer_to_account in INTERNAL_MARKERS)
    ):
        raise ValueError(f"禁止导出内部标记: {tx.account}/{tx.category}/{tx.subcategory}")
    if not classifier.is_valid_account(tx.account):
        raise ValueError(f"未知账户（不在 accounts.json 白名单）: {tx.account}")
    if tx.transaction_type == "转账":
        if not tx.transfer_to_account or not classifier.is_valid_account(tx.transfer_to_account):
            raise ValueError(f"未知转入账户: {tx.transfer_to_account}")
        if tx.account == tx.transfer_to_account:
            raise ValueError(f"禁止同账户转账: {tx.account}")
    else:
        if tx.category == tx.subcategory:
            raise ValueError(f"一级分类和二级分类不能重名: {tx.category}")
        if not classifier.is_valid_category(tx.transaction_type, tx.category, tx.subcategory):
            raise ValueError(f"非法分类组合: {tx.transaction_type} {tx.category}/{tx.subcategory}")


def format_export_date(date_str: str, tx_time: Optional[str] = None) -> str:
    """保留真实发生时间；无时间时仅输出 YYYY-MM-DD，绝不伪造消费时刻。"""
    d = (date_str or "").strip()
    t = (tx_time or "").strip()
    if t and " " not in d:
        return f"{d} {t}"
    return d


class ExcelGenerator:
    """
    Excel生成器类
    生成随手记兼容的Excel格式（3个Sheet：支出、收入、转账）
    """

    # 支出Sheet列定义（严格对齐 input/template.xls）
    EXPENSE_COLUMNS = [
        "交易类型",  # A
        "日期",      # B
        "一级分类",  # C
        "二级分类",  # D
        "支出账户",  # E
        "金额",      # F
        "成员",      # G
        "商家",      # H
        "项目",      # I
        "备注",      # J
    ]

    # 收入Sheet列定义（严格对齐 input/template.xls）
    INCOME_COLUMNS = [
        "交易类型",  # A
        "日期",      # B
        "一级分类",  # C
        "二级分类",  # D
        "收入账户",  # E
        "金额",      # F
        "成员",      # G
        "商家",      # H
        "项目",      # I
        "备注",      # J
    ]

    # 转账Sheet列定义（严格对齐 input/template.xls）
    TRANSFER_COLUMNS = [
        "交易类型",  # A
        "日期",      # B
        "转出账户",  # C
        "转入账户",  # D
        "金额",      # E
        "成员",      # F
        "商家",      # G
        "项目",      # H
        "备注",      # I
    ]

    def __init__(self, template_path: str = None, strict_contract: bool = False, classifier: Optional[Classifier] = None):
        self.template_path = template_path
        self.strict_contract = strict_contract
        self.classifier = classifier if classifier is not None else (Classifier() if strict_contract else None)
        self.workbook = None
        self.sheets: Dict[str, openpyxl.worksheet.worksheet.Worksheet] = {}
        self.sheet_rows: Dict[str, int] = {}

    def _create_workbook(self):
        self.workbook = openpyxl.Workbook()
        default_sheet = self.workbook.active
        self.workbook.remove(default_sheet)

        self.sheets["支出"] = self.workbook.create_sheet("支出")
        self.sheets["收入"] = self.workbook.create_sheet("收入")
        self.sheets["转账"] = self.workbook.create_sheet("转账")
        self.sheet_rows = {"支出": 2, "收入": 2, "转账": 2}

        self._setup_sheet_header(self.sheets["支出"], self.EXPENSE_COLUMNS)
        self._setup_sheet_header(self.sheets["收入"], self.INCOME_COLUMNS)
        self._setup_sheet_header(self.sheets["转账"], self.TRANSFER_COLUMNS)

        print("创建新工作簿完成（支出、收入、转账三个Sheet）")

    def _setup_sheet_header(self, worksheet, columns: List[str]):
        header_font = Font(bold=True)
        header_fill = PatternFill(start_color="DAEEF3", end_color="DAEEF3", fill_type="solid")
        header_alignment = Alignment(horizontal="center", vertical="center")
        thin_border = Border(
            left=Side(style="thin"),
            right=Side(style="thin"),
            top=Side(style="thin"),
            bottom=Side(style="thin"),
        )

        for col, header in enumerate(columns, 1):
            cell = worksheet.cell(row=1, column=col, value=header)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
            cell.border = thin_border

        if len(columns) == 10:
            column_widths = [10, 20, 12, 12, 12, 10, 8, 15, 10, 30]
        else:
            column_widths = [10, 20, 12, 12, 10, 8, 15, 10, 30]

        for col, width in enumerate(column_widths, 1):
            worksheet.column_dimensions[openpyxl.utils.get_column_letter(col)].width = width

    def add_transaction(
        self,
        transaction: Transaction,
        *,
        member: str = "",
        project: str = "",
    ):
        if not self.sheets:
            raise Exception("请先创建工作簿")

        if self.strict_contract:
            validate_transaction_contract(transaction, self.classifier)

        tx_type = transaction.transaction_type
        if tx_type == "支出":
            self._add_expense(transaction, member=member, project=project)
        elif tx_type == "收入":
            self._add_income(transaction, member=member, project=project)
        elif tx_type == "转账":
            self._add_transfer(transaction, member=member, project=project)
        else:
            self._add_expense(transaction, member=member, project=project)

    def _add_expense(self, transaction: Transaction, *, member: str = "", project: str = ""):
        ws = self.sheets["支出"]
        row = self.sheet_rows["支出"]
        ws.cell(row=row, column=1, value="支出")
        ws.cell(row=row, column=2, value=format_export_date(transaction.date, getattr(transaction, "tx_time", None)))
        ws.cell(row=row, column=3, value=transaction.category)
        ws.cell(row=row, column=4, value=transaction.subcategory)
        ws.cell(row=row, column=5, value=transaction.account)
        ws.cell(row=row, column=6, value=round(float(transaction.amount), 2))
        ws.cell(row=row, column=7, value=member)
        ws.cell(row=row, column=8, value=getattr(transaction, "merchant", None) or "")
        ws.cell(row=row, column=9, value=project)
        ws.cell(row=row, column=10, value=transaction.description or "")
        self.sheet_rows["支出"] += 1

    def _add_income(self, transaction: Transaction, *, member: str = "", project: str = ""):
        ws = self.sheets["收入"]
        row = self.sheet_rows["收入"]
        ws.cell(row=row, column=1, value="收入")
        ws.cell(row=row, column=2, value=format_export_date(transaction.date, getattr(transaction, "tx_time", None)))
        ws.cell(row=row, column=3, value=transaction.category)
        ws.cell(row=row, column=4, value=transaction.subcategory)
        ws.cell(row=row, column=5, value=transaction.account)
        ws.cell(row=row, column=6, value=round(float(transaction.amount), 2))
        ws.cell(row=row, column=7, value=member)
        ws.cell(row=row, column=8, value=getattr(transaction, "merchant", None) or "")
        ws.cell(row=row, column=9, value=project)
        ws.cell(row=row, column=10, value=transaction.description or "")
        self.sheet_rows["收入"] += 1

    def _add_transfer(self, transaction: Transaction, *, member: str = "", project: str = ""):
        ws = self.sheets["转账"]
        row = self.sheet_rows["转账"]
        ws.cell(row=row, column=1, value="转账")
        ws.cell(row=row, column=2, value=format_export_date(transaction.date, getattr(transaction, "tx_time", None)))
        ws.cell(row=row, column=3, value=transaction.account)
        ws.cell(row=row, column=4, value=transaction.transfer_to_account or "")
        ws.cell(row=row, column=5, value=round(float(transaction.amount), 2))
        ws.cell(row=row, column=6, value=member)
        ws.cell(row=row, column=7, value=getattr(transaction, "merchant", None) or "")
        ws.cell(row=row, column=8, value=project)
        ws.cell(row=row, column=9, value=transaction.description or "")
        self.sheet_rows["转账"] += 1

    def add_transactions(self, transactions: List[Transaction]):
        for transaction in transactions:
            self.add_transaction(transaction)

    def save(self, output_path: str):
        if self.workbook is None:
            raise Exception("没有工作簿可保存")
        output_dir = os.path.dirname(output_path)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
        try:
            self.workbook.save(output_path)
            print(f"成功保存文件：{output_path}")
        except Exception as e:
            raise Exception(f"保存文件失败：{e}")

    def generate(self, statement: BankStatement, output_path: str):
        self._create_workbook()
        self.add_transactions(statement.transactions)
        self.save(output_path)

        expense_count = self.sheet_rows["支出"] - 2
        income_count = self.sheet_rows["收入"] - 2
        transfer_count = self.sheet_rows["转账"] - 2

        print(f"生成完成，共 {len(statement.transactions)} 条记录")
        print(f"  支出: {expense_count} 条")
        print(f"  收入: {income_count} 条")
        print(f"  转账: {transfer_count} 条")
