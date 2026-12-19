# -*- coding: utf-8 -*-
"""U校园 5.0 并发计时上报农场。

双通道 Socket.IO 上报机制：
    1. unipusio（使用 x-annotator-auth-token）：发送 ["start", {...}] 累计节点学习时长
    2. unipusiopoint（使用 SSO jwt）：发送 ["kick-v2", {...}] 上报课程页活跃心跳
"""
import json
import threading
import time

from config import CONTENT_PAGE, POINT_URL, UCLOUD, WS_NAMESPACE, WS_QUERY, WS_URL
from socketio_client import SioClient, SioError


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
        try:
            if self.sock is None:
                self.sock = self._connect(
                    WS_URL.format(uuid=self.c.openid, token=self.c.annotator),
                    self.c.annotator,
                )
            if self.point is None and self.c.jwt:
                self.point = self._connect(
                    POINT_URL.format(uuid=self.c.openid, token=self.c.jwt),
                    self.c.jwt,
                )
            return True
        except Exception as e:
            self.log("连接失败: %s" % str(e)[:120])
            self.drop()
            time.sleep(2)
            return False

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
        while not self.stop.is_set():
            if self.node_seconds and time.time() - started >= self.node_seconds:
                break
            if not self.ensure():
                return False
            try:
                for _ in range(self.burst):
                    ack = self.sock.emit("start", self.start_packet(node), want_ack=True, ack_timeout=10)
                    with self.stats["lock"]:
                        self.stats["packets"] += 1
                        blob = json.dumps(ack, ensure_ascii=False) if ack is not None else ""
                        if ack is None:
                            self.stats["timeouts"] += 1
                        elif '"code":0' in blob.replace(" ", "") or "ok" in blob:
                            self.stats["acks"] += 1
                        else:
                            self.stats["fails"] += 1
                    if self.burst > 1:
                        time.sleep(0.15)

                if self.point is not None:
                    try:
                        self.point.emit("kick-v2", self.kick_packet(), want_ack=False)
                    except Exception:
                        try:
                            self.point.close()
                        except Exception:
                            pass
                        self.point = None
            except SioError as e:
                self.log("socket 断开: %s，重连后继续该节点" % str(e)[:80])
                self.drop()
                time.sleep(1.5)
                continue

            end = time.time() + self.interval
            while time.time() < end and not self.stop.is_set():
                time.sleep(0.2)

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
                time.sleep(1.5)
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
                time.sleep(10)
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
                if duration and time.time() - t0 > duration:
                    break
                if not any(w.is_alive() for w in self.workers):
                    break
        except KeyboardInterrupt:
            pass
        self.stop.set()
        for w in self.workers:
            w.join(timeout=5)
        return self.stats
