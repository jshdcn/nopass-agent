#!/usr/bin/env python3
"""接入层报文去重：按渠道自己的报文标识判重，不上交编排层。

各适配器进程各自持有一份内存表；断线重连、上游超时重试把同一条消息
再推一遍时，拦下重复回调。标识用哪个字段由适配器决定（钉钉 msgId、
企微 body.msgid、飞书 message_id），本模块不认识任何渠道报文结构。

性能：单次判断就是一次 dict 查表 + 写入，无 IO、无协程切换；锁只在
多线程适配器（飞书）显式传入时才加，单线程事件循环的适配器不传锁，
不付锁开销。
"""
import threading
import time

DEFAULT_TTL = 600      # 去重表条目存活秒数
DEFAULT_LIMIT = 1024   # 未过期条目上限，超限只清过期项


class RecentSeen:
    """报文标识去重表。

    lock 为 None 时假定调用方串行（asyncio 单线程事件循环），不加锁；
    多线程适配器传入一把 threading.Lock，检查与写入在临界区内完成。
    """

    def __init__(self, ttl=DEFAULT_TTL, limit=DEFAULT_LIMIT, lock=None):
        self._seen = {}
        self._ttl = ttl
        self._limit = limit
        self._lock = lock

    def first_seen(self, key):
        """首次见到返回 True，重复投递返回 False；空标识一律放行。"""
        if not key:
            return True
        now = time.time()
        if self._lock is not None:
            with self._lock:
                return self._check(key, now)
        return self._check(key, now)

    def _check(self, key, now):
        if len(self._seen) > self._limit:
            for k, ts in list(self._seen.items()):
                if now - ts > self._ttl:
                    self._seen.pop(k, None)
        if key in self._seen and now - self._seen[key] < self._ttl:
            return False
        self._seen[key] = now
        return True


def make_seen(lock=None, ttl=DEFAULT_TTL, limit=DEFAULT_LIMIT):
    """造一份去重表；适配器按进程单例持有即可。"""
    return RecentSeen(ttl=ttl, limit=limit, lock=lock)
