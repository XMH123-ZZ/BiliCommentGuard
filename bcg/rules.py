"""规则引擎（纯逻辑，不碰网络，便于单测）。

设计取舍：
- 不把评论全丢给 LLM：量大时又慢又贵 → 这里先用关键词/正则做零成本快筛，
  只有「规则漏判但你又想严一点」时才可选送 LLM 复核。
- 命中结果直接喂给删除执行器，不绕举报；支持「任一命中 / 全部命中」两种组合，
  避免规则写松了误伤。

规则只做匹配，不做决定；删不删由上层按 dry_run / 白名单 / 上限决定。
"""

from __future__ import annotations

from .i18n import tr, trf

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

MAX_PATTERN_LEN = 800

# ----------------------------------------------------------------------
# 变形归一化：把「私 我」「私*我」「資源」「ｖｘ」这类规避写法还原成标准写法。
# 思路与平台侧一致：先覆盖拆分字 / 形近字 / 同音字 / 简繁体 / 全半角 / 插符号。
# 只做「删干扰符 + 全半角 + 繁转简」，不动语义，避免把正常句子改坏。
# ----------------------------------------------------------------------
_TRAD2SIMP = str.maketrans({
    "資": "资", "鏈": "链", "領": "领", "頁": "页", "簡": "简", "評": "评",
    "論": "论", "頻": "频", "傳": "传", "聯": "联", "號": "号", "檔": "档",
    "載": "载", "盤": "盘", "網": "网", "費": "费", "刪": "删", "減": "减",
    "劇": "剧", "畫": "画", "視": "视", "錄": "录", "組": "组", "這": "这",
    "裡": "里", "們": "们", "個": "个", "點": "点", "說": "说", "給": "给",
    "發": "发", "開": "开", "關": "关", "認": "认", "實": "实", "現": "现",
    "問": "问", "題": "题", "幫": "帮", "顯": "显", "額": "额", "訂": "订",
    "閱": "阅", "買": "买", "賣": "卖", "價": "价", "錢": "钱", "質": "质",
    "專": "专", "業": "业", "務": "务", "電": "电", "郵": "邮", "說": "说",
    "謝": "谢", "讚": "赞", "積": "积", "們": "们", "還": "还", "讓": "让",
    # 暗号单字用得到：繁体「無」「絲」归一化后要和「无」「丝」等价
    "無": "无", "絲": "丝", "麼": "么", "裏": "里",
})

# 只删「视觉填充符」：零宽、空白、间隔点、斜杠、星号、破折号等。
# 刻意不删方括号，否则 [doge] 会被拼成 doge，破坏表情类规则。
_FILLERS = re.compile(
    r"[\u200b-\u200f\u2060\ufeff\u00ad"
    r"\s\u3000·•・‧∙⋅*＊"
    r"。．.,，、;；:：'\"“”‘’`´^~～_\-—–―|｜/\\]"
)


def normalize(text: str) -> str:
    """还原常见规避变形；原文没变形时返回原串。"""
    t = unicodedata.normalize("NFKC", text or "")
    t = t.translate(_TRAD2SIMP)
    return _FILLERS.sub("", t)


# 规则作用范围：评论、弹幕各一个开关
KIND_COMMENT = "comment"
KIND_DANMAKU = "danmaku"
KIND_ALL = "all"
RULE_KINDS = (KIND_COMMENT, KIND_DANMAKU, KIND_ALL)


