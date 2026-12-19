# -*- coding: utf-8 -*-
"""图形验证码识别器：供 U校园 5.0 SSO 登录链路使用。

三级降级识别顺序：
1. 第三方打码平台 HTTP API（config.json 中配置 captcha.api_url）
2. 本地 OCR（可选安装 ddddocr）
3. 保存验证码图片到当前工作目录并提示终端手动输入
"""
import base64
import os
import time

import requests


class CaptchaSolver(object):
    """三级验证码识别器：打码平台 API -> ddddocr -> 终端手输。"""

    def __init__(self, cfg=None, log=None):
        self.cfg = cfg or {}
        self.log = log or print
        self._ocr = None
        self._ocr_tried = False

    def solve(self, image_b64, encode_captcha=None):
        """按优先级尝试识别 Base64 编码的验证码图片。"""
        code = self._via_api(image_b64)
        if code:
            return code
        code = self._via_ddddocr(image_b64)
        if code:
            return code
        return self._via_human(image_b64)

    def _via_api(self, image_b64):
        url = self.cfg.get("api_url")
        if not url:
            return None
        try:
            r = requests.post(url, json={"image": image_b64}, timeout=20)
            data = r.json()
            code = (data.get("code") or data.get("result") or data.get("data") or "").strip()
            if code:
                self.log("[captcha] 打码平台返回: %s" % code)
                return code
        except Exception as e:
            self.log("[captcha] 打码平台失败: %s" % e)
        return None

    def _via_ddddocr(self, image_b64):
        if self._ocr_tried and self._ocr is None:
            return None
        self._ocr_tried = True
        if self._ocr is None:
            try:
                import ddddocr  # noqa: F401
                self._ocr = ddddocr.DdddOcr(show_ad=False)
            except Exception:
                self._ocr = None
                return None
        try:
            code = self._ocr.classification(base64.b64decode(image_b64)).strip()
            if code:
                self.log("[captcha] ddddocr 识别: %s" % code)
                return code
        except Exception as e:
            self.log("[captcha] ddddocr 失败: %s" % e)
        return None

    def _via_human(self, image_b64):
        path = os.path.join(os.getcwd(), "captcha_%d.png" % int(time.time()))
        with open(path, "wb") as f:
            f.write(base64.b64decode(image_b64))
        self.log("[captcha] 验证码已保存: %s" % path)
        try:
            from PIL import Image
            Image.open(path).show()
        except Exception:
            pass
        return input("请输入验证码(4位): ").strip()
