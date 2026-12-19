# ucampus-multithread

面向 **U校园 5.0 / AI 版**（`ucloud.unipus.cn` + `ucontent.unipus.cn`）的多线程计时上报与任务点批量完成工具。

> [!WARNING]
> **免责声明**：本项目仅用于网络协议分析与 Python 并发编程的学习研究。使用者需自行遵守所在学校及平台的用户协议，
> 由此产生的账号风险、学业处分等一切后果由使用者自行承担。请勿用于商业用途或代他人刷课。

## 功能

- **多线程计时上报**：每条线程独立维护两条 Socket.IO 长连接（计时通道 + 页面活跃通道），断线自动重连
- **学习型任务点批量完成**：富文本 / 视频 / 词汇学习页等无题任务点，一次学习型提交即可记完成
- **计分任务点自动作答**：官方答案接口优先，缺失部分由 OpenAI 兼容模型补答，按播放器真实协议提交
- **限流保护**：全局提交间隔 + 命中 `600001/600002` 节流后整队冷却
- **答题卡导出**：把未完成计分任务点的官方答案导出为 JSON + Markdown

## 目录结构

```text
ucampus-multithread/
├── src/
│   ├── cli.py               命令行入口（scan / time / solve / export）
│   ├── config.py            接口常量、配置加载、线程安全日志
│   ├── captcha.py           验证码识别（打码平台 → ddddocr → 手动输入）
│   ├── socketio_client.py   手写的 Engine.IO v3 / Socket.IO v2 客户端
│   ├── ai_solver.py         OpenAI 兼容 AI 答题引擎（多模型降级）
│   ├── client.py            核心客户端：登录 / 课程 / 进度 / 题目解密 / 提交
│   ├── solver.py            批量完成任务点 + 限流器 + 答题卡导出
│   └── timer.py             多线程计时上报
├── run.sh               一键启动：自动创建 .venv 并安装依赖，再调用 src/cli.py
├── config.example.json  配置模板（复制为 config.json 使用）
├── requirements.txt
├── PROTOCOL.md          计分提交协议说明
└── LICENSE
```

运行时会在本地生成以下目录，均已被 `.gitignore` 忽略：

| 路径 | 内容 |
|---|---|
| `config.json` | 你的账号密码与 AI Key |
| `cookies/` | `x-annotator-auth-token` 缓存 |
| `logs/` | 运行日志（如配置了 `log_file`） |
| `answers/` | 导出的答题卡 / 提交失败的排查文件 |

## 安装

需要 Python 3.8+。

```bash
git clone <your-repo-url> ucampus-multithread
cd ucampus-multithread

python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./.venv/bin/playwright install chromium   # 首次抓取 annotator token 需要

cp config.example.json config.json        # 然后编辑 config.json
```

也可以直接执行 `./run.sh <子命令>`：首次运行会自动创建 `.venv` 并安装依赖（Chromium 仍需手动执行上面的 `playwright install`）。

## 配置

`config.json` 关键字段：

| 字段 | 说明 |
|---|---|
| `accounts` | 账号列表；默认使用第一个账号 |
| `accounts[].course_index` | 教程序号（见 `scan` 输出） |
| `threads_per_account` | 计时并发线程数 |
| `interval` / `burst` / `node_seconds` | 心跳间隔秒 / 每周期发包数 / 每节点停留秒 |
| `verify_ssl` | 是否校验 HTTPS / WSS 证书，默认 `true` |
| `captcha.api_url` | 可选，第三方打码平台地址 |
| `ai_base` / `ai_key` / `ai_models` | OpenAI 兼容接口地址、密钥、模型列表（按顺序降级） |

AI 配置也可以用环境变量提供：`UCAMP_AI_BASE` / `OPENAI_BASE_URL`、`UCAMP_AI_KEY` / `OPENAI_API_KEY`。

## 使用

