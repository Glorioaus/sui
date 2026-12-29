"""
账单文件清单扫描模块
负责固定批次文件范围、排除模板/压缩包/旧输出、检测同内容改名重复与同名不同内容冲突
"""
import hashlib
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from main import FILE_PATTERNS


EXCLUDED_DIR_NAMES = {"原始压缩包"}
EXCLUDED_FILE_NAMES = {"template.xls"}
OLD_OUTPUT_RE = re.compile(r"(?:_随手记\.xlsx$|^merged_.*\.xlsx$)", re.IGNORECASE)
CCB_CREDIT_PERIOD_RE = re.compile(r"(?:建行|建设银行)信用卡.*?(20\d{2})(\d{2})", re.IGNORECASE)


@dataclass
class InventoryItem:
    path: str
    rel_path: str
    filename: str
    role: str  # 'primary' | 'historical' | 'archive' | 'excluded'
    status: str  # 'active' | 'duplicate_content' | 'archived_mail_backup' | 'excluded' | 'unsupported' | 'corrupted'
    parser_cls: Optional[type] = None
    parser_desc: str = ""
    file_sha256: Optional[str] = None
    size_bytes: int = 0
    note: str = ""


@dataclass
class InventoryResult:
    items: List[InventoryItem] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def active_items(self) -> List[InventoryItem]:
        return [it for it in self.items if it.status == "active"]

    @property
    def excluded_items(self) -> List[InventoryItem]:
        return [it for it in self.items if it.status == "excluded"]

    @property
    def problem_items(self) -> List[InventoryItem]:
        return [it for it in self.items if it.status in ("unsupported", "corrupted")]


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def match_parser_quiet(filename: str) -> Tuple[Optional[type], str]:
    lower_name = filename.lower()
    for pattern, parser_class, desc in FILE_PATTERNS:
        if re.search(pattern, lower_name, re.IGNORECASE):
            return parser_class, desc
    return None, ""


def _quick_integrity_check(path: str, ext: str) -> Tuple[bool, str]:
    """轻量级损坏检测：空文件或 PDF/XLS/XLSX 明显损坏魔数。"""
    try:
        size = os.path.getsize(path)
        if size == 0:
            return False, "空文件"
        with open(path, "rb") as f:
            head = f.read(8)
        if ext == ".pdf" and not head.startswith(b"%PDF-"):
            return False, "PDF 文件头损坏"
        if ext == ".xlsx" and not head.startswith(b"PK"):
            return False, "XLSX 文件头损坏"
        if ext == ".xls" and not (head.startswith(b"\xd0\xcf\x11\xe0") or head.startswith(b"PK")):
            return False, "XLS 文件头损坏"
    except OSError as exc:
        return False, f"无法读取: {exc}"
    return True, ""


