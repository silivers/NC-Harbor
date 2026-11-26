#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""确定性本地 PRNG —— 配置表驱动演算的随机源。

⚠️ 诚实声明：这是**本地替代随机源**，并非官方抽卡 RNG。
官方抽卡随机算法/种子规则未知且未破解；此处用 Python MT19937 以
(pool_id, draw_seq, account_seed) 为种子合成，保证同一账号同池连抽
结果在该会话内可复现，但**抽中概率分布与官方不同**。

用途：仅离线单机可玩，不宣称还原官方数值。
"""
import random


class SeededPRNG:
    """以整数种子初始化的可复现 PRNG 包装。"""

    def __init__(self, seed):
        # 强制转 int，避免 hash 不稳定
        self._r = random.Random(int(seed) & 0xFFFFFFFF)

    def random(self):
        return self._r.random()

    def randint(self, a, b):
        return self._r.randint(a, b)

    def choice(self, seq):
        return self._r.choice(seq)


def domain_seed(domain, key, seq=0, account_seed=0):
    """通用域种子：把「域标签 + 业务键 + 序号 + 账号种子」合成整数种子。

    与 lottery_seed 同源思想：同账号同键不同序号结果不同，换账号结果空间分离。
    domain 用字符串标签（如 "chip" / "sweep" / "explore" / "dorm"），
    稳定哈希后混合，避免不同域之间产生相同的种子序列。
    """
    d = 0
    for ch in str(domain):
        d = (d * 131 + ord(ch)) & 0xFFFFFFFF
    k = int(key) & 0xFFFFFF
    s = int(seq) & 0xFFFFF
    a = int(account_seed) & 0xFFFF
    return (d * 31) ^ (k * 1000003) ^ (s * 7919) ^ (a * 104729)


def lottery_seed(pool_id, draw_seq, account_seed=0):
    """把可复现因子合成一个整数种子。

    pool_id / draw_seq / account_seed 三者异或混合，保证：
      - 同账号(account_seed) 同池(pool_id) 的不同第 N 抽(draw_seq) 结果不同；
      - 换账号 / 换池 结果空间分离。
    """
    p = int(pool_id) & 0xFFFF
    d = int(draw_seq) & 0xFFFFF
    a = int(account_seed) & 0xFFFF
    return (p * 1000003) ^ (d * 7919) ^ (a * 104729)
