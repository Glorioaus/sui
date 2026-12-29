# Repository Guidelines

本仓库是个人随手记自动记账工具，采用**单一标准自包含 Skill 结构**：[`.agents/skills/sui-bill-converter/`](.agents/skills/sui-bill-converter/SKILL.md)。全仓只有一份 Python 确定性引擎与一份配置，无副本、无同步钩子。

## Project Structure

- `.agents/skills/sui-bill-converter/`：唯一标准 Skill（Antigravity 与 Codex 原生自动发现）
  - `SKILL.md`：工作流说明、触发条件与 V2 标准命令
  - `scripts/`：唯一 Python 引擎（主入口 `cli.py`，解析器路由 `main.py`，11 个解析器在 `scripts/parsers/`）
  - `config/`：随手记权威账户与两级分类白名单（`accounts.json`、`category_mapping.json`、`category_mapping_income.json`）
  - `references/`：按需读取的银行与规则参考文档
- `tests/`：单元测试套件（纯虚构合成数据）
- `docs/`：架构评审与升级实施计划
- `input/`、`data/`、`output/`：本地私密目录（均已被 `.gitignore` 忽略）

## Common Commands

```powershell
# 创建环境并安装依赖
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# V2 月度自动化（默认止于本地预览，不自动提交线上）
python .agents/skills/sui-bill-converter/scripts/cli.py monthly-run --month 2026-05 --input input --db data/sui_ledger.db

# 账本状态 / 对账 / 预览 / 核实
python .agents/skills/sui-bill-converter/scripts/cli.py status --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py reconcile --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py preview --month 2026-05 --db data/sui_ledger.db

# 本地 AES-256-GCM 加密快照备份与恢复（云端仅存密文，密钥留本地 data/backup.key）
python .agents/skills/sui-bill-converter/scripts/cli.py backup --db data/sui_ledger.db
python .agents/skills/sui-bill-converter/scripts/cli.py restore --enc-file data/backups/<file>.enc --db data/restored.db

# 校验 JSON 配置与运行全量测试
python -m json.tool .agents/skills/sui-bill-converter/config/accounts.json > $null
python -m json.tool .agents/skills/sui-bill-converter/config/category_mapping.json > $null
python -m json.tool .agents/skills/sui-bill-converter/config/category_mapping_income.json > $null
python -m unittest discover -s tests -p "test_*.py" -v
```

## Conventions & Safety

- 使用 Python 3.11+、4 空格缩进、UTF-8（无 BOM）编码。
- 解析器文件使用 snake_case 并以 `_parser.py` 结尾，类名使用 CamelCase；`scripts/main.py` 中的 `FILE_PATTERNS` 必须按“具体到宽泛”顺序排列。
- 不要随意修改 `.agents/skills/sui-bill-converter/config/*.json` 中的中文分类、子分类和账户名称，它们直接对应随手记线上账本。
- **隐私红线**：严禁提交 `input/`、`data/`、`output/` 下的任何文件；回复、文档、测试与源码中严禁出现真实完整交易行、卡号、余额、邮箱密码或 PDF 解锁密码。
- **线上安全**：未经用户明确确认批次，严禁向随手记正式账本导入数据。
- **提交风格**：遵循 Conventional Commits（如 `feat(ledger): ...`、`refactor(skill): ...`）。
