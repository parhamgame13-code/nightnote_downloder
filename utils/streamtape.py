"""
دانلود از Streamtape (streamtape.com/.to/.net/.xyz، streamta.pe، strtape.*، strcloud.* و ...)

yt-dlp هیچ اکسترکتوری برای Streamtape نداره (درخواست‌هاش wontfix شدن)، برای همین
لینک‌های Streamtape قبلاً «Unsupported URL» می‌گرفتن. این ماژول خودش:

۱. صفحه‌ی /v/<id> رو با User-Agent مرورگر می‌گیره (لینک /e/<id> هم به /v/ تبدیل می‌شه)،
۲. خطوط جاوااسکریپتِ `document.getElementById('...').innerHTML = '//streamtape.com/get_video?...' + ('...').substring(n)...`
   رو پیدا می‌کنه و عبارت (رشته + substring/slice) رو تو پایتون evaluate می‌کنه
   (بدون اجرای JS واقعی)،
۳. چون بعضی از این خطوط فریب (decoy) هستن، فقط کاندیدایی رو قبول می‌کنه که
   پارامتر id ش دقیقاً همون id ویدیوعه،
۴. لینک https://streamtape.com/get_video?...&stream=1 برمی‌گردونه که با یه ریدایرکت
   به فایل mp4 روی tapecontent.net می‌رسه.

⚠️ توکن به IP گره خورده: گرفتن صفحه و دانلود باید روی همون ماشین و پشت‌سرهم انجام بشن
(worker هر بار درست قبل از دانلود دوباره resolve می‌کنه).

پیام‌های خطای فارسی (صفحه‌ی اصلی بدون /v/، ویدیوی حذف‌شده و ...) تو StreamtapeError.user_message هستن.
"""
from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs, urlparse

import httpx

from utils.url_safety import UnsafeUrlError, safe_request_hooks

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# دامنه‌های شناخته‌شده‌ی Streamtape و آینه‌هاش. عمداً گشاده: streamtape.<هرچی>،
# streamta.pe، strtape.*، strcloud.*، stape.fun، scloud.online، streamadblocker و ...
HOST_RE = re.compile(
    r"^(?:www\.)?(?:"
    r"streamtape(?:-?\w+)?\.[a-z.]+"       # streamtape.com/.to/.net/.xyz/.cc, streamtapeadblock.art, ...
    r"|streamta\.pe"
    r"|strtape(?:\w+)?\.[a-z.]+"           # strtape.cloud, strtapeadblocker.xyz, ...
    r"|strcloud\.[a-z.]+"
    r"|stape\.[a-z.]+"
    r"|scloud\.[a-z.]+"
    r"|shavetape\.[a-z.]+"
    r"|streamadblock(?:er|plus)?\.[a-z.]+"
    r"|tapeadsenjoyer\.[a-z.]+"
    r"|tapeblocker\.[a-z.]+"
    r"|adblockstreamtape\.[a-z.]+"
    r")$",
    re.IGNORECASE,
)
# الگوی جست‌وجو تو متن (برای link_detector)
URL_PATTERN = (
    r"(?:https?://)?(?:www\.)?(?:streamtape(?:-?\w+)?\.[a-z]{2,}|streamta\.pe|strtape\w*\.[a-z]{2,}"
    r"|strcloud\.[a-z]{2,}|stape\.fun|scloud\.online|shavetape\.[a-z]{2,}|streamadblock\w*\.[a-z]{2,}"
    r"|tapeadsenjoyer\.[a-z]{2,}|tapeblocker\.[a-z]{2,}|adblockstreamtape\.[a-z]{2,})(?:/|$)"
)

_PATH_ID_RE = re.compile(r"^/(?:v|e|embed)/([A-Za-z0-9]{6,})", re.IGNORECASE)

