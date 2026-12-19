# 计分提交协议说明

本文记录 U校园 5.0 播放器发出的计分提交请求（`POST /course/api/v3/newExploration/submit`）的字段结构，
对应实现见 [`src/client.py`](src/client.py) 的 `CloudClient.build_submit_body()` 和 [`src/solver.py`](src/solver.py) 的 `BatchRunner`。

> 下文所有 ID 均为占位符。

## 请求体示例

```json
{
  "quesDatas": [
    {
      "instanceId": "<item-id>",
      "answer": "{\"value\":[],\"children\":[{\"value\":[\"c\"],\"isDone\":true}],\"progress\":{\"0\":false},\"record\":{\"url\":\"\"}}",
      "context": "{\"state\":\"submitted\"}",
      "contextVersion": 1,
      "answerVersion": 1
    }
  ],
  "groupId": "<node, 如 u1g205>",
  "isCompleted": [true],
  "thirdPartyJudges": "[{\"value\":\"c\",\"question_type\":\"basic-scoop-content\",\"reply_type\":\"fillblank\",\"versions\":{\"course\":<course-version>,\"group\":1,\"template\":1,\"answer\":3,\"content\":0},\"payloads\":[]}]",
  "submitType": 1,
  "hideLoading": false,
  "associationGroupId": "",
  "courseId": "course-v2:<org>+<course>+<version>",
  "openId": "<your-openid>",
  "version": "default"
}
```

## 字段规则

| 字段 | 规则 |
|---|---|
| `quesDatas` 条数 | = 题目 **item** 数（content 接口返回的 item 个数），不是空格数 |
| `quesDatas[].instanceId` | = item 的 `id`（转字符串），不是 `quesId` |
| `quesDatas[].answer` | JSON **字符串**：`{"value":[],"children":[{"value":[答案],"isDone":true}...],"progress":{"0":false},"record":{"url":""}}` |
| `quesDatas[].answerVersion` | = 该 item 的子题数 |
| `isCompleted` | 长度 = **子题 / 空格总数**（每个 child 一条）；只按 item 数给会返回 `300100 题目数量不匹配` |
| `thirdPartyJudges` | JSON 字符串，每个子题一条：`value / question_type / reply_type / versions / payloads` |
| `versions.course` | = `GET /course/api/course/{inst}/default` 返回的 `version` |

## 两种提交类型

| `submitType` | 用途 | 说明 |
|---|---|---|
| `1` | 计分提交 | 有题任务点；服务端会校验题目数量并判分 |
| `2` | 学习型提交 | 无题任务点（富文本 / 视频 / 词汇学习页等）；`quesDatas` 为空即可记完成 |

## 常见返回码

| code | 含义 | 处理方式 |
|---|---|---|
| `0` | 成功 | — |
| `300100` | 题目数量不匹配 | 检查 `quesDatas` / `isCompleted` 条数；工具会降级为学习型提交并把详情写到 `answers/<node>.json` |
| `600001` / `600002` | 操作过于频繁 | 全局暂停 `--cooldown` 秒后继续（默认 300s） |

## 答案来源

1. 官方答案接口：`GET /course/api/v3/answer/{inst}/{node}/default`（AES-ECB 加密，与 content 接口同一个 key）
2. 官方答案缺失时：调用 OpenAI 兼容模型补答（见 [`src/ai_solver.py`](src/ai_solver.py)）
