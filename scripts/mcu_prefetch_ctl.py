"""mcu-prefetch status|pause|resume|log — وضعیت پیش‌دانلود MCU."""
import json
import os
import sys
import time
from pathlib import Path

import httpx

DIR = Path(os.environ.get("MCU_DIR", "/var/lib/mcu_prefetch"))
LIST = Path(__file__).resolve().parent / "mcu_list.json"


def gb(n: float) -> str:
    return f"{n / 1073741824:.2f} GB"


def status() -> None:
    items = json.loads(LIST.read_text())
    st = json.loads((DIR / "state.json").read_text()) if (DIR / "state.json").exists() else {"items": {}}
    S = st.get("items", {})
    done = sum(1 for i in items if S.get(str(i["n"]), {}).get("status") in ("done", "missing"))
    files = sum(1 for r in S.values() for v in r.get("versions", {}).values() if v.get("st") in ("done", "cached"))
    print(f"titles: {done}/{len(items)} done   files in Vault (this run): {files}  (up to 6 per title: 1080/720/480 × sub/dub)")
    byq = {q: sum(1 for r in S.values() for k, v in r.get("versions", {}).items()
                  if k.startswith(q) and v.get("st") in ("done", "cached")) for q in ("1080", "720", "480")}
    print("by quality: " + " · ".join(f"{q}p {n}" for q, n in byq.items()))
    bf = [r for r in S.values() if r.get("bf480")]
    if bf:
        bdone = sum(1 for r in bf if r.get("status") in ("done", "missing"))
        bfiles = sum(1 for r in bf for k, v in r.get("versions", {}).items() if k.startswith("480") and v.get("st") in ("done", "cached"))
        print(f"480p backfill: {bdone}/{len(bf)} titles, {bfiles} 480p files in Vault")
    print(f"moved via relay: {gb(st.get('bytes', 0))}   avg speed: "
          f"{(st.get('bytes', 0) / max(1, st.get('dl_seconds', 0))) / 1048576:.1f} MB/s")
    if (DIR / "PAUSE").exists():
        print("state: PAUSED (manual) — run: mcu-prefetch resume")
    elif st.get("paused_until", 0) > time.time():
        print(f"state: waiting {int((st['paused_until'] - time.time()) / 60)} min — {st.get('pause_reason')}")
    elif st.get("finished"):
        print("state: FINISHED")
    else:
        print("state: running")
    curs = st.get("curs") or ([st["cur"]] if st.get("cur") else [])
    for cur in curs:
        it = next((i for i in items if str(i["n"]) == cur), {})
        r = S.get(cur, {})
        vs = r.get("versions", {})
        ok = sum(1 for v in vs.values() if v.get("st") in ("done", "cached"))
        print(f"current: #{cur} {it.get('title')}{' S' + str(it.get('season')) if it.get('kind') == 'series' else ''}"
              f" — {ok}/{r.get('total', '?')} files")
    try:
        sec = Path("/etc/zf-relay.env").read_text().split("ZF_SECRET=")[1].split("\n")[0].strip()
        s = httpx.get("http://127.0.0.1:8095/zf/status", headers={"X-ZF-Secret": sec}, timeout=5).json()
        tot = 0
        for a in s.get("pf_active", []):
            bps = a.get("bps", 0)
            tot += bps
            print(f"  {a.get('state'):>6}: {a.get('title', '')[:40]}  {gb(a.get('got', 0))} / {gb(a.get('size', 0))}"
                  + (f"  {bps / 1048576:.1f} MB/s" if bps else ""))
        print(f"  slots: {len(s.get('pf_active', []))}/{s.get('pf_parallel', 1)}"
              + (f"   combined download: {tot / 1048576:.1f} MB/s" if tot else ""))
        if s.get("user_busy"):
            print("  (user job running — prefetch yields)")
    except Exception:  # noqa: BLE001
        pass
    miss = [(i, S.get(str(i["n"]), {})) for i in items]
    lines = []
    for i, r in miss:
        name = f"#{i['n']} {i['title']}{' S' + str(i['season']) if i['kind'] == 'series' else ''}"
        if r.get("status") == "missing":
            lines.append(f"  {name}: not on ZarFilm/Film2Media")
        elif r.get("missing"):
            lines.append(f"  {name}: no {', '.join(r['missing'])}")
        sk = [k for k, v in r.get("versions", {}).items() if v.get("st") == "skip"]
        if sk:
            lines.append(f"  {name}: skipped {', '.join(sk)}")
    print("skipped/missing:" + ("\n" + "\n".join(lines) if lines else " none"))


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "pause":
        (DIR / "PAUSE").touch()
        print("paused (current download finishes; no new ones)")
    elif cmd == "resume":
        (DIR / "PAUSE").unlink(missing_ok=True)
        (DIR / "RESUME").touch()
        print("resumed")
    elif cmd == "log":
        os.system(f"tail -n {sys.argv[2] if len(sys.argv) > 2 else 30} {DIR / 'events.log'}")
    else:
        status()


if __name__ == "__main__":
    main()
