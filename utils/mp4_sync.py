"""
علامت‌زدنِ I-frameهای open-GOP (اسلایس I غیر IDR) به‌عنوان sync sample تو جدول stss
یه MP4 معمولی (progressive) - فقط بازنویسی moov، بدون re-encode.

چرا: پورن‌هاب و خیلی از سایت‌ها هر ~۱۰ ثانیه یه IDR دارن ولی هر ~۳ ثانیه یه I-frame
«open-GOP». muxer فقط IDRها رو تو stss می‌ذاره، پس پلیر استریم تلگرام برای هر seek تا
۱۰ ثانیه عقب می‌ره و از اول دیکود می‌کنه → پرش/گیر. وقتی I-frameها هم sync باشن،
seek به نزدیک‌ترین I-frame (هر ~۳ ثانیه) می‌ره؛ تست واقعی رو گوشی: مثل re-encode کامل.

ایمنی:
- فقط moov عوض می‌شه؛ mdat بایت‌به‌بایت کپی می‌شه (فایل >4GB هم: offsetها 64 بیتی).
- اگه moov قبل از mdat ـه (+faststart) همه‌ی chunk offsetهای همه‌ی trakها (stco/co64)
  به اندازه‌ی بزرگ‌شدنِ moov جابه‌جا می‌شن؛ اگه stco از 2^32 رد بشه به co64 تبدیل می‌شه.
- edit list (edts/elst) دست نمی‌خوره؛ stss بر اساس شماره‌ی sample ـه نه زمان.
- فقط H.264 (avc1/avc3). fragmented (moof) یا چیز ناشناخته → None (دست نمی‌زنیم).
- idempotent: اجرای دوباره چیزی اضافه نمی‌کنه (changed=False).
"""
from __future__ import annotations

import logging
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf", b"mvex"}
_AVC_ENTRIES = (b"avc1", b"avc3")
_MAX_MOOV = 512 << 20


class _Box:
    __slots__ = ("type", "body", "kids")

    def __init__(self, typ: bytes, body: Optional[bytes], kids: Optional[list]):
        self.type = typ
        self.body = body
        self.kids = kids

    def find(self, typ: bytes) -> Optional["_Box"]:
        return next((k for k in (self.kids or []) if k.type == typ), None)

    def path(self, *types: bytes) -> Optional["_Box"]:
        b: Optional[_Box] = self
        for t in types:
            b = b.find(t) if b is not None else None
        return b

    def replace(self, old: "_Box", new: "_Box") -> None:
        self.kids[self.kids.index(old)] = new


def _parse(buf: bytes, start: int, end: int) -> list[_Box]:
    out = []
    pos = start
    while pos + 8 <= end:
        size, typ = struct.unpack_from(">I4s", buf, pos)
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                raise ValueError("truncated largesize")
            size = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            raise ValueError(f"bad box {typ!r} at {pos}")
        if typ in _CONTAINERS:
            out.append(_Box(typ, None, _parse(buf, pos + hdr, pos + size)))
        else:
            out.append(_Box(typ, bytes(buf[pos + hdr:pos + size]), None))
        pos += size
    if pos != end and end - pos >= 8:
        raise ValueError("trailing garbage in container")
    return out


def _ser(boxes: list[_Box]) -> bytes:
    out = bytearray()
    for b in boxes:
        payload = _ser(b.kids) if b.kids is not None else b.body
        size = 8 + len(payload)
        if size >= 1 << 32:
            out += struct.pack(">I4sQ", 1, b.type, size + 8) + payload
        else:
            out += struct.pack(">I4s", size, b.type) + payload
    return bytes(out)


def top_level_boxes(f, fsize: int):
    """(offset, size, type, header_len) برای هر باکس سطح‌بالا؛ 64-bit safe."""
    pos = 0
    while pos + 8 <= fsize:
        f.seek(pos)
        hdr = f.read(16)
        s, t = struct.unpack(">I4s", hdr[:8])
        h = 8
        if s == 1:
            if len(hdr) < 16:
                return
            s = struct.unpack(">Q", hdr[8:16])[0]
            h = 16
        elif s == 0:
            s = fsize - pos
        if s < h or pos + s > fsize:
            raise ValueError(f"bad top-level box {t!r} at {pos}")
        yield pos, s, t, h
        pos += s


# ---------- H.264 ----------

def _rbsp(data: bytes) -> bytes:
    """حذف emulation-prevention (00 00 03)."""
    return data.replace(b"\x00\x00\x03", b"\x00\x00")


class _Bits:
    def __init__(self, data: bytes):
        self.v = int.from_bytes(data, "big") if data else 0
        self.n = len(data) * 8
        self.i = 0

    def bit(self) -> int:
        if self.i >= self.n:
            raise ValueError("eof")
        b = (self.v >> (self.n - 1 - self.i)) & 1
        self.i += 1
        return b

    def ue(self) -> int:
        z = 0
        while self.bit() == 0:
            z += 1
            if z > 31:
                raise ValueError("bad ue")
        val = 0
        for _ in range(z):
            val = (val << 1) | self.bit()
        return (1 << z) - 1 + val


