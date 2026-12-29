# 招商银行储蓄卡（PDF）

- 解析器：`CMBDebitParser`（`scripts/parsers/cmb_debit_parser.py`）
- 匹配规则：`(?:招行|招商|招商银行)储蓄卡.*\.pdf$`
- 特点：
  - 支持带千分位逗号金额与逐笔连续余额校验。
  - 保留「朝朝宝转入/朝朝宝转出」原始行以保证余额连续性校验通过；在对账阶段统一归为 `IGNORED_INTERNAL_SWEEP`，不计入收支。
