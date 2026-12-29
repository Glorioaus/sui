"""
SQLite 账本存储、稳定事件防重、线上既有流水去重与三态导入批次管理（V2.0–V2.2）
"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from base_parser import BaseParser
from classifier import Classifier
from excel_generator import ExcelGenerator
from inventory import InventoryItem, scan_inventory, sha256_file
from models import RawRecord, RawStatement, StatementLockedError, Transaction


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS source_files (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    file_sha256        TEXT NOT NULL UNIQUE,
    rel_path           TEXT NOT NULL,
    source_role        TEXT NOT NULL,
    institution        TEXT NOT NULL,
    account_name       TEXT NOT NULL,
    parse_status       TEXT NOT NULL,
    row_count          INTEGER NOT NULL DEFAULT 0,
    balance_check_ok   INTEGER,
    balance_check_note TEXT,
    ingested_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS statement_periods (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    account_name   TEXT NOT NULL,
    billing_period TEXT,
    period_start   TEXT,
    period_end     TEXT,
    statement_date TEXT
);

CREATE TABLE IF NOT EXISTS raw_records (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file_id      INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    source_row_no       INTEGER NOT NULL,
    institution         TEXT NOT NULL,
    account_name        TEXT NOT NULL,
    tx_date             TEXT NOT NULL,
    raw_tx_date         TEXT,
    tx_time             TEXT,
    post_date           TEXT,
    billing_period      TEXT,
    direction           TEXT NOT NULL,
    amount_cents        INTEGER NOT NULL CHECK (amount_cents >= 0),
    raw_sign            INTEGER NOT NULL,
    balance_after_cents INTEGER,
    card_last4          TEXT,
    order_id            TEXT,
    parent_order_id     TEXT,
    merchant_order_id   TEXT,
    payment_method      TEXT,
    raw_status          TEXT,
    raw_category        TEXT,
    counterparty        TEXT,
    product_desc        TEXT,
    extra_json          TEXT,
    UNIQUE (source_file_id, source_row_no)
);

CREATE TABLE IF NOT EXISTS business_events (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key             TEXT NOT NULL UNIQUE,
    first_raw_id          INTEGER NOT NULL REFERENCES raw_records(id),
    latest_raw_id         INTEGER NOT NULL REFERENCES raw_records(id),
    source_role           TEXT NOT NULL,
    institution           TEXT NOT NULL,
    account_name          TEXT NOT NULL,
    tx_date               TEXT NOT NULL,
    raw_tx_date           TEXT,
    tx_time               TEXT,
    post_date             TEXT,
    billing_period        TEXT,
    direction             TEXT NOT NULL,
    amount_cents          INTEGER NOT NULL CHECK (amount_cents >= 0),
    raw_sign              INTEGER NOT NULL,
    balance_after_cents   INTEGER,
    card_last4            TEXT,
    order_id              TEXT,
    parent_order_id       TEXT,
    merchant_order_id     TEXT,
    payment_method        TEXT,
    raw_status            TEXT,
    raw_category          TEXT,
    counterparty          TEXT,
    product_desc          TEXT,
    reconcile_disposition TEXT NOT NULL DEFAULT 'UNPROCESSED',
    disposition_note      TEXT,
    updated_at            TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_raw_tx_date ON raw_records(tx_date);
CREATE INDEX IF NOT EXISTS idx_raw_order_id ON raw_records(order_id);
CREATE INDEX IF NOT EXISTS idx_raw_parent_order_id ON raw_records(parent_order_id);
CREATE INDEX IF NOT EXISTS idx_evt_account_date ON business_events(account_name, tx_date);
CREATE INDEX IF NOT EXISTS idx_evt_order_id ON business_events(order_id);
CREATE INDEX IF NOT EXISTS idx_evt_parent_order_id ON business_events(parent_order_id);

CREATE TABLE IF NOT EXISTS match_groups (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    group_type          TEXT NOT NULL,
    confirmation_status TEXT NOT NULL DEFAULT 'AUTO_CONFIRMED',
    rationale           TEXT,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS match_members (
    group_id        INTEGER NOT NULL REFERENCES match_groups(id) ON DELETE CASCADE,
    event_id        INTEGER NOT NULL REFERENCES business_events(id),
    member_role     TEXT NOT NULL,
    allocated_cents INTEGER NOT NULL,
    PRIMARY KEY (group_id, event_id, member_role)
);

CREATE TABLE IF NOT EXISTS import_batches (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    target_month         TEXT NOT NULL,
    excel_path           TEXT NOT NULL,
    excel_sha256         TEXT NOT NULL,
    expense_count        INTEGER NOT NULL DEFAULT 0,
    expense_total_cents  INTEGER NOT NULL DEFAULT 0,
    income_count         INTEGER NOT NULL DEFAULT 0,
    income_total_cents   INTEGER NOT NULL DEFAULT 0,
    transfer_count       INTEGER NOT NULL DEFAULT 0,
    transfer_total_cents INTEGER NOT NULL DEFAULT 0,
    status               TEXT NOT NULL, -- 'PENDING_IMPORT' | 'PENDING_VERIFY' | 'VERIFIED' | 'SUPERSEDED'
    created_at           TEXT NOT NULL,
    confirmed_at         TEXT
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_dedup_key       TEXT NOT NULL UNIQUE,
    primary_event_id      INTEGER REFERENCES business_events(id),
    match_group_id        INTEGER REFERENCES match_groups(id),
    entry_type            TEXT NOT NULL CHECK (entry_type IN ('支出', '收入', '转账')),
    entry_date            TEXT NOT NULL,
    category_l1           TEXT,
    category_l2           TEXT,
    account_from          TEXT NOT NULL,
    account_to            TEXT,
    amount_cents          INTEGER NOT NULL CHECK (amount_cents > 0),
    merchant              TEXT,
    member                TEXT,
    project               TEXT,
    note                  TEXT,
    classification_source TEXT NOT NULL,
    batch_id              INTEGER REFERENCES import_batches(id),
    export_status         TEXT NOT NULL DEFAULT 'PENDING' -- 'PENDING' | 'PENDING_IMPORT' | 'PENDING_VERIFY' | 'VERIFIED'
);

CREATE TABLE IF NOT EXISTS learned_rules (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    match_field    TEXT NOT NULL,
    pattern        TEXT NOT NULL,
    direction      TEXT NOT NULL,
    account_filter TEXT,
    action_type    TEXT NOT NULL,
    category_l1    TEXT,
    category_l2    TEXT,
    target_account TEXT,
    source         TEXT NOT NULL,
    hit_count      INTEGER NOT NULL DEFAULT 0,
    active         INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS review_decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_key  TEXT NOT NULL UNIQUE,
    decision_type TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    note          TEXT,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS external_booked_records (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_key  TEXT NOT NULL UNIQUE,
    tx_date      TEXT NOT NULL,
    account_name TEXT NOT NULL,
    direction    TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    note         TEXT,
    created_at   TEXT NOT NULL
);
"""


