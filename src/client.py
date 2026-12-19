# -*- coding: utf-8 -*-
"""U校园 5.0 / AI版（ucloud.unipus.cn + ucontent.unipus.cn）核心客户端。

封装功能：
    - SSO 登录（支持图片验证码三级识别）与 CAS 会话跳转
    - annotator token（x-annotator-auth-token）本地缓存与 Playwright 自动抓取
    - 教程列表、课程目录树、任务点进度查询
    - 题目内容与官方答案的 AES-ECB 解密
    - 计分提交（submitType=1，支持官方答案与 AI 补答融合）与学习型提交（submitType=2）
"""
import base64
import copy
import json
import os
import re
import threading
import time
import urllib.parse

import requests

from captcha import CaptchaSolver
from config import (ANSWER_API, BASE_HEADERS, CONTENT, PROGRESS_UNITS,
                    SSO_CAPTCHA, SSO_LOGIN, SSO_SERVICE, SUBMIT_API,
                    TICKET_LOGIN, UCLOUD, UCONTENT)


class CloudError(Exception):
    """U校园 5.0 接口与解析异常。"""
    pass


def decrypt_blob(payload, k):
    """将接口返回的 AES-ECB 加密串（unipus.<hex>）解密为 dict/list。"""
    if not isinstance(payload, str) or not payload.startswith("unipus.") or k is None:
        return None
    try:
        from Crypto.Cipher import AES
    except ImportError as e:
        raise CloudError("缺少依赖 pycryptodome，请运行 pip install pycryptodome") from e

    key = ("1a2b3c4d" + str(k)).encode("utf-8")[:16]
    if len(key) != 16:
        raise CloudError("解密密钥长度不足")
    raw = bytes.fromhex(payload[7:])
    if not raw:
        return None
    if len(raw) % 16 != 0:
        raise CloudError("密文长度非法")
    txt = AES.new(key, AES.MODE_ECB).decrypt(raw).decode("utf-8", "ignore")
    # 兼容零填充及常见 PKCS#7 尾部控制字符
    txt = txt.rstrip("\x00\x01\x02\x03\x04\x05\x06\x07\x08\x0b\x0c\x0e\x0f\x10")
    return json.loads(txt)