@dataclass
class Rule:
    name: str
    pattern: str
    is_regex: bool = False
    # 旧配置里的「总开关」。新界面不再暴露它，只在读老配置时当两个开关的默认值。
    enabled: bool = True
    note: str = ""
    # None = 跟随 enabled（老配置没有这两个键时走这里）
    enabled_comment: bool | None = None
    enabled_danmaku: bool | None = None
    # 守卫：guard 必须也命中，deny 命中就把这条规则作废（都按同一段文本判）
    #   例：刷量服务 要配「价格/代/联系」，全集资源 要配「私/自取」，
    #       关键词层用 deny 放过「发货/接单/下单」这类正常电商词
    guard: str = ""
    deny: str = ""
    # 老配置里还有 tier（硬/软严重度）这个键，from_dict 直接忽略、不再读写：
    # 规则不分软硬，命中就是命中。

    def __post_init__(self) -> None:
        if self.enabled_comment is None:
            self.enabled_comment = bool(self.enabled)
        if self.enabled_danmaku is None:
            self.enabled_danmaku = bool(self.enabled)

    def active_for(self, kind: str) -> bool:
        """这条规则在某个范围内开没开。"""
        if kind == KIND_COMMENT:
            return bool(self.enabled_comment)
        if kind == KIND_DANMAKU:
            return bool(self.enabled_danmaku)
        # all：任一范围开着就算开（规则测试框用）
        return bool(self.enabled_comment) or bool(self.enabled_danmaku)

    def is_whole_text(self) -> bool:
        """是不是「整条只有 X」这类锚定规则（\\A...\\Z / ^...$）。

        这类规则判的是「整条评论就只有这点东西」，语义依赖原文里有哪些字符。
        归一化会删掉填充符、NFKC 还会把 emoji 变成汉字（🈚 → 無），
        补刀时它们看到的是另一段文本，所以**不参与第二遍**。
        变体字（無/絲/佑/祐…）直接写进规则本身，不靠归一化兜。
        """
        p = self.pattern or ""
        return "\\A" in p or "\\Z" in p or p.startswith("^") or p.endswith("$")

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "pattern": self.pattern,
            "is_regex": self.is_regex,
            # enabled 继续写盘，老版本程序读到也不会把规则全当成关的
            "enabled": bool(self.enabled_comment) or bool(self.enabled_danmaku),
            "enabled_comment": bool(self.enabled_comment),
            "enabled_danmaku": bool(self.enabled_danmaku),
            "note": self.note,
            "guard": self.guard,
            "deny": self.deny,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Rule":
        enabled = bool(data.get("enabled", True))
        return cls(
            name=str(data.get("name", "")).strip() or "未命名",
            pattern=str(data.get("pattern", "")),
            is_regex=bool(data.get("is_regex", False)),
            enabled=enabled,
            note=str(data.get("note", "")),
            # 老配置没有这两个键 → 跟着旧的总开关走，行为不变
            # 显式写了 null 时按「跟随总开关」处理，别被 bool(None) 静默关掉
            enabled_comment=bool(enabled if data.get("enabled_comment") is None
                                 else data.get("enabled_comment")),
            enabled_danmaku=bool(enabled if data.get("enabled_danmaku") is None
                                 else data.get("enabled_danmaku")),
            guard=str(data.get("guard", "")),
            deny=str(data.get("deny", "")),
        )


class RuleError(ValueError):
    pass


@dataclass
class MatchResult:
    matched: bool
    hits: list[str] = field(default_factory=list)
    text: str = ""

    @property
    def hit_text(self) -> str:
        return " | ".join(self.hits)


class RuleEngine:
    """把一组规则编译成匹配器。"""

    def __init__(
        self,
        rules: Iterable[Rule],
        logic: str = "any",
        case_sensitive: bool = False,
        dedupe_hits: bool = True,
        kind: str = KIND_ALL,
    ) -> None:
        """dedupe_hits：一句评论只报一条规则（规则顺序即优先级）。

        规则之间的语料必然有重叠（「+v」既像联系方式又像单字母、「dd」既像暗号又像
        单字母、「都🈶」既像有字引流又像都有暗号），以前会把几条规则名一起塞进
        「命中规则」列，看着像规则互相打架。判定是 any，多报不影响删不删，
        所以显示层只保留优先级最高的那一条。

        kind：只装某个范围内开着的规则。评论扫描传 comment，弹幕扫描传 danmaku，
        规则测试框用默认的 all（任一范围开着就算）。
        """
        if logic not in ("any", "all"):
            raise RuleError("logic 只能是 any 或 all")
        if kind not in RULE_KINDS:
            raise RuleError("kind 只能是 comment / danmaku / all")
        self.logic = logic
        self.case_sensitive = case_sensitive
        self.dedupe_hits = dedupe_hits
        self.kind = kind
        self.rules: list[Rule] = [
            r for r in rules if r.pattern and r.active_for(kind)
        ]
        self._compiled: list[tuple[Rule, re.Pattern[str] | None]] = []
        # 只有「非整条」规则能参与归一化补刀，见 Rule.is_whole_text()
        self._loose: list[tuple[Rule, re.Pattern[str] | None]] = []
        self._prepare()

    def _prepare(self) -> None:
        flags = 0 if self.case_sensitive else re.IGNORECASE

        def compile_opt(src: str, tag: str) -> re.Pattern[str] | None:
            if not src:
                return None
            try:
                return re.compile(src, flags)
            except re.error as exc:
                raise RuleError(trf("规则「{n}」的正则非法：{e}", n=tag, e=exc)) from exc

        for rule in self.rules:
            if len(rule.pattern) > MAX_PATTERN_LEN:
                raise RuleError(trf("规则「{n}」过长（>{m} 字符）", n=rule.name, m=MAX_PATTERN_LEN))
            if rule.is_regex:
                try:
                    compiled = re.compile(rule.pattern, flags)
                except re.error as exc:
                    raise RuleError(trf("规则「{n}」的正则非法：{e}", n=rule.name, e=exc)) from exc
            else:
                compiled = None
            entry = (rule, compiled,
                     compile_opt(rule.guard, rule.name + "/guard"),
                     compile_opt(rule.deny, rule.name + "/deny"))
            self._compiled.append(entry)
            if not rule.is_whole_text():
                self._loose.append(entry)

    # ------------------------------------------------------------------
    def _scan(self, text: str, entries=None,
              stop_at_first: bool = False) -> list[str]:
        entries = self._compiled if entries is None else entries
        haystack = text if self.case_sensitive else text.lower()
        hits: list[str] = []
        for rule, compiled, guard, deny in entries:
            # deny 先判：出现就是正常说法，这条规则作废
            if deny is not None and deny.search(text) is not None:
                continue
            if compiled is not None:
                ok = compiled.search(text) is not None
            else:
                needle = rule.pattern if self.case_sensitive else rule.pattern.lower()
                ok = needle in haystack
            if not ok:
                continue
            # guard：主特征命中了，还得有上下文才算
            if guard is not None and guard.search(text) is None:
                continue
            hits.append(rule.name)
            # any + 只报第一条：后面 17 条全是白跑，命中即返回
            if stop_at_first:
                break
        return hits

    def match(self, text: str) -> MatchResult:
        text = text or ""
        if not self._compiled:
            return MatchResult(False, [], text)

        # 第一遍：原文精确匹配（误伤最低）
        hits_all = self._scan(
            text, stop_at_first=(self.logic == "any" and self.dedupe_hits))

        # 第二遍：归一化补刀（治「私 我 / 資源 / ｖｘ」这类规避写法）
        #   · 只用「非整条」规则：整条类规则判的是「整条只有 X」，归一化会改掉
        #     填充符、NFKC 还会把 emoji 变成汉字，补刀时看到的已不是原文
        #   · any：原文一条都没命中才补。原文命中了就已经 matched=True，
        #     再补只会往「命中规则」列里塞次要规则名，不改变判定
        #   · all：要把全部规则凑齐，所以始终补
        if self.logic == "any":
            need_second = not hits_all
        else:
            need_second = len(hits_all) < len(self._compiled)
        if need_second and self._loose:
            norm = normalize(text)
            if norm and norm != text:
                for name in self._scan(norm, self._loose):
                    if name not in hits_all:
                        hits_all.append(name)

        if self.logic == "any":
            matched = bool(hits_all)
        else:  # all
            matched = len(hits_all) == len(self._compiled)

        hits = hits_all[:1] if (self.dedupe_hits and hits_all) else hits_all
        return MatchResult(matched, hits, text)

    def preview(self, text: str) -> dict:
        result = self.match(text)
        return {
            "matched": result.matched,
            "hits": result.hits,
            "hit_text": result.hit_text,
        }

    def __len__(self) -> int:
        return len(self._compiled)


