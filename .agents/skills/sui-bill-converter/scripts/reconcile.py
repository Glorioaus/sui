"""
全局对账与疑难审核引擎（V2.1）
严格顺序：
  A. 无效/内部扫款归一
  B. 本次共同旅行小荷包专项结算（仅 2026-07..08 活动）
  C. 人工已确认分摊/决策（review_decisions，强校验守恒，不升级通用规则）
  D. 银行卡实扣与钱包订单关联（账期覆盖水位线 + 严格同额，不猜优惠差额）
  E. 全向内部转账配对（还款/充值/提现/理财/证券/现金/储蓄卡互转，严禁红包抵消还款）
  F. 退款链冲抵（支付宝父单号外键 + 微信 + 银行卡直接退款，累计不超实付，单次计入）
  G. 历史边界收口、统一分类生成 ledger_entries 与脱敏待审清单导出
"""
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from classifier import Classifier
from ledger import LedgerStore


DEBIT_ACCOUNTS = {"农业银行", "宁波银行", "建行储蓄卡", "招商储蓄卡", "工商储蓄卡"}
CREDIT_ACCOUNTS = {"中信信用卡", "浦发信用卡", "招商信用卡", "建行信用卡"}
BANK_ACCOUNTS = DEBIT_ACCOUNTS | CREDIT_ACCOUNTS

