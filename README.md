# 随手记自动记账助手（V2）

将银行、微信、支付宝账单无损解析入本地 SQLite，完成跨账户/跨账期全局对账、退款冲抵、内部转账配对、月度随手记导入表预览与本地加密备份。

仓库采用**单一标准自包含 Skill 结构**（[`.agents/skills/sui-bill-converter/`](.agents/skills/sui-bill-converter/SKILL.md)），Antigravity 与 Codex 自动发现，无重复副本与同步钩子。

## 支持的 11 个账单来源

| 账户 | 文件格式 | 解析器 |
|------|----------|--------|
| 农业银行 | PDF | `ABCParser` |
| 宁波银行 | PDF | `BOCParser` |
| 建设银行储蓄卡 | PDF / XLS | `CCBDebitParser` |
| 招商银行储蓄卡 | PDF | `CMBDebitParser` |
| 工商银行储蓄卡 | PDF（加密） | `ICBCDebitParser` |
| 中信信用卡 | PDF | `CITICParser` |
| 浦发信用卡 | PDF | `SPDBParser` |
| 招商信用卡 | PDF | `CMBParser` |
| 建行信用卡 | PDF / EML | `CCBCreditParser` |
| 微信支付 | XLSX | `WeChatParser` |
| 余额宝（支付宝） | CSV | `AlipayParser` |

## 快速开始

```powershell
# 创建虚拟环境并安装依赖
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 月度一键执行至本地预览（默认不上传线上）
python .agents/skills/sui-bill-converter/scripts/cli.py monthly-run --month 2026-05 --input input --db data/sui_ledger.db

# 本地 AES-256-GCM 加密快照备份与恢复（密钥留在本地 data/backup.key，仅上传密文）
python .agents/skills/sui-bill-converter/scripts/cli.py backup --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py restore --enc-file data/backups/<file>.enc --db data/restored.db

# 运行单元测试
python -m unittest discover -s tests -p "test_*.py" -v
```

完整 CLI 参数与开发规范见 [AGENTS.md](AGENTS.md) 与 [`.agents/skills/sui-bill-converter/SKILL.md`](.agents/skills/sui-bill-converter/SKILL.md)。