def slice_type_of(nal: bytes) -> Optional[int]:
    """slice_type (0..9) یه NAL اسلایس H.264 (بدون بایت‌های length)."""
    try:
        b = _Bits(_rbsp(nal[1:24]))
        b.ue()            # first_mb_in_slice
        return b.ue()     # slice_type
    except ValueError:
        return None


def _avc_nal_len_size(stsd_body: bytes) -> Optional[int]:
    # stsd: ver/flags(4) count(4) entry: size(4) type(4) ...
    if len(stsd_body) < 16 or stsd_body[12:16] not in _AVC_ENTRIES:
        return None
    i = stsd_body.find(b"avcC", 16)
    if i < 0 or i + 9 > len(stsd_body):
        return None
    return (stsd_body[i + 8] & 3) + 1


def _sample_is_intra(f, off: int, size: int, nlen: int) -> bool:
    """همه‌ی اسلایس‌های این sample از نوع I/SI باشن (IDR=5 هم I حساب می‌شه)."""
    p = 0
    saw_slice = False
    while p + nlen < size:
        f.seek(off + p)
        head = f.read(nlen + 24)
        if len(head) < nlen + 1:
            break
        ln = int.from_bytes(head[:nlen], "big")
        if ln == 0 or p + nlen + ln > size:
            return False
        t = head[nlen] & 0x1F
        if t == 5:
            saw_slice = True
        elif t == 1 or t == 2:
            st = slice_type_of(head[nlen:nlen + min(ln, 24)])
            if st is None or st % 5 not in (2, 4):
                return False
            saw_slice = True
        elif t in (20, 21):
            return False      # SVC/MVC: دست نمی‌زنیم
        p += nlen + ln
    return saw_slice


# ---------- sample tables ----------

def _u32s(body: bytes, off: int, n: int) -> list[int]:
    return list(struct.unpack_from(f">{n}I", body, off)) if n else []


def _chunk_offsets(stbl: _Box) -> tuple[Optional[_Box], list[int]]:
    co = stbl.find(b"stco") or stbl.find(b"co64")
    if co is None:
        return None, []
    n = struct.unpack_from(">I", co.body, 4)[0]
    if co.type == b"stco":
        return co, _u32s(co.body, 8, n)
    return co, list(struct.unpack_from(f">{n}Q", co.body, 8)) if n else []


def _sample_sizes(stbl: _Box) -> Optional[list[int]]:
    stsz = stbl.find(b"stsz")
    if stsz is None:
        return None
    fixed, cnt = struct.unpack_from(">II", stsz.body, 4)
    return [fixed] * cnt if fixed else _u32s(stsz.body, 12, cnt)


def _sample_offsets(stbl: _Box, sizes: list[int]) -> Optional[list[int]]:
    _, offs = _chunk_offsets(stbl)
    stsc = stbl.find(b"stsc")
    if not offs or stsc is None:
        return None
    n = struct.unpack_from(">I", stsc.body, 4)[0]
    ents = [struct.unpack_from(">III", stsc.body, 8 + 12 * i) for i in range(n)]
    if not ents:
        return None
    out: list[int] = []
    si = 0
    ei = 0
    for ci, off in enumerate(offs, start=1):
        while ei + 1 < len(ents) and ents[ei + 1][0] <= ci:
            ei += 1
        for _ in range(ents[ei][1]):
            if si >= len(sizes):
                break
            out.append(off)
            off += sizes[si]
            si += 1
    return out if len(out) == len(sizes) else None


def _decode_times(stbl: _Box, count: int) -> list[int]:
    stts = stbl.find(b"stts")
    out: list[int] = []
    if stts is None:
        return out
    n = struct.unpack_from(">I", stts.body, 4)[0]
    t = 0
    for i in range(n):
        c, d = struct.unpack_from(">II", stts.body, 8 + 8 * i)
        for _ in range(c):
            if len(out) >= count:
                return out
            out.append(t)
            t += d
    return out


def _max_gap_seconds(sync: list[int], dts: list[int], timescale: int) -> Optional[float]:
    if not dts or not sync or not timescale:
        return None
    pts = [dts[s - 1] for s in sync if 0 < s <= len(dts)]
    pts.append(dts[-1])
    return max((b - a for a, b in zip(pts, pts[1:])), default=0) / timescale


@dataclass
class SyncResult:
    changed: bool
    old_sync: int = 0
    new_sync: int = 0
    max_gap_before: Optional[float] = None
    max_gap_after: Optional[float] = None
    tracks: list = field(default_factory=list)


def _set_offsets(stbl: _Box, delta: int) -> None:
    co, offs = _chunk_offsets(stbl)
    if co is None:
        return
    vals = [v + delta for v in offs]
    if co.type == b"stco" and vals and max(vals) >= 1 << 32:
        stbl.replace(co, _Box(b"co64", co.body[:4] + struct.pack(">I", len(vals)) + struct.pack(f">{len(vals)}Q", *vals), None))
    elif co.type == b"stco":
        co.body = co.body[:8] + struct.pack(f">{len(vals)}I", *vals)
    else:
        co.body = co.body[:8] + struct.pack(f">{len(vals)}Q", *vals)


