#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
نویسنده‌ی سامین: برنامه‌ی محلی برای نوشتن مقاله‌ی سئو، بخش‌به‌بخش.

اجرا:
    python3 samin_writer.py          (ویندوز: py samin_writer.py)

برنامه یک سرور کوچک روی خود کامپیوتر (127.0.0.1) بالا می‌آورد و صفحه‌اش را
در یک پنجره‌ی مرورگر باز می‌کند. برای نوشتن از یکی از این سه راه استفاده می‌کند:
  ۱. Claude Code نصب‌شده روی همین کامپیوتر، با اشتراک Claude خودت (بدون هزینه‌ی اضافه)
  ۲. کلید API از Claude Console (پولی، اختیاری)
  ۳. دستی: پرامپت را کپی می‌کنی و جواب را می‌چسبانی

فرمان‌های دیگر:
    python3 samin_writer.py lint draft.md --type intro     بازبین سبک در خط فرمان
    python3 samin_writer.py --port 8800 --no-browser
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

APP_NAME = "samin_writer"
APP_VERSION = "1.0.0"

# The bundler (tools/build_app.py) replaces the block between the two markers
# with a dict of every resource, so the generated file runs on its own.
EMBEDDED = None
# ==EMBEDDED-START==
# ==EMBEDDED-END==

RES_PATHS = {
    "style_lint.py": "tools/style_lint.py",
    "lexicons/fa.txt": "tools/lexicons/fa.txt",
    "lexicons/en.txt": "tools/lexicons/en.txt",
    "master-prompt.fa.md": "prompts/writer/master-prompt.fa.md",
    "section-request.fa.md": "prompts/writer/section-request.fa.md",
    "ui.html": "app/ui.html",
}

HERE = Path(__file__).resolve().parent
HOME_DIR = Path(os.environ.get("SAMIN_WRITER_HOME") or (Path.home() / ".samin_writer"))
DEFAULT_PORT = 8765
PORT_RANGE = range(DEFAULT_PORT, DEFAULT_PORT + 11)
MAX_BODY = 20 * 1024 * 1024
CC_TIMEOUT = 20 * 60          # seconds a single Claude Code run may take
HEARTBEAT_TIMEOUT = 10 * 60   # quit when the window has been gone this long

FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
TO_ASCII = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def fa_num(x) -> str:
    return str(x).translate(FA_DIGITS)


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------
def _repo_root():
    for base in (HERE.parent, HERE, Path.cwd()):
        if all((base / p).is_file() for p in RES_PATHS.values()):
            return base
    return None


def resource(name: str) -> str:
    if EMBEDDED:
        return EMBEDDED[name]
    root = _repo_root()
    if root is None:
        raise SystemExit(
            "Resource files not found. Run the single-file build (dist/samin_writer.py) "
            "or run this script from inside the repository.")
    return (root / RES_PATHS[name]).read_text(encoding="utf-8")


class _TextPath:
    """Just enough of pathlib.Path for style_lint.Lexicon to read text from memory."""

    def __init__(self, name: str, text: str):
        self.name, self._text = name, text

    def exists(self):
        return True

    def read_text(self, encoding="utf-8"):
        return self._text

    def __str__(self):
        return self.name

    def __truediv__(self, other):
        return Path(self.name) / other


def load_style_lint():
    mod = types.ModuleType("style_lint")
    mod.__file__ = str(HERE / "style_lint.py")
    sys.modules["style_lint"] = mod
    exec(compile(resource("style_lint.py"), "style_lint.py", "exec"), mod.__dict__)
    return mod


class Lint:
    def __init__(self):
        self.mod = load_style_lint()
        self.lex = {lang: self.mod.Lexicon(_TextPath(f"{lang}.txt", resource(f"lexicons/{lang}.txt")))
                    for lang in ("fa", "en")}

    def run(self, text, lang="fa", stype="body", keyword="", budget=0, previous="",
            no_author_notes=False, max_issues=None) -> dict:
        if lang not in self.lex:
            lang = self.mod.detect_lang(text)
        if stype not in self.mod.SECTION_TYPES:
            stype = "body"
        res = self.mod.Linter(text, lang, self.lex[lang], stype=stype, keyword=keyword or "",
                              budget=int(budget or 0), previous=previous or "",
                              no_author_notes=bool(no_author_notes)).run()
        res["report"] = self.mod.render_report(
            res, "warn", max_issues or self.mod.CONFIG["max_report_issues"])
        return res

    def paragraphs(self, md: str) -> list:
        out = []
        for b in self.mod.parse_blocks(md or ""):
            if b.kind in ("para", "item", "quote", "boldline"):
                t = self.mod.clean_inline(b.raw).strip()
                if t:
                    out.append(t)
        return out

    def sentences(self, text: str, lang: str) -> list:
        return self.mod.split_sentences(text, lang)


def parse_templates(md: str) -> dict:
    sections, cur, buf, in_block = {}, None, [], False
    for line in md.splitlines():
        if not in_block and line.startswith("## "):
            m = re.match(r"##\s+([0-9۰-۹]+)", line)
            cur = m.group(1).translate(TO_ASCII) if m else None
            continue
        if not in_block and line.strip() == "```text":
            in_block, buf = True, []
            continue
        if in_block and line.strip() == "```":
            in_block = False
            sections.setdefault(cur, []).append("\n".join(buf))
            continue
        if in_block:
            buf.append(line)
    try:
        return {
            "section": sections["1"][0],
            "revision": sections["2"][0],
            "draft": sections["2"][1],
            "review": sections["3"][0],
            "meta": sections["4"][0],
        }
    except (KeyError, IndexError):
        raise SystemExit("section-request.fa.md does not have the expected four templates.")


def fill(template: str, values: dict) -> str:
    def rep(m):
        v = values.get(m.group(1), "")
        v = "" if v is None else str(v).strip()
        return v if v else "ندارد"
    return re.sub(r"\{\{(\w+)\}\}", rep, template)


# ---------------------------------------------------------------------------
# Prompts that live in the app (the writing prompts come from the repo files)
# ---------------------------------------------------------------------------
OUTLINE_SYSTEM = (
    "تو استراتژیست محتوای سئو هستی و برای سایت‌های فارسی و انگلیسی ساختار مقاله طراحی می‌کنی. "
    "ساختاری می‌سازی که به سؤال واقعی جست‌وجوگر جواب بدهد، تکرار نداشته باشد و ترتیبش منطقی باشد. "
    "فقط ساختار را تحویل می‌دهی، بدون پیش‌درآمد و بدون توضیح پایانی."
)

