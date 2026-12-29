"""
随手记 V2 统一命令行入口（Antigravity 与 Codex 共用）
仅输出账户级汇总统计与状态，严禁打印完整交易行、卡号、余额或密码。
"""
import argparse
import getpass
import json
import os
import sys
from collections import Counter

SRC_DIR = os.path.dirname(os.path.abspath(__file__))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from typing import List, Optional

from backup import (
    DEFAULT_GDRIVE_FOLDER,
    DEFAULT_KEY_PATH,
    create_encrypted_backup,
    download_from_gdrive,
    restore_encrypted_backup,
)
from classifier import Classifier
from inventory import scan_inventory
from ledger import LedgerStore, _now_iso
from reconcile import Reconciler, compute_account_coverage


def cmd_inventory(args: argparse.Namespace) -> int:
    inv = scan_inventory(args.input)
    counts = Counter(it.status for it in inv.items)
    print(f"=== 文件清单扫描: {args.input} ===")
    for status, cnt in sorted(counts.items()):
        print(f"  {status}: {cnt}")
    print("\n--- 有效来源 ---")
    for it in inv.active_items:
        print(f"  [{it.role}] {it.rel_path} -> {it.parser_desc}")
    if inv.problem_items:
        print("\n--- 异常文件 ---")
        for it in inv.problem_items:
            print(f"  [{it.status}] {it.rel_path}: {it.note}")
    if inv.warnings:
        print("\n--- 警告 ---")
        for w in inv.warnings:
            print(f"  ! {w}")
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    passwords = {}
    if args.prompt_password:
        pwd = getpass.getpass("请输入工商银行储蓄卡 PDF 解锁密码（留空跳过，仅内存使用）: ")
        if pwd:
            passwords["icbc_debit"] = pwd

    with LedgerStore(args.db) as store:
        results, warnings = store.ingest_directory(args.input, passwords=passwords)

        parsed = [r for r in results if r.parse_status == "PARSED"]
        skipped = [r for r in results if r.parse_status == "SKIPPED_EXISTING"]
        locked = [r for r in results if r.parse_status == "LOCKED_NEED_PASSWORD"]
        failed = [r for r in results if r.parse_status in ("FAILED", "CORRUPTED")]

        total_new_events = sum(r.new_events for r in results)
        total_updated_events = sum(r.updated_events for r in results)

        print(f"=== 入库完成: {args.db} ===")
        print(f"  新解析: {len(parsed)} | 幂等跳过: {len(skipped)} | 待解锁: {len(locked)} | 失败/损坏: {len(failed)}")
        print(f"  本轮新增 business_events: {total_new_events} | 更新: {total_updated_events}")

        if parsed:
            print("\n--- 本轮新解析明细（汇总） ---")
            for r in parsed:
                chk = "N/A" if r.balance_check_ok is None else ("PASS" if r.balance_check_ok else "FAIL")
                print(
                    f"  {r.account_name} | {r.rel_path} | 原始行={r.raw_rows} | "
                    f"新增事件={r.new_events} | 更新={r.updated_events} | 校验={chk} ({r.note})"
                )
        if locked:
            print("\n--- 待解锁文件 ---")
            for r in locked:
                print(f"  {r.account_name} | {r.rel_path} | {r.note}")
        if failed:
            print("\n--- 失败/损坏文件 ---")
            for r in failed:
                print(f"  {r.rel_path} | {r.note}")
        if warnings:
            print("\n--- 清单警告 ---")
            for w in warnings:
                print(f"  ! {w}")

        print("\n--- 当前库内账户汇总 ---")
        _print_summary(store)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    if not os.path.exists(args.db):
        print(f"数据库不存在: {args.db}（请先运行 ingest）")
        return 1
    with LedgerStore(args.db) as store:
        print(f"=== 账本状态: {args.db} ===")
        _print_summary(store)
    return 0


