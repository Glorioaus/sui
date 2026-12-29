"""
基础解析器模块
定义抽象解析器基类、分类映射逻辑及 V2 通用确定性工具（整数分、余额连续性校验、倾斜水印过滤）
"""
import json
import os
import re
from abc import ABC, abstractmethod
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import List, Optional, Tuple
from models import Transaction, BankStatement, RawRecord, RawStatement


class BaseParser(ABC):
    """
    基础解析器抽象类
    """

    def __init__(self, config_path: str = None):
        """
        初始化解析器
        """
        self.expense_mapping = self._load_category_mapping("category_mapping.json")
        self.income_mapping = self._load_category_mapping("category_mapping_income.json")

    def _load_category_mapping(self, filename: str) -> dict:
        """
        加载分类映射配置文件
        """
        config_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "config",
            filename
        )

        try:
            with open(config_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            print(f"警告：配置文件 {config_path} 未找到，使用默认分类")
            return {}
        except json.JSONDecodeError as e:
            print(f"警告：配置文件解析失败 {e}，使用默认分类")
            return {}

    def match_category(self, description: str, is_income: bool = False) -> Tuple[str, str]:
        """
        根据交易描述匹配分类和子分类
        返回：(分类, 子分类)
        """
        if not description:
            if is_income:
                return "其他收入", "意外来钱"
            return "其他杂项", "其他支出"

        description_lower = description.lower()
        mapping = self.income_mapping if is_income else self.expense_mapping

        for category, subcategories in mapping.items():
            for subcategory in subcategories:
                if subcategory.lower() in description_lower:
                    return category, subcategory

        if is_income:
            return "其他收入", "意外来钱"
        return "其他杂项", "其他支出"

    def parse_date(self, date_str: str) -> str:
        """
        解析日期格式，返回 YYYY-MM-DD 格式
        """
        date_str = str(date_str).strip()

        if len(date_str) == 8 and date_str.isdigit():
            return f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
        if "/" in date_str:
            parts = date_str.split("/")
            if len(parts) == 3:
                return f"{parts[0]}-{parts[1].zfill(2)}-{parts[2].zfill(2)}"
        if "-" in date_str:
            parts = date_str.split("-")
            if len(parts) == 3:
                return f"{parts[0]}-{parts[1].zfill(2)}-{parts[2].zfill(2)}"

        return date_str

    def parse_amount(self, amount_str: str) -> float:
        """
        解析金额字符串，返回浮点数
        """
        try:
            cleaned = re.sub(r"[¥￥,\s]", "", str(amount_str))
            return float(cleaned)
        except ValueError:
            return 0.0

    @staticmethod
    def parse_cents(amount_val) -> Tuple[int, int]:
        """
        使用 Decimal 精确解析金额为 (非负整数分, 原始符号)。
        原始符号：正数为 +1，负数为 -1，零或无效为 0。
        """
        if amount_val is None:
            return 0, 0
        s = str(amount_val).strip()
        if not s or s in ("/", "-", "--"):
            return 0, 0
        # 去除货币符号、千分位逗号和空白
        s = re.sub(r"[¥￥,\s]", "", s)
        try:
            d = Decimal(s)
        except InvalidOperation:
            return 0, 0
        cents = int((d.copy_abs() * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        if d < 0:
            return cents, -1
        if d > 0:
            return cents, 1
        return 0, 0

    @staticmethod
    def verify_adjacent_balances(records: List[RawRecord]) -> Tuple[Optional[bool], str]:
        """
        对带有连续 balance_after_cents 的储蓄卡记录做正序/逆序相邻余额校验。
        """
        bal_rows = [r for r in records if r.balance_after_cents is not None]
        n = len(bal_rows)
        if n < 2:
            return None, "无连续余额列或不足2笔"

        asc_ok = 0
        desc_ok = 0
        for i in range(1, n):
            prev_r = bal_rows[i - 1]
            cur_r = bal_rows[i]
            cur_signed = cur_r.raw_sign * cur_r.amount_cents
            prev_signed = prev_r.raw_sign * prev_r.amount_cents
            if prev_r.balance_after_cents + cur_signed == cur_r.balance_after_cents:
                asc_ok += 1
            if cur_r.balance_after_cents + prev_signed == prev_r.balance_after_cents:
                desc_ok += 1

        total = n - 1
        if asc_ok == total:
            return True, f"正序相邻余额校验 {asc_ok}/{total} 通过"
        if desc_ok == total:
            return True, f"逆序相邻余额校验 {desc_ok}/{total} 通过"
        return False, f"相邻余额存在不连续: 正序 {asc_ok}/{total}, 逆序 {desc_ok}/{total}"

    @staticmethod
    def is_reverse_order(records: List[RawRecord]) -> bool:
        """判断储蓄卡记录是否为时间倒序（如农行 PDF）。"""
        bal_rows = [r for r in records if r.balance_after_cents is not None]
        if len(bal_rows) < 2:
            return False
        asc_ok = 0
        desc_ok = 0
        for i in range(1, len(bal_rows)):
            prev_r, cur_r = bal_rows[i - 1], bal_rows[i]
            if prev_r.balance_after_cents + cur_r.raw_sign * cur_r.amount_cents == cur_r.balance_after_cents:
                asc_ok += 1
            if cur_r.balance_after_cents + prev_r.raw_sign * prev_r.amount_cents == prev_r.balance_after_cents:
                desc_ok += 1
        return desc_ok > asc_ok

    @staticmethod
    def strip_diagonal_watermarks(page):
        """
        过滤 PDF 页面中的旋转/倾斜水印字符，保留正常水平排版文字。
        """
        def _keep_obj(obj) -> bool:
            if obj.get("object_type") != "char":
                return True
            if not obj.get("upright", True):
                return False
            matrix = obj.get("matrix")
            if matrix and len(matrix) >= 4:
                if abs(matrix[1]) > 1e-3 or abs(matrix[2]) > 1e-3:
                    return False
            return True

        return page.filter(_keep_obj)

    @staticmethod
    def extract_last4(account_str: str) -> Optional[str]:
        """仅提取卡号/账号后四位，绝不保存完整账号。"""
        if not account_str:
            return None
        digits = re.findall(r"\d", str(account_str))
        if len(digits) >= 4:
            return "".join(digits[-4:])
        return None

    def parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement:
        """
        V2 无损解析入口：保留全部原始流水行（不做删行、退款对冲或银行卡过滤）。
        各银行解析器应实现本方法。
        """
        raise NotImplementedError(f"{self.__class__.__name__} 尚未实现 parse_raw()")

    @abstractmethod
    def parse(self, file_path: str) -> BankStatement:
        """
        解析账单文件，返回银行账单对象（旧版两阶段转换兼容）
        """
        pass

    @abstractmethod
    def get_supported_extensions(self) -> List[str]:
        """
        返回支持的文件扩展名列表
        """
        pass
