# 个人自动记账助手升级方案 —— Antigravity 独立架构评审报告

> **评审对象**：`docs/superpowers/plans/2026-12-29-sui-automation.md`（Codex 升级实施计划）及现有代码库（`src/`、`config/`、`.claude/skills/sui-bill-converter/`）
> **验证基准**：本地 11 个账单来源样本（只读结构与解析核验，零改动、零隐私外泄）及最新随手记模板 `input/template.xls`
> **评审日期**：2026-12-29

---

## 一、评审结论总览

### 1.1 总体判断：**方向合理，但原计划存在 6 项 P0 级错账/漏账盲区与多处过度防御设计，建议修正架构后再编码**

Codex 原计划有三个值得肯定的优点：
1. **推进节奏稳健**：以 2026 年 5 月为试点小批核对，再推进 6–12 月补账，尊重了 5 月 1 日历史平账边界与 12 月少量手工记录。
2. **识别了部分表层解析问题**：抓住了支付宝表头行偏移（第 24 行，共 1,970 行）、中信信用卡折行漏读（533 条双日期行仅识别 272 条）、支付宝钱包统一归口 `余额宝`、新模板 `一级分类/二级分类` 列名变化，以及按整数“分”计算和原始记录只追加等要点。
3. **借贷分摊思路正确**：提出了利用 `应收款项` 过渡 AA 分摊，避免收回代垫款虚增个人收入。

但通过对现有 `src/` 全部源码与 `input/` 真实账单做交叉只读检验，我们发现 Codex 原计划**遗漏了多个会导致严重错账、漏大额单、收支虚高的真实数据缺陷**，同时在网页导入状态机和云盘多分支冲突上**堆砌了不符合个人月度工具定位的过度防御性设计**：

- **不可直接实施的核心原因（P0 级真实缺陷）**：
  1. **支付宝 189 笔退款 100% 漏处理**（现有代码被 `不计收支` 提前拦截，且 Codex 未发现支付宝退款单号自带 `<原订单号>_<序号>` 确定性外键）；
  2. **PDF 千分位逗号导致 ≥1,000 元大额交易被静默丢弃**（已在招行信用卡真实样本复现）；
  3. **微信/支付宝提现回储蓄卡、储蓄卡买理财、微信银行卡退款造成大量“假收入/假支出/双重转账”**；
  4. **Codex“缺银行卡扣款端即标待核对”的设计会在信用卡未出账期与组合优惠支付（`&立减金/红包`）上触发大面积误报**；
  5. **中信折行不仅漏读 261 笔，还会把跨行商户尾部串行拼接到下一笔交易**。
- **架构瘦身结论**：砍掉 Codex 方案中“网页 6 态上传恢复状态机”和“Google Drive 双分支脑裂停写锁”，改用**“全量入库全局对账 + 按月切片导出 + 账户期末余额恒等式核对 + 宿主 Agent 会话内零 API 费推理”**，代码量与长期维护成本可降低约 **40%**，而财务准确度更高。

---

## 二、发现的问题清单（按严重程度排序）

### P0 级：直接导致错账、漏账、收支虚高或导入失败（必须优先解决）

#### [P0-1] 支付宝全部 189 笔退款被 `不计收支` 提前跳过，且未利用订单号外键处理部分/多次退款（Codex 遗漏）
- **代码定位**：`src/parsers/alipay_parser.py` 第 81–88 行。
- **实证核验**：本地 5–12 月支付宝明细共 1,970 行，含 **189 笔 `退款成功`**（其中 **32 笔为部分退款**、**6 个订单发生多次退款**、**1 笔对应 2–4 月历史账单父订单**、**5 笔对应更早期父订单**）。在支付宝导出格式中，这 189 笔退款的 `收/支` 列 **100% 为 `不计收支`**。
- **错账机制**：现有代码在检查 `status in self.REFUND_STATUS` **之前**就执行了 `if income_expense == '不计收支': continue`，导致 `_handle_refund()` 成为 100% 死代码——所有余额宝消费退款后原支出保留、退款被丢弃，支出直接虚高。
- **关键发现**：实测 189 笔支付宝退款的 `交易订单号` **100% 遵循 `<父交易订单号>_<退款序号>` 格式**（183 笔精确命中本批父订单，1 笔精确命中 2–4 月历史 CSV 父订单）。无需靠模糊商户名猜退款，直接用父订单号外键即可实现跨期、部分、多次退款的 100% 确定性冲抵。

#### [P0-2] 信用卡/储蓄卡 PDF 金额正则不支持千分位逗号 `1,234.56`，导致 ≥1,000 元大额交易静默丢失（Codex 遗漏）
- **代码定位**：`cmb_parser.py`（第 111 行）、`citic_parser.py`（第 102 行）、`spdb_parser.py`（第 88 行）、`ccb_credit_parser.py`（第 99 行）、`abc_parser.py`（第 139 行）。
- **实证核验**：在 `input/历史账单/招商信用卡(202604).pdf` 中共 7 条双日期交易行，现有正则仅匹配 6 条——被静默丢弃的那 1 条正是金额带千分位逗号的大额交易（形如 `MM/DD MM/DD 商户 9,999.99 卡号 9,999.99(CN)`）。更危险的是 `abc_parser.py` 用 `re.search(r'([+-]?\d+\.\d{2})', rest)` 查找金额：一旦出现 `-12,345.67`，正则会跳过 `-12,` 只截出正数 `345.67`，把大额支出反记为小额收入！
- **附带缺陷**：`cmb_parser.py` 第 127 行跨年判断写成了字面量 `'year12月' in ''.join(lines[:5]).lower()`，永远不可能命中真实中文标题 `2026年12月`，导致 12 月账单中次年 1 月记账的消费年份错误回退一年。

#### [P0-3] 微信银行卡退款、双向提现与银行卡买理财造成“假收入、假支出、双重转账”（Codex 遗漏）
- **实证核验（三类真实错账）**：
  1. **微信银行卡退款变“微信钱包假收入”**：5–12 月微信账单中有 19 笔退款行（`收/支 = 收入`），其中 **5 笔支付方式为银行卡/信用卡**；原支出行（`当前状态 = 已全额退款 / 已退款`）同样有 5 笔银行卡、14 笔零钱/零钱通。`wechat_parser.py` 第 161 行仅跳过 `is_bank_payment and income_expense == "支出"`，未拦截银行卡的退款 `收入`，导致原卡已退回的款项在“微信”账户凭空多记 5 笔收入。
  2. **微信/支付宝提现回储蓄卡变“意外来钱”假收入**：微信有 **12 笔 `零钱通转出-到XX银行`**（`收/支 = /`，被 `WeChatParser` 直接丢弃），支付宝有 **4 笔 `小荷包 -> 宁波银行 提现成功`**（`收/支 = 收入`，被误记为支付宝收入）。而 `merge.py` 只识别 `储蓄卡 -> 钱包/信用卡` 单向转出，完全不识别 `钱包 -> 储蓄卡` 提现与 `储蓄卡 <-> 储蓄卡` 同名互转，导致储蓄卡收到本人提现款全部变成“其他收入-意外来钱”，微信/余额宝账面余额也永不减少。
  3. **银行卡直购理财变消费支出 & 零钱通充值双重记转账**：支付宝中有 **20 笔**由农行/工行/宁波/招行储蓄卡直购的 `投资理财`（支付宝侧为 `不计收支`），储蓄卡侧表现为扣款，若不关联识别为转入 `余额宝` 或 `基金` 账户，会误记为消费支出；而微信 `转入零钱通-来自宁波银行` 在 `WeChatParser` 已产出 1 条转账记录的情况下，`merge.py` 又会把宁波银行的扣款支出转成第 2 条同名转账。