def cmd_reconcile(args: argparse.Namespace) -> int:
    if not os.path.exists(args.db):
        print(f"数据库不存在: {args.db}（请先运行 ingest）")
        return 1
    with LedgerStore(args.db) as store:
        rec = Reconciler(store, cutoff_date=args.cutoff)
        report = rec.run()

        print(f"=== 全局对账完成 (cutoff={args.cutoff}) ===")
        print(f"  总事件: {report['total_events']} | UNPROCESSED: {report['unprocessed']} | 兜底分类分录: {report['fallback_entries']}")
        print("\n--- 处置状态分布 ---")
        for k, v in report["dispositions"].items():
            print(f"  {k:<28}: {v}")

        ts = report.get("travel_summary") or {}
        if ts:
            print("\n--- 共同旅行小荷包专项 ---")
            print(
                f"  支付宝记录={ts['alipay_rows']} | 匹配宁波入账={ts['boc_matched']} | "
                f"出资转账={ts['deposits']} | 返还转账={ts['returns']} | "
                f"内部归档={ts['internal_archived']} | 净支出={ts['net_cents']/100:.2f}元 | "
                f"暂挂余额={ts['receivable_balance_cents']/100:.2f}元"
            )

        print("\n--- 专项统计 ---")
        print(f"  转账配对: {report['transfers']}")
        if report.get("merged_checkout"):
            print(f"  合并付款/双射配对: {report['merged_checkout']}")
        if report.get("installments"):
            print(f"  分期本金对冲: {report['installments']}")
        if report.get("direct_refunds"):
            print(f"  银行卡直接退款/返现取消: {report['direct_refunds']}")
        print(f"  支付宝退款去向: {report['alipay_refunds']}")
        print(f"  微信退款去向: {report['wechat_refunds']}")
        print(f"  浦发组合支付去向: {report['spdb_combo']}")

        print("\n--- 月度个人收支与转账汇总（元） ---")
        for m in report["monthly"]:
            print(
                f"  {m['month']} | 支出 {m['exp_cnt']:>3} 笔 ({m['exp_cents']/100:>10.2f}) | "
                f"收入 {m['inc_cnt']:>3} 笔 ({m['inc_cents']/100:>10.2f}) | "
                f"转账 {m['tr_cnt']:>3} 笔 ({m['tr_cents']/100:>10.2f})"
            )

        if args.pending_out:
            cnt = rec.export_deidentified_pending(args.pending_out, month=args.month)
            print(f"\n已导出脱敏待审核项 {cnt} 条 -> {args.pending_out}")
    return 0


