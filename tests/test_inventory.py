"""
清单扫描与文件范围控制单元测试（纯虚构数据）
"""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, ".agents", "skills", "sui-bill-converter", "scripts"))

from inventory import scan_inventory


class TestInventory(unittest.TestCase):
    def test_exclusions_duplicates_conflicts_and_corrupted(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. 排除项：template.xls、压缩包、旧输出、临时文件
            with open(os.path.join(tmp, "template.xls"), "wb") as f:
                f.write(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1dummy")
            os.makedirs(os.path.join(tmp, "原始压缩包"))
            with open(os.path.join(tmp, "原始压缩包", "招商银行储蓄卡(202601).zip"), "wb") as f:
                f.write(b"PK\x03\x04zipdata")
            with open(os.path.join(tmp, "农行_随手记.xlsx"), "wb") as f:
                f.write(b"PK\x03\x04oldout")
            with open(os.path.join(tmp, "merged_账单.xlsx"), "wb") as f:
                f.write(b"PK\x03\x04merged")
            with open(os.path.join(tmp, "~$temp.xlsx"), "wb") as f:
                f.write(b"temp")

            # 2. 同内容改名两份
            content_a = b"%PDF-1.4\n%same-content-abc"
            with open(os.path.join(tmp, "浦发信用卡(202605).pdf"), "wb") as f:
                f.write(content_a)
            with open(os.path.join(tmp, "浦发信用卡(202605)-副本.pdf"), "wb") as f:
                f.write(content_a)

            # 3. 同名不同内容两份（主目录 + 历史账单）
            os.makedirs(os.path.join(tmp, "历史账单"))
            with open(os.path.join(tmp, "招商信用卡(202604).pdf"), "wb") as f:
                f.write(b"%PDF-1.4\n%version-1")
            with open(os.path.join(tmp, "历史账单", "招商信用卡(202604).pdf"), "wb") as f:
                f.write(b"%PDF-1.4\n%version-2")

            # 4. 损坏的 PDF
            with open(os.path.join(tmp, "农行储蓄卡(202605).pdf"), "wb") as f:
                f.write(b"NOT-A-PDF")

            # 5. 建行主目录 PDF + 原始邮件 .eml 备份
            with open(os.path.join(tmp, "建行信用卡(202605)-邮件整理版.pdf"), "wb") as f:
                f.write(b"%PDF-1.4\n%ccb-202605")
            os.makedirs(os.path.join(tmp, "原始邮件", "建行信用卡"))
            with open(os.path.join(tmp, "原始邮件", "建行信用卡", "建行信用卡(202605).eml"), "wb") as f:
                f.write(b"From: test@example.com\r\nSubject: CCB\r\n\r\n<html></html>")

            inv = scan_inventory(tmp)
            by_rel = {it.rel_path.replace("\\", "/"): it for it in inv.items}

            self.assertEqual(by_rel["template.xls"].status, "excluded")
            self.assertEqual(by_rel["原始压缩包/招商银行储蓄卡(202601).zip"].status, "excluded")
            self.assertEqual(by_rel["农行_随手记.xlsx"].status, "excluded")
            self.assertEqual(by_rel["merged_账单.xlsx"].status, "excluded")

            # 同内容改名仅一份 active
            p_orig = by_rel["浦发信用卡(202605).pdf"]
            p_copy = by_rel["浦发信用卡(202605)-副本.pdf"]
            self.assertEqual(p_orig.status, "active")
            self.assertEqual(p_copy.status, "duplicate_content")

            # 同名不同内容两份均保留为 active 且有告警
            self.assertEqual(by_rel["招商信用卡(202604).pdf"].status, "active")
            self.assertEqual(by_rel["历史账单/招商信用卡(202604).pdf"].status, "active")
            self.assertTrue(any("同名不同内容冲突" in w for w in inv.warnings))

            # 损坏 PDF
            self.assertEqual(by_rel["农行储蓄卡(202605).pdf"].status, "corrupted")
            self.assertTrue(any("损坏文件" in w for w in inv.warnings))

            # 已有同账期 PDF 的 .eml 归档跳过
            self.assertEqual(
                by_rel["原始邮件/建行信用卡/建行信用卡(202605).eml"].status,
                "archived_mail_backup",
            )


if __name__ == "__main__":
    unittest.main()