class WhiteList:
    """白名单：按 UID / 用户名 / 具体 rpid 跳过。"""

    def __init__(
        self,
        uids: Iterable[int | str] | None = None,
        names: Iterable[str] | None = None,
        rpids: Iterable[int | str] | None = None,
        case_sensitive: bool = False,
    ) -> None:
        self.uids = {int(u) for u in (uids or []) if str(u).strip().isdigit()}
        self.names = {
            (n if case_sensitive else n.lower()).strip()
            for n in (names or []) if str(n).strip()
        }
        self.rpids = {int(r) for r in (rpids or []) if str(r).strip().isdigit()}

    def blocked(self, uid: int, uname: str, rpid: int) -> str:
        """命中白名单则返回原因字符串，否则返回空串。"""
        if rpid in self.rpids:
            return "评论白名单"
        if uid in self.uids:
            return "用户 UID 白名单"
        if uname and uname.lower().strip() in self.names:
            return "用户名白名单"
        return ""

    def to_dict(self) -> dict:
        return {
            "uids": sorted(self.uids),
            "names": sorted(self.names),
            "rpids": sorted(self.rpids),
        }


# ----------------------------------------------------------------------
# 「暗号单字」用到的两个片段
#   _PAD：不算文字的填充物——方括号表情名（[星星眼]）以及一切非字母数字
#         （emoji、标点、零宽连接符、变体选择符、肤色修饰都在这一类里）
#   暗号字：有/全/私/要/无 或 dd，连续最多 5 个
# 这样「有🥰😍」「有[星星眼]」都算整条只有「有」，而「有道理」「所有都有」不算。
# ----------------------------------------------------------------------
_SECRET_EMOJI = ("🈚🈵🈹🈺🉑🉐🆗✅💰💴💵📩📮📧📱☎📞💬🔗👉👇👀🐧✈🛰🍑🔞㊙🈲"
                 "❤❣🔥⭐🎁📁💾💿➕➡⬇")
_PAD = r"(?:\[[^\[\]\n]{1,16}\]|[^\w])"
# 暗号字：有/私/要/无/求/全/丝 + 繁体（無/絲）与「有」的形近变体（佑/祐/侑）
_SECRET_CHARS = "有私要无求全丝無絲佑祐侑"
SINGLE_CHAR_PATTERN = (
    r"\A" + _PAD + r"*(?:[" + _SECRET_CHARS + r"]|dd){1,5}" + _PAD + r"*\Z"
    r"|\A(?=[^\w]*(?:[" + _SECRET_EMOJI + r"]))" + _PAD + r"+\Z"
)