def cmd_decide(args: argparse.Namespace) -> int:
    with open(args.file, "r", encoding="utf-8") as f:
        data = json.load(f)
    decisions = data.get("decisions", [])
    with LedgerStore(args.db) as store:
        clf = Classifier(store.conn)
        applied = 0
        learned = 0
        with store.conn:
            for d in decisions:
                dtype = d["decision_type"]
                if dtype == "LEARN_MERCHANT_RULE":
                    direction = d["direction"]
                    entry_type = "收入" if direction == "IN" else "支出"
                    if not clf.is_valid_category(entry_type, d["category_l1"], d["category_l2"]):
                        raise ValueError(f"非法学习规则分类: {entry_type} {d['category_l1']}/{d['category_l2']}")
                    store.conn.execute(
                        """
                        INSERT INTO learned_rules (
                            match_field, pattern, direction, account_filter, action_type,
                            category_l1, category_l2, source, active
                        ) VALUES (?, ?, ?, ?, 'CLASSIFY', ?, ?, 'USER_APPROVED', 1)
                        """,
                        (
                            d.get("match_field", "counterparty_exact"),
                            d["pattern"],
                            direction,
                            d.get("account_filter"),
                            d["category_l1"],
                            d["category_l2"],
                        ),
                    )
                    learned += 1
                    continue
                if dtype == "CLASSIFY_EVENT":
                    evt = store.conn.execute("SELECT direction FROM business_events WHERE id=?", (int(d["event_id"]),)).fetchone()
                    if not evt:
                        raise ValueError(f"事件不存在: {d['event_id']}")
                    if evt["direction"] == "NEUTRAL" and d.get("force_post"):
                        ok = clf.is_valid_category("支出", d["category_l1"], d["category_l2"]) or clf.is_valid_category("收入", d["category_l1"], d["category_l2"])
                        if not ok:
                            raise ValueError(f"非法强制入账分类: {d['category_l1']}/{d['category_l2']}")
                    else:
                        et = "收入" if evt["direction"] == "IN" else "支出"
                        if not clf.is_valid_category(et, d["category_l1"], d["category_l2"]):
                            raise ValueError(f"非法分类: {et} {d['category_l1']}/{d['category_l2']}")
                elif dtype == "LINK_WALLET_TO_BANK":
                    for k in ("wallet_event_id", "bank_event_id"):
                        if not store.conn.execute("SELECT id FROM business_events WHERE id=?", (int(d[k]),)).fetchone():
                            raise ValueError(f"{k} 事件不存在: {d[k]}")
                elif dtype == "TRANSFER_EVENT":
                    if not store.conn.execute("SELECT id FROM business_events WHERE id=?", (int(d["event_id"]),)).fetchone():
                        raise ValueError(f"事件不存在: {d['event_id']}")
                    if not clf.is_valid_account(d["counter_account"]):
                        raise ValueError(f"非法账户: {d['counter_account']}")
                elif dtype == "OFFSET_GROUP":
                    in_ids = [int(x) for x in d.get("in_event_ids", [])]
                    out_ids = [int(x) for x in d.get("out_event_ids", [])]
                    if not in_ids or not out_ids:
                        raise ValueError(f"OFFSET_GROUP 缺少 in_event_ids 或 out_event_ids: {d['decision_key']}")
                    for eid in in_ids + out_ids:
                        if not store.conn.execute("SELECT id FROM business_events WHERE id=?", (eid,)).fetchone():
                            raise ValueError(f"OFFSET_GROUP 事件不存在: {eid}")
                    bridge = d.get("bridge_account", "应收款项")
                    if not clf.is_valid_account(bridge):
                        raise ValueError(f"OFFSET_GROUP 非法中转账户: {bridge}")
                store.conn.execute(
                    """
                    INSERT INTO review_decisions (decision_key, decision_type, payload_json, note, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(decision_key) DO UPDATE SET
                        decision_type=excluded.decision_type,
                        payload_json=excluded.payload_json,
                        note=excluded.note,
                        created_at=excluded.created_at
                    """,
                    (d["decision_key"], dtype, json.dumps(d, ensure_ascii=False), d.get("note", ""), _now_iso()),
                )
                applied += 1
        print(f"已写入人工决策 {applied} 条，新增学习规则 {learned} 条")
        if not args.no_reconcile:
            Reconciler(store, cutoff_date=args.cutoff).run()
            print("已自动重跑全局对账。")
    return 0


def cmd_seed_online(args: argparse.Namespace) -> int:
    with LedgerStore(args.db) as store:
        n = store.seed_known_online_records()
        total = store.conn.execute("SELECT COUNT(*) FROM external_booked_records").fetchone()[0]
        print(f"已登记线上既有防重记录: 本次新增 {n} 条，库内共 {total} 条")
    return 0