#### [P0-4] Codex“缺银行卡扣款端即标待核对”机制会导致每月信用卡未出账期与组合优惠支付大面积误报
- **问题分析**：Codex 阶段 3 规定“支付宝和微信走银行卡时保留扣款端一次，钱包端补商户和订单信息。缺扣款端时标记待核对”。在真实数据上有两大硬伤：
  1. **信用卡账期错位**：例如浦发信用卡 12 月账单实际截止于 **12 月 2 日**，而支付宝/微信明细到 **12 月 28 日**。12 月 3 日–28 日之间所有刷信用卡的消费（常态每月上百笔）在当期信用卡 PDF 中天然不存在，若直接标“待核对”会淹没真正需要人工判断的疑难项。
  2. **组合支付优惠差额**：实测 5–12 月支付宝用浦发信用卡叠加优惠（`浦发银行信用卡&立减金 / &红包 / &积分抵扣`）共 **29 笔**，其中 **9 笔**支付宝 `金额` 列记录的是**优惠前订单原价**，而信用卡账单记录的是**优惠后实际扣款净额**。按精确同金额匹配必然失配。
- **修正方案**：确立**“银行账单为扣款金额唯一权威源，钱包银行卡行仅作订单富化层（Enrichment）”**，引入每个账户的**账单覆盖水位线 `covered_through_date`**（水位线之后的钱包刷卡自动标为 `DEFERRED_UNBILLED` 顺延下期），且对含 `&红包/立减/优惠/积分/神券` 的组合支付允许有限正向优惠差额匹配。

#### [P0-5] 中信信用卡折行不仅漏读 261 笔，还会发生跨行后缀“串行污染”（Codex 低估根因）
- **代码定位**：`src/parsers/citic_parser.py` 第 95–179 行。
- **实证核验**：`中信信用卡(202601-202612).pdf` 共 43 页、533 条双日期行，漏掉的 261 条 **100% 是因商户描述跨上下两行排版**：上半截在 `line[i-1]`，双日期与金额在 `line[i]`（卡号与 `CNY` 之间无描述文字），下半截在 `line[i+1]`。现有代码因 `line[i]` 不匹配正则而清空 `line[i-1]` 并丢弃该笔交易，随后又把属于该笔尾部的 `line[i+1]` 存入 `pending_description`，**错误拼到了下一笔交易 `line[i+2]` 头上**！且全年合并版 PDF 无旧版首页前 10 行的 `账单日` 字样，导致账期提取为空。
- **修正方案**：放弃纯文本行状态机，改用 `pdfplumber` 的 `page.extract_words()` 以双日期锚点行的 Y 坐标中心带（`±半行高`）聚类同行描述文字，从物理坐标上根除漏读与串行污染。

#### [P0-6] 随手记新模板 `input/template.xls` 契约不兼容及残留非法账户/分类
- **实证核验**：
  1. `input/template.xls` 与旧 `templates/template.xls` 不同：支出/收入表 C、D 列头必须为 **`一级分类`、`二级分类`**（现代码输出 `分类`、`子分类`）。
  2. 模板说明明确规定：**“借贷类型流水暂不支持导入（借入、借出、还债、收债、报销、代付、坏账、免债）”**、**“一级分类和二级分类不能重名”**、**“转出与转入不能为同个账户”**。
  3. 现有代码存在多处越界值：`AlipayParser` 输出账户 `"支付宝"`（`accounts.json` 中实际是 `"余额宝"`）、收入分类 `("理财", "理财收益")`（配置中无此二级分类）、支出分类 `("理财", "基金投资")` 与 `("转账", "还款")`（支出配置中无此一级分类，且把还款写进了支出表）；`merge.py` 跨行还款未匹配时输出目标账户 `"信用卡"`（`accounts.json` 中无此账户）。

---

### P1 级：影响自动化闭环、特殊账务准确性与双工具协作的重要风险

#### [P1-1] 支付宝“小荷包”子账本（35 笔真实记录）缺少核算口径定义（Codex 遗漏）
- **实证核验**：本地支付宝含某旅行小荷包相关流水 35 笔，包括 `余额宝 -> 小荷包` 存入（`支出` 2 笔）、`小荷包 -> 宁波银行` 提现（`收入` 4 笔），以及小荷包付款的餐饮/交通/酒店（均为 `不计收支` 20 余笔）。
- **建议**：因 `accounts.json` 未单设小荷包账户，应在配置中支持两种明确策略二选一（默认推荐**策略 A 整笔专项基金模式**：存入记 `休闲娱乐-旅游度假` 或家庭虚拟账户，提现回宁波银行冲减该分类支出而不记收入，内部 `不计收支` 明细存库备查；若为纯个人子钱包则可选**策略 B 穿透模式**：忽略存入、提现记 `余额宝 -> 宁波银行` 转账、内部消费按明细入账）。

#### [P1-2] QQ 邮箱 MCP 附件工具未激活、`scan_limit=100` 漏信风险与加密附件解密依赖缺失
- **实证核验**：
  1. 本地 `mcp/qq-email` 目录虽有 `download_attachment.json` schema，但当前运行时暴露的 MCP 工具列表仅含 `list_emails / list_folders / read_email / search_emails / send_email`（未暴露附件下载工具，需检查 MCP 服务版本与重启加载）。
  2. `search_emails` 的 `scan_limit` 默认仅 **100 封**，跨 8 个月搜招行/建行历史账单邮件时必须显式提高至 `2000~5000`，否则静默漏信。
  3. 本地 `input/原始压缩包/` 中有 4 个银行 ZIP 带加密位（`encrypted=True`），`待适配/工商银行储蓄卡.pdf` 带 PDF 密码。本机 `.venv` 已装 `cryptography`（可直接支撑 `pdfplumber.open(path, password=...)` 内存解密 PDF），但标准库 `zipfile` 不支持银行常用的 AES-256 加密 ZIP，需在 `requirements.txt` 增补 `pyzipper`（若随手记网页强制要求旧版 `.xls` 还需增补 `xlwt`）。