MSG_NO_ID = (
    "🔗 این لینکِ صفحه‌ی اصلی Streamtape‌ـه، نه یه ویدیو.\n"
    "لطفاً لینک کامل ویدیو رو بفرست؛ چیزی شبیه:\n"
    "https://streamtape.com/v/XXXXXXXX/..."
)
MSG_REMOVED = "❌ این ویدیو روی Streamtape حذف شده یا پیدا نشد (Video not found)."
MSG_PARSE = (
    "⚠️ نتونستم لینک دانلود رو از صفحه‌ی Streamtape دربیارم "
    "(احتمالاً ساختار سایت عوض شده یا IP سرور محدود شده). کمی بعد دوباره امتحان کن."
)
MSG_NETWORK = "🌐 اتصال به Streamtape برقرار نشد. کمی بعد دوباره امتحان کن."


class StreamtapeError(RuntimeError):
    """kind: no_id | removed | parse | network"""

    def __init__(self, kind: str, user_message: str, detail: str = ""):
        super().__init__(user_message + (f" [{detail}]" if detail else ""))
        self.kind = kind
        self.user_message = user_message


@dataclass
class StreamtapeVideo:
    video_id: str
    title: str
    download_url: str     # https://streamtape.com/get_video?...&stream=1 (ریدایرکت به mp4)
    page_url: str