def cmd_preview(args: argparse.Namespace) -> int:
    if not os.path.exists(args.db):
        print(f"数据库不存在: {args.db}（请先运行 ingest 与 reconcile）")
        return 1
    out_dir = args.out_dir or os.path.join("output", args.month)
    with LedgerStore(args.db) as store:
        res = store.create_import_batch(args.month, out_dir)
        if res["entry_count"] == 0:
            print(f"{args.month} 没有待导出的就绪分录（可能已全部核对或无数据）。")
            return 0
        print(f"=== 生成月度预览完成: {args.month} (batch_id={res['batch_id']}) ===")
        print(
            f"  支出: {res['expense_count']} 笔 ({res['expense_cents']/100:,.2f} 元) | "
            f"收入: {res['income_count']} 笔 ({res['income_cents']/100:,.2f} 元) | "
            f"转账: {res['transfer_count']} 笔 ({res['transfer_cents']/100:,.2f} 元)"
        )
        print(
            f"  线上已记排除: {res['external_excluded_count']} | 超账期顺延: {res['deferred_count']} | "
            f"待审核阻断: {res['needs_review_count']} | 默认兜底待细化: {res['fallback_count']}"
        )
        print(f"  Excel: {res['excel_path']}")
        print(f"  清单 : {res['manifest_path']}")
        print(f"  报告 : {res['report_path']}")
        print(f"  待审 : {res['pending_path']}")
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    res = create_encrypted_backup(
        args.db,
        out_dir=args.out_dir,
        key_path=args.key_file,
        upload_gdrive=args.upload_gdrive,
        gdrive_folder=args.gdrive_folder,
    )
    print(f"=== 本地加密快照完成 ===")
    print(f"  密文文件: {res['enc_path']} ({res['enc_size_bytes']} bytes)")
    print(f"  库统计  : {res['counts']}")
    if args.upload_gdrive:
        if res["uploaded"]:
            print(f"  云端上传: 成功 -> Google Drive/{args.gdrive_folder} (id={res['gdrive_file_id']})")
        else:
            print(f"  云端上传: 失败（本地密文已保留，可稍后重试）: {res['upload_error']}")
            return 2
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    enc_path = args.enc_file
    if args.from_gdrive:
        enc_path = download_from_gdrive(
            out_dir=args.out_dir,
            gdrive_folder=args.gdrive_folder,
            file_id=args.file_id,
        )
        print(f"已从 Google Drive 下载密文: {enc_path}")
    if not enc_path:
        print("请指定 --enc-file 或 --from-gdrive")
        return 1
    res = restore_encrypted_backup(enc_path, args.db, key_path=args.key_file)
    print(f"=== 备份恢复结果: {res['status']} ===")
    print(f"  备份时间: {res['manifest_created_at']}")
    print(f"  恢复路径: {res['restored_path']}")
    print(f"  库统计  : {res['counts']}")
    if res["status"] == "CONFLICT_KEPT_BOTH":
        print("  提示: 目标数据库与备份存在差异，已保留两份，请人工确认后再切换。")
    return 0


def cmd_monthly_run(args: argparse.Namespace) -> int:
    """
    月度自动化单入口（默认止于本地预览，绝不自动提交线上）：
    1) 检查待核实批次  2) 增量 ingest  3) 覆盖缺口提示  4) 全局 reconcile  5) 目标月 preview  6) 可选加密备份
    """
    passwords = {}
    if args.prompt_password:
        pwd = getpass.getpass("请输入工商银行储蓄卡 PDF 解锁密码（留空跳过，仅内存使用）: ")
        if pwd:
            passwords["icbc_debit"] = pwd

    out_dir = args.out_dir or os.path.join("output", args.month)
    with LedgerStore(args.db) as store:
        pv = store.conn.execute(
            "SELECT id FROM import_batches WHERE target_month = ? AND status = 'PENDING_VERIFY'",
            (args.month,),
        ).fetchone()
        if pv:
            print(
                f"阻断: {args.month} 存在未核实批次 (batch_id={pv['id']})，"
                "请先查证线上结果并执行 verify-batch 后再重跑。"
            )
            return 2

        results, warnings = store.ingest_directory(args.input, passwords=passwords)
        parsed_n = sum(1 for r in results if r.parse_status == "PARSED")
        new_evts = sum(r.new_events for r in results)
        locked_n = sum(1 for r in results if r.parse_status == "LOCKED_NEED_PASSWORD")
        print(f"[1/4] 增量入库: 新解析={parsed_n}, 新增事件={new_evts}, 待解锁={locked_n}")
        if warnings:
            print(f"      清单警告: {len(warnings)} 条")

        cov = compute_account_coverage(store.conn)
        gaps = {k: v.gaps for k, v in cov.items() if v.gaps}
        if gaps:
            print(f"[2/4] 账期缺口提示: {gaps}")
        else:
            print("[2/4] 账期覆盖: 已入库账户无中间缺口")

        rep = Reconciler(store, cutoff_date=args.cutoff).run()
        print(
            f"[3/4] 全局对账: 总事件={rep['total_events']}, UNPROCESSED={rep['unprocessed']}, "
            f"NEEDS_REVIEW={rep['dispositions'].get('NEEDS_REVIEW', 0)}"
        )

        prev = store.create_import_batch(args.month, out_dir)
        print(
            f"[4/4] 月度预览 ({args.month}): batch_id={prev['batch_id']}, "
            f"待导分录={prev['entry_count']}, 待审阻断={prev['needs_review_count']}"
        )
        print(f"      报告: {prev['report_path']}")
        print(f"      待审: {prev['pending_path']}")
        audit_path = os.path.join(out_dir, "llm_audit_pack.json")
        ap_sum = Reconciler(store, cutoff_date=args.cutoff).export_audit_pack(audit_path, month=args.month)
        print(f"      审计包: {audit_path} ({ap_sum})")

    if args.backup or args.upload_gdrive:
        bk = create_encrypted_backup(
            args.db,
            out_dir=args.backup_dir,
            key_path=args.key_file,
            upload_gdrive=args.upload_gdrive,
            gdrive_folder=args.gdrive_folder,
        )
        print(f"[备份] 本地密文: {bk['enc_path']}")
        if args.upload_gdrive:
            print(f"[备份] 云端上传: {'成功' if bk['uploaded'] else '失败(本地已保留): ' + str(bk['upload_error'])}")
    return 0