OUTLINE_USER = """برای مقاله‌ی زیر یک ساختار پیشنهادی بساز.

<article>
موضوع و H1: {{topic}}
زبان: {{language}}
کلمه کلیدی اصلی: {{primary_keyword}}
کلمات مرتبط: {{secondary_keywords}}
نیت جست‌وجو: {{search_intent}}
مخاطب: {{audience}}
یادداشت نویسنده: {{author_notes}}
</article>

قواعد:
- تیترها به زبان مقاله باشند.
- هر H2 در یک خط جدا با «## » و هر H3 با «### » شروع شود. مقدمه تیتر ندارد؛ آن را ننویس.
- بین ۴ تا ۸ H2. فقط جایی H3 بگذار که آن H2 واقعاً چند زیرموضوع جدا دارد.
- اگر موضوع یک سؤال است، اولین H2 جواب مستقیم همان سؤال باشد.
- تیترها مشخص باشند، نه کلی («۵ نشانه‌ی خرابی باتری» به‌جای «نکات مهم»). تیتر شعاری و «هر آنچه باید بدانید» ممنوع.
- کلمه کلیدی را در یکی دو H2 بیاور، نه در همه.
- «سؤالات متداول» را فقط وقتی بگذار که سؤال‌های واقعی و جدا از بدنه وجود دارد. بخش آخر جمع‌بندی یا قدم بعدی باشد.
- زیر هر تیتر، در خط بعد، با «> » در یک جمله بنویس این بخش چه چیزی را پوشش می‌دهد.
- خروجی فقط همین فهرست است."""

CHAT_ADDENDUM = """

---

## حالت گفت‌وگو (این بخش بر بخش ۱۴ مقدم است)

الان در حالت گفت‌وگو با نویسنده‌ی همین مقاله هستی، نه در حالت نوشتن یک بخش.
- کاربر درباره‌ی مقاله سؤال می‌کند یا چیزی می‌خواهد. به زبان کاربر، کوتاه و مشخص جواب بده؛ بدون تعارف و بدون جمله‌های چت‌بات.
- اگر متن تازه‌ای خواست (پاراگراف، تیتر، بخش)، همان متن را با Markdown بده و همه‌ی قواعد نگارشی بالا را رعایت کن.
- چیزی را که در author_notes یا sources نیست، به‌عنوان واقعیت نساز؛ جایش [نیاز به داده: …] بگذار.
"""

INSTRUCT_BLOCK = """

---

پیش‌نویس فعلی همین بخش:
<draft>
{draft}
</draft>

نویسنده این تغییر را خواسته:
<request>
{instruction}
</request>

بخش را طبق همین خواسته اصلاح کن و هر چیزی را که به خواسته ربط ندارد، دست نزن. واقعیت‌ها، عددها، لینک‌ها و جاهای خالی [نیاز به داده: …] را نگه دار، مگر اینکه خواسته صریحاً عوضشان کند. چیزی نساز. خروجی: فقط متن کامل بخش، با همان تیتر."""

TYPE_LABELS = {
    "intro": "مقدمه", "body": "بدنه", "h3": "زیربخش", "definition": "تعریف", "steps": "مراحل",
    "list": "فهرست", "comparison": "مقایسه", "pros_cons": "مزایا و معایب",
    "mistakes": "اشتباهات رایج", "faq": "سؤالات متداول", "conclusion": "جمع‌بندی",
}
BUDGETS = {
    "intro": 110, "body": 250, "h3": 150, "definition": 120, "steps": 220, "list": 200,
    "comparison": 250, "pros_cons": 220, "mistakes": 220, "faq": 280, "conclusion": 100,
}
PARENT_BUDGET = 90
PARENT_NOTE = ("این H2 زیرتیتر H3 دارد. فقط یک پیش‌درآمد کوتاه بنویس که بگوید زیربخش‌ها چه چیزی را "
               "پوشش می‌دهند و چرا به این ترتیب آمده‌اند؛ جزئیات را به H3ها بسپار.")

_TYPE_RULES = [
    ("intro", r"^(مقدمه|پیش ?گفتار|introduction|intro)$"),
    ("conclusion", r"^(جمع ?بندی|نتیجه ?گیری|سخن پایانی|حرف آخر|خلاصه)|\b(conclusion|final thoughts|"
                   r"wrapping up|summary|bottom line|the verdict)\b"),
    ("faq", r"سؤالات متداول|سوالات متداول|سؤال های متداول|سوال های متداول|پرسش ?های (متداول|رایج)|"
            r"پرسش و پاسخ|سؤالات رایج|سوالات رایج|\bfaqs?\b|frequently asked|common questions"),
    ("pros_cons", r"مزایا و معایب|معایب و مزایا|نقاط قوت و ضعف|pros and cons|advantages and disadvantages|"
                  r"benefits and drawbacks"),
    ("mistakes", r"اشتباه|خطاهای رایج|هشدار|\bmistakes?\b|pitfalls|errors to avoid|what not to"),
    ("comparison", r"\bvs\.?(\s|$)|\bversus\b|مقایسه|تفاوت|فرق|کدام بهتر|کدام یک|بهتر است یا| یا .+[؟?]\s*$|"
                   r"difference between|compared|comparison|which is better"),
    ("definition", r"چیست|چیه|یعنی چه|به چه معناست|^تعریف|^what (is|are)\b|meaning of|\bdefinition\b"),
    ("list", r"^[0-9۰-۹]+\s+\S+|^(بهترین|مزایای|فواید)\b|^روش ?(های|ها)\b|^راه ?(های|ها)\b|"
             r"^(best|top)\b|^(ways|tips|methods|benefits of)\b|^\d+\s+(ways|tips|tools|reasons|signs|best)\b"),
    ("steps", r"^(چطور|چگونه)|مراحل|گام به گام|قدم به قدم|آموزش|^how to\b|\bsteps\b|step[- ]by[- ]step|\bguide\b"),
]


def _norm_heading(h: str) -> str:
    h = h.replace("ي", "ی").replace("ك", "ک").replace("‌", " ")
    h = re.sub(r"[*_`]+", "", h)
    return re.sub(r"\s+", " ", h).strip().lower()


def detect_type(heading: str, level: int) -> str:
    h = _norm_heading(heading)
    for t, rx in _TYPE_RULES:
        if re.search(rx, h):
            return t
    return "h3" if level == 3 else "body"


def parse_outline(text: str) -> list:
    secs = []
    for raw in (text or "").replace("\r", "").split("\n"):
        if not raw.strip():
            continue
        s = raw.strip()
        if s.startswith(">"):
            if secs:
                note = s.lstrip(">").strip()
                secs[-1]["brief"] = (secs[-1]["brief"] + "\n" + note).strip()
            continue
        level, heading = None, None
        m = re.match(r"^(#{1,6})\s*(.*)$", s)
        if m:
            n = len(m.group(1))
            if n == 1:
                continue
            level, heading = (2 if n == 2 else 3), m.group(2)
        else:
            m = re.match(r"^(?:[-*•+]\s*)?[hH]\s*([1-6])\s*[:：\-–—).]\s*(.*)$", s)
            if m:
                n = int(m.group(1))
                if n == 1:
                    continue
                level, heading = (2 if n == 2 else 3), m.group(2)
            else:
                expanded = raw.replace("\t", "    ")
                indent = len(expanded) - len(expanded.lstrip(" "))
                m2 = re.match(r"^([0-9۰-۹]+(?:[.\-][0-9۰-۹]+)+)[.)]?\s+(.*)$", s)
                if m2:
                    level, heading = 3, m2.group(2)
                else:
                    m3 = re.match(r"^(?:[-*•+]|[0-9۰-۹]+[.)\-])\s+(.*)$", s)
                    heading = m3.group(1) if m3 else s
                    level = 3 if indent >= 2 else 2
        heading = re.sub(r"^\*\*(.*)\*\*$", r"\1", (heading or "").strip()).strip().rstrip(":：").strip()
        if not heading:
            continue
        t = detect_type(heading, level)
        if t == "intro":
            secs.append({"heading": "", "level": 0, "type": "intro", "brief": "", "budget": 0})
            continue
        if t == "h3" and level == 2:
            t = "body"
        secs.append({"heading": heading, "level": level, "type": t, "brief": "", "budget": 0})

    intros = [s for s in secs if s["type"] == "intro"]
    secs = [s for s in secs if s["type"] != "intro"]
    intro = {"heading": "", "level": 0, "type": "intro", "brief": "", "budget": 0}
    if intros:
        intro["brief"] = "\n".join(x["brief"] for x in intros if x["brief"])
    secs.insert(0, intro)
    seen_h2 = False
    for s in secs:
        if s["level"] == 2:
            seen_h2 = True
        elif s["level"] == 3 and not seen_h2:
            s["level"] = 2
            if s["type"] == "h3":
                s["type"] = "body"
    for i, s in enumerate(secs):
        s["budget"] = PARENT_BUDGET if has_children(secs, i) else BUDGETS.get(s["type"], 200)
        s["id"] = "s" + secrets.token_hex(4)
    return secs


