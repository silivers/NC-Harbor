#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SC（下行）消息构造的唯一实现。

原先 ``domain_handlers._build_sc`` 与 ``lottery_handler._build_sc`` 各一份、
逐字相同（2026-11-13 重复扫描相似度 1.00）。两份同样的代码不是风格问题：
proto 导出方式一变（``ignore_unknown_fields`` 的取舍、enum 整数化、必填/可选
判定），必然只改到其中一处，另一处静默按老规则构造 —— 症状是某条命令回
0B 空包，而服务端一行报错都没有。

**职责边界**：只做「按 proto 全名把 dict 填进去再序列化」这一件事。
需要读改写、多帧拼装、字段逐个赋值的场景仍由调用方自己构造
（不要为了复用把参数堆成配置对象，那是另一种屎）。
"""
from __future__ import annotations

from google.protobuf import json_format

from nc_registry import REG


def build_sc(fq, fill_dict):
    """按 proto 全名构造 SC 字节；类不存在 / 填充失败 / 序列化失败均返回 None。

    传 ``None`` 表示「只构造空消息」；传 dict 则用 ``ParseDict`` 填充，
    未知字段忽略（proto 导出与客户端版本不完全一致时靠这个兜住）。
    """
    cls = REG.msg_class(fq)
    if cls is None:
        return None
    m = cls()
    if fill_dict:
        try:
            json_format.ParseDict(fill_dict, m, ignore_unknown_fields=True)
        except Exception:
            return None
    try:
        return m.SerializeToString()
    except Exception:
        return None
