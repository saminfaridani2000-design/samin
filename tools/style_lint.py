#!/usr/bin/env python3
"""
style_lint.py: بازبین سبک برای خروجی ایجنت نویسنده (فارسی و انگلیسی)

این ابزار متن Markdown یک بخش یا کل مقاله را می‌خواند و جاهایی را پیدا می‌کند که
با قواعد prompts/writer/master-prompt.fa.md نمی‌خوانند: ریتم جمله و پاراگراف،
عبارت‌های کلیشه‌ای، الگوهای بلاغی تکراری، قالب‌بندی، نگارش فارسی، کلمه کلیدی و
ادعاهایی که باید با منبع تطبیق داده شوند.

آشکارساز هوش مصنوعی نیست و نمره‌ی «انسانی بودن» نمی‌دهد. خروجی‌اش فهرست کارهای
بازنویسی است: گزارش فارسی برای {{lint_report}} در پیام بازنویسی، یا JSON برای ایجنت.

نمونه‌ها:
    python3 tools/style_lint.py draft.md --type intro --keyword "خرید لپ تاپ دست دوم"
    python3 tools/style_lint.py draft.md --json
    cat draft.md | python3 tools/style_lint.py --lang en --type faq
    python3 tools/style_lint.py corpus/*.md --stats

آستانه‌ها در CONFIG (همین فایل) و فهرست عبارت‌ها در tools/lexicons/*.txt است.
فقط کتابخانه‌ی استاندارد پایتون ۳٫۸ به بالا لازم است.

کد خروج: ۰ یعنی به آستانه‌ی --fail-on نرسید، ۱ یعنی رسید، ۲ یعنی خطای ورودی.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

__version__ = "1.0"

# ---------------------------------------------------------------------------
# Thresholds. They mirror master-prompt.fa.md (section 6 and the section
# playbooks). Calibrate them on human-written articles from your niche:
#   python3 tools/style_lint.py human_corpus/*.md --stats
# ---------------------------------------------------------------------------
CONFIG = {
    "short_max": 8,                # a "short" sentence has at most this many words
    "long_min": 25,                # a "long" sentence has at least this many words
    "mean_range": (12, 20),        # target mean sentence length (words)
    "cv_min": 0.40,                # minimum sentence-length coefficient of variation
    "global_min_sents": 8,         # below this, text-level rhythm stats are skipped
    "flat_run_tol": 3,             # 3 sentences in a row within this many words = flat
    "para_max_words": 100,
    "para_max_sents": 6,
    "twin_para_tol": 0.15,         # neighbouring paragraphs within 15% = twins
    "long_needed_min_words": 100,  # shorter H2 sections skip the long-sentence rule
    "decay_min_sents": 16,
    "decay_ratio": 0.75,           # second-half CV below 75% of first half = decay
    "this_start_max": 0.25,
    "prose_min": 0.75,
    "bold_max": 2,
    "en_dash_words": 400,          # English: one em dash allowed per this many words
    "triad_cap": 1,                # per H2 section
    "rq_cap": 1,                   # rhetorical question + instant answer, per text
    "kw_window": 100,
    "kw_density_max": 2.5,         # percent
    "uniform_cv": 0.25,            # list items / steps more uniform than this
    "subsection_cv": 0.20,         # H3s under one H2, or H2s of an article
    "lengths": {                   # (min, max) words when --budget is not given
        "intro": (60, 140),
        "conclusion": (40, 150),
        "h3": (80, 200),
    },
    "faq_answer": (30, 110),
    "budget_tol": 0.25,
    "max_report_issues": 30,
}

SECTION_TYPES = ("intro", "body", "h3", "definition", "steps", "list", "comparison",
                 "pros_cons", "mistakes", "faq", "conclusion", "article")
SEVERITIES = ("error", "warn", "info")
SEV_RANK = {"error": 0, "warn": 1, "info": 2}
SEV_FA = {"error": "خطا", "warn": "هشدار", "info": "نکته"}
KIND_FA = {"item": "مورد فهرست", "heading": "تیتر", "table": "جدول",
           "quote": "نقل‌قول", "boldline": "خط بولد"}
SPECIAL_CATS = {"connectors", "wrapup", "first_person"}
PARALLEL_OK = {"اگر", "if"}             # "If ..., X. If ..., Y." is a deliberate pair
THIS_WORDS = {"fa": {"این"}, "en": {"this", "these"}}

# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------
FA_RANGE = "؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿"
RX_FA = re.compile(f"[{FA_RANGE}]")
RX_LATIN = re.compile(r"[A-Za-z]")
RX_DIGIT = re.compile(r"[0-9۰-۹٠-٩]")
RX_DIACRITICS = re.compile(r"[ً-ٰٟۖ-ۭـ]")
_NORM = str.maketrans({
    "‌": " ", " ": " ", " ": " ", " ": " ",
    "‍": None, "‎": None, "‏": None, "﻿": None,
    "ي": "ی", "ى": "ی", "ئ": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه",
    "أ": "ا", "إ": "ا", "ٱ": "ا", "ؤ": "و",
})
_FA_DIGITS = str.maketrans("0123456789.", "۰۱۲۳۴۵۶۷۸۹٫")


def normalize(text: str) -> str:
    """Matching form: ZWNJ -> space, Arabic letters -> Persian, no diacritics."""
    t = text.translate(_NORM)
    t = RX_DIACRITICS.sub("", t)
    return re.sub(r"\s+", " ", t).strip()


def normalize_pattern(p: str) -> str:
    return RX_DIACRITICS.sub("", p.translate(_NORM))


def fa(x) -> str:
    """Number in Persian digits, for the Persian report."""
    if isinstance(x, float):
        s = f"{x:.2f}" if abs(x) < 10 else f"{x:.1f}"
        s = s.rstrip("0").rstrip(".") if "." in s else s
    else:
        s = str(x)
    return s.translate(_FA_DIGITS)


RX_PLACEHOLDER = re.compile(
    r"\[(?:نیاز به داده|تجربه[‌ ]?ی?[‌ ]?نویسنده|بررسی شود|verify|data needed|"
    r"data|author|todo)\s*[:：][^\]]*\]", re.IGNORECASE)


def clean_inline(t: str) -> str:
    """Strip inline Markdown. Placeholders and code become one-word tokens."""
    t = re.sub(r"<!--.*?-->", " ", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)
    t = RX_PLACEHOLDER.sub("§PH§", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"`[^`]+`", "§CODE§", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"(\*\*|__)(.+?)\1", r"\2", t)
    t = re.sub(r"(?<![\w*])\*(?!\s)([^*]+?)(?<!\s)\*(?![\w*])", r"\1", t)
    return re.sub(r"\s+", " ", t).strip()


def display(t: str, n: int = 120) -> str:
    t = t.replace("§PH§", "[…]").replace("§CODE§", "`…`")
    return t if len(t) <= n else t[:n].rstrip() + "…"


ABBR_EN = {"mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "e.g", "i.e",
           "approx", "no", "fig", "inc", "ltd", "co", "u.s", "u.k", "jan", "feb", "mar",
           "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "est", "dept"}
RX_SENT_END = re.compile(r"([.!?؟…]+)([\"»”’)\]]*)(?=\s|$)")


def split_sentences(text: str, lang: str) -> list:
    out, start = [], 0
    for m in RX_SENT_END.finditer(text):
        if m.group(1) == "." and lang == "en":
            w = re.search(r"([A-Za-z][A-Za-z.]*)$", text[start:m.start(1)])
            if w:
                token = w.group(1).lower().rstrip(".")
                if token in ABBR_EN or len(token) == 1:
                    continue
        piece = text[start:m.end()].strip()
        if piece:
            out.append(piece)
        start = m.end()
    rest = text[start:].strip()
    if rest:
        out.append(rest)
    merged = []
    for s in out:
        if merged and not re.search(r"\w", s):
            merged[-1] += " " + s
        else:
            merged.append(s)
    return merged


def count_words(s: str) -> int:
    return sum(1 for t in s.split() if re.search(r"\w", t))


def lead_strip(t: str) -> str:
    return re.sub(r"^[^\w§]+", "", t)


def first_word(norm_text: str) -> str:
    m = re.match(r"[\w§'’-]+", lead_strip(norm_text))
    return m.group(0).lower() if m else ""


def mean_sd_cv(xs):
    if not xs:
        return 0.0, 0.0, 0.0
    m = statistics.mean(xs)
    sd = statistics.stdev(xs) if len(xs) > 1 else 0.0
    return m, sd, (sd / m if m else 0.0)


def burstiness_bn(xs):
    """Goh-Barabasi burstiness with the Kim-Jo finite-n correction.

    Sentence lengths in words are treated as inter-event times (sentence
    boundaries as a point process in word-time), the measure used by Lanzo &
    Angelo (NeurIPS 2026 workshop). -1 = perfectly regular, 0 = random
    (Poisson), +1 = maximally bursty. Monotonic in the coefficient of
    variation, but comparable across texts with different sentence counts.
    """
    n = len(xs)
    if n < 2:
        return None
    m = statistics.mean(xs)
    if not m:
        return None
    r = statistics.pstdev(xs) / m
    a, b = math.sqrt(n + 1), math.sqrt(n - 1)
    return (a * r - b) / ((a - 2) * r + b)


def detect_lang(text: str) -> str:
    return "fa" if len(RX_FA.findall(text)) >= len(RX_LATIN.findall(text)) else "en"


RX_SOURCE_FA = re.compile(r"\b(دانشگاه|مرکز|سازمان|موسسه|وزارت|انجمن|شرکت|بانک|نشریه|مجله|"
                          r"پژوهشگاه|اداره)\b")


def has_source_hint(text: str, lang: str) -> bool:
    """True when a sentence seems to name its source (a number, a name, an institution)."""
    if RX_DIGIT.search(text):
        return True
    if lang == "fa":
        return bool(RX_LATIN.search(text) or "«" in text or RX_SOURCE_FA.search(normalize(text)))
    toks = text.split()
    return any(t[:1].isupper() and t != "I" for t in toks[1:])


# ---------------------------------------------------------------------------
# Lexicon files
# ---------------------------------------------------------------------------
@dataclass
class Entry:
    rx: re.Pattern
    raw: str
    severity: str
    suggestion: str


@dataclass
class Category:
    name: str
    severity: str = "warn"
    max: int = 0
    cap: int | None = None
    scope: str = "all"
    skip: str = ""
    entries: list = field(default_factory=list)

    @property
    def special(self) -> bool:
        return self.name in SPECIAL_CATS


def compile_pattern(pat: str, anchored: bool = False) -> re.Pattern:
    if pat.startswith("re:"):
        body = normalize_pattern(pat[3:])
    else:
        toks = [t for t in normalize(pat).split(" ") if t]
        body = r"\s*".join(re.escape(t) for t in toks)
        if not anchored:
            body = rf"(?<!\w){body}(?!\w)"
    if anchored:
        body = rf"^(?:(?:و|and|but|so)\s+)?(?:{body})(?!\w)"
    return re.compile(body, re.IGNORECASE)


class Lexicon:
    def __init__(self, path: Path):
        self.categories: list = []
        self.by_name: dict = {}
        self.path = path
        if path.exists():
            self._load(path)

    def _load(self, path: Path):
        cur = None
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                parts = line[1:-1].split()
                cur = Category(parts[0])
                for p in parts[1:]:
                    if p in SEVERITIES:
                        cur.severity = p
                    elif p.startswith("max="):
                        cur.max = int(p[4:])
                    elif p.startswith("cap="):
                        cur.cap = int(p[4:])
                    elif p.startswith("scope="):
                        cur.scope = p[6:]
                    elif p.startswith("skip="):
                        cur.skip = p[5:]
                    else:
                        raise ValueError(f"{path}:{n}: گزینه‌ی ناشناخته «{p}»")
                self.categories.append(cur)
                self.by_name[cur.name] = cur
                continue
            if cur is None:
                raise ValueError(f"{path}:{n}: الگو بیرون از دسته")
            sev = cur.severity
            m = re.match(r"!(error|warn|info)\s+", line)
            if m:
                sev, line = m.group(1), line[m.end():]
            pat, _, sugg = line.partition(" => ")
            try:
                rx = compile_pattern(pat.strip(), anchored=cur.name in ("connectors", "wrapup"))
            except re.error as e:
                raise ValueError(f"{path}:{n}: عبارت منظم نامعتبر: {e}") from e
            cur.entries.append(Entry(rx, pat.strip(), sev, sugg.strip()))

    def special(self, name: str) -> list:
        c = self.by_name.get(name)
        return [e.rx for e in c.entries] if c else []


# ---------------------------------------------------------------------------
# Markdown parsing
# ---------------------------------------------------------------------------
@dataclass
class Block:
    kind: str                     # heading | para | item | table | quote | boldline
    raw: str
    level: int = 0
    ordered: bool = False
    sec: int = 0
    para_no: int = 0
    clean: str = ""
    words: int = 0
    sent_ids: list = field(default_factory=list)


@dataclass
class Sentence:
    text: str
    norm: str
    words: int
    block: int
    kind: str
    sec: int
    para_no: int
    idx: int
    first: str


@dataclass
class Issue:
    id: str
    severity: str
    message: str
    match: str = ""
    excerpt: str = ""
    where: str = ""
    pos: tuple = (10**9, 0)


RX_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*$")
RX_HR = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})$")
RX_ITEM = re.compile(r"^([-*+•]|[0-9۰-۹]+[.)])\s+(.*)$")
RX_BOLDLINE = re.compile(r"^\*\*[^*]+\*\*[:：]?$")
RX_TABLE_SEP = re.compile(r"^[\s|:\-]+$")


def parse_blocks(md: str) -> list:
    lines = md.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks, para = [], []
    in_code = in_comment = False

    def flush():
        if para:
            text = " ".join(x.strip() for x in para)
            blocks.append(Block("boldline" if RX_BOLDLINE.match(text) else "para", text))
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if in_comment:
            in_comment = "-->" not in s
            i += 1
            continue
        if s.startswith("<!--"):
            flush()
            in_comment = "-->" not in s
            i += 1
            continue
        if s.startswith("```") or s.startswith("~~~"):
            flush()
            in_code = not in_code
            i += 1
            continue
        if in_code:
            i += 1
            continue
        if not s:
            flush()
            i += 1
            continue
        m = RX_HEADING.match(s)
        if m:
            flush()
            blocks.append(Block("heading", m.group(2).strip(), level=len(m.group(1))))
            i += 1
            continue
        if RX_HR.match(s):
            flush()
            i += 1
            continue
        if s.startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip())
                i += 1
            blocks.append(Block("table", "\n".join(rows)))
            continue
        m = RX_ITEM.match(s)
        if m:
            flush()
            text, j = m.group(2), i + 1
            while j < len(lines):
                nxt = lines[j]
                if not nxt.strip() or RX_ITEM.match(nxt.strip()) or not nxt[:1].isspace():
                    break
                text += " " + nxt.strip()
                j += 1
            blocks.append(Block("item", text, ordered=m.group(1)[0].isdigit()))
            i = j
            continue
        if s.startswith(">"):
            flush()
            quote = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(lines[i].strip().lstrip(">").strip())
                i += 1
            blocks.append(Block("quote", " ".join(quote)))
            continue
        para.append(s)
        i += 1
    flush()
    return blocks


# ---------------------------------------------------------------------------
# Fixed patterns (code-level checks)
# ---------------------------------------------------------------------------
_TOK_FA = r"[^\s،؛.؟!:«»()\[\]]+"
RX_TRIAD = {
    "fa": re.compile(rf"(?<!، )(?<!\w)((?:{_TOK_FA} )?{_TOK_FA})، ((?:{_TOK_FA} )?{_TOK_FA}) و "
                     rf"((?:{_TOK_FA} )?{_TOK_FA})(?=$|[\s،؛.؟!:»)])"),
    "en": re.compile(r"(?<!, )\b((?:[A-Za-z0-9'’-]+ )?[A-Za-z0-9'’-]+), ((?:[A-Za-z0-9'’-]+ )?"
                     r"[A-Za-z0-9'’-]+),? (?:and|or) ((?:[A-Za-z0-9'’-]+ )?[A-Za-z0-9'’-]+)\b",
                     re.IGNORECASE),
}
FA_VERBS = set(("است هست نیست بود بودند شد شود شوند شده کرد کند کنند کنید کنیم کرده دارد دارند "
                "دارید داریم داشت باشد باشید باشند بزنید بروید بدهید دهید بخرید نکنید نزنید "
                "ببینید بگیرید بگذارید بنویسید بخوانید کنم کردم کردیم کردند بکنید").split())


def is_fa_verb_phrase(x: str) -> bool:
    toks = x.split()
    return bool(toks) and (toks[-1] in FA_VERBS or "می" in toks or "نمی" in toks)


RX_BOLD_LEAD = re.compile(r"^\*\*[^*]{1,80}?(?:\*\*\s*[:：]|[:：]\s*\*\*)")
RX_BOLD = re.compile(r"\*\*[^*]+\*\*|__[^_]+__")
RX_LINK = re.compile(r"(?<!!)\[([^\]]+)\]\([^)]+\)")
RX_VAGUE_ANCHOR = re.compile(r"^(اینجا|این جا|کلیک کنید|اینجا کلیک کنید|این لینک|لینک|این صفحه|بیشتر بخوانید|"
                             r"here|click here|this link|this page|read more|learn more|link)$")
RX_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️]")
RX_QUOTED = re.compile(r"«[^»]*»|\"[^\"]*\"|“[^”]*”")
RX_PRE = {
    "fa": re.compile(r"^(?:(?:حتما|با کمال میل|چشم|بله|البته که|عالیه)(?:[!،,.\s]|$)|"
                     r"(?:این هم|اینم|در ادامه|در زیر|اینجا) (?:متن|بخش|پاراگراف|مقدمه|نسخه|پیش ?نویس))"),
    "en": re.compile(r"^(?:sure|certainly|of course|absolutely|great question|"
                     r"here(?:'s| is| are) (?:the|a|an|your)|below is)\b", re.IGNORECASE),
}
RX_POST = {
    "fa": re.compile(r"امیدوار(?:م|یم)[^.؟!]{0,50}(?:مفید|کمک|به کار|به درد)|"
                     r"اگر (?:سوال|سوالی|پرسشی)[^.؟!]{0,30}(?:بپرسید|در خدمتم|بگویید|داشتید)|"
                     r"در خدمت(?:م| شما هستم)"),
    "en": re.compile(r"hope (?:this|that|it) helps|let me know|feel free to (?:ask|reach)|"
                     r"happy to help|if you have any (?:other |more )?questions", re.IGNORECASE),
}
RX_META = re.compile(r"(?:تعداد کلمات|شمار کلمات|word count)\s*[:：]?\s*[0-9۰-۹]+|"
                     r"\((?:حدود |about |~)?[0-9۰-۹]+ (?:کلمه|words)\)", re.IGNORECASE)
RX_STAT = re.compile(r"[0-9۰-۹][0-9۰-۹.,٫٬]*\s*(?:درصد|٪|%|برابر|میلیون|میلیارد|percent|"
                     r"times\b|million|billion)", re.IGNORECASE)
ZWNJ_RXS = [
    re.compile(r"(?<![\w‌])(?:ن?می) [؀-ۿ]+"),
    re.compile(r"[؀-ۿ]+ (?:ها|های|هایی|هایم|هایت|هایش|هایمان|هایتان|هایشان)(?![\w‌])"),
    re.compile(r"[؀-ۿ]+ (?:تر|ترین|تری)(?![\w‌])(?! و تازه)"),
    re.compile(r"[؀-ۿ]+ه (?:ی|ای|اش|ام|ات|اند|ایم|اید)(?![\w‌])"),
]
RX_NUMBER_WORDS = {
    "fa": re.compile(r"\b(دو|سه|چهار|پنج|شش|هفت|هشت|ده|یازده|دوازده|پانزده|بیست|سی|چهل|پنجاه|شصت|"
                     r"هفتاد|هشتاد|نود|صد|دویست|سیصد|پانصد|هزار|میلیون|میلیارد|نیم|ربع|درصد|ثانیه|"
                     r"دقیقه|ساعت|تومان|ریال|دلار|پوند|یورو|کیلو|کیلوگرم|گرم|متر|سانت|اینچ|گیگابایت|"
                     r"ترابایت|وات|ولت|آمپر)\b"),
    "en": re.compile(r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|"
                     r"thirty|forty|fifty|hundred|thousand|million|billion|half|quarter|percent|"
                     r"seconds?|minutes?|hours?|days?|weeks?|months?|years?|pounds?|dollars?|euros?|"
                     r"inch(es)?|metres?|meters?|grams?|kilos?|watts?|volts?|GB|TB|mAh)\b", re.IGNORECASE),
}
FAQ_HEADING = re.compile(r"سوالات متداول|پرسش ?های متداول|پرسش و پاسخ|\bfaq\b|frequently asked",
                         re.IGNORECASE)


# ---------------------------------------------------------------------------
# The linter
# ---------------------------------------------------------------------------
class Linter:
    def __init__(self, text, lang, lex, stype="body", keyword="", budget=0,
                 previous="", no_author_notes=False):
        self.text = text
        self.lang = lang
        self.lex = lex
        self.stype = stype
        self.keyword = keyword.strip()
        self.budget = budget
        self.previous = previous
        self.no_author_notes = no_author_notes
        self.blocks = parse_blocks(text)
        self.sents: list = []
        self.issues: list = []
        self.titles = {0: ""}
        self.sections: dict = {}
        self._taken: dict = {}
        self._build()
        self.stats = self._stats()

    # -------------------------------------------------------------- build
    def _build(self):
        sec = para_no = 0
        for bi, b in enumerate(self.blocks):
            if b.kind == "heading" and b.level == 2:
                sec += 1
                self.titles[sec] = clean_inline(b.raw)
            b.sec = sec
            self.sections.setdefault(sec, []).append(bi)
            if b.kind == "table":
                cells = []
                for row in b.raw.split("\n"):
                    if RX_TABLE_SEP.match(row):
                        continue
                    cells += [clean_inline(c) for c in row.strip().strip("|").split("|") if c.strip()]
                units = cells
                b.clean = " | ".join(cells)
            else:
                b.clean = clean_inline(b.raw)
                units = ([b.clean] if b.kind in ("heading", "boldline")
                         else split_sentences(b.clean, self.lang))
            if b.kind == "para":
                para_no += 1
                b.para_no = para_no
            for k, s in enumerate(units, 1):
                norm = normalize(s)
                sent = Sentence(s, norm, count_words(s), bi, b.kind, sec, b.para_no, k,
                                first_word(norm))
                b.sent_ids.append(len(self.sents))
                self.sents.append(sent)
            b.words = sum(self.sents[i].words for i in b.sent_ids)

    def _stats(self) -> dict:
        prose = [s.words for s in self.sents if s.kind == "para"]
        m, sd, cv = mean_sd_cv(prose)
        paras = [b for b in self.blocks if b.kind == "para"]
        body = sum(b.words for b in self.blocks if b.kind in ("para", "item", "quote", "table"))
        prose_words = sum(b.words for b in self.blocks if b.kind in ("para", "quote"))
        half = len(prose) // 2
        n = len(prose) or 1
        bn = burstiness_bn(prose)
        return {
            "words": body,
            "sentences": len(prose),
            "mean": round(m, 1),
            "sd": round(sd, 1),
            "cv": round(cv, 2),
            "burstiness": round(bn, 3) if bn is not None else None,
            "short_share": round(sum(1 for x in prose if x <= CONFIG["short_max"]) / n, 2),
            "long_share": round(sum(1 for x in prose if x >= CONFIG["long_min"]) / n, 2),
            "min": min(prose) if prose else 0,
            "max": max(prose) if prose else 0,
            "paragraphs": len(paras),
            "para_words": [b.words for b in paras],
            "para_sents": [len(b.sent_ids) for b in paras],
            "para_cv": round(mean_sd_cv([b.words for b in paras])[2], 2),
            "prose_ratio": round(prose_words / body, 2) if body else 1.0,
            "cv_first_half": round(mean_sd_cv(prose[:half])[2], 2) if half >= 4 else None,
            "cv_second_half": round(mean_sd_cv(prose[half:])[2], 2) if half >= 4 else None,
            "list_items": sum(1 for b in self.blocks if b.kind == "item"),
            "headings": sum(1 for b in self.blocks if b.kind == "heading"),
            "placeholders": len(RX_PLACEHOLDER.findall(self.text)),
        }

    # ------------------------------------------------------------ helpers
    def where(self, s) -> str:
        parts = []
        if len(self.titles) > 1:
            title = self.titles.get(s.sec, "")
            parts.append(f"بخش «{title}»" if title else "پیش از اولین H2")
        if s.kind == "para":
            parts.append(f"پاراگراف {fa(s.para_no)}، جمله {fa(s.idx)}")
        else:
            parts.append(KIND_FA.get(s.kind, s.kind))
        return "، ".join(parts)

    def add(self, iid, sev, msg, s=None, match=""):
        iss = Issue(iid, sev, msg, match=match)
        if s is not None:
            iss.excerpt = display(s.text)
            iss.where = self.where(s)
            iss.pos = (s.block, s.idx)
        self.issues.append(iss)

    def flagged(self, s, prefixes=("lex.",)) -> bool:
        pos = (s.block, s.idx)
        return any(i.pos == pos and i.id.startswith(prefixes) for i in self.issues)

    def conj_hint(self) -> str:
        return ("«اگر»، «چون»، «وقتی» یا «تا»" if self.lang == "fa"
                else "if، because، when یا so that")

    # ------------------------------------------------------------- checks
    def run(self) -> dict:
        self.check_lexicon()
        self.check_rhythm()
        self.check_starts()
        self.check_patterns()
        self.check_format()
        if self.lang == "fa":
            self.check_orthography_fa()
        else:
            self.check_english()
        self.check_keyword()
        self.check_truth()
        self.check_section_type()
        self.check_previous()
        self.check_specificity()
        self.issues.sort(key=lambda i: (SEV_RANK[i.severity], i.pos))
        counts = Counter(i.severity for i in self.issues)
        return {
            "version": __version__,
            "lang": self.lang,
            "type": self.stype,
            "stats": self.stats,
            "counts": {k: counts.get(k, 0) for k in SEVERITIES},
            "issues": [i.__dict__ for i in self.issues],
        }

    # rhythm -------------------------------------------------------------
    def check_rhythm(self):
        C = CONFIG
        for b in self.blocks:
            if b.kind != "para":
                continue
            ss = [self.sents[i] for i in b.sent_ids]
            n = len(ss)
            if n >= 3 and not any(s.words <= C["short_max"] for s in ss):
                self.add("rhythm.no_short", "warn",
                         f"این پاراگراف {fa(n)} جمله دارد و هیچ‌کدام کوتاه (۸ کلمه یا کمتر) نیست. "
                         "یکی را کوتاه و رک کن: حرف اصلی، یک هشدار یا یک عدد.", ss[0])
            if b.words > C["para_max_words"] or n > C["para_max_sents"]:
                self.add("rhythm.para_long", "warn",
                         f"پاراگراف بلند است: {fa(b.words)} کلمه و {fa(n)} جمله (سقف ۱۰۰ کلمه و ۶ جمله). "
                         "از جای منطقی‌اش بشکن.", ss[0])
            i = 0
            while i + 2 < n:
                trio = [s.words for s in ss[i:i + 3]]
                if max(trio) - min(trio) <= C["flat_run_tol"]:
                    self.add("rhythm.flat_run", "warn",
                             f"سه جمله‌ی پشت سر هم با طول نزدیک ({'، '.join(fa(x) for x in trio)} کلمه). "
                             "یکی را کوتاه کن یا دو تا را یکی کن.", ss[i])
                    i += 3
                else:
                    i += 1

        paras = [b for b in self.blocks if b.kind == "para"]
        for a, b in zip(paras, paras[1:]):
            na, nb = len(a.sent_ids), len(b.sent_ids)
            if (na == nb and na >= 2 and a.sec == b.sec
                    and abs(a.words - b.words) <= C["twin_para_tol"] * max(a.words, b.words)):
                self.add("rhythm.para_twins", "warn",
                         f"پاراگراف‌های {fa(a.para_no)} و {fa(b.para_no)} هم‌اندازه‌اند "
                         f"({fa(na)} جمله، {fa(a.words)} و {fa(b.words)} کلمه). یکی را کوتاه‌تر یا بلندتر کن.",
                         self.sents[b.sent_ids[0]])

        for sec, bids in self.sections.items():
            ps = [self.blocks[i] for i in bids if self.blocks[i].kind == "para"]
            ss = [self.sents[j] for b in ps for j in b.sent_ids]
            if not ss:
                continue
            title = self.titles.get(sec, "")
            label = f"بخش «{title}»" if title else "این متن"
            if (sum(s.words for s in ss) >= C["long_needed_min_words"]
                    and not any(s.words >= C["long_min"] for s in ss)):
                self.add("rhythm.no_long", "warn",
                         f"{label} هیچ جمله‌ی بلندی (۲۵ کلمه یا بیشتر) ندارد. یک فکر پیچیده را با "
                         f"{self.conj_hint()} در یک جمله کامل کن.", ss[0])
            if len(ps) >= 3 and not any(len(b.sent_ids) <= 2 for b in ps):
                self.add("rhythm.no_short_para", "warn",
                         f"{label} هیچ پاراگراف یک یا دوجمله‌ای ندارد. یکی را کوتاه کن تا ریتم بشکند.",
                         self.sents[ps[1].sent_ids[0]])

        lengths = [s.words for s in self.sents if s.kind == "para"]
        if len(lengths) >= C["global_min_sents"]:
            m, _, cv = mean_sd_cv(lengths)
            lo, hi = C["mean_range"]
            if not lo <= m <= hi:
                tip = ("جمله‌های طولانی را بشکن." if m > hi
                       else "چند فکر مرتبط را در جمله‌های بلندتر به هم وصل کن.")
                self.add("rhythm.mean", "warn",
                         f"میانگین طول جمله {fa(round(m, 1))} کلمه است (هدف حدود {fa(lo)} تا {fa(hi)}). {tip}")
            if cv < C["cv_min"]:
                self.add("rhythm.cv", "warn",
                         f"ریتم یکنواخت است: ضریب تغییرات طول جمله {fa(round(cv, 2))} است "
                         f"(حداقل {fa(C['cv_min'])}). کنار جمله‌های متوسط، جمله‌ی خیلی کوتاه و جمله‌ی بلند بیاور.")
        if len(lengths) >= C["decay_min_sents"]:
            half = len(lengths) // 2
            cv1, cv2 = mean_sd_cv(lengths[:half])[2], mean_sd_cv(lengths[half:])[2]
            if cv1 > 0 and cv2 < C["decay_ratio"] * cv1 and cv2 < C["cv_min"]:
                self.add("rhythm.decay", "warn",
                         f"نیمه‌ی دوم متن صاف‌تر از نیمه‌ی اول است (ضریب تغییرات {fa(round(cv1, 2))} ← "
                         f"{fa(round(cv2, 2))}). در نیمه‌ی دوم هم جمله‌ی کوتاه و بلند بیاور و جزئیات را کم نکن.")

    # sentence openings -------------------------------------------------
    def check_starts(self):
        C = CONFIG
        prev, run = None, 1
        for s in self.sents:
            if s.kind != "para":
                prev, run = None, 1
                continue
            if prev is not None and s.first and s.first == prev.first and s.sec == prev.sec:
                run += 1
                allowed = 2 if s.first in PARALLEL_OK else 1
                if run == allowed + 1:
                    self.add("rhythm.same_start", "warn",
                             f"{fa(run)} جمله‌ی پشت سر هم با «{s.first}» شروع شده‌اند. شروع یکی را عوض کن.", s)
            else:
                run = 1
            prev = s

        prose = [s for s in self.sents if s.kind == "para"]
        if len(prose) >= C["global_min_sents"]:
            words = THIS_WORDS[self.lang]
            share = sum(1 for s in prose if s.first in words) / len(prose)
            if share > C["this_start_max"]:
                self.add("rhythm.this_start", "warn",
                         f"{fa(round(share * 100))} درصد جمله‌ها با «{'/'.join(sorted(words))}» شروع شده‌اند "
                         "(سقف ۲۵ درصد). اسم را تکرار کن یا جمله را از نو بساز.")

        paras = [b for b in self.blocks if b.kind == "para" and b.sent_ids]
        if len(paras) >= 4:
            w, k = Counter(self.sents[b.sent_ids[0]].first for b in paras).most_common(1)[0]
            if w and k >= 3 and k / len(paras) >= 0.4:
                self.add("rhythm.para_same_start", "warn",
                         f"{fa(k)} پاراگراف از {fa(len(paras))} پاراگراف با «{w}» شروع شده‌اند.")

        conns = self.lex.special("connectors")
        for b in paras:
            hits = []
            for i in b.sent_ids:
                s = self.sents[i]
                if self.flagged(s, ("lex.sentence_start", "lex.closing")):
                    continue
                for rx in conns:
                    m = rx.match(lead_strip(s.norm))
                    if m:
                        hits.append((s, m.group(0)))
                        break
            if len(hits) > 1:
                listed = "، ".join(f"«{h[1]}»" for h in hits)
                self.add("rhythm.connectors", "warn",
                         f"در این پاراگراف {fa(len(hits))} جمله با حرف ربط شروع شده‌اند ({listed}). "
                         "حداکثر یکی بماند؛ پیوند را از دل معنا بساز.", hits[1][0])

    # rhetorical patterns -----------------------------------------------
    def check_patterns(self):
        wrap = self.lex.special("wrapup")
        paras = [b for b in self.blocks if b.kind == "para" and b.sent_ids]
        last = paras[-1] if paras else None
        for b in paras:
            if len(b.sent_ids) < 2 and b is not last:
                continue
            s = self.sents[b.sent_ids[-1]]
            if self.flagged(s, ("lex.closing", "lex.sentence_start")):
                continue
            for rx in wrap:
                m = rx.match(lead_strip(s.norm))
                if m:
                    self.add("pattern.wrapup", "warn",
                             "جمله‌ی آخر پاراگراف با حرف جمع‌بندی شروع شده و احتمالاً همان حرف قبلی را "
                             "تکرار می‌کند. حذفش کن یا مفیدترین جزء را جایش بگذار.", s, match=m.group(0))
                    break

        rx_triad = RX_TRIAD[self.lang]
        for sec, bids in self.sections.items():
            found = []
            for bi in bids:
                if self.blocks[bi].kind not in ("para", "quote"):
                    continue
                for i in self.blocks[bi].sent_ids:
                    s = self.sents[i]
                    for m in rx_triad.finditer(s.norm):
                        if self.lang == "fa" and any(is_fa_verb_phrase(g) for g in m.groups()):
                            continue
                        found.append((s, m.group(0)))
            if len(found) > CONFIG["triad_cap"]:
                listed = "، ".join(f"«{f[1]}»" for f in found[:4])
                self.add("pattern.triad", "warn",
                         f"{fa(len(found))} ساخت سه‌تایی در یک بخش ({listed}). حداکثر یکی؛ اگر دو یا "
                         "چهار مورد واقعی داری، به‌زور سه نکن.", found[1][0])

        rq = []
        for b in paras:
            ss = [self.sents[i] for i in b.sent_ids]
            for a, c in zip(ss, ss[1:]):
                if re.search(r"[؟?][\"»”)]*$", a.text) and a.words <= 6 and c.words <= 8:
                    rq.append(a)
        if len(rq) > CONFIG["rq_cap"]:
            self.add("pattern.rhetorical_q", "warn",
                     f"{fa(len(rq))} سؤال بلاغی با جواب فوری («نتیجه؟ عالی.»). حداکثر یک بار در کل مقاله.",
                     rq[1])

    # lexicon -------------------------------------------------------------
    def _scope_ok(self, scope, kind) -> bool:
        if scope == "heading":
            return kind in ("heading", "boldline")
        if scope == "prose":
            return kind in ("para", "item", "quote", "table")
        return True

    def _matches(self, cat, entry) -> list:
        out = []
        for sid, s in enumerate(self.sents):
            if not self._scope_ok(cat.scope, s.kind):
                continue
            for m in entry.rx.finditer(s.norm):
                if not m.group(0).strip():
                    continue
                spans = self._taken.setdefault((cat.name, sid), [])
                if any(m.start() < e and m.end() > b for b, e in spans):
                    continue
                if cat.skip == "source" and has_source_hint(s.text, self.lang):
                    continue
                spans.append((m.start(), m.end()))
                out.append((s, m.group(0).strip()))
        return out

    def check_lexicon(self):
        for cat in self.lex.categories:
            if cat.special:
                continue
            if cat.cap is not None:
                hits = [(e, s, m) for e in cat.entries for s, m in self._matches(cat, e)]
                if len(hits) > cat.cap:
                    listed = "، ".join(f"«{h[2]}»" for h in hits[:4])
                    sugg = hits[0][0].suggestion
                    self.add(f"lex.{cat.name}", hits[0][0].severity,
                             f"{fa(len(hits))} بار ({listed}); سقف {fa(cat.cap)}. {sugg}", hits[cat.cap][1])
                continue
            for e in cat.entries:
                hits = self._matches(cat, e)
                if len(hits) <= cat.max:
                    continue
                if cat.max == 0:
                    for s, m in hits:
                        self.add(f"lex.{cat.name}", e.severity, e.suggestion, s, match=m)
                else:
                    self.add(f"lex.{cat.name}", e.severity,
                             f"{fa(len(hits))} بار آمده (سقف {fa(cat.max)}). {e.suggestion}",
                             hits[cat.max][0], match=hits[0][1])

    # formatting ----------------------------------------------------------
    def check_format(self):
        C, st = CONFIG, self.stats
        if (self.stype not in ("steps", "list", "comparison", "pros_cons")
                and st["words"] >= 80 and st["prose_ratio"] < C["prose_min"]):
            self.add("format.prose", "warn",
                     f"فقط {fa(round(st['prose_ratio'] * 100))} درصد متن نثر است (حداقل ۷۵ درصد). "
                     "استدلال و توضیح را از فهرست به پاراگراف برگردان.")

        items = [b for b in self.blocks if b.kind == "item"]
        lead = [b for b in items if RX_BOLD_LEAD.match(b.raw)]
        if len(lead) >= 2:
            self.add("format.bold_leadin", "warn",
                     f"{fa(len(lead))} مورد فهرست با قالب «**عنوان:** توضیح». این قالب ماشینی است؛ "
                     "سرتیتر بولد را بردار یا موردها را به نثر برگردان.", self.sents[lead[0].sent_ids[0]])
        bold = sum(len(RX_BOLD.findall(b.raw)) for b in self.blocks if b.kind in ("para", "item", "quote"))
        if bold > C["bold_max"]:
            self.add("format.bold", "warn", f"{fa(bold)} بار بولد (سقف {fa(C['bold_max'])}).")

        body = [s for s in self.sents if s.kind != "heading"]
        dash_sents = [s for s in body if "—" in s.text or " – " in s.text]
        dashes = sum(s.text.count("—") + s.text.count(" – ") for s in body)
        if dashes and self.lang == "fa":
            self.add("format.emdash", "error",
                     f"{fa(dashes)} خط تیره‌ی بلند (—) در متن فارسی. به جایش ویرگول، پرانتز یا دو جمله.",
                     dash_sents[0])
        elif self.lang == "en":
            allowed = max(1, st["words"] // C["en_dash_words"])
            if dashes > allowed:
                self.add("format.emdash", "warn",
                         f"{fa(dashes)} em dash در {fa(st['words'])} کلمه (سقف {fa(allowed)}). "
                         "بیشترشان را با ویرگول، پرانتز یا جمله‌ی جدا عوض کن.", dash_sents[0])

        emoji = [s for s in self.sents if RX_EMOJI.search(s.text)]
        if emoji:
            self.add("format.emoji", "error", "ایموجی در متن. حذفش کن.", emoji[0])
        excl = [s for s in body if "!" in RX_QUOTED.sub("", s.text)]
        if excl:
            self.add("format.exclaim", "warn",
                     f"{fa(len(excl))} جمله با علامت تعجب بیرون از نقل‌قول. حذفش کن.", excl[0])
        ell = [s for s in body if "..." in s.text or "…" in s.text]
        if ell:
            self.add("format.ellipsis", "warn", f"{fa(len(ell))} جمله با سه‌نقطه. حذفش کن.", ell[0])

        links = RX_LINK.findall(self.text)
        allowed_links = max(1, st["words"] // 250)
        if len(links) > allowed_links:
            self.add("format.links", "warn",
                     f"{fa(len(links))} لینک در {fa(st['words'])} کلمه (سقف حدود یکی در هر ۲۵۰ کلمه).")
        vague_anchors = [a for a in links if RX_VAGUE_ANCHOR.match(normalize(a).lower())]
        if vague_anchors:
            self.add("format.anchor", "warn",
                     f"متن لنگر مبهم ({'، '.join('«' + a + '»' for a in vague_anchors[:3])}). "
                     "متن لنگر باید بگوید صفحه‌ی مقصد درباره‌ی چیست.")

        if self.stype != "article" and any(b.kind == "heading" and b.level == 1 for b in self.blocks):
            self.add("format.h1", "warn", "خروجی یک بخش نباید تیتر H1 داشته باشد.")
        if self.lang == "en":
            small = {"a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "for", "with",
                     "vs", "at", "by", "from", "as", "is", "it"}
            for s in self.sents:
                if s.kind != "heading":
                    continue
                words = [w for w in re.findall(r"[A-Za-z][\w'’-]*", s.text)[1:] if w.lower() not in small]
                caps = [w for w in words if w[0].isupper() and not w.isupper()]
                if len(caps) >= 2 and len(caps) >= 0.6 * len(words):
                    self.add("format.title_case", "warn",
                             "تیتر انگلیسی باید sentence case باشد (فقط حرف اول و اسم خاص بزرگ).", s)

        texts = [b for b in self.blocks if b.clean]
        if texts:
            first, last = normalize(texts[0].clean), normalize(texts[-1].clean)
            if RX_PRE[self.lang].search(first):
                self.add("format.chatbot", "error",
                         "خروجی با جمله‌ی چت‌بات شروع شده. فقط متن بخش را بده.",
                         self.sents[texts[0].sent_ids[0]])
            tail = self.sents[texts[-1].sent_ids[-1]]
            if RX_POST[self.lang].search(last) and not self.flagged(tail):
                self.add("format.chatbot", "error", "خروجی با جمله‌ی چت‌بات تمام شده. حذفش کن.", tail)
        if RX_META.search(normalize(self.text)):
            self.add("format.meta", "error", "شمارش کلمه یا یادداشت درباره‌ی متن در خروجی آمده. حذفش کن.")

    # Persian orthography -----------------------------------------------
    def check_orthography_fa(self):
        units = [s for s in self.sents if s.text]

        def report(iid, sev, msg, hits, fix=None, limit=4):
            if not hits:
                return
            examples = []
            for _, h in hits[:limit]:
                examples.append(f"«{h}» ← «{fix(h)}»" if fix else f"«{h}»")
            self.add(iid, sev, f"{msg} ({fa(len(hits))} مورد): {'، '.join(examples)}", hits[0][0])

        report("ortho.arabic_letters", "warn", "«ي» یا «ك» عربی؛ «ی» و «ک» فارسی بنویس",
               [(s, m.group(0)) for s in units for m in re.finditer(r"\S*[يك]\S*", s.text)])
        zw = [(s, m.group(0)) for s in units for rx in ZWNJ_RXS for m in rx.finditer(s.text)]
        report("ortho.zwnj", "warn", "فاصله به جای نیم‌فاصله؛ این‌ها را با نیم‌فاصله بنویس", zw,
               fix=lambda h: h.replace(" ", "‌"))
        report("ortho.latin_comma", "warn", "ویرگول لاتین «,» در متن فارسی؛ «،» بنویس",
               [(s, m.group(0)) for s in units
                for m in re.finditer(r"\S*[؀-ۿ]\s?,\S*|\S*,\s?[؀-ۿ]\S*", s.text)])
        report("ortho.latin_qmark", "warn", "علامت سؤال لاتین «?» یا نقطه‌ویرگول «;» بعد از متن فارسی؛ «؟» و «؛» بنویس",
               [(s, m.group(0)) for s in units for m in re.finditer(r"\S*[؀-ۿ]\s?[?;]", s.text)])
        report("ortho.spacing", "warn", "فاصله‌ی اشتباه کنار علامت‌ها (فاصله قبل از علامت یا نبودِ فاصله بعد از «،»)",
               [(s, m.group(0)) for s in units for m in re.finditer(
                   r"\S*[؀-ۿ] +[،؛.؟!:](?=\s|$)|\S*،(?=[؀-ۿA-Za-z])\S*|"
                   r"\S*[؀-ۿ]\.(?=[؀-ۿ])\S*", s.text)])
        report("ortho.straight_quotes", "info", "گیومه‌ی انگلیسی؛ برای نقل‌قول «» بنویس",
               [(s, '"') for s in units if '"' in s.text])

        latin_digits = []
        for s in units:
            if s.kind == "heading" and not RX_FA.search(s.text):
                continue
            toks = s.text.split()
            for k, t in enumerate(toks):
                if not re.search(r"[0-9]", t) or RX_LATIN.search(t) or "§" in t:
                    continue
                near = toks[max(0, k - 1):k] + toks[k + 1:k + 2]
                if any(RX_LATIN.search(x) for x in near):
                    continue
                latin_digits.append((s, t))
        report("ortho.latin_digits", "warn",
               "رقم لاتین در متن فارسی؛ به جز نام مدل، نسخه و کد، رقم فارسی بنویس", latin_digits)

    # English ---------------------------------------------------------------
    def check_english(self):
        semis = [s for s in self.sents if s.kind != "heading" and ";" in s.text]
        n = sum(s.text.count(";") for s in semis)
        if n > max(1, self.stats["words"] // 300):
            self.add("en.semicolons", "info",
                     f"{fa(n)} نقطه‌ویرگول در {fa(self.stats['words'])} کلمه. فقط جایی که واقعاً دو بند را وصل می‌کند.",
                     semis[0])

    # keyword ---------------------------------------------------------------
    def check_keyword(self):
        if not self.keyword:
            return
        kw = normalize(self.keyword).lower()
        toks = [t for t in kw.split(" ") if t]
        rx = re.compile(r"(?<!\w)" + r"\s*".join(re.escape(t) for t in toks) + r"(?!\w)", re.IGNORECASE)
        if self.stype in ("intro", "article"):
            words, buf = 0, []
            for b in self.blocks:
                if b.kind == "heading" and b.level <= 2 and buf:
                    break
                if b.kind not in ("para", "item", "quote"):
                    continue
                for w in b.clean.split():
                    buf.append(w)
                    words += 1
                    if words >= CONFIG["kw_window"]:
                        break
                if words >= CONFIG["kw_window"]:
                    break
            window = normalize(" ".join(buf)).lower()
            if not rx.search(window):
                wtoks = set(window.split(" "))
                content = [t for t in toks if len(t) > 1]
                cover = sum(1 for t in content if t in wtoks) / (len(content) or 1)
                if cover >= 0.6:
                    self.add("kw.natural_form", "info",
                             f"کلمه کلیدی عیناً در ۱۰۰ کلمه‌ی اول نیست، ولی {fa(round(cover * 100))} درصد واژه‌هایش "
                             "آمده؛ اگر شکل طبیعی‌اش است، درست است.")
                else:
                    self.add("kw.missing_intro", "warn",
                             f"کلمه کلیدی «{self.keyword}» در ۱۰۰ کلمه‌ی اول نیامده. یک بار، طبیعی و با شکل "
                             "دستوری درست، بیاورش.")
        all_text = " ".join(s.norm for s in self.sents).lower()
        hits = len(rx.findall(all_text))
        total = max(1, self.stats["words"])
        density = hits * 100 / total
        if hits >= 3 and density > CONFIG["kw_density_max"]:
            self.add("kw.density", "warn",
                     f"کلمه کلیدی {fa(hits)} بار در {fa(total)} کلمه آمده ({fa(round(density, 1))} درصد). "
                     "زیاد است؛ چند تا را با ضمیر یا بازنویسی جمله کم کن.")

    # truthfulness ------------------------------------------------------------
    def check_truth(self):
        ph = RX_PLACEHOLDER.findall(self.text)
        if ph:
            listed = "، ".join(ph[:5])
            self.add("truth.placeholders", "info",
                     f"{fa(len(ph))} جای خالی که باید انسان پرش کند: {listed}")
        sev = "error" if self.no_author_notes else "info"
        tip = ("یادداشت نویسنده خالی است؛ این ادعای تجربه را بردار یا [تجربه‌ی نویسنده: …] بگذار."
               if self.no_author_notes else "فقط اگر در یادداشت نویسنده آمده نگه دار.")
        fp = self.lex.by_name.get("first_person")
        if fp:
            for e in fp.entries:
                for s, m in self._matches(fp, e):
                    self.add("truth.first_person", sev, f"ادعای تجربه‌ی اول‌شخص. {tip}", s, match=m)
        stats = [s for s in self.sents if s.kind != "heading" and RX_STAT.search(s.text)]
        for s in stats[:8]:
            self.add("truth.numbers", "info", "ادعای عددی؛ با منابع تطبیق بده.", s)

    # section playbooks ------------------------------------------------------
    def check_section_type(self):
        C, t = CONFIG, self.stype
        words = self.stats["words"]
        if self.budget:
            lo, hi = self.budget * (1 - C["budget_tol"]), self.budget * (1 + C["budget_tol"])
            if not lo <= words <= hi:
                self.add("section.budget", "warn",
                         f"طول بخش {fa(words)} کلمه است؛ بودجه {fa(self.budget)} کلمه (±۲۵٪).")
        elif t in C["lengths"]:
            lo, hi = C["lengths"][t]
            if not lo <= words <= hi:
                self.add("section.length", "warn",
                         f"این بخش ({t}) {fa(words)} کلمه است؛ هدف {fa(lo)} تا {fa(hi)}.")

        if t == "intro" and any(b.kind == "heading" for b in self.blocks):
            self.add("section.intro_heading", "warn", "مقدمه نباید تیتر داشته باشد.")

        if t == "article":
            intro = [b for b in self.blocks if b.sec == 0 and b.kind in ("para", "item", "quote")]
            iw = sum(b.words for b in intro)
            lo, hi = C["lengths"]["intro"]
            if intro and not lo <= iw <= hi:
                self.add("section.length", "warn", f"مقدمه {fa(iw)} کلمه است؛ هدف {fa(lo)} تا {fa(hi)}.")
            h2_words = [sum(self.blocks[i].words for i in bids) for sec, bids in self.sections.items() if sec]
            if len(h2_words) >= 4 and mean_sd_cv(h2_words)[2] < C["subsection_cv"]:
                self.add("section.uniform_h2", "warn",
                         f"بخش‌های H2 تقریباً هم‌اندازه‌اند ({'، '.join(fa(w) for w in h2_words)} کلمه). "
                         "طول را اهمیت تعیین کند.")

        for sec, bids in self.sections.items():
            sizes, cur = [], None
            for i in bids:
                b = self.blocks[i]
                if b.kind == "heading" and b.level == 3:
                    cur = 0
                    sizes.append(cur)
                elif b.kind == "heading":
                    cur = None
                elif cur is not None:
                    sizes[-1] += b.words
            if len(sizes) >= 3 and mean_sd_cv(sizes)[2] < C["subsection_cv"]:
                self.add("section.uniform_h3", "warn",
                         f"زیربخش‌های H3 تقریباً هم‌اندازه‌اند ({'، '.join(fa(x) for x in sizes)} کلمه). "
                         "یکی کوتاه و رک، یکی با مثال، یکی با عدد.")

        if t == "faq":
            self._check_faq(range(len(self.blocks)))
        elif t == "article":
            for sec, bids in self.sections.items():
                if sec and FAQ_HEADING.search(normalize(self.titles.get(sec, ""))):
                    self._check_faq(bids)

        items = [b for b in self.blocks if b.kind == "item"]
        ordered = [b for b in items if b.ordered]
        if t == "steps":
            if not ordered:
                self.add("section.steps_unordered", "warn", "بخش آموزش قدم‌به‌قدم فهرست شماره‌دار ندارد.")
            sizes = [b.words for b in ordered]
            if len(sizes) >= 4 and mean_sd_cv(sizes)[2] < C["uniform_cv"]:
                self.add("section.steps_uniform", "warn",
                         f"قدم‌ها تقریباً هم‌طول‌اند ({'، '.join(fa(x) for x in sizes)} کلمه). "
                         "قدم ساده یک خط، قدم حساس چند جمله.")
            if self.lang == "fa":
                # Persian is SOV: the imperative sits at the end of the clause ("... را باز کنید").
                for k, b in enumerate(ordered, 1):
                    first = self.sents[b.sent_ids[0]]
                    if not re.search(r"ید(?:ش|شان)?\b", first.norm):
                        self.add("section.steps_imperative", "info",
                                 f"جمله‌ی اول قدم {fa(k)} امری نیست؛ هر قدم یک کار مشخص با فعل امری است.", first)
        if t == "list" and len(items) >= 4:
            sizes = [b.words for b in items]
            if mean_sd_cv(sizes)[2] < C["uniform_cv"]:
                self.add("section.list_uniform", "warn",
                         f"موردهای فهرست تقریباً هم‌طول‌اند ({'، '.join(fa(x) for x in sizes)} کلمه). "
                         "هر مورد طول و شکل خودش را داشته باشد.")
            w, k = Counter(self.sents[b.sent_ids[0]].first for b in items if b.sent_ids).most_common(1)[0]
            if w and k / len(items) >= 0.6:
                self.add("section.list_same_start", "warn",
                         f"{fa(k)} مورد از {fa(len(items))} مورد فهرست با «{w}» شروع شده‌اند.")
        if t == "definition":
            first = next((s for s in self.sents if s.kind == "para"), None)
            if first and first.words > 35:
                self.add("section.definition_long", "warn",
                         f"جمله‌ی اول تعریف {fa(first.words)} کلمه است؛ تعریف را در یک جمله‌ی ساده و کوتاه‌تر بگو.",
                         first)

    def _check_faq(self, bids):
        lo, hi = CONFIG["faq_answer"]
        pairs, cur = [], None
        for i in bids:
            b = self.blocks[i]
            if b.kind in ("heading", "boldline") and b.level != 2 and re.search(r"[؟?]\s*$", b.clean):
                cur = [b, []]
                pairs.append(cur)
            elif b.kind == "heading":
                cur = None
            elif cur is not None and b.kind in ("para", "item"):
                cur[1].extend(self.sents[j] for j in b.sent_ids)
        for q, ans in pairs:
            if not ans:
                continue
            w = sum(s.words for s in ans)
            qtext = display(q.clean, 60)
            if not lo <= w <= hi:
                self.add("section.faq_length", "warn",
                         f"جواب «{qtext}» {fa(w)} کلمه است؛ هدف ۴۰ تا ۹۰.", ans[0])
            qt = {t for t in normalize(q.clean).lower().split(" ") if len(t) > 2}
            at = set(ans[0].norm.lower().split(" "))
            if len(qt) >= 3 and len(qt & at) / len(qt) >= 0.7:
                self.add("section.faq_echo", "warn",
                         f"جمله‌ی اول جواب «{qtext}» سؤال را تکرار می‌کند. مستقیم جواب بده.", ans[0])

    # previous section ------------------------------------------------------
    def check_previous(self):
        if not self.previous:
            return
        prev = Linter(self.previous, self.lang, Lexicon(Path("/nonexistent")))
        a = next((s for s in prev.sents if s.kind == "para"), None)
        b = next((s for s in self.sents if s.kind == "para"), None)
        if not a or not b:
            return
        if a.first and a.first == b.first:
            self.add("prev.same_opening", "warn",
                     f"این بخش هم مثل بخش قبلی با «{b.first}» شروع شده. شروع را عوض کن.", b)
        q = re.compile(r"[؟?][\"»”)]*$")
        if q.search(a.text) and q.search(b.text):
            self.add("prev.same_opening", "warn",
                     "این بخش هم مثل بخش قبلی با سؤال شروع شده. با جواب، عدد یا مثال شروع کن.", b)

    # specificity (heuristic, info only) --------------------------------------
    def check_specificity(self):
        for b in self.blocks:
            if b.kind != "para" or len(b.sent_ids) < 2:
                continue
            t = b.clean
            specific = bool(RX_DIGIT.search(t) or "§" in t or "«" in t or '"' in t or "“" in t
                            or RX_NUMBER_WORDS[self.lang].search(normalize(t)))
            if not specific and self.lang == "fa":
                specific = bool(RX_LATIN.search(t))
            if not specific and self.lang == "en":
                for s in (self.sents[i] for i in b.sent_ids):
                    if any(w[:1].isupper() and w != "I" for w in s.text.split()[1:]):
                        specific = True
                        break
            if not specific:
                self.add("specific.generic_para", "info",
                         "این پاراگراف هیچ جزء مشخصی (عدد، نام، اصطلاح در گیومه، کد) ندارد. اگر جزء واقعی "
                         "داری اضافه کن؛ وگرنه [نیاز به داده: …] بگذار. چیزی نساز.",
                         self.sents[b.sent_ids[0]])


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def render_report(res: dict, min_sev: str, max_issues: int) -> str:
    st, c = res["stats"], res["counts"]
    pct = lambda x: fa(round(x * 100))  # noqa: E731
    lines = [
        f"گزارش بازبینی سبک | زبان: {res['lang']} | نوع بخش: {res['type']}",
        "آمار: " + "، ".join([
            f"{fa(st['words'])} کلمه",
            f"{fa(st['sentences'])} جمله‌ی نثر",
            f"میانگین طول جمله {fa(st['mean'])}",
            f"ضریب تغییرات {fa(st['cv'])}",
            f"جمله‌ی کوتاه {pct(st['short_share'])}٪",
            f"جمله‌ی بلند {pct(st['long_share'])}٪",
            f"{fa(st['paragraphs'])} پاراگراف",
            f"نثر {pct(st['prose_ratio'])}٪",
        ]),
        f"نتیجه: {fa(c['error'])} خطا، {fa(c['warn'])} هشدار، {fa(c['info'])} نکته",
        "",
    ]
    shown = [i for i in res["issues"] if SEV_RANK[i["severity"]] <= SEV_RANK[min_sev]]
    if not shown:
        lines.append("در این سطح مشکلی پیدا نشد.")
    for n, i in enumerate(shown[:max_issues], 1):
        head = f"{fa(n)}. [{SEV_FA[i['severity']]}] "
        if i["match"]:
            head += f"«{i['match']}»: "
        lines.append(head + i["message"])
        if i["where"]:
            lines.append(f"   جا: {i['where']} ← «{i['excerpt']}»")
    if len(shown) > max_issues:
        lines.append(f"… و {fa(len(shown) - max_issues)} مورد دیگر")
    return "\n".join(lines)


def render_stats(name: str, res: dict) -> str:
    st = res["stats"]
    rows = [f"== {name} | زبان: {res['lang']}",
            f"کلمه: {st['words']} | جمله‌ی نثر: {st['sentences']} | میانگین: {st['mean']} | "
            f"انحراف معیار: {st['sd']} | ضریب تغییرات: {st['cv']} | B_n: {st['burstiness']} | "
            f"کوتاه: {st['short_share']} | "
            f"بلند: {st['long_share']} | کمینه/بیشینه: {st['min']}/{st['max']}",
            f"پاراگراف: {st['paragraphs']} | ضریب تغییرات طول پاراگراف: {st['para_cv']} | "
            f"نثر: {st['prose_ratio']} | نیمه‌ی اول/دوم: {st['cv_first_half']}/{st['cv_second_half']} | "
            f"مورد فهرست: {st['list_items']} | جای خالی: {st['placeholders']}",
            "پاراگراف‌ها (جمله/کلمه): " + " ".join(
                f"{n}/{w}" for n, w in zip(st["para_sents"], st["para_words"]))]
    return "\n".join(rows)


def percentiles(values, ps=(10, 50, 90)):
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return {}
    out = {}
    for p in ps:
        k = (len(xs) - 1) * p / 100
        lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
        out[f"p{p}"] = round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 2)
    return out


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(
        description="بازبین سبک برای خروجی ایجنت نویسنده (فارسی و انگلیسی). آشکارساز هوش مصنوعی نیست.")
    ap.add_argument("files", nargs="*", help="فایل Markdown؛ خالی یا - یعنی ورودی استاندارد")
    ap.add_argument("--lang", choices=["fa", "en", "auto"], default="auto")
    ap.add_argument("--type", dest="stype", choices=SECTION_TYPES, default="body",
                    help="نوع بخش، مطابق بخش ۸ مستر پرامپت (پیش‌فرض body)")
    ap.add_argument("--keyword", default="", help="کلمه کلیدی اصلی")
    ap.add_argument("--budget", type=int, default=0, help="بودجه‌ی کلمه‌ی بخش")
    ap.add_argument("--previous", default="", help="فایل بخش قبلی، برای مقایسه‌ی شروع‌ها")
    ap.add_argument("--no-author-notes", action="store_true",
                    help="یادداشت نویسنده خالی است؛ ادعای تجربه‌ی اول‌شخص خطا حساب می‌شود")
    ap.add_argument("--lexicon-dir", default=str(Path(__file__).resolve().parent / "lexicons"))
    ap.add_argument("--json", action="store_true", help="خروجی JSON")
    ap.add_argument("--stats", action="store_true", help="فقط آمار؛ با چند فایل، صدک‌ها هم")
    ap.add_argument("--min-severity", choices=SEVERITIES, default="warn",
                    help="پایین‌ترین شدتی که در گزارش متنی نشان داده می‌شود")
    ap.add_argument("--max-issues", type=int, default=CONFIG["max_report_issues"])
    ap.add_argument("--fail-on", choices=["error", "warn", "never"], default="error")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    sources = []
    if not args.files or args.files == ["-"]:
        sources.append(("stdin", sys.stdin.read()))
    else:
        for f in args.files:
            p = Path(f)
            if not p.is_file():
                print(f"فایل پیدا نشد: {f}", file=sys.stderr)
                return 2
            sources.append((f, p.read_text(encoding="utf-8")))
    previous = ""
    if args.previous:
        pp = Path(args.previous)
        if not pp.is_file():
            print(f"فایل پیدا نشد: {args.previous}", file=sys.stderr)
            return 2
        previous = pp.read_text(encoding="utf-8")

    lexicons, results = {}, []
    for name, text in sources:
        lang = detect_lang(text) if args.lang == "auto" else args.lang
        if lang not in lexicons:
            try:
                lexicons[lang] = Lexicon(Path(args.lexicon_dir) / f"{lang}.txt")
            except ValueError as e:
                print(str(e), file=sys.stderr)
                return 2
        linter = Linter(text, lang, lexicons[lang], stype=args.stype, keyword=args.keyword,
                        budget=args.budget, previous=previous, no_author_notes=args.no_author_notes)
        results.append((name, linter.run()))

    if args.stats:
        if args.json:
            payload = {name: res["stats"] for name, res in results}
            if len(results) > 1:
                keys = ("words", "sentences", "mean", "cv", "burstiness", "short_share", "long_share",
                        "para_cv", "prose_ratio", "cv_first_half", "cv_second_half")
                payload["_percentiles"] = {k: percentiles(r["stats"][k] for _, r in results) for k in keys}
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for name, res in results:
                print(render_stats(name, res))
            if len(results) > 1:
                print("\n== صدک‌ها (p10 / p50 / p90)")
                for k in ("mean", "cv", "burstiness", "short_share", "long_share", "para_cv", "prose_ratio"):
                    pc = percentiles(r["stats"][k] for _, r in results)
                    print(f"{k}: {pc.get('p10')} / {pc.get('p50')} / {pc.get('p90')}")
        return 0

    if args.json:
        out = results[0][1] if len(results) == 1 else {name: res for name, res in results}
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for k, (name, res) in enumerate(results):
            if len(results) > 1:
                print(("\n" if k else "") + f"### {name}")
            print(render_report(res, args.min_severity, args.max_issues))

    if args.fail_on == "never":
        return 0
    limit = SEV_RANK[args.fail_on]
    failed = any(SEV_RANK[i["severity"]] <= limit for _, res in results for i in res["issues"])
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