def scan_inventory(input_dir: str) -> InventoryResult:
    """
    递归扫描 input_dir，返回分类清单与冲突警告。
    """
    root = Path(input_dir).resolve()
    result = InventoryResult()
    if not root.exists():
        result.warnings.append(f"输入目录不存在: {input_dir}")
        return result

    # 预收集主目录已有的建行信用卡 PDF 账期，避免 原始邮件/*.eml 重复入账
    ccb_pdf_periods = set()
    all_files: List[Path] = []
    for dirpath, _, filenames in os.walk(root):
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            all_files.append(p)
            rel_parts = p.relative_to(root).parts
            if "原始邮件" not in rel_parts and fn.lower().endswith(".pdf"):
                m = CCB_CREDIT_PERIOD_RE.search(fn)
                if m:
                    ccb_pdf_periods.add(f"{m.group(1)}{m.group(2)}")

    # 按 primary 优先于 historical 再到 archive 的顺序排序，同级下短文件名优先（原件优于 -副本）
    def _order_key(p: Path) -> Tuple[int, int, str]:
        parts = p.relative_to(root).parts
        rel_str = str(p.relative_to(root))
        if "历史账单" in parts:
            return (1, len(p.name), rel_str)
        if "原始邮件" in parts:
            return (2, len(p.name), rel_str)
        if "原始压缩包" in parts:
            return (3, len(p.name), rel_str)
        return (0, len(p.name), rel_str)

    all_files.sort(key=_order_key)

    seen_sha256: Dict[str, str] = {}
    seen_filename_sha: Dict[str, List[Tuple[str, str]]] = {}

    for p in all_files:
        rel_path = str(p.relative_to(root))
        rel_parts = p.relative_to(root).parts
        fn = p.name
        ext = p.suffix.lower()
        size = p.stat().st_size

        # 排除规则：隐藏/临时文件、template.xls、原始压缩包、旧输出
        if (
            fn.startswith(".")
            or fn.startswith("~")
            or fn.lower() in EXCLUDED_FILE_NAMES
            or any(d in EXCLUDED_DIR_NAMES for d in rel_parts[:-1])
            or OLD_OUTPUT_RE.search(fn)
        ):
            result.items.append(InventoryItem(
                path=str(p),
                rel_path=rel_path,
                filename=fn,
                role="excluded",
                status="excluded",
                size_bytes=size,
                note="模板/压缩包/临时文件/旧输出",
            ))
            continue

        # 判定来源角色
        if "历史账单" in rel_parts[:-1]:
            role = "historical"
        elif "原始邮件" in rel_parts[:-1]:
            role = "archive"
        else:
            role = "primary"

        # 建行原始邮件备份：主目录已有同账期 PDF 时仅保留归档溯源
        if role == "archive" and ext == ".eml":
            m = CCB_CREDIT_PERIOD_RE.search(fn)
            if m and f"{m.group(1)}{m.group(2)}" in ccb_pdf_periods:
                result.items.append(InventoryItem(
                    path=str(p),
                    rel_path=rel_path,
                    filename=fn,
                    role=role,
                    status="archived_mail_backup",
                    file_sha256=sha256_file(str(p)),
                    size_bytes=size,
                    note="已有同账期 PDF 整理版，仅作原始邮件归档",
                ))
                continue

        # 匹配解析器
        parser_cls, parser_desc = match_parser_quiet(fn)
        if parser_cls is None:
            result.items.append(InventoryItem(
                path=str(p),
                rel_path=rel_path,
                filename=fn,
                role=role,
                status="unsupported",
                size_bytes=size,
                note="未匹配到支持的解析器规则",
            ))
            result.warnings.append(f"未识别文件: {rel_path}")
            continue

        # 轻量损坏检测
        ok, err_note = _quick_integrity_check(str(p), ext)
        file_hash = sha256_file(str(p))
        if not ok:
            result.items.append(InventoryItem(
                path=str(p),
                rel_path=rel_path,
                filename=fn,
                role=role,
                status="corrupted",
                parser_cls=parser_cls,
                parser_desc=parser_desc,
                file_sha256=file_hash,
                size_bytes=size,
                note=err_note,
            ))
            result.warnings.append(f"损坏文件: {rel_path} ({err_note})")
            continue

        # 同内容改名去重
        if file_hash in seen_sha256:
            first_rel = seen_sha256[file_hash]
            result.items.append(InventoryItem(
                path=str(p),
                rel_path=rel_path,
                filename=fn,
                role=role,
                status="duplicate_content",
                parser_cls=parser_cls,
                parser_desc=parser_desc,
                file_sha256=file_hash,
                size_bytes=size,
                note=f"与 {first_rel} 内容完全一致，跳过重复解析",
            ))
            continue

        # 同名不同内容冲突检测（两份均保留为 active）
        fn_key = fn.lower()
        prior = seen_filename_sha.get(fn_key, [])
        if prior and all(h != file_hash for _, h in prior):
            conflict_paths = ", ".join(rp for rp, _ in prior)
            result.warnings.append(f"同名不同内容冲突: {rel_path} 与 {conflict_paths} 均已保留")
        seen_filename_sha.setdefault(fn_key, []).append((rel_path, file_hash))
        seen_sha256[file_hash] = rel_path

        result.items.append(InventoryItem(
            path=str(p),
            rel_path=rel_path,
            filename=fn,
            role=role,
            status="active",
            parser_cls=parser_cls,
            parser_desc=parser_desc,
            file_sha256=file_hash,
            size_bytes=size,
        ))

    return result
