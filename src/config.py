# -*- coding: utf-8 -*-
"""全局常量、配置加载与线程安全日志模块。

集中维护：
1. U校园 5.0 / AI 版（ucloud.unipus.cn + ucontent.unipus.cn）的接口常量；
2. 本地配置文件（config.json）的默认模板与向后兼容合并逻辑；
3. 支持多线程并发输出的 Logger，自动管理文件句柄释放。
"""
import copy
import json
import os
import sys
import threading
import time

# ---------------------------------------------------------------------------
# HTTP / WebSocket 公共请求头与客户端标识
# ---------------------------------------------------------------------------
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 Edg/122.0.0.0"
)

BASE_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "Content-Type": "application/json",
    "Origin": "https://sso.unipus.cn",
    "Pragma": "no-cache",
    "Referer": (
        "https://sso.unipus.cn/sso/login?service="
        "https%3A%2F%2Fu.unipus.cn%2Fuser%2Fcomm%2Flogin%3Fschool_id%3D"
    ),
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "User-Agent": UA,
    "X-Requested-With": "XMLHttpRequest",
    "sec-ch-ua": '"Chromium";v="122", "Not(A:Brand";v="24", "Microsoft Edge";v="122"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
}

# ---------------------------------------------------------------------------
# SSO 登录接口
# ---------------------------------------------------------------------------
SSO_LOGIN = "https://sso.unipus.cn/sso/0.1/sso/login"
SSO_CAPTCHA = "https://sso.unipus.cn/sso/4.0/sso/image_captcha2"
SSO_SERVICE = "https://u.unipus.cn/user/comm/login?school_id="
TICKET_LOGIN = "https://u.unipus.cn/user/comm/login"

# ---------------------------------------------------------------------------
# 课程内容、进度与提交接口
# ---------------------------------------------------------------------------
UCLOUD = "https://ucloud.unipus.cn"
UCONTENT = "https://ucontent.unipus.cn"

PROGRESS_UNITS = UCONTENT + "/course/api/v2/course_progress/{tid}/{node}/{openid}/default/"
CONTENT = UCONTENT + "/course/api/v3/content/{tid}/{node}/default/"
SUBMIT_API = UCONTENT + "/course/api/v3/newExploration/submit"
ANSWER_API = UCONTENT + "/course/api/v3/answer/{inst}/{node}/default"

# ---------------------------------------------------------------------------
# Socket.IO v2 / Engine.IO v3 计时与活跃度上报通道
# ---------------------------------------------------------------------------
WS_URL = (
    "wss://ucontent.unipus.cn/unipusio/?uuid={uuid}&token={token}"
    "&EIO=3&transport=websocket"
)
POINT_URL = (
    "wss://ucontent.unipus.cn/unipusiopoint/?uuid={uuid}&token={token}"
    "&EIO=3&transport=websocket"
)
WS_NAMESPACE = "/userActivities"
WS_QUERY = "uuid={uuid}&token={token}"
CONTENT_PAGE = (
    "https://ucontent.unipus.cn/_pc_default/pc.html?cid=&appid="
    "#/{tid}/courseware/{tag1}/{tag2}/{module}/__main"
)

# ---------------------------------------------------------------------------
# 默认配置模板与加载器
# ---------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "accounts": [],
    "threads_per_account": 8,
    "interval": 5,
    "burst": 2,
    "node_seconds": 300,
    "duration": 0,
    "verify_ssl": True,
    "cookie_dir": "cookies",
    "captcha": {"api_url": ""},
    "course": {"index": 0},
    "ai_base": "",
    "ai_key": "",
    "ai_models": [],
}


def load_config(path):
    """从 JSON 文件加载配置，并与 DEFAULT_CONFIG 做浅层合并（保持嵌套字典兼容）。"""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            user = json.load(f)
        if isinstance(user, dict):
            for k, v in user.items():
                if v is None and isinstance(cfg.get(k), dict):
                    continue
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
    return cfg


# ---------------------------------------------------------------------------
# 线程安全日志
# ---------------------------------------------------------------------------
class Logger(object):
    """带时间戳的线程安全日志记录器，支持同时写入控制台与日志文件。"""

    def __init__(self, path=None):
        self.lock = threading.Lock()
        self.path = path
        self.fh = None
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            self.fh = open(path, "a", encoding="utf-8")

    def __call__(self, msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        with self.lock:
            try:
                print(line, flush=True)
            except UnicodeEncodeError:
                enc = getattr(sys.stdout, "encoding", None) or "ascii"
                print(line.encode(enc, "replace").decode(enc), flush=True)
            if self.fh is not None:
                try:
                    self.fh.write(line + "\n")
                    self.fh.flush()
                except Exception:
                    pass

    def close(self):
        with self.lock:
            if self.fh is not None:
                try:
                    self.fh.close()
                except Exception:
                    pass
                self.fh = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