# ----------------------------------------------------------------------
# 「单数字串」：整条只有 1~4 位数字（1 / 11 / 111 / 666）。
# 数字之间只允许空白、零宽、表情方括号，**不许冒号/句点/斜杠/破折号**。
# 原来允许「任意非文字字符」夹在数字中间，结果弹幕里的时间戳 16:45、3.43、
# 1:55 被归一化成 1645 / 343 / 155 后整条全是数字，全被当成暗号了。
# 弹幕里 1 / 666 / 233 本来就是正常刷屏，所以这条默认只对评论生效。
# ----------------------------------------------------------------------
_DIGIT_PAD = r"(?:\[[^\[\]\n]{1,16}\]|\s|\u200b-\u200f\u2060\ufeff)"
DIGITS_PATTERN = (
    r"\A" + _DIGIT_PAD + r"*\d(?:" + _DIGIT_PAD + r"*\d){0,3}" + _DIGIT_PAD + r"*\Z"
)

# 1.7.4 那版暗号单字（带纯数字分支，数字间允许任意标点）：升级时要能认出来
LEGACY_SINGLE_CHAR_PATTERN_V174 = (
    r"\A" + _PAD + r"*(?:[" + _SECRET_CHARS + r"]|dd){1,5}" + _PAD + r"*\Z"
    r"|\A(?=[^\w]*(?:[" + _SECRET_EMOJI + r"]))" + _PAD + r"+\Z"
    r"|\A" + _PAD + r"*\d(?:" + _PAD + r"*\d){0,3}" + _PAD + r"*\Z"
)

# 升级前的旧版暗号单字正则：配置里存的还是它时，同步脚本据此判断能不能安全替换
LEGACY_SINGLE_CHAR_PATTERN = (
    r"\A" + _PAD + r"*(?:[有私要无求]|dd){1,5}" + _PAD + r"*\Z"
    r"|\A(?=[^\w]*(?:[" + _SECRET_EMOJI + r"]))" + _PAD + r"+\Z"
)

# ----------------------------------------------------------------------
# 「单表情」：整条只有 emoji（1 个或一串），不含任何文字。
# 覆盖 emoji 主区、杂项符号与装饰符号、箭头、方框汉字补充（🈶🈚）、旗帜、版权符号；
# ZWJ（U+200D）、变体选择符（U+FE0F）、肤色修饰都算在同一个 emoji 序列里。
# ----------------------------------------------------------------------
_EMOJI_CORE = (r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF"
               r"\u2190-\u21FF\u3030\u303D\u3297\u3299\u00A9\u00AE\u2122\u2139]")
_EMOJI_MOD = r"[\u200d\ufe0f\U0001F3FB-\U0001F3FF]"
SINGLE_EMOJI_PATTERN = (
    r"\A\s*" + _EMOJI_CORE
    + r"(?:\s|" + _EMOJI_MOD + r"|" + _EMOJI_CORE + r")*"
    r"\s*\Z"
)

# ----------------------------------------------------------------------
# 「单符号」：整条只有标点/符号（？ 。 ！ … 之类），不含文字数字。
# ----------------------------------------------------------------------
_PUNCT = (r"[!-/:-@\[-\x60{-~"
          r"，。！？、；：“”‘’（）《》〈〉【】「」『』〔〕…—～·•‧・﹏＿]")
SINGLE_SYMBOL_PATTERN = r"\A\s*(?:" + _PUNCT + r"\s*){1,5}\Z"


# ----------------------------------------------------------------------
# 「单字母暗示」：整条只有一个字母（或同字母重复），是「加个 v / q 我 / 滴滴」
# 这类约站外联系的极简暗号（v=vx/wx 谐音微信、q=QQ、j=加、s=私、d=滴滴、l=联系、w=WX）。
# 只认"整条就一个字母"，所以「打v区」「V我50」这种带正文的不会误伤。
# vx / wx / qq / dd 刻意不在这里收：它们分别由「联系方式」「暗号单字」负责，
# 否则同一句会同时中两条规则，看着像规则互相冲突。
# ----------------------------------------------------------------------
_SECRET_LETTERS = "vqjsdlw"
_LETTER_TOKEN = r"(?:[" + _SECRET_LETTERS + r"]|lx)"
SINGLE_LETTER_PATTERN = (
    r"\A" + _PAD + r"*" + _LETTER_TOKEN
    + r"(?:" + _PAD + r"*" + _LETTER_TOKEN + r"){0,3}" + _PAD + r"*\Z"
)

# ----------------------------------------------------------------------
# 「都有暗号」：整条只有「都有」这一族话——所有都有 / 全都有 / 啥都有 / 我都有 /
# 这都有 / 我这全都有 / 都有啥 / 都有吗 / 都有什么呢。
# 公开报道里资源贩子的标准套路是「暗示自己资源齐全 → 引人来私信 / 看主页」，
# 这句就是最省事的那一版；主语（我/这/我们…）和语气词（啥/吗/呢…）都允许。
# 但要求整条只有这层意思：带上「意义」「问题」「卖的」这类正文的一律不算。
# ----------------------------------------------------------------------
_ALL_HAVE_SUBJECT = (r"(?:我|俺|咱|你|您|你们|我们|咱们|这|这里|这边|你这"
                     r"|我这|俺这|我们这|咱们这)?")