def has_children(secs, i) -> bool:
    return secs[i].get("level") == 2 and i + 1 < len(secs) and secs[i + 1].get("level") == 3


# ---------------------------------------------------------------------------
# Building the messages
# ---------------------------------------------------------------------------
def outline_str(secs) -> str:
    lines = []
    for s in secs:
        lvl = int(s.get("level") or 0)
        lines.append("[مقدمه، بدون تیتر]" if lvl == 0 else "#" * lvl + " " + (s.get("heading") or ""))
    return "\n".join(lines)


def _clip(t: str, n: int) -> str:
    t = re.sub(r"\s+", " ", t or "").strip()
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def article_values(A: dict) -> dict:
    lang = A.get("language") or "fa"
    return {
        "topic": A.get("topic"), "language": lang,
        "locale": (A.get("locale") or "en-GB") if lang == "en" else "",
        "primary_keyword": A.get("primary_keyword"), "secondary_keywords": A.get("secondary_keywords"),
        "search_intent": A.get("search_intent"), "audience": A.get("audience"),
        "tone": A.get("tone") or "رسمی-روان", "brand_voice": A.get("brand_voice"),
        "author_notes": A.get("author_notes"), "sources": A.get("sources"),
        "internal_links": A.get("internal_links"), "brand_cta": A.get("cta"),
    }


def section_values(app, P: dict, idx: int) -> dict:
    A, secs = P.get("article") or {}, P.get("sections") or []
    sec = secs[idx]
    lang = A.get("language") or "fa"
    v = article_values(A)
    written = [s for s in secs[:idx] if (s.get("text") or "").strip()]
    summary, examples = [], []
    for s in written:
        paras = app.lint.paragraphs(s["text"])
        first = app.lint.sentences(paras[0], lang)[0] if paras else ""
        summary.append(f"{s.get('heading') or 'مقدمه'}: {_clip(first, 160)}")
        for p in paras:
            for sent in app.lint.sentences(p, lang):
                if re.search(r"[0-9۰-۹٠-٩]", sent):
                    c = _clip(sent, 140)
                    if c not in examples:
                        examples.append(c)
    prev_first = prev_last = ""
    if written:
        paras = app.lint.paragraphs(written[-1]["text"])
        if paras:
            sents = app.lint.sentences(paras[0], lang)
            prev_first = _clip(sents[0] if sents else paras[0], 220)
            prev_last = _clip(paras[-1], 700)
    level = int(sec.get("level") or 0)
    brief = (sec.get("brief") or "").strip()
    if has_children(secs, idx):
        brief = (brief + "\n" + PARENT_NOTE).strip()
    v.update({
        "approved_outline": outline_str(secs),
        "previous_summary": ("\n" + "\n".join(summary)) if summary else "",
        "previous_first_sentence": prev_first,
        "previous_last_paragraph": prev_last,
        "used_examples": " | ".join(examples[-10:]),
        "section_heading": sec.get("heading") or "مقدمه",
        "section_level": {0: "مقدمه (بدون تیتر)", 2: "H2", 3: "H3"}.get(level, "H2"),
        "section_type": sec.get("type") or "body",
        "section_index": fa_num(idx + 1),
        "section_total": fa_num(len(secs)),
        "word_budget": fa_num(int(sec.get("budget") or BUDGETS.get(sec.get("type"), 200))),
        "section_brief": brief,
    })
    return v


def assemble(P: dict) -> str:
    A = P.get("article") or {}
    parts = []
    if (A.get("topic") or "").strip():
        parts.append("# " + A["topic"].strip())
    for s in P.get("sections") or []:
        if (s.get("text") or "").strip():
            parts.append(s["text"].strip())
    return "\n\n".join(parts) + "\n"


def normalize_output(text: str, sec: dict) -> str:
    t = (text or "").strip()
    m = re.match(r"^```(?:markdown|md|text)?[ \t]*\n(.*?)\n```$", t, re.S)
    if m:
        t = m.group(1).strip()
    lines = t.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    if lines and re.match(r"^\s*#{1,6}\s", lines[0]):
        lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    body = "\n".join(lines).strip()
    level = int(sec.get("level") or 0)
    if level in (2, 3) and (sec.get("heading") or "").strip():
        return "#" * level + " " + sec["heading"].strip() + "\n\n" + body
    return body


def needs_revision(res: dict, st: dict) -> bool:
    c = res.get("counts") or {}
    return c.get("error", 0) > 0 or c.get("warn", 0) > int(st.get("warn_threshold", 2))


def lint_payload(res: dict) -> dict:
    st = res.get("stats") or {}
    keep = ("words", "sentences", "mean", "cv", "burstiness", "short_share", "long_share",
            "paragraphs", "prose_ratio")
    return {
        "counts": res.get("counts"), "report": res.get("report"),
        "stats": {k: st.get(k) for k in keep},
        "issues": [{k: i.get(k) for k in ("severity", "message", "match", "excerpt", "where")}
                   for i in (res.get("issues") or [])[:40]],
    }


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------
class EngineError(Exception):
    pass


class Cancelled(Exception):
    pass


class Job:
    def __init__(self):
        self.cancelled = False
        self.proc = None

    def cancel(self):
        self.cancelled = True
        p = self.proc
        if p is not None:
            kill_tree(p)


def kill_tree(p):
    """Stop a child and everything it started (npm's claude.cmd and shell wrappers start children)."""
    if p.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True, timeout=15,
                           creationflags=0x08000000)
        else:
            os.killpg(p.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError, AttributeError):
        pass
    try:
        p.kill()
    except OSError:
        pass


MSG_NO_CC = ("Claude Code روی این کامپیوتر پیدا نشد. نصبش کن (راهنما: code.claude.com/docs)، یک بار در ترمینال "
             "دستور claude را اجرا کن و با حساب Claude خودت وارد شو. اگر نصب است ولی پیدا نمی‌شود، "
             "مسیرش را در تنظیمات بنویس.")