#### [P1-3] 已导入随手记后的跨期退款缺乏具体财务落账规则
- Codex 仅写“只生成修正建议，防止全月重导”，未解决大额退货记入“退款收入”会虚增全年总收入/总支出的痛点。需建立**“未导入月份本地直接跨月冲减原单 + 已导入月份按金额阈值分档（小额记 `其他收入-退款` 自动导入，大额提示网页改原单或二选一）”**机制（详见第五节）。

#### [P1-4] `run_conversion.py`“包内快照优先于宿主 `src/`”及双份代码同步机制阻碍双 Agent 协作
- 现有 `run_conversion.py` 默认优先加载 `.claude/skills/sui-bill-converter/engine/` 快照而非宿主 `src/`，开发修改 `src/` 后未同步直接跑 wrapper 会静默执行旧代码；且 `githooks/pre-commit` 注释已出现编码损坏。升级期间新增大量模块，必须调整为**宿主仓库内 `src/` 绝对优先**，并打通 Antigravity 与 Codex 共享目录（详见第三节）。

---

### P2 级：过度防御性设计（建议直接砍掉，降低 40% 维护负担）

1. **[P2-1] 砍掉网页导入的 6 态事务恢复状态机与“部分成功自动逐行补传”**：个人每月仅导入 1 次 Excel，随手记网页自带导入批次记录与删除重导能力。设计 `提交中/部分成功/结果未知` 状态机及网页逐行比对爬虫极度脆弱。简化为 `EXPORTED` / `IMPORTED` 两态 + 账户期末余额核对即可。
2. **[P2-2] 砍掉 Google Drive 异机“双分支脑裂自动停写锁”**：个人月度记账不存在多机并发写入场景。用时间戳加密快照 + `latest.json` 版本摘要 + 恢复时一行时间对比提示即可。
3. **[P2-3] 砍掉复杂的同名文件冲突仲裁器**：`source_files.file_sha256 UNIQUE` 已天然解决“同内容改名跳过、同名不同内容并存”；单个待解锁文件（如缺密码的工行 PDF）记录缺口即可，不应死板阻断其余 10 个已就绪账户生成本地对账预览。
4. **[P2-4] 建行信用卡 HTML 邮件正文解析不建重型容错层**：仅在正文表格明细合计与邮件头“本期新增应还总额”精确相等（误差 0 分）时采纳；但凡被截断或缺列，直接提示从建行 App 补导一份 PDF/明细文件。

---

## 三、推荐的整体技术架构

### 3.1 核心架构演进：从“单文件有损转 Excel 再合并”升级为“无损原始库 + 全局确定性对账 + 按月切片导出”

```mermaid
flowchart TD
    subgraph Ingest["1. 采集与无损解析层 (Python 确定性)"]
        Mail["QQ 邮箱 MCP\n(只读搜索/下载附件)"] --> Staging["隔离暂存与内存解锁\n(PDF/AES-ZIP 密码不落盘)"]
        Local["本地 input/ 账单"] --> Staging
        Staging --> Parsers["11 源标准化解析器\n(不做单内退款删除/不丢银行卡行)"]
        Parsers --> Verify["账单自校验\n(储蓄卡逐笔余额连续 / 信用卡期总额)"]
    end

    subgraph Storage["2. 本地持久化层 (data/sui_ledger.db)"]
        Verify --> RawDB[("raw_records\n(Append-Only 原始流水 + 四层防重指纹)")]
        RulesDB[("learned_rules\n(个人分类与商户记忆库)")]
    end

    subgraph Reconcile["3. 六步全局对账与 AI 协同层"]
        RawDB --> Engine["reconcile.py 六步流水线\n1.跨渠道富化与未出账顺延\n2.全向内部转账(充值/提现/还款/理财)\n3.订单号+规则退款净额链\n4.亲属卡/小荷包策略\n5.AA/报销/借贷(应收应付守恒)\n6.已知规则分类"]
        RulesDB --> Engine
        Engine -->|"仅少量未决项 pending.json\n(脱敏，零 API 费)"| HostAI["宿主 Agent 会话推理\n(Antigravity / Codex) + 本人确认"]
        HostAI -->|"decisions.json\n(Python 校验守恒与分类合法性)"| LedgerDB[("ledger_entries\n(随手记标准分录 + 习惯回写)")]
        HostAI -.->|"沉淀新商户规则"| RulesDB
    end

    subgraph Delivery["4. 月度切片交付与加密备份层"]
        LedgerDB --> Gate["导出门禁校验 + Excel 生成\n(一级分类/二级分类契约)"]
        Gate --> Report["一页式月度核对卡 review_YYYY-MM.md\n(各账户预期期末余额核对)"]
        Gate --> SuiWeb["随手记网页导入\n(L1 手工上传 / L2 浏览器只读辅助核余额)"]
        RawDB & LedgerDB & RulesDB --> Backup["SQLite 在线快照 + AES-256-GCM 加密\n-> Google Drive 同步目录"]
    end
```

### 3.2 现有 Python 引擎复用与重构边界

| 模块 | 处置策略 | 具体说明 |
|---|---|---|
| `config/*.json` | **完全复用** | 保留全部 21 个标准账户及收支两级分类体系；新增独立的 `config/classification_rules.json` 存放抽离的通用关键词规则，不改动原分类枚举。 |
| `src/parsers/*` 抽取核 | **复用抽取核，剥离过滤/对冲** | 保留各银行 PDF/CSV/Excel 底层提取代码，但**删除所有解析器内部的 `_process_refunds`、跳过还款、跳过银行卡支付逻辑**，统一返回无损 `RawStatementRecord`。 |
| 具体解析器缺陷修复 | **定向重构** | ① 全量金额正则支持千分位 `[+-]?[\d,]+\.\d{2}` 并转 `int` 分；② `CITICParser` 改用 `extract_words` Y 坐标行带聚类并支持多账期页头；③ `AlipayParser` 动态查表头、优先提取退款 `<order_id>_<seq>`、统一账户为 `余额宝`、清理非法分类；④ `WeChatParser` 读取 `当前状态`、`交易单号` 与 `零钱通转出`；⑤ `CMBParser` 修跨年年份。 |
| 3 个待适配账单源 | **新增/扩展** | 新增 `CMBDebitParser`（招行储蓄卡 PDF，含逐笔余额校验）、`ICBCDebitParser`（工行储蓄卡 PDF，内存密码解锁 + 过滤倾斜水印 + 余额校验）；扩展 `CCBDebitParser` 支持建行 9 列 `.xls`（保留旧 7 列 PDF 兼容）。 |
| `src/merge.py` | **彻底重构为 `src/reconcile.py`** | **废弃“写单银行中间 Excel 再反读合并”的有损链路**（中间 Excel 丢失了订单号、双日期、余额、支付方式与卡号后四位）。对账引擎直接读写 SQLite。 |
| 各 Parser 内硬编码分类 | **抽离统一至 `src/classifier.py`** | 消除 7 个 Parser 中重复且不一致的餐饮/购物/交通 `if-elif`，统一优先级：`账户特殊硬规则` → `SQLite learned_rules` → `通用商户规则` → `子分类字面量` → `默认兜底 + AI 待审`。 |
| `src/excel_generator.py` | **小幅升级** | 表头改为 `一级分类`/`二级分类`；日期统一格式化（支持补默认时间 `12:00:00` 适配随手记模板）；增加导出前刚性契约门禁；按实测需要支持 `.xlsx` 或 `xlwt` `.xls`。 |

