# -*- coding: utf-8 -*-
"""轻量级 Engine.IO v3 / Socket.IO v2 客户端（手写协议实现，不依赖 python-socketio）。

U校园计时与页面活跃上报均通过该通道发送：
    wss://ucontent.unipus.cn/unipusio/?uuid=...&token=...&EIO=3&transport=websocket
握手流程：
    1. 接收 Engine.IO OPEN 包（前缀 "0"），读取 sid / pingInterval / pingTimeout
    2. 发送 Socket.IO CONNECT 包加入命名空间：40/userActivities?uuid=...&token=...,
    3. 发送 EVENT 包：42/userActivities,<ack_id>["start", {...}]
    4. 接收 ACK 包：43/userActivities,<ack_id>[{...}]
"""
import json
import ssl
import time

import websocket

from config import UA


class SioError(Exception):
    """Socket.IO / Engine.IO 传输层异常。"""
    pass


def _build_sslopt(verify_ssl):
    """构造 websocket-client 的 sslopt 参数，默认启用证书校验。"""
    if not verify_ssl:
        return {"cert_reqs": ssl.CERT_NONE, "check_hostname": False}
    try:
        import certifi
        return {"ca_certs": certifi.where()}
    except ImportError:
        return None


class SioClient(object):
    """面向单个工作线程的同步 Engine.IO v3 / Socket.IO v2 客户端。"""

    def __init__(self, url, namespace="/userActivities", timeout=15.0,
                 log=None, verify_ssl=True):
        self.url = url
        self.ns = namespace
        self.timeout = timeout
        self.log = log or (lambda *a, **k: None)
        self.verify_ssl = verify_ssl
        self.ws = None
        self.sid = None
        self.ping_interval = 25.0
        self.ping_timeout = 60.0
        self.ack_id = 0
        self.last_ping = time.time()
        self.rtt = 0.0

    # ------------------------------------------------------------------
    # 连接与命名空间握手
    # ------------------------------------------------------------------
    def connect(self):
        if self.ws is not None:
            self.close()
        kw = {
            "timeout": self.timeout,
            "suppress_origin": True,
            "enable_multithread": False,
            "header": ["User-Agent: " + UA, "Origin: https://ucontent.unipus.cn"],
        }
        sslopt = _build_sslopt(self.verify_ssl)
        if sslopt is not None:
            kw["sslopt"] = sslopt

        try:
            self.ws = websocket.create_connection(self.url, **kw)
            self.ws.settimeout(self.timeout)
            first = self.ws.recv()
            if isinstance(first, bytes):
                first = first.decode("utf-8", "ignore")
            if not isinstance(first, str) or not first.startswith("0"):
                raise SioError("engine.io 握手失败: %r" % (first,))
        except SioError:
            self.close()
            raise
        except Exception as e:
            self.close()
            raise SioError("connect 失败: %s" % e)
        try:
            info = json.loads(first[1:])
            self.sid = info.get("sid")
            self.ping_interval = float(info.get("pingInterval") or 25000) / 1000.0
            self.ping_timeout = float(info.get("pingTimeout") or 60000) / 1000.0
        except Exception:
            pass
        self.last_ping = time.time()
        return self.sid

    def join(self, query):
        """加入目标 Socket.IO namespace 并等待服务端 40 确认包。"""
        if self.ws is None:
            raise SioError("尚未连接")
        try:
            self.ws.send("40%s?%s," % (self.ns, query))
        except Exception as e:
            raise SioError("join send 失败: %s" % e)
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            pkt = self._recv_raw(deadline - time.time())
            if pkt is None:
                continue
            if pkt.startswith("40" + self.ns):
                self.log("[sio] 房间已加入 %s" % self.ns)
                return pkt
            if pkt.startswith("44"):
                raise SioError("namespace 拒绝: %s" % pkt[:200])
        raise SioError("join 超时")

    # ------------------------------------------------------------------
    # 收包与 Engine.IO 心跳维护
    # ------------------------------------------------------------------
    def maybe_ping(self):
        """Engine.IO v3 规定由客户端定时发送 '2'（ping）维持长连接。"""
        if self.ws is None:
            return
        if time.time() - self.last_ping >= self.ping_interval * 0.8:
            try:
                self.ws.send("2")
                self.last_ping = time.time()
            except Exception as e:
                raise SioError("发送心跳 ping 失败: %s" % e)

    def _recv_raw(self, timeout):
        if self.ws is None:
            raise SioError("连接已关闭")
        try:
            if timeout is not None:
                self.ws.settimeout(max(0.05, timeout))
            pkt = self.ws.recv()
        except websocket.WebSocketTimeoutException:
            return None
        except Exception as e:
            raise SioError("recv 失败: %s" % e)

        if isinstance(pkt, bytes):
            pkt = pkt.decode("utf-8", "ignore")
        if not pkt:
            raise SioError("连接已断开")
        if pkt == "2":  # 兼容服务端发来的 ping，回复 pong
            try:
                self.ws.send("3")
            except Exception as e:
                raise SioError("发送 pong 失败: %s" % e)
            self.last_ping = time.time()
            return None
        if pkt == "3":  # 服务端返回的 pong，直接消化
            return None
        if pkt == "1":
            raise SioError("服务端主动断开")
        return pkt

    def drain(self, seconds=0.0):
        """排空接收缓冲区中的广播消息，避免堆积阻塞 ACK 读取。"""
        end = time.time() + seconds
        while True:
            left = end - time.time()
            if left <= 0:
                break
            pkt = self._recv_raw(left)
            if pkt is None:
                continue
            self.log("[sio] <- %s" % pkt[:300])

    # ------------------------------------------------------------------
    # 事件发送与 ACK 等待
    # ------------------------------------------------------------------
    def emit(self, event_unused, args, want_ack=True, ack_timeout=None):
        """发送 42 事件包。args 形如 [event_name, payload_dict]。"""
        if self.ws is None:
            raise SioError("连接已关闭")
        self.maybe_ping()
        self.ack_id += 1
        aid = self.ack_id
        body = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
        pkt = "42%s,%d%s" % (self.ns, aid, body)
        try:
            self.ws.send(pkt)
        except Exception as e:
            raise SioError("send 失败: %s" % e)
        if not want_ack:
            return None
        return self._read_ack(aid, ack_timeout or self.timeout)

    def _read_ack(self, aid, timeout):
        prefix = "43%s,%d" % (self.ns, aid)
        deadline = time.time() + timeout
        while time.time() < deadline:
            pkt = self._recv_raw(deadline - time.time())
            if pkt is None:
                continue
            if pkt.startswith(prefix):
                raw = pkt[len(prefix):]
                if raw and raw[0].isdigit():
                    self.log("[sio] <- %s" % pkt[:300])
                    continue
                try:
                    return json.loads(raw) if raw.strip() else None
                except Exception:
                    return raw
            if pkt.startswith("44"):
                return {"__error__": pkt[:400]}
            self.log("[sio] <- %s" % pkt[:300])
        return None  # ack 超时

    def close(self):
        if self.ws is not None:
            try:
                self.ws.send("41")  # Socket.IO disconnect
            except Exception:
                pass
            try:
                self.ws.close()
            except Exception:
                pass
        self.ws = None
