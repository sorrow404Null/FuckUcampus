# -*- coding: utf-8 -*-
"""命令行入口：python src/cli.py <子命令> [参数]（或 ./run.sh <子命令> [参数]）。

面向 U校园 5.0 / AI 版（ucloud.unipus.cn + ucontent.unipus.cn）：
    scan     登录并统计课程目录、任务点完成情况
    time     多线程计时上报（unipusio + unipusiopoint 双通道）
    solve    批量完成未完成任务点（官方答案优先，AI 补缺）
    export   导出未完成计分任务点的官方答案为本地答题卡

示例：
    python src/cli.py scan
    python src/cli.py time -t 8 --duration 600
    python src/cli.py solve -t 2 --gap 10 --limit 5
    python src/cli.py scan --user 13800138000 --pass your_password
"""
import argparse
import os
import sys

from ai_solver import LLM
from client import CloudClient
from config import Logger, load_config
from solver import BatchRunner, export_answers
from timer import TimerFarm


def _get_client(args, cfg, log):
    """登录 → 拉教程列表 → 选课 → 读取缓存 token，返回就绪的 CloudClient。"""
    accounts = [a for a in (cfg.get("accounts") or []) if isinstance(a, dict)]
    if args.user:
        acc = next(
            (a for a in accounts if args.user in (a.get("username"), a.get("name"))),
            {},
        )
        user = acc.get("username") or args.user
        pwd = args.password or acc.get("password")
    else:
        acc = accounts[0] if accounts else {}
        user = acc.get("username")
        pwd = args.password or acc.get("password")
    if not user or not pwd:
        raise SystemExit("缺少账号：请使用 --user/--pass，或在 config.json 的 accounts[0] 中配置")

    c = CloudClient(
        user,
        pwd,
        cache_dir=cfg.get("cookie_dir", "cookies"),
        log=log,
        captcha_cfg=cfg.get("captcha"),
        verify_ssl=bool(cfg.get("verify_ssl", True)),
    ).login()
    c.load_courses()

    # 注意：--course-index 0 是合法值，不能用 `or` 判断
    if args.course_index is not None:
        idx = args.course_index
    elif acc.get("course_index") is not None:
        idx = acc["course_index"]
    else:
        idx = (cfg.get("course") or {}).get("index", 0)

    c.pick_course(
        index=int(idx or 0),
        instance_id=args.instance_id,
        course_resource_id=args.course_resource_id,
    )
    c.load_token()
    return c


def _ensure_token(c, log):
    """首次运行时用 Playwright 抓取 annotator token（UCAMP_HEADED=1 可显示浏览器窗口）。"""
    if not c.annotator:
        log("[cloud] 抓取 x-annotator-auth-token …")
        c.harvest_token(headless=not os.environ.get("UCAMP_HEADED"))
    return c.annotator


def _build_llm(args, cfg, log):
    models = [args.model] if args.model else (cfg.get("ai_models") or None)
    return LLM(
        base=args.ai_base or cfg.get("ai_base") or None,
        key=args.ai_key or cfg.get("ai_key") or None,
        models=models,
        log=log,
        verify_ssl=bool(cfg.get("verify_ssl", True)),
    )


def _study_only_filter(c, todo):
    """筛出学习型任务点（富文本 / 视频 / 音频 / 故事线），无需答题。"""
    groups = {}

    def walk(o):
        if isinstance(o, dict):
            if o.get("role") == "group" and o.get("url"):
                groups[o["url"]] = o
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(c.catalog())
    study_bases = ("v3richText", "v3video", "v3storyline", "v3audio")
    return [
        x for x in todo
        if groups.get(x[0], {}).get("base") in study_bases
        or groups.get(x[0], {}).get("tab_type") in ("text", "video")
    ]


# ===========================================================================
# 子命令实现
# ===========================================================================
def cmd_scan(args, cfg, log):
    c = _get_client(args, cfg, log)
    _ensure_token(c, log)
    micros = c.micro_nodes()
    leafs = c.leafs()
    todo = {k: v for k, v in leafs.items() if not v["pass"]}
    log("=" * 60)
    log("教程: %s | 目录叶子 %d | 任务点 %d | 未完成 %d" % (
        c.course.get("name"), len(micros), len(leafs), len(todo)
    ))
    by_unit = {}
    for v in todo.values():
        by_unit[v["unit"]] = by_unit.get(v["unit"], 0) + 1
    for u in sorted(by_unit, key=lambda x: (len(x or ""), x or "")):
        log("  %-4s 未完成 %d" % (u, by_unit[u]))
    log("=" * 60)
    return 0


def cmd_time(args, cfg, log):
    c = _get_client(args, cfg, log)
    _ensure_token(c, log)
    micros = c.micro_nodes()
    if not micros:
        log("目录为空，无法计时")
        return 1

    duration = args.duration if args.duration is not None else cfg.get("duration", 0)
    tcfg = {
        "interval": args.interval if args.interval is not None else cfg.get("interval", 5),
        "burst": args.burst if args.burst is not None else cfg.get("burst", 2),
        "node_seconds": args.node_seconds if args.node_seconds is not None else cfg.get("node_seconds", 300),
        "verify_ssl": cfg.get("verify_ssl", True),
    }
    farm = TimerFarm(c, micros, tcfg, log)
    threads = max(1, int(args.threads or cfg.get("threads_per_account", 8) or 1))
    st = farm.run(
        threads=threads,
        duration=float(duration or 0),
    )
    with st["lock"]:
        snap = {
            k: dict(v) if isinstance(v, dict) else v
            for k, v in st.items()
            if k != "lock"
        }
    log("[timer] 结束：%s" % snap)
    return 0


