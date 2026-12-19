# -*- coding: utf-8 -*-
"""AI 答题引擎：基于 OpenAI 兼容 Chat Completions 接口，用于补充官方答案缺失的题目。

配置优先级（由高到低）：
    1. 显式传入的构造函数参数 / CLI 参数（--ai-base、--ai-key、--model）
    2. config.json 中的 ai_base / ai_key / ai_models
    3. 环境变量 UCAMP_AI_BASE / OPENAI_BASE_URL 与 UCAMP_AI_KEY / OPENAI_API_KEY
"""
import json
import os
import re
import threading
import time

import requests

DEFAULT_BASE = "https://api.openai.com"
DEFAULT_KEY = ""
DEFAULT_MODELS = ["gpt-4o-mini"]

SYSTEM_PROMPT = """你是大学英语教材答题助手，请根据题干和选项准确作答。
严格遵守以下输出规范：
1. 仅输出合法 JSON，不要 markdown 代码块，不要附加任何解释文字。
2. 输出格式：{"answers": [{"quesId": "<原样返回>", "value": <答案>, "confidence": 0-1}]}
3. 题型格式：
   - 单选：value 为单个选项字母（如 "B"）；
   - 多选：value 为字母数组（如 ["A", "C"]）；
   - 单空填空 / 听写 / 主观作答：value 为字符串；
   - 若题目含有多个空格（blankCount > 1）：value 请返回长度等于 blankCount 的字符串数组，按空顺序排列。
4. 若题干提供词库，优先使用词库原词并根据语法（时态、单复数）做必要变形。
5. 无法百分百确定时也请给出最可能的答案，不要留空。"""


def _extract_json(text):
    """容错解析模型返回的 JSON 文本（自动剥离 markdown fence 与前后杂文）。"""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.M | re.I).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass
    decoder = json.JSONDecoder()
    for m_brace in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m_brace.start())
            if isinstance(obj, (dict, list)):
                return obj
        except Exception:
            continue
    return None


class LLM(object):
    """线程安全的 OpenAI 兼容客户端，支持多模型降级与临时冷却退避。"""

    def __init__(self, base=None, key=None, models=None, timeout=120, log=None,
                 verify_ssl=True):
        resolved_base = (
            base
            or os.environ.get("UCAMP_AI_BASE")
            or os.environ.get("OPENAI_BASE_URL")
            or DEFAULT_BASE
        )
        resolved_key = (
            (str(key).strip() if key is not None else "")
            or os.environ.get("UCAMP_AI_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or DEFAULT_KEY
        )

        self.base = str(resolved_base).rstrip("/")
        self.key = str(resolved_key or "").strip()
        self.models = list(models) if models else list(DEFAULT_MODELS)
        self.timeout = timeout
        self.verify_ssl = bool(verify_ssl)
        self.log = log or print
        self.h = {
            "Authorization": "Bearer " + self.key,
            "Content-Type": "application/json",
        }
        self._lock = threading.Lock()
        self._fail_counts = {}
        self._cooldown_until = {}

    def _endpoint(self):
        if self.base.endswith("/chat/completions"):
            return self.base
        if self.base.endswith("/v1"):
            return self.base + "/chat/completions"
        return self.base + "/v1/chat/completions"

    def _call(self, model, messages, temperature=0.1, max_tokens=2000, json_mode=False):
        body = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        r = requests.post(
            self._endpoint(),
            headers=self.h,
            json=body,
            timeout=self.timeout,
            verify=self.verify_ssl,
        )
        if r.status_code != 200:
            raise RuntimeError("HTTP %s %s" % (r.status_code, r.text[:200]))
        j = r.json()
        choices = j.get("choices") or []
        first = choices[0] if choices and isinstance(choices[0], dict) else {}
        msg = first.get("message") if isinstance(first.get("message"), dict) else {}
        return msg.get("content") or ""

    def _pick_candidates(self):
        """返回当前可用的模型列表；若全在冷却中，则优先选最早解除冷却的模型。"""
        now = time.time()
        with self._lock:
            ready = [m for m in self.models if self._cooldown_until.get(m, 0.0) <= now]
            if ready:
                return ready
            return sorted(self.models, key=lambda m: self._cooldown_until.get(m, 0.0))

    def _record_success(self, model):
        with self._lock:
            self._fail_counts[model] = 0
            self._cooldown_until.pop(model, None)

    def _record_failure(self, model):
        with self._lock:
            cnt = self._fail_counts.get(model, 0) + 1
            self._fail_counts[model] = cnt
            # 连续失败 2 次后临时冷却 60 秒，避免单次网络抖动导致模型被永久禁用
            if cnt >= 2:
                self._cooldown_until[model] = time.time() + 60.0

    def chat(self, messages, **kw):
        """按优先级轮询可用模型并自动重试降级。"""
        if not self.key:
            raise RuntimeError(
                "未配置 AI API Key，请在 config.json 设置 ai_key "
                "或设置环境变量 UCAMP_AI_KEY / OPENAI_API_KEY"
            )
        last = None
        for m in self._pick_candidates():
            for attempt in range(2):
                try:
                    res = self._call(m, messages, **kw)
                    self._record_success(m)
                    return res
                except Exception as e:
                    last = e
                    self._record_failure(m)
                    self.log("[ai] %s 失败(%d): %s" % (m, attempt + 1, str(e)[:160]))
                    time.sleep(1.5)
        raise RuntimeError("所有模型均调用失败: %s" % last)

    def answer_questions(self, payload, context=""):
        """批量求解题目并返回 {quesId: answer_value} 映射。"""
        user = "课程/题组：%s\n题目 JSON：\n%s\n请给出所有题目的答案。" % (
            context,
            json.dumps(payload, ensure_ascii=False),
        )
        out = self.chat([
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ])
        out = out or ""
        data = _extract_json(out)
        if not data:
            raise RuntimeError("AI 返回无法解析为 JSON: %s" % out[:300])
        if isinstance(data, dict):
            items = data.get("answers")
        elif isinstance(data, list):
            items = data
        else:
            items = None
        if not isinstance(items, list):
            raise RuntimeError("AI 返回 JSON 缺少 answers 列表: %s" % out[:300])
        ans = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            qid = str(item.get("quesId") or "")
            if qid:
                ans[qid] = item.get("value")
        return ans
