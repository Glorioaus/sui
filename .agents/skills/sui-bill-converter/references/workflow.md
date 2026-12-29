# 工作流

## 环境

使用 Python 3.11+（推荐 `.venv`）。依赖清单见仓库根目录 `requirements.txt`（含 `cryptography`）。

## 校验配置

```bash
python -m json.tool .agents/skills/sui-bill-converter/config/category_mapping.json > NUL
python -m json.tool .agents/skills/sui-bill-converter/config/category_mapping_income.json > NUL
python -m json.tool .agents/skills/sui-bill-converter/config/accounts.json > NUL
```

## V2 标准流程

### 一键月度运行（推荐，默认止于本地预览）

```bash
python .agents/skills/sui-bill-converter/scripts/cli.py monthly-run --month 2026-05 --input input --db data/sui_ledger.db
```

### 分步运行

1. **扫描清单**：`cli.py inventory --input input`
2. **无损入库**：`cli.py ingest --input input --db data/sui_ledger.db --prompt-password`（工行等加密 PDF 密码仅在内存使用，不落盘）
3. **查看覆盖状态**：`cli.py status --db data/sui_ledger.db`
4. **全局对账**：`cli.py reconcile --db data/sui_ledger.db --pending-out output/pending.json`
4.5 **LLM 语义复核（必经）**：`cli.py audit-pack --db data/sui_ledger.db --out output/llm_audit_pack.json`，由 AI 逐项检查候选同额/近额对冲对、非常规收入（含备注语义）及大额兜底分类，疑似走账/报销/家庭转账/退款漏配先向用户确认或按既有口径生成 `decisions.json`。
5. **写入人工决策**：`cli.py decide --file decisions.json --db data/sui_ledger.db`（支持 `CLASSIFY_EVENT`、`IGNORE_EVENT`、`LINK_WALLET_TO_BANK`、`SPLIT_SETTLEMENT`、`TRANSFER_EVENT`、`OFFSET_GROUP`、`LEARN_MERCHANT_RULE`）
6. **生成月度预览批次**：`cli.py preview --month 2026-05 --db data/sui_ledger.db`
7. **正式导入前后锁定**：
   - 上传前：`cli.py mark-submitting --batch-id <id> --db data/sui_ledger.db`（校验 Excel SHA-256）
   - 核实后：`cli.py verify-batch --batch-id <id> --db data/sui_ledger.db`（若有缺失行传 `--missing-ids`）
   - 清理历史区间时，严禁误删历史 `平账` / `余额变更` 类转账；
   - 正式导入完成后，除核对收支总额与流水条数外，必核各储蓄卡/信用卡余额与银行账单末笔余额一致；
   - 若本地需重算已导月份：先快照备份再执行 `cli.py unfreeze --months YYYY-MM,... --db data/sui_ledger.db`

### 本地加密快照备份与恢复

```bash
# 生成本地 AES-256-GCM 密文快照（密钥保留在 data/backup.key，严禁上传云盘）
python .agents/skills/sui-bill-converter/scripts/cli.py backup --db data/sui_ledger.db

# 恢复到空目录或校验本地库（有差异时自动保留双份 .restored_<ts>.db）
python .agents/skills/sui-bill-converter/scripts/cli.py restore --enc-file data/backups/<file>.enc --db data/restored.db
```

在接入了 `gdrive` CLI 的 Agent 会话中，可直接运行裸命令上传/下载 `.enc` 密文至 Google Drive 的 `SuiAccountingBackups` 目录。

## 排障清单

- 提示文件未识别：检查文件名是否匹配 `scripts/main.py` 中的 `FILE_PATTERNS`（从具体到宽泛排列）。
- 提示 `LOCKED_NEED_PASSWORD`：加 `--prompt-password` 在终端交互输入解锁密码。
- 提示 `PENDING_VERIFY` 阻断：上一批上传状态待核实，先在随手记核对结果后执行 `verify-batch`。
- 随手记网页端支持单条删除与「批量管理 → 批量编辑 → 删除账单」，且原生支持 `.xlsx` 导入。