_ALL_HAVE_CORE = (r"(?:所有|全部|啥|什么|嘛|每样|各样|全|都"
                  r"|要的|想要的|需要的)(?:都)?(?:有|🈶)")
_ALL_HAVE_TAIL = (r"(?:(?:的|了|哦|噢|啊|呀|哈|啥|什么|啥呢|什么呢|什么呀"
                  r"|吗|么|呢|嘛)){0,2}")
ALL_HAVE_PATTERN = (
    r"\A" + _PAD + r"*" + _ALL_HAVE_SUBJECT + _ALL_HAVE_CORE
    + _ALL_HAVE_TAIL + _PAD + r"*\Z"
)


# ----------------------------------------------------------------------
# 三条曾经写得太宽、已收窄的规则（2026-12-08 实测误伤后修的）
#   联系方式：平台名（推特/Telegram/QQ…）正常句子里也会出现，必须带导流上下文
#   谐音暗号：「领取/领走」是正常词，只留「令取」
#   辱骂攻击：「废物」在「排除废物 / 工业废物处理」里是正常词，必须带骂人限定词
# 旧版正则留在 LEGACY_PATTERNS 里，同步脚本只在配置存的正是旧版时才替换，
# 你自己在界面上改过的规则不会被覆盖。
# ----------------------------------------------------------------------
_PLATFORM_NAMES = r"(?:推特|twitter|telegram|电报|WhatsApp|QQ|企鹅|扣扣)"
CONTACT_PATTERN = (
    r"微信|薇信|威信|微x|薇x|v信|vx号?|wx号?|加\s*[vV微薇威]|\+\s*[vV]"
    r"|某信|tg群|t\.me|加(?:个|我|下)?\W{0,3}[🐦🕊🐤]"
    # 平台名要带导流上下文：前缀只给 2 个字间隔，「我会使用Twitter」这种不会误伤
    r"|(?:加|私|联系|找|进|扫|搜|看|点|我的|我).{0,2}" + _PLATFORM_NAMES
    + r"|" + _PLATFORM_NAMES + r".{0,4}(?:号|群|我|私|加|联系|搜|主页|二维码|群号)"
    # 「+QQ」「+推特」这种明确邀请加好友的写法直接算
    + r"|\+\s*" + _PLATFORM_NAMES
    + r"|(?<!\d)(?:1[3-9]\d{9}|[1-9]\d{7,10})(?!\d)"
    + r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,4}"
)
LEGACY_CONTACT_PATTERN = (
    r"微信|薇信|威信|微x|薇x|v信|vx号?|wx号?|加\s*[vV微薇威]|\+\s*[vV]"
    r"|QQ|企鹅|扣扣|电报|tg群|telegram|WhatsApp|某信"
    r"|推特|twitter|t\.me|加(?:个|我|下)?\W{0,3}[🐦🕊🐤]"
    r"|(?<!\d)(?:1[3-9]\d{9}|[1-9]\d{7,10})(?!\d)"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,4}"
)

HARMONIC_PATTERN = (
    r"(有|佑|祐|侑|囿|🈶)\W{0,2}(思|斯|丝|司|私)\W{0,2}(我|信|聊)"
    r"|(煮|猪|🐷)\W{0,2}(页|夜|叶)"
    r"|(简|剪|捡)\W{0,2}(界|结)|(剪|捡)\W{0,2}介"
    r"|(➕|＋)\W{0,2}(v|V|微|薇|威)(x|信|我)?"
    r"|令\W{0,2}(取|走)"
)
LEGACY_HARMONIC_PATTERN = (
    r"(有|佑|祐|侑|囿|🈶)\W{0,2}(思|斯|丝|司|私)\W{0,2}(我|信|聊)"
    r"|(煮|猪|🐷)\W{0,2}(页|夜|叶)"
    r"|(简|剪|捡)\W{0,2}(界|结)|(剪|捡)\W{0,2}介"
    r"|(➕|＋)\W{0,2}(v|V|微|薇|威)(x|信|我)?"
    r"|(领|令)\W{0,2}(取|走)"
)

ABUSE_PATTERN = (
    r"傻[逼比屌]|脑残|弱智|狗东西|你妈|草泥马|去死|滚出去"
    r"|(?:你|他|她|它|真|个|死|蠢|笨|没用的|这个|那个|一个|小)废物"
)
LEGACY_ABUSE_PATTERN = r"傻[逼比屌]|脑残|弱智|废物|狗东西|你妈|草泥马|去死|滚出去"

