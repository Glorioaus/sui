# 随手记自动记账 Skill 升级实施计划

> **执行说明**　按复选框逐项验收。实施时可用 `superpowers:executing-plans` 逐步执行，或在选择分工开发时用 `superpowers:subagent-driven-development`。本次只规划，未启动开发、定时任务或线上导入。

**目标**　平时把银行无法自动提供的文件放进 `input/`，说一句“帮我记账”，只需补缺失资料、集中判断疑难交易和确认本批导入。

**架构**　沿用 `sui-bill-converter` 和现有 Python 引擎。先保存银行和钱包的原始记录，再关联交易，最后生成随手记导入表。邮箱、浏览器和备份单独接入，其中一个不可用时仍可在本地对账。

**技术栈**　Python 3.11、SQLite、pdfplumber、xlrd、openpyxl、现有 QQ 邮箱 MCP。随手记网页操作需先实测，Google Drive 备份可选。

---

## 一、先完成一次可靠的补账

建议以 **2026 年 5 月** 为试点，先交付一份本地预览和一张需要本人判断的清单。按账户列出原始笔数、匹配笔数、待确认笔数、拟新增笔数和差额。确认无误再推进 6 月至 12 月，各月单独核对。12 月注明每个账户的实际截止日。

| 场景 | 助手自动完成 | 需要本人参与 |
|---|---|---|
| 首次补账 | 整理账期，核对线上已有记录，列出缺口和疑似重复 | 确认目标账本、5 月 1 日平账覆盖范围，以及无法自动判断的记录 |
| 平时记账 | 收取可用邮件、读取本地文件、增量对账、生成预览 | 补缺失文件或解锁文件，集中确认疑难项和本批上传 |
| 后到退款或补发账单 | 找回历史原单，算出增量和需要修正的旧记录 | 审核会影响已导入月份的修正 |
| 登录过期或网页失败 | 保留待处理批次，列明已完成和未确认部分 | 本人在网页完成登录或验证，无需提供登录密码 |

**默认边界**　以“标准理财”为候选账本，首次只读核实。5 月 1 日是候选起点，不能据此认定当天或以后全部空白。5 月已有平账，12 月已见招行记录。先看网页能否按账户和日期读取历史流水，导出不可用时可核对页面；资料不足的区间保留待核对状态。旧记录不自动删除、覆盖或反向平账。

## 二、按依赖顺序交付

以下均为拟议变更。每一阶段都可以独立验收。先交付 1 至 4 的本地试算，再推进网页操作和定时运行。第 1 阶段就验证网页条件，避免到最后才发现限制。

### 1. 固定本批文件范围，验证获取和导入渠道

**涉及文件**　`src/main.py`、`.claude/skills/sui-bill-converter/scripts/run_conversion.py`、`src/merge.py`。新增 `src/inventory.py` 和 `tests/test_inventory.py`。

- [ ] 建立“账户 × 账期”清单，区分已在本地、仅在邮箱、需要解锁、未出账、已解析和存在缺口。按内容和账户核对，不能只看邮件日期或文件名。
- [ ] 仅收集本次明确选中的来源。识别 `input/待适配/`，单独报告未支持的文件。排除模板、历史账单、压缩包和旧输出。按需要选取历史记录参与匹配，默认不列入新增。
- [ ] 每批使用独立输出目录和本批成功文件清单。遇到旧目录有 Excel、本次解析失败或异常读出零行，不能把上次结果当作成功。未知来源和真实零交易分开报告。
- [ ] 用招行一封 PDF、建行一期邮件正文验证采集。核验银行、账户、账期、明细和合计；正文缺列或被截断时要求补充原始文件。中信普通汇总邮件只作核对。
- [ ] 在本人已登录的随手记页面只读确认目标账本、导入入口、允许的文件格式、批量限制、导入结果和撤销方式。未获本批上传授权前不选择真实文件。

**验收**　把同一文件改名再放入，清单仅处理一次。放入同名不同内容文件，两份都保留并报告冲突。只给旧输出和一份损坏的输入，不生成可上传批次。

### 2. 修复漏读，补齐 11 个来源

**涉及文件**　`src/parsers/`、`src/parsers/__init__.py`、`src/main.py`、`src/models.py`。新增 `tests/test_statement_sources.py`。先读 `.claude/skills/sui-bill-converter/references/parser_extension_guide.md`。