# 2026-12-29 只读核验随手记线上「标准理财」确认已记账的边界流水（不含账户总余额）
KNOWN_ONLINE_RECORDS = [
    ("online:2026-05-01:wx:39800", "2026-05-01", "微信", "OUT", 39800, "线上已记：2026-05-01 微信消费"),
    ("online:2026-05-01:wx:7500", "2026-05-01", "微信", "OUT", 7500, "线上已记：2026-05-01 微信消费"),
    ("online:2026-05-01:spdb:5219", "2026-05-01", "浦发信用卡", "OUT", 5219, "线上已记：2026-05-01 浦发消费"),
    ("online:2026-05-01:spdb:80", "2026-05-01", "浦发信用卡", "OUT", 80, "线上已包含于 2026-05-01 浦发平账锚点（差额=0分）"),
    ("online:2026-12-21:cmb:12788", "2026-12-21", "招商信用卡", "OUT", 12788, "线上已手记：2026-12-21 招商信用卡"),
    ("online:2026-12-21:cmb:1068", "2026-12-21", "招商信用卡", "OUT", 1068, "线上已手记：2026-12-21 招商信用卡"),
    ("online:2026-12-29:cmb:1408", "2026-12-29", "招商信用卡", "OUT", 1408, "线上已手记：2026-12-29 招商信用卡"),
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_desc(text: str) -> str:
    return re.sub(r"[\s\-－_]+", "", text or "").lower()


def compute_event_keys(records: List[RawRecord]) -> List[str]:
    """为单个账单文件内的一组原始流水生成稳定且独立于交易状态的 event_key。"""
    keys: List[str] = [""] * len(records)
    if not records:
        return keys

    is_rev = BaseParser.is_reverse_order(records)
    iter_indices = list(range(len(records) - 1, -1, -1)) if is_rev else list(range(len(records)))

    bal_counts: Dict[Tuple, int] = {}
    cc_counts: Dict[Tuple, int] = {}

    for idx in iter_indices:
        r = records[idx]
        if r.order_id:
            is_refund_event = (
                (r.raw_status == "退款成功")
                or (r.parent_order_id is not None)
                or (r.institution == "wechat" and r.direction == "IN" and "退款" in (r.raw_category or ""))
            )
            event_kind = "REFUND" if is_refund_event else r.direction
            keys[idx] = _sha256_text(f"{r.institution}|oid|{r.order_id}|{event_kind}")
        elif r.balance_after_cents is not None:
            sig = (r.account_name, r.tx_date, r.raw_sign, r.amount_cents, r.balance_after_cents)
            seq = bal_counts.get(sig, 0) + 1
            bal_counts[sig] = seq
            keys[idx] = _sha256_text(
                f"{r.account_name}|bal|{r.tx_date}|{r.raw_sign}|{r.amount_cents}|{r.balance_after_cents}|#{seq}"
            )
        else:
            norm_desc = _normalize_desc(r.product_desc or r.counterparty or "")
            sig = (
                r.account_name,
                r.tx_date,
                r.post_date or "",
                r.card_last4 or "",
                r.raw_sign,
                r.amount_cents,
                norm_desc,
            )
            seq = cc_counts.get(sig, 0) + 1
            cc_counts[sig] = seq
            keys[idx] = _sha256_text(
                f"{r.account_name}|cc|{r.tx_date}|{r.post_date or ''}|{r.card_last4 or ''}|"
                f"{r.raw_sign}|{r.amount_cents}|{norm_desc}|#{seq}"
            )

    return keys


@dataclass
class FileIngestResult:
    rel_path: str
    institution: str
    account_name: str
    parse_status: str
    raw_rows: int = 0
    new_events: int = 0
    updated_events: int = 0
    balance_check_ok: Optional[bool] = None
    note: str = ""


class LedgerStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def seed_known_online_records(self) -> int:
        now = _now_iso()
        inserted = 0
        with self.conn:
            for key, d, acct, direction, cents, note in KNOWN_ONLINE_RECORDS:
                cur = self.conn.execute(
                    """
                    INSERT OR IGNORE INTO external_booked_records (
                        booking_key, tx_date, account_name, direction, amount_cents, note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (key, d, acct, direction, cents, note, now),
                )
                if cur.rowcount:
                    inserted += 1
        return inserted

    def ingest_statement(
        self,
        file_sha256: str,
        rel_path: str,
        source_role: str,
        stmt: RawStatement,
    ) -> FileIngestResult:
        existing_file = self.conn.execute(
            "SELECT id, parse_status FROM source_files WHERE file_sha256 = ?",
            (file_sha256,),
        ).fetchone()
        if existing_file and existing_file["parse_status"] == "PARSED":
            return FileIngestResult(
                rel_path=rel_path,
                institution=stmt.institution,
                account_name=stmt.account_name,
                parse_status="SKIPPED_EXISTING",
                raw_rows=len(stmt.records),
                balance_check_ok=stmt.balance_check_ok,
                note="文件哈希已存在且已解析，跳过",
            )

        now = _now_iso()
        event_keys = compute_event_keys(stmt.records)
        bal_int = None if stmt.balance_check_ok is None else (1 if stmt.balance_check_ok else 0)
        new_events = 0
        updated_events = 0

        with self.conn:
            if existing_file:
                source_file_id = existing_file["id"]
                self.conn.execute(
                    """
                    UPDATE source_files
                    SET rel_path=?, source_role=?, institution=?, account_name=?,
                        parse_status='PARSED', row_count=?, balance_check_ok=?,
                        balance_check_note=?, ingested_at=?
                    WHERE id=?
                    """,
                    (
                        rel_path, source_role, stmt.institution, stmt.account_name,
                        len(stmt.records), bal_int, stmt.balance_check_note, now, source_file_id,
                    ),
                )
            else:
                cur = self.conn.execute(
                    """
                    INSERT INTO source_files (
                        file_sha256, rel_path, source_role, institution, account_name,
                        parse_status, row_count, balance_check_ok, balance_check_note, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, 'PARSED', ?, ?, ?, ?)
                    """,
                    (
                        file_sha256, rel_path, source_role, stmt.institution, stmt.account_name,
                        len(stmt.records), bal_int, stmt.balance_check_note, now,
                    ),
                )
                source_file_id = cur.lastrowid

            for p in stmt.periods:
                self.conn.execute(
                    """
                    INSERT INTO statement_periods (
                        source_file_id, account_name, billing_period, period_start, period_end, statement_date
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (source_file_id, stmt.account_name, p.billing_period, p.period_start, p.period_end, p.statement_date),
                )

            for r, ek in zip(stmt.records, event_keys):
                cur_raw = self.conn.execute(
                    """
                    INSERT OR IGNORE INTO raw_records (
                        source_file_id, source_row_no, institution, account_name,
                        tx_date, raw_tx_date, tx_time, post_date, billing_period,
                        direction, amount_cents, raw_sign, balance_after_cents,
                        card_last4, order_id, parent_order_id, merchant_order_id,
                        payment_method, raw_status, raw_category, counterparty,
                        product_desc, extra_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source_file_id, r.source_row_no, r.institution, r.account_name,
                        r.tx_date, r.raw_tx_date, r.tx_time, r.post_date, r.billing_period,
                        r.direction, r.amount_cents, r.raw_sign, r.balance_after_cents,
                        r.card_last4, r.order_id, r.parent_order_id, r.merchant_order_id,
                        r.payment_method, r.raw_status, r.raw_category, r.counterparty,
                        r.product_desc, r.extra_json,
                    ),
                )
                raw_id = cur_raw.lastrowid
                if not raw_id:
                    row_found = self.conn.execute(
                        "SELECT id FROM raw_records WHERE source_file_id = ? AND source_row_no = ?",
                        (source_file_id, r.source_row_no),
                    ).fetchone()
                    raw_id = row_found["id"]

                existing_evt = self.conn.execute(
                    "SELECT id, source_role, raw_status FROM business_events WHERE event_key = ?",
                    (ek,),
                ).fetchone()

                if existing_evt is None:
                    self.conn.execute(
                        """
                        INSERT INTO business_events (
                            event_key, first_raw_id, latest_raw_id, source_role,
                            institution, account_name, tx_date, raw_tx_date, tx_time,
                            post_date, billing_period, direction, amount_cents, raw_sign,
                            balance_after_cents, card_last4, order_id, parent_order_id,
                            merchant_order_id, payment_method, raw_status, raw_category,
                            counterparty, product_desc, reconcile_disposition, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'UNPROCESSED', ?)
                        """,
                        (
                            ek, raw_id, raw_id, source_role,
                            r.institution, r.account_name, r.tx_date, r.raw_tx_date, r.tx_time,
                            r.post_date, r.billing_period, r.direction, r.amount_cents, r.raw_sign,
                            r.balance_after_cents, r.card_last4, r.order_id, r.parent_order_id,
                            r.merchant_order_id, r.payment_method, r.raw_status, r.raw_category,
                            r.counterparty, r.product_desc, now,
                        ),
                    )
                    new_events += 1
                else:
                    should_update = (
                        source_role == "primary"
                        or existing_evt["source_role"] != "primary"
                        or (r.raw_status and r.raw_status != existing_evt["raw_status"])
                    )
                    if should_update:
                        new_role = "primary" if (source_role == "primary" or existing_evt["source_role"] == "primary") else source_role
                        self.conn.execute(
                            """
                            UPDATE business_events
                            SET latest_raw_id=?, source_role=?, tx_time=COALESCE(?, tx_time),
                                post_date=COALESCE(?, post_date), billing_period=COALESCE(?, billing_period),
                                payment_method=COALESCE(?, payment_method), raw_status=COALESCE(?, raw_status),
                                parent_order_id=COALESCE(?, parent_order_id),
                                merchant_order_id=COALESCE(?, merchant_order_id),
                                counterparty=COALESCE(?, counterparty),
                                product_desc=COALESCE(?, product_desc),
                                updated_at=?
                            WHERE id=?
                            """,
                            (
                                raw_id, new_role, r.tx_time, r.post_date, r.billing_period,
                                r.payment_method, r.raw_status, r.parent_order_id,
                                r.merchant_order_id, r.counterparty, r.product_desc,
                                now, existing_evt["id"],
                            ),
                        )
                        updated_events += 1

        return FileIngestResult(
            rel_path=rel_path,
            institution=stmt.institution,
            account_name=stmt.account_name,
            parse_status="PARSED",
            raw_rows=len(stmt.records),
            new_events=new_events,
            updated_events=updated_events,
            balance_check_ok=stmt.balance_check_ok,
            note=stmt.balance_check_note,
        )

    def record_file_issue(
        self,
        item: InventoryItem,
        parse_status: str,
        note: str,
        institution: str = "unknown",
        account_name: str = "未知",
    ) -> None:
        if not item.file_sha256:
            return
        now = _now_iso()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO source_files (
                    file_sha256, rel_path, source_role, institution, account_name,
                    parse_status, row_count, balance_check_ok, balance_check_note, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, NULL, ?, ?)
                ON CONFLICT(file_sha256) DO UPDATE SET
                    parse_status=excluded.parse_status,
                    balance_check_note=excluded.balance_check_note,
                    ingested_at=excluded.ingested_at
                """,
                (item.file_sha256, item.rel_path, item.role, institution, account_name, parse_status, note, now),
            )

    def ingest_directory(
        self,
        input_dir: str,
        passwords: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[FileIngestResult], List[str]]:
        inv = scan_inventory(input_dir)
        results: List[FileIngestResult] = []
        passwords = passwords or {}

        for item in inv.items:
            if item.status == "corrupted":
                self.record_file_issue(item, "CORRUPTED", item.note)
                results.append(FileIngestResult(
                    rel_path=item.rel_path,
                    institution="unknown",
                    account_name="未知",
                    parse_status="CORRUPTED",
                    note=item.note,
                ))
                continue
            if item.status != "active" or item.parser_cls is None:
                continue

            parser = item.parser_cls()
            inst = getattr(parser, "INSTITUTION", item.parser_cls.__name__.lower())
            acct = getattr(parser, "account_name", "未知")

            existing = self.conn.execute(
                "SELECT parse_status, row_count, balance_check_ok, balance_check_note FROM source_files WHERE file_sha256 = ?",
                (item.file_sha256,),
            ).fetchone()
            if existing and existing["parse_status"] == "PARSED":
                b_ok = None if existing["balance_check_ok"] is None else bool(existing["balance_check_ok"])
                results.append(FileIngestResult(
                    rel_path=item.rel_path,
                    institution=inst,
                    account_name=acct,
                    parse_status="SKIPPED_EXISTING",
                    raw_rows=existing["row_count"],
                    balance_check_ok=b_ok,
                    note="文件哈希已存在且已解析，跳过",
                ))
                continue

            pwd = passwords.get(inst) or passwords.get(item.rel_path)
            try:
                stmt = parser.parse_raw(item.path, password=pwd)
                res = self.ingest_statement(item.file_sha256, item.rel_path, item.role, stmt)
                results.append(res)
            except StatementLockedError as exc:
                note = "需要密码解锁（仅在本地内存使用，不落盘）"
                self.record_file_issue(item, "LOCKED_NEED_PASSWORD", note, inst, acct)
                results.append(FileIngestResult(
                    rel_path=item.rel_path,
                    institution=exc.institution or inst,
                    account_name=exc.account_name or acct,
                    parse_status="LOCKED_NEED_PASSWORD",
                    note=note,
                ))
            except Exception as exc:
                note = f"解析失败: {exc}"
                self.record_file_issue(item, "FAILED", note, inst, acct)
                results.append(FileIngestResult(
                    rel_path=item.rel_path,
                    institution=inst,
                    account_name=acct,
                    parse_status="FAILED",
                    note=note,
                ))

        return results, inv.warnings

    # ---------------- V2.2 三态导入批次管理 ----------------

    def create_import_batch(self, target_month: str, out_dir: str) -> dict:
        """
        生成指定自然月（YYYY-MM）的随手记导入表（独立批次不可变文件 + 便于查看的最新副本）、
        行号清单 manifest、脱敏待审 JSON 与核对预览报告。
        批次三态：PENDING_IMPORT（待导入）/ PENDING_VERIFY（待核实）/ VERIFIED（已核对）。
        """
        pv = self.conn.execute(
            "SELECT id FROM import_batches WHERE target_month = ? AND status = 'PENDING_VERIFY'",
            (target_month,),
        ).fetchone()
        if pv:
            raise RuntimeError(
                f"{target_month} 存在【待核实】批次 (batch_id={pv['id']})，"
                "超时或中断后请先查证线上结果并调用 verify-batch，禁止盲目重复生成/提交整批"
            )

        os.makedirs(out_dir, exist_ok=True)
        report_path = os.path.join(out_dir, f"preview_report_{target_month}.md")
        pending_path = os.path.join(out_dir, f"pending_{target_month}.json")

        with self.conn:
            # 释放此前未提交的旧预览批次
            old_batches = self.conn.execute(
                "SELECT id FROM import_batches WHERE target_month = ? AND status = 'PENDING_IMPORT'",
                (target_month,),
            ).fetchall()
            for ob in old_batches:
                self.conn.execute(
                    "UPDATE ledger_entries SET batch_id = NULL, export_status = 'PENDING' WHERE batch_id = ? AND export_status = 'PENDING_IMPORT'",
                    (ob["id"],),
                )
                self.conn.execute(
                    "UPDATE import_batches SET status = 'SUPERSEDED' WHERE id = ?",
                    (ob["id"],),
                )

            if target_month == "2026-05":
                rows = self.conn.execute(
                    """
                    SELECT le.*, be.tx_time AS event_tx_time
                    FROM ledger_entries le
                    LEFT JOIN business_events be ON le.primary_event_id = be.id
                    WHERE (SUBSTR(le.entry_date, 1, 7) = ? OR le.entry_date < '2026-05-01')
                      AND le.export_status = 'PENDING'
                      AND le.batch_id IS NULL
                    ORDER BY le.entry_date ASC, COALESCE(be.tx_time, '') ASC, le.id ASC
                    """,
                    (target_month,),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    """
                    SELECT le.*, be.tx_time AS event_tx_time
                    FROM ledger_entries le
                    LEFT JOIN business_events be ON le.primary_event_id = be.id
                    WHERE SUBSTR(le.entry_date, 1, 7) = ?
                      AND le.export_status = 'PENDING'
                      AND le.batch_id IS NULL
                    ORDER BY le.entry_date ASC, COALESCE(be.tx_time, '') ASC, le.id ASC
                    """,
                    (target_month,),
                ).fetchall()

            batch_id: Optional[int] = None
            excel_path: Optional[str] = None
            latest_excel_path: Optional[str] = None
            manifest_path: Optional[str] = None
            excel_sha = ""
            exp_cnt = inc_cnt = tr_cnt = 0
            exp_cents = inc_cents = tr_cents = 0
            fallback_cnt = 0
            by_acct: Dict[str, dict] = defaultdict(lambda: {"exp_cnt": 0, "exp_c": 0, "inc_cnt": 0, "inc_c": 0, "tr_out_c": 0, "tr_in_c": 0})
            sheet_manifest: Dict[str, List[dict]] = {"支出": [], "收入": [], "转账": []}

            if rows:
                now = _now_iso()
                # 先占位获取不可变 batch_id，再写出独立批次文件与 SHA256
                cur = self.conn.execute(
                    """
                    INSERT INTO import_batches (
                        target_month, excel_path, excel_sha256,
                        expense_count, expense_total_cents,
                        income_count, income_total_cents,
                        transfer_count, transfer_total_cents,
                        status, created_at
                    ) VALUES (?, '', '', 0, 0, 0, 0, 0, 0, 'PENDING_IMPORT', ?)
                    """,
                    (target_month, now),
                )
                batch_id = cur.lastrowid
                excel_path = os.path.join(out_dir, f"sui_import_{target_month}_batch{batch_id}.xlsx")
                latest_excel_path = os.path.join(out_dir, f"sui_import_{target_month}.xlsx")
                manifest_path = os.path.join(out_dir, f"manifest_batch_{batch_id}.json")

                clf = Classifier(self.conn)
                gen = ExcelGenerator(strict_contract=True, classifier=clf)
                gen._create_workbook()

                for r in rows:
                    tx = Transaction(
                        date=r["entry_date"],
                        category=r["category_l1"] or ("转账" if r["entry_type"] == "转账" else ""),
                        subcategory=r["category_l2"] or "",
                        account=r["account_from"],
                        amount=r["amount_cents"] / 100.0,
                        description=r["note"] or "",
                        transaction_type=r["entry_type"],
                        transfer_to_account=r["account_to"],
                        merchant=r["merchant"] or "",
                        tx_time=r["event_tx_time"],
                    )
                    sheet_row = gen.sheet_rows[r["entry_type"]]
                    gen.add_transaction(tx, member=r["member"] or "", project=r["project"] or "")
                    sheet_manifest[r["entry_type"]].append({
                        "row": sheet_row,
                        "entry_id": r["id"],
                        "date": r["entry_date"],
                        "account_from": r["account_from"],
                        "account_to": r["account_to"] or "",
                        "amount_yuan": round(r["amount_cents"] / 100.0, 2),
                    })

                    if r["classification_source"] == "FALLBACK":
                        fallback_cnt += 1
                    if r["entry_type"] == "支出":
                        exp_cnt += 1
                        exp_cents += r["amount_cents"]
                        by_acct[r["account_from"]]["exp_cnt"] += 1
                        by_acct[r["account_from"]]["exp_c"] += r["amount_cents"]
                    elif r["entry_type"] == "收入":
                        inc_cnt += 1
                        inc_cents += r["amount_cents"]
                        by_acct[r["account_from"]]["inc_cnt"] += 1
                        by_acct[r["account_from"]]["inc_c"] += r["amount_cents"]
                    else:
                        tr_cnt += 1
                        tr_cents += r["amount_cents"]
                        by_acct[r["account_from"]]["tr_out_c"] += r["amount_cents"]
                        by_acct[r["account_to"]]["tr_in_c"] += r["amount_cents"]

                gen.save(excel_path)
                shutil.copy2(excel_path, latest_excel_path)
                excel_sha = sha256_file(excel_path)

                self.conn.execute(
                    """
                    UPDATE import_batches
                    SET excel_path=?, excel_sha256=?,
                        expense_count=?, expense_total_cents=?,
                        income_count=?, income_total_cents=?,
                        transfer_count=?, transfer_total_cents=?
                    WHERE id=?
                    """,
                    (excel_path, excel_sha, exp_cnt, exp_cents, inc_cnt, inc_cents, tr_cnt, tr_cents, batch_id),
                )

                entry_ids = [r["id"] for r in rows]
                placeholders = ",".join("?" for _ in entry_ids)
                self.conn.execute(
                    f"UPDATE ledger_entries SET batch_id = ?, export_status = 'PENDING_IMPORT' WHERE id IN ({placeholders})",
                    (batch_id, *entry_ids),
                )
                with open(manifest_path, "w", encoding="utf-8") as mf:
                    json.dump({
                        "batch_id": batch_id,
                        "target_month": target_month,
                        "excel_path": os.path.basename(excel_path),
                        "excel_sha256": excel_sha,
                        "sheets": sheet_manifest,
                    }, mf, ensure_ascii=False, indent=2)

        # 无论是否 0 条待导分录，始终写出该月脱敏待审 JSON 与真实统计预览报告
        month_review_rows = self.conn.execute(
            """
            SELECT id, tx_date, account_name, direction, amount_cents, raw_category, disposition_note
            FROM business_events
            WHERE SUBSTR(tx_date, 1, 7) = ? AND reconcile_disposition = 'NEEDS_REVIEW'
            ORDER BY tx_date, id
            """,
            (target_month,),
        ).fetchall()
        month_fallback_rows = [r for r in rows if r["classification_source"] == "FALLBACK"]
        pending_items = [
            {
                "kind": "NEEDS_REVIEW",
                "event_id": r["id"],
                "date": r["tx_date"],
                "account": r["account_name"],
                "direction": r["direction"],
                "amount_yuan": round(r["amount_cents"] / 100.0, 2),
                "category_hint": r["raw_category"] or "",
                "reason": r["disposition_note"] or "",
            }
            for r in month_review_rows
        ] + [
            {
                "kind": "FALLBACK_CLASSIFY",
                "event_id": r["primary_event_id"],
                "date": r["entry_date"],
                "account": r["account_from"],
                "entry_type": r["entry_type"],
                "amount_yuan": round(r["amount_cents"] / 100.0, 2),
                "current": f"{r['category_l1']}/{r['category_l2']}",
            }
            for r in month_fallback_rows
        ]
        with open(pending_path, "w", encoding="utf-8") as f:
            json.dump({"target_month": target_month, "count": len(pending_items), "items": pending_items}, f, ensure_ascii=False, indent=2)

        ext_cnt = self.conn.execute(
            "SELECT COUNT(*) FROM business_events WHERE SUBSTR(tx_date,1,7)=? AND reconcile_disposition='EXTERNAL_ALREADY_BOOKED'",
            (target_month,),
        ).fetchone()[0]
        def_cnt = self.conn.execute(
            "SELECT COUNT(*) FROM business_events WHERE SUBSTR(tx_date,1,7)=? AND reconcile_disposition='DEFERRED_UNBILLED'",
            (target_month,),
        ).fetchone()[0]
        verified_cnt = self.conn.execute(
            "SELECT COUNT(*) FROM ledger_entries WHERE SUBSTR(entry_date,1,7)=? AND export_status='VERIFIED'",
            (target_month,),
        ).fetchone()[0]
        cross_ref_rows = self.conn.execute(
            """
            SELECT o.tx_date AS orig_date, r.tx_date AS ref_date, o.account_name, mm.allocated_cents
            FROM match_groups mg
            JOIN match_members mo ON mo.group_id = mg.id AND mo.member_role = 'ORIGINAL_EXPENSE'
            JOIN business_events o ON o.id = mo.event_id
            JOIN match_members mm ON mm.group_id = mg.id AND mm.member_role IN ('REFUND_ITEM', 'REFUND_BANK')
            JOIN business_events r ON r.id = mm.event_id
            WHERE mg.group_type = 'REFUND_CHAIN'
              AND SUBSTR(o.tx_date,1,7) != SUBSTR(r.tx_date,1,7)
              AND (SUBSTR(o.tx_date,1,7) = ? OR SUBSTR(r.tx_date,1,7) = ?)
            ORDER BY o.tx_date, r.tx_date
            """,
            (target_month, target_month),
        ).fetchall()

        lines = [
            f"# 随手记月度导入预览核对报告（{target_month}）",
            "",
            "- **目标账本**：`标准理财`（本次仅本地预览，尚未上传线上）",
        ]
        if batch_id is not None and excel_path is not None:
            lines.extend([
                f"- **批次号**：`{batch_id}`（状态：`PENDING_IMPORT` / 待导入）",
                f"- **导入文件**：`{os.path.basename(excel_path)}`（SHA256 前 12 位：`{excel_sha[:12]}`）",
                f"- **行号清单**：`{os.path.basename(manifest_path)}`",
            ])
        else:
            lines.append("- **批次号**：无（本月无新增待导出就绪分录）")
        lines.extend([
            f"- **拟导入汇总**：支出 `{exp_cnt}` 笔（`{exp_cents/100:,.2f}` 元） | 收入 `{inc_cnt}` 笔（`{inc_cents/100:,.2f}` 元） | 转账 `{tr_cnt}` 笔（`{tr_cents/100:,.2f}` 元）",
            f"- **状态统计**：已核对历史冻结 `{verified_cnt}` 笔 | 线上已记防重 `{ext_cnt}` 笔 | 超出账期顺延 `{def_cnt}` 笔 | 待审核阻断 `{len(month_review_rows)}` 笔 | 默认兜底待细化 `{fallback_cnt}` 笔",
            "",
        ])

        if by_acct:
            lines.extend([
                "## 按账户净变动明细（元）",
                "",
                "| 账户 | 支出笔数 | 支出金额 | 收入笔数 | 收入金额 | 转出金额 | 转入金额 |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ])
            for acct in sorted(by_acct):
                st = by_acct[acct]
                lines.append(
                    f"| {acct} | {st['exp_cnt']} | {st['exp_c']/100:,.2f} | {st['inc_cnt']} | "
                    f"{st['inc_c']/100:,.2f} | {st['tr_out_c']/100:,.2f} | {st['tr_in_c']/100:,.2f} |"
                )
            lines.append("")

        notes: List[str] = []
        if target_month == "2026-05":
            notes.append(f"2026-05 线上已登记边界流水共排除 `{ext_cnt}` 笔（来自 `external_booked_records`），避免与 5.1 手工平账或已记记录重复。")
            notes.append("已将建行信用卡 2026-05 账期内未包含在 5.1 平账中的 4 月末跨期消费自动纳入本批补录。")
        if target_month in ("2026-07", "2026-08"):
            notes.append("本月包含 `2026共同旅行小荷包` 专项分录（余额宝出资暂挂 `应收款项`、宁波银行 4 笔返还零收入、8 月按净额结算 `休闲娱乐 → 旅游度假`）。")
        if target_month == "2026-12":
            notes.append(f"2026-12 线上手记边界流水已通过 `external_booked_records` 核对排除（本月命中 `{ext_cnt}` 笔）。")
        if cross_ref_rows:
            notes.append(f"本月涉及 `{len(cross_ref_rows)}` 笔跨月退款净额冲抵，核对单月账单余额时请留意跨月资金变动日期：")
            for cr in cross_ref_rows:
                notes.append(f"  - 原消费 `{cr['orig_date']}` / 退款 `{cr['ref_date']}` / {cr['account_name']} / `{cr['allocated_cents']/100:.2f}` 元")
        if ext_cnt and target_month not in ("2026-05", "2026-12"):
            notes.append(f"本月命中 `external_booked_records` 线上已记排除 `{ext_cnt}` 笔。")
        if not notes:
            notes.append("本月无特殊历史边界提示。")

        lines.extend(["## 本批重要说明", ""])
        for n in notes:
            lines.append(n if n.startswith("  -") else f"- {n}")
        lines.append("")

        with open(report_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))

        return {
            "batch_id": batch_id,
            "target_month": target_month,
            "entry_count": len(rows),
            "expense_count": exp_cnt,
            "expense_cents": exp_cents,
            "income_count": inc_cnt,
            "income_cents": inc_cents,
            "transfer_count": tr_cnt,
            "transfer_cents": tr_cents,
            "needs_review_count": len(month_review_rows),
            "fallback_count": fallback_cnt,
            "external_excluded_count": ext_cnt,
            "deferred_count": def_cnt,
            "excel_path": excel_path,
            "latest_excel_path": latest_excel_path,
            "manifest_path": manifest_path,
            "report_path": report_path,
            "pending_path": pending_path,
        }

    def mark_batch_pending_verify(self, batch_id: int) -> None:
        with self.conn:
            row = self.conn.execute(
                "SELECT status, excel_path, excel_sha256 FROM import_batches WHERE id = ?",
                (batch_id,),
            ).fetchone()
            if not row:
                raise ValueError(f"批次不存在: {batch_id}")
            if row["status"] != "PENDING_IMPORT":
                raise RuntimeError(f"仅 PENDING_IMPORT 批次可转为 PENDING_VERIFY，当前状态: {row['status']}")
            excel_path = row["excel_path"]
            if not excel_path or not os.path.isfile(excel_path):
                raise RuntimeError(f"批次导出文件不存在: {excel_path}")
            actual_sha = sha256_file(excel_path)
            if actual_sha != row["excel_sha256"]:
                raise RuntimeError(
                    f"批次导出文件 SHA-256 与登记值不一致，禁止提交 (batch_id={batch_id})"
                )
            self.conn.execute("UPDATE import_batches SET status = 'PENDING_VERIFY' WHERE id = ?", (batch_id,))
            self.conn.execute("UPDATE ledger_entries SET export_status = 'PENDING_VERIFY' WHERE batch_id = ?", (batch_id,))

    def verify_batch(self, batch_id: int, missing_entry_ids: Optional[List[int]] = None) -> dict:
        missing = {int(x) for x in (missing_entry_ids or [])}
        now = _now_iso()
        with self.conn:
            row = self.conn.execute("SELECT status FROM import_batches WHERE id = ?", (batch_id,)).fetchone()
            if not row:
                raise ValueError(f"批次不存在: {batch_id}")
            if row["status"] != "PENDING_VERIFY":
                raise RuntimeError(
                    f"仅 PENDING_VERIFY 批次允许核实完成，当前状态: {row['status']}（请先调用 mark-submitting）"
                )
            entries = self.conn.execute("SELECT id FROM ledger_entries WHERE batch_id = ?", (batch_id,)).fetchall()
            valid_ids = {e["id"] for e in entries}
            invalid_ids = missing - valid_ids
            if invalid_ids:
                raise ValueError(f"missing_entry_ids 含不属于批次 {batch_id} 的分录 ID: {sorted(invalid_ids)}")

            verified_cnt = 0
            released_cnt = 0
            for e in entries:
                eid = e["id"]
                if eid in missing:
                    self.conn.execute(
                        "UPDATE ledger_entries SET export_status = 'PENDING', batch_id = NULL WHERE id = ?",
                        (eid,),
                    )
                    released_cnt += 1
                else:
                    self.conn.execute(
                        "UPDATE ledger_entries SET export_status = 'VERIFIED' WHERE id = ?",
                        (eid,),
                    )
                    verified_cnt += 1
            self.conn.execute(
                "UPDATE import_batches SET status = 'VERIFIED', confirmed_at = ? WHERE id = ?",
                (now, batch_id),
            )
        return {"batch_id": batch_id, "verified": verified_cnt, "released_missing": released_cnt}

    def get_account_summary(self) -> List[dict]:
        rows = self.conn.execute(
            """
            SELECT
                sf.account_name,
                COUNT(DISTINCT CASE WHEN sf.parse_status='PARSED' THEN sf.id END) AS parsed_files,
                COUNT(DISTINCT CASE WHEN sf.parse_status='LOCKED_NEED_PASSWORD' THEN sf.id END) AS locked_files,
                COUNT(DISTINCT CASE WHEN sf.parse_status IN ('FAILED','CORRUPTED') THEN sf.id END) AS failed_files,
                COALESCE(SUM(CASE WHEN sf.parse_status='PARSED' THEN sf.row_count ELSE 0 END), 0) AS raw_rows,
                MIN(CASE WHEN sf.balance_check_ok IS NOT NULL THEN sf.balance_check_ok END) AS min_bal_ok
            FROM source_files sf
            GROUP BY sf.account_name
            ORDER BY sf.account_name
            """
        ).fetchall()

        summary = []
        for r in rows:
            acct = r["account_name"]
            evt_cnt = self.conn.execute(
                "SELECT COUNT(*) FROM business_events WHERE account_name = ?", (acct,)
            ).fetchone()[0]
            p_row = self.conn.execute(
                """
                SELECT MIN(period_start) AS p_min, MAX(period_end) AS p_max, COUNT(DISTINCT billing_period) AS bp_cnt
                FROM statement_periods
                WHERE account_name = ?
                """,
                (acct,),
            ).fetchone()
            bal_ok = None if r["min_bal_ok"] is None else bool(r["min_bal_ok"])
            summary.append({
                "account_name": acct,
                "parsed_files": r["parsed_files"],
                "locked_files": r["locked_files"],
                "failed_files": r["failed_files"],
                "raw_rows": r["raw_rows"],
                "business_events": evt_cnt,
                "period_start": p_row["p_min"] or "-",
                "period_end": p_row["p_max"] or "-",
                "billing_periods": p_row["bp_cnt"] or 0,
                "balance_check_ok": bal_ok,
            })
        return summary