def mark_intra_sync_samples(src, dst, min_gap_seconds: float = 0.0) -> Optional[SyncResult]:
    """
    I-frameهای غیر IDR ویدیو(ها) رو به stss اضافه می‌کنه و نتیجه رو تو dst می‌نویسه.
    None یعنی فایل پشتیبانی نمی‌شه (dst ساخته نمی‌شه). changed=False یعنی چیزی برای
    اضافه کردن نبود (dst ساخته نمی‌شه). min_gap_seconds: فقط اگه بیشترین فاصله‌ی sync
    فعلی بیشتر از این باشه کار می‌کنه.
    """
    src = Path(src)
    fsize = src.stat().st_size
    with open(src, "rb") as f:
        tops = list(top_level_boxes(f, fsize))
        moovs = [x for x in tops if x[2] == b"moov"]
        mdats = [x for x in tops if x[2] == b"mdat"]
        if len(moovs) != 1 or not mdats or any(x[2] in (b"moof", b"mfra", b"sidx") for x in tops):
            return None
        mpos, msize, _, mh = moovs[0]
        if msize > _MAX_MOOV:
            return None
        f.seek(mpos + mh)
        mv = _Box(b"moov", None, _parse(f.read(msize - mh), 0, msize - mh))
        if mv.find(b"mvex") is not None:
            return None

        res = SyncResult(changed=False)
        for trak in (k for k in mv.kids if k.type == b"trak"):
            hdlr = trak.path(b"mdia", b"hdlr")
            if hdlr is None or hdlr.body[8:12] != b"vide":
                continue
            stbl = trak.path(b"mdia", b"minf", b"stbl")
            mdhd = trak.path(b"mdia", b"mdhd")
            if stbl is None or mdhd is None:
                continue
            stss = stbl.find(b"stss")
            stsd = stbl.find(b"stsd")
            if stss is None or stsd is None:
                continue          # بدون stss یعنی همه‌ی sampleها sync ـن
            nlen = _avc_nal_len_size(stsd.body)
            if nlen is None:
                continue
            ts = struct.unpack_from(">I", mdhd.body, 20 if mdhd.body[0] == 1 else 12)[0]
            sizes = _sample_sizes(stbl)
            if not sizes:
                continue
            offs = _sample_offsets(stbl, sizes)
            if offs is None:
                continue
            n = struct.unpack_from(">I", stss.body, 4)[0]
            old = sorted(set(_u32s(stss.body, 8, n)))
            dts = _decode_times(stbl, len(sizes))
            gap0 = _max_gap_seconds(old, dts, ts)
            info = {"samples": len(sizes), "old": len(old), "new": len(old), "gap_before": gap0, "gap_after": gap0}
            res.tracks.append(info)
            if gap0 is not None and gap0 <= min_gap_seconds:
                continue
            olds = set(old)
            intra = {i for i, (o, s) in enumerate(zip(offs, sizes), start=1)
                     if i not in olds and s > nlen and o + s <= fsize and _sample_is_intra(f, o, s, nlen)}
            if not intra:
                continue
            new = sorted(olds | intra)
            stss.body = stss.body[:4] + struct.pack(">I", len(new)) + struct.pack(f">{len(new)}I", *new)
            info["new"] = len(new)
            info["gap_after"] = _max_gap_seconds(new, dts, ts)
            res.changed = True

        res.old_sync = sum(t["old"] for t in res.tracks)
        res.new_sync = sum(t["new"] for t in res.tracks)
        gb = [t["gap_before"] for t in res.tracks if t["gap_before"] is not None]
        ga = [t["gap_after"] for t in res.tracks if t["gap_after"] is not None]
        res.max_gap_before = max(gb) if gb else None
        res.max_gap_after = max(ga) if ga else None
        if not res.changed:
            return res

        moov_first = mpos < min(x[0] for x in mdats)
        traks = [k for k in mv.kids if k.type == b"trak"]
        new_moov = _ser([mv])
        if moov_first:
            # chunk offsetها (همه‌ی trakها) به اندازه‌ی تغییرِ moov جابه‌جا؛ تبدیل stco→co64
            # خودش moov رو بزرگ‌تر می‌کنه، پس تا ثابت شدن تکرار.
            applied = 0
            for _ in range(4):
                delta = len(new_moov) - msize
                if delta == applied:
                    break
                for t in traks:
                    st = t.path(b"mdia", b"minf", b"stbl")
                    if st is not None:
                        _set_offsets(st, delta - applied)
                applied = delta
                new_moov = _ser([mv])
            else:
                return None
            if len(new_moov) - msize != applied:
                return None

        tmp = Path(str(dst) + ".part")
        try:
            with open(tmp, "wb") as o:
                for pos, s, t, _h in tops:
                    if t == b"moov":
                        o.write(new_moov)
                        continue
                    f.seek(pos)
                    rem = s
                    while rem:
                        chunk = f.read(min(rem, 8 << 20))
                        if not chunk:
                            raise IOError("short read")
                        o.write(chunk)
                        rem -= len(chunk)
            os.replace(tmp, dst)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
    return res
