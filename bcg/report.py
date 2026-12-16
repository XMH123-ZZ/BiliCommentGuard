"""日报：按天统计自己稿件下的新评论、新弹幕，以及各有多少人。

口径固定三条，写死了不改：

1. 「今天」按 `ctime`（评论/弹幕的真实发布时间，秒）落在 [d0, d1)，
   不按扫描时间。补扫三天前的旧评论不会算进今天，冷启动也不会把历史
   全算成今天。
2. 人数按 `uid` 去重，且排除 `uid=0` —— 那是注销/匿名账号，算成人没意义。
3. 评论和弹幕分两个数字报，不合成一个。同一句话在两处发，也是两个人次。

只读不写：这个模块除了导出 json/md，不碰 results 表。
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .store import app_dir

REPORT_DIR = "reports"


def day_bounds(day: date) -> tuple[int, int]:
    """本地时区某一天的 [起, 止) 时间戳（秒）。"""
    start = datetime.combine(day, datetime.min.time())
    end = start + timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


# 三档统计周期。周是自然周（周一到周日），月是自然月 —— 跟 B 站后台
# 那种「最近 7 天」不一样，理由是自己数「这周涨了多少」时不用记着滚动窗口。
PERIODS = ("day", "week", "month")
PERIOD_LABEL = {"day": "日", "week": "周", "month": "月"}


def period_bounds(day: date, period: str = "day") -> tuple[int, int, str, str]:
    """按周期算 [起, 止) 和给人看的范围。

    Returns:
        (start_ts, end_ts, 起日期, 止日期)，日期都是 ISO 字符串。
    """
    if period not in PERIODS:
        period = "day"
    if period == "week":
        start = day - timedelta(days=day.weekday())
        end = start + timedelta(days=7)
    elif period == "month":
        start = day.replace(day=1)
        end = (start.replace(year=start.year + 1, month=1) if start.month == 12
               else start.replace(month=start.month + 1))
    else:
        start = day
        end = day + timedelta(days=1)
    # end 是开区间，展示时回退一天
    last = end - timedelta(days=1)
    return (int(datetime.combine(start, datetime.min.time()).timestamp()),
            int(datetime.combine(end, datetime.min.time()).timestamp()),
            start.isoformat(), last.isoformat())


def shift(day: date, period: str = "day", n: int = -1) -> date:
    """往前/往后挪一个周期，用来翻看历史。

    日挪一天、周挪七天、月挪到上/下一个月的 1 号（1 号最省心，不用管
    31 号跳到 2 月这种坑）。
    """
    if period == "week":
        return day + timedelta(days=7 * n)
    if period == "month":
        month = day.month - 1 + n              # 0 基数，方便进退位
        year = day.year + month // 12
        month = month % 12 + 1
        return date(year, month, 1)
    return day + timedelta(days=n)


def _zero() -> dict[str, int]:
    return {"comments": 0, "danmaku": 0, "comment_people": 0,
            "danmaku_people": 0, "videos": 0, "videos_comment": 0,
            "videos_danmaku": 0}


def collect(db: Any, day: date | None = None,
            period: str = "day") -> dict[str, Any]:
    """某一天 / 某一周 / 某一月的数字。库是空的也返回一份全零，界面不用特判。"""
    day = day or date.today()
    period = period if period in PERIODS else "day"
    d0, d1, start_text, end_text = period_bounds(day, period)
    label = start_text if period == "day" else f"{start_text} ~ {end_text}"
    out: dict[str, Any] = {
        "day": day.isoformat(),
        "period": period,
        "period_label": PERIOD_LABEL[period],
        "label": label,
        "start_text": start_text,
        "end_text": end_text,
        "start": d0,
        "end": d1,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        **_zero(),
        "videos_hit": [],
    }

    rows = db.conn.execute(
        "SELECT kind, COUNT(*) AS n, COUNT(DISTINCT uid) AS people,"
        "       COUNT(DISTINCT CASE WHEN uid > 0 THEN uid END) AS people_real,"
        "       COUNT(DISTINCT bvid) AS videos"
        "  FROM results"
        " WHERE deleted = 0 AND ctime >= ? AND ctime < ?"
        " GROUP BY kind", (d0, d1)).fetchall()
    for r in rows:
        n = int(r["n"] or 0)
        people = int(r["people_real"] or 0)
        if r["kind"] == "comment":
            out["comments"] = n
            out["comment_people"] = people
            out["videos_comment"] = int(r["videos"] or 0)
        elif r["kind"] == "danmaku":
            out["danmaku"] = n
            out["danmaku_people"] = people
            out["videos_danmaku"] = int(r["videos"] or 0)

    # 稿件数按「今天有新评论或新弹幕」的稿件去重算，不是两种相加
    hit = db.conn.execute(
        "SELECT bvid, MAX(video_title) AS title,"
        "       SUM(kind = 'comment') AS c, SUM(kind = 'danmaku') AS d,"
        "       COUNT(DISTINCT CASE WHEN uid > 0 AND kind = 'comment'"
        "                          THEN uid END) AS cp,"
        "       COUNT(DISTINCT CASE WHEN uid > 0 AND kind = 'danmaku'"
        "                          THEN uid END) AS dp"
        "  FROM results"
        " WHERE deleted = 0 AND ctime >= ? AND ctime < ? AND bvid <> ''"
        " GROUP BY bvid"
        " ORDER BY (SUM(kind = 'comment') + SUM(kind = 'danmaku')) DESC, bvid",
        (d0, d1)).fetchall()
    out["videos_hit"] = [{
        "bvid": r["bvid"],
        "title": r["title"] or "",
        "comments": int(r["c"] or 0),
        "danmaku": int(r["d"] or 0),
        "comment_people": int(r["cp"] or 0),
        "danmaku_people": int(r["dp"] or 0),
    } for r in hit]
    out["videos"] = len(out["videos_hit"])
    return out


def summary_line(r: dict[str, Any]) -> str:
    """一行版，界面状态条 / 计划任务日志都用这句。"""
    return (f"{r.get('label') or r['day']}（{r.get('period_label', '日')}）："
            f"{r['videos']} 个稿件有新内容，"
            f"评论 {r['comments']} 条 / {r['comment_people']} 人，"
            f"弹幕 {r['danmaku']} 条 / {r['danmaku_people']} 人")


def render_md(r: dict[str, Any]) -> str:
    kind = r.get("period_label", "日")
    lines = [
        f"# 评论{kind}报 {r.get('label') or r['day']}",
        "",
        f"- 有新内容的稿件：**{r['videos']}** 个",
        f"- 新评论：**{r['comments']}** 条 · **{r['comment_people']}** 人",
        f"- 新弹幕：**{r['danmaku']}** 条 · **{r['danmaku_people']}** 人",
        "",
        f"统计窗口：{r.get('label') or r['day']}（按内容发布时间，不按扫描时间）",
        f"生成时间：{r['generated_at']}",
    ]
    if r["videos_hit"]:
        lines += ["", "## 分稿件", "",
                  "| 稿件 | 评论 | 评论人数 | 弹幕 | 弹幕人数 |",
                  "| --- | ---: | ---: | ---: | ---: |"]
        for v in r["videos_hit"]:
            name = (v["title"] or v["bvid"]).replace("|", "／")
            lines.append(f"| {name}（{v['bvid']}） | {v['comments']} | "
                         f"{v['comment_people']} | {v['danmaku']} | "
                         f"{v['danmaku_people']} |")
    else:
        lines += ["", f"这{'一天' if kind == '日' else '一' + kind}"
                       "没有新评论，也没有新弹幕。"]
    return "\n".join(lines) + "\n"


def report_dir() -> Path:
    p = app_dir() / REPORT_DIR
    p.mkdir(parents=True, exist_ok=True)
    return p


def file_stem(r: dict[str, Any]) -> str:
    """落盘文件名：日报_某天 / 周报_起_止 / 月报_年月。"""
    kind = r.get("period_label", "日")
    if r.get("period", "day") == "day":
        return f"日报_{r['day']}"
    if r.get("period") == "month":
        return f"月报_{r['start_text'][:7]}"
    return f"周报_{r['start_text']}_{r['end_text']}"


def save(db: Any, day: date | None = None,
         period: str = "day") -> tuple[Path, Path, dict[str, Any]]:
    """出一份报表：json 给程序读，md 给人看。返回 (json, md, 数据)。"""
    r = collect(db, day, period)
    d = report_dir()
    stem = file_stem(r)
    jp = d / f"{stem}.json"
    mp = d / f"{stem}.md"
    jp.write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    mp.write_text(render_md(r), encoding="utf-8")
    return jp, mp, r


def load(day: date) -> dict[str, Any] | None:
    """读已经落盘的日报（没有就返回 None，界面不必自己去拼路径）。"""
    p = app_dir() / REPORT_DIR / f"日报_{day.isoformat()}.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None