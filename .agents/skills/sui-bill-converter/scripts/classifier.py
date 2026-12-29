"""
统一确定性分类器与账户/分类白名单校验模块（V2.1）
严格以 config/accounts.json、category_mapping.json、category_mapping_income.json 为权威白名单。
"""
import json
import os
import re
import sqlite3
from typing import Dict, List, Optional, Tuple


class Classifier:
    """
    优先级：
    1) 账户与业务硬规则 ('RULE')
    2) SQLite learned_rules ('LEARNED_RULE')
    3) 通用高频商户规则 ('RULE')
    4) 二级分类字面量包含匹配 ('SUBCAT_MATCH')
    5) 默认兜底 ('FALLBACK')
    """

    GIFT_KEYWORDS = ("礼金", "满月", "生日", "出生", "结婚", "份子", "送节", "过节", "端午", "升学")

    def __init__(self, conn: Optional[sqlite3.Connection] = None, config_dir: Optional[str] = None):
        if config_dir is None:
            config_dir = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "config",
            )
        self.config_dir = config_dir
        self.accounts: set[str] = self._load_accounts()
        self.expense_map: Dict[str, List[str]] = self._load_json("category_mapping.json")
        self.income_map: Dict[str, List[str]] = self._load_json("category_mapping_income.json")
        self.learned_rules: List[dict] = []
        if conn is not None:
            self.load_learned_rules(conn)

    def _load_json(self, filename: str) -> dict:
        path = os.path.join(self.config_dir, filename)
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _load_accounts(self) -> set[str]:
        data = self._load_json("accounts.json")
        return {item["name"] for item in data.get("accounts", [])}

    def load_learned_rules(self, conn: sqlite3.Connection) -> None:
        cur = conn.execute(
            """
            SELECT id, match_field, pattern, direction, account_filter,
                   action_type, category_l1, category_l2, target_account
            FROM learned_rules
            WHERE active = 1
            ORDER BY
                CASE match_field
                    WHEN 'counterparty_exact' THEN 1
                    WHEN 'counterparty_contains' THEN 2
                    ELSE 3
                END,
                id ASC
            """
        )
        cols = [d[0] for d in cur.description]
        self.learned_rules = [dict(zip(cols, r)) for r in cur.fetchall()]

    def is_valid_account(self, account_name: str) -> bool:
        return bool(account_name) and account_name in self.accounts

    def is_valid_category(self, entry_type: str, l1: Optional[str], l2: Optional[str]) -> bool:
        if entry_type == "转账":
            return True
        if not l1 or not l2 or l1 == l2:
            return False
        mapping = self.income_map if entry_type == "收入" else self.expense_map
        return l1 in mapping and l2 in mapping[l1]

    def _match_learned_exact(self, counterparty: str, account_name: str, is_income: bool) -> Optional[Tuple[str, str]]:
        """仅匹配用户明确批准的精确商户规则（counterparty_exact）。"""
        direction = "IN" if is_income else "OUT"
        cp_lower = counterparty.strip().lower()
        if not cp_lower:
            return None
        for rule in self.learned_rules:
            if rule["direction"] != direction or rule["action_type"] != "CLASSIFY":
                continue
            if rule["match_field"] != "counterparty_exact":
                continue
            acct_f = rule.get("account_filter")
            if acct_f and acct_f != account_name:
                continue
            pat = (rule.get("pattern") or "").strip().lower()
            if pat and cp_lower == pat:
                l1, l2 = rule.get("category_l1"), rule.get("category_l2")
                entry_type = "收入" if is_income else "支出"
                if self.is_valid_category(entry_type, l1, l2):
                    return l1, l2
        return None

    def _match_learned(self, text: str, counterparty: str, account_name: str, is_income: bool) -> Optional[Tuple[str, str]]:
        direction = "IN" if is_income else "OUT"
        cp_lower = counterparty.strip().lower()
        for rule in self.learned_rules:
            if rule["direction"] != direction:
                continue
            if rule["action_type"] != "CLASSIFY":
                continue
            acct_f = rule.get("account_filter")
            if acct_f and acct_f != account_name:
                continue
            pat = (rule.get("pattern") or "").strip()
            if not pat:
                continue
            mf = rule["match_field"]
            matched = False
            if mf == "counterparty_exact":
                matched = cp_lower == pat.lower()
            elif mf == "counterparty_contains":
                matched = pat.lower() in cp_lower or pat.lower() in text
            elif mf == "desc_regex":
                try:
                    matched = re.search(pat, text, re.IGNORECASE) is not None
                except re.error:
                    matched = False
            if matched:
                l1, l2 = rule.get("category_l1"), rule.get("category_l2")
                entry_type = "收入" if is_income else "支出"
                if self.is_valid_category(entry_type, l1, l2):
                    return l1, l2
        return None

    def _apply_hard_rules(self, text: str, summary: str, institution: str, is_income: bool) -> Optional[Tuple[str, str]]:
        if is_income:
            if any(k in text for k in ("工资", "代发", "薪")):
                return "职业收入", "工资收入"
            if "公积金" in text or "gjj" in text:
                return "职业收入", "公积金转出"
            if any(k in text for k in ("利息", "结息")):
                return "职业收入", "利息收入"
            if "股权" in text:
                return "职业收入", "投资收入"
            if "余额宝" in text and any(k in text for k in ("收益", "收入")):
                return "职业收入", "余额宝收入"
            if any(k in text for k in ("理赔", "报销", "差旅费", "平安健康")):
                return "其他收入", "报销"
            if (
                any(k in text for k in ("返现", "立返金", "笔笔返", "立减", "分润金", "现金奖励", "支付券"))
                and not any(k in text for k in ("退回", "退款", "取消"))
            ):
                return "其他收入", "抢红包"
            if "张颖" in text or "小张" in text:
                return "张颖转入", "其他"
            if any(k in text for k in self.GIFT_KEYWORDS):
                return "其他收入", "礼金收入"
            if any(k in text for k in ("闲鱼", "极氪积分", "极氪极分", "卖二手")):
                return "其他收入", "卖二手回血"
            if "红包" in text:
                return "其他收入", "抢红包"
            if "转账" in text:
                return "其他收入", "意外来钱"
            if "退款" in text or "退还" in text:
                return "其他收入", "退款"
            return None

        # 支出硬规则
        if "39602057400003997" in text or any(k in text for k in ("贷款", "按揭", "房贷", "个贷交易")):
            return "金融保险", "按揭还款"
        if "公积金" in text or "gjj" in text:
            if "住房公积金" in text and ("代扣" in text or "还款" in text):
                return "金融保险", "按揭还款"
            return "居家物业", "五险一金"
        if "手续费" in text:
            return "金融保险", "银行手续"
        if any(k in text for k in ("短信费", "话费", "手机充值")):
            return "交流通讯", "手机费"
        if any(k in text for k in ("电费", "水费", "燃气", "煤气")):
            return "居家物业", "水电煤气"
        if "物业" in text:
            return "居家物业", "物业管理"
        if (
            summary in ("跨行转出", "转出", "转账", "汇出", "转支", "扫二维码付款")
            and any(k in text for k in self.GIFT_KEYWORDS)
        ):
            return "人情往来", "送礼请客"
        return None

    def _apply_merchant_rules(self, text: str, institution: str, is_income: bool, counterparty: str = "") -> Optional[Tuple[str, str]]:
        if is_income:
            return None
        cp_clean = (counterparty or "").strip()
        # 家庭与亲属支出（优先于宽泛词）
        if "施华芬" in text or cp_clean == "妈 (施华芬)":
            return "人情往来", "孝敬家长"
        if cp_clean == "张颖" or "亲情卡" in text or "亲属卡" in text:
            return "其他杂项", "张颖支出"
        # AI / 软件订阅（优先于餐饮关键词，防止 "codex pro套餐" 误命中 "餐"）
        if any(k in text for k in (
            "ai订阅", "codex", "gemini", "claude", "chatgpt", "deepseek", "深度求索", "智谱",
        )):
            return "休闲娱乐", "会员"
        # 餐饮（水果类优先于宽泛外卖/闪购词）
        if any(k in text for k in ("榴莲", "水果", "果园", "鲜果", "果业")):
            return "食品酒水", "水果零食"
        has_meal_word = any(k in text for k in (
            "拉扎斯", "饿了么", "美团", "三快", "肯德基", "麦当劳", "kfc",
            "瑞幸", "manner", "coffee", "咖啡", "盒马", "叮咚", "买菜",
            "外卖", "食堂", "餐饮", "餐厅", "餐馆", "快餐", "早餐", "午餐", "晚餐", "夜宵", "食品",
        ))
        has_food_combo = "套餐" in text and not any(k in text for k in ("ai", "软件", "云", "流量", "话费", "宽带", "会员", "pro", "plus"))
        if has_meal_word or has_food_combo:
            return "食品酒水", "早午晚餐"
        if any(k in text for k in ("茶业", "茶叶", "烟酒")):
            return "食品酒水", "烟酒茶"
        # 居家与公用事业
        if any(k in text for k in ("网上国网", "供电公司", "电力", "水务", "自来水", "天然气", "公用事业缴费")):
            return "居家物业", "水电煤气"
        if any(k in text for k in ("洗衣机维修", "家电维修", "美的售后")):
            return "居家物业", "维修保养"
        # 交通
        if "停车" in text or "车位" in text:
            return "行车交通", "停车费"
        if any(k in text for k in ("加油", "石化", "石油")):
            return "行车交通", "油费"
        if "高速" in text or re.search(r"\betc\b", text):
            return "行车交通", "高速费"
        if "洗车" in text:
            return "行车交通", "洗车费"
        if any(k in text for k in ("轮胎", "养车", "汽修", "汽车销售服务", "汽车", "车用")):
            return "行车交通", "私家车费用"
        if any(k in text for k in ("12306", "中铁", "铁路", "地铁", "公交")):
            return "行车交通", "公共交通"
        if any(k in text for k in ("滴滴", "高德", "打车", "出行")):
            return "行车交通", "打车租车"
        # 医疗（含社区卫生服务中心、妇儿医院与常见药品）
        if any(k in text for k in ("药房", "药店", "大药房", "维生素")) or re.search(r"片\s+\d+", text) or "片 " in text:
            return "医疗保健", "药品费"
        if any(k in text for k in ("医院", "诊所", "妇幼", "妇女儿童医院", "卫生院", "卫生服务中心", "就医", "门诊")):
            return "医疗保健", "治疗费"
        # 购物与居家
        if any(k in text for k in ("超市", "山姆", "沃尔玛", "大润发", "联华")):
            return "居家物业", "超市"
        if any(k in text for k in ("淘宝", "天猫", "京东", "拼多多", "小红书", "母婴", "babycare", "童心")):
            return "居家物业", "日常用品"
        # 服饰珠宝
        if any(k in text for k in ("老凤祥", "银楼", "黄金", "珠宝")):
            return "衣服饰品", "化妆饰品"
        # 娱乐、旅游与学习
        if any(k in text for k in ("去哪儿", "携程", "酒店", "宾馆", "民宿")):
            return "休闲娱乐", "旅游度假"
        if any(k in text for k in ("云服务器", "云主机", "阿里云", "腾讯云")):
            return "学习进修", "云主机"
        if any(k in text for k in ("会员", "vip", "订阅")):
            return "休闲娱乐", "会员"
        # 钱包红包支出
        if institution in ("wechat", "alipay") and "红包" in text:
            return "人情往来", "送礼请客"
        return None

    def classify(self, event: dict, is_income: bool) -> Tuple[str, str, str]:
        """
        返回 (category_l1, category_l2, source)。
        source: 'RULE' | 'LEARNED_RULE' | 'SUBCAT_MATCH' | 'FALLBACK'
        """
        summary = (event.get("raw_category") or "").strip()
        cp = (event.get("counterparty") or "").strip()
        desc = (event.get("product_desc") or "").strip()
        institution = (event.get("institution") or "").strip()
        account_name = (event.get("account_name") or "").strip()

        # 合并富化后的钱包文本（若有）
        enriched_desc = (event.get("_enriched_desc") or "").strip()
        text = " ".join(p for p in (summary, cp, desc, enriched_desc) if p).lower()

        # 精确商户的用户学习规则优先于宽泛关键词硬规则（仅系统级硬规则除外）
        exact_learned = self._match_learned_exact(cp, account_name, is_income)
        if exact_learned:
            return exact_learned[0], exact_learned[1], "LEARNED_RULE"

        hard = self._apply_hard_rules(text, summary, institution, is_income)
        if hard:
            return hard[0], hard[1], "RULE"

        learned = self._match_learned(text, cp, account_name, is_income)
        if learned:
            return learned[0], learned[1], "LEARNED_RULE"

        merch = self._apply_merchant_rules(text, institution, is_income, counterparty=cp)
        if merch:
            return merch[0], merch[1], "RULE"

        mapping = self.income_map if is_income else self.expense_map
        for l1, subcats in mapping.items():
            for l2 in subcats:
                if l2 in ("其他", "其他支出", "其他导入"):
                    continue
                if l1 != l2 and l2.lower() in text:
                    return l1, l2, "SUBCAT_MATCH"

        if is_income:
            return "其他收入", "意外来钱", "FALLBACK"
        return "其他杂项", "其他支出", "FALLBACK"