下表是本轮样本的验收基准。笔数指过滤和对冲前的流水行，不能直接相加作为记账笔数。历史文件和测试数据不提交。

| 来源 | 处理任务 | 本轮核对依据 |
|---|---|---|
| 支付宝 | `alipay_parser.py` 按必需列查表头，保留订单号、支付渠道和状态 | 本次表头第 24 行，1,970 行；旧版不同表头位置也要兼容 |
| 中信信用卡 | `citic_parser.py` 合并折行描述，限制在同一记录内，逐期解析 | 全年 533 条双日期行，现有规则只识别 272 条，逐条核销差额 |
| 招行储蓄卡 | 新增 `cmb_debit_parser.py`，具体路由优先于招商信用卡 | PDF 共 51 笔，用收入、支出方向及余额连续性复核 |
| 工行储蓄卡 | 新增 `icbc_debit_parser.py`，仅在内存解锁，过滤倾斜水印 | 4 页 80 笔，79 次相邻余额校验通过 |
| 建行储蓄卡 | 扩展 `ccb_debit_parser.py` 读取九列 XLS，兼容旧 PDF | 新表 33 笔，旧表 21 笔均被覆盖 |
| 招商信用卡 | `cmb_parser.py` 校对每期盖章 PDF，排除同一期邮件正文重复 | 本地仅有本批 12 月 PDF，补取 5 至 11 月，核对 8 期 |
| 建行信用卡 | 复用 `ccb_credit_parser.py`，新增邮件正文读取入口 | 逐期校验 5 至 12 月正文。若无法可靠还原逐笔记录，改用明细文件 |
| 浦发信用卡 | `spdb_parser.py` 保留交易日和记账日，按实际日期筛选 | 5 至 12 月 836 笔，按交易日从 5 月 1 日算 743 笔，最后一期至 12 月 2 日 |
| 微信 | `wechat_parser.py` 保留支付方式、订单号和亲属卡标记 | 680 行，过滤前后每行有去向 |
| 农行储蓄卡 | `abc_parser.py` 复核多行备注和金额方向 | 215 笔 |
| 宁波银行储蓄卡 | `boc_parser.py` 复核跨行摘要及重复区间 | 新表 47 笔，覆盖旧表 23 笔 |

- [ ] 先测支付宝两种表头、中信折行和招行借贷卡分流，再依次接入三份储蓄卡文件。每个解析器先过单文件，再跑完整两阶段流程。
- [ ] 同时保留交易日、记账日、账期、原始符号和文件内位置。没有时间时保留日期精度，不猜具体消费时间。金额按分计算。每笔原始行都能追溯到入账、匹配、忽略或待确认的理由。
- [ ] 对余额连续的储蓄卡验证逐笔余额。对信用卡核对出账周期、期初、本期发生额、还款及期末，仅在账单提供相应信息时计算。未出账区间明确标记，下一期回补。

**验收**　样本笔数与源文件对齐。漏行、未知账户、疑似跨期缺口和无法解释的差额均列入预览，受影响范围不得自动提交。

### 3. 用本地记录防重，处理退款、还款和代垫

**涉及文件**　新增 `src/ledger.py`、`src/reconcile.py`、`tests/test_reconciliation.py`，调整 `src/models.py`、`src/merge.py` 和各解析器。个人数据库放在 Git 忽略的 `data/`，单独维护备份，避免清理输出时误删。

- [ ] SQLite 最小记录包括来源文件、原始行、关联及分摊、人工确认、导入批次及逐条状态。原始记录只追加，新的处理逻辑可以重新计算。原始行先于现有的银行卡过滤、跳过还款和退款删除逻辑保存。
- [ ] 优先按来源、账户、订单号和事件类型识别同一事件。无订单号时用日期、金额、摘要、余额等比较重叠区间，保留同日同额的真实多笔消费。无法区分时集中列出。
- [ ] 先处理跨渠道重复，再匹配内部转账和信用卡还款，随后关联退款和分摊。支付宝和微信走银行卡时保留扣款端一次，钱包端补商户和订单信息。缺扣款端时标记待核对，不能直接丢弃。
- [ ] 退款支持部分、多次、跨月和退到其他账户。原单早于退款，累计冲减不得超过原单金额。已导入原单出现新退款时，只生成修正建议，防止全月重导。
- [ ] AA、代付、报销和亲属卡不按金额相近直接判定。AI 可提候选、列依据，Python 校验分摊守恒。本人确认后保存关联；无法确认的个人转入不自动冲销消费。

