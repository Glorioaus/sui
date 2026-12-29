---
name: sui-bill-converter
description: 将银行、微信、支付宝账单无损解析入 SQLite，完成跨账户/跨账期全局对账、退款冲抵、内部转账配对、月度随手记导入表预览及本地加密备份恢复。处理账单采集、记账对账、新增解析器或导出核对时使用本 skill。
---

# 随手记自动记账助手（V2）

## 核心原则

确定性财务计算全部由 `scripts/` 下的 Python 引擎完成，AI 仅负责工作流编排、邮箱补缺、分析脱敏后的少量疑难项（`pending_*.json`）并经用户确认后落库：

- 无损解析与余额连续性/账期核对（11 个真实账单来源）
- SQLite 四层防重（文件哈希 + 稳定事件键 + 三态批次锁 + 线上既有边界记录）
- 银行卡实扣富化（含同秒多子单合并付款与同日同额双射配对）
- 信用卡未出账顺延（按账单覆盖水位线）
- 退款链（父单号外键、`post_date` 跨月退款、遮蔽单银行核实、全额/部分/多次退款）
- 全向内部转账（还款、充值、提现、理财、证券/现金、储蓄卡互转）
- 导出契约门禁（对齐随手记最新 `一级分类` / `二级分类` 模板，原生支持 `.xlsx`）

## 目录结构

```text
.agents/skills/sui-bill-converter/
├── SKILL.md                  # 本文件
├── agents/openai.yaml        # Agent 元数据
├── scripts/
│   ├── cli.py                # 唯一统一 CLI 入口
│   ├── ledger.py             # SQLite 存储、防重与三态批次管理
│   ├── reconcile.py          # 全局对账引擎
│   ├── classifier.py         # 确定性分类器与白名单校验
│   ├── backup.py             # Scrypt + AES-256-GCM 一致性加密快照备份/恢复
│   ├── inventory.py          # 文件清单扫描与重复/损坏检测
│   ├── excel_generator.py    # 随手记 XLSX 导入表生成器
│   ├── base_parser.py        # 解析器基类与通用工具
│   ├── models.py             # 数据模型
│   ├── main.py               # 解析器路由表 FILE_PATTERNS
│   └── parsers/              # 11 个账单源解析器
├── config/
│   ├── accounts.json
│   ├── category_mapping.json
│   └── category_mapping_income.json
└── references/               # 按需加载参考文档
```

## 隐私与线上安全红线

- 将 `input/`、`data/`、`output/` 全部视为私密财务数据，严禁提交到 Git 或上传明文至云盘。
- 回复中严禁输出真实完整交易行、卡号、余额或密码，优先汇报数量、汇总金额与脱敏状态。
- 加密快照仅上传 `.enc` 密文至 Google Drive（目录 `SuiAccountingBackups`）；密钥文件 `data/backup.key` 严禁上传。
- 未经用户明确确认具体批次，严禁向随手记正式账本「标准理财」执行写入/导入。
- 清理历史区间时，严禁误删历史 `平账` / `余额变更` 类转账。
- 正式导入完成后，除核对收支总额与流水条数外，必核各储蓄卡/信用卡余额与银行账单末笔余额一致。

## 标准工作流（V2 CLI）

以下命令默认在仓库根目录运行（若脱离仓库独立使用，请通过 `--input`、`--db`、`--out-dir` 传入绝对路径）：

```bash
# 1. 月度一键执行至本地预览（默认不上传线上）
python .agents/skills/sui-bill-converter/scripts/cli.py monthly-run --month 2026-05 --input input --db data/sui_ledger.db

# 2. 分步执行
python .agents/skills/sui-bill-converter/scripts/cli.py inventory --input input
python .agents/skills/sui-bill-converter/scripts/cli.py ingest --input input --db data/sui_ledger.db --prompt-password
python .agents/skills/sui-bill-converter/scripts/cli.py status --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py seed-online --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py reconcile --db data/sui_ledger.db --pending-out output/pending.json
python .agents/skills/sui-bill-converter/scripts/cli.py audit-pack --db data/sui_ledger.db --out output/llm_audit_pack.json
# Step 3.5（必经）：由 AI（LLM）读取 llm_audit_pack.json 复核备注语义（走账/代垫报销/退款/非常规收入），确认后写入 decide
python .agents/skills/sui-bill-converter/scripts/cli.py decide --file decisions.json --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py preview --month 2026-05 --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py unfreeze --months 2026-05,2026-06 --db data/sui_ledger.db

# 3. 正式导入前后三态批次锁定（PENDING_IMPORT -> PENDING_VERIFY -> VERIFIED）
python .agents/skills/sui-bill-converter/scripts/cli.py mark-submitting --batch-id 3 --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py verify-batch --batch-id 3 --db data/sui_ledger.db

# 4. 本地加密快照备份与空目录恢复（Google Drive 上传在宿主会话中直接调用裸 gdrive 命令）
python .agents/skills/sui-bill-converter/scripts/cli.py backup --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py restore --enc-file data/backups/<file>.enc --db data/restored.db
```

## 参考文档（按需读取）

- `references/workflow.md`：运行、批次核实、加密备份与排障步骤
- `references/output-format.md`：随手记 3 个 Sheet 的最新列契约（`一级分类`/`二级分类`）
- `references/classification.md`：分类与关键词规则
- `references/transfer-rules.md`：退款冲抵、转账配对与亲属卡规则
- `references/parser_extension_guide.md`：新增或修改解析器指引
- `references/banks/*.md`：`abc`、`alipay`、`boc`、`ccb-credit`、`ccb-debit`、`citic`、`cmb`、`cmb-debit`、`icbc-debit`、`spdb`、`wechat`