DEBIT_TRANSFER_OUT_SUMMARIES = {"转支", "转账", "跨行转出", "云闪付", "云闪付转", "汇出", "无卡支付"}
DEBIT_TRANSFER_IN_SUMMARIES = {"汇入汇款", "网银转账", "他行汇入", "银联入账", "银联转入", "冲补账处理"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _d_diff(d1: str, d2: str) -> int:
    return (date.fromisoformat(d1) - date.fromisoformat(d2)).days


def _norm_merchant(text: str) -> str:
    s = (text or "").strip()
    for p in (
        "支付宝-支付宝-消费-", "支付宝－", "支付宝-", "财付通－", "财付通-",
        "微信支付－", "微信支付-", "云闪付-", "Huawei Pay-",
    ):
        if s.startswith(p):
            s = s[len(p):]
            break
    s = re.sub(r"(退款|退货|撤销|跨行消费|消费)", "", s)
    s = re.sub(r"[\s\-－_]+", "", s).lower()
    return s


def extract_bank_account_from_pm(payment_method: str) -> Optional[str]:
    pm = (payment_method or "").strip()
    if not pm or pm == "/" or "小荷包" in pm:
        return None
    if "信用卡" in pm:
        if "浦发" in pm:
            return "浦发信用卡"
        if "中信" in pm:
            return "中信信用卡"
        if "建行" in pm or "建设银行" in pm:
            return "建行信用卡"
        if "招行" in pm or "招商银行" in pm:
            return "招商信用卡"
    if "储蓄卡" in pm:
        if "农业银行" in pm or "农行" in pm:
            return "农业银行"
        if "宁波银行" in pm:
            return "宁波银行"
        if "建设银行" in pm or "建行" in pm:
            return "建行储蓄卡"
        if "工商银行" in pm or "工行" in pm:
            return "工商储蓄卡"
        if "招商银行" in pm or "招行" in pm:
            return "招商储蓄卡"
    return None


@dataclass
class AccountCoverage:
    account_name: str
    intervals: List[Tuple[str, str]] = field(default_factory=list)
    gaps: List[Tuple[str, str]] = field(default_factory=list)
    min_start: Optional[str] = None
    max_end: Optional[str] = None

    def classify_date(self, tx_date: str) -> str:
        """返回 'COVERED' | 'AFTER_CUTOFF' | 'IN_GAP' | 'NO_STATEMENT'。"""
        if not self.intervals or not self.max_end:
            return "NO_STATEMENT"
        if tx_date > self.max_end:
            return "AFTER_CUTOFF"
        for s, e in self.intervals:
            if s <= tx_date <= e:
                return "COVERED"
        return "IN_GAP"


def compute_account_coverage(conn: sqlite3.Connection) -> Dict[str, AccountCoverage]:
    """基于 statement_periods 计算已核实覆盖区间与中间缺口（严禁用末笔交易日替代截止日）。"""
    rows = conn.execute(
        """
        SELECT account_name, period_start, period_end
        FROM statement_periods
        WHERE period_start IS NOT NULL AND period_end IS NOT NULL
        ORDER BY account_name, period_start, period_end
        """
    ).fetchall()

    grouped: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
    for r in rows:
        grouped[r["account_name"]].append((r["period_start"], r["period_end"]))

    result: Dict[str, AccountCoverage] = {}
    for acct, spans in grouped.items():
        spans.sort()
        merged: List[Tuple[str, str]] = []
        for s, e in spans:
            if not merged:
                merged.append((s, e))
                continue
            ps, pe = merged[-1]
            if date.fromisoformat(s) <= date.fromisoformat(pe) + timedelta(days=1):
                merged[-1] = (ps, max(pe, e))
            else:
                merged.append((s, e))
        gaps: List[Tuple[str, str]] = []
        for i in range(1, len(merged)):
            prev_end = date.fromisoformat(merged[i - 1][1])
            next_start = date.fromisoformat(merged[i][0])
            if next_start > prev_end + timedelta(days=1):
                gaps.append(((prev_end + timedelta(days=1)).isoformat(), (next_start - timedelta(days=1)).isoformat()))
        result[acct] = AccountCoverage(
            account_name=acct,
            intervals=merged,
            gaps=gaps,
            min_start=merged[0][0],
            max_end=merged[-1][1],
        )
    return result


class Reconciler:
    MULTI_MONTH_GROUP_TYPES = ("COLLECTIVE_TRAVEL", "SPLIT_SETTLEMENT")

    def __init__(self, store: LedgerStore, cutoff_date: str = "2026-05-01"):
        self.store = store
        self.conn = store.conn
        self.cutoff_date = cutoff_date
        self.classifier = Classifier(self.conn)
        self.frozen_entry_keys: set[str] = set()
        self.frozen_eids: set[int] = set()

    def _is_pre_cutoff_backfill(self, e: dict) -> bool:
        """
        5.1 平账锚点仅核定至建行信用卡 4 月已出账单（04-23 截止），
        2026-05 账期内发生于 2026-04-23..04-30 的 7 笔未出账消费须补录进 2026-05 批次。
        """
        return (
            self.cutoff_date == "2026-05-01"
            and e["account_name"] == "建行信用卡"
            and e.get("billing_period") == "2026-05"
            and e["tx_date"] < self.cutoff_date
            and e["direction"] == "OUT"
        )

    def _reset_unfrozen_in_tx(self) -> None:
        """
        在调用方事务内幂等重置所有未冻结（未提交/未核对）的对账结果。
        仅 export_status IN ('PENDING_VERIFY', 'VERIFIED') 视为冻结态；
        PENDING_IMPORT 未提交预览批次释放为 SUPERSEDED，确保 decide -> reconcile -> preview 生效。
        """
        self.conn.execute(
            "UPDATE import_batches SET status = 'SUPERSEDED' WHERE status = 'PENDING_IMPORT'"
        )
        self.conn.execute(
            "DELETE FROM ledger_entries WHERE export_status IN ('PENDING', 'PENDING_IMPORT')"
        )

        frozen_rows = self.conn.execute(
            """
            SELECT entry_dedup_key, primary_event_id, match_group_id
            FROM ledger_entries
            WHERE export_status IN ('PENDING_VERIFY', 'VERIFIED')
            """
        ).fetchall()
        self.frozen_entry_keys = {r["entry_dedup_key"] for r in frozen_rows}
        frozen_primary_eids: set[int] = {r["primary_event_id"] for r in frozen_rows if r["primary_event_id"] is not None}
        frozen_gids: set[int] = {r["match_group_id"] for r in frozen_rows if r["match_group_id"] is not None}

        # 一并保留主事件已冻结的非跨月关联组（CHANNEL_ENRICH / REFUND_CHAIN / INTERNAL_TRANSFER）
        # 避免已核对的银行卡消费在重跑时丢失历史富化与退款冲抵组
        if frozen_primary_eids:
            ph_p = ",".join("?" for _ in frozen_primary_eids)
            for r in self.conn.execute(
                f"""
                SELECT DISTINCT mg.id
                FROM match_groups mg
                JOIN match_members mm ON mm.group_id = mg.id
                WHERE mm.event_id IN ({ph_p})
                  AND mg.group_type NOT IN ('COLLECTIVE_TRAVEL', 'SPLIT_SETTLEMENT')
                """,
                tuple(frozen_primary_eids),
            ).fetchall():
                frozen_gids.add(r[0])

        if frozen_gids:
            placeholders = ",".join("?" for _ in frozen_gids)
            self.conn.execute(
                f"DELETE FROM match_groups WHERE id NOT IN ({placeholders})",
                tuple(frozen_gids),
            )
        else:
            self.conn.execute("DELETE FROM match_groups")

        # 冻结事件集合：所有冻结分录的 primary_event_id + 非跨月多笔型冻结组的全部 match_members
        frozen_eids: set[int] = set(frozen_primary_eids)
        if frozen_gids:
            placeholders = ",".join("?" for _ in frozen_gids)
            single_gids = [
                r[0] for r in self.conn.execute(
                    f"SELECT id FROM match_groups WHERE id IN ({placeholders}) AND group_type NOT IN ('COLLECTIVE_TRAVEL', 'SPLIT_SETTLEMENT')",
                    tuple(frozen_gids),
                ).fetchall()
            ]
            if single_gids:
                ph_s = ",".join("?" for _ in single_gids)
                for r in self.conn.execute(
                    f"SELECT DISTINCT event_id FROM match_members WHERE group_id IN ({ph_s})",
                    tuple(single_gids),
                ).fetchall():
                    frozen_eids.add(r[0])

        self.frozen_eids = frozen_eids
        if frozen_eids:
            placeholders = ",".join("?" for _ in frozen_eids)
            self.conn.execute(
                f"UPDATE business_events SET reconcile_disposition='UNPROCESSED', disposition_note=NULL WHERE id NOT IN ({placeholders})",
                tuple(frozen_eids),
            )
        else:
            self.conn.execute(
                "UPDATE business_events SET reconcile_disposition='UNPROCESSED', disposition_note=NULL"
            )

    def _find_existing_frozen_group_id(self, dedup_keys: List[str]) -> Optional[int]:
        if not dedup_keys:
            return None
        placeholders = ",".join("?" for _ in dedup_keys)
        row = self.conn.execute(
            f"SELECT match_group_id FROM ledger_entries WHERE entry_dedup_key IN ({placeholders}) AND match_group_id IS NOT NULL LIMIT 1",
            tuple(dedup_keys),
        ).fetchone()
        return row[0] if row else None

    def _ensure_group(
        self,
        group_type: str,
        rationale: str,
        members: List[Tuple[int, str, int]],
        status: str = "AUTO_CONFIRMED",
        existing_gid: Optional[int] = None,
    ) -> int:
        if existing_gid is not None:
            for eid, role, cents in members:
                self.conn.execute(
                    "INSERT OR REPLACE INTO match_members (group_id, event_id, member_role, allocated_cents) VALUES (?, ?, ?, ?)",
                    (existing_gid, eid, role, cents),
                )
            return existing_gid
        return self._create_group(group_type, rationale, members, status=status)

    def _create_group(self, group_type: str, rationale: str, members: List[Tuple[int, str, int]], status: str = "AUTO_CONFIRMED") -> int:
        cur = self.conn.execute(
            "INSERT INTO match_groups (group_type, confirmation_status, rationale, created_at) VALUES (?, ?, ?, ?)",
            (group_type, status, rationale, _now_iso()),
        )
        gid = cur.lastrowid
        for eid, role, cents in members:
            self.conn.execute(
                "INSERT OR REPLACE INTO match_members (group_id, event_id, member_role, allocated_cents) VALUES (?, ?, ?, ?)",
                (gid, eid, role, cents),
            )
        return gid

    def _insert_entry(
        self,
        dedup_key: str,
        entry_type: str,
        entry_date: str,
        account_from: str,
        amount_cents: int,
        classification_source: str,
        *,
        primary_event_id: Optional[int] = None,
        match_group_id: Optional[int] = None,
        category_l1: Optional[str] = None,
        category_l2: Optional[str] = None,
        account_to: Optional[str] = None,
        merchant: Optional[str] = None,
        member: Optional[str] = None,
        project: Optional[str] = None,
        note: Optional[str] = None,
    ) -> None:
        if dedup_key in self.frozen_entry_keys:
            return
        if amount_cents <= 0:
            raise ValueError(f"分录金额必须大于 0: {dedup_key} -> {amount_cents}")
        if not self.classifier.is_valid_account(account_from):
            raise ValueError(f"非法来源账户: {account_from}")
        if entry_type == "转账":
            if not account_to or not self.classifier.is_valid_account(account_to):
                raise ValueError(f"非法目标账户: {account_to}")
            if account_from == account_to:
                raise ValueError(f"禁止同账户转账: {account_from}")
            category_l1, category_l2 = None, None
        else:
            account_to = None
            if not self.classifier.is_valid_category(entry_type, category_l1, category_l2):
                raise ValueError(f"非法分类组合: {entry_type} {category_l1}/{category_l2}")

        self.conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_dedup_key, primary_event_id, match_group_id,
                entry_type, entry_date, category_l1, category_l2,
                account_from, account_to, amount_cents, merchant,
                member, project, note, classification_source, export_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
            """,
            (
                dedup_key, primary_event_id, match_group_id,
                entry_type, entry_date, category_l1, category_l2,
                account_from, account_to, amount_cents, merchant or "",
                member or "", project or "", note or "", classification_source,
            ),
        )

    def run(self) -> dict:
        """执行全量全局对账并写入 SQLite（单事务原子重置与重建），返回聚合统计报告（不含个人敏感明细）。"""
        self.classifier.load_learned_rules(self.conn)
        coverage = compute_account_coverage(self.conn)

        stats = {
            "travel_summary": {},
            "alipay_refunds": Counter(),
            "spdb_combo": Counter(),
            "transfers": Counter(),
            "wechat_refunds": Counter(),
            "merged_checkout": Counter(),
        }

        with self.conn:
            self._reset_unfrozen_in_tx()

            events: List[dict] = [
                dict(r) for r in self.conn.execute(
                    "SELECT * FROM business_events ORDER BY tx_date ASC, COALESCE(tx_time, '') ASC, id ASC"
                ).fetchall()
            ]
            by_id: Dict[int, dict] = {e["id"]: e for e in events}
            disp: Dict[int, Tuple[str, str]] = {}
            used_ids: set[int] = set(self.frozen_eids)
            refunded_cents: Dict[int, int] = defaultdict(int)
            refund_notes: Dict[int, List[str]] = defaultdict(list)

            def mark(eid: int, status: str, note: str = "") -> None:
                if eid in self.frozen_eids:
                    return
                disp[eid] = (status, note)

            # 加载人工确认决策
            decisions = [dict(r) for r in self.conn.execute("SELECT * FROM review_decisions ORDER BY id ASC").fetchall()]
            classify_overrides: Dict[int, Tuple[str, str, str, bool]] = {}

            # ---------------- Phase B 预识别：2026-07..08 共同旅行小荷包专项 ----------------
            # 严格限定该次旅行时间窗与渠道标记，不泛化到未来其他小荷包
            # 跨月分组允许基于完整成员幂等续跑，已冻结分录通过 frozen_entry_keys 自动跳过
            travel_xhb = [
                e for e in events
                if e["institution"] == "alipay"
                and "2026-07-01" <= e["tx_date"] <= "2026-08-31"
                and (
                    "小荷包" in (e["payment_method"] or "")
                    or "小荷包" in (e["counterparty"] or "")
                    or "小荷包" in (e["product_desc"] or "")
                )
            ]
            travel_deposits = [e for e in travel_xhb if e["direction"] == "OUT" and e["raw_status"] == "交易成功"]
            travel_returns = [e for e in travel_xhb if e["direction"] == "IN" and e["raw_status"] == "提现成功"]
            travel_internal = [e for e in travel_xhb if e["direction"] == "NEUTRAL"]

            if travel_deposits and travel_returns:
                matched_boc_ids: List[int] = []
                return_pairs: List[Tuple[dict, dict]] = []
                boc_in_pool = [
                    e for e in events
                    if e["account_name"] == "宁波银行" and e["direction"] == "IN"
                ]
                for ret in travel_returns:
                    cands = [
                        b for b in boc_in_pool
                        if b["id"] not in matched_boc_ids
                        and b["tx_date"] == ret["tx_date"]
                        and b["amount_cents"] == ret["amount_cents"]
                    ]
                    ali_cands = [b for b in cands if "支付宝" in ((b["product_desc"] or "") + (b["counterparty"] or ""))]
                    chosen = ali_cands[0] if ali_cands else (cands[0] if cands else None)
                    if chosen:
                        matched_boc_ids.append(chosen["id"])
                        return_pairs.append((ret, chosen))

                if len(return_pairs) == len(travel_returns):
                    dep_sum = sum(e["amount_cents"] for e in travel_deposits)
                    ret_sum = sum(e["amount_cents"] for e in travel_returns)
                    net_cents = dep_sum - ret_sum
                    all_travel_keys = (
                        [f"travel:dep:{e['event_key']}" for e in travel_deposits]
                        + [f"travel:ret:{r['event_key']}" for r, _ in return_pairs]
                        + ["travel:settle:2026-08"]
                    )
                    existing_gid = self._find_existing_frozen_group_id(all_travel_keys)
                    members = (
                        [(e["id"], "TRAVEL_DEPOSIT", e["amount_cents"]) for e in travel_deposits]
                        + [(r["id"], "TRAVEL_RETURN_WALLET", r["amount_cents"]) for r, _ in return_pairs]
                        + [(b["id"], "TRAVEL_RETURN_BANK", b["amount_cents"]) for _, b in return_pairs]
                        + [(e["id"], "TRAVEL_SUBLEDGER", e["amount_cents"]) for e in travel_internal]
                    )
                    gid = self._ensure_group(
                        "COLLECTIVE_TRAVEL",
                        "2026年7-8月共同旅行小荷包专项结算（仅本次活动）",
                        members,
                        status="USER_CONFIRMED",
                        existing_gid=existing_gid,
                    )
                    for e in travel_deposits:
                        self._insert_entry(
                            dedup_key=f"travel:dep:{e['event_key']}",
                            entry_type="转账",
                            entry_date=e["tx_date"],
                            account_from="余额宝",
                            account_to="应收款项",
                            amount_cents=e["amount_cents"],
                            classification_source="USER_CONFIRMED",
                            primary_event_id=e["id"],
                            match_group_id=gid,
                            project="2026共同旅行小荷包",
                            note="共同旅行出资暂挂",
                        )
                        mark(e["id"], "POSTED", "共同旅行出资暂挂（余额宝→应收款项）")
                        used_ids.add(e["id"])

                    for ret, boc_evt in return_pairs:
                        self._insert_entry(
                            dedup_key=f"travel:ret:{ret['event_key']}",
                            entry_type="转账",
                            entry_date=ret["tx_date"],
                            account_from="应收款项",
                            account_to="宁波银行",
                            amount_cents=ret["amount_cents"],
                            classification_source="USER_CONFIRMED",
                            primary_event_id=boc_evt["id"],
                            match_group_id=gid,
                            project="2026共同旅行小荷包",
                            note="共同旅行余款返还（不计收入）",
                        )
                        mark(ret["id"], "MERGED_TRANSFER", "已与宁波银行同日同额入账合并为返还转账")
                        mark(boc_evt["id"], "POSTED", "共同旅行余款返还（应收款项→宁波银行）")
                        used_ids.add(ret["id"])
                        used_ids.add(boc_evt["id"])

                    for e in travel_internal:
                        mark(e["id"], "ARCHIVED_SUBLEDGER", "共同旅行小荷包内部消费/退款/关闭，留库备查不重复记账")
                        used_ids.add(e["id"])

                    if net_cents > 0:
                        settle_date = max(r["tx_date"] for r, _ in return_pairs)
                        self._insert_entry(
                            dedup_key="travel:settle:2026-08",
                            entry_type="支出",
                            entry_date=settle_date,
                            account_from="应收款项",
                            amount_cents=net_cents,
                            category_l1="休闲娱乐",
                            category_l2="旅游度假",
                            classification_source="USER_CONFIRMED",
                            match_group_id=gid,
                            project="2026共同旅行小荷包",
                            note="2026共同旅行个人净承担额结算",
                        )
                    stats["travel_summary"] = {
                        "alipay_rows": len(travel_xhb),
                        "boc_matched": len(return_pairs),
                        "deposits": len(travel_deposits),
                        "returns": len(return_pairs),
                        "internal_archived": len(travel_internal),
                        "net_cents": net_cents,
                        "receivable_balance_cents": dep_sum - ret_sum - net_cents,
                    }

            # ---------------- Phase A — 内部无效 / 同账户扫款归一 ----------------
            for e in events:
                eid = e["id"]
                if eid in used_ids:
                    continue
                status = e["raw_status"] or ""
                cat = e["raw_category"] or ""
                pm = e["payment_method"] or ""
                if status == "交易关闭" or (e["amount_cents"] == 0 and status != "退款成功"):
                    mark(eid, "IGNORED_CLOSED", "交易关闭或零金额记录")
                    used_ids.add(eid)
                    continue
                if e["account_name"] == "招商储蓄卡" and ("朝朝宝转入" in cat or "朝朝宝转出" in cat):
                    mark(eid, "IGNORED_INTERNAL_SWEEP", "招行朝朝宝内部活期扫款")
                    used_ids.add(eid)
                    continue
                if e["institution"] == "wechat" and cat in ("转入零钱通-来自零钱", "零钱通转出-到零钱"):
                    mark(eid, "IGNORED_INTERNAL_SWEEP", "微信零钱与零钱通内部互转")
                    used_ids.add(eid)
                    continue
                if (
                    e["institution"] == "alipay"
                    and e["direction"] == "NEUTRAL"
                    and cat == "投资理财"
                    and extract_bank_account_from_pm(pm) is None
                ):
                    mark(eid, "IGNORED_INTERNAL_SWEEP", "支付宝内部理财划转")
                    used_ids.add(eid)
                    continue
                if (
                    e["institution"] == "alipay"
                    and e["direction"] == "NEUTRAL"
                    and cat == "账户存取"
                    and extract_bank_account_from_pm(pm) is None
                ):
                    mark(eid, "IGNORED_INTERNAL_SWEEP", "支付宝余额/余额宝内部存取")
                    used_ids.add(eid)
                    continue

            # ---------------- Phase A.5 — 线上已记账边界流水防重 ----------------
            ext_booked = [
                dict(r) for r in self.conn.execute("SELECT * FROM external_booked_records").fetchall()
            ]
            for eb in ext_booked:
                hit = next(
                    (
                        e for e in events
                        if e["id"] not in used_ids
                        and e["account_name"] == eb["account_name"]
                        and e["tx_date"] == eb["tx_date"]
                        and e["direction"] == eb["direction"]
                        and e["amount_cents"] == eb["amount_cents"]
                    ),
                    None,
                )
                if hit:
                    mark(hit["id"], "EXTERNAL_ALREADY_BOOKED", eb.get("note") or "随手记线上已存在")
                    used_ids.add(hit["id"])
                    # 若同一笔线上已记消费在钱包侧还有对应银行卡订单，一并归档防误报
                    for w in events:
                        if (
                            w["id"] not in used_ids
                            and w["institution"] in ("alipay", "wechat")
                            and w["direction"] == eb["direction"]
                            and w["amount_cents"] == eb["amount_cents"]
                            and extract_bank_account_from_pm(w.get("payment_method") or "") == eb["account_name"]
                            and abs(_d_diff(w["tx_date"], eb["tx_date"])) <= 1
                        ):
                            mark(w["id"], "EXTERNAL_ALREADY_BOOKED", "对应线上已记银行卡消费（已防重）")
                            used_ids.add(w["id"])
                            break

            # ---------------- Phase C — 人工已确认决策（SPLIT_SETTLEMENT / LINK_WALLET_TO_BANK 等） ----------------
            wallet_to_bank_id: Dict[int, int] = {}
            enriched_bank_ids: set[int] = set()
            # 预热已冻结保留的 CHANNEL_ENRICH 映射（确保次月新退款仍能定位已冻结银行原单）
            for r in self.conn.execute(
                """
                SELECT mw.event_id AS wid, mb.event_id AS bid
                FROM match_groups mg
                JOIN match_members mw ON mw.group_id = mg.id AND mw.member_role = 'WALLET_ORDER'
                JOIN match_members mb ON mb.group_id = mg.id AND mb.member_role = 'PRIMARY_DEDUCTION'
                WHERE mg.group_type = 'CHANNEL_ENRICH'
                """
            ).fetchall():
                wallet_to_bank_id[r["wid"]] = r["bid"]
                enriched_bank_ids.add(r["bid"])
            for dec in decisions:
                dtype = dec["decision_type"]
                payload = json.loads(dec["payload_json"])
                if dtype == "IGNORE_EVENT":
                    eid = int(payload["event_id"])
                    if eid in by_id and eid not in used_ids:
                        mark(eid, "IGNORED_BY_USER", dec.get("note") or "人工确认忽略")
                        used_ids.add(eid)
                elif dtype == "CLASSIFY_EVENT":
                    eid = int(payload["event_id"])
                    l1, l2 = payload["category_l1"], payload["category_l2"]
                    force_post = bool(payload.get("force_post", False))
                    classify_overrides[eid] = (l1, l2, dec.get("note") or "人工确认分类", force_post)
                elif dtype == "LINK_WALLET_TO_BANK":
                    wid = int(payload["wallet_event_id"])
                    bid = int(payload["bank_event_id"])
                    if wid not in by_id or bid not in by_id:
                        raise ValueError(f"LINK_WALLET_TO_BANK 事件不存在: {dec['decision_key']}")
                    if wid in used_ids:
                        continue
                    w_evt, b_evt = by_id[wid], by_id[bid]
                    if b_evt["account_name"] not in BANK_ACCOUNTS:
                        raise ValueError(f"LINK_WALLET_TO_BANK 目标不是银行账户: {b_evt['account_name']}")
                    wallet_to_bank_id[wid] = bid
                    enriched_bank_ids.add(bid)
                    b_evt["_enriched_desc"] = " ".join(
                        p for p in (b_evt.get("_enriched_desc", ""), w_evt.get("counterparty") or "", w_evt.get("product_desc") or "") if p
                    ).strip()
                    if "亲属卡" in (w_evt.get("raw_category") or "") or "亲友代付" in (w_evt.get("raw_category") or ""):
                        user_name = (w_evt.get("counterparty") or "").strip()
                        if user_name and user_name != "/":
                            b_evt["_family_user"] = user_name
                    if bid not in self.frozen_eids:
                        self._create_group(
                            "CHANNEL_ENRICH",
                            dec.get("note") or f"人工关联钱包订单至 {b_evt['account_name']} 实扣",
                            [(bid, "PRIMARY_DEDUCTION", b_evt["amount_cents"]), (wid, "WALLET_ORDER", w_evt["amount_cents"])],
                            status="USER_CONFIRMED",
                        )
                    mark(wid, "ENRICHED_BANK_TX", dec.get("note") or f"人工关联并富化 {b_evt['account_name']} 实扣")
                    used_ids.add(wid)
                elif dtype == "SPLIT_SETTLEMENT":
                    exp_id = int(payload["expense_event_id"])
                    if exp_id not in by_id:
                        continue
                    exp = by_id[exp_id]
                    if exp["direction"] != "OUT":
                        raise ValueError(f"SPLIT_SETTLEMENT 原消费方向必须为 OUT: {dec['decision_key']}")
                    self_cents = int(payload.get("self_cents", 0))
                    rec_cents = int(payload.get("receivable_cents", 0))
                    l1 = payload.get("category_l1", "休闲娱乐")
                    l2 = payload.get("category_l2", "腐败聚会")
                    paybacks = payload.get("paybacks", [])
                    if self_cents < 0 or rec_cents < 0 or self_cents + rec_cents != exp["amount_cents"]:
                        raise ValueError(f"SPLIT_SETTLEMENT 金额不守恒: {dec['decision_key']}")
                    alloc_sum = sum(int(pb["allocated_cents"]) for pb in paybacks)
                    if alloc_sum > rec_cents:
                        raise ValueError(f"SPLIT_SETTLEMENT 回款超应收额: {dec['decision_key']}")

                    all_split_keys = [
                        f"split:{dec['decision_key']}:self",
                        f"split:{dec['decision_key']}:rec",
                    ]
                    members = [(exp_id, "ORIGINAL_EXPENSE", exp["amount_cents"])]
                    valid_pbs = []
                    for pb in paybacks:
                        pb_id = int(pb["event_id"])
                        pb_alloc = int(pb["allocated_cents"])
                        if pb_id not in by_id:
                            raise ValueError(f"SPLIT_SETTLEMENT 回款事件不存在: {pb_id}")
                        pb_evt = by_id[pb_id]
                        if pb_evt["direction"] != "IN":
                            raise ValueError(f"SPLIT_SETTLEMENT 回款方向必须为 IN: {pb_id}")
                        if pb_alloc != pb_evt["amount_cents"]:
                            raise ValueError(f"SPLIT_SETTLEMENT 当前仅支持整笔回款分摊（防漏记余额）: {pb_id}")
                        pb_key = f"split:{dec['decision_key']}:pb:{pb_evt['event_key']}"
                        all_split_keys.append(pb_key)
                        valid_pbs.append((pb_evt, pb_alloc, pb_key))
                        members.append((pb_id, "PAYBACK_IN", pb_alloc))

                    existing_gid = self._find_existing_frozen_group_id(all_split_keys)
                    if existing_gid is None and exp_id in used_ids:
                        continue
                    gid = self._ensure_group(
                        "SPLIT_SETTLEMENT",
                        dec.get("note") or "人工确认AA/代付/报销分摊",
                        members,
                        status="USER_CONFIRMED",
                        existing_gid=existing_gid,
                    )
                    if self_cents > 0:
                        self._insert_entry(
                            dedup_key=f"split:{dec['decision_key']}:self",
                            entry_type="支出",
                            entry_date=exp["tx_date"],
                            account_from=exp["account_name"],
                            amount_cents=self_cents,
                            category_l1=l1,
                            category_l2=l2,
                            classification_source="USER_CONFIRMED",
                            primary_event_id=exp_id,
                            match_group_id=gid,
                            merchant=exp.get("counterparty") or "",
                            note=dec.get("note") or "本人承担份额",
                        )
                    if rec_cents > 0:
                        self._insert_entry(
                            dedup_key=f"split:{dec['decision_key']}:rec",
                            entry_type="转账",
                            entry_date=exp["tx_date"],
                            account_from=exp["account_name"],
                            account_to="应收款项",
                            amount_cents=rec_cents,
                            classification_source="USER_CONFIRMED",
                            primary_event_id=exp_id,
                            match_group_id=gid,
                            merchant=exp.get("counterparty") or "",
                            note=dec.get("note") or "代垫转入应收款项",
                        )
                    for pb_evt, pb_alloc, pb_key in valid_pbs:
                        self._insert_entry(
                            dedup_key=pb_key,
                            entry_type="转账",
                            entry_date=pb_evt["tx_date"],
                            account_from="应收款项",
                            account_to=pb_evt["account_name"],
                            amount_cents=pb_alloc,
                            classification_source="USER_CONFIRMED",
                            primary_event_id=pb_evt["id"],
                            match_group_id=gid,
                            merchant=pb_evt.get("counterparty") or "",
                            note="应收款项收回（不计收入）",
                        )
                        mark(pb_evt["id"], "POSTED", "确认收回代垫款（应收款项→收款账户）")
                        used_ids.add(pb_evt["id"])
                    mark(exp_id, "POSTED", "已按确认分摊拆分为本人支出与应收款项")
                    used_ids.add(exp_id)

            # ---------------- Phase D — 银行卡实扣与钱包订单关联 ----------------
            alipay_by_oid: Dict[str, dict] = {
                e["order_id"]: e for e in events if e["institution"] == "alipay" and e["order_id"]
            }
            bank_outs_by_acct: Dict[str, List[dict]] = defaultdict(list)
            for e in events:
                if e["account_name"] in BANK_ACCOUNTS and e["direction"] == "OUT" and e["id"] not in used_ids:
                    bank_outs_by_acct[e["account_name"]].append(e)

            wallet_bank_outs = [
                e for e in events
                if e["id"] not in used_ids
                and (
                    e["tx_date"] >= self.cutoff_date
                    or (
                        self.cutoff_date == "2026-05-01"
                        and e["tx_date"] >= "2026-04-23"
                        and extract_bank_account_from_pm(e["payment_method"] or "") == "建行信用卡"
                    )
                )
                and e["institution"] in ("alipay", "wechat")
                and e["direction"] == "OUT"
                and (e["raw_status"] or "") != "退款成功"
                and "转入零钱通" not in (e["raw_category"] or "")
                and "投资理财" not in (e["raw_category"] or "")
                and extract_bank_account_from_pm(e["payment_method"] or "") is not None
            ]

            def _enrich_wallet_to_bank(w_evt: dict, b_evt: dict, note: str, rationale: str) -> None:
                enriched_bank_ids.add(b_evt["id"])
                wallet_to_bank_id[w_evt["id"]] = b_evt["id"]
                b_evt["_enriched_desc"] = " ".join(
                    p for p in (b_evt.get("_enriched_desc", ""), w_evt.get("counterparty") or "", w_evt.get("product_desc") or "") if p
                ).strip()
                if "亲属卡" in (w_evt.get("raw_category") or "") or "亲友代付" in (w_evt.get("raw_category") or ""):
                    user_name = (w_evt.get("counterparty") or "").strip()
                    if user_name and user_name != "/":
                        b_evt["_family_user"] = user_name
                self._create_group(
                    "CHANNEL_ENRICH",
                    rationale,
                    [(b_evt["id"], "PRIMARY_DEDUCTION", b_evt["amount_cents"]), (w_evt["id"], "WALLET_ORDER", w_evt["amount_cents"])],
                )
                mark(w_evt["id"], "ENRICHED_BANK_TX", note)
                used_ids.add(w_evt["id"])

            # D0. 同卡同日期同秒多子单合并付款（严格合计相等且唯一银行扣款）
            d0_groups: Dict[Tuple[str, str, str, str, str], List[dict]] = defaultdict(list)
            for w in wallet_bank_outs:
                pm = w["payment_method"] or ""
                if "&" in pm:
                    continue
                tx_time = (w.get("tx_time") or "").strip()
                if len(tx_time) < 8:
                    continue
                bank_acct = extract_bank_account_from_pm(pm)
                cov = coverage.get(bank_acct)
                if not cov or cov.classify_date(w["tx_date"]) != "COVERED":
                    continue
                d0_groups[(w["institution"], bank_acct, w.get("card_last4") or "", w["tx_date"], tx_time[:8])].append(w)

            for (_, bank_acct, l4, tx_date, _), grp in d0_groups.items():
                if len(grp) < 2:
                    continue
                total_cents = sum(x["amount_cents"] for x in grp)
                sum_cands = [
                    b for b in bank_outs_by_acct.get(bank_acct, [])
                    if b["id"] not in enriched_bank_ids
                    and b["amount_cents"] == total_cents
                    and -1 <= _d_diff(b["tx_date"], tx_date) <= 2
                    and (not l4 or not b.get("card_last4") or l4 == b["card_last4"])
                ]
                if len(sum_cands) != 1:
                    continue
                # 防误合：若银行端存在>=子单数的独立同额扣款，交回 D1/D2 单笔匹配
                distinct_indiv = {
                    b["id"]
                    for x in grp
                    for b in bank_outs_by_acct.get(bank_acct, [])
                    if b["id"] not in enriched_bank_ids
                    and b["amount_cents"] == x["amount_cents"]
                    and -1 <= _d_diff(b["tx_date"], tx_date) <= 2
                }
                if len(distinct_indiv) >= len(grp):
                    continue
                chosen = sum_cands[0]
                for x in grp:
                    _enrich_wallet_to_bank(
                        x, chosen,
                        f"已按同秒合并付款精确关联 {bank_acct} 实扣",
                        f"同秒多子单合并付款富化 {bank_acct} 实扣",
                    )
                stats["merged_checkout"]["groups"] += 1
                stats["merged_checkout"]["orders"] += len(grp)

            # D1. 单笔严格同额匹配（保留浦发组合支付统计口径）
            pending_ambiguous: List[Tuple[dict, str]] = []
            for w in wallet_bank_outs:
                if w["id"] in used_ids:
                    continue
                pm = w["payment_method"] or ""
                bank_acct = extract_bank_account_from_pm(pm)
                is_spdb_combo = (
                    w["institution"] == "alipay"
                    and bank_acct == "浦发信用卡"
                    and "&" in pm
                    and w["tx_date"] >= self.cutoff_date
                )
                if is_spdb_combo:
                    stats["spdb_combo"]["total"] += 1

                cov = coverage.get(bank_acct)
                cov_state = cov.classify_date(w["tx_date"]) if cov else "NO_STATEMENT"

                if cov_state == "AFTER_CUTOFF":
                    mark(w["id"], "DEFERRED_UNBILLED", f"超出 {bank_acct} 账单截止日 {cov.max_end}，顺延下期")
                    used_ids.add(w["id"])
                    if is_spdb_combo:
                        stats["spdb_combo"]["after_cutoff"] += 1
                    continue
                if cov_state in ("IN_GAP", "NO_STATEMENT"):
                    if w["tx_date"] < self.cutoff_date:
                        continue
                    mark(w["id"], "NEEDS_REVIEW", f"{bank_acct} 在 {w['tx_date']} 存在账单覆盖缺口")
                    used_ids.add(w["id"])
                    if is_spdb_combo:
                        stats["spdb_combo"]["in_gap"] += 1
                    continue

                # 严格同金额匹配（绝不凭差额推断优惠）
                all_same_amt = [
                    b for b in bank_outs_by_acct.get(bank_acct, [])
                    if b["amount_cents"] == w["amount_cents"]
                    and -1 <= _d_diff(b["tx_date"], w["tx_date"]) <= 2
                    and (not w.get("card_last4") or not b.get("card_last4") or w["card_last4"] == b["card_last4"])
                ]
                free_cands = [b for b in all_same_amt if b["id"] not in enriched_bank_ids]

                if is_spdb_combo:
                    if len(all_same_amt) == 0:
                        stats["spdb_combo"]["no_same_amount"] += 1
                    elif len(all_same_amt) == 1:
                        stats["spdb_combo"]["unique_same_amount"] += 1
                    else:
                        stats["spdb_combo"]["ambiguous_same_amount"] += 1

                if not all_same_amt:
                    if w["tx_date"] < self.cutoff_date:
                        continue
                    note = "已出账范围内无同额扣款候选（不凭差额推断优惠）"
                    mark(w["id"], "NEEDS_REVIEW", note)
                    used_ids.add(w["id"])
                    continue

                chosen: Optional[dict] = None
                if len(free_cands) == 1:
                    chosen = free_cands[0]
                elif len(free_cands) > 1:
                    same_day = [b for b in free_cands if b["tx_date"] == w["tx_date"]]
                    pool = same_day if same_day else free_cands
                    if len(pool) == 1:
                        chosen = pool[0]
                    else:
                        wn = _norm_merchant(w.get("counterparty") or w.get("product_desc") or "")
                        m_hits = [
                            b for b in pool
                            if wn and wn in _norm_merchant((b.get("counterparty") or "") + (b.get("product_desc") or ""))
                        ]
                        if len(m_hits) == 1:
                            chosen = m_hits[0]

                if chosen is None:
                    pending_ambiguous.append((w, bank_acct))
                    continue

                _enrich_wallet_to_bank(
                    w, chosen,
                    f"已关联并富化 {bank_acct} 实扣",
                    f"钱包订单富化 {bank_acct} 实扣",
                )

            # D2. 同日同卡同额 K==K 双射配对（仅限非组合支付）
            d2_groups: Dict[Tuple[str, str, str, int], List[dict]] = defaultdict(list)
            for w, bank_acct in pending_ambiguous:
                if "&" in (w.get("payment_method") or ""):
                    mark(w["id"], "NEEDS_REVIEW", "已出账范围内同额扣款候选不唯一，待核对")
                    used_ids.add(w["id"])
                    continue
                d2_groups[(bank_acct, w.get("card_last4") or "", w["tx_date"], w["amount_cents"])].append(w)

            for (bank_acct, l4, tx_date, amt), ws in d2_groups.items():
                same_day_banks = [
                    b for b in bank_outs_by_acct.get(bank_acct, [])
                    if b["id"] not in enriched_bank_ids
                    and b["tx_date"] == tx_date
                    and b["amount_cents"] == amt
                    and (not l4 or not b.get("card_last4") or l4 == b["card_last4"])
                ]
                if len(ws) >= 2 and len(same_day_banks) == len(ws):
                    ws_sorted = sorted(ws, key=lambda x: (x.get("tx_time") or "", x["id"]))
                    bs_sorted = sorted(same_day_banks, key=lambda x: x["id"])
                    for w_evt, b_evt in zip(ws_sorted, bs_sorted):
                        _enrich_wallet_to_bank(
                            w_evt, b_evt,
                            f"已按同日同额 {len(ws)} 对 {len(ws)} 精确配对 {bank_acct} 实扣",
                            f"同日同额 K==K 双射富化 {bank_acct} 实扣",
                        )
                    stats["merged_checkout"]["bijection_groups"] += 1
                    stats["merged_checkout"]["bijection_orders"] += len(ws)
                else:
                    for w_evt in ws:
                        if w_evt["tx_date"] < self.cutoff_date:
                            continue
                        mark(w_evt["id"], "NEEDS_REVIEW", "已出账范围内同额扣款候选不唯一，待核对")
                        used_ids.add(w_evt["id"])

            # ---------------- Phase E — 全向内部转账配对 ----------------
            # E1. 信用卡还款（储蓄卡/余额宝 -> 4 张信用卡，严禁红包误抵消）
            cc_reps = [
                e for e in events
                if e["account_name"] in CREDIT_ACCOUNTS
                and e["direction"] == "IN"
                and e["id"] not in used_ids
                and "还款" in (e["product_desc"] or "")
                and "还款日" not in (e["product_desc"] or "")
            ]
            for rep in cc_reps:
                cc_acct = rep["account_name"]
                target_kw = cc_acct.replace("信用卡", "")
                cands = []
                for e in events:
                    if e["id"] in used_ids:
                        continue
                    if e["amount_cents"] != rep["amount_cents"]:
                        continue
                    if abs(_d_diff(e["tx_date"], rep["tx_date"])) > 3:
                        continue
                    text = ((e["raw_category"] or "") + " " + (e["counterparty"] or "") + " " + (e["product_desc"] or "")).lower()
                    if "红包" in text:
                        continue
                    if e["account_name"] in DEBIT_ACCOUNTS and e["direction"] == "OUT":
                        if any(k in text for k in ("按揭", "房贷", "贷款", "个贷交易")):
                            continue
                        # 已富化为普通商户消费的记录不能当作还款来源
                        if e["id"] in enriched_bank_ids and not any(k in text for k in ("还款", target_kw)):
                            continue
                        score = 0
                        if target_kw in text:
                            score += 3
                        if "还款" in text or "跨行" in text:
                            score += 2
                        if (e["raw_category"] or "") in DEBIT_TRANSFER_OUT_SUMMARIES or "还款" in (e["raw_category"] or ""):
                            score += 1
                        cands.append((score, -abs(_d_diff(e["tx_date"], rep["tx_date"])), e))
                    elif e["institution"] == "alipay" and e["direction"] in ("OUT", "NEUTRAL") and "还款" in text and "信用卡" in text:
                        cands.append((3, -abs(_d_diff(e["tx_date"], rep["tx_date"])), e))

                # 必须具备转账/还款语义（score >= 1），且最高分与日期距离不得并列
                if not cands:
                    continue
                cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
                best_score, best_dist, src = cands[0]
                if best_score < 1:
                    continue
                if len(cands) > 1 and (cands[1][0], cands[1][1]) == (best_score, best_dist):
                    continue

                gid = self._create_group(
                    "INTERNAL_TRANSFER",
                    f"信用卡还款 {src['account_name']} -> {cc_acct}",
                    [(src["id"], "TRANSFER_OUT", src["amount_cents"]), (rep["id"], "TRANSFER_IN", rep["amount_cents"])],
                )
                if src["tx_date"] >= self.cutoff_date or rep["tx_date"] >= self.cutoff_date:
                    self._insert_entry(
                        dedup_key=f"tr:ccrep:{rep['event_key']}",
                        entry_type="转账",
                        entry_date=src["tx_date"],
                        account_from=src["account_name"],
                        account_to=cc_acct,
                        amount_cents=rep["amount_cents"],
                        classification_source="RULE",
                        primary_event_id=src["id"],
                        match_group_id=gid,
                        note=f"信用卡还款 ({cc_acct})",
                    )
                    stats["transfers"]["cc_repayment"] += 1
                mark(src["id"], "MERGED_TRANSFER", f"信用卡还款转出至 {cc_acct}")
                mark(rep["id"], "MERGED_TRANSFER", f"已与 {src['account_name']} 还款转出配对")
                used_ids.add(src["id"])
                used_ids.add(rep["id"])

            # E2. 储蓄卡充值微信零钱通（1对1合并，杜绝宁波->微信 4笔变8笔）
            wx_topups = [
                e for e in events
                if e["institution"] == "wechat"
                and e["id"] not in used_ids
                and ("转入零钱通" in (e["raw_category"] or "") or "转入零钱" in (e["raw_category"] or ""))
            ]
            for wt in wx_topups:
                bank_acct = extract_bank_account_from_pm(wt["payment_method"] or "")
                if not bank_acct or bank_acct not in DEBIT_ACCOUNTS:
                    continue
                cands = [
                    d for d in events
                    if d["id"] not in used_ids
                    and d["account_name"] == bank_acct
                    and d["direction"] == "OUT"
                    and d["amount_cents"] == wt["amount_cents"]
                    and abs(_d_diff(d["tx_date"], wt["tx_date"])) <= 1
                    and d["id"] not in enriched_bank_ids
                ]
                cands.sort(key=lambda d: abs(_d_diff(d["tx_date"], wt["tx_date"])))
                if cands:
                    src = cands[0]
                    gid = self._create_group(
                        "INTERNAL_TRANSFER",
                        f"零钱通充值 {bank_acct} -> 微信",
                        [(src["id"], "TRANSFER_OUT", src["amount_cents"]), (wt["id"], "TRANSFER_IN", wt["amount_cents"])],
                    )
                    if wt["tx_date"] >= self.cutoff_date:
                        self._insert_entry(
                            dedup_key=f"tr:wxtop:{wt['event_key']}",
                            entry_type="转账",
                            entry_date=src["tx_date"],
                            account_from=bank_acct,
                            account_to="微信",
                            amount_cents=wt["amount_cents"],
                            classification_source="RULE",
                            primary_event_id=src["id"],
                            match_group_id=gid,
                            note="储蓄卡转入微信零钱通",
                        )
                        stats["transfers"]["wallet_topup"] += 1
                    mark(src["id"], "MERGED_TRANSFER", "已与微信零钱通充值配对")
                    mark(wt["id"], "MERGED_TRANSFER", f"已与 {bank_acct} 扣款配对（只记一笔转账）")
                    used_ids.add(src["id"])
                    used_ids.add(wt["id"])
                elif wt["tx_date"] >= self.cutoff_date:
                    cov = coverage.get(bank_acct)
                    if cov and cov.classify_date(wt["tx_date"]) == "AFTER_CUTOFF":
                        mark(wt["id"], "DEFERRED_UNBILLED", f"超出 {bank_acct} 截止日")
                    else:
                        mark(wt["id"], "NEEDS_REVIEW", f"未在 {bank_acct} 找到同额零钱通转出")
                    used_ids.add(wt["id"])

            # E3. 钱包提现回储蓄卡（微信零钱通转出 / 余额宝提现）
            wx_wds = [
                e for e in events
                if e["institution"] == "wechat"
                and e["id"] not in used_ids
                and "零钱通转出-到" in (e["raw_category"] or "")
                and "零钱" not in (e["raw_category"] or "").split("转出-到", 1)[-1]
            ]
            for wd in wx_wds:
                target_raw = (wd["raw_category"] or "").split("转出-到", 1)[-1]
                target_acct = None
                for k, v in (
                    ("农业银行", "农业银行"), ("宁波银行", "宁波银行"), ("建设银行", "建行储蓄卡"),
                    ("建行", "建行储蓄卡"), ("工商银行", "工商储蓄卡"), ("工行", "工商储蓄卡"),
                    ("招商银行", "招商储蓄卡"), ("招行", "招商储蓄卡"),
                ):
                    if k in target_raw:
                        target_acct = v
                        break
                if not target_acct:
                    continue
                cands = [
                    d for d in events
                    if d["id"] not in used_ids
                    and d["account_name"] == target_acct
                    and d["direction"] == "IN"
                    and d["amount_cents"] == wd["amount_cents"]
                    and abs(_d_diff(d["tx_date"], wd["tx_date"])) <= 2
                ]
                cands.sort(key=lambda d: abs(_d_diff(d["tx_date"], wd["tx_date"])))
                if cands:
                    dst = cands[0]
                    gid = self._create_group(
                        "INTERNAL_TRANSFER",
                        f"钱包提现 微信 -> {target_acct}",
                        [(wd["id"], "TRANSFER_OUT", wd["amount_cents"]), (dst["id"], "TRANSFER_IN", dst["amount_cents"])],
                    )
                    if wd["tx_date"] >= self.cutoff_date:
                        self._insert_entry(
                            dedup_key=f"tr:wxwd:{wd['event_key']}",
                            entry_type="转账",
                            entry_date=wd["tx_date"],
                            account_from="微信",
                            account_to=target_acct,
                            amount_cents=dst["amount_cents"],
                            classification_source="RULE",
                            primary_event_id=dst["id"],
                            match_group_id=gid,
                            note="微信零钱通提现回储蓄卡（不计收入）",
                        )
                        stats["transfers"]["wallet_withdraw"] += 1
                    mark(wd["id"], "MERGED_TRANSFER", f"已与 {target_acct} 提现入账配对")
                    mark(dst["id"], "MERGED_TRANSFER", "微信提现入账（不计收入）")
                    used_ids.add(wd["id"])
                    used_ids.add(dst["id"])
                elif wd["tx_date"] >= self.cutoff_date:
                    mark(wd["id"], "NEEDS_REVIEW", f"未在 {target_acct} 找到同额提现入账")
                    used_ids.add(wd["id"])

            # 储蓄卡单独标注的余额宝/零钱通提现（未被上方配对）
            for e in events:
                if e["id"] in used_ids or e["account_name"] not in DEBIT_ACCOUNTS or e["direction"] != "IN":
                    continue
                cat = e["raw_category"] or ""
                if "余额宝提现" in cat or "零钱通提现" in cat:
                    src_wallet = "余额宝" if "余额宝" in cat else "微信"
                    if e["tx_date"] >= self.cutoff_date:
                        self._insert_entry(
                            dedup_key=f"tr:dwd:{e['event_key']}",
                            entry_type="转账",
                            entry_date=e["tx_date"],
                            account_from=src_wallet,
                            account_to=e["account_name"],
                            amount_cents=e["amount_cents"],
                            classification_source="RULE",
                            primary_event_id=e["id"],
                            note=f"{src_wallet}提现回{e['account_name']}（不计收入）",
                        )
                        stats["transfers"]["wallet_withdraw"] += 1
                    mark(e["id"], "MERGED_TRANSFER", f"{src_wallet}提现入账")
                    used_ids.add(e["id"])

            # E4. 证券、理财/基金（含支付宝银行卡直购理财）、现金 ATM 存取
            ali_bank_invests = [
                e for e in events
                if e["id"] not in used_ids
                and e["institution"] == "alipay"
                and e["raw_category"] == "投资理财"
                and e["raw_status"] == "交易成功"
                and extract_bank_account_from_pm(e["payment_method"] or "") in DEBIT_ACCOUNTS
            ]
            for inv_e in ali_bank_invests:
                bank_acct = extract_bank_account_from_pm(inv_e["payment_method"] or "")
                target = "余额宝" if "余额宝" in ((inv_e["product_desc"] or "") + (inv_e["counterparty"] or "")) else "基金"
                cands = [
                    d for d in events
                    if d["id"] not in used_ids
                    and d["account_name"] == bank_acct
                    and d["direction"] == "OUT"
                    and d["amount_cents"] == inv_e["amount_cents"]
                    and abs(_d_diff(d["tx_date"], inv_e["tx_date"])) <= 1
                ]
                if cands:
                    src = cands[0]
                    gid = self._create_group(
                        "INTERNAL_TRANSFER",
                        f"银行卡直购理财 {bank_acct} -> {target}",
                        [(src["id"], "TRANSFER_OUT", src["amount_cents"]), (inv_e["id"], "WALLET_ORDER", inv_e["amount_cents"])],
                    )
                    if src["tx_date"] >= self.cutoff_date:
                        self._insert_entry(
                            dedup_key=f"tr:inv:{inv_e['event_key']}",
                            entry_type="转账",
                            entry_date=src["tx_date"],
                            account_from=bank_acct,
                            account_to=target,
                            amount_cents=src["amount_cents"],
                            classification_source="RULE",
                            primary_event_id=src["id"],
                            match_group_id=gid,
                            note="银行卡购买理财/基金（非消费支出）",
                        )
                        stats["transfers"]["investment"] += 1
                    mark(src["id"], "MERGED_TRANSFER", f"购买理财转入 {target}")
                    mark(inv_e["id"], "ENRICHED_BANK_TX", f"已关联 {bank_acct} 理财扣款")
                    used_ids.add(src["id"])
                    used_ids.add(inv_e["id"])

            for e in events:
                if e["id"] in used_ids or e["account_name"] not in DEBIT_ACCOUNTS:
                    continue
                cat = (e["raw_category"] or "").strip()
                desc = (e["product_desc"] or "").strip()
                entry_pair = None
                if cat in ("银转证", "银证转账") and e["direction"] == "OUT":
                    entry_pair = (e["account_name"], "股票账户", "银行转证券")
                elif cat == "银证" and e["direction"] == "IN":
                    entry_pair = ("股票账户", e["account_name"], "证券转银行")
                elif cat == "理财" and e["direction"] == "OUT":
                    entry_pair = (e["account_name"], "基金", "银行卡购买理财")
                elif cat == "赎回" and e["direction"] == "IN":
                    entry_pair = ("基金", e["account_name"], "理财/基金赎回")
                elif ("ATM取款" in cat or "atm取款" in desc.lower()) and e["direction"] == "OUT":
                    entry_pair = (e["account_name"], "现金", "ATM取现")
                elif (cat in ("卡存", "ATM存款") or "atm存款" in desc.lower()) and e["direction"] == "IN":
                    entry_pair = ("现金", e["account_name"], "现金存入银行卡")

                if entry_pair:
                    af, at, note = entry_pair
                    if e["tx_date"] >= self.cutoff_date:
                        self._insert_entry(
                            dedup_key=f"tr:acct:{e['event_key']}",
                            entry_type="转账",
                            entry_date=e["tx_date"],
                            account_from=af,
                            account_to=at,
                            amount_cents=e["amount_cents"],
                            classification_source="RULE",
                            primary_event_id=e["id"],
                            note=note,
                        )
                        stats["transfers"]["securities_or_cash"] += 1
                    mark(e["id"], "MERGED_TRANSFER", note)
                    used_ids.add(e["id"])

            # E5. 储蓄卡间互转（1对1，同日优先，严格摘要语义）
            debit_out_x = [
                e for e in events
                if e["id"] not in used_ids
                and e["id"] not in enriched_bank_ids
                and e["account_name"] in DEBIT_ACCOUNTS
                and e["direction"] == "OUT"
                and (e["raw_category"] or "").strip() in DEBIT_TRANSFER_OUT_SUMMARIES
                and not any(k in (e["product_desc"] or "") for k in ("按揭", "房贷", "贷款", "个贷", "礼金", "红包"))
            ]
            debit_in_x = [
                e for e in events
                if e["id"] not in used_ids
                and e["account_name"] in DEBIT_ACCOUNTS
                and e["direction"] == "IN"
                and (e["raw_category"] or "").strip() in DEBIT_TRANSFER_IN_SUMMARIES
                and not any(k in (e["product_desc"] or "") for k in ("工资", "薪", "礼金", "报销", "利息", "理赔", "退"))
            ]
            for o in debit_out_x:
                if o["id"] in used_ids:
                    continue
                cands = [
                    i for i in debit_in_x
                    if i["id"] not in used_ids
                    and i["account_name"] != o["account_name"]
                    and i["amount_cents"] == o["amount_cents"]
                    and abs(_d_diff(i["tx_date"], o["tx_date"])) <= 1
                ]
                cands.sort(key=lambda i: abs(_d_diff(i["tx_date"], o["tx_date"])))
                if len(cands) == 1 or (len(cands) > 1 and _d_diff(cands[0]["tx_date"], o["tx_date"]) == 0):
                    dst = cands[0]
                    gid = self._create_group(
                        "INTERNAL_TRANSFER",
                        f"储蓄卡互转 {o['account_name']} -> {dst['account_name']}",
                        [(o["id"], "TRANSFER_OUT", o["amount_cents"]), (dst["id"], "TRANSFER_IN", dst["amount_cents"])],
                    )
                    if o["tx_date"] >= self.cutoff_date:
                        self._insert_entry(
                            dedup_key=f"tr:d2d:{o['event_key']}",
                            entry_type="转账",
                            entry_date=o["tx_date"],
                            account_from=o["account_name"],
                            account_to=dst["account_name"],
                            amount_cents=o["amount_cents"],
                            classification_source="RULE",
                            primary_event_id=o["id"],
                            match_group_id=gid,
                            note="本人储蓄卡间转账",
                        )
                        stats["transfers"]["debit_to_debit"] += 1
                    mark(o["id"], "MERGED_TRANSFER", f"储蓄卡互转至 {dst['account_name']}")
                    mark(dst["id"], "MERGED_TRANSFER", f"储蓄卡互转来自 {o['account_name']}")
                    used_ids.add(o["id"])
                    used_ids.add(dst["id"])

            # ---------------- Phase F — 退款链冲抵 ----------------
            def _refund_date_match(bank_evt: dict, rf_date: str) -> bool:
                if -1 <= _d_diff(bank_evt["tx_date"], rf_date) <= 5:
                    return True
                pd = bank_evt.get("post_date")
                if pd and -2 <= _d_diff(pd, rf_date) <= 5:
                    return True
                return False

            # F1. 支付宝退款（含历史父单、遮蔽父单银行端确认与银行卡单次计入）
            alipay_refunds = [
                e for e in events
                if e["institution"] == "alipay"
                and e["raw_status"] == "退款成功"
                and e["id"] not in used_ids
                and e["tx_date"] >= self.cutoff_date
            ]
            for rf in alipay_refunds:
                poid = rf.get("parent_order_id") or ""
                if not poid or "*" in poid or poid not in alipay_by_oid:
                    # 父单号遮蔽时：若银行端覆盖区间内已真实存在同额 IN 退回，标 ENRICHED_BANK_TX 防双计
                    bank_acct_m = extract_bank_account_from_pm(rf.get("payment_method") or "")
                    if bank_acct_m:
                        cov_m = coverage.get(bank_acct_m)
                        if cov_m and cov_m.classify_date(rf["tx_date"]) == "COVERED":
                            b_hits = [
                                b for b in events
                                if b["account_name"] == bank_acct_m
                                and b["direction"] == "IN"
                                and b["amount_cents"] == rf["amount_cents"]
                                and _refund_date_match(b, rf["tx_date"])
                            ]
                            if b_hits:
                                mark(rf["id"], "ENRICHED_BANK_TX", "父单号遮蔽，已确认银行端同额退回入账，防重复计入")
                                used_ids.add(rf["id"])
                                stats["alipay_refunds"]["masked_bank_verified"] += 1
                                continue
                    mark(rf["id"], "NEEDS_REVIEW", "父单号有遮蔽或未找到原单，待核对")
                    used_ids.add(rf["id"])
                    stats["alipay_refunds"]["masked_or_missing"] += 1
                    continue

                parent = alipay_by_oid[poid]
                bank_acct = extract_bank_account_from_pm(rf.get("payment_method") or parent.get("payment_method") or "")
                if bank_acct:
                    cov = coverage.get(bank_acct)
                    if cov and cov.classify_date(rf["tx_date"]) == "AFTER_CUTOFF":
                        mark(rf["id"], "DEFERRED_UNBILLED", f"超出 {bank_acct} 截止日 {cov.max_end}，顺延下期")
                        used_ids.add(rf["id"])
                        stats["alipay_refunds"]["bank_deferred"] += 1
                        continue
                    # 匹配银行卡侧同额负向退回行（兼容中信等使用 post_date 记退款日）
                    b_refs = [
                        b for b in events
                        if b["id"] not in used_ids
                        and b["account_name"] == bank_acct
                        and b["direction"] == "IN"
                        and b["amount_cents"] == rf["amount_cents"]
                        and _refund_date_match(b, rf["tx_date"])
                    ]
                    if b_refs:
                        b_ref = b_refs[0]
                        b_exp_id = wallet_to_bank_id.get(parent["id"])
                        if b_exp_id and b_exp_id in by_id:
                            b_exp = by_id[b_exp_id]
                            if b_exp_id in self.frozen_eids:
                                mark(b_ref["id"], "NEEDS_REVIEW", f"原消费已导入锁定({b_exp['tx_date']})，收到后续退款，请确认记当月退款收入或在线调原单")
                                mark(rf["id"], "ENRICHED_BANK_TX", "已绑定银行端退回记录，防止双计")
                                used_ids.add(b_ref["id"])
                                used_ids.add(rf["id"])
                                stats["alipay_refunds"]["linked_frozen_parent"] += 1
                                continue
                            if b_exp["tx_date"] >= self.cutoff_date and refunded_cents[b_exp_id] + b_ref["amount_cents"] <= b_exp["amount_cents"]:
                                refunded_cents[b_exp_id] += b_ref["amount_cents"]
                                refund_notes[b_exp_id].append(f"含退款 {b_ref['tx_date']} {b_ref['amount_cents']/100:.2f}")
                                self._create_group(
                                    "REFUND_CHAIN",
                                    "银行卡退款与支付宝退款单次合并冲抵",
                                    [
                                        (b_exp_id, "ORIGINAL_EXPENSE", b_exp["amount_cents"]),
                                        (b_ref["id"], "REFUND_BANK", b_ref["amount_cents"]),
                                        (rf["id"], "REFUND_WALLET", rf["amount_cents"]),
                                    ],
                                )
                                mark(b_ref["id"], "OFFSET_BY_REFUND", "已冲减原银行卡消费（平台与银行只计一次）")
                                mark(rf["id"], "ENRICHED_BANK_TX", "已绑定银行退回，不重复计退款")
                                used_ids.add(b_ref["id"])
                                used_ids.add(rf["id"])
                                stats["alipay_refunds"]["linked_bank_offset"] += 1
                                continue
                        # 原单在历史或未精确关联银行原消费，只保留银行退回端待审核/入账，钱包端去重
                        mark(rf["id"], "ENRICHED_BANK_TX", "已绑定银行端退回记录，防止双计")
                        used_ids.add(rf["id"])
                        stats["alipay_refunds"]["linked_bank_only"] += 1
                    else:
                        # 若对应的银行退回行本身已被核对冻结入账（如历史原单独立退回），不再重复报未找到
                        frozen_b_refs = [
                            b for b in events
                            if b["id"] in self.frozen_eids
                            and b["account_name"] == bank_acct
                            and b["direction"] == "IN"
                            and b["amount_cents"] == rf["amount_cents"]
                            and _refund_date_match(b, rf["tx_date"])
                        ]
                        if frozen_b_refs:
                            mark(rf["id"], "ENRICHED_BANK_TX", "对应银行端退回记录已核对入账，防止双计")
                            used_ids.add(rf["id"])
                            stats["alipay_refunds"]["linked_bank_only"] += 1
                        else:
                            mark(rf["id"], "NEEDS_REVIEW", f"父单已定位，但 {bank_acct} 出账区间未见对应退回行")
                            used_ids.add(rf["id"])
                            stats["alipay_refunds"]["linked_bank_missing"] += 1
                    continue

                # 钱包端退款
                if parent["id"] in self.frozen_eids:
                    mark(rf["id"], "NEEDS_REVIEW", f"原消费已导入锁定({parent['tx_date']})，收到后续退款，请确认记当月退款收入或在线调原单")
                    used_ids.add(rf["id"])
                    stats["alipay_refunds"]["linked_frozen_parent"] += 1
                    continue
                if parent["tx_date"] < self.cutoff_date:
                    mark(rf["id"], "NEEDS_REVIEW", f"跨期历史退款（原单 {parent['tx_date']} 早于起账日），请确认修正方式")
                    used_ids.add(rf["id"])
                    stats["alipay_refunds"]["linked_historical_parent"] += 1
                    continue
                if refunded_cents[parent["id"]] + rf["amount_cents"] > parent["amount_cents"]:
                    mark(rf["id"], "NEEDS_REVIEW", "累计退款超过原单可退实付金额")
                    used_ids.add(rf["id"])
                    stats["alipay_refunds"]["exceed_parent"] += 1
                    continue
                refunded_cents[parent["id"]] += rf["amount_cents"]
                refund_notes[parent["id"]].append(f"含退款 {rf['tx_date']} {rf['amount_cents']/100:.2f}")
                self._create_group(
                    "REFUND_CHAIN",
                    "支付宝钱包订单父单号冲抵",
                    [(parent["id"], "ORIGINAL_EXPENSE", parent["amount_cents"]), (rf["id"], "REFUND_ITEM", rf["amount_cents"])],
                )
                mark(rf["id"], "OFFSET_BY_REFUND", f"已按父单号冲抵原单 ({parent['tx_date']})")
                used_ids.add(rf["id"])
                stats["alipay_refunds"]["linked_wallet_offset"] += 1

            # F2. 微信退款
            wx_refunds = [
                e for e in events
                if e["institution"] == "wechat"
                and e["direction"] == "IN"
                and "退款" in (e["raw_category"] or "")
                and e["id"] not in used_ids
                and e["tx_date"] >= self.cutoff_date
            ]
            for rf in wx_refunds:
                bank_acct = extract_bank_account_from_pm(rf.get("payment_method") or "")
                if bank_acct:
                    cov = coverage.get(bank_acct)
                    if cov and cov.classify_date(rf["tx_date"]) == "AFTER_CUTOFF":
                        mark(rf["id"], "DEFERRED_UNBILLED", f"超出 {bank_acct} 截止日，顺延下期")
                        stats["wechat_refunds"]["bank_deferred"] += 1
                    else:
                        b_refs = [
                            b for b in events
                            if b["id"] not in used_ids
                            and b["account_name"] == bank_acct
                            and b["direction"] == "IN"
                            and b["amount_cents"] == rf["amount_cents"]
                            and _refund_date_match(b, rf["tx_date"])
                        ]
                        if b_refs:
                            mark(rf["id"], "ENRICHED_BANK_TX", f"已绑定 {bank_acct} 退回，不在微信重复计收入")
                            stats["wechat_refunds"]["bank_linked"] += 1
                        else:
                            frozen_b_refs = [
                                b for b in events
                                if b["id"] in self.frozen_eids
                                and b["account_name"] == bank_acct
                                and b["direction"] == "IN"
                                and b["amount_cents"] == rf["amount_cents"]
                                and _refund_date_match(b, rf["tx_date"])
                            ]
                            if frozen_b_refs:
                                mark(rf["id"], "ENRICHED_BANK_TX", f"对应 {bank_acct} 退回已核对入账，不在微信重复计收入")
                                stats["wechat_refunds"]["bank_linked"] += 1
                            else:
                                mark(rf["id"], "NEEDS_REVIEW", f"微信银行卡退款在 {bank_acct} 未找到退回行")
                                stats["wechat_refunds"]["bank_missing"] += 1
                    used_ids.add(rf["id"])
                    continue

                # 微信钱包退款
                cands = []
                if rf.get("merchant_order_id"):
                    cands = [
                        x for x in events
                        if x["institution"] == "wechat"
                        and x["direction"] == "OUT"
                        and x.get("merchant_order_id") == rf["merchant_order_id"]
                        and (x["amount_cents"] - refunded_cents[x["id"]]) >= rf["amount_cents"]
                    ]
                if not cands:
                    # 优先按「精确同额 + 已全额退款/对方已退还 + 90天内」消歧，避免被无关大额历史退款干扰
                    rf_cp = _norm_merchant(rf.get("counterparty") or "")
                    exact_cands = [
                        x for x in events
                        if x["institution"] == "wechat"
                        and x["direction"] == "OUT"
                        and not extract_bank_account_from_pm(x.get("payment_method") or "")
                        and (x.get("raw_status") or "") in ("已全额退款", "对方已退还")
                        and 0 <= _d_diff(rf["tx_date"], x["tx_date"]) <= 90
                        and (x["amount_cents"] - refunded_cents[x["id"]]) == rf["amount_cents"]
                    ]
                    if len(exact_cands) > 1 and rf_cp:
                        m_exact = [
                            x for x in exact_cands
                            if (_norm_merchant(x.get("counterparty") or "") in rf_cp)
                            or (rf_cp in _norm_merchant(x.get("counterparty") or ""))
                        ]
                        if m_exact:
                            exact_cands = m_exact
                    if len(exact_cands) > 1:
                        exact_cands.sort(key=lambda x: _d_diff(rf["tx_date"], x["tx_date"]))
                        if _d_diff(rf["tx_date"], exact_cands[0]["tx_date"]) < _d_diff(rf["tx_date"], exact_cands[1]["tx_date"]):
                            exact_cands = [exact_cands[0]]
                    if len(exact_cands) == 1:
                        cands = exact_cands
                if not cands:
                    rf_cp = _norm_merchant(rf.get("counterparty") or "")
                    cands = [
                        x for x in events
                        if x["institution"] == "wechat"
                        and x["direction"] == "OUT"
                        and not extract_bank_account_from_pm(x.get("payment_method") or "")
                        and ("退款" in (x.get("raw_status") or "") or "退还" in (x.get("raw_status") or ""))
                        and x["tx_date"] <= rf["tx_date"]
                        and (x["amount_cents"] - refunded_cents[x["id"]]) >= rf["amount_cents"]
                        and (not rf_cp or rf_cp == _norm_merchant(x.get("counterparty") or ""))
                    ]
                if len(cands) == 1 and cands[0]["id"] in self.frozen_eids:
                    mark(rf["id"], "NEEDS_REVIEW", f"原消费已导入锁定({cands[0]['tx_date']})，收到后续退款，请确认记当月退款收入或在线调原单")
                    used_ids.add(rf["id"])
                    stats["wechat_refunds"]["frozen_parent"] += 1
                elif len(cands) == 1 and cands[0]["tx_date"] >= self.cutoff_date:
                    orig = cands[0]
                    refunded_cents[orig["id"]] += rf["amount_cents"]
                    refund_notes[orig["id"]].append(f"含退款 {rf['tx_date']} {rf['amount_cents']/100:.2f}")
                    self._create_group(
                        "REFUND_CHAIN",
                        "微信钱包退款冲抵原单",
                        [(orig["id"], "ORIGINAL_EXPENSE", orig["amount_cents"]), (rf["id"], "REFUND_ITEM", rf["amount_cents"])],
                    )
                    mark(rf["id"], "OFFSET_BY_REFUND", f"已冲抵微信原单 ({orig['tx_date']})")
                    used_ids.add(rf["id"])
                    stats["wechat_refunds"]["wallet_offset"] += 1
                elif cands and cands[0]["tx_date"] < self.cutoff_date:
                    mark(rf["id"], "NEEDS_REVIEW", "微信跨期历史退款（原单早于起账日）")
                    used_ids.add(rf["id"])
                    stats["wechat_refunds"]["historical"] += 1
                else:
                    mark(rf["id"], "NEEDS_REVIEW", "微信钱包退款未唯一匹配原单")
                    used_ids.add(rf["id"])
                    stats["wechat_refunds"]["unmatched"] += 1

            # F3. 银行卡/信用卡剩余直接退款
            direct_refunds = [
                e for e in events
                if e["id"] not in used_ids
                and e["account_name"] in BANK_ACCOUNTS
                and e["direction"] == "IN"
                and e["tx_date"] >= self.cutoff_date
                and (
                    "退款" in ((e["raw_category"] or "") + (e["product_desc"] or ""))
                    or "退货" in ((e["raw_category"] or "") + (e["product_desc"] or ""))
                    or "撤销" in ((e["raw_category"] or "") + (e["product_desc"] or ""))
                )
            ]
            for rf in direct_refunds:
                rf_m = _norm_merchant(rf.get("counterparty") or rf.get("product_desc") or "")
                cands = [
                    x for x in events
                    if x["account_name"] == rf["account_name"]
                    and x["direction"] == "OUT"
                    and 0 <= _d_diff(rf["tx_date"], x["tx_date"]) <= 90
                    and (x["amount_cents"] - refunded_cents[x["id"]]) >= rf["amount_cents"]
                    and rf_m and rf_m == _norm_merchant(x.get("counterparty") or x.get("product_desc") or "")
                ]
                if len(cands) == 1 and cands[0]["id"] in self.frozen_eids:
                    mark(rf["id"], "NEEDS_REVIEW", f"原消费已导入锁定({cands[0]['tx_date']})，收到后续退款，请确认记当月退款收入或在线调原单")
                    used_ids.add(rf["id"])
                elif len(cands) == 1 and cands[0]["id"] not in used_ids and cands[0]["tx_date"] >= self.cutoff_date:
                    orig = cands[0]
                    refunded_cents[orig["id"]] += rf["amount_cents"]
                    refund_notes[orig["id"]].append(f"含退款 {rf['tx_date']} {rf['amount_cents']/100:.2f}")
                    self._create_group(
                        "REFUND_CHAIN",
                        "银行卡直接退款冲抵原单",
                        [(orig["id"], "ORIGINAL_EXPENSE", orig["amount_cents"]), (rf["id"], "REFUND_ITEM", rf["amount_cents"])],
                    )
                    mark(rf["id"], "OFFSET_BY_REFUND", f"已冲抵同卡原单 ({orig['tx_date']})")
                    used_ids.add(rf["id"])
                # 未匹配原单的银行卡直接退款：保留至 Phase G 按真实资金流入记入「其他收入 / 退款」

            # ---------------- Phase C.5 — 人工强制入账决策（CLASSIFY_EVENT with force_post=true） ----------------
            for eid, (l1, l2, dec_note, force_post) in classify_overrides.items():
                if not force_post or eid not in by_id or eid in self.frozen_eids:
                    continue
                if disp.get(eid, (None,))[0] != "NEEDS_REVIEW":
                    continue
                e = by_id[eid]
                is_income = e["direction"] == "IN"
                entry_type = "收入" if is_income else "支出"
                if e["direction"] == "NEUTRAL":
                    entry_type = "收入" if self.classifier.is_valid_category("收入", l1, l2) else "支出"
                self._insert_entry(
                    dedup_key=f"evt:{e['event_key']}",
                    entry_type=entry_type,
                    entry_date=e["tx_date"],
                    account_from=e["account_name"],
                    amount_cents=e["amount_cents"],
                    category_l1=l1,
                    category_l2=l2,
                    classification_source="USER_CONFIRMED",
                    primary_event_id=eid,
                    merchant=(e.get("counterparty") or "")[:64],
                    note=(dec_note or e.get("product_desc") or "")[:200],
                )
                mark(eid, "POSTED", f"{entry_type} {l1}/{l2} (USER_CONFIRMED)")
                used_ids.add(eid)

            # ---------------- Phase G — 历史边界收口 & 分类生成分录 ----------------
            for e in events:
                eid = e["id"]
                if eid in used_ids:
                    continue
                if e["tx_date"] < self.cutoff_date and not self._is_pre_cutoff_backfill(e):
                    mark(eid, "HISTORICAL_PRE_CUTOFF", f"早于起账日 {self.cutoff_date}，仅作历史关联备查")
                    used_ids.add(eid)
                    continue
                if e["direction"] == "NEUTRAL":
                    mark(eid, "IGNORED_NEUTRAL", "不计收支中性行")
                    used_ids.add(eid)
                    continue

                net_cents = e["amount_cents"] - refunded_cents.get(eid, 0)
                if net_cents <= 0:
                    mark(eid, "OFFSET_BY_REFUND", "已被全额退款冲抵，净支出为零")
                    used_ids.add(eid)
                    continue

                is_income = e["direction"] == "IN"
                entry_type = "收入" if is_income else "支出"
                member = ""
                note_parts = []
                if e["tx_date"] < self.cutoff_date and self._is_pre_cutoff_backfill(e):
                    note_parts.append("5月账单跨期补录")

                if eid in classify_overrides:
                    l1, l2, dec_note, _ = classify_overrides[eid]
                    src = "USER_CONFIRMED"
                    if dec_note:
                        note_parts.append(dec_note)
                elif e.get("_family_user") and not is_income:
                    member = e["_family_user"]
                    cand_l2 = f"{member}支出"
                    if cand_l2 in self.classifier.expense_map.get("其他杂项", []):
                        l1, l2 = "其他杂项", cand_l2
                    else:
                        l1, l2 = "其他杂项", "其他支出"
                    src = "RULE"
                    note_parts.append(f"亲属卡/代付 ({member})")
                else:
                    l1, l2, src = self.classifier.classify(e, is_income=is_income)

                if refund_notes.get(eid):
                    note_parts.append("；".join(refund_notes[eid]))
                if e.get("_enriched_desc"):
                    note_parts.append(e["_enriched_desc"])
                elif e.get("product_desc"):
                    note_parts.append(e["product_desc"])

                self._insert_entry(
                    dedup_key=f"evt:{e['event_key']}",
                    entry_type=entry_type,
                    entry_date=e["tx_date"],
                    account_from=e["account_name"],
                    amount_cents=net_cents,
                    category_l1=l1,
                    category_l2=l2,
                    classification_source=src,
                    primary_event_id=eid,
                    merchant=(e.get("counterparty") or "")[:64],
                    member=member,
                    note=" | ".join(p for p in note_parts if p)[:200],
                )
                mark(eid, "POSTED", f"{entry_type} {l1}/{l2} ({src})")
                used_ids.add(eid)

            # 持久化处置状态
            for eid, (status, note) in disp.items():
                self.conn.execute(
                    "UPDATE business_events SET reconcile_disposition=?, disposition_note=? WHERE id=?",
                    (status, note, eid),
                )

        unprocessed = self.conn.execute(
            "SELECT COUNT(*) FROM business_events WHERE reconcile_disposition = 'UNPROCESSED'"
        ).fetchone()[0]
        if unprocessed != 0:
            raise RuntimeError(f"对账完整性断言失败: 仍有 {unprocessed} 条 UNPROCESSED 记录")

        disp_counts = {
            r[0]: r[1]
            for r in self.conn.execute(
                "SELECT reconcile_disposition, COUNT(*) FROM business_events GROUP BY reconcile_disposition ORDER BY reconcile_disposition"
            ).fetchall()
        }
        monthly = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT
                    SUBSTR(entry_date, 1, 7) AS month,
                    SUM(CASE WHEN entry_type='支出' THEN 1 ELSE 0 END) AS exp_cnt,
                    SUM(CASE WHEN entry_type='支出' THEN amount_cents ELSE 0 END) AS exp_cents,
                    SUM(CASE WHEN entry_type='收入' THEN 1 ELSE 0 END) AS inc_cnt,
                    SUM(CASE WHEN entry_type='收入' THEN amount_cents ELSE 0 END) AS inc_cents,
                    SUM(CASE WHEN entry_type='转账' THEN 1 ELSE 0 END) AS tr_cnt,
                    SUM(CASE WHEN entry_type='转账' THEN amount_cents ELSE 0 END) AS tr_cents
                FROM ledger_entries
                GROUP BY SUBSTR(entry_date, 1, 7)
                ORDER BY month
                """
            ).fetchall()
        ]
        fallback_cnt = self.conn.execute(
            "SELECT COUNT(*) FROM ledger_entries WHERE classification_source = 'FALLBACK'"
        ).fetchone()[0]

        return {
            "total_events": len(events),
            "unprocessed": unprocessed,
            "dispositions": disp_counts,
            "monthly": monthly,
            "fallback_entries": fallback_cnt,
            "travel_summary": stats["travel_summary"],
            "alipay_refunds": dict(stats["alipay_refunds"]),
            "wechat_refunds": dict(stats["wechat_refunds"]),
            "spdb_combo": dict(stats["spdb_combo"]),
            "merged_checkout": dict(stats["merged_checkout"]),
            "transfers": dict(stats["transfers"]),
            "coverage": {
                acct: {"min_start": c.min_start, "max_end": c.max_end, "gaps": c.gaps}
                for acct, c in sorted(coverage.items())
            },
        }

    def export_deidentified_pending(self, out_path: str, month: Optional[str] = None) -> int:
        """导出脱敏待审核项（不含卡号、余额、完整订单号）。"""
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        items = []

        # 1. NEEDS_REVIEW 事件
        sql = "SELECT id, tx_date, account_name, direction, amount_cents, raw_category, disposition_note FROM business_events WHERE reconcile_disposition = 'NEEDS_REVIEW'"
        params: tuple = ()
        if month:
            sql += " AND SUBSTR(tx_date, 1, 7) = ?"
            params = (month,)
        sql += " ORDER BY tx_date, id"
        for r in self.conn.execute(sql, params).fetchall():
            items.append({
                "kind": "NEEDS_REVIEW",
                "event_id": r["id"],
                "date": r["tx_date"],
                "account": r["account_name"],
                "direction": r["direction"],
                "amount_yuan": round(r["amount_cents"] / 100.0, 2),
                "category_hint": r["raw_category"] or "",
                "reason": r["disposition_note"] or "",
            })

        # 2. FALLBACK 分录
        sql2 = """
            SELECT primary_event_id, entry_date, account_from, entry_type, amount_cents, category_l1, category_l2
            FROM ledger_entries
            WHERE classification_source = 'FALLBACK'
        """
        params2: tuple = ()
        if month:
            sql2 += " AND SUBSTR(entry_date, 1, 7) = ?"
            params2 = (month,)
        sql2 += " ORDER BY entry_date, id"
        for r in self.conn.execute(sql2, params2).fetchall():
            items.append({
                "kind": "FALLBACK_CLASSIFY",
                "event_id": r["primary_event_id"],
                "date": r["entry_date"],
                "account": r["account_from"],
                "entry_type": r["entry_type"],
                "amount_yuan": round(r["amount_cents"] / 100.0, 2),
                "current": f"{r['category_l1']}/{r['category_l2']}",
            })

        with open(out_path, "w", encoding="utf-8") as f:
            json.dump({"generated_at": _now_iso(), "count": len(items), "items": items}, f, ensure_ascii=False, indent=2)
        return len(items)
