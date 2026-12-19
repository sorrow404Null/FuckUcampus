# -*- coding: utf-8 -*-
"""U校园 5.0 批量答题、限流退避与答题卡导出模块。

核心流程：
    1. 拉取任务点 content 并判断是否含子题（无子题如 text/video/v3vocabulary 直接学习型提交）
    2. 优先拉取官方答案接口，对缺失题调用 AI 补答
    3. 组装播放器真实计分协议（build_submit_body）经全局 Pacer 限速提交
    4. 命中 600001/600002 限流时自动整队冷却；遇到 300100 则降级学习型提交并导出本地排查文件
"""
import json
import os
import re
import threading
import time

THROTTLE_CODES = (600001, 600002)
COUNT_MISMATCH = 300100


# ---------------------------------------------------------------------------
# 题目文本抽取与结构化
# ---------------------------------------------------------------------------
def _extract_text(node):
    """递归抽取题干与上下文文本（跳过解析字段，避免提前泄露或干扰模型）。"""
    buf = []

    def walk(o):
        if isinstance(o, dict):
            for k in ("text", "quesText", "title", "content", "name", "direction", "stem"):
                v = o.get(k)
                if isinstance(v, str) and v.strip():
                    buf.append(re.sub(r"<[^>]+>", " ", v).strip())
            for k, v in o.items():
                if k in ("analysis", "explanations"):
                    continue
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(node)
    out = []
    for t in buf:
        t = re.sub(r"\s+", " ", t).strip()
        if t and t not in out:
            out.append(t)
    return out[:20]


def _extract_options(inner):
    """抽取选择题选项映射（如 {'A': '...', 'B': '...'}）。"""
    opts = {}
    for o in inner.get("options") or []:
        if isinstance(o, dict):
            key = o.get("key") or o.get("value") or o.get("index")
            label = o.get("text") or o.get("content") or ""
            if key is not None:
                opts[str(key).upper()] = re.sub(r"<[^>]+>", " ", str(label)).strip()
    return opts


def build_questions(items):
    """将解密后的 content item 列表转换为 AI 易读的问题结构。"""
    out = []
    for it in items or []:
        inner = {}
        raw = it.get("content")
        if isinstance(raw, str) and raw.strip():
            try:
                inner = json.loads(raw)
            except Exception:
                inner = {}
        if not inner:
            continue
        kids = inner.get("children") or []
        out.append({
            "quesId": str(it.get("quesId") or ""),
            "type": inner.get("type") or inner.get("replyType") or "",
            "blankCount": len(kids),
            "stem": "\n".join(_extract_text(inner))[:3000],
            "options": _extract_options(inner),
            "raw": it,
        })
    return out


# ---------------------------------------------------------------------------
# 全局限速与节流熔断器
# ---------------------------------------------------------------------------
class Pacer(object):
    """控制全局提交最小间隔（gap），并在命中服务端节流时整队暂停（cooldown）。"""

    def __init__(self, gap=8.0, cooldown=300.0, log=None):
        self.gap = float(gap)
        self.cooldown = float(cooldown)
        self.log = log or print
        self.lock = threading.Lock()
        self.next_at = 0.0
        self.blocked_until = 0.0

    def wait(self):
        while True:
            with self.lock:
                now = time.time()
                if now < self.blocked_until:
                    left = self.blocked_until - now
                elif now < self.next_at:
                    left = self.next_at - now
                else:
                    self.next_at = now + self.gap
                    return
            time.sleep(min(5.0, max(0.2, left)))
            if left > 60 and int(left) % 60 < 5:
                self.log("[pacer] 节流冷却中，剩余 %d 秒" % left)

    def hit_throttle(self):
        with self.lock:
            self.blocked_until = time.time() + self.cooldown
            self.log("[pacer] 命中节流，全队暂停 %.0f 秒" % self.cooldown)

    def note_ok(self):
        with self.lock:
            self.blocked_until = 0.0


