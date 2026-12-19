# -*- coding: utf-8 -*-
"""U校园 5.0 并发计时上报农场。

双通道 Socket.IO 上报机制：
    1. unipusio（使用 x-annotator-auth-token）：发送 ["start", {...}] 累计节点学习时长
    2. unipusiopoint（使用 SSO jwt）：发送 ["kick-v2", {...}] 上报课程页活跃心跳
"""
import json
import re
import threading
import time

from config import CONTENT_PAGE, POINT_URL, UCLOUD, WS_NAMESPACE, WS_QUERY, WS_URL
from socketio_client import SioClient, SioError


def _redact_url_tokens(text):
    """脱敏日志中可能包含的 URL token 参数。"""
    return re.sub(r"(token=)[^&\s\"']+", r"\1***", str(text))


def _is_ack_ok(ack):
    """结构化判断 Socket.IO ACK 是否成功，避免 'token' 等子串误命中 'ok'。"""
    if isinstance(ack, list):
        return any(_is_ack_ok(item) for item in ack)
    if isinstance(ack, dict):
        if "__error__" in ack:
            return False
        code = ack.get("code")
        if code == 0 or str(code) == "0":
            return True
        return str(ack.get("msg") or "").strip().lower() == "ok"
    if isinstance(ack, str):
        return ack.strip().lower() == "ok"
    return False


class TimerWorker(threading.Thread):
    """单个并发计时工作线程，独占两条 Socket.IO 长连接。"""

    def __init__(self, wid, client, nodes, cfg, stop, log, stats):
        threading.Thread.__init__(self, name="utimer-%d" % wid)
        self.daemon = True
        self.wid = wid
        self.c = client
        self.nodes = nodes or []
        self.cfg = cfg
        self.stop = stop
        self._log = log
        self.stats = stats
        self.sock = None
        self.point = None
        self._point_retry_at = 0.0
        self.interval = float(cfg.get("interval", 5))
        self.burst = max(1, int(cfg.get("burst", 2)))
        self.node_seconds = float(cfg.get("node_seconds", 300))
        self.verify_ssl = bool(cfg.get("verify_ssl", True))
        self.detail_url = "%s/app/cmgt/resource-detail/%s" % (
            UCLOUD,
            (client.course or {}).get("resource_row_id", ""),
        )

    def log(self, m):
        self._log("[W%03d] %s" % (self.wid, m))

    def _connect(self, url, token, timeout=20):
        """建立 Socket.IO 连接并使用显式传入的 token 加入房间。"""
        c = SioClient(url, WS_NAMESPACE, timeout=timeout, verify_ssl=self.verify_ssl)
        c.connect()
        c.join(WS_QUERY.format(uuid=self.c.openid, token=token))
        return c

    def ensure(self):
        if not self.c.annotator:
            self.log("缺少 annotator token，无法连接计时通道")
            return False
        if self.sock is None:
            try:
                self.sock = self._connect(
                    WS_URL.format(uuid=self.c.openid, token=self.c.annotator),
                    self.c.annotator,
                )
            except Exception as e:
                self.log("连接失败: %s" % _redact_url_tokens(e)[:120])
                if self.sock is not None:
                    try:
                        self.sock.close()
                    except Exception:
                        pass
                    self.sock = None
                self.stop.wait(2)
                return False
        if self.point is None and self.c.jwt and time.time() >= self._point_retry_at:
            try:
                self.point = self._connect(
                    POINT_URL.format(uuid=self.c.openid, token=self.c.jwt),
                    self.c.jwt,
                )
            except Exception as e:
                self.log("活跃通道连接失败（不影响主计时）: %s" % _redact_url_tokens(e)[:120])
                self.point = None
                self._point_retry_at = time.time() + 30.0
        return True

    def drop(self):
        for attr in ("sock", "point"):
            s = getattr(self, attr)
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
                setattr(self, attr, None)

    def start_packet(self, node):
        payload = {
            "client": "pc",
            "module": node["module"],
            "moduleGroup": self.c.course["instance_id"],
            "url": CONTENT_PAGE.format(
                tid=self.c.course["instance_id"],
                tag1=node["unit"],
                tag2=node["sec"],
                module=node["module"],
            ),
            "tag1": node["unit"],
            "tag2": node["sec"],
            "sendTimestamp": int(time.time() * 1000),
            "openId": self.c.openid,
        }
        return ["start", payload]

    def kick_packet(self):
        tag3 = json.dumps(
            {
                "roleType": "student",
                "ssoId": self.c.openid,
                "platform": "pc",
                "school": self.c.user.get("school") or 0,
                "appMiddle": "/app/cmgt",
                "application": "cmgt",
            },
            separators=(",", ":"),
        )
        return [
            "kick-v2",
            {
                "module": "cmgt",
                "moduleGroup": "h5",
                "client": "pc",
                "url": self.detail_url,
                "tag3": tag3,
                "appId": 116,
                "serviceId": "point",
                "sendTimestamp": int(time.time() * 1000),
                "openId": self.c.openid,
            },
        ]

    def play(self, node):
        started = time.time()
        sent_any = False
        while not self.stop.is_set():
            if self.node_seconds and time.time() - started >= self.node_seconds:
                break
            if not self.ensure():
                if sent_any:
                    with self.stats["lock"]:
                        self.stats["seconds"][node["module"]] = (
                            self.stats["seconds"].get(node["module"], 0) + (time.time() - started)
                        )
                return False
            try:
                for _ in range(self.burst):
                    if self.stop.is_set():
                        break
                    sent_any = True
                    ack = self.sock.emit("start", self.start_packet(node), want_ack=True, ack_timeout=10)
                    with self.stats["lock"]:
                        self.stats["packets"] += 1
                        if ack is None:
                            self.stats["timeouts"] += 1
                        elif _is_ack_ok(ack):
                            self.stats["acks"] += 1
                        else:
                            self.stats["fails"] += 1
                    if self.burst > 1:
                        self.stop.wait(0.15)

                if self.point is not None and not self.stop.is_set():
                    try:
                        self.point.emit("kick-v2", self.kick_packet(), want_ack=False)
                        self.point.drain(0.05)
                    except Exception:
                        try:
                            self.point.close()
                        except Exception:
                            pass
                        self.point = None
            except SioError as e:
                self.log("socket 断开: %s，重连后继续该节点" % _redact_url_tokens(e)[:80])
                self.drop()
                self.stop.wait(1.5)
                continue

            self.stop.wait(self.interval)

        if sent_any:
            with self.stats["lock"]:
                self.stats["seconds"][node["module"]] = (
                    self.stats["seconds"].get(node["module"], 0) + (time.time() - started)
                )
        return True

    def run(self):
        if not self.nodes:
            self.log("没有节点")
            return
        i = self.wid % len(self.nodes)
        while not self.stop.is_set():
            node = self.nodes[i % len(self.nodes)]
            ok = self.play(node)
            if ok:
                i += 1
            elif self.stop.is_set():
                break
            else:
                self.stop.wait(1.5)
        self.drop()