# 导流关键词旧版正则（没有「加主页 / ➕主页」变体）
LEGACY_DIVERSION_PATTERN = (
    r"看我主页|点我主页|看主页|点主页|点我头像|主页有|简介有|简介里"
    r"|私聊我|私信我|私我|戳我头像|戳我主页|滴滴我|扣我|找我领|找我拿"
    r"|进群|加群|进裙|入群|群号|资源群|福利群|资源分享|扫码进群|免费领"
    r"|看我个签|看个签|点个签|个签有|个签里|个签看|个签找"
    r"|看我签名|签名有|签名里|吃瓜网|吃瓜群"
    r"|看置顶|置顶评论|评论区置顶|移步主页|移步|网盘见|网盘自取"
    r"|网盘地址|网盘链接|夸克|蓝奏|阿里云盘|百度网盘"
)
DIVERSION_PATTERN = (
    r"看我主页|点我主页|加(?:我|个)?主页|➕主页|＋主页|看主页|点主页"
    r"|点我头像|主页有|简介有|简介里"
    r"|私聊我|私信我|私我|戳我头像|戳我主页|滴滴我|扣我|找我领|找我拿"
    r"|进群|加群|进裙|入群|群号|资源群|福利群|资源分享|扫码进群|免费领"
    r"|看我个签|看个签|点个签|个签有|个签里|个签看|个签找"
    r"|看我签名|签名有|签名里|吃瓜网|吃瓜群"
    r"|看置顶|置顶评论|评论区置顶|移步主页|移步|网盘见|网盘自取"
    r"|网盘地址|网盘链接|夸克|蓝奏|阿里云盘|百度网盘"
)

# 平台自家图床：评论配图、GIF、平台表情的地址都长这样（http://i0.hdslb.com/bfs/...）。
# 它们不是站外链接，规则层和可疑层都要放过，否则发图评论会被判违规或被标「外链」。
PLATFORM_MEDIA_DENY = r"hdslb\.com|biliimg\.com|bilivideo\.com|bilibili\.com"

# 规则名 → 旧版正则。配置里存的还是旧版时，同步脚本据此安全升级。
LEGACY_PATTERNS = {
    "联系方式": LEGACY_CONTACT_PATTERN,
    "谐音暗号": LEGACY_HARMONIC_PATTERN,
    "辱骂攻击": LEGACY_ABUSE_PATTERN,
    "暗号单字": LEGACY_SINGLE_CHAR_PATTERN,
}
# 同名规则改过不止一次的，这里补上「中间版本」，同一个名字可以有多个旧版
LEGACY_PATTERNS_EXTRA = {
    "暗号单字": (LEGACY_SINGLE_CHAR_PATTERN_V174,),
    "导流关键词": (LEGACY_DIVERSION_PATTERN,),
}


def upgrade_pattern(name: str, pattern: str) -> str | None:
    """配置里的 pattern 如果正是旧版（含中间版本），返回新版；用户自己改过就返回 None。"""
    candidates = []
    legacy = LEGACY_PATTERNS.get(name)
    if legacy is not None:
        candidates.append(legacy)
    candidates.extend(LEGACY_PATTERNS_EXTRA.get(name, ()))
    if pattern in candidates:
        for r in default_rules():
            if r.name == name:
                return r.pattern
    return None


# ----------------------------------------------------------------------
# 内置规则集：默认全部打开（误伤靠"默认演练模式"兜底，随时可单条关掉）
# ----------------------------------------------------------------------
# 刷量服务要配的上下文：单说「涨粉好难」是正常吐槽，得带服务/价格/联系才算广告
SERVICE_GUARD = r"(?:服务|代|业务|价格|接单|联系|需要|便宜|优惠|下单|包月|包年|刷单)"

# 资源引流：有字变体（🈶/有的私我）+ 全集/完整版话术，两条本来是一件事
RESOURCE_PATTERN = (
    r"🈶|㊒"
    r"|有\W{0,2}的\W{0,2}(私|dd|滴|扣|加|领)"
    r"|有\W{0,2}(私我|私信我|dd我|滴我|扣我|加我|加v|加微|自取|领取)"
    r"|有(需要|想要|资源|链接|完整|全套|合集|教程|原图|资料|文档|安装包|壁纸|渠道|网站|视频)"
    r"[^。！？\n]{0,8}(私|dd|滴|扣|加)"
    r"|有(资源|链接|完整|全套|合集|教程|原图|资料|安装包|壁纸|渠道|网站|视频)"
    r"[^。！？\n]{0,6}(主页|简介|评论|留言|自取|领取)"
    r"|(资源|链接|完整版|全套|合集|教程|原图|资料|安装包|破解)"
    r"[^。！？\n]{0,6}(私我|私信我|dd我|滴我|扣我|加我|自取|领取)"
    r"|(需要|想要)(的|的话)?\W{0,2}(私我|私信我|dd|滴|扣)"
    r"|[佑祐侑囿]\W{0,2}(资源|链接|私|dd|滴|扣)"
    r"|(全集|全季|全剧(?!透)|全片|完整版|未删减|无删减|原片|蓝光|4K|熟肉|生肉|合集)"
    r"[^。！？\n]{0,8}(私|dd|滴|扣|加|自取|领取|主页|简介|评论|留言)"
    r"|(全集|全季|全剧(?!透)|全片|完整版|未删减|原片)\W{0,2}[🈶有]"
    r"|(?<!没)[有全🈶]\W{0,2}(全集|全季|全剧(?!透)|全片|完整版|未删减|原片)"
)

