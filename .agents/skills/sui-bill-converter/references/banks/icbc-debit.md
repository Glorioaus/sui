# 工商银行储蓄卡（加密 PDF）

- 解析器：`ICBCDebitParser`（`scripts/parsers/icbc_debit_parser.py`）
- 匹配规则：`(?:工行|工商银行).*\.pdf$`
- 特点：
  - 仅在内存中通过密码解锁（缺密码抛出 `StatementLockedError`），严禁落盘密码。
  - 内置倾斜水印过滤（`strip_diagonal_watermarks`），防止水印字符干扰表格提取。
  - 逐笔连续余额校验，保留所有原始交易行入库后再进行全局对账。