# ---------------------------------------------------------------------------
# 批量答题调度器
# ---------------------------------------------------------------------------
class BatchRunner(object):
    """多线程任务点完成引擎：统一处理学习型任务点与计分任务点。"""

    def __init__(self, client, llm, cfg, log):
        self.c = client
        self.llm = llm
        self.cfg = cfg
        self.log = log
        self.pacer = Pacer(cfg.get("gap", 8), cfg.get("cooldown", 300), log)
        self.lock = threading.Lock()
        self.ok = []
        self.manual = []
        self.failed = []
        self.use_official = cfg.get("use_official", True)
        self.use_ai = cfg.get("use_ai", True)
        self.threads = max(1, int(cfg.get("threads", 3)))
        self.max_rounds = max(1, int(cfg.get("max_rounds", 4)))
        self.stop = threading.Event()

    def _collect_answers(self, node, items, k, unit):
        """单次获取官方答案，仅针对官方答案缺失的题目调用 AI 补答。"""
        official = {}
        if self.use_official:
            try:
                official = self.c.official_answers(node, k)
            except Exception as e:
                self.log("[batch] %s 官方答案失败: %s" % (node, e))

        qs = build_questions(items)
        missing = [q for q in qs if not (official.get(q["quesId"]) or {}).get("answer")]
        ai_ans = {}
        if missing and self.use_ai and self.llm:
            try:
                payload = [
                    {
                        "quesId": q["quesId"],
                        "type": q["type"],
                        "blankCount": q["blankCount"],
                        "stem": q["stem"],
                        "options": q["options"],
                    }
                    for q in missing
                ]
                ai_ans = self.llm.answer_questions(
                    payload,
                    context="%s %s %s" % (self.c.course.get("name"), unit, node),
                )
                self.log("[batch] %s AI 补答 %d 题" % (node, len(ai_ans)))
            except Exception as e:
                self.log("[batch] %s AI 失败: %s" % (node, e))

        return official, ai_ans, qs

    def _has_children(self, items):
        for it in items:
            try:
                if json.loads(it.get("content") or "{}").get("children"):
                    return True
            except Exception:
                pass
        return False

    def run_node(self, node, unit):
        for attempt in range(self.max_rounds):
            if self.stop.is_set():
                return
            try:
                items, k = self.c.content(node)
            except Exception as e:
                self._mark(self.failed, node, "取内容失败: %s" % e)
                return

            # 无子题（vocabulary / text / video 类）：直接走学习型提交才会记 pass
            if not items or not self._has_children(items):
                self.pacer.wait()
                _, resp = self.c.complete_study_node(node, unit)
                if self._is_throttle(resp):
                    self.pacer.hit_throttle()
                    continue
                self.pacer.note_ok()
                ok = isinstance(resp, dict) and resp.get("code") == 0
                self._mark(
                    self.ok if ok else self.failed,
                    node,
                    "学习型提交 %s" % ("OK" if ok else resp),
                )
                return

            official, ai_ans, qs = self._collect_answers(node, items, k, unit)
            body = self.c.build_submit_body(node, items, official, ai_answers=ai_ans)

            self.pacer.wait()
            _, resp = self.c.submit_body(body)
            if self._is_throttle(resp):
                self.pacer.hit_throttle()
                continue
            self.pacer.note_ok()

            rc = resp.get("code") if isinstance(resp, dict) else None
            if rc == 0:
                state = (resp.get("data") or {}).get("state") or {}
                pct = state.get("score_pct") or state.get("real_score_pct") or state.get("score_avg") or 0
                self._mark(self.ok, node, "计分提交成功 正确率 %.0f%%" % (float(pct) * 100))
                return

            if rc == COUNT_MISMATCH:
                # 降级为学习型提交以记录学习行为，并保存题面与答案便于人工排查
                self.pacer.wait()
                _, r2 = self.c.complete_study_node(node, unit)
                if self._is_throttle(r2):
                    self.pacer.hit_throttle()
                    continue
                self._dump(node, body, qs, official, ai_ans)
                self._mark(
                    self.manual,
                    node,
                    "300100 数量不匹配，已按学习型兜底；详情见 answers/%s.json" % node,
                )
                return

            self.log("[batch] %s 第%d次失败 code=%s %s" % (node, attempt + 1, rc, str(resp)[:120]))
            time.sleep(2 + attempt * 3)

        self._mark(self.failed, node, "重试用尽")

    def _dump(self, node, body, qs, official, ai_ans):
        try:
            os.makedirs("answers", exist_ok=True)
            out_path = os.path.join("answers", "%s.json" % node)
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "node": node,
                        "submitBody": body,
                        "questions": qs,
                        "official": official,
                        "ai": ai_ans,
                    },
                    f,
                    ensure_ascii=False,
                    indent=1,
                )
        except Exception:
            pass

    @staticmethod
    def _is_throttle(resp):
        return isinstance(resp, dict) and resp.get("code") in THROTTLE_CODES

    def _mark(self, bucket, node, msg):
        with self.lock:
            bucket.append(node)
        tag = "OK" if bucket is self.ok else ("SKIP" if bucket is self.manual else "FAIL")
        self.log("[batch] %-10s %-4s %s" % (node, tag, msg))

    def run(self, pairs):
        q = list(pairs)
        ql = threading.Lock()

        def worker():
            while not self.stop.is_set():
                with ql:
                    if not q:
                        return
                    node, unit = q.pop(0)
                self.run_node(node, unit)

        ths = [threading.Thread(target=worker, daemon=True) for _ in range(self.threads)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        return self.ok, self.manual, self.failed

    def verify(self):
        lf = self.c.leafs()
        done = sum(1 for v in lf.values() if v["pass"])
        self.log("[verify] 任务点 pass %d / %d" % (done, len(lf)))
        per = {}
        for _, v in lf.items():
            per.setdefault(v["unit"], [0, 0])
            per[v["unit"]][1] += 1
            if v["pass"]:
                per[v["unit"]][0] += 1
        for u in sorted(per, key=lambda x: (len(x), x)):
            self.log("   %-4s %d/%d" % (u, per[u][0], per[u][1]))
        return lf


# ---------------------------------------------------------------------------
# 官方答案导出为本地答题卡
# ---------------------------------------------------------------------------
def export_answers(client, output_dir="answers", threads=3, log=None):
    """将当前教程未完成的计分任务点官方答案导出为 JSON 与 report.md。"""
    log = log or print
    lf = client.leafs()
    todo = [k for k, v in lf.items() if not v["pass"] and v["min_score"] > 0]
    log("[export] 未完成计分任务点: %d 个" % len(todo))
    if not todo:
        return 0

    os.makedirs(output_dir, exist_ok=True)
    lock = threading.Lock()
    rows = []
    queue = list(todo)

    def worker():
        while True:
            with lock:
                if not queue:
                    return
                node = queue.pop(0)
            try:
                items, k = client.content(node)
                off = client.official_answers(node, k) if items else {}
                qs = build_questions(items)
                rec = {"node": node, "unit": lf[node]["unit"], "items": []}
                for it, qq in zip(items, qs):
                    a = (off.get(str(it.get("quesId"))) or {}).get("answer", "")
                    rec["items"].append({
                        "quesId": it.get("quesId"),
                        "type": qq["type"],
                        "stem": qq["stem"][:400],
                        "answer": a,
                    })
                out_file = os.path.join(output_dir, "%s.json" % node)
                with open(out_file, "w", encoding="utf-8") as f:
                    json.dump(rec, f, ensure_ascii=False, indent=1)
                with lock:
                    rows.append(rec)
                    log("[export] %s 题 %d | 官方答案 %d" % (
                        node, len(rec["items"]), sum(1 for x in rec["items"] if x["answer"])
                    ))
            except Exception as e:
                log("[export] %s ERR %s" % (node, e))
            time.sleep(0.8)

    ths = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, threads))]
    for t in ths:
        t.start()
    for t in ths:
        t.join()

    rows.sort(key=lambda r: (len(r["unit"]), r["unit"], r["node"]))
    course_title = client.course.get("name") or client.course.get("course_name") or "课程"
    report_path = os.path.join(output_dir, "report.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("# %s 答题卡\n\n共 %d 个计分任务点\n\n" % (course_title, len(rows)))
        for r in rows:
            f.write("## %s (%s)\n" % (r["node"], r["unit"]))
            for it in r["items"]:
                f.write("- [%s] %s\n  - 答案: `%s`\n" % (
                    it["type"],
                    it["stem"][:160].replace("\n", " "),
                    it["answer"],
                ))
    log("[export] 完成，已导出 %d 个任务点至 %s" % (len(rows), output_dir))
    return len(rows)