```bash
./run.sh scan                                  # 登录，统计各单元未完成任务点
./run.sh time -t 8 --duration 600              # 8 线程计时上报 10 分钟
./run.sh solve --study-only -t 1 --gap 8       # 只完成学习型任务点
./run.sh solve --only-required -t 1 --gap 12   # 只完成必修任务点
./run.sh solve -t 2 --gap 10 --limit 5         # 小批量试跑
./run.sh export                                # 导出答题卡到 answers/
```

常用参数（`solve`）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `-t` | 3 | 并发线程；建议 1~3，超过 4 容易连续节流 |
| `--gap` | 8 | 全局提交最小间隔（秒） |
| `--cooldown` | 300 | 命中节流后整队暂停（秒） |
| `--unit` | — | 只处理某个单元，如 `u1` |
| `--limit` | 0 | 最多处理多少个任务点 |
| `--no-ai` / `--no-official` | — | 只用官方答案 / 只用 AI |

临时使用其他账号：`./run.sh scan --user 13800138000 --pass your_password`

首次运行会用无头浏览器抓取 `x-annotator-auth-token` 并缓存（有效期约一年）。如果抓取失败，设置 `UCAMP_HEADED=1` 显示浏览器窗口排查。

## 工作原理

### 计时上报

```text
通道 A（任务点计时，token = x-annotator-auth-token）
wss://ucontent.unipus.cn/unipusio/?uuid=<openid>&token=<annotator>&EIO=3&transport=websocket
  -> 40/userActivities?uuid=<openid>&token=<annotator>,
  -> 42/userActivities,<id>["start",{"module":"u1g37","tag1":"u1","tag2":"u1g2",...}]
  <- 43/userActivities,<id>[{"code":0,"msg":"ok","concurrent":1}]

通道 B（课程页活跃，token = SSO jwt）
wss://ucontent.unipus.cn/unipusiopoint/?uuid=<openid>&token=<jwt>&EIO=3&transport=websocket
  -> 42/userActivities,<id>["kick-v2",{"module":"cmgt","serviceId":"point",...}]
```

`module / tag1 / tag2` 分别是叶子节点 / 单元 / 小节，由 `CloudClient.micro_nodes()` 根据课程目录自动生成。

### 任务点提交

1. `GET /course/api/v3/content/{inst}/{node}/default/` 获取题目（AES-ECB 加密，key = `"1a2b3c4d" + k`）
2. 无子题 → 学习型提交（`submitType=2`，空 `quesDatas`）
3. 有子题 → 拉官方答案，缺失部分让 AI 补答 → 按真实协议组装计分提交（`submitType=1`）

字段细节见 [PROTOCOL.md](PROTOCOL.md)。

## 排错

| 现象 | 处理 |
|---|---|
| `SSO 登录失败: 需要验证码` | 配置 `captcha.api_url`，或 `pip install ddddocr`，否则会提示手动输入 |
| `没能抓到 x-annotator-auth-token` | 确认已执行 `playwright install chromium`；用 `UCAMP_HEADED=1` 观察页面 |
| `600001 / 600002 操作过于频繁` | 增大 `--gap`、降低 `-t`；工具会自动冷却 |
| `300100 题目数量不匹配` | 已自动降级为学习型提交，详情见 `answers/<node>.json` |
| 计时包全部失败 | 删除 `cookies/annotator_*.json` 后重新运行以重新抓取 token |
| macOS 报证书错误 | `pip install certifi`；仅在明确知道风险时把 `verify_ssl` 设为 `false` |

完成后请用 `scan` 复查进度，最终成绩以平台统计为准。

## 致谢

接口结构参考了以下开源项目：[z5882852/unipus-tool](https://github.com/z5882852/unipus-tool)、[Cyakw/unipus](https://github.com/Cyakw/unipus)、[uxudjs/UnipusAIAutoPlayer](https://github.com/uxudjs/UnipusAIAutoPlayer)。

## License

[MIT](LICENSE)