MSG_LOGIN = ("Claude Code وارد حساب نشده. یک بار در ترمینال دستور claude را اجرا کن و با /login وارد "
             "حساب Claude خودت شو، بعد دوباره امتحان کن.")
MSG_OVERAGE = ("سهمیه‌ی اشتراکت تمام شده و Claude Code داشت از اعتبار اضافه‌ی پولی استفاده می‌کرد؛ "
               "برنامه کار را متوقف کرد. تا تمدید سهمیه صبر کن، یا اگر عمداً می‌خواهی از اعتبار پولی "
               "استفاده کنی، این گزینه را در تنظیمات خاموش کن.")
MSG_NO_SDK = "برای حالت کلید API، بسته‌ی anthropic لازم است: pip install anthropic"


def find_claude(custom: str = "") -> str:
    cands = []
    if custom:
        cands.append(Path(custom).expanduser())
    w = shutil.which("claude")
    if w:
        cands.append(Path(w))
    home = Path.home()
    if os.name == "nt":
        appdata, local = os.environ.get("APPDATA", ""), os.environ.get("LOCALAPPDATA", "")
        cands += [home / ".local/bin/claude.exe"]
        if appdata:
            cands.append(Path(appdata) / "npm/claude.cmd")
        if local:
            cands.append(Path(local) / "Programs/claude/claude.exe")
    else:
        cands += [home / ".local/bin/claude", home / ".claude/local/claude",
                  Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude"),
                  home / ".npm-global/bin/claude", home / ".bun/bin/claude"]
        cands += sorted(home.glob(".nvm/versions/node/*/bin/claude"), reverse=True)
    for c in cands:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return ""


def cc_env(exe: str) -> dict:
    env = dict(os.environ)
    # In print mode Claude Code always prefers an API key from the environment;
    # drop it so the run uses the subscription the user signed in with.
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(k, None)
    env["PATH"] = str(Path(exe).parent) + os.pathsep + env.get("PATH", "")
    return env


def _popen_kwargs(cwd) -> dict:
    kw = {"cwd": str(cwd)}
    if os.name == "nt":
        kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True    # own process group, so kill_tree reaches its children
    return kw


def summarize_rate(info: dict) -> dict:
    out = {"status": info.get("status"), "overage": bool(info.get("isUsingOverage"))}
    wins = info.get("unifiedWindows") or {}
    for name in ("five_hour", "seven_day"):
        w = wins.get(name) or {}
        if w.get("utilization") is not None:
            out[name] = round(float(w["utilization"]) * 100)
            if w.get("resetsAt"):
                out[name + "_resets"] = _fmt_time(w["resetsAt"])
    if info.get("resetsAt"):
        out["resets"] = _fmt_time(info["resetsAt"])
    return out


def _fmt_time(ts) -> str:
    try:
        d = datetime.fromtimestamp(float(ts))
    except (TypeError, ValueError, OSError):
        return ""
    if d.date() == datetime.now().date():
        return fa_num(d.strftime("%H:%M"))
    return fa_num(d.strftime("%Y-%m-%d %H:%M"))


def friendly_cc_error(msg: str, rate: dict | None) -> str:
    low = (msg or "").lower()
    if any(k in low for k in ("not logged in", "please run /login", "/login", "authentication",
                              "invalid api key", "oauth token", "unauthorized")):
        return MSG_LOGIN
    if "credit balance" in low:
        return ("Claude Code با یک کلید API پولی کار می‌کند و اعتبار آن تمام شده. برای استفاده از اشتراک، "
                "در ترمینال claude را اجرا کن و با /login وارد حساب Claude خودت شو.")
    if (rate or {}).get("status") == "rejected" or re.search(r"(usage|session|weekly|rate) limit|hit your", low):
        when = ""
        if rate:
            r = summarize_rate(rate)
            when = r.get("resets") or r.get("five_hour_resets") or ""
        return "سهمیه‌ی اشتراک Claude فعلاً تمام شده." + (f" زمان تمدید: {when}." if when else "") + \
            " بعد از تمدید دوباره امتحان کن."
    return "Claude Code خطا داد: " + _clip(msg or "بدون پیام", 500)