### 3.3 Python 确定性逻辑与 AI 推理职责划分

- **Python 100% 独占（零幻觉区）**：文件解密与解析、整数分金额运算、储蓄卡逐笔余额校验、信用卡账期总额核对、订单号外键关联、账期水位线与未出账顺延、内部转账配对、退款净额计算、AA/报销分摊借贷守恒校验、Excel 契约校验与生成。
- **宿主 AI 会话推理（高价值辅助区，零额外 API 开销）**：
  - **不调用付费外部 SDK API**，直接由当前运行 CLI 的宿主 Agent（Antigravity 的 Gemini 模型或 Codex 的 GPT 模型）处理 Python 导出的脱敏 `pending.json`（通常每月仅 5–20 条未命中长尾商户或疑似 AA/报销个人转账）。
  - AI 仅输出结构化 JSON 建议（分类候选、分摊候选、规则沉淀建议），必须经本人确认并通过 Python 分类白名单与金额守恒校验后方可落库；确认后的常去商户自动写入 `learned_rules` 表，次月起直接由 Python 确定性秒级命中。

### 3.4 Antigravity 与 Codex 双环境无缝共用方案

1. **共享唯一本地数据状态**：两套工具共同读写 `data/sui_ledger.db`、`config/`、`input/` 与 `output/<YYYY-MM>/`，无任何绑定特定 Agent 内存的私有状态。
2. **统一 CLI 子命令契约（`python -m src.cli`）**：封装 `status`（账期缺口矩阵）、`ingest`（入库与余额校验）、`reconcile`（对账并产出脱敏 `pending.json`）、`apply-decisions`（写入确认结果并沉淀规则）、`export`（生成导入表与核对卡）、`confirm-batch`（标记已导入）、`backup / restore`（加密云备份）。
3. **统一 Skill 入口与寻根修正**：
   - 将 `run_conversion.py` 寻根逻辑修正为：**检测到宿主仓库 `src/` 存在时默认优先使用宿主 `src/`**，仅在脱离宿主仓库时回退包内 `engine/`，彻底杜绝改完代码跑旧快照的隐患；同时修复 `githooks/pre-commit` 乱码。
   - 在 `AGENTS.md`、`CLAUDE.md` 与 `.claude/skills/sui-bill-converter/SKILL.md` 中声明相同的 `src.cli` 标准子命令（Windows 下可通过 `.agents/skills/sui-bill-converter` 目录联接 `mklink /J` 指向 `.claude/skills/sui-bill-converter`，使 Antigravity 与 Codex 原生自动发现同一份 Skill，无需维护两套文档）。

### 3.5 邮箱获取、网页操作与云端备份的安全设计

- **邮箱安全采集**：核查激活 `qq-email` MCP 的 `download_attachment(s)` 工具；搜索强制传 `scan_limit=3000` 并校验官方银行发件域名白名单；仅用只读操作（严禁调 `send_email`）；附件先落 `data/staging/` 做扩展名与 ZIP 路径穿越校验；PDF/ZIP 解密密码通过本地终端 `getpass` 或 **Windows 凭据管理器（`keyring`）** 在内存中读取解锁，**绝不进命令行参数、日志、SQLite 或大模型上下文**。
- **随手记网页操作（推荐 L2 半自动，不搞脆弱的无人值守写库）**：
  - 登录与验证码 100% 由用户本人在浏览器完成，工具绝不触碰账号密码或绕过验证。
  - **推荐工作流**：本地生成高度可靠的导入 Excel + 一页式《月度核对卡》→ 用户手工拖拽上传（15 秒）或使用浏览器插件/Agent 只读读取随手记账户余额做导入前后自动比对 → 核对无误后执行 `confirm-batch` 冻结批次。
- **Google Drive 零知识加密备份**：
  - 使用 Google Drive 桌面版同步目录（或 `rclone`），**绝不同步明文 SQLite 库**。
  - 通过 `sqlite3.Connection.backup()` 生成一致性快照 → 用本机已安装的 `cryptography`（`Scrypt + AES-256-GCM`）将快照与配置打包加密为 `sui_backup_YYYYMMDD_HHMMSS.enc` 写入同步盘（轮转保留最近 12 份 + `latest.json` 元数据摘要）。换电脑时拉取仓库 + 解密恢复，10 秒还原全部历史状态。

---

## 四、SQLite 数据库与四层防重设计

数据库存放于 Git 忽略目录 `data/sui_ledger.db`，开启 `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;`，所有金额一律以 **`INTEGER`（人民币分）** 存储。

### 4.1 核心表结构（6 张表极简闭环）