# 问价暗号：代币结算/问价，从「暗示话术」里拆出来单列
PRICE_PATTERN = (
    r"(?:\d+|多少|几)\s*灵石|灵石\s*(?:就|才|换|收|付|结算|交易|出)"
    r"|多少[米Qq]|几米|马内"
)


# ----------------------------------------------------------------------
# 内置规则集：默认全部打开（误伤靠"默认演练模式"兜底，随时可单条关掉）
# 整理原则：一条规则只干一件事。语义重叠的合并，容易误伤的上守卫。
# ----------------------------------------------------------------------
def default_rules() -> list[Rule]:
    return [
        Rule("联系方式", CONTACT_PATTERN,
             True, True, "出现站外联系方式（vx/+V/加🐦推特/手机号/QQ号/邮箱 等）；"
                         "推特/Telegram/QQ 这类平台名要带导流上下文才命中"),
        Rule("导流关键词", DIVERSION_PATTERN,
             True, True, "引导私聊/加群/看主页或个签（吸收原「拉群/资源」：资源群、"
                         "福利群、扫码进群、群号、免费领）"),
        Rule("谐音暗号", HARMONIC_PATTERN,
             True, True, "同音/形近暗号：有思我、猪页、简界、＋薇、令取（只认「令取」，"
                         "「领取/领走」是正常词不算）"),
        Rule("暗示话术",
             r"懂的都懂|懂的私|懂的扣|懂的来|懂的进|老地方见|私我发你|私信发你"
             r"|关注后私信|私我拿|扣[1一]发你",
             True, True, "懂的都懂/私我发你/扣1发你（问价类已拆到「问价暗号」）"),
        Rule("问价暗号", PRICE_PATTERN,
             True, True, "「25灵石就OK」代币结算；多少米/几米/马内 问价"),
        Rule("刷量服务", r"刷粉|刷赞|刷播放|涨粉|上热门|代刷|买粉|数据代做",
             True, True, "刷量类广告；必须带服务/价格/联系这类上下文，"
                         "「涨粉好难」这种吐槽不算",
             guard=SERVICE_GUARD),
        Rule("资源引流", RESOURCE_PATTERN,
             True, True, "🈶/㊒ 等「有」的变体、「有的私我 / 需要的dd / 资源自取」，"
                         "以及全集/完整版/未删减引流（原「有字引流」+「全集资源」合并）"),
        Rule("暗号单字", SINGLE_CHAR_PATTERN,
             True, True,
             "整条只有「有/私/要/无/求/全/丝」（含繁体與/絲与佑祐侑）或暗号 emoji；"
             "夹表情也算（有🥰😍、有[星星眼]）；纯数字串见「单数字串」"),
        Rule("单数字串", DIGITS_PATTERN,
             True, True,
             "整条只有 1~4 位数字（1/11/111/666）。数字之间只认空白和零宽，"
             "冒号/句点夹着的不算，所以时间戳 16:45、3.43 不会命中；弹幕侧默认关闭",
             enabled_danmaku=False),
        Rule("单字母暗示", SINGLE_LETTER_PATTERN,
             True, True,
             "整条只有一个字母或其重复（v/q/j/s/d/l/w、vx/wx/qq/lx/dd），如「v」「+v」「dd」；"
             "弹幕侧默认关闭（弹幕单字 d/w 多是随手刷屏）",
             enabled_danmaku=False),
        Rule("都有暗号", ALL_HAVE_PATTERN,
             True, True,
             "整条只有「都有」这族话（所有都有/全都有/我都有/这都有/都有啥/都有吗），"
             "暗示资源齐全、引人来私"),
        Rule("单表情", SINGLE_EMOJI_PATTERN,
             True, True,
             "整条只有 emoji（任意表情，1 个或一串，含 ZWJ 组合与肤色），不含文字；"
             "狗头 emoji 也归这条"),
        Rule("单平台表情",
             r"\A\s*(?:\[[^\[\]\n]{1,10}\](?:[\s\u200d\ufe0f])*){1,3}\Z",
             True, True, "整条只有平台方括号表情（[doge] / [大笑] / [星星眼][大笑]），"
                         "最多 3 个，含文字就不算"),
        Rule("单符号", SINGLE_SYMBOL_PATTERN,
             True, True,
             "整条只有标点或符号（？ 。 ！ … 之类，最多 5 个），不含文字数字"),
        Rule("短链接", r"https?://[^\s]{0,80}|t\.cn/|dwz\.|url\.cn/",
             True, True, "含短链；B 站自家图床（评论配图 / GIF / 平台表情）不算外链",
             deny=PLATFORM_MEDIA_DENY),
        Rule("赌博诈骗",
             r"棋牌|网赌|博彩|刷单|返利|包赔|高薪兼职|兼职日结|日结兼职|日结日清"
             r"|日结\s*[（(]?\s*\d{3,}",
             True, True, "赌博/诈骗话术；「日结」单用是正常劳务结算，"
                         "必须带兼职/招聘/金额（「今天日结工资到账」不算）"),
        Rule("辱骂攻击", ABUSE_PATTERN,
             True, True, "辱骂类；「废物」必须带骂人的限定词（你个/真/死/蠢），"
                         "「排除废物/工业废物处理」这类正常说法不算"),
        Rule("引战", r"引战|孝子|水军|带节奏|典中典|急了急了",
             True, True, "引战类"),
    ]


