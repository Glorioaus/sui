# 输出格式契约

随手记可导入的 Excel 文件为 **`.xlsx`**（已经随手记网页端真机验证原生支持），包含 **3 个 Sheet**：`支出`、`收入`、`转账`。列结构由 `scripts/excel_generator.py` 严格按最新随手记模板生成并执行白名单门禁校验。

## 三个 Sheet 的列结构

### 支出 Sheet（10 列）

| 列 | 字段 | 来源 |
|----|------|------|
| A | 交易类型 | 固定 `"支出"` |
| B | 日期 | `YYYY-MM-DD` 或 `YYYY-MM-DD HH:MM:SS`（无时间时不伪造） |
| C | 一级分类 | 来自 `config/category_mapping.json` |
| D | 二级分类 | 来自 `config/category_mapping.json`（不能与一级重名） |
| E | 支出账户 | 来自 `config/accounts.json`（支持 `应收款项`） |
| F | 金额 | 正数，保留两位小数 |
| G | 成员 | 亲属卡/代付标记或空 |
| H | 商家 | 商户名称 |
| I | 项目 | 专项活动名（如 `2026共同旅行小荷包`）或空 |
| J | 备注 | 说明与退款摘要 |

### 收入 Sheet（10 列）

| 列 | 字段 | 来源 |
|----|------|------|
| A | 交易类型 | 固定 `"收入"` |
| B | 日期 | `YYYY-MM-DD` 或 `YYYY-MM-DD HH:MM:SS` |
| C | 一级分类 | 来自 `config/category_mapping_income.json` |
| D | 二级分类 | 来自 `config/category_mapping_income.json`（不能与一级重名） |
| E | 收入账户 | 来自 `config/accounts.json` |
| F | 金额 | 正数，保留两位小数 |
| G | 成员 | 空或成员 |
| H | 商家 | 交易对方 |
| I | 项目 | 项目或空 |
| J | 备注 | 说明 |

### 转账 Sheet（9 列）

| 列 | 字段 | 来源 |
|----|------|------|
| A | 交易类型 | 固定 `"转账"` |
| B | 日期 | `YYYY-MM-DD` 或 `YYYY-MM-DD HH:MM:SS` |
| C | 转出账户 | 来自 `config/accounts.json` |
| D | 转入账户 | 来自 `config/accounts.json`（禁止同账户互转） |
| E | 金额 | 正数，保留两位小数 |
| F | 成员 | 空或成员 |
| G | 商家 | 交易对方或空 |
| H | 项目 | 专项活动名或空 |
| I | 备注 | 说明 |

## 输出文件命名

每次运行 `cli.py preview --month <YYYY-MM>` 生成于 `output/<YYYY-MM>/`：

- `sui_import_<YYYY-MM>_batch<id>.xlsx`：不可变批次文件（记录 SHA-256）
- `sui_import_<YYYY-MM>.xlsx`：最新预览副本
- `manifest_batch_<id>.json`：工作表行号与 `ledger_entries.id` 对照表（用于部分失败补导）
- `preview_report_<YYYY-MM>.md`：按账户变动汇总与边界说明
- `pending_<YYYY-MM>.json`：脱敏待审项
