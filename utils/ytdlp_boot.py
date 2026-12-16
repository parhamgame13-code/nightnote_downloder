"""
نقطه‌ی ورود yt-dlp برای بات (به‌جای `yt-dlp` / `python -m yt_dlp`).

۱) کش «player پیش‌پردازش‌شده»ی حل‌کننده‌ی چالش JS یوتیوب (EJS) رو روشن می‌کنه.
   yt-dlp خودش خاموشش گذاشته (فایل‌ها چند مگ ـن)، ولی روی هاست ۵۱۲ مگی فرق اساسی داره:
   حل چالش روی player خام ~۲۲۰ مگ RAM می‌گیره (Node/QuickJS باید کل ۳.۴ مگ JS رو parse کنن)،
   روی نسخه‌ی پیش‌پردازش‌شده ~۵۶ مگ. پس فقط اولین بار برای هر نسخه‌ی player سنگینه.
۲) `--nn-warm [URL]`: همون پیش‌پردازش رو برای player فعلی یوتیوب (همونی که yt-dlp
   خودش انتخاب می‌کنه) از قبل انجام می‌ده - run_all قبل از بالا اومدن بات، وقتی RAM آزاده.
"""
from __future__ import annotations

import os
import re
import sys

# وقتی با مسیر فایل اجرا می‌شه، sys.path[0] پوشه‌ی utils ـه؛ ماژول‌های پروژه نباید
# جای پکیج‌های yt-dlp/stdlib رو بگیرن
if sys.path and os.path.abspath(sys.path[0]) == os.path.dirname(os.path.abspath(__file__)):
    sys.path.pop(0)


def enable_preprocessed_player_cache() -> bool:
    if os.environ.get("YTDLP_EJS_PLAYER_CACHE", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP

        EJSBaseJCP._ENABLE_PREPROCESSED_PLAYER_CACHE = True
        return True
    except Exception:
        return False


def _runtime_opts() -> dict:
    spec = (os.environ.get("YTDLP_JS_RUNTIMES") or "").strip()
    out: dict = {}
    for item in filter(None, (x.strip() for x in spec.split(","))):
        name, _, path = item.partition(":")
        out[name] = {"path": path} if path else {}
    return out


def warm(video_id: str = "jNQXAC9IVRw") -> int:
    """player فعلی یوتیوب رو پیش‌پردازش و تو کش yt-dlp ذخیره می‌کنه. 0 = موفق/قبلاً گرم."""
    import urllib.request

    import yt_dlp
    from yt_dlp.extractor.youtube.jsc.provider import (
        JsChallengeRequest,
        JsChallengeType,
        NChallengeInput,
    )

    rts = _runtime_opts()
    if not rts:
        print("[ejs-warm] no JS runtime configured", file=sys.stderr)
        return 2
    params = {"js_runtimes": rts, "quiet": True, "no_warnings": True}
    try:
        import yt_dlp_ejs  # noqa: F401
    except Exception:
        params["remote_components"] = ["ejs:github"]
    with yt_dlp.YoutubeDL(params) as ydl:
        ie = ydl.get_info_extractor("Youtube")
        req = urllib.request.Request("https://www.youtube.com/iframe_api", headers={"User-Agent": "Mozilla/5.0"})
        html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
        m = re.search(r"player\\?/([0-9a-fA-F]{8})\\?/", html)
        if not m:
            print("[ejs-warm] player id not found", file=sys.stderr)
            return 3
        from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP

        # yt-dlp برای هر خانواده‌ی STS یه variant اجباری داره (الان '' → tv، '001' → tcl)؛
        # هر دو رو گرم می‌کنیم چون صفحه‌ی watch و کلاینت tv هر کدوم یکی رو می‌دن
        urls = []
        for variants in ie._PLAYER_JS_VARIANT_MAP_BY_STS_SUFFIX.values():
            try:
                u = ie._construct_player_url(player_id=m.group(1), variant=next(iter(variants)), video_id=video_id)
            except Exception:
                continue
            if u not in urls:
                urls.append(u)
        todo = [u for u in urls if not ie.cache.load(EJSBaseJCP._CACHE_SECTION, f"player:{u}")]
        if not todo:
            print(f"[ejs-warm] already warm: {', '.join(urls)}", file=sys.stderr)
            return 0
        provider = None
        from yt_dlp.extractor.youtube.jsc._builtin import bun, deno, node, quickjs  # noqa: F401

        classes = {"deno": deno.DenoJCP, "node": node.NodeJCP, "bun": bun.BunJCP, "quickjs": quickjs.QuickJSJCP}

        class _L:
            def __getattr__(self, _n):
                return lambda *a, **k: None

        for name in rts:
            cls = classes.get(name)
            if not cls:
                continue
            p = cls(ie, _L(), {})
            if p.is_available():
                provider = p
                break
        if provider is None:
            print("[ejs-warm] runtime not available", file=sys.stderr)
            return 4
        warmed = []
        for player_url in todo:
            reqs = [JsChallengeRequest(JsChallengeType.N, NChallengeInput(player_url, ["ZdZIqFPQK-Ty8wId"]), video_id)]
            try:
                if all(r.error is None for r in provider.bulk_solve(reqs)):
                    warmed.append(player_url.split("/s/player/")[-1])
            except Exception as e:  # noqa: BLE001
                print(f"[ejs-warm] {player_url}: {type(e).__name__}: {e}", file=sys.stderr)
        print(f"[ejs-warm] warmed {len(warmed)}/{len(todo)}: {', '.join(warmed)}", file=sys.stderr)
        return 0 if len(warmed) == len(todo) else 5


def main(argv: list[str]) -> int:
    enable_preprocessed_player_cache()
    if argv[:1] == ["--nn-warm"]:
        try:
            return warm(*argv[1:2])
        except Exception as e:  # noqa: BLE001
            print(f"[ejs-warm] failed: {type(e).__name__}: {e}", file=sys.stderr)
            return 1
    import yt_dlp

    try:
        yt_dlp.main(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