def cmd_mark_submitting(args: argparse.Namespace) -> int:
    with LedgerStore(args.db) as store:
        store.mark_batch_pending_verify(args.batch_id)
        print(f"批次 {args.batch_id} 已标记为 PENDING_VERIFY（待核实）。")
    return 0


def cmd_verify_batch(args: argparse.Namespace) -> int:
    missing = [int(x.strip()) for x in args.missing_ids.split(",") if x.strip()] if args.missing_ids else None
    with LedgerStore(args.db) as store:
        res = store.verify_batch(args.batch_id, missing_entry_ids=missing)
        print(
            f"批次 {res['batch_id']} 已核实完成: 冻结 {res['verified']} 条, "
            f"释放缺失重导 {res['released_missing']} 条"
        )
    return 0


def cmd_unfreeze(args: argparse.Namespace) -> int:
    if not os.path.exists(args.db):
        print(f"数据库不存在: {args.db}")
        return 1
    with LedgerStore(args.db) as store:
        with store.conn:
            if args.all:
                rows = store.conn.execute(
                    "SELECT id, target_month FROM import_batches WHERE status IN ('VERIFIED','PENDING_VERIFY','PENDING_IMPORT')"
                ).fetchall()
            else:
                months = [m.strip() for m in (args.months or "").split(",") if m.strip()]
                if not months:
                    print("请指定 --months YYYY-MM,... 或 --all")
                    return 1
                ph = ",".join("?" for _ in months)
                rows = store.conn.execute(
                    f"SELECT id, target_month FROM import_batches WHERE target_month IN ({ph}) AND status IN ('VERIFIED','PENDING_VERIFY','PENDING_IMPORT')",
                    tuple(months),
                ).fetchall()
            batch_ids = [r["id"] for r in rows]
            if not batch_ids:
                print("没有需要解冻的批次。")
                return 0
            ph_b = ",".join("?" for _ in batch_ids)
            del_cnt = store.conn.execute(
                f"DELETE FROM ledger_entries WHERE batch_id IN ({ph_b})",
                tuple(batch_ids),
            ).rowcount
            store.conn.execute(
                f"UPDATE import_batches SET status='SUPERSEDED' WHERE id IN ({ph_b})",
                tuple(batch_ids),
            )
            print(f"已解冻 {len(batch_ids)} 个批次 ({sorted({r['target_month'] for r in rows})})，释放分录 {del_cnt} 条。")
    return 0


def cmd_audit_pack(args: argparse.Namespace) -> int:
    if not os.path.exists(args.db):
        print(f"数据库不存在: {args.db}")
        return 1
    with LedgerStore(args.db) as store:
        summary = Reconciler(store, cutoff_date=args.cutoff).export_audit_pack(args.out, month=args.month)
        print(f"=== 已导出脱敏 LLM 语义复核包: {args.out} ===")
        print(f"  {summary}")
    return 0