```sql
-- 1. 来源文件与账期覆盖水位表
CREATE TABLE source_files (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    file_sha256        TEXT NOT NULL UNIQUE,          -- 第一层防重：同内容改名直接幂等跳过
    source_channel     TEXT NOT NULL,                 -- 'local' | 'qq_mail_attachment' | 'qq_mail_body'
    mail_uid           TEXT,                          -- QQ邮箱UID（防重复下载）
    original_filename  TEXT NOT NULL,
    institution        TEXT NOT NULL,                 -- 'alipay','wechat','abc_debit','spdb_credit'...
    account_name       TEXT,                          -- 对应 accounts.json 标准账户名
    period_start       TEXT,                          -- YYYY-MM-DD
    period_end         TEXT,                          -- YYYY-MM-DD（计算账户 covered_through_date 水位线）
    parse_status       TEXT NOT NULL,                 -- 'PARSED' | 'LOCKED_NEED_PASSWORD' | 'VERIFY_FAILED'
    row_count          INTEGER NOT NULL DEFAULT 0,
    balance_check_ok   INTEGER,                       -- 1=通过, 0=不连续/总额不符(阻断), NULL=无余额列
    ingested_at        TEXT NOT NULL
);

-- 2. 不可变原始流水表（Append-Only，先于任何过滤和对冲入库）
CREATE TABLE raw_records (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file_id         INTEGER NOT NULL REFERENCES source_files(id),
    source_row_no          INTEGER NOT NULL,          -- 页码/行号，物理溯源
    record_fingerprint     TEXT NOT NULL UNIQUE,      -- 第二层防重：跨重叠账期文件的行级幂等指纹
    institution            TEXT NOT NULL,
    account_name           TEXT NOT NULL,
    card_last4             TEXT,                      -- 仅存后四位辅助跨渠道匹配，绝不存完整卡号
    tx_date                TEXT NOT NULL,             -- 实际交易日 YYYY-MM-DD（消费归属自然月基准）
    tx_time                TEXT,                      -- HH:MM:SS（无则 NULL，不伪造具体消费时刻）
    post_date              TEXT,                      -- 银行记账日 YYYY-MM-DD（核对信用卡账单总额用）
    billing_period         TEXT,                      -- 信用卡账单期 YYYY-MM
    direction              TEXT NOT NULL,             -- 'OUT' | 'IN' | 'NEUTRAL'（如不计收支 / '/'）
    amount_cents           INTEGER NOT NULL CHECK (amount_cents >= 0),
    raw_sign               INTEGER NOT NULL,          -- +1 或 -1
    balance_after_cents    INTEGER,                   -- 储蓄卡交易后余额（分），连续性校验与防重强锚点
    order_id               TEXT,                      -- 支付宝交易订单号 / 微信交易单号
    parent_order_id        TEXT,                      -- 支付宝退款单截取 '_' 前的父订单号
    merchant_order_id      TEXT,
    payment_method         TEXT,                      -- 原始收付款方式（保留 '&红包/&立减金' 等组合标记）
    raw_status             TEXT,                      -- '交易成功','退款成功','已全额退款'...
    raw_category           TEXT,                      -- 原始分类/摘要（'亲属卡交易','投资理财','银转证'...）
    counterparty           TEXT,
    product_desc           TEXT,
    reconcile_disposition  TEXT NOT NULL DEFAULT 'UNPROCESSED',
    -- 取值：'POSTED' | 'ENRICHED_BANK_TX' | 'MERGED_TRANSFER' | 'OFFSET_BY_REFUND'
    --     | 'IGNORED_CLOSED_OR_INTERNAL' | 'DEFERRED_UNBILLED' | 'HISTORICAL_PRE_CUTOFF'
    --     | 'EXTERNAL_ALREADY_BOOKED' | 'NEEDS_REVIEW'
    disposition_note       TEXT
);

CREATE INDEX idx_raw_tx_date ON raw_records(tx_date);
CREATE INDEX idx_raw_order_id ON raw_records(order_id);
CREATE INDEX idx_raw_parent_order_id ON raw_records(parent_order_id);
CREATE INDEX idx_raw_account_date ON raw_records(account_name, tx_date);

-- 3. 交易关联组与成员分摊表（统一表达 1:1、1:N、M:N 跨期跨账户关系）
CREATE TABLE match_groups (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    group_type           TEXT NOT NULL,
    -- 'CHANNEL_ENRICH' | 'INTERNAL_TRANSFER' | 'REFUND_CHAIN'
    -- | 'FAMILY_PROXY' | 'AA_SPLIT' | 'REIMBURSEMENT' | 'LOAN_SETTLEMENT'
    confidence           REAL NOT NULL DEFAULT 1.0,
    confirmation_status  TEXT NOT NULL,               -- 'AUTO_CONFIRMED' | 'PENDING_USER' | 'USER_CONFIRMED' | 'USER_REJECTED'
    rationale            TEXT,
    created_at           TEXT NOT NULL
);

CREATE TABLE match_members (
    group_id         INTEGER NOT NULL REFERENCES match_groups(id) ON DELETE CASCADE,
    raw_record_id    INTEGER NOT NULL REFERENCES raw_records(id),
    member_role      TEXT NOT NULL,                   -- 'PRIMARY_DEDUCTION','WALLET_ORDER','TRANSFER_OUT','TRANSFER_IN','ORIGINAL_EXPENSE','REFUND_ITEM','PAYBACK_IN'
    allocated_cents  INTEGER NOT NULL,                -- 该成员在本组冲抵/分摊的金额（分），支撑部分退款与 M:N 报销
    PRIMARY KEY (group_id, raw_record_id, member_role)
);

-- 4. 随手记标准记账分录表（待导出与已导入账本层，与 raw_records 为 M:N 关系）
CREATE TABLE ledger_entries (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_dedup_key        TEXT NOT NULL UNIQUE,      -- 第三层防重：由源 raw_id/group_id + split_seq 派生
    primary_raw_id         INTEGER REFERENCES raw_records(id),
    match_group_id         INTEGER REFERENCES match_groups(id),
    entry_type             TEXT NOT NULL CHECK (entry_type IN ('支出', '收入', '转账')),
    entry_date             TEXT NOT NULL,             -- YYYY-MM-DD（导出时按模板契约格式化）
    category_l1            TEXT,                      -- 转账为 NULL
    category_l2            TEXT,                      -- 转账为 NULL
    account_from           TEXT NOT NULL,             -- 支出账户 / 收入账户 / 转出账户
    account_to             TEXT,                      -- 转入账户（仅转账，且 != account_from）
    amount_cents           INTEGER NOT NULL CHECK (amount_cents > 0),
    merchant               TEXT,
    member                 TEXT,
    project                TEXT,
    note                   TEXT,
    classification_source  TEXT NOT NULL,             -- 'RULE' | 'LEARNED_RULE' | 'AI_CONFIRMED' | 'USER_MANUAL'
    review_status          TEXT NOT NULL DEFAULT 'READY', -- 'READY' | 'NEEDS_CONFIRM' | 'HOLD'
    batch_id               INTEGER REFERENCES import_batches(id),
    export_status          TEXT NOT NULL DEFAULT 'PENDING' -- 'PENDING' | 'EXPORTED' | 'IMPORTED' | 'MANUAL_ADJUSTED'
);

-- 5. 导出与导入批次表（极简状态，拒绝 6 态分布式事务膨胀）
CREATE TABLE import_batches (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    target_month          TEXT NOT NULL,              -- '2026-05'
    excel_path            TEXT NOT NULL,
    excel_sha256          TEXT NOT NULL,
    expense_count         INTEGER NOT NULL,
    expense_total_cents   INTEGER NOT NULL,
    income_count          INTEGER NOT NULL,
    income_total_cents    INTEGER NOT NULL,
    transfer_count        INTEGER NOT NULL,
    transfer_total_cents  INTEGER NOT NULL,
    status                TEXT NOT NULL,              -- 'EXPORTED' | 'IMPORTED' | 'SUPERSEDED'
    created_at            TEXT NOT NULL,
    confirmed_at          TEXT
);

-- 6. 个人分类与习惯学习规则表
CREATE TABLE learned_rules (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    match_field     TEXT NOT NULL,                    -- 'counterparty_exact' | 'counterparty_contains' | 'desc_regex'
    pattern         TEXT NOT NULL,
    direction       TEXT NOT NULL,                    -- 'OUT' | 'IN'
    account_filter  TEXT,
    action_type     TEXT NOT NULL,                    -- 'CLASSIFY' | 'TRANSFER_TO' | 'FAMILY_EXPENSE'
    category_l1     TEXT,
    category_l2     TEXT,
    target_account  TEXT,
    source          TEXT NOT NULL,                    -- 'SEED' | 'USER_CORRECTION' | 'AI_APPROVED'
    hit_count       INTEGER NOT NULL DEFAULT 0,
    active          INTEGER NOT NULL DEFAULT 1
);
```