**验收用例**　A 卡付 800 元，三人各转回 200 元到 B 账户。确认 AA 后生成 200 元本人支出、600 元从 A 卡转入“应收款项”、三笔各 200 元由“应收款项”转到 B。收回部分不增加收入。若只收到两笔，应收仍余 200 元。另测原消费 1,000 元、分两次退 200 元和 100 元，净消费 700 元。每组重复运行，第二次新增为零。

### 4. 生成 5 月导入预览

**涉及文件**　`src/excel_generator.py`、`src/merge.py`、`src/parsers/alipay_parser.py`、`config/accounts.json`、两份分类映射。新增 `tests/test_import_contract.py`。

- [ ] 以本人提供的 `input/template.xls` 核对导出格式。支出和收入各 10 列，C、D 为“一级分类”“二级分类”；转账 9 列。剔除模板示例和说明，检查金额为数值。网页是否接受 XLSX、是否接受仅日期值，由小批实测确定。
- [ ] 用现有 21 个账户和两份分类配置校验。钱包账户统一写“余额宝”，保留支付宝渠道信息。银行卡消费归实际扣款卡，花呗单列。支付宝余额与余额宝互转只留原始记录。同名转出转入、通用“信用卡”、未知分类组合和内部标记均不得进入导入表。
- [ ] 单独输出核对清单，写明账本、账期、每个账户的覆盖范围、收支和转账、已存在、待确认、暂缓及原因。导入文件仅含三张工作表。借贷、代付、报销仅按已确认的拆分导出。
- [ ] 试算时读取跨月上下文，首次只选 5 月实际缺失记录。5 月 1 日平账涉及的账户以及 12 月已记的招行记录逐项核对。按实际交易日统计消费，银行记账日用于核对余额。

**验收**　同一数据重跑，按工作表和单元格比较结果一致。每个导出行能追溯到原始记录。任何用户未确认的拆分、模板示例、历史平账和已入账行均不得混入。

### 5. 小批验证随手记，再按月补齐

**涉及文件**　`src/ledger.py`、`.claude/skills/sui-bill-converter/SKILL.md`、`.claude/skills/sui-bill-converter/references/workflow.md`，新增 `tests/test_import_batches.py`。

- [ ] 本人登录后只读核对账本和已有流水，优先取得可恢复的原账本备份。确认目标账本、日期、笔数、金额及批次，再上传一个可核对的小批次。测试账本可用时先用虚拟样例。
- [ ] 已准备、待确认、提交中、已核对、部分成功和结果未知分开记录。导入后按账户核对笔数、支出、收入和转账两端。超时或部分成功先查结果，禁止重传整批。
- [ ] 验证网页无法自动上传时仍可交付本地文件，由本人上传一次，再登记核对结果。若无法确认旧记录或撤销范围，不自动修改线上历史。
- [ ] 5 月验收通过后按月推进，已核对的小批记录从后续文件排除。跨月新信息生成修正清单。重新运行相同已确认批次应新增零笔。

### 6. 固化每月流程和恢复方式

**涉及文件**　`.claude/skills/sui-bill-converter/scripts/run_conversion.py`、`.claude/skills/sui-bill-converter/SKILL.md`、`README.md`、`docs/sui-bill-converter-claude-code-skill-spec.md`。新增 `tests/test_monthly_run.py`。定时和云盘作为独立可选项。

- [ ] 先支持“检查缺哪些账单”“生成记账预览”“仅重试未完成项”。邮箱和网页能力由宿主提供。无 MCP 时仍支持本地输入。检查邮箱工具实际版本，验证订单附件、重名文件、安全解压及跨次去重。
- [ ] 建议每月 25 日检查上月自然月的覆盖，月末补查迟到邮件。按实际账期确定缺口，不能按收件月推断。离线或登录过期时保留进度。仅在本人选择启用后安排定时任务，默认止于预览。
- [ ] 仅需在缺资料、文件需要解锁、存在歧义或等待本批确认时通知。密码通过本地安全输入临时使用，避免写进代码、命令行参数、日志或数据库。汇报仅用汇总。
- [ ] 可选 Google Drive 加密备份。采用 SQLite 一致性快照，保留历史版本，密钥另存。先在空目录恢复并核对原始行、分摊及导入状态。换电脑时比较版本，出现两个不同分支先停写，避免覆盖。

