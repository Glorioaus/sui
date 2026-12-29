# 解析器扩展指南

## 新增解析器

1. 在 `.agents/skills/sui-bill-converter/scripts/parsers/` 中参考最接近的已有解析器。
2. 新建 snake_case 且以 `_parser.py` 结尾的文件，定义继承 `BaseParser` 的 CamelCase 解析器类。
3. **无损优先**：实现 `parse_raw(self, file_path: str, password: Optional[str] = None) -> RawStatement`：
   - 保留全部原始流水行（不做单内删除、退款对冲或跳过银行卡行），金额统一转整数“分”并保留 `raw_sign`；
   - 储蓄卡保留 `balance_after_cents` 并调用连续性校验；
   - 信用卡提取 `billing_period`、`period_start`、`period_end`、`tx_date` 与 `post_date`；
   - 加密文件缺少密码或密码错误时抛出 `StatementLockedError`（密码仅内存使用，严禁落盘）；
   - 仅保留卡号后四位（`extract_last4`），严禁写入完整卡号。
4. 在 `scripts/parsers/__init__.py` 导出新类，并在 `scripts/main.py` 的 `FILE_PATTERNS` 中注册（具体规则放在宽泛规则之前，如 `.*账单.*\.pdf$` 之前）。

## 测试要求

1. 在 `tests/` 下使用**纯虚构合成数据**新增解析单元测试（如涉及千分位、负数、跨年、加密锁与余额校验）。
2. 运行：

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
python .agents/skills/sui-bill-converter/scripts/cli.py inventory --input input
```

不要提交任何真实账单文件或生成输出。