def cmd_solve(args, cfg, log):
    c = _get_client(args, cfg, log)
    _ensure_token(c, log)
    leafs = c.leafs()
    todo = [(k, v["unit"]) for k, v in leafs.items() if not v["pass"]]
    if args.study_only:
        todo = _study_only_filter(c, todo)
        log("[solve] 只跑学习型任务点：%d 个" % len(todo))
    if args.unit:
        todo = [x for x in todo if x[1] == args.unit]
    if args.only_required:
        todo = [x for x in todo if leafs[x[0]]["required"]]
    if args.limit and args.limit > 0:
        todo = todo[:args.limit]

    log("[solve] 待完成 %d 个任务点，并发 %d，提交间隔 %.0fs" % (len(todo), args.threads, args.gap))
    if not todo:
        log("[solve] 没有待完成的任务点")
        return 0

    use_ai = not args.no_ai
    llm = _build_llm(args, cfg, log) if use_ai else None
    runner = BatchRunner(c, llm, {
        "threads": args.threads,
        "gap": args.gap,
        "cooldown": args.cooldown,
        "use_official": not args.no_official,
        "use_ai": use_ai,
        "max_rounds": args.max_rounds,
    }, log)
    ok, manual, failed = runner.run(todo)
    runner.verify()
    log("[solve] 完成 %d | 学习型兜底 %d | 失败 %d" % (len(ok), len(manual), len(failed)))
    if failed:
        log("[solve] 失败列表: %s" % failed[:20])
    return 0 if not failed else 2


def cmd_export(args, cfg, log):
    c = _get_client(args, cfg, log)
    _ensure_token(c, log)
    export_answers(c, output_dir=args.output, threads=args.threads, log=log)
    return 0


# ===========================================================================
# 参数解析
# ===========================================================================
def _add_common_args(p):
    p.add_argument("--user", help="手机号 / 用户名（缺省读 config.json accounts[0]）")
    p.add_argument("--pass", dest="password", help="密码")
    p.add_argument("--course-index", dest="course_index", type=int, help="教程序号（见 scan 输出）")
    p.add_argument("--instance-id", dest="instance_id", help="直接指定课程 instanceId")
    p.add_argument("--course-resource-id", dest="course_resource_id", help="直接指定课程资源 ID")
    return p


def build_parser():
    p = argparse.ArgumentParser(prog="ucampus", description="U校园 5.0 多线程计时与自动答题工具")
    p.add_argument("-c", "--config", default="config.json", help="配置文件路径（默认 config.json）")
    sub = p.add_subparsers(dest="cmd")

    _add_common_args(sub.add_parser("scan", help="登录并统计课程 / 任务点完成情况"))

    pt = _add_common_args(sub.add_parser("time", help="多线程计时上报"))
    pt.add_argument("-t", "--threads", type=int, help="并发流水线数")
    pt.add_argument("--interval", type=float, help="心跳间隔秒")
    pt.add_argument("--burst", type=int, help="每个心跳周期发包数")
    pt.add_argument("--node-seconds", dest="node_seconds", type=float, help="每个节点停留秒")
    pt.add_argument("--duration", type=float, default=None, help="总运行时长秒，0=直到 Ctrl-C")

    ps = _add_common_args(sub.add_parser("solve", help="批量完成未完成任务点"))
    ps.add_argument("-t", "--threads", type=int, default=3, help="并发线程数（建议 1~3，过高易触发节流）")
    ps.add_argument("--gap", type=float, default=8.0, help="全局提交间隔秒（防节流）")
    ps.add_argument("--cooldown", type=float, default=300.0, help="命中节流后整队暂停秒数")
    ps.add_argument("--max-rounds", dest="max_rounds", type=int, default=4, help="单任务点最大重试次数")
    ps.add_argument("--limit", type=int, default=0, help="最多处理多少个任务点（0=不限）")
    ps.add_argument("--unit", help="只处理指定单元，如 u1")
    ps.add_argument("--only-required", action="store_true", help="只处理必修任务点")
    ps.add_argument("--study-only", action="store_true", help="只处理学习型任务点（无需答题）")
    ps.add_argument("--model", help="指定单个 AI 模型（覆盖 config.json ai_models）")
    ps.add_argument("--ai-key", dest="ai_key", help="AI API Key（覆盖 config.json ai_key）")
    ps.add_argument("--ai-base", dest="ai_base", help="OpenAI 兼容接口地址（覆盖 config.json ai_base）")
    ps.add_argument("--no-official", action="store_true", help="不使用官方答案接口，纯 AI")
    ps.add_argument("--no-ai", action="store_true", help="只使用官方答案，不调用 AI")

    pe = _add_common_args(sub.add_parser("export", help="导出未完成计分任务点的官方答案"))
    pe.add_argument("--output", default="answers", help="输出目录（默认 answers/，已被 .gitignore 忽略）")
    pe.add_argument("-t", "--threads", type=int, default=3, help="并发线程数")

    return p


COMMANDS = {
    "scan": cmd_scan,
    "time": cmd_time,
    "solve": cmd_solve,
    "export": cmd_export,
}


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd not in COMMANDS:
        parser.print_help()
        return 2

    cfg = load_config(args.config)
    log = Logger(cfg.get("log_file"))
    try:
        return COMMANDS[args.cmd](args, cfg, log)
    finally:
        log.close()


if __name__ == "__main__":
    sys.exit(main())