def _print_summary(store: LedgerStore) -> None:
    summary = store.get_account_summary()
    total_raw = sum(s["raw_rows"] for s in summary)
    total_evt = sum(s["business_events"] for s in summary)
    for s in summary:
        chk = "-" if s["balance_check_ok"] is None else ("PASS" if s["balance_check_ok"] else "FAIL")
        bp_info = f" | 账期数={s['billing_periods']}" if s["billing_periods"] else ""
        lock_info = f" | 待解锁={s['locked_files']}" if s["locked_files"] else ""
        fail_info = f" | 失败={s['failed_files']}" if s["failed_files"] else ""
        print(
            f"  {s['account_name']:<8} | 文件={s['parsed_files']:>2} | 覆盖={s['period_start']}..{s['period_end']}"
            f"{bp_info} | 原始行={s['raw_rows']:>4} | 事件={s['business_events']:>4} | 余额校验={chk}"
            f"{lock_info}{fail_info}"
        )
    print(f"  合计     | 原始行={total_raw} | 唯一业务事件={total_evt}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="随手记自动记账 V2 统一 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_inv = sub.add_parser("inventory", help="扫描并分类账单文件清单")
    p_inv.add_argument("--input", default="input", help="账单输入目录（默认 input）")
    p_inv.set_defaults(func=cmd_inventory)

    p_ing = sub.add_parser("ingest", help="无损解析并幂等入库到 SQLite")
    p_ing.add_argument("--input", default="input", help="账单输入目录（默认 input）")
    p_ing.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_ing.add_argument("--prompt-password", action="store_true", help="交互式输入加密 PDF 密码（仅内存使用）")
    p_ing.set_defaults(func=cmd_ingest)

    p_st = sub.add_parser("status", help="查看 SQLite 中各账户覆盖范围与入库状态")
    p_st.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_st.set_defaults(func=cmd_status)

    p_rec = sub.add_parser("reconcile", help="执行 V2.1 全局对账并生成汇总报告")
    p_rec.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_rec.add_argument("--cutoff", default="2026-05-01", help="记账起账日（默认 2026-05-01）")
    p_rec.add_argument("--pending-out", default=None, help="可选：导出脱敏待审核 JSON 路径")
    p_rec.add_argument("--month", default=None, help="可选：仅导出指定月份 YYYY-MM 的待审核项")
    p_rec.set_defaults(func=cmd_reconcile)

    p_dec = sub.add_parser("decide", help="写入人工确认决策并重跑对账")
    p_dec.add_argument("--file", required=True, help="人工决策 JSON 文件路径")
    p_dec.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_dec.add_argument("--cutoff", default="2026-05-01", help="记账起账日")
    p_dec.add_argument("--no-reconcile", action="store_true", help="仅写入不重跑")
    p_dec.set_defaults(func=cmd_decide)

    p_seed = sub.add_parser("seed-online", help="登记已核实的线上既有边界流水用于防重")
    p_seed.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_seed.set_defaults(func=cmd_seed_online)

    p_prev = sub.add_parser("preview", help="生成指定自然月的本地导入表与核对预览报告")
    p_prev.add_argument("--month", required=True, help="目标月份 YYYY-MM（例如 2026-05）")
    p_prev.add_argument("--out-dir", default=None, help="输出目录（默认 output/<YYYY-MM>）")
    p_prev.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_prev.set_defaults(func=cmd_preview)

    p_ms = sub.add_parser("mark-submitting", help="上传前将批次标为 PENDING_VERIFY（待核实）")
    p_ms.add_argument("--batch-id", type=int, required=True, help="批次 ID")
    p_ms.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_ms.set_defaults(func=cmd_mark_submitting)

    p_vb = sub.add_parser("verify-batch", help="核实导入结果并冻结批次（可指定缺失条目重导）")
    p_vb.add_argument("--batch-id", type=int, required=True, help="批次 ID")
    p_vb.add_argument("--missing-ids", default="", help="可选：逗号分隔的未成功导入 ledger_entry ID")
    p_vb.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_vb.set_defaults(func=cmd_verify_batch)

    p_uf = sub.add_parser("unfreeze", help="解冻指定月份或全部已导入批次以便本地重算")
    p_uf.add_argument("--months", default="", help="逗号分隔的目标月份 YYYY-MM,YYYY-MM")
    p_uf.add_argument("--all", action="store_true", help="解冻全部已导入/待核实/预览批次")
    p_uf.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_uf.set_defaults(func=cmd_unfreeze)

    p_ap = sub.add_parser("audit-pack", help="导出脱敏的 LLM 语义复核数据包（候选对冲/非常规收入/大额兜底）")
    p_ap.add_argument("--out", default=os.path.join("output", "llm_audit_pack.json"), help="输出 JSON 路径")
    p_ap.add_argument("--month", default=None, help="可选：限定月份 YYYY-MM")
    p_ap.add_argument("--cutoff", default="2026-05-01", help="记账起账日")
    p_ap.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_ap.set_defaults(func=cmd_audit_pack)

    p_bk = sub.add_parser("backup", help="生成 SQLite 一致性加密快照（可选上传 Google Drive）")
    p_bk.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_bk.add_argument("--out-dir", default=os.path.join("data", "backups"), help="密文输出目录")
    p_bk.add_argument("--key-file", default=DEFAULT_KEY_PATH, help="本地密钥文件路径（严禁上传云盘）")
    p_bk.add_argument("--upload-gdrive", action="store_true", help="加密后上传至 Google Drive")
    p_bk.add_argument("--gdrive-folder", default=DEFAULT_GDRIVE_FOLDER, help="Google Drive 备份目录名")
    p_bk.set_defaults(func=cmd_backup)

    p_rs = sub.add_parser("restore", help="解密校验并恢复 SQLite 快照（差异时保留双份）")
    p_rs.add_argument("--enc-file", default=None, help="本地 .enc 备份文件路径")
    p_rs.add_argument("--from-gdrive", action="store_true", help="从 Google Drive 拉取备份")
    p_rs.add_argument("--file-id", default=None, help="可选：指定 Google Drive 文件 ID")
    p_rs.add_argument("--out-dir", default=os.path.join("data", "backups"), help="下载暂存目录")
    p_rs.add_argument("--gdrive-folder", default=DEFAULT_GDRIVE_FOLDER, help="Google Drive 备份目录名")
    p_rs.add_argument("--db", default="data/sui_ledger.db", help="恢复目标 SQLite 路径")
    p_rs.add_argument("--key-file", default=DEFAULT_KEY_PATH, help="本地密钥文件路径")
    p_rs.set_defaults(func=cmd_restore)

    p_mr = sub.add_parser("monthly-run", help="月度自动化单入口（增量入库→对账→预览→可选加密备份）")
    p_mr.add_argument("--month", required=True, help="目标月份 YYYY-MM")
    p_mr.add_argument("--input", default="input", help="账单输入目录")
    p_mr.add_argument("--out-dir", default=None, help="预览输出目录")
    p_mr.add_argument("--db", default="data/sui_ledger.db", help="SQLite 数据库路径")
    p_mr.add_argument("--cutoff", default="2026-05-01", help="记账起账日")
    p_mr.add_argument("--prompt-password", action="store_true", help="交互式输入加密 PDF 密码")
    p_mr.add_argument("--backup", action="store_true", help="预览后创建本地加密快照")
    p_mr.add_argument("--upload-gdrive", action="store_true", help="创建加密快照并上传至 Google Drive")
    p_mr.add_argument("--backup-dir", default=os.path.join("data", "backups"), help="密文输出目录")
    p_mr.add_argument("--key-file", default=DEFAULT_KEY_PATH, help="本地密钥文件路径")
    p_mr.add_argument("--gdrive-folder", default=DEFAULT_GDRIVE_FOLDER, help="Google Drive 备份目录名")
    p_mr.set_defaults(func=cmd_monthly_run)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