# ----------------------------------------------------------------------
# 自定义词库：data/keywords.txt
#   一行一个词或短语，# 开头是注释，空行忽略。
#   公开词库（houbb/sensitive-word、konsheng/Sensitive-lexicon 等）全是
#   「政治/色情/赌博」审核词，对评论区引流暗号几乎不覆盖；暗号又是活的，
#   所以留一个可编辑文件，看见新词直接加一行，重启即生效。
#   词按「包含匹配」拼成正则，不分大小写；别写单字（会大面积误伤）。
# ----------------------------------------------------------------------
KEYWORD_FILE_NAME = "keywords.txt"
_KEYWORD_CHUNK_LEN = 340


def load_keyword_rules(path: str | Path) -> list[Rule]:
    """把 keywords.txt 编译成若干条「自定义词库」规则（每条 ≤340 字符）。"""
    p = Path(path)
    if not p.is_file():
        return []
    words: list[str] = []
    single: list[str] = []
    for raw in p.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
        w = raw.strip()
        if not w or w.startswith("#") or w in words or w in single:
            continue
        # 单字词不能按子串匹配（「托」「有」子串会吃掉大量正常评论），只认整条
        (single if len(w) == 1 else words).append(w)
    if not words and not single:
        return []

    chunks: list[list[str]] = []
    cur: list[str] = []
    size = 0
    for w in words:
        piece = re.escape(w)
        if cur and size + len(piece) + 1 > _KEYWORD_CHUNK_LEN:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(piece)
        size += len(piece) + 1
    if cur:
        chunks.append(cur)

    rules: list[Rule] = []
    for i, chunk in enumerate(chunks):
        name = "自定义词库" if len(chunks) == 1 else f"自定义词库{i + 1}"
        rules.append(Rule(name, "|".join(chunk), True, True,
                          f"data/{KEYWORD_FILE_NAME} 第 {i + 1} 组，命中即算广告/暗号"))
    if single:
        rules.append(Rule("自定义词库-单字", _SINGLE_WORD_PATTERN(single), True, True,
                          f"单字词 {len(single)} 个，只认整条（{'/'.join(single[:8])}…）"))
    return rules


def _SINGLE_WORD_PATTERN(words: list[str]) -> str:
    """单字词只判「整条只有它」：允许前后夹空白、零宽和表情。"""
    body = "|".join(re.escape(w) for w in words)
    return (r"\A[\s\u200b-\u200f\u2060\ufeff]*(" + body + r")"
            r"[\s\u200b-\u200f\u2060\ufeff]*\Z")


# 首次启动时落盘的种子词：只收高置信的广告/导流/交易短语，宁可少、不要泛。
DEFAULT_KEYWORDS = """\
# ============================================================
# 评论区管家 · 自定义词库
# ------------------------------------------------------------
# 一行一个词或短语；# 开头是注释；空行忽略；重复自动去重。
# 匹配方式：包含即命中（不分大小写），命中后「命中规则」显示为「自定义词库」。
# 改完保存，重启程序生效，不需要改 config.json。
#
# [!] 写「两个汉字以上」的短语，千万别写单字（单写"米""车"会大面积误伤）。
# [!] 下面只是种子词，误伤多的行直接删掉，或在行首加 # 注释掉。
# ============================================================

# ---------- 导流：往主页 / 简介 / 群里带 ----------
看主页
加主页
➕主页
＋主页
主页自取
主页找我
主页第一条
主页有惊喜
简介自取
简介找我
看简介
点我头像
进粉丝群
加群
拉群
私信我
私聊我
找我领
找我拿
评论区第一条
置顶自取

# ---------- 资源 / 交易 ----------
资源自取
无偿分享
免费送
免费领
白嫖
低价出
打包出
需要私
想要的私
出号
卖号
代练
接单
代做
收徒
带徒
引流
推广位
广告位
商务合作
接广告

# ---------- 问价 / 结算 ----------
多少米
多少Q
多少马内
包月
包年
先到先得
名额有限
限量放
发货
到货
库存
下单
拍下

# ---------- 平台外跳转 ----------
小黄车
橱窗
淘宝店
拼多多
某宝
某鱼
闲鱼
抖音搜
快手搜
公众号
企鹅群

# ---------- 资源圈暗号（误伤敏感，按需保留） ----------
发车
上车
车牌
老地方
懂的来
老哥带
求带
"""


def ensure_keyword_file(path: str | Path) -> bool:
    """data/keywords.txt 不存在时写一份种子词；已存在则不动。"""
    p = Path(path)
    if p.exists():
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(DEFAULT_KEYWORDS, encoding="utf-8")
        return True
    except OSError:
        return False