class TimerFarm(object):
    """多线程计时上报调度器，负责启动工作线程并周期输出汇总状态。"""

    def __init__(self, client, nodes, cfg, log):
        self.c = client
        self.nodes = nodes
        self.cfg = cfg
        self.log = log
        self.stop = threading.Event()
        self.stats = {
            "lock": threading.Lock(),
            "packets": 0,
            "acks": 0,
            "fails": 0,
            "timeouts": 0,
            "seconds": {},
        }
        self.workers = []

    def run(self, threads=8, duration=0):
        threads = max(1, int(threads or 1))
        for i in range(threads):
            self.workers.append(
                TimerWorker(i, self.c, self.nodes, self.cfg, self.stop, self.log, self.stats)
            )
        for w in self.workers:
            w.start()
        self.log("[timer] %d 条并发流水线启动，节点 %d 个" % (threads, len(self.nodes)))
        t0 = time.time()
        try:
            while True:
                if duration:
                    rem = duration - (time.time() - t0)
                    if rem <= 0:
                        break
                    wait = min(10.0, rem)
                else:
                    wait = 10.0
                time.sleep(wait)
                with self.stats["lock"]:
                    snap = "包%d 成功%d 失败%d 超时%d" % (
                        self.stats["packets"],
                        self.stats["acks"],
                        self.stats["fails"],
                        self.stats["timeouts"],
                    )
                    secs = sum(self.stats["seconds"].values())
                    covered = len(self.stats["seconds"])
                self.log("[timer] %s | 累计 %.1f 分钟 | 已覆盖 %d 节点" % (snap, secs / 60.0, covered))
                if duration and time.time() - t0 >= duration:
                    break
                if not any(w.is_alive() for w in self.workers):
                    break
        except KeyboardInterrupt:
            pass
        self.stop.set()
        for w in self.workers:
            w.join(timeout=5)
        return self.stats