### 4.2 四层幂等防重机制（确保重复执行 100% 零重记、且不误删同日同额真实消费）

1. **文件级（`file_sha256`）**：同一账单文件改名、重复下载直接跳过。
2. **重叠区间原始行级（`record_fingerprint` 分源策略）**：
   - **支付宝/微信（有全局单号）**：`sha256(institution | order_id | raw_status | direction | amount_cents)`。
   - **5 张储蓄卡（有逐笔连续余额）**：`sha256(account_name | tx_date | tx_time | raw_sign | amount_cents | balance_after_cents | norm_counterparty)`。利用**同日同额消费后余额必然递减不同**的物理性质，在跨月重叠导出文件（如宁波银行新旧两份 PDF 重叠 3–6 月）中 100% 去重，同时 100% 保留同日连买两杯同价咖啡的真实消费！
   - **4 张信用卡（无单号、无逐笔余额）**：先按 `(account_name, billing_period)` 拦截整期重复（防月度 PDF 与全年汇总 PDF 或 HTML 邮件双入）；单期内引入同键出现序号 `#occurrence_seq`：`sha256(account_name | tx_date | post_date | card_last4 | raw_sign | amount_cents | norm_desc | #seq)`，同日两笔同额消费分别为 `#1`、`#2` 均保留，重导同账期文件则 `#1`、`#2` 精确幂等命中。
3. **分录冻结级（`IMPORTED` 锁）**：重跑对账只更新 `PENDING / EXPORTED` 分录；已 `confirm-batch` 为 `IMPORTED` 的分录及其底层 `raw_records` 永久冻结，后续任何月份运行均不再导出。
4. **起账边界锚点级**：`< 2026-05-01` 流水入库统一标 `HISTORICAL_PRE_CUTOFF`（仅参与跨期退款/还款关联，不导出）；`2026-05-01` 平账当日与 `2026-12` 已手工记账记录预先登记为 `EXTERNAL_ALREADY_BOOKED` 排除。

---

## 五、自动对账与复杂账务处理设计

### 5.1 信用卡账单周期 vs 自然月口径统一

- **双日期分工**：
  - **记账归属（自然月报表）**：统一以 **`tx_date`（实际交易日）** 作为随手记分录日期！这样“5 月刷卡消费、6 月出账单”的支出准确归入 5 月生活开销，解决信用卡跨月统计失真。
  - **账单自校验**：保留 `post_date` 与 `billing_period` 用于核对每期信用卡 PDF 的 `上期应还 - 本期已还 + 本期新增消费 - 本期退款返现 == 本期应还总额`。
- **未出账顺延机制（`covered_through_date` 水位线）**：
  - 每张信用卡的水位线定义为已导入最新一期账单的期末日（如浦发 12 月账单期末日为 `2026-12-02`）。
  - 导出 12 月预览时，核对卡明确标注 `浦发信用卡：已覆盖至 2026-12-02（12.03–12.31 未出账部分待下期账单自动回补）`；支付宝/微信中 `12.03` 之后的浦发刷卡行自动标为 `DEFERRED_UNBILLED`，下期账单入库后自动唤醒完成商户富化与导出。

### 5.2 六步全局对账流水线（`reconcile.py`）

> **首次补账关键策略**：补齐 2026 年 5–12 月积压账单时，**先将 2–12 月所有本地及邮箱账单一次性解析入 SQLite 跑全局六步对账**（使 5–11 月之间的跨月退款、跨期还款、跨月报销在导出前就地闭合），随后再**按月切片（先导 5 月试点验收，再逐月导 6–12 月）**！

1. **Step 1 — 渠道内清洗与跨渠道订单富化（`CHANNEL_ENRICH`）**
   - 过滤 `交易关闭`、支付宝余额与余额宝内部互转。
   - 钱包中的银行卡支出行按 `[tx_date, tx_date + 2天]` + 银行账户（+ 卡号后四位）匹配银行卡实扣行：普通支付要求同额；含 `&红包/立减/积分/神券/优惠` 的组合支付允许 `0 <= 钱包原价 - 银行实扣 <= 优惠上限`（以银行实扣净额为准入账，把钱包商品名、商户、`order_id`、亲属卡标记挂载到银行卡行，钱包行标 `ENRICHED_BANK_TX`）。超过该卡 `covered_through_date` 的标 `DEFERRED_UNBILLED`。
2. **Step 2 — 全向内部转账配对（`INTERNAL_TRANSFER`）**
   - 统一保留四家信用卡的还款负金额原始行参与配对，彻底废弃仅中信保留 `__REPAYMENT__` 的不一致做法，且严禁导出泛化 `"信用卡"` 账户。
   - 覆盖全部 4 个方向：① `储蓄卡/余额宝 -> 信用卡还款`；② `储蓄卡 -> 微信/余额宝充值`（消除微信零钱通充值双重转账）；③ **`微信/余额宝/小荷包 -> 储蓄卡提现`**（若含提现手续费则自动一拆二：`转账 实收额` + `支出 金融保险-银行手续 手续费`）；④ `储蓄卡 <-> 储蓄卡同名互转` 及 `储蓄卡/余额宝 <-> 基金/股票账户`（关联支付宝银行卡 `投资理财` 与宁波银行 `银转证`，防止买理财虚增消费支出）。
3. **Step 3 — 退款链冲抵（`REFUND_CHAIN`：全额 / 部分 / 多次 / 跨月 / 跨账户）**
   - **第一优先级（确定性外键）**：支付宝 `parent_order_id == orig.order_id`（借助 Step 1 已挂载到银行卡的 `order_id`，连银行卡跨月部分退款也能精确锁定原消费！）；微信结合 `当前状态` 中的 `已全额退款` / `已退款(¥X.XX)` 交叉核验。
   - **第二优先级（规则匹配）**：90 天窗口内同标准化商户 + 金额约束（唯一候选自动/高置信度关联，多候选歧义转 `PENDING_USER`）。
   - **净额输出**：对未导入原单，按 `net = orig - Σrefunds` 直接冲减原支出（全额退净额为 0 不导出；部分退如 `1000 - 200 - 100` 仅导出 1 条 `700.00 元` 支出并自动写明退款备注，**收支双向零虚高**）。
