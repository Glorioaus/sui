"""
银行解析器模块
"""
from .ccb_credit_parser import CCBCreditParser
from .ccb_debit_parser import CCBDebitParser
from .abc_parser import ABCParser
from .boc_parser import BOCParser
from .citic_parser import CITICParser
from .cmb_parser import CMBParser
from .cmb_debit_parser import CMBDebitParser
from .icbc_debit_parser import ICBCDebitParser
from .spdb_parser import SPDBParser
from .wechat_parser import WeChatParser
from .alipay_parser import AlipayParser

__all__ = [
    "CCBCreditParser",
    "CCBDebitParser",
    "ABCParser",
    "BOCParser",
    "CITICParser",
    "CMBParser",
    "CMBDebitParser",
    "ICBCDebitParser",
    "SPDBParser",
    "WeChatParser",
    "AlipayParser",
]