## 三、实施时的核验清单

第一轮建议先把下列检查作为回归测试。每次改动前先在隔离环境复现失败，改动后重测。测试用虚构数据，真实样本只在已忽略目录内验证，日志不打印交易行。不要直接修改包内 `engine/` 或 `config/`。

| 测试文件 | 输入和预期 |
|---|---|
| `tests/test_inventory.py` | 目录含旧输出、模板、同内容重名原件和一个损坏文件。只记录一份有效来源并报告损坏文件，批次不放行 |
| `tests/test_statement_sources.py` | 变动表头、跨行摘要、密码缺失、水印、银行路由冲突各一例。按真实格式构造小样本，核对日期、金额、账户和行数 |
| `tests/test_reconciliation.py` | 两笔同日同额真实消费保留两笔；已匹配还款仅一笔转账；重复文件、部分退款、跨账户 AA 和补到银行卡明细可重跑 |
| `tests/test_import_contract.py` | 逐列比较三张表；账户不存在、转账同名、分类重名或未决记录均阻止导出该项 |
| `tests/test_import_batches.py` | 模拟网页部分成功、超时和登录失效。查证前不再提交，确认后仅补缺失行 |
| `tests/test_monthly_run.py` | 模拟无网络、晚到邮件、重复运行和异机恢复。保留原状态，不自动写入网页 |

### 本地只读检查

在仓库根目录的 PowerShell 中运行。第一组应正常退出且引擎无漂移。第二组当前会指出旧表头与新模板的差异，实施第 4 阶段后应通过。

```powershell
$py = '.\.venv\Scripts\python.exe'
$skill = '.claude/skills/sui-bill-converter'
& $py -m json.tool config/category_mapping.json > $null
& $py -m json.tool config/category_mapping_income.json > $null
& $py -m json.tool config/accounts.json > $null
& $py "$skill/scripts/sync_engine.py" --check
```

```powershell
$env:PYTHONIOENCODING = 'utf-8'
@'
import sys
import xlrd
sys.path.insert(0, "src")
from excel_generator import ExcelGenerator as G
book = xlrd.open_workbook("input/template.xls")
assert book.sheet_names() == ["支出", "收入", "转账"]
expected = [G.EXPENSE_COLUMNS, G.INCOME_COLUMNS, G.TRANSFER_COLUMNS]
diff = [(sheet.name, j + 1, cell, cols[j])
        for sheet, cols in zip(book.sheets(), expected, strict=True)
        for j, cell in enumerate(sheet.row_values(0))
        if j < len(cols) and cell != cols[j]]
assert all(sheet.ncols == len(cols) for sheet, cols in zip(book.sheets(), expected, strict=True))
assert not diff, diff
'@ | & $py -B -
```

### 开发后的回归

修改 `src/` 或 `config/` 必须先同步再比较。新增解析器需分别运行单文件、主程序加合并程序、包内引擎、宿主引擎。示例使用隔离的测试输入目录，仅放一份无隐私的匹配样本。每个测试目录必须新建，避免旧文件掩盖失败。

```powershell
$py = '.\.venv\Scripts\python.exe'
$skill = '.claude/skills/sui-bill-converter'
& $py "$skill/scripts/sync_engine.py"
& $py "$skill/scripts/sync_engine.py" --check
& $py -m unittest discover -s tests -p 'test_*.py' -v
$sample = Get-ChildItem -LiteralPath 'tests/fixtures/单文件' -File
if (@($sample).Count -ne 1) { throw '只允许一份虚构样本' }
$run = Join-Path 'output' ([guid]::NewGuid().ToString('N'))
& $py src/main.py $sample.FullName "$run/single"
& $py src/main.py $sample.DirectoryName "$run/direct"
& $py src/merge.py "$run/direct"
& $py "$skill/scripts/run_conversion.py" --input $sample.DirectoryName --output "$run/bundled"
& $py "$skill/scripts/run_conversion.py" --prefer-repo --input $sample.DirectoryName --output "$run/host"
```

验收以实际生成的文件、三表内容和来源核对为准。未成功解析、源记录缺少去向、差额无法解释或账户不匹配时，留下明确的问题清单。任何账本写入与本地回归测试分开执行。
