"""
mcu_prefetch: پیش‌دانلود لیست MCU پرهام تو کانال Vault (بدون هیچ پیامی به کاربر).

برای هر عنوان (اول فیلم‌ها، بعد سریال‌ها، بعد سریال‌های جانبی؛ به ترتیب scripts/mcu_list.json)
از Dash AI (/zf/prefetch op=plan) نسخه‌های 1080p/720p/480p × زیرنویس/دوبله رو می‌گیره (تا ۶ فایل؛ زرفیلم، وگرنه
فیلم۲مدیا؛ هر کدک ≤4GB، x265 هم قبول، غیر 3D/REMUX و x264 با حجم معقول کمی جلوتر؛ کیفیتی که نیست میره تو missing)
و یکی‌یکی صف می‌کنه (op=queue). zf_relay فقط از رله‌ی ایران دانلود می‌کنه و تو Vault می‌ذاره؛
/zf/done کلید کش رو ذخیره می‌کنه تا درخواست بعدی کاربر فوری کپی بشه.

- تا MCU_PARALLEL (پیش‌فرض ۲) کار پیش‌دانلود هم‌زمان؛ اگه کار کاربری تو صف/در جریان باشه کار جدید شروع نمی‌شه.
- وضعیت تو /var/lib/mcu_prefetch/state.json (بعد از ری‌استارت از همون‌جا ادامه می‌ده).
- اگه رله خطا داد: یه ساعت مکث و بعد دوباره (بدون رگبار).
- توقف/ادامه: فایل /var/lib/mcu_prefetch/PAUSE (دستور: mcu-prefetch pause|resume|status)
env: ZF_SECRET, ZF_PULL_URL (برای آدرس Dash AI), ZF_IR_RELAY, ZF_IR_KEY
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import quote

import httpx

log = logging.getLogger("mcu_prefetch")
SECRET = os.environ.get("ZF_SECRET", "")
BASE = os.environ.get("ZF_PULL_URL", "").replace("/zf/pull", "")
IR_RELAY = os.environ.get("ZF_IR_RELAY", "").rstrip("/")
IR_KEY = os.environ.get("ZF_IR_KEY", "")
LOCAL = "http://127.0.0.1:" + os.environ.get("ZF_PORT", "8095")
DIR = Path(os.environ.get("MCU_DIR", "/var/lib/mcu_prefetch"))
STATE = DIR / "state.json"
EVENTS = DIR / "events.log"
PAUSE = DIR / "PAUSE"
LIST = Path(__file__).resolve().parent / "mcu_list.json"
PLAN_MAX_AGE = 80 * 60          # لینک‌های زرفیلم چند ساعت اعتبار دارن؛ قبلش تازه کن
RELAY_PAUSE = 3600              # خطای رله: یه ساعت صبر
JOB_TIMEOUT = 4 * 3600
PARALLEL = max(1, int(os.environ.get("MCU_PARALLEL", "2") or 2))  # کار پیش‌دانلود هم‌زمان
PERMANENT = ("too_large", "host not allowed", "tg_limit")


def load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {"items": {}, "bytes": 0, "dl_seconds": 0, "cur": None, "paused_until": 0, "pause_reason": "",
            "started": time.time()}


def save_state(st: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    tmp.replace(STATE)


def event(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg
    log.info(msg)
    with EVENTS.open("a") as f:
        f.write(line + "\n")


class Api:
    def __init__(self) -> None:
        self.c = httpx.Client(timeout=httpx.Timeout(120, connect=20), headers={"X-ZF-Secret": SECRET, "User-Agent": "mcu-prefetch/1"})

    def call(self, body: dict) -> dict:
        r = self.c.post(BASE + "/zf/prefetch", json=body)
        if r.status_code != 200:
            raise RuntimeError(f"worker {r.status_code}: {r.text[:150]}")
        return r.json()

    def local_status(self) -> dict:
        try:
            return httpx.get(LOCAL + "/zf/status", headers={"X-ZF-Secret": SECRET}, timeout=5).json()
        except Exception:  # noqa: BLE001
            return {}


def relay_probe(url: str) -> bool:
    """رله‌ی ایران زنده‌ست و این لینک رو جواب می‌ده؟ (فقط ۱ بایت)"""
    if not (IR_RELAY and IR_KEY):
        return False
    try:
        r = httpx.get(f"{IR_RELAY}/f?u={quote(url, safe='')}", headers={"X-Relay-Key": IR_KEY, "Range": "bytes=0-0",
                      "User-Agent": "Mozilla/5.0"}, timeout=30, follow_redirects=True)
        return r.status_code in (200, 206)
    except Exception:  # noqa: BLE001
        return False


def check_pause(st: dict) -> bool:
    """True یعنی الان کار جدید شروع نکن (کارهای در جریان ادامه دارن و نتیجه‌شون چک می‌شه)."""
    if (DIR / "RESUME").exists():  # «mcu-prefetch resume»: مکث ساعتی رو هم بشکن
        (DIR / "RESUME").unlink(missing_ok=True)
        st["paused_until"] = 0
        save_state(st)
    if PAUSE.exists():
        if st.get("pause_reason") != "manual":
            st["pause_reason"] = "manual"
            save_state(st)
        return True
    if st.get("pause_reason") == "manual":
        st["pause_reason"] = ""
        save_state(st)
    return st.get("paused_until", 0) > time.time()


def label(it: dict) -> str:
    return f"{it['title']}{' S' + str(it['season']) if it['kind'] == 'series' else ''}"


class Driver:
    """تا PARALLEL کار هم‌زمان؛ ترتیب لیست حفظ می‌شه (فایل بعدی، حتی از عنوان بعدی، وقتی جا باشه)."""

    def __init__(self, items: list, st: dict, api: Api) -> None:
        self.items, self.st, self.api = items, st, api
        self.plans: dict[str, tuple[dict, float]] = {}
        self.backoff: dict[str, float] = {}  # key یا key|vkey -> زمان تلاش بعدی
        self.active: dict[str, tuple[str, str]] = {}  # job -> (key, vkey)
        # قانون 480p استاندارد (۲۰۲۶-۱۲-۱۹): هر عنوان 1080p + 720p + 480p × زیرنویس/دوبله (تا ۶ فایل).
        # یه بار: همه‌ی عنوان‌های تموم‌شده دوباره باز می‌شن تا 480p (و هر کیفیت جاافتاده) پر بشه؛ چون ترتیب لیست
        # حفظ می‌شه، این بک‌فیل (فایل‌های کوچیک) قبل از ادامه‌ی لیست انجام می‌شه. bf480 = این عنوان بک‌فیله
        if not st.get("rule_480std"):
            for key, rec in st["items"].items():
                if rec.get("status") in ("done", "missing"):
                    rec["status"], rec["bf480"] = "pending", 1
                    event(f"#{key} reopen for 480p standard (backfill)")
            st["rule_480std"] = 1
            save_state(st)
        # قانون x265 (۲۰۲۶-۱۲-۱۹): هر 720p/1080p (x265 هم) تا 4GB قبوله، غیر 3D/REMUX جلوتر. یه بار: عنوان‌هایی که
        # نسخه‌ی skip یا کمبود دارن دوباره پلن بشن (فایل skip شده با پلن جدید یه فایل دیگه می‌گیره)
        if not st.get("rule_x265"):
            for key, rec in st["items"].items():
                skips = [vk for vk, vr in rec.get("versions", {}).items() if vr.get("st") == "skip"]
                if skips or rec.get("missing"):
                    for vk in skips:
                        rec["versions"][vk].update(st="pending", tries=0)
                        rec["versions"][vk].pop("err", None)
                    rec["status"] = "pending"
                    event(f"#{key} reopen for x265 rule (skip: {', '.join(skips) or '-'}; missing: {', '.join(rec.get('missing', [])) or '-'})")
            st["rule_x265"] = 1
            save_state(st)
        for key, rec in st["items"].items():  # بعد از ری‌استارت: کارهای در جریان رو دوباره صف نکن، فقط دنبالشون کن
            for vk, vr in rec.get("versions", {}).items():
                if vr.get("st") == "active" and vr.get("job"):
                    vr.setdefault("t0", time.time())
                    self.active[vr["job"]] = (key, vk)
        self._mark_cur()

    def _mark_cur(self) -> None:
        keys = sorted({k for k, _ in self.active.values()}, key=int)
        self.st["curs"] = keys
        self.st["cur"] = keys[0] if keys else self.st.get("cur")
        save_state(self.st)

    def plan(self, it: dict, rec: dict):
        key = str(it["n"])
        p = self.plans.get(key)
        if p and time.time() - p[1] <= PLAN_MAX_AGE:
            return p[0]
        if self.backoff.get(key, 0) > time.time():
            return None
        try:
            plan = self.api.call({"op": "plan", "title": it["title"], "kind": it["kind"], "season": it["season"],
                                  "zpid": it.get("zpid"), "year": it.get("year"), "fresh": bool(p)})
        except Exception as e:  # noqa: BLE001
            event(f"#{key} plan error: {e}; retry in 5 min")
            self.backoff[key] = time.time() + 300
            return None
        if any("nologin" in n for n in plan.get("notes", [])) and not plan.get("items"):
            self.st["paused_until"], self.st["pause_reason"] = time.time() + RELAY_PAUSE, "zarfilm login failed"
            event(f"#{key} zarfilm login failed; pause 1h")
            save_state(self.st)
            return None
        rec["missing"] = plan.get("missing", [])
        rec["info"] = {k: plan["info"].get(k) for k in ("name", "year", "imdb")}
        rec["total"] = len(plan.get("items", []))
        if plan.get("notes"):
            rec["notes"] = plan["notes"]
        save_state(self.st)
        self.plans[key] = (plan, time.time())
        return plan

    def start_one(self) -> bool:
        """یه فایل بعدی رو صف کن. True اگه چیزی عوض شد (دوباره امتحان کن)."""
        for it in self.items:
            key = str(it["n"])
            rec = self.st["items"].setdefault(key, {"status": "pending", "versions": {}, "missing": []})
            if rec["status"] in ("done", "missing"):
                continue
            plan = self.plan(it, rec)
            if plan is None:
                return False  # ترتیب: تا پلن این عنوان نیاد جلو نمی‌ریم
            vs = rec["versions"]
            busy = [k for k, v in vs.items() if v.get("st") == "active"]
            todo = [v for v in plan.get("items", []) if vs.get(v["key"], {}).get("st") not in ("done", "cached", "skip", "active")]
            if not todo:
                if busy:
                    continue  # فایل آخر این عنوان در جریانه؛ برو سراغ عنوان بعدی
                rec["status"] = "done" if plan.get("items") else "missing"
                event(f"#{key} {label(it)}: {rec['status']}"
                      f" ({len(plan.get('items', []))} files, missing: {', '.join(rec['missing']) or '-'})")
                save_state(self.st)
                return True
            ready = [v for v in todo if self.backoff.get(key + "|" + v["key"], 0) <= time.time()]
            if not ready:
                if busy:
                    continue
                return False
            v = ready[0]
            bk = key + "|" + v["key"]
            vr = vs.setdefault(v["key"], {"st": "pending", "tries": 0})
            try:
                q = self.api.call({"op": "queue", "item": v, "info": plan["info"], "n": it["n"]})
            except Exception as e:  # noqa: BLE001
                event(f"#{key} {v['key']} queue error: {e}")
                self.backoff[bk] = time.time() + 120
                return False
            if q.get("wait"):
                self.backoff[bk] = time.time() + 20
                return False
            if q.get("cached"):
                vr["st"] = "cached"
                save_state(self.st)
                return True
            if not q.get("job"):
                event(f"#{key} {v['key']} queue error: {q.get('error')}")
                self.backoff[bk] = time.time() + 120
                return False
            vr.update(st="active", job=q["job"], src=v["src"], url=v["url"], t0=time.time())
            self.active[q["job"]] = (key, v["key"])
            self._mark_cur()
            return True
        if not self.active:
            return None  # همه تموم
        return False

    def poll(self) -> None:
        for job, (key, vk) in list(self.active.items()):
            vr = self.st["items"][key]["versions"][vk]
            try:
                r = self.api.call({"op": "res", "job": job})
            except Exception:  # noqa: BLE001
                continue
            if not r.get("done") and time.time() - vr.get("t0", time.time()) < JOB_TIMEOUT:
                continue
            del self.active[job]
            self.finish(key, vk, vr, r if r.get("done") else None)
            self._mark_cur()

    def finish(self, key: str, vk: str, vr: dict, res) -> None:
        st = self.st
        if res and res.get("ok"):
            vr.update(st="done", bytes=res.get("size", 0), dl=res.get("dl", 0), mid=res.get("mid"),
                      at=time.time(), took=int(time.time() - vr.get("t0", time.time())))
            st["bytes"] = st.get("bytes", 0) + int(res.get("size") or 0)
            st["dl_seconds"] = st.get("dl_seconds", 0) + int(res.get("dl") or 0)
            event(f"#{key} {vk} ok {int(res.get('size') or 0) / 1048576:.0f}MB dl {res.get('dl')}s "
                  f"took {vr['took']}s ({vr.get('src')})")
            save_state(st)
            return
        err = (res or {}).get("error") or "timeout"
        vr["tries"] = vr.get("tries", 0) + 1
        vr["err"] = err[:200]
        vr.pop("job", None)
        if any(p in err for p in PERMANENT):
            vr["st"] = "skip"
            event(f"#{key} {vk} skip: {err[:120]}")
        elif err.startswith("relay:") or err == "timeout" or err.startswith("ack:"):
            alive = relay_probe(vr.get("url", "")) if vr.get("url") else False
            if not alive or vr["tries"] < 3:
                # رله خوابیده یا تازه خطا داده: یه ساعت مکث، بعد لینک تازه و دوباره
                vr["st"] = "pending"
                st["paused_until"], st["pause_reason"] = time.time() + RELAY_PAUSE, f"relay error ({err[:80]})"
                self.plans.pop(key, None)
                event(f"#{key} {vk} relay error (try {vr['tries']}, relay alive={alive}): {err[:120]}; pause 1h")
            else:
                vr["st"] = "skip"
                event(f"#{key} {vk} skip after {vr['tries']} tries: {err[:120]}")
        elif vr["tries"] >= 3:
            vr["st"] = "skip"
            event(f"#{key} {vk} skip after 3 tries: {err[:120]}")
        else:
            vr["st"] = "pending"
            self.plans.pop(key, None)
            self.backoff[key + "|" + vk] = time.time() + 60
            event(f"#{key} {vk} failed (try {vr['tries']}): {err[:120]}")
        save_state(st)


def run() -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    if not (SECRET and BASE):
        raise SystemExit("ZF_SECRET / ZF_PULL_URL missing")
    items = json.loads(LIST.read_text())
    st = load_state()
    st.pop("finished", None)
    d = Driver(items, st, Api())
    event(f"start: {len(items)} titles, parallel {PARALLEL}, resumed jobs {len(d.active)}")
    while True:
        d.poll()
        paused = check_pause(st)
        if not paused and len(d.active) < PARALLEL and not d.api.local_status().get("user_busy"):
            r = d.start_one()
            if r is None:
                break
            if r:
                continue  # شاید جای کار دوم هم باشه
        time.sleep(10)
    st["cur"], st["curs"] = None, []
    st["finished"] = time.time()
    save_state(st)
    event("all titles finished")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    run()
    while True:  # تموم شد: سرویس زنده می‌مونه و کاری نمی‌کنه (Restart نشه)
        time.sleep(86400)