def cc_generate(app, system: str, user: str, st: dict, job: Job, emit) -> dict:
    exe = find_claude(st.get("cc_path") or "")
    if not exe:
        raise EngineError(MSG_NO_CC)
    cache = HOME_DIR / "cache"
    work = HOME_DIR / "work"
    cache.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    sys_file = cache / ("system-" + hashlib.sha256(system.encode("utf-8")).hexdigest()[:16] + ".md")
    if not sys_file.exists():
        sys_file.write_text(system, encoding="utf-8")
    cmd = [exe, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
           "--system-prompt-file", str(sys_file), "--tools", "", "--disable-slash-commands",
           "--no-session-persistence", "--strict-mcp-config"]
    if st.get("cc_model"):
        cmd += ["--model", str(st["cc_model"])]
    if st.get("cc_effort"):
        cmd += ["--effort", str(st["cc_effort"])]
    err = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                env=cc_env(exe), **_popen_kwargs(work))
    except OSError as e:
        err.close()
        raise EngineError(MSG_NO_CC + f" ({e})")
    job.proc = proc
    timer = threading.Timer(CC_TIMEOUT, job.cancel)
    timer.daemon = True
    timer.start()
    parts, assistant_text, final, rate, stop = [], [], None, None, None
    try:
        try:
            proc.stdin.write(user.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        for raw in proc.stdout:
            if job.cancelled:
                break
            try:
                o = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            t = o.get("type")
            if t == "stream_event":
                ev = o.get("event") or {}
                d = ev.get("delta") or {}
                if ev.get("type") == "content_block_delta" and d.get("type") == "text_delta":
                    s = d.get("text") or ""
                    if s:
                        parts.append(s)
                        emit({"type": "text", "text": s})
                elif ev.get("type") == "message_delta":
                    stop = d.get("stop_reason") or stop
            elif t == "assistant":
                for b in (o.get("message") or {}).get("content") or []:
                    if b.get("type") == "text":
                        assistant_text.append(b.get("text") or "")
            elif t == "rate_limit_event":
                rate = o.get("rate_limit_info") or {}
                emit({"type": "rate", "info": summarize_rate(rate)})
                if rate.get("isUsingOverage") and st.get("block_overage", True):
                    job.cancel()
                    raise EngineError(MSG_OVERAGE)
            elif t == "system" and o.get("subtype") == "api_retry":
                emit({"type": "status", "message": f"تلاش دوباره ({fa_num(o.get('attempt', ''))})…"})
            elif t == "result":
                final = o
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
    finally:
        timer.cancel()
        kill_tree(proc)
        job.proc = None
    if job.cancelled:
        err.close()
        raise Cancelled()
    err.seek(0)
    err_text = err.read().decode("utf-8", "replace")[-2000:]
    err.close()
    if final is None:
        raise EngineError(friendly_cc_error(err_text.strip() or "Claude Code بدون جواب بسته شد.", rate))
    if final.get("is_error") or final.get("subtype") != "success":
        raise EngineError(friendly_cc_error(str(final.get("result") or final.get("subtype") or err_text), rate))
    text = final.get("result") if isinstance(final.get("result"), str) else ""
    if not text:
        text = "".join(parts) or "".join(assistant_text)
    if not parts and text:
        emit({"type": "text", "text": text})
    return {"text": text, "stop_reason": final.get("stop_reason") or stop,
            "cost": final.get("total_cost_usd"), "paid": False}


API_PRICES = {  # USD per million tokens: input, output, cache read, cache write (5 min)
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
    "claude-fable-5-2": (8.0, 40.0, 0.20, 10.0),
}


def api_client(app):
    try:
        import anthropic  # noqa: F401
    except ImportError:
        raise EngineError(MSG_NO_SDK)
    import anthropic
    key = app.api_key or None
    return anthropic, (anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic())


def api_error(anthropic, e) -> str:
    s = str(e)
    if isinstance(e, TypeError) and "authentication" in s.lower():
        return "کلید API تنظیم نشده. در تنظیمات کلید را وارد کن یا حالت Claude Code را انتخاب کن."
    if isinstance(e, anthropic.AuthenticationError):
        return "کلید API پذیرفته نشد. کلید را در platform.claude.com/settings/keys بررسی کن."
    if isinstance(e, anthropic.PermissionDeniedError):
        return "این کلید اجازه‌ی این کار را ندارد: " + _clip(s, 300)
    if isinstance(e, anthropic.NotFoundError):
        return "این مدل برای حسابت در دسترس نیست. مدل دیگری را در تنظیمات انتخاب کن."
    if isinstance(e, anthropic.RateLimitError):
        return "محدودیت سرعت API؛ چند ثانیه بعد دوباره امتحان کن."
    if isinstance(e, anthropic.BadRequestError) and "credit balance" in s.lower():
        return "اعتبار حساب Claude Console تمام شده. از Billing در Console اعتبار بخر، یا حالت Claude Code را انتخاب کن."
    if isinstance(e, (anthropic.APIConnectionError, anthropic.APITimeoutError)):
        return "اتصال به api.anthropic.com برقرار نشد. اینترنت یا فیلترشکن را بررسی کن."
    if isinstance(e, anthropic.APIStatusError):
        return f"خطای API ({getattr(e, 'status_code', '')}): " + _clip(s, 300)
    return "خطا: " + _clip(s, 300)


def api_generate(app, system: str, user: str, st: dict, job: Job, emit) -> dict:
    anthropic, client = api_client(app)
    model = st.get("api_model") or "claude-opus-5-5"
    kwargs = {
        "model": model, "max_tokens": 16000,
        "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": user}],
    }
    if st.get("api_effort"):
        kwargs["output_config"] = {"effort": st["api_effort"]}
    parts = []
    try:
        with client.messages.stream(**kwargs) as stream:
            for s in stream.text_stream:
                if job.cancelled:
                    raise Cancelled()
                parts.append(s)
                emit({"type": "text", "text": s})
            msg = stream.get_final_message()
    except Cancelled:
        raise
    except Exception as e:  # noqa: BLE001 - every SDK error becomes a readable message
        raise EngineError(api_error(anthropic, e))
    if msg.stop_reason == "refusal":
        raise EngineError("مدل از نوشتن این متن خودداری کرد. موضوع یا دستور را کمی روشن‌تر بنویس.")
    u = msg.usage
    p = API_PRICES.get(model)
    cost = None
    if p:
        cost = ((u.input_tokens or 0) * p[0] + (u.output_tokens or 0) * p[1]
                + (getattr(u, "cache_read_input_tokens", 0) or 0) * p[2]
                + (getattr(u, "cache_creation_input_tokens", 0) or 0) * p[3]) / 1e6
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text") or "".join(parts)
    return {"text": text, "stop_reason": msg.stop_reason, "cost": cost, "paid": True}


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------
class App:
    def __init__(self):
        self.token = secrets.token_urlsafe(24)
        self.lint = Lint()
        self.templates = parse_templates(resource("section-request.fa.md"))
        self.master = resource("master-prompt.fa.md")
        self.jobs: set = set()
        self.jobs_lock = threading.Lock()
        self.api_key = ""
        self.last_beat = time.monotonic()
        self.beats = 0
        self.port = 0
        self.server = None
        self._load_config()

    # --- config -----------------------------------------------------------
    def _config_path(self):
        return HOME_DIR / "config.json"

    def _load_config(self):
        try:
            cfg = json.loads(self._config_path().read_text(encoding="utf-8"))
            self.api_key = cfg.get("api_key", "") or ""
        except (OSError, ValueError):
            pass

    def _save_config(self, remember: bool):
        HOME_DIR.mkdir(parents=True, exist_ok=True)
        p = self._config_path()
        data = {"api_key": self.api_key} if remember and self.api_key else {}
        p.write_text(json.dumps(data), encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass

    def ui(self) -> str:
        return resource("ui.html").replace("__SAMIN_TOKEN__", self.token).replace("__APP_VERSION__", APP_VERSION)

    # --- generation -------------------------------------------------------
    def generate(self, system: str, user: str, st: dict, job: Job, emit) -> dict:
        engine = st.get("engine") or "claude_code"
        if engine == "api":
            return api_generate(self, system, user, st, job, emit)
        if engine == "claude_code":
            return cc_generate(self, system, user, st, job, emit)
        raise EngineError("در حالت دستی، برنامه خودش نمی‌نویسد. از دکمه‌ی «کپی پرامپت» استفاده کن.")

    def section_lint(self, P, idx, text):
        A, secs = P.get("article") or {}, P.get("sections") or []
        sec = secs[idx]
        prev = ""
        for s in reversed(secs[:idx]):
            if (s.get("text") or "").strip():
                prev = s["text"]
                break
        return self.lint.run(text, A.get("language") or "fa", sec.get("type") or "body",
                             A.get("primary_keyword") or "",
                             int(sec.get("budget") or 0), prev,
                             not (A.get("author_notes") or "").strip())

    def prompts_for(self, P, kind, idx=0, instruction="", message="", history=None, draft=None):
        """Return (system, user) for every kind of request."""
        A = P.get("article") or {}
        if kind == "outline":
            return OUTLINE_SYSTEM, fill(OUTLINE_USER, article_values(A))
        if kind == "review":
            v = article_values(A)
            v["full_article"] = assemble(P)
            return self.master, fill(self.templates["review"], v)
        if kind == "meta":
            return self.master, fill(self.templates["meta"], {"full_article": assemble(P)})
        if kind == "chat":
            return self.master + CHAT_ADDENDUM, self.chat_message(P, message, history or [], idx)
        sec = (P.get("sections") or [])[idx]
        request = fill(self.templates["section"], section_values(self, P, idx))
        if kind == "write":
            return self.master, request
        current = sec.get("text") if draft is None else draft
        if kind == "instruct":
            return self.master, request + INSTRUCT_BLOCK.format(draft=current or "", instruction=instruction)
        if kind == "revise":
            res = self.section_lint(P, idx, current or "")
            return self.master, (request + "\n\n---\n\n" + fill(self.templates["draft"], {"draft": current})
                                 + "\n\n" + fill(self.templates["revision"], {"lint_report": res["report"]}))
        raise ValueError(kind)

    def chat_message(self, P, message, history, idx):
        A = P.get("article") or {}
        v = article_values(A)
        head = (f"<article>\nموضوع و H1: {v['topic'] or 'ندارد'}\nزبان: {v['language']}\n"
                f"کلمه کلیدی اصلی: {v['primary_keyword'] or 'ندارد'}\nمخاطب: {v['audience'] or 'ندارد'}\n"
                f"لحن: {v['tone']}\n</article>\n\n<author_notes>\n{v['author_notes'] or 'ندارد'}\n</author_notes>\n\n"
                f"<sources>\n{v['sources'] or 'ندارد'}\n</sources>\n\n"
                f"<outline>\n{outline_str(P.get('sections') or [])}\n</outline>\n\n"
                f"<article_text>\n{assemble(P)}</article_text>\n")
        hist = []
        for m in (history or [])[-8:]:
            who = "نویسنده" if m.get("role") == "user" else "تو"
            hist.append(f"{who}: {_clip(m.get('text') or '', 1500)}")
        if hist:
            head += "\n<conversation>\n" + "\n\n".join(hist) + "\n</conversation>\n"
        return head + f"\nپیام تازه‌ی نویسنده:\n<message>\n{message}\n</message>"

    def run_section(self, P, idx, action, instruction, st, job, emit):
        secs = P.get("sections") or []
        if not (0 <= idx < len(secs)):
            raise EngineError("بخش پیدا نشد.")
        sec = secs[idx]
        versions = []
        max_rounds = max(0, min(3, int(st.get("revise_rounds", 2))))
        if action == "revise":
            current = sec.get("text") or ""
            if not current.strip():
                raise EngineError("این بخش هنوز متنی ندارد.")
            rounds_left = max(1, max_rounds)
            phase = None
        else:
            kind = "instruct" if action == "instruct" else "write"
            if kind == "instruct" and not (sec.get("text") or "").strip():
                kind = "write"
                instruction_note = (instruction or "").strip()
                if instruction_note:
                    sec = dict(sec)
                    sec["brief"] = ((sec.get("brief") or "") + "\nخواسته‌ی نویسنده: " + instruction_note).strip()
                    P = dict(P)
                    P["sections"] = secs[:idx] + [sec] + secs[idx + 1:]
            emit({"type": "phase", "phase": "writing" if kind == "write" else "instruct"})
            system, user = self.prompts_for(P, kind, idx, instruction=instruction)
            out = self.generate(system, user, st, job, emit)
            current = normalize_output(out["text"], sec)
            versions.append(current)
            self._emit_cost(out, emit)
            if out.get("stop_reason") == "max_tokens":
                emit({"type": "status", "message": "متن به سقف طول رسید و ممکن است ناقص باشد."})
            rounds_left = max_rounds if action == "write" else 0
            phase = "done"
        res = self.section_lint(P, idx, current)
        emit({"type": "lint", "lint": lint_payload(res)})
        rounds = 0
        while rounds_left > 0 and (action == "revise" and rounds == 0 or needs_revision(res, st)):
            if job.cancelled:
                raise Cancelled()
            rounds += 1
            rounds_left -= 1
            emit({"type": "phase", "phase": "revising", "round": rounds})
            system, user = self.prompts_for(P, "revise", idx, draft=current)
            out = self.generate(system, user, st, job, emit)
            current = normalize_output(out["text"], sec)
            versions.append(current)
            self._emit_cost(out, emit)
            res = self.section_lint(P, idx, current)
            emit({"type": "lint", "lint": lint_payload(res)})
        _ = phase
        return {"type": "done", "text": current, "lint": lint_payload(res), "rounds": rounds,
                "needs_review": (res.get("counts") or {}).get("error", 0) > 0}

    @staticmethod
    def _emit_cost(out, emit):
        if out.get("cost") is not None:
            emit({"type": "cost", "usd": out["cost"], "paid": bool(out.get("paid"))})

    def parse_edits(self, text, P):
        cand = None
        m = re.search(r"```(?:json)?\s*\n(.*?)\n```", text, re.S)
        if m:
            cand = m.group(1)
        else:
            m = re.search(r"\[\s*(\{|\])", text)
            if m:
                end = text.rfind("]")
                cand = text[m.start(): end + 1] if end > m.start() else None
        if cand is None:
            raise EngineError("خروجی بازبینی فهرست ویرایش نداشت.")
        try:
            data = json.loads(cand)
        except ValueError:
            raise EngineError("خروجی بازبینی JSON درستی نبود. یک بار دیگر امتحان کن.")
        edits = []
        secs = P.get("sections") or []
        for e in data if isinstance(data, list) else []:
            if not isinstance(e, dict) or not isinstance(e.get("find"), str):
                continue
            where = next((i for i, s in enumerate(secs) if e["find"] and e["find"] in (s.get("text") or "")), -1)
            edits.append({"find": e["find"], "replace": str(e.get("replace") or ""),
                          "reason": str(e.get("reason") or ""), "section": where})
        return edits

    @staticmethod
    def parse_meta(text):
        title = desc = ""
        for line in text.splitlines():
            s = line.strip().strip("*").strip()
            m = re.match(r"^(عنوان|title)\s*[:：]\s*(.+)$", s, re.I)
            if m and not title:
                title = m.group(2).strip().strip("«»\"")
            m = re.match(r"^(توضیحات(?: متا)?|meta description|description)\s*[:：]\s*(.+)$", s, re.I)
            if m and not desc:
                desc = m.group(2).strip().strip("«»\"")
        return title, desc

    # --- jobs ---------------------------------------------------------------
    def new_job(self) -> Job:
        j = Job()
        with self.jobs_lock:
            self.jobs.add(j)
        return j

    def end_job(self, j: Job):
        with self.jobs_lock:
            self.jobs.discard(j)

    def cancel_all(self):
        with self.jobs_lock:
            jobs = list(self.jobs)
        for j in jobs:
            j.cancel()
        return len(jobs)

    # --- engine checks -----------------------------------------------------
    def engine_status(self, st: dict) -> dict:
        out = {"claude_code": {"found": False}, "api": {}}
        exe = find_claude(st.get("cc_path") or "")
        if exe:
            info = {"found": True, "path": exe}
            try:
                r = subprocess.run([exe, "--version"], capture_output=True, timeout=30, env=cc_env(exe),
                                   **_popen_kwargs(Path.home()))
                info["version"] = r.stdout.decode("utf-8", "replace").strip()[:80]
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                r = subprocess.run([exe, "auth", "status", "--json"], capture_output=True, timeout=30,
                                   env=cc_env(exe), **_popen_kwargs(Path.home()))
                a = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
                info["logged_in"] = bool(a.get("loggedIn"))
                method = str(a.get("authMethod") or "")
                info["auth_method"] = method
                info["paid_auth"] = any(k in method.lower() for k in ("api_key", "apikey", "console"))
            except (OSError, ValueError, subprocess.SubprocessError):
                info["logged_in"] = None
            out["claude_code"] = info
        try:
            import anthropic
            out["api"] = {"sdk": True, "sdk_version": getattr(anthropic, "__version__", ""),
                          "key_set": bool(self.api_key or os.environ.get("ANTHROPIC_API_KEY"))}
        except ImportError:
            out["api"] = {"sdk": False, "key_set": bool(self.api_key)}
        return out


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
class Stream:
    def __init__(self, handler, job: Job):
        self.h, self.job, self.closed = handler, job, False
        self.lock = threading.Lock()

    def __call__(self, obj):
        if self.closed:
            return
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with self.lock:
            try:
                self.h.wfile.write(data)
                self.h.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.closed = True
                self.job.cancel()


class Handler(BaseHTTPRequestHandler):
    server_version = "SaminWriter/" + APP_VERSION
    protocol_version = "HTTP/1.0"
    app: App = None  # set in serve()

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    # --- helpers ------------------------------------------------------------
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        return host in (f"127.0.0.1:{self.app.port}", f"localhost:{self.app.port}")

    def _origin_ok(self) -> bool:
        o = (self.headers.get("Origin") or "").lower()
        return not o or o in (f"http://127.0.0.1:{self.app.port}", f"http://localhost:{self.app.port}")

    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    # --- GET ----------------------------------------------------------------
    def do_GET(self):
        if not self._host_ok():
            return self._send(403, b"forbidden", "text/plain")
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            csp = ("default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                   "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
            return self._send(200, self.app.ui().encode("utf-8"), "text/html; charset=utf-8",
                              {"Content-Security-Policy": csp, "X-Frame-Options": "DENY",
                               "Referrer-Policy": "no-referrer"})
        if path == "/api/ping":
            return self._json({"app": APP_NAME, "version": APP_VERSION})
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        return self._send(404, b"not found", "text/plain")

    # --- POST ---------------------------------------------------------------
    def do_POST(self):
        if not (self._host_ok() and self._origin_ok()):
            return self._send(403, b"forbidden", "text/plain")
        if not secrets.compare_digest(self.headers.get("X-Samin-Token") or "", self.app.token):
            return self._send(403, b"bad token", "text/plain")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n > MAX_BODY:
            return self._send(413, b"too large", "text/plain")
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
        except ValueError:
            return self._json({"error": "JSON نامعتبر"}, 400)
        path = urlsplit(self.path).path
        route = ROUTES.get(path)
        if route is None:
            return self._json({"error": "مسیر ناشناخته"}, 404)
        fn, streaming = route
        if not streaming:
            try:
                return self._json(fn(self.app, body))
            except EngineError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                return self._json({"error": f"خطای داخلی: {e}"}, 500)
        job = self.app.new_job()
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        emit = Stream(self, job)
        try:
            result = fn(self.app, body, job, emit)
            if result is not None:
                emit(result)
        except Cancelled:
            emit({"type": "cancelled"})
        except EngineError as e:
            emit({"type": "error", "message": str(e)})
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            emit({"type": "error", "message": f"خطای داخلی: {e}"})
        finally:
            self.app.end_job(job)


def _settings(body) -> dict:
    st = body.get("settings") or {}
    return st if isinstance(st, dict) else {}


def _project(body) -> dict:
    P = body.get("project") or {}
    if not isinstance(P, dict):
        raise EngineError("پروژه نامعتبر است.")
    P.setdefault("article", {})
    P.setdefault("sections", [])
    return P


def r_status(app, body):
    return {"version": APP_VERSION, "home": str(HOME_DIR), "embedded": bool(EMBEDDED),
            "engines": app.engine_status(_settings(body)), "types": TYPE_LABELS, "budgets": BUDGETS}


def r_engine_test(app, body):
    st = _settings(body)
    if (st.get("engine") or "claude_code") == "manual":
        return {"ok": True, "text": "حالت دستی به اتصال نیاز ندارد."}
    job = app.new_job()
    events = []
    try:
        out = app.generate("فقط با یک کلمه‌ی فارسی جواب بده.", "سلام", st, job, events.append)
    finally:
        app.end_job(job)
    rate = next((e["info"] for e in events if e.get("type") == "rate"), None)
    return {"ok": True, "text": out["text"].strip()[:200], "rate": rate}


def r_outline_parse(app, body):
    return {"sections": parse_outline(body.get("text") or "")}


def r_outline_propose(app, body, job, emit):
    P = _project(body)
    system, user = app.prompts_for(P, "outline")
    out = app.generate(system, user, _settings(body), job, emit)
    text = out["text"].strip()
    m = re.match(r"^```(?:markdown|md|text)?[ \t]*\n(.*?)\n```$", text, re.S)
    if m:
        text = m.group(1).strip()
    App._emit_cost(out, emit)
    return {"type": "done", "text": text, "sections": parse_outline(text)}


def r_section_run(app, body, job, emit):
    P = _project(body)
    return app.run_section(P, int(body.get("index", 0)), body.get("action") or "write",
                           body.get("instruction") or "", _settings(body), job, emit)


def r_section_accept(app, body):
    P = _project(body)
    idx = int(body.get("index", 0))
    sec = P["sections"][idx]
    text = normalize_output(body.get("text") or "", sec)
    res = app.section_lint(P, idx, text)
    return {"text": text, "lint": lint_payload(res), "needs_revision": needs_revision(res, _settings(body)),
            "needs_review": (res.get("counts") or {}).get("error", 0) > 0}


def r_chat(app, body, job, emit):
    P = _project(body)
    st = _settings(body)
    idx = body.get("index")
    message = (body.get("message") or "").strip()
    if not message:
        raise EngineError("پیام خالی است.")
    if isinstance(idx, int) and 0 <= idx < len(P["sections"]):
        result = app.run_section(P, idx, "instruct", message, st, job, emit)
        result["applied_to"] = idx
        return result
    system, user = app.prompts_for(P, "chat", message=message, history=body.get("history") or [])
    out = app.generate(system, user, st, job, emit)
    App._emit_cost(out, emit)
    return {"type": "done", "text": out["text"].strip()}


def r_review(app, body, job, emit):
    P = _project(body)
    if not assemble(P).strip("# \n"):
        raise EngineError("هنوز متنی برای بازبینی نیست.")
    system, user = app.prompts_for(P, "review")
    out = app.generate(system, user, _settings(body), job, emit)
    App._emit_cost(out, emit)
    return {"type": "done", "edits": app.parse_edits(out["text"], P), "raw": out["text"]}


def r_meta(app, body, job, emit):
    P = _project(body)
    system, user = app.prompts_for(P, "meta")
    out = app.generate(system, user, _settings(body), job, emit)
    App._emit_cost(out, emit)
    title, desc = app.parse_meta(out["text"])
    return {"type": "done", "title": title, "description": desc, "raw": out["text"]}


def r_lint(app, body):
    res = app.lint.run(body.get("text") or "", body.get("lang") or "auto", body.get("type") or "body",
                       body.get("keyword") or "", int(body.get("budget") or 0), body.get("previous") or "",
                       bool(body.get("no_author_notes")))
    return lint_payload(res)


def r_article_lint(app, body):
    P = _project(body)
    A = P["article"]
    res = app.lint.run(assemble(P), A.get("language") or "fa", "article", A.get("primary_keyword") or "",
                       0, "", not (A.get("author_notes") or "").strip())
    return lint_payload(res)


def r_prompt(app, body):
    P = _project(body)
    kind = body.get("kind") or "write"
    system, user = app.prompts_for(P, kind, int(body.get("index") or 0), instruction=body.get("instruction") or "",
                                   message=body.get("message") or "", history=body.get("history") or [])
    return {"system": system, "user": user}


def r_parse(app, body):
    P = _project(body)
    kind, text = body.get("kind"), body.get("text") or ""
    if kind == "review":
        return {"edits": app.parse_edits(text, P)}
    if kind == "meta":
        t, d = app.parse_meta(text)
        return {"title": t, "description": d}
    if kind == "outline":
        return {"sections": parse_outline(text)}
    raise EngineError("نوع ناشناخته")


def r_key(app, body):
    app.api_key = (body.get("key") or "").strip()
    app._save_config(bool(body.get("remember")))
    return {"key_set": bool(app.api_key)}


def _projects_dir() -> Path:
    d = HOME_DIR / "projects"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_atomic(p: Path, text: str):
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


def r_save(app, body):
    _write_atomic(_projects_dir() / "current.json", json.dumps(_project(body), ensure_ascii=False))
    return {"ok": True}


def r_load(app, body):
    p = _projects_dir() / "current.json"
    try:
        return {"project": json.loads(p.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return {"project": None}


def r_archive(app, body):
    P = _project(body)
    topic = re.sub(r"[^\w؀-ۿ]+", "-", (P["article"].get("topic") or "article"))[:40].strip("-")
    name = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + (topic or "article") + ".json"
    _write_atomic(_projects_dir() / name, json.dumps(P, ensure_ascii=False))
    return {"ok": True, "file": str(_projects_dir() / name)}


def r_cancel(app, body):
    return {"cancelled": app.cancel_all()}


def r_heartbeat(app, body):
    app.last_beat = time.monotonic()
    app.beats += 1
    return {"ok": True}


def r_shutdown(app, body):
    app.cancel_all()
    threading.Thread(target=app.server.shutdown, daemon=True).start()
    return {"ok": True}


ROUTES = {
    "/api/status": (r_status, False),
    "/api/engine/test": (r_engine_test, False),
    "/api/outline/parse": (r_outline_parse, False),
    "/api/outline/propose": (r_outline_propose, True),
    "/api/section/run": (r_section_run, True),
    "/api/section/accept": (r_section_accept, False),
    "/api/chat": (r_chat, True),
    "/api/review": (r_review, True),
    "/api/meta": (r_meta, True),
    "/api/lint": (r_lint, False),
    "/api/article/lint": (r_article_lint, False),
    "/api/prompt": (r_prompt, False),
    "/api/parse": (r_parse, False),
    "/api/key": (r_key, False),
    "/api/save": (r_save, False),
    "/api/load": (r_load, False),
    "/api/archive": (r_archive, False),
    "/api/cancel": (r_cancel, False),
    "/api/heartbeat": (r_heartbeat, False),
    "/api/shutdown": (r_shutdown, False),
}


# ---------------------------------------------------------------------------
# Window and startup
# ---------------------------------------------------------------------------
def _browser_candidates() -> list:
    c = []
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                     os.environ.get("LOCALAPPDATA")):
            if base:
                c += [Path(base) / "Microsoft/Edge/Application/msedge.exe",
                      Path(base) / "Google/Chrome/Application/chrome.exe",
                      Path(base) / "BraveSoftware/Brave-Browser/Application/brave.exe"]
    elif sys.platform == "darwin":
        for app_path in ("Google Chrome.app/Contents/MacOS/Google Chrome",
                         "Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                         "Brave Browser.app/Contents/MacOS/Brave Browser",
                         "Chromium.app/Contents/MacOS/Chromium"):
            c += [Path("/Applications") / app_path, Path.home() / "Applications" / app_path]
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                     "microsoft-edge", "brave-browser"):
            w = shutil.which(name)
            if w:
                c.append(Path(w))
    return [p for p in c if p.is_file()]


def open_window(app: App, url: str):
    """Open the page in an app-style window when a Chromium browser exists, else in the default browser."""
    for exe in _browser_candidates():
        try:
            profile = HOME_DIR / "window"
            profile.mkdir(parents=True, exist_ok=True)
            started = time.monotonic()
            proc = subprocess.Popen([str(exe), f"--app={url}", f"--user-data-dir={profile}",
                                     "--window-size=1360,880", "--no-first-run", "--no-default-browser-check"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            def watch():
                proc.wait()
                # A window that stayed open for a while and then closed means: quit the app.
                if time.monotonic() - started > 8 and not app.jobs:
                    print("Window closed. Shutting down.")
                    app.server.shutdown()
            threading.Thread(target=watch, daemon=True).start()
            return True
        except OSError:
            continue
    try:
        return webbrowser.open(url)
    except webbrowser.Error:
        return False


def heartbeat_watch(app: App):
    while True:
        time.sleep(30)
        if app.beats and not app.jobs and time.monotonic() - app.last_beat > HEARTBEAT_TIMEOUT:
            print("No window has been open for a while. Shutting down.")
            app.server.shutdown()
            return


def already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8")).get("app") == APP_NAME
    except Exception:  # noqa: BLE001
        return False


def lint_cli(argv) -> int:
    lint = Lint()
    if "--lexicon-dir" not in argv:
        d = HOME_DIR / "cache" / "lexicons"
        d.mkdir(parents=True, exist_ok=True)
        for lang in ("fa", "en"):
            (d / f"{lang}.txt").write_text(resource(f"lexicons/{lang}.txt"), encoding="utf-8")
        argv = list(argv) + ["--lexicon-dir", str(d)]
    return lint.mod.main(argv)


def serve(port: int | None, open_browser: bool) -> int:
    ports = [port] if port else list(PORT_RANGE)
    if not port and already_running(DEFAULT_PORT):
        url = f"http://127.0.0.1:{DEFAULT_PORT}/"
        print(f"Samin Writer is already running: {url}")
        if open_browser:
            webbrowser.open(url)
        return 0
    app = App()
    Handler.app = app
    server = None
    for p in ports:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            break
        except OSError:
            continue
    if server is None:
        print("No free port found between %d and %d." % (ports[0], ports[-1]))
        return 1
    server.daemon_threads = True
    app.server, app.port = server, server.server_address[1]
    url = f"http://127.0.0.1:{app.port}/"
    print("=" * 60)
    print(f" Samin Writer {APP_VERSION} is running at {url}")
    print(" Keep this window open while you work. Close it (or press Ctrl+C) to quit.")
    print(f" Your projects are saved in {HOME_DIR / 'projects'}")
    print("=" * 60)
    if open_browser:
        threading.Timer(0.4, open_window, args=(app, url)).start()
    threading.Thread(target=heartbeat_watch, args=(app,), daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        app.cancel_all()
        server.server_close()
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if argv and argv[0] == "lint":
        return lint_cli(argv[1:])
    ap = argparse.ArgumentParser(description="Samin Writer: a local app for writing SEO articles section by section.")
    ap.add_argument("--port", type=int, default=0, help="port to use (default: first free port from 8765)")
    ap.add_argument("--no-browser", action="store_true", help="do not open a window")
    ap.add_argument("--version", action="version", version=APP_VERSION)
    args = ap.parse_args(argv)
    return serve(args.port or None, not args.no_browser)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 - keep the console open so a double-click user can read the error
        traceback.print_exc()
        if os.name == "nt" and sys.stdin and sys.stdin.isatty():
            input("\nPress Enter to close...")
        sys.exit(1)