4. **Step 4 — 亲属卡、亲友代付与“小荷包”专项规则**
   - 家庭共同消费（如配偶亲属卡/亲友代付）：重分类实际扣款卡支出为 `其他杂项-张颖支出`。
   - 支付宝旅行小荷包：按选定策略（整笔旅游基金模式或穿透模式）统一口径处理，消除提现双记收入。
5. **Step 5 — AA 分摊、报销、代垫与借贷（基于 `应收款项` / `应付款项` 的一对多与多对多守恒）**
   - 因随手记模板明确不支持原生借贷/报销流水类型，统一降维为标准 `支出 + 转账`：
     - **AA / 替人代付（1 对 N）**：A 卡付 800 元（本人 200，代垫 3 人共 600）→ 拆为 `支出 200（A卡，真实消费分类）` + `转账 600（A卡 -> 应收款项）`；每收到一笔 200 元回款至 B 账户 → 记 `转账 200（应收款项 -> B账户）`。收回款不计收入，未收回余款自动留在 `应收款项` 资产余额中追踪。
     - **差旅/公司报销（M 笔垫付发票对 N 笔报销回款 —— 多对多）**：全额报销垫付单直接记 `转账: 付款卡 -> 应收款项`（项目/备注标待报销，个人支出为 0）；报销款到账记 `转账: 应收款项 -> 工资卡`（若有超额补贴差额再拆 1 条 `其他收入-报销`）。利用 `应收款项` 账户池天然解耦跨月多张发票与合并打款的 M:N 关系。
     - **借款与还款**：借入记 `转账: 应付款项 -> 收款账户`，归还记 `转账: 付款账户 -> 应付款项`。
   - **安全护栏**：个人转账绝不按金额相近自动冲销消费！仅由 Python + AI 识别备注关键词或时间邻近候选，**必须经本人确认且通过 Python 分摊守恒式校验**后才执行拆分。
6. **Step 6 — 分类匹配、AI 疑难会诊与导出门禁**
   - 依次走 `硬规则 -> learned_rules -> 通用关键词 -> 子分类字面量`；仅剩余未决项导出脱敏 `pending.json` 由宿主 Agent 生成建议并请用户集中拍板。

### 5.3 已同步到随手记之后的跨期退款与修正方案

当某笔退款对应的原单已处于 `IMPORTED` 或 `HISTORICAL_PRE_CUTOFF`（如 5 月初退回 4 月已平账订单）时，绝不重导历史整月：
- **小额跨期退款（默认 `< 100 元`，可配置）**：自动生成当月 `收入`（`其他收入 -> 退款`，退回至实际收款卡或 `余额宝`，备注关联原单日期与商户），随当月 Excel 导入，零人工改旧账成本，账户余额精确对齐。
- **大额跨期退款（`>= 100 元`）**：在当月《核对卡》中单独弹出二选一：① **推荐（防年度收支虚高）**：提示用户在随手记网页花 15 秒将原单金额改小/删除，本地标记 `MANUAL_ADJUSTED` 不导出；② **省事模式**：一键转为当月 `其他收入 -> 退款` 导出。

### 5.4 最简高可靠核对法：账户期末余额恒等式

放弃脆弱的网页逐行爬虫比对，每个月度批次导出时由 Python 自动计算并打印**《账户余额核对表》**：
$$\text{随手记导入前账户余额} + \text{本批收入} - \text{本批支出} + \text{本批净转入} \stackrel{?}{=} \text{银行账单期末真实余额}$$
只要储蓄卡期末余额与 PDF 末行余额一致、信用卡负债与账单本期应还一致、微信/余额宝与钱包实际余额一致，即从会计恒等式上 100% 证明无漏记、无重记、无方向反转。

---

## 六、分阶段实施计划与验收标准（精简为 4 个高内聚阶段）

### 阶段 1：修复 11 源无损解析与建立 SQLite 数据底座
- **交付内容**：
  - 建立 `data/sui_ledger.db`（6 张核心表）与 `src/ledger.py`、`src/cli.py`。
  - 修复现有解析器全部 P0 缺陷（千分位逗号、中信坐标聚类防串行、支付宝动态表头与 `不计收支` 退款订单号提取、微信退款状态与零钱通提现、招行跨年），剥离单文件内删行逻辑。
  - 新增/扩展招行储蓄卡 PDF、工行储蓄卡 PDF（内存密码解锁 + 水印过滤）、建行储蓄卡 9 列 XLS；补齐 `pyzipper`（及按需 `xlwt`）依赖；修正 `run_conversion.py` 宿主优先寻根。
- **验收标准**：
  - 本地已有全部样本（含 `待适配/` 3 份文件与 `历史账单/` 重叠样本）全部解析入库；5 张储蓄卡逐笔相邻余额连续性校验 100% 通过；信用卡交易行数与 PDF 双日期行 100% 对齐（零静默漏行）。
  - 同一批文件及改名副本、重叠区间旧账单重复执行 `ingest`，第二次新增 `raw_records` 严格为 **0**。

### 阶段 2：全局六步对账引擎、AI 协同接口与最新模板导出门禁
- **交付内容**：
  - 实现 `src/reconcile.py`、`src/classifier.py`，完成跨渠道富化、`covered_through_date` 未出账顺延、四向内部转账、订单号+规则退款净额链、亲属卡/小荷包策略、`应收款项/应付款项` 分摊守恒。
  - 升级 `excel_generator.py` 对齐最新 `input/template.xls`（`一级分类/二级分类`、合法账户/分类白名单门禁）及《月度核对卡》生成器。
- **验收标准**：
  - 单元测试覆盖：同日同额两笔真实消费保留两笔；`1000 - 200 - 100` 多次部分退款导出单笔 `700` 净支出；`800` 元 4 人 AA（收回 2 人共 `400`）准确生成 `200` 支出 + `600` 转入应收 + 两笔 `200` 应收转回且 `应收款项` 余 `200`；钱包提现回储蓄卡生成唯一转账而非假收入；非法账户（`"支付宝"`、`"信用卡"`）与同名账户互转 100% 被门禁拦截。
  - 将本地 2–12 月已就绪账单一次性灌入跑通全局对账，每条 `raw_records` 均有明确 `reconcile_disposition`（`UNPROCESSED == 0`）。

### 阶段 3：QQ 邮箱补齐缺口、5 月试点导入随手记闭环与 6–12 月切片补账
- **交付内容**：
  - 激活核验 `qq-email` MCP 附件下载能力（`scan_limit=3000`），补齐 5–11 月招行信用卡及 5–12 月建行信用卡账单并入库重跑全局对账。
  - 核实随手记目标账本、`2026-05-01` 平账覆盖边界与 `2026-12` 已记手工流水，用 3 行极小样本实测网页对 `.xlsx/.xls` 与日期格式的兼容性。
  - 先导出 **2026 年 5 月** 预览与疑难确认单 → 本人集中确认（同时沉淀首批发卡/商户学习规则）→ 导入随手记并核对账户余额 → `confirm-batch` 冻结；随后按同样标准依次完成 6–12 月切片导入（12 月明确标注各信用卡实际出账截止日）。
