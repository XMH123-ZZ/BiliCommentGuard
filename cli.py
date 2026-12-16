"""命令行入口（无 GUI 也能跑，适合挂 Windows 任务计划做无人值守）。

用法：
  python cli.py doctor                       # 环境自检
  python cli.py check                        # 自动校验登录是否还有效（0=有效）
  python cli.py check --watch --interval 10  # 常驻盯登录态
  python cli.py login                        # 扫码登录（终端里出二维码）
  python cli.py login --manual               # 手动粘贴 Cookie
  python cli.py videos                       # 列出自己的稿件
  python cli.py scan --all                   # 扫描全部稿件，只出报表
  python cli.py scan --bv BV1abc,BV2def --out scan.csv
  python cli.py scan --bv BV1abc --hits-only
  python cli.py delete --from scan.csv       # 默认演练
  python cli.py delete --from scan.csv --apply
  python cli.py run --all --apply --yes      # 扫描 + 直接删（危险，慎用）
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bcg import api, homepick, login, qr  # noqa: E402
from bcg.http import BiliError, Session, has_curl_cffi  # noqa: E402
from bcg.store import (Config, app_dir, clear_pointer, describe_home,  # noqa: E402
                       reset_home_cache, write_pointer)
from bcg.worker import DeleteJob, Row, ScanJob  # noqa: E402

CSV_HEADER = ["bv", "oid", "rpid", "uid", "uname", "content",
              "hits", "matched", "ai", "verdict", "action", "result"]


def make_session(cfg: Config) -> Session:
    sessdata = str(cfg.get("account.sessdata", "")).strip()
    jct = str(cfg.get("account.bili_jct", "")).strip()
    if not sessdata or not jct:
        raise SystemExit("还没配 Cookie。先运行 python cli.py login 按提示填写，或手动改 data/config.json")
    session = Session(
        sessdata=sessdata, bili_jct=jct,
        buvid3=str(cfg.get("account.buvid3", "")),
        buvid4=str(cfg.get("account.buvid4", "")),
    )
    session.ensure_buvid()
    return session


def printer(event: dict[str, Any]) -> None:
    kind = event.get("type")
    if kind == "log":
        level = event.get("level", "info")
        mark = {"error": "✗", "warning": "!"}.get(level, "·")
        print(f"{mark} {event.get('message')}", flush=True)
    elif kind == "row":
        row: Row = event["data"]
        if row.matched and not row.skip_reason:
            print(f"    命中 {row.rpid} [{row.uname}] {row.content[:60]} "
                  f"→ {','.join(row.hits)}", flush=True)
    elif kind == "row_update":
        row: Row = event["data"]
        print(f"    {row.rpid} → {row.result}", flush=True)
    elif kind == "progress":
        total = event.get("total") or 0
        if total:
            print(f"    进度 {event.get('current')}/{total}", flush=True)


def cmd_check(args) -> int:
    """自动校验登录态：给任务计划当守门员用。

    默认查一次，退出码 0=有效、1=失效/未配置；
    --watch 常驻，每隔一段时间复查，失效也只是打日志（方便自己盯）。
    """
    import time

    cfg = Config()
    sess = str(cfg.get("account.sessdata", "")).strip()
    jct = str(cfg.get("account.bili_jct", "")).strip()
    if not sess or not jct:
        print("✗ 还没配 Cookie：先 python cli.py login")
        return 1

    while True:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            me = api.get_nav(make_session(cfg))
        except BiliError as exc:
            print(f"✗ {now} 登录校验失败：{exc}")
            ok = False
        else:
            ok = bool(me and me.get("mid"))
            if ok:
                cfg.set("account.mid", me["mid"])
                cfg.set("account.uname", me["uname"])
                cfg.save()
                print(f"✓ {now} 登录有效：{me['uname']}（UID {me['mid']}，Lv{me['level']}）")
            else:
                print(f"✗ {now} Cookie 不是有效登录态，需要重新扫码：python cli.py login")
        if not args.watch:
            return 0 if ok else 1
        try:
            time.sleep(max(1, args.interval) * 60)
        except KeyboardInterrupt:
            print("已退出监听")
            return 0


def cmd_doctor(_args) -> int:
    print("== 环境自检 ==")
    print(f"Python      : {sys.version.split()[0]}")
    print(f"requests    : OK")
    print(f"curl_cffi   : {'已安装' if has_curl_cffi() else '未安装（可选）'}")
    try:
        import tkinter
        print(f"tkinter     : OK（GUI 可用）")
    except Exception:
        print("tkinter     : 缺失，只能用 CLI")
    print(f"数据目录    : {app_dir()}")
    cfg = Config()
    print(f"配置文件    : {cfg.path} {'（已存在）' if cfg.path.exists() else '（首次运行会生成）'}")
    print(f"Cookie      : {'已配置' if cfg.get('account.sessdata') else '未配置'}")
    print(f"默认演练    : {cfg.get('delete.dry_run')}")
    return 0


def _commit_login(cfg: Config, cookies: dict[str, str],
                  buvid3: str = "", buvid4: str = "") -> int:
    """把扫码/手填得到的 Cookie 落盘，再真登一次确认可用。"""
    sess = (cookies.get("SESSDATA") or "").strip()
    jct = (cookies.get("bili_jct") or "").strip()
    if not sess or not jct:
        print("✗ Cookie 不完整（缺 SESSDATA 或 bili_jct）")
        return 1
    cfg.set("account.sessdata", sess)
    cfg.set("account.bili_jct", jct)
    if buvid3:
        cfg.set("account.buvid3", buvid3)
    if buvid4:
        cfg.set("account.buvid4", buvid4)
    cfg.save()

    session = make_session(cfg)
    try:
        me = api.get_nav(session)
    except BiliError as exc:
        print(f"✗ 校验失败：{exc}")
        return 1
    cfg.set("account.mid", me["mid"])
    cfg.set("account.uname", me["uname"])
    cfg.set("account.buvid3", session.buvid3)
    cfg.set("account.buvid4", session.buvid4)
    cfg.save()
    print(f"✓ 已登录：{me['uname']}（UID {me['mid']}，Lv{me['level']}）")
    return 0


def _login_manual(cfg: Config) -> int:
    print("从浏览器 F12 → Application → Cookies 复制下面两个值（回车留空则沿用原值）：")
    sess = input("SESSDATA: ").strip() or str(cfg.get("account.sessdata", ""))
    jct = input("bili_jct : ").strip() or str(cfg.get("account.bili_jct", ""))
    if not sess or not jct:
        print("两个值都必须有")
        return 1
    return _commit_login(cfg, {"SESSDATA": sess, "bili_jct": jct})


def _login_qr(cfg: Config) -> int:
    session = Session(
        buvid3=str(cfg.get("account.buvid3", "")),
        buvid4=str(cfg.get("account.buvid4", "")),
    )
    session.ensure_buvid()
    print("正在申请登录二维码…")
    try:
        ticket = login.generate(session)
    except BiliError as exc:
        print(f"✗ 取二维码失败：{exc}")
        return 1

    try:
        matrix = qr.encode(ticket.url, ecc="M")
    except qr.QrError as exc:
        print(f"✗ 二维码生成失败：{exc}")
        return 1

    print()
    print(qr.to_ansi(matrix, quiet=2))
    print("\n打开手机客户端 → 右上角「扫一扫」→ 确认登录。二维码 3 分钟内有效。")
    print(f"（万一终端扫不出来，把这条链接自己转成二维码也行：{ticket.url}）\n")

    last = {"text": ""}

    def show(status: login.QrStatus) -> None:
        text = login.STATUS_TEXT.get(status.status, status.message)
        if text != last["text"]:
            last["text"] = text
            print(f"  → {text}", flush=True)

    status = login.wait_for_login(session, ticket, on_status=show)
    if not status.ok:
        print(f"✗ {status.message or '登录未完成'}，请重试")
        return 1
    return _commit_login(cfg, status.cookies, session.buvid3, session.buvid4)


def cmd_login(args) -> int:
    cfg = Config()
    manual = bool(getattr(args, "manual", False))
    if not manual:
        print("登录方式：")
        print("  1) 扫码登录（推荐，直接回车）")
        print("  2) 手动粘贴浏览器 Cookie")
        manual = input("请选择 [1/2]：").strip() == "2"
    return _login_manual(cfg) if manual else _login_qr(cfg)


def cmd_videos(args) -> int:
    cfg = Config()
    session = make_session(cfg)
    if not cfg.get("account.mid"):
        me = api.get_nav(session)
        cfg.set("account.mid", me["mid"])
        cfg.save()
    mid = int(cfg.get("account.mid"))
    total = 0
    for pn in range(1, args.pages + 1):
        page = api.list_own_videos(session, mid, pn, 30)
        if not page:
            break
        for item in page:
            total += 1
            print(f"{item['bvid']}  评论 {item['comment']:>5}  播放 {item['play']:>8}  {item['title']}")
    print(f"\n共 {total} 个稿件")
    return 0


def _targets_from_args(cfg: Config, session: Session, args) -> list[dict[str, Any]]:
    if args.bv:
        return [{"bvid": b.strip().upper()} for b in args.bv.split(",") if b.strip()]
    if args.all:
        if not cfg.get("account.mid"):
            me = api.get_nav(session)
            cfg.set("account.mid", me["mid"])
            cfg.save()
        mid = int(cfg.get("account.mid"))
        targets = []
        for pn in range(1, args.pages + 1):
            page = api.list_own_videos(session, mid, pn, 30)
            if not page:
                break
            targets.extend({"bvid": item["bvid"]} for item in page)
        return targets
    return []


def _write_rows(path: Path, rows: list[Row]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as fp:
        writer = csv.writer(fp)
        writer.writerow(CSV_HEADER)
        for row in rows:
            writer.writerow([
                row.bvid, row.oid, row.rpid, row.uid, row.uname, row.content,
                "|".join(row.hits), int(row.matched), row.ai_verdict,
                row.verdict, row.action, row.result,
            ])


def _read_rows(path: Path) -> list[Row]:
    rows: list[Row] = []
    with path.open("r", encoding="utf-8-sig") as fp:
        for item in csv.DictReader(fp):
            rows.append(Row(
                bvid=item["bv"], oid=int(item["oid"] or 0), rpid=int(item["rpid"] or 0),
                uid=int(item["uid"] or 0), uname=item["uname"], content=item["content"],
                hits=[h for h in (item.get("hits") or "").split("|") if h],
                matched=item.get("matched") in ("1", "True", "true"),
                ai_verdict=item.get("ai", ""), result=item.get("result", ""),
            ))
    return rows


def cmd_scan(args) -> int:
    cfg = Config()
    session = make_session(cfg)
    me_mid = int(cfg.get("account.mid") or api.get_nav(session)["mid"])
    targets = _targets_from_args(cfg, session, args)
    if not targets:
        print("没有可扫的稿件：用 --all 或 --bv BV1,BV2")
        return 1

    print(f"扫描 {len(targets)} 个稿件…")
    job = ScanJob(session, cfg, printer, incremental=not getattr(args, "full", False))
    rows = job.run(targets, me_mid)

    hits = [r for r in rows if r.matched and not r.skip_reason]
    print(f"\n扫描完成：{len(rows)} 条评论，命中 {len(hits)} 条")

    out = Path(args.out) if args.out else (app_dir() / f"scan_{datetime.now():%Y%m%d_%H%M%S}.csv")
    _write_rows(out, rows)
    print(f"报表已写入：{out}")

    if args.hits_only:
        print("\n== 命中明细 ==")
        for row in hits:
            print(f"{row.bvid}  {row.rpid}  [{row.uname}]  {row.content[:70]}  → {','.join(row.hits)}")
    return 0


def cmd_daily(args) -> int:
    """每天自动扫一遍：评论 + 可选弹幕，写库并出当天日报。

    计划任务里就跑这一条。退出码：0 成功（或本次被租约跳过）/ 2 失败。
    """
    from bcg import daily as daily_mod
    from bcg.db import DB

    cfg = Config()
    db = DB()
    res = daily_mod.scan_once(cfg, db, danmaku=not getattr(args, "no_danmaku", False),
                              emit=printer)
    print(f"上次结果：{res.get('started')} → {res.get('finished')}"
          f"（{res.get('elapsed')} 秒）")
    if res.get("skipped"):
        print(res["skipped"])
        return 0
    if not res.get("ok"):
        print(f"自动扫描失败：{res.get('error') or '未知错误'}")
        return 2
    print(f"评论 {res['comments']} 条，弹幕 {res['danmaku']} 条，已写库")
    data = res.get("report") or {}
    if data:
        print(daily_mod.report.summary_line(data))
        print(f"日报：{app_dir() / 'reports'}")
    return 0


def cmd_report(args) -> int:
    """看某天 / 某周 / 某月的统计；--save 顺便把文件写到 data\\reports。"""
    from datetime import date as _date

    from bcg import report as report_mod
    from bcg.db import DB

    day = _date.today()
    if getattr(args, "date", ""):
        try:
            day = _date.fromisoformat(str(args.date))
        except ValueError:
            print(f"日期格式不对：{args.date}（要 YYYY-MM-DD）")
            return 2
    period = str(getattr(args, "period", "day") or "day").lower()
    if period not in report_mod.PERIODS:
        print(f"周期只能是 day / week / month，收到的是：{period}")
        return 2
    db = DB()
    if getattr(args, "save", False):
        jp, mp, _r = report_mod.save(db, day, period)
        print(f"已导出：{jp}\n        {mp}")
    r = report_mod.collect(db, day, period)
    print(report_mod.summary_line(r))
    if r["videos_hit"]:
        print("\n稿件\t评论\t评论人数\t弹幕\t弹幕人数")
        for v in r["videos_hit"]:
            print(f"{v['title'] or v['bvid']}（{v['bvid']}）\t{v['comments']}\t"
                  f"{v['comment_people']}\t{v['danmaku']}\t{v['danmaku_people']}")
    return 0


def cmd_delete(args) -> int:
    cfg = Config()
    session = make_session(cfg)
    me = api.get_nav(session)
    if args.from_file:
        rows = _read_rows(Path(args.from_file))
    else:
        targets = _targets_from_args(cfg, session, args)
        if not targets:
            print("需要 --from scan.csv 或 --bv BV1,BV2")
            return 1
        print("未指定报表，先扫一遍再删…")
        rows = ScanJob(session, cfg, printer,
                       incremental=not getattr(args, "full", False)).run(targets, me["mid"])

    todo = [r for r in rows if r.matched and not r.skip_reason and r.result != "ok"]
    if not todo:
        print("没有待删除的评论")
        return 0

    apply = bool(args.apply)
    if apply and not args.yes:
        print(f"即将真实删除 {len(todo)} 条，不可恢复。")
        if input("确认请输入 YES：").strip() != "YES":
            print("已取消")
            return 1

    stats = DeleteJob(session, cfg, printer).run(todo, me["mid"], dry_run=not apply)
    print(f"\n{'演练' if not apply else '删除'}完成：成功 {stats['ok']}，"
          f"跳过 {stats['skip']}，失败 {stats['fail']}")
    if not apply:
        print("这是演练。加 --apply --yes 才会真正删除。")
    return 0


def cmd_run(args) -> int:
    args.from_file = None
    if cmd_scan(argparse.Namespace(**{**vars(args), "hits_only": False, "out": None})) != 0:
        return 1
    return cmd_delete(args)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bili-comment-guard",
        description="评论区管家（UP 主自用）：扫描自己稿件下的违规评论并按规则清理。",
    )
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("doctor", help="环境自检").set_defaults(func=cmd_doctor)
    pc = sub.add_parser("check", help="自动校验登录是否还有效（退出码 0=有效）")
    pc.add_argument("--watch", action="store_true", help="常驻，每隔一段时间复查")
    pc.add_argument("--interval", type=int, default=10, help="复查间隔（分钟），默认 10")
    pc.set_defaults(func=cmd_check)
    p_login = sub.add_parser("login", help="扫码登录（或 --manual 手动粘 Cookie）")
    p_login.add_argument("--manual", action="store_true", help="不用扫码，手动粘贴 Cookie")
    p_login.set_defaults(func=cmd_login)

    pv = sub.add_parser("videos", help="列出自己的稿件")
    pv.add_argument("--pages", type=int, default=3)
    pv.set_defaults(func=cmd_videos)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--all", action="store_true", help="扫描全部稿件")
    common.add_argument("--bv", type=str, default="", help="指定 BV，逗号分隔")
    common.add_argument("--pages", type=int, default=3, help="拉取稿件列表的页数")
    common.add_argument("--full", action="store_true",
                        help="全量重扫：忽略增量断点，把旧评论也过一遍")

    ps = sub.add_parser("scan", parents=[common], help="扫描并出报表")
    ps.add_argument("--out", type=str, default="", help="报表路径")
    ps.add_argument("--hits-only", action="store_true", help="额外打印命中明细")
    ps.set_defaults(func=cmd_scan)

    pd = sub.add_parser("delete", parents=[common], help="按报表或现扫结果删除")
    pd.add_argument("--from", dest="from_file", type=str, default="", help="读取 scan 生成的 CSV")
    pd.add_argument("--apply", action="store_true", help="真正删除（否则只演练）")
    pd.add_argument("--yes", action="store_true", help="跳过确认")
    pd.set_defaults(func=cmd_delete)

    pr = sub.add_parser("run", parents=[common], help="扫描 + 删除 一条龙")
    pr.add_argument("--apply", action="store_true")
    pr.add_argument("--yes", action="store_true")
    pr.set_defaults(func=cmd_run, from_file=None)

    ph = sub.add_parser("home", help="查看 / 指定数据目录（换盘、换设备用）")
    ph.add_argument("--set", type=str, default="",
                    help="把数据目录指到这个路径（写进程序目录的 bcg.home）")
    ph.add_argument("--clear", action="store_true", help="删掉指针，回到默认定位")
    ph.set_defaults(func=cmd_home)

    pdl = sub.add_parser("daily", help="自动扫一遍（评论 + 弹幕）并出当天日报，给计划任务用")
    pdl.add_argument("--no-danmaku", action="store_true", help="这次不拉弹幕")
    pdl.set_defaults(func=cmd_daily)

    prep = sub.add_parser("report", help="看某天/某周/某月的统计（今天默认）")
    prep.add_argument("--date", type=str, default="", help="YYYY-MM-DD")
    prep.add_argument("--period", type=str, default="day",
                      choices=["day", "week", "month"], help="统计周期，默认 day")
    prep.add_argument("--save", action="store_true", help="同时导出 json/md 到 data\\reports")
    prep.set_defaults(func=cmd_report)

    return p


def cmd_home(args) -> int:
    """数据目录：看一眼现在用哪个，或者换一个。"""
    if args.set:
        try:
            p = write_pointer(args.set)
        except OSError as exc:
            print(f"✗ 指针写不进去：{exc}")
            return 2
        reset_home_cache()
        print(f"✓ 指针已写入 {p}")
    if args.clear:
        print("✓ 指针已删除" if clear_pointer() else "指针本来就不存在")
        reset_home_cache()

    info = describe_home()
    why = {
        "env": "环境变量 BCG_HOME",
        "pointer": "程序目录里的 bcg.home 指针",
        "portable": "程序目录里的 data/bcg.db（便携模式）",
        "default": "默认用户目录",
    }.get(info["source"], info["source"])
    print(f"数据目录：{info['data']}")
    print(f"来源    ：{why}")
    print(f"数据库  ：{'有' if info['db_exists'] else '还没有（首次运行会建）'}  {info['db']}")
    print(f"指针文件：{info['pointer']}")
    others = [c for c in info["candidates"]
              if c["has_db"] and c["data"] != info["data"]]
    if others:
        if info["db_exists"]:
            print("\n这台机器上另外还有库：")
        else:
            print("\n⚠ 当前目录还没有库，但下面这些位置有（别急着用，先确认要哪一个）：")
        for c in others:
            print(f"  · {c['data']}  （{c['note']}）")
        print("要换过去：python cli.py home --set <目录>")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    # 命令行是无人值守场景：发现冲突不自作主张建空库，直接用已有的那个
    if args.cmd != "home":
        try:
            homepick.bootstrap(interactive=False)
        except SystemExit:
            raise
        except Exception:
            pass
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\n已中断")
        return 130
    except BiliError as exc:
        print(f"✗ 平台接口报错：{exc}")
        return 2
    except (BrokenPipeError, OSError):
        # 输出被管道提前关掉（例如 | head）时安静退出，别甩一堆 traceback
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