def is_streamtape_url(url: str) -> bool:
    try:
        host = (urlparse(url if "://" in url else "https://" + url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return bool(HOST_RE.match(host))


def extract_video_id(url: str) -> Optional[str]:
    try:
        p = urlparse(url if "://" in url else "https://" + url)
    except ValueError:
        return None
    m = _PATH_ID_RE.match(p.path or "")
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# evaluator کوچیکِ عبارت‌های JS: رشته‌ها، +، پرانتز، .substring/.slice/.substr
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""\s*(?:
        (?P<str>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")
      | (?P<num>-?\d+)
      | (?P<method>\.\s*(?:substring|substr|slice|toString|trim)\b)
      | (?P<op>[+(),])
    )""",
    re.VERBOSE,
)


class _JSEvalError(ValueError):
    pass


def _tokenize(expr: str) -> list[tuple[str, str]]:
    pos, out = 0, []
    expr = expr.strip()
    while pos < len(expr):
        m = _TOKEN_RE.match(expr, pos)
        if not m or m.end() == pos:
            if expr[pos:].strip() == "":
                break
            raise _JSEvalError(f"unexpected token at {pos}: {expr[pos:pos + 20]!r}")
        kind = m.lastgroup
        val = m.group(kind)
        if kind == "method":
            val = val.lstrip(".").strip()
        out.append((kind, val))
        pos = m.end()
    return out


def _unquote(lit: str) -> str:
    body = lit[1:-1]
    return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), body)


def _js_substring(s: str, a: int, b: Optional[int]) -> str:
    n = len(s)
    a = min(max(a, 0), n)
    b = n if b is None else min(max(b, 0), n)
    if a > b:
        a, b = b, a
    return s[a:b]


def _js_slice(s: str, a: int, b: Optional[int]) -> str:
    return s[a:b] if b is not None else s[a:]


def _js_substr(s: str, a: int, length: Optional[int]) -> str:
    if a < 0:
        a = max(len(s) + a, 0)
    return s[a:] if length is None else s[a:a + max(length, 0)]


def eval_js_string_expr(expr: str) -> str:
    """یه عبارت JS که فقط از رشته‌ها، + و متدهای substring/slice/substr ساخته شده رو حساب می‌کنه."""
    toks = _tokenize(expr)
    i = 0

    def peek():
        return toks[i] if i < len(toks) else (None, None)

    def take(kind=None, val=None):
        nonlocal i
        t = peek()
        if t[0] is None or (kind and t[0] != kind) or (val is not None and t[1] != val):
            raise _JSEvalError(f"expected {kind or ''}{val or ''}, got {t}")
        i += 1
        return t

    def number() -> int:
        sign = 1
        k, v = peek()
        if k == "op" and v == "+":
            take()
        return sign * int(take("num")[1])

    def primary():
        k, v = peek()
        if k == "str":
            take()
            val: object = _unquote(v)
        elif k == "num":
            take()
            val = v
        elif k == "op" and v == "(":
            take()
            val = additive()
            take("op", ")")
        else:
            raise _JSEvalError(f"unexpected {peek()}")
        # زنجیره‌ی متدها
        while peek()[0] == "method":
            name = take()[1]
            take("op", "(")
            args: list[int] = []
            if not (peek()[0] == "op" and peek()[1] == ")"):
                args.append(number())
                while peek()[0] == "op" and peek()[1] == ",":
                    take()
                    args.append(number())
            take("op", ")")
            s = str(val)
            a = args[0] if args else 0
            b = args[1] if len(args) > 1 else None
            if name == "substring":
                val = _js_substring(s, a, b)
            elif name == "slice":
                val = _js_slice(s, a, b)
            elif name == "substr":
                val = _js_substr(s, a, b)
            elif name == "trim":
                val = s.strip()
            else:  # toString
                val = s
        return val

    def additive():
        val = str(primary())
        while peek()[0] == "op" and peek()[1] == "+":
            take()
            val += str(primary())
        return val

    result = additive()
    if i != len(toks):
        raise _JSEvalError(f"trailing tokens: {toks[i:]}")
    return result


# ---------------------------------------------------------------------------
# پارس صفحه
# ---------------------------------------------------------------------------

_ASSIGN_RE = re.compile(
    r"""getElementById\(\s*['"](?P<el>[\w-]+)['"]\s*\)\s*\.innerHTML\s*=\s*(?P<expr>[^;<\n]+)""",
    re.IGNORECASE,
)
_REMOVED_MARKERS = (
    "video not found",
    "deleted by the creator",
    "file not found",
    "video was deleted",
    "this video has been deleted",
)


def is_removed_page(page_html: str) -> bool:
    low = page_html.lower()
    if "innerhtml" in low and find_download_link(page_html) is not None:
        return False
    return any(m in low for m in _REMOVED_MARKERS)


def parse_title(page_html: str) -> Optional[str]:
    for pat in (
        r"""<meta\s+(?:name|property)=["']og:title["']\s+content=["']([^"']+)["']""",
        r"""<meta\s+content=["']([^"']+)["']\s+(?:name|property)=["']og:title["']""",
        r"<title>\s*([^<]+?)\s*</title>",
    ):
        m = re.search(pat, page_html, re.IGNORECASE)
        if m:
            t = html_lib.unescape(m.group(1)).strip()
            t = re.sub(r"\s+at\s+Streamtape\.\w+\s*$", "", t, flags=re.IGNORECASE).strip()
            if t and not t.lower().startswith(("streamtape", "video not found")):
                return t
    return None


def _normalize_link(raw: str) -> Optional[str]:
    raw = html_lib.unescape(raw.strip())
    if "get_video" not in raw:
        return None
    raw = raw.lstrip("/")
    if raw.startswith(("http://", "https://")):
        raw = raw.split("://", 1)[1]
    url = "https://" + raw
    p = urlparse(url)
    if not p.hostname or not HOST_RE.match(p.hostname):
        return None
    return url


def _link_video_id(url: str) -> Optional[str]:
    q = parse_qs(urlparse(url).query)
    return (q.get("id") or [None])[0]


def find_download_link(page_html: str, video_id: Optional[str] = None) -> Optional[str]:
    """
    همه‌ی انتساب‌های innerHTML که به get_video اشاره می‌کنن رو evaluate می‌کنه و
    اونی رو که id ش با id ویدیو جوره برمی‌گردونه (decoyها id اشتباه دارن).
    ترجیح: robotlink/norobotlink، بعد پرتکرارترین لینک، بعد آخرین.
    """
    candidates: list[tuple[str, str]] = []
    for m in _ASSIGN_RE.finditer(page_html):
        expr = m.group("expr").strip()
        # «get_video» خودش هم ممکنه بین دو رشته شکسته بشه ('//streamtape.com/get_' + ('xcdvideo?...'))،
        # پس فیلتر رو روی نتیجه‌ی evaluate شده می‌زنیم نه متن خام.
        if "'" not in expr and '"' not in expr:
            continue
        try:
            val = eval_js_string_expr(expr)
        except _JSEvalError:
            continue
        url = _normalize_link(val)
        if url:
            candidates.append((m.group("el").lower(), url))

    if not candidates:
        return None
    if video_id:
        matching = [c for c in candidates if _link_video_id(c[1]) == video_id]
        if matching:
            candidates = matching
        elif len({_link_video_id(c[1]) for c in candidates}) > 1:
            # چند id مختلف و هیچ‌کدوم جور نیست → مطمئن نیستیم
            return None

    preferred = [c for c in candidates if c[0] in ("robotlink", "norobotlink")]
    pool = preferred or candidates
    counts: dict[str, int] = {}
    for _, u in pool:
        counts[u] = counts.get(u, 0) + 1
    best = max(counts.values())
    for _, u in reversed(pool):
        if counts[u] == best:
            link = u
            break
    if "stream=" not in link:
        link += "&stream=1"
    return link


def parse_page(page_html: str, video_id: str, page_url: str = "") -> StreamtapeVideo:
    if is_removed_page(page_html):
        raise StreamtapeError("removed", MSG_REMOVED)
    link = find_download_link(page_html, video_id)
    if not link:
        raise StreamtapeError("parse", MSG_PARSE, "robotlink not found")
    title = parse_title(page_html) or f"streamtape_{video_id}.mp4"
    return StreamtapeVideo(video_id=video_id, title=title, download_url=link, page_url=page_url)


async def resolve_streamtape(url: str, client: Optional[httpx.AsyncClient] = None) -> StreamtapeVideo:
    """صفحه‌ی ویدیو رو می‌گیره و لینک دانلود (IP-bound) رو برمی‌گردونه. در خطا StreamtapeError می‌ندازه."""
    video_id = extract_video_id(url)
    if not video_id:
        raise StreamtapeError("no_id", MSG_NO_ID)
    page_url = f"https://streamtape.com/v/{video_id}/"

    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=25.0, headers=_HEADERS, follow_redirects=True, event_hooks=safe_request_hooks())
    try:
        try:
            resp = await client.get(page_url, headers=_HEADERS)
        except (httpx.HTTPError, UnsafeUrlError) as e:
            raise StreamtapeError("network", MSG_NETWORK, type(e).__name__) from e
        body = resp.text or ""
        if resp.status_code == 404 or is_removed_page(body):
            raise StreamtapeError("removed", MSG_REMOVED, f"http {resp.status_code}")
        if resp.status_code >= 400:
            raise StreamtapeError("network", MSG_NETWORK, f"http {resp.status_code}")
        return parse_page(body, video_id, page_url)
    finally:
        if own:
            await client.aclose()


def download_headers(video: StreamtapeVideo) -> dict:
    """هدرهای لازم موقع GET زدن به لینک get_video."""
    return {"Referer": video.page_url or "https://streamtape.com/", "User-Agent": USER_AGENT}


async def resolve_final_url(url: str) -> Optional[str]:
    """
    دوباره resolve می‌کنه (توکن تازه) و لینک get_video رو تا آدرس نهایی tapecontent
    دنبال می‌کنه (فقط هدر؛ با Range 0-0 بدنه خونده نمی‌شه). برای وقتی وسط دانلود
    موازی لینک منقضی (403/410) بشه.
    """
    try:
        video = await resolve_streamtape(url)
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, event_hooks=safe_request_hooks(), headers=download_headers(video)) as c:
            async with c.stream("GET", video.download_url, headers={"Range": "bytes=0-0"}) as r:
                if r.status_code in (200, 206):
                    return str(r.url)
    except Exception:
        return None
    return None