- **验收标准**：
  - 5–12 月各储蓄卡及钱包在随手记中的期末余额与真实账单期末余额吻合（或差额 100% 可由明确的未出账信用卡区间解释）；重跑任意已 `IMPORTED` 月份，新增待导出记录为 **0**。

### 阶段 4：固化日常月度半自动工作流与 Google Drive 加密备份
- **交付内容**：
  - 实现 `backup / restore`（SQLite 在线一致性快照 + `cryptography` AES-256-GCM 本地加密写入 Google Drive 同步目录，轮转保留 12 份），并在空目录完成一次端到端解密恢复演练。
  - 更新 `.claude/skills/sui-bill-converter/`（及 `.agents/skills/` 共享入口）、`README.md`、`AGENTS.md`、`CLAUDE.md`，固化每月“一句指令拉邮件+读 `input/` → 集中确认少量新疑难项 → 上传 Excel 并核对余额确认”的 5 分钟极简闭环；按用户意愿可选配置每月固定日期（如 25 日/月末）的账单缺口检查提醒。
- **验收标准**：
  - 空目录从加密包恢复后，原始记录数、已学习规则数、已导入批次状态与原库 100% 一致；无网络或 MCP 离线时本地记账对账主流程仍可独立运行。

---

## 七、与 Codex 原方案的关键差异对比及待您拍板的事项

### 7.1 核心方案差异对照表

| 维度 | Codex 原方案 (`2026-12-29-sui-automation.md`) | Antigravity 推荐方案 | 调整理由 |
|---|---|---|---|
| **首次 5–12 月补账策略** | 倾向先单做 5 月试算，再逐月推进 6–12 月，跨月后到信息做修正清单 | **全量账单先一次性入库做 5–12 月全局对账，再按月切片（5 月→12 月）分批审核导入** | 一次性全局对账可让 5–11 月之间的跨月退款、还款、报销在导入前直接净额闭合，消除 90% 的历史账修正工作！ |
| **支付宝/微信走银行卡处理** | 保留扣款端，**缺扣款端时一律标记待核对**，未考虑组合支付差额 | **银行账单为金额唯一权威，钱包行仅作富化层**；引入 `covered_through_date` 自动顺延未出账消费，兼容 `&红包/立减` 差额 | 避免每月信用卡未出账区间（上百笔正常消费）与 9 笔组合立减支付触发海量误报。 |
| **真实解析与对账盲区** | 漏掉支付宝 `不计收支` 吞掉全部 189 笔退款、PDF 千分位逗号丢大额单、微信银行卡退款与提现/买理财假收支 | 全部纳入阶段 1–2 必修复项，并用支付宝 `<父单号>_<序号>` 外键直连部分/多次退款，补齐四向内部转账 | 实测真实数据证明这些缺陷正在直接造成漏大额支出与虚增假收入。 |
| **中信 PDF 折行修复** | 文本行层面合并折行描述，限制在同一记录内 | **`pdfplumber.extract_words()` 按双日期行 Y 坐标带物理聚类** | 纯文本行合并无法区分“上一笔跨行后缀”与“下一笔跨行前缀”，坐标聚类从根源杜绝串行污染。 |
| **储蓄卡跨文件防重** | 无单号时泛泛比较日期、金额、摘要、余额重叠区间 | **直接将 `balance_after_cents` 纳入储蓄卡行级唯一指纹**，信用卡引入账期内 `#occurrence_seq` | 一行唯一索引即可同时实现“重叠文件 100% 幂等去重”与“同日同额多笔真实消费 100% 保留”。 |
| **随手记网页导入状态机** | 设计 6 态（`已准备/待确认/提交中/已核对/部分成功/结果未知`）及超时补传测试 | **简化为 `EXPORTED / IMPORTED` 两态 + 账户期末余额恒等式核对** | 个人每月 1 次 Excel 导入无需分布式事务状态机；余额恒等式核对比爬网页逐行比对稳健百倍。 |
| **Google Drive 备份恢复** | 设计异机版本分支比较与“双分支自动停写锁” | **SQLite 在线快照 + 本地 AES-256-GCM 加密轮转 12 份 + 恢复时间提示** | 符合个人单人使用实际，砍掉假想并发脑裂复杂度，直接复用已安装的 `cryptography`。 |
| **AI 接入与双工具共享** | 未明确双 Agent 共享机制，且保留 `run_conversion.py` 包内快照优先的反直觉逻辑 | **统一 `src.cli` + 脱敏 `pending.json` 交宿主会话推理（零 API 费）+ `learned_rules` 沉淀 + 宿主 `src/` 优先** | 充分利用您现有的 Gemini Ultra 与 ChatGPT Pro 会员，越用人工确认越少，双端无缝切换。 |

### 7.2 进入开发前建议您拍板的 4 个小问题

1. **支付宝“小荷包”（如旅行小荷包，共 35 笔记录）的记账口径**：
   - 您倾向于**模式 A（推荐，整笔旅行专项）**：从余额宝转入小荷包记为 `休闲娱乐-旅游度假` 支出，结束时提现回宁波银行冲减该支出（不记收入），小荷包内部每笔餐饮/交通明细存 SQLite 备查但不重复导入随手记；还是**模式 B（穿透式明细）**：转入/提现均视为内部转账，按小荷包内每笔餐饮/酒店/交通明细逐条导入随手记？
2. **建行信用卡 5–12 月账单获取方式**：
   - 若 QQ 邮箱中的建行信用卡 HTML 正文出现明细截断或与总额不符，您是否方便从建行 App 补导 PDF 账单放入 `input/`？（建议正文仅在总额 100% 吻合时采用）。
3. **已导入历史账后的“跨期退款”免打扰阈值**：
   - 对于原消费在 `2026-05-01` 平账之前（或未来已导入月份）的跨期退款，设置 **`100 元`** 作为分界线（`< 100 元` 自动记入 `其他收入-退款` 随当月导入；`>= 100 元` 提示您选择改原单或记退款收入）是否符合您的习惯？
4. **Skill 外部独立平台兼容包（`.claude/skills/.../engine/` 快照副本）是否仍需保留**：
   - 如果该仓库目前仅在您自己的电脑上供 Antigravity 与 Codex/Claude 本地使用，我们可以直接移除包内重复的 `engine/` 快照副本与阻断式同步 hook，彻底消除双份代码维护成本；若您仍需打包上传到其他无仓库的云端 Agent 平台，我们则保留同步脚本并修复 `run_conversion.py` 为本地 `src/` 优先。