class CloudClient(object):
    """U校园 5.0 线程安全客户端（主线程负责登录，工作线程按需隔离 Session）。"""

    def __init__(self, username, password, cache_dir="cookies", log=None,
                 captcha_cfg=None, verify_ssl=True):
        self.username = str(username).strip()
        self.password = password
        self.cache_dir = cache_dir
        self.log = log or print
        self.verify_ssl = verify_ssl
        self.s = requests.Session()
        self.s.headers.update(BASE_HEADERS)
        self.s.verify = verify_ssl
        self._main_tid = threading.get_ident()
        self._local = threading.local()
        self._session_lock = threading.Lock()
        self._token_lock = threading.Lock()
        self._catalog_lock = threading.Lock()
        self._captcha_solver = CaptchaSolver(captcha_cfg, log=self.log)

        self.openid = None
        self.jwt = None
        self.annotator = None
        self.user = {}
        self.courses = []
        self.course = {}
        self._catalog = None
        self._course_ver = None

    # ------------------------------------------------------------------
    # 线程隔离 Session 与带重试的 HTTP 请求层
    # ------------------------------------------------------------------
    def _get_cookie(self, name):
        """从 cookiejar 安全读取同名 Cookie，避免多域名冲突抛出 CookieConflictError。"""
        preferred = None
        fallback = None
        for c in list(self.s.cookies):
            if c.name == name and c.value:
                domain = (c.domain or "").lower()
                if domain.endswith("unipus.cn"):
                    preferred = c.value
                else:
                    fallback = c.value
        return preferred or fallback

    def _get_session(self):
        """主线程复用 self.s；子线程按需克隆独立 Session 以避免并发竞态。"""
        if threading.get_ident() == self._main_tid:
            return self.s
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.verify = self.verify_ssl
            with self._session_lock:
                sess.headers.update(self.s.headers)
                for c in list(self.s.cookies):
                    sess.cookies.set_cookie(copy.copy(c))
            self._local.session = sess
        return sess

    def _req(self, method, url, tries=4, **kw):
        """统一重试请求：保留每次重试的 timeout 参数，应对偶发 SSL/网络抖动。"""
        timeout = kw.pop("timeout", 25)
        sess = self._get_session()
        last = None
        for i in range(tries):
            try:
                return sess.request(method, url, timeout=timeout, **kw)
            except Exception as e:
                last = e
                self.log("[cloud] %s %s 失败(%d/%d): %s" % (
                    method, url.split("?")[0][-60:], i + 1, tries, type(e).__name__
                ))
                time.sleep(1.5 * (i + 1))
        raise CloudError("请求失败: %s" % last)

    def _get(self, url, **kw):
        return self._req("GET", url, **kw)

    def _post(self, url, **kw):
        return self._req("POST", url, **kw)

    # ------------------------------------------------------------------
    # 登录与用户信息
    # ------------------------------------------------------------------
    def _post_sso_login(self, captcha="", encode_captcha=None):
        body = {
            "service": SSO_SERVICE,
            "username": self.username,
            "password": self.password,
            "captcha": captcha,
            "rememberMe": "on",
            "captchaCode": captcha,
        }
        if encode_captcha:
            body["encodeCaptha"] = encode_captcha
        r = self.s.post(
            SSO_LOGIN,
            data=json.dumps(body, separators=(",", ":")),
            timeout=25,
        )
        try:
            return r.json()
        except Exception:
            raise CloudError("SSO 返回非 JSON: %s" % r.text[:200])

    def _fetch_and_solve_captcha(self):
        r = self.s.post(SSO_CAPTCHA, timeout=25)
        try:
            data = r.json()
        except Exception:
            raise CloudError("验证码接口返回非 JSON: %s" % r.text[:200])
        if data.get("code") != "0" or not data.get("rs"):
            raise CloudError("获取验证码失败: %s" % data.get("msg"))
        rs = data["rs"]
        code = self._captcha_solver.solve(rs.get("image"), rs.get("encodeCaptha"))
        return code, rs.get("encodeCaptha")

    def login(self):
        """执行 SSO 登录（必要时自动走验证码识别）并初始化 ucloud 会话。"""
        data = self._post_sso_login()
        tries = 0
        while data and data.get("code") != "0" and tries < 6:
            tries += 1
            msg = data.get("msg") or ""
            if "验证码" not in msg:
                raise CloudError("SSO 登录失败: %s %s" % (data.get("code"), msg))
            code, enc = self._fetch_and_solve_captcha()
            data = self._post_sso_login(code, enc)
            self.log("[cloud] 第 %d 次验证码登录: %s" % (tries, data.get("msg")))

        if not data or data.get("code") != "0":
            raise CloudError("SSO 登录失败: %s %s" % (
                (data or {}).get("code"), (data or {}).get("msg")
            ))

        rs = data["rs"]
        self.openid = rs["openid"]
        self.jwt = self._get_cookie("jwt") or rs.get("jwt")
        self.log("[cloud] 登录成功 openid=%s" % self.openid)
        self._get(
            TICKET_LOGIN,
            params={"school_id": "", "ticket": rs["serviceTicket"]},
            timeout=25,
        )
        self._get(UCLOUD + "/home", params={"ticket": rs["serviceTicket"]}, timeout=25)
        self.jwt = self._get_cookie("jwt") or self.jwt
        self._load_user()
        # 登录完成后清理工作线程缓存，确保新 Cookie 同步生效
        self._local = threading.local()
        return self

    def _load_user(self):
        r = self.s.get(
            UCLOUD + "/api/account/user/info",
            headers={"Accept": "application/json"},
            timeout=25,
        )
        try:
            info = (r.json().get("value") or {}).get("userInfo") or {}
        except Exception:
            info = {}
        self.user = info
        if info:
            self.log("[cloud] %s | %s | school=%s" % (
                info.get("name"), info.get("schName"), info.get("school")
            ))

    # ------------------------------------------------------------------
    # annotator token 管理（缓存 + Playwright 抓取）
    # ------------------------------------------------------------------
    def token_path(self):
        safe_user = re.sub(r"[^0-9A-Za-z_.-]", "_", self.username)
        return os.path.join(self.cache_dir, "annotator_%s.json" % safe_user)

    def load_token(self):
        p = self.token_path()
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f)
                exp = d.get("exp") or 0
                # 兼容秒级和毫秒级 JWT exp 时间戳
                exp_sec = exp / 1000.0 if exp > 1e12 else float(exp)
                # 剩余有效期不足 1 小时（或缺少 exp）时视为失效，触发重新抓取
                if d.get("token") and exp_sec > time.time() + 3600:
                    self.annotator = d["token"]
                    return self.annotator
            except Exception:
                pass
        return None

    def save_token(self, token):
        self.annotator = token
        os.makedirs(self.cache_dir, exist_ok=True)
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            exp = json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0)
        except Exception:
            exp = 0
        path = self.token_path()
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"token": token, "exp": exp}, f)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def harvest_token(self, headless=None):
        """打开一次无头浏览器进入课程详情页，拦截并缓存 x-annotator-auth-token。"""
        from playwright.sync_api import sync_playwright

        if headless is None:
            headless = not os.environ.get("UCAMP_HEADED")
        if not self.course.get("resource_row_id"):
            self.pick_course()
        url = "%s/app/cmgt/resource-detail/%s" % (UCLOUD, self.course["resource_row_id"])
        pw_cookies = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain or ".unipus.cn",
                "path": c.path or "/",
                "secure": bool(c.secure),
            }
            for c in list(self.s.cookies)
        ]
        found = {"token": None}

        with sync_playwright() as p:
            b = p.chromium.launch(headless=headless, args=["--mute-audio"])
            try:
                ctx = b.new_context(
                    locale="zh-CN",
                    ignore_https_errors=not self.verify_ssl,
                )
                if pw_cookies:
                    ctx.add_cookies(pw_cookies)
                pg = ctx.new_page()

                def on_req(req):
                    t = req.headers.get("x-annotator-auth-token")
                    if t and not found["token"]:
                        found["token"] = t

                pg.on("request", on_req)
                pg.goto(url, wait_until="domcontentloaded", timeout=90000)
                for _ in range(30):
                    if found["token"]:
                        break
                    pg.wait_for_timeout(500)
            finally:
                b.close()

        if not found["token"]:
            raise CloudError("没能抓到 x-annotator-auth-token（可设置 UCAMP_HEADED=1 观察页面）")
        self.save_token(found["token"])
        self.log("[cloud] annotator token 已缓存")
        return self.annotator

    def cas_login(self, next_url):
        """走 CAS 获取 ucontent 播放器会话。"""
        return self._get(
            UCONTENT + "/cas-auth/login/?next=" + urllib.parse.quote(next_url, safe=""),
            timeout=40,
            allow_redirects=True,
        )

    # ------------------------------------------------------------------
    # 课程列表与目录结构
    # ------------------------------------------------------------------
    def load_courses(self):
        r = self._get(
            UCLOUD + "/api/cmgt/course/getHomeCourseListByStudent",
            headers={"Accept": "application/json", "Referer": UCLOUD + "/home"},
            timeout=25,
        )
        data = r.json().get("value") or {}
        courses = []
        for c in data.get("courseList") or []:
            for res in c.get("courseResourceList") or []:
                courses.append({
                    "course_name": c.get("name"),
                    "class_id": c.get("classId"),
                    "course_id": c.get("id"),
                    "resource_row_id": res.get("id"),
                    "resource_id": res.get("resourceId"),
                    "instance_id": res.get("instanceId"),
                    "name": res.get("name"),
                    "finish": res.get("finishPointNum"),
                    "total": res.get("totalPointNum"),
                    "know_id": res.get("strategyId"),
                })
        self.courses = courses
        for i, c in enumerate(courses):
            self.log("[cloud] 教程 %d: %s | %s | 进度 %s/%s | inst=%s" % (
                i, c["name"], c["course_name"], c["finish"], c["total"], c["instance_id"]
            ))
        return courses

    def pick_course(self, index=0, instance_id=None, course_resource_id=None):
        """选择目标教程并统一补全 cid / 重置目录缓存。"""
        if not getattr(self, "courses", None):
            self.load_courses()
        if not self.courses:
            raise CloudError("账号下没有在学教程")

        picked = None
        for c in self.courses:
            if instance_id and c["instance_id"] == instance_id:
                picked = c
                break
            if course_resource_id and str(c["resource_row_id"]) == str(course_resource_id):
                picked = c
                break
        if picked is None:
            if instance_id or course_resource_id:
                raise CloudError(
                    "未找到匹配的教程: instance_id=%s, course_resource_id=%s"
                    % (instance_id, course_resource_id)
                )
            picked = self.courses[max(0, min(index, len(self.courses) - 1))]

        picked["cid"] = picked.get("class_id")
        self.course = picked
        self._catalog = None
        self._course_ver = None
        return self.course

    def headers(self):
        with self._token_lock:
            if not self.annotator and not self.load_token():
                self.harvest_token()
        school = self.user.get("school")
        return {
            "authorization": self.jwt or "",
            "x-annotator-auth-token": self.annotator,
            "u-platform": "2",
            "u-app-id": "39",
            "u-school": str(school) if school not in (None, "") else "",
            "u-openid": self.openid,
            "x-csrftoken": self.openid,
            "Referer": UCLOUD + "/",
            "Origin": UCONTENT,
            "Accept": "application/json, text/plain, */*",
        }

    def catalog(self, force=False):
        with self._catalog_lock:
            if self._catalog is not None and not force:
                return self._catalog
            inst = self.course["instance_id"]
            r = self._get(
                "%s/course/api/course/%s/default" % (UCONTENT, inst),
                headers=self.headers(),
                timeout=30,
            )
            try:
                j = r.json()
            except Exception:
                raise CloudError("课程目录返回非 JSON: %s" % r.text[:200])
            if not isinstance(j, dict) or "course" not in j:
                raise CloudError("课程目录响应异常: %s" % str(j)[:200])
            try:
                self._course_ver = int(j.get("version") or 1)
            except Exception:
                self._course_ver = 1
            raw_course = j["course"]
            if isinstance(raw_course, str):
                self._catalog = json.loads(raw_course)
            elif isinstance(raw_course, dict):
                self._catalog = raw_course
            else:
                raise CloudError("课程目录 course 字段异常: %r" % (type(raw_course).__name__,))
            return self._catalog

    def course_version(self):
        """获取并缓存当前课程的 version 编号（供提交协议 thirdPartyJudges 使用）。"""
        if self._course_ver is not None:
            return self._course_ver
        self.catalog()
        return self._course_ver or 1

    def micro_nodes(self):
        """提取所有叶子任务点信息（unit / sec / module / path / tab）。"""
        out = []

        def walk(n, unit, sec, parents):
            url = n.get("url")
            for ch in n.get("children") or []:
                walk(ch, unit, sec or url, parents + [url])
            if n.get("tab_type") and url:
                path = [p for p in parents if p] + [url]
                sec_name = path[1] if len(path) > 1 else unit
                out.append({
                    "unit": unit,
                    "sec": sec_name,
                    "module": url,
                    "path": path,
                    "name": n.get("name"),
                    "tab": n.get("tab_type"),
                })

        for u in self.catalog().get("units") or []:
            walk(u, u.get("url"), "", [])
        return out

    def progress(self, unit="default"):
        inst = self.course["instance_id"]
        url = PROGRESS_UNITS.format(tid=inst, node=unit, openid=self.openid)
        r = self._get(url, headers=self.headers(), timeout=25)
        try:
            return r.json().get("rt") or {}
        except Exception:
            raise CloudError("progress 解析失败: %s" % r.text[:200])

    def leafs(self):
        """统计所有任务点的完成状态与策略：{node: {pass, duration, required, min_score, tab_type, unit}}。"""
        out = {}
        for u in self.catalog().get("units") or []:
            unit = u.get("url")
            if not unit:
                continue
            rt = self.progress(unit)
            for leaf, meta in (rt.get("leafs") or {}).items():
                if not isinstance(meta, dict):
                    continue
                st = meta.get("strategies") or {}
                state = meta.get("state") or {}
                out[leaf] = {
                    "unit": unit,
                    "pass": state.get("pass") or 0,
                    "duration": meta.get("duration") or 0,
                    "required": bool(st.get("required")),
                    "min_score": st.get("min_score_pct") or 0,
                    "tab_type": meta.get("tab_type"),
                }
        return out

    # ------------------------------------------------------------------
    # 题目获取、官方答案解密与真实协议提交
    # ------------------------------------------------------------------
    def content(self, node):
        inst = self.course["instance_id"]
        r = self._get(CONTENT.format(tid=inst, node=node), headers=self.headers(), timeout=25)
        try:
            j = r.json()
        except Exception:
            raise CloudError("content 返回非 JSON: %s" % r.text[:200])
        if not isinstance(j, dict):
            raise CloudError("content 响应异常: %s" % str(j)[:200])
        k = j.get("k")
        raw_content = j.get("content")
        if not raw_content:
            return [], k
        if isinstance(raw_content, list):
            return raw_content, k
        items = decrypt_blob(raw_content, k)
        return (items if isinstance(items, list) else []), k

    def official_answers(self, node, k):
        inst = self.course["instance_id"]
        r = self._get(
            ANSWER_API.format(inst=inst, node=node),
            headers=self.headers(),
            timeout=25,
        )
        try:
            j = r.json()
        except Exception:
            raise CloudError("official_answers 返回非 JSON: %s" % r.text[:200])
        if not isinstance(j, dict):
            return {}
        data = j.get("data")
        if not data:
            return {}
        k = k or j.get("k")
        if isinstance(data, list):
            items = data
        else:
            items = decrypt_blob(data, k)
        if not isinstance(items, list):
            return {}
        return {
            str(x.get("quesId")): x
            for x in items
            if isinstance(x, dict) and x.get("quesId") is not None
        }

    def submit(self, node, ques_datas, submit_type=1, unit=None, extra=None):
        """通用提交入口；学习型空提交优先调用 complete_study_node()。"""
        inst = self.course["instance_id"]
        body = {
            "courseId": inst,
            "openId": self.openid,
            "version": "default",
            "groupId": node,
            "quesDatas": ques_datas,
            "isCompleted": [True] * len(ques_datas),
            "thirdPartyJudges": "[]",
            "submitType": submit_type,
            "hideLoading": False,
            "associationGroupId": "",
            "associationUnitId": unit or "",
        }
        if extra:
            body.update(extra)
        r = self._post(SUBMIT_API, json=body, headers=self.headers(), timeout=30)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, r.text[:300]

    def complete_study_node(self, node, unit=""):
        """学习型任务点（text / video / v3vocabulary 等无题页）：空 quesDatas + submitType=2。"""
        return self.submit(node, [], submit_type=2, unit=unit)

    @staticmethod
    def _pick_ai_child_vals(ai_val, child_index, total_children):
        """将 AI 返回答案（标量或列表）归一化为当前子题所需的字符串数组。"""
        if ai_val is None:
            return []
        if isinstance(ai_val, list):
            if total_children <= 1:
                return [str(x).strip() for x in ai_val if str(x).strip()]
            if child_index < len(ai_val):
                elem = ai_val[child_index]
                if isinstance(elem, list):
                    return [str(x).strip() for x in elem if str(x).strip()]
                if elem is not None and str(elem).strip():
                    return [str(elem).strip()]
            return []
        s = str(ai_val).strip()
        return [s] if s else []

    def build_submit_body(self, node, items, official, ai_answers=None):
        """按播放器真实协议拼装计分提交请求体，优先官方答案，缺省处用 AI 答案补全。"""
        official = official or {}
        ai_answers = ai_answers or {}
        cver = self.course_version()
        ques, done, judges = [], [], []

        for it in items:
            inner = {}
            if isinstance(it.get("content"), str) and it["content"].strip():
                try:
                    inner = json.loads(it["content"])
                except Exception:
                    inner = {}

            kids = inner.get("children") or []
            qid = str(it.get("quesId") or "")
            off = official.get(qid) or {}
            off_answer = off.get("answer")
            if isinstance(off_answer, dict):
                ans_obj_raw = off_answer
            else:
                try:
                    ans_obj_raw = json.loads(off_answer or "{}")
                except Exception:
                    ans_obj_raw = {}
            ans_children = ans_obj_raw.get("children") if isinstance(ans_obj_raw, dict) else []
            if not isinstance(ans_children, list):
                ans_children = []
            ai_val = ai_answers.get(qid)

            child_objs = []
            for i, kd in enumerate(kids):
                vals = []
                if i < len(ans_children) and isinstance(ans_children[i], dict):
                    raw_vals = ans_children[i].get("answers")
                    if isinstance(raw_vals, list):
                        vals = [x for x in raw_vals if x is not None and str(x).strip() != ""]
                    elif raw_vals is not None and str(raw_vals).strip() != "":
                        vals = [str(raw_vals).strip()]
                if not vals:
                    vals = self._pick_ai_child_vals(ai_val, i, len(kids))

                child_objs.append({"value": vals, "isDone": True})
                done.append(True)
                v = vals[0] if len(vals) == 1 else vals
                judges.append({
                    "value": v,
                    "question_type": inner.get("type") or "basic",
                    "reply_type": (kd or {}).get("replyType") or inner.get("replyType") or "",
                    "versions": {
                        "course": cver,
                        "group": 1,
                        "template": 1,
                        "answer": 3,
                        "content": 0,
                    },
                    "payloads": [],
                })

            ans_obj = {
                "value": [],
                "children": child_objs,
                "progress": {"0": False},
                "record": {"url": ""},
            }
            ques.append({
                "instanceId": str(it.get("id")),
                "answer": json.dumps(ans_obj, ensure_ascii=False, separators=(",", ":")),
                "context": json.dumps({"state": "submitted"}, separators=(",", ":")),
                "contextVersion": 1,
                "answerVersion": len(child_objs) or 1,
            })

        return {
            "quesDatas": ques,
            "groupId": node,
            "isCompleted": done or [True],
            "thirdPartyJudges": json.dumps(judges, ensure_ascii=False, separators=(",", ":")),
            "submitType": 1,
            "hideLoading": False,
            "associationGroupId": "",
            "courseId": self.course["instance_id"],
            "openId": self.openid,
            "version": "default",
        }

    def submit_body(self, body):
        r = self._post(SUBMIT_API, json=body, headers=self.headers(), timeout=30)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, r.text[:300]

    def player_url(self, node):
        """拼接指定任务点对应的播放器 SPA 地址（用于调试或浏览器代提交）。"""
        info = None
        for m in self.micro_nodes():
            if m["module"] == node:
                info = m
                break
        if not info:
            raise CloudError("目录里找不到节点 %s" % node)
        route = "%s/courseware/%s" % (self.course["instance_id"], "/".join(info["path"]))
        return (
            "https://ucontent.unipus.cn/_explorationpc_default/pc.html?cid=%s&theme=3264FA"
            "&aitutorialId=%s&cloudCurriculaId=%s&source=cloud&courseResourceId=%s#/%s"
            % (
                self.course.get("class_id"),
                self.course.get("know_id"),
                self.course.get("course_id"),
                self.course.get("resource_row_id"),
                route,
            )
        )
