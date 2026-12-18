"""
mcu_prefetch: پیش‌دانلود لیست MCU پرهام تو کانال Vault (بدون هیچ پیامی به کاربر).

برای هر عنوان (اول فیلم‌ها، بعد سریال‌ها، بعد سریال‌های جانبی؛ به ترتیب scripts/mcu_list.json)
از Dash AI (/zf/prefetch op=plan) نسخه‌های 1080p/720p × زیرنویس/دوبله رو می‌گیره (زرفیلم، وگرنه فیلم۲مدیا)
و یکی‌یکی صف می‌کنه (op=queue). zf_relay فقط از رله‌ی ایران دانلود می‌کنه و تو Vault می‌ذاره؛
/zf/done کلید کش رو ذخیره می‌کنه تا درخواست بعدی کاربر فوری کپی بشه.

- حداکثر یه کار پیش‌دانلود هم‌زمان؛ اگه کار کاربری تو صف باشه صبر می‌کنه.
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


def wait_while_paused(st: dict) -> None:
    while True:
        if (DIR / "RESUME").exists():  # «mcu-prefetch resume»: مکث ساعتی رو هم بشکن
            (DIR / "RESUME").unlink(missing_ok=True)
            st["paused_until"] = 0
            save_state(st)
        if PAUSE.exists():
            st["pause_reason"] = "manual"
            save_state(st)
            time.sleep(20)
            continue
        if st.get("paused_until", 0) > time.time():
            time.sleep(min(60, st["paused_until"] - time.time() + 1))
            continue
        if st.get("pause_reason") == "manual":
            st["pause_reason"] = ""
            save_state(st)
        return


def run() -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    if not (SECRET and BASE):
        raise SystemExit("ZF_SECRET / ZF_PULL_URL missing")
    items = json.loads(LIST.read_text())
    st = load_state()
    api = Api()
    event(f"start: {len(items)} titles")
    for it in items:
        key = str(it["n"])
        rec = st["items"].setdefault(key, {"status": "pending", "versions": {}, "missing": []})
        if rec["status"] in ("done", "missing"):
            continue
        st["cur"] = key
        save_state(st)
        plan, plan_at = None, 0
        while True:  # تا وقتی همه‌ی نسخه‌های این عنوان تموم بشن
            wait_while_paused(st)
            if not plan or time.time() - plan_at > PLAN_MAX_AGE:
                try:
                    plan = api.call({"op": "plan", "title": it["title"], "kind": it["kind"], "season": it["season"],
                                     "zpid": it.get("zpid"), "year": it.get("year"), "fresh": bool(plan)})
                    plan_at = time.time()
                except Exception as e:  # noqa: BLE001
                    event(f"#{key} plan error: {e}; retry in 5 min")
                    time.sleep(300)
                    continue
                if any("nologin" in n for n in plan.get("notes", [])) and not plan.get("items"):
                    st["paused_until"], st["pause_reason"] = time.time() + RELAY_PAUSE, "zarfilm login failed"
                    event(f"#{key} zarfilm login failed; pause 1h")
                    save_state(st)
                    continue
                rec["missing"] = plan.get("missing", [])
                rec["info"] = {k: plan["info"].get(k) for k in ("name", "year", "imdb")}
                rec["total"] = len(plan.get("items", []))
                if plan.get("notes"):
                    rec["notes"] = plan["notes"]
                save_state(st)
            todo = [v for v in plan.get("items", []) if rec["versions"].get(v["key"], {}).get("st") not in ("done", "cached", "skip")]
            if not todo:
                rec["status"] = "done" if plan.get("items") else "missing"
                event(f"#{key} {it['title']}{' S' + str(it['season']) if it['kind'] == 'series' else ''}: {rec['status']}"
                      f" ({len(plan.get('items', []))} files, missing: {', '.join(rec['missing']) or '-'})")
                save_state(st)
                break
            v = todo[0]
            vr = rec["versions"].setdefault(v["key"], {"st": "pending", "tries": 0})
            q = api.call({"op": "queue", "item": v, "info": plan["info"], "n": it["n"]})
            if q.get("wait"):
                time.sleep(20)
                continue
            if q.get("cached"):
                vr["st"] = "cached"
                save_state(st)
                continue
            if not q.get("job"):
                event(f"#{key} {v['key']} queue error: {q.get('error')}")
                time.sleep(120)
                continue
            job, t0 = q["job"], time.time()
            vr.update(st="active", job=job, src=v["src"])
            save_state(st)
            res = None
            while time.time() - t0 < JOB_TIMEOUT:
                time.sleep(10)
                try:
                    r = api.call({"op": "res", "job": job})
                except Exception:  # noqa: BLE001
                    continue
                if r.get("done"):
                    res = r
                    break
            if res and res.get("ok"):
                vr.update(st="done", bytes=res.get("size", 0), dl=res.get("dl", 0), mid=res.get("mid"),
                          at=time.time(), took=int(time.time() - t0))
                st["bytes"] = st.get("bytes", 0) + int(res.get("size") or 0)
                st["dl_seconds"] = st.get("dl_seconds", 0) + int(res.get("dl") or 0)
                event(f"#{key} {v['key']} ok {int(res.get('size') or 0) / 1048576:.0f}MB dl {res.get('dl')}s ({v['src']})")
                save_state(st)
                continue
            err = (res or {}).get("error") or "timeout"
            vr["tries"] = vr.get("tries", 0) + 1
            vr["err"] = err[:200]
            if any(p in err for p in PERMANENT):
                vr["st"] = "skip"
                event(f"#{key} {v['key']} skip: {err[:120]}")
            elif err.startswith("relay:") or err == "timeout" or err.startswith("ack:"):
                alive = relay_probe(v["url"])
                if not alive or vr["tries"] < 3:
                    # رله خوابیده یا تازه خطا داده: یه ساعت مکث، بعد لینک تازه و دوباره
                    st["paused_until"], st["pause_reason"] = time.time() + RELAY_PAUSE, f"relay error ({err[:80]})"
                    plan = None
                    event(f"#{key} {v['key']} relay error (try {vr['tries']}, relay alive={alive}): {err[:120]}; pause 1h")
                else:
                    vr["st"] = "skip"
                    event(f"#{key} {v['key']} skip after {vr['tries']} tries: {err[:120]}")
            elif vr["tries"] >= 3:
                vr["st"] = "skip"
                event(f"#{key} {v['key']} skip after 3 tries: {err[:120]}")
            else:
                vr["st"] = "pending"
                plan = None
                event(f"#{key} {v['key']} failed (try {vr['tries']}): {err[:120]}")
                time.sleep(60)
            save_state(st)
    st["cur"] = None
    st["finished"] = time.time()
    save_state(st)
    event("all titles finished")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    run()
    while True:  # تموم شد: سرویس زنده می‌مونه و کاری نمی‌کنه (Restart نشه)
        time.sleep(86400)
