"""open-GOP I-frame → stss (بدون re-encode): درستی، co64، idempotent، no-op برای GOP کوتاه."""
import hashlib
import shutil
import struct
import subprocess

import pytest

from utils import mp4_sync
from utils.mp4_sync import _Box, _parse, _ser, _set_offsets, mark_intra_sync_samples, slice_type_of, top_level_boxes
from utils.video_prep import mp4_layout, prepare_for_telegram, video_timing

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg لازمه")


# ---------- helpers ----------

def _open_gop(path, secs=12, keyint=72, faststart=True):
    """x264 open-GOP: IDR فقط اول، بقیه‌ی keyframeها I غیر IDR (هر ۳ ثانیه)."""
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24",
           "-f", "lavfi", "-i", "sine=sample_rate=44100", "-t", str(secs),
           "-c:v", "libx264", "-preset", "veryfast", "-bf", "3",
           "-x264-params", f"open-gop=1:keyint={keyint}:min-keyint={keyint}:scenecut=0",
           "-c:a", "aac"]
    if faststart:
        cmd += ["-movflags", "+faststart"]
    subprocess.run(cmd + [str(path)], check=True)
    return path


def _rewrite_moov(src, dst, fn):
    """moov رو با fn(moov_box) عوض می‌کنه و offsetها رو (اگه moov اول باشه) درست می‌کنه."""
    data = open(src, "rb").read()
    import io
    tops = list(top_level_boxes(io.BytesIO(data), len(data)))
    pos, size, _, h = next(x for x in tops if x[2] == b"moov")
    mv = _Box(b"moov", None, _parse(data[pos + h:pos + size], 0, size - h))
    fn(mv)
    first_mdat = min(x[0] for x in tops if x[2] == b"mdat")
    new = _ser([mv])
    if pos < first_mdat:
        delta = len(new) - size
        for t in (k for k in mv.kids if k.type == b"trak"):
            _set_offsets(t.path(b"mdia", b"minf", b"stbl"), delta)
        new = _ser([mv])
        assert len(new) - size == delta
    with open(dst, "wb") as o:
        for p, s, t, _h in tops:
            o.write(new if t == b"moov" else data[p:p + s])
    return dst


def _video_stbl(mv):
    for t in (k for k in mv.kids if k.type == b"trak"):
        if t.path(b"mdia", b"hdlr").body[8:12] == b"vide":
            return t.path(b"mdia", b"minf", b"stbl")


def _keep_only_first_sync(mv):
    stss = _video_stbl(mv).find(b"stss")
    stss.body = stss.body[:4] + struct.pack(">II", 1, 1)


def _to_co64(mv):
    for t in (k for k in mv.kids if k.type == b"trak"):
        st = t.path(b"mdia", b"minf", b"stbl")
        co = st.find(b"stco")
        n = struct.unpack_from(">I", co.body, 4)[0]
        vals = struct.unpack_from(f">{n}I", co.body, 8)
        st.replace(co, _Box(b"co64", co.body[:8] + struct.pack(f">{n}Q", *vals), None))


def _stss(path):
    data = open(path, "rb").read()
    import io
    pos, size, _, h = next(x for x in top_level_boxes(io.BytesIO(data), len(data)) if x[2] == b"moov")
    mv = _Box(b"moov", None, _parse(data[pos + h:pos + size], 0, size - h))
    st = _video_stbl(mv)
    b = st.find(b"stss").body
    n = struct.unpack_from(">I", b, 4)[0]
    return list(struct.unpack_from(f">{n}I", b, 8)), ("co64" if st.find(b"co64") else "stco")


def _framemd5(path):
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0", "-f", "framemd5", "-"],
                       capture_output=True, check=True)
    return hashlib.sha256(b"\n".join(x for x in r.stdout.splitlines() if not x.startswith(b"#"))).hexdigest()


def _decode_errors(path):
    r = subprocess.run(["ffmpeg", "-v", "error", "-err_detect", "explode", "-i", str(path), "-f", "null", "-"],
                       capture_output=True)
    return r.returncode, r.stderr


# ---------- pure unit ----------

def test_slice_type_parser():
    # first_mb=0 → '1', slice_type=7 (I) → ue(7)='0001000' ; bits: 1 0001000 + pad
    nal = bytes([0x21, 0b10001000, 0x00, 0x80])
    assert slice_type_of(nal) == 7
    # slice_type=0 (P) → '1' ; bits: 1 1 ...
    assert slice_type_of(bytes([0x41, 0b11000000])) == 0
    # emulation prevention removed before parsing: first_mb=big zero-prefixed run
    assert slice_type_of(bytes([0x01])) is None


def test_set_offsets_promotes_stco_to_co64_on_overflow():
    vals = [100, (1 << 32) - 10]
    stco = _Box(b"stco", b"\x00\x00\x00\x00" + struct.pack(">I", 2) + struct.pack(">2I", *vals), None)
    stbl = _Box(b"stbl", None, [stco])
    _set_offsets(stbl, 64)
    co = stbl.find(b"co64")
    assert co is not None and stbl.find(b"stco") is None
    assert list(struct.unpack_from(">2Q", co.body, 8)) == [164, (1 << 32) + 54]


# ---------- real files ----------

@needs_ffmpeg
@pytest.mark.parametrize("faststart,co64", [(True, False), (True, True), (False, False), (False, True)])
def test_marks_open_gop_iframes_lossless(tmp_path, faststart, co64):
    src = _open_gop(tmp_path / "src.mp4", faststart=faststart)
    full, _ = _stss(src)
    assert len(full) == 4      # ffmpeg/x264 همه رو sync زده؛ مثل پورن‌هاب فقط IDR رو نگه می‌داریم
    bad = _rewrite_moov(src, tmp_path / "bad.mp4", lambda mv: (_keep_only_first_sync(mv), co64 and _to_co64(mv)))
    assert _stss(bad) == ([1], "co64" if co64 else "stco")

    out = tmp_path / "out.mp4"
    res = mark_intra_sync_samples(bad, out)
    assert res and res.changed and res.old_sync == 1 and res.new_sync == 4
    assert res.max_gap_before > 10 and res.max_gap_after <= 3.1
    assert _stss(out) == (full, "co64" if co64 else "stco")
    assert mp4_layout(out)["moov_first"] == faststart
    assert video_timing(out).max_keyframe_interval <= 3.1
    # همون فریم‌ها (ویدیو + صدا) بایت‌به‌بایت؛ یعنی offsetهای هر دو track درست جابه‌جا شدن
    assert _framemd5(out) == _framemd5(src)
    rc, err = _decode_errors(out)
    assert rc == 0 and not err

    # idempotent
    again = mark_intra_sync_samples(out, tmp_path / "again.mp4")
    assert again is not None and not again.changed and again.new_sync == 4
    assert not (tmp_path / "again.mp4").exists()


@needs_ffmpeg
def test_noop_when_gop_already_short(tmp_path):
    src = _open_gop(tmp_path / "s.mp4", secs=6, keyint=48)
    res = mark_intra_sync_samples(src, tmp_path / "o.mp4", min_gap_seconds=4.0)
    assert res is not None and not res.changed
    assert not (tmp_path / "o.mp4").exists()


@needs_ffmpeg
def test_fragmented_is_unsupported(tmp_path):
    src = _open_gop(tmp_path / "f.mp4", secs=4, faststart=False)
    frag = tmp_path / "frag.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-c", "copy", "-movflags",
                    "frag_keyframe+empty_moov", str(frag)], check=True)
    assert mark_intra_sync_samples(frag, tmp_path / "o.mp4") is None


@needs_ffmpeg
def test_prepare_for_telegram_marks_instead_of_reencoding(tmp_path, monkeypatch):
    src = _open_gop(tmp_path / "s.mp4")
    bad = _rewrite_moov(src, tmp_path / "v.mp4", _keep_only_first_sync)
    src.unlink()
    called = []
    monkeypatch.setattr("utils.video_prep._ffmpeg_regop", lambda *a, **k: called.append(1) or False)
    out, info = prepare_for_telegram(bad, regop_budget=1000)
    assert not called                                  # بدون re-encode
    assert len(_stss(out)[0]) == 4
    assert video_timing(out).max_keyframe_interval <= 3.1
    assert mp4_layout(out)["moov_first"] and info.duration == 12
    # اجرای دوباره هیچ تغییری نمی‌ده
    h = hashlib.sha256(out.read_bytes()).hexdigest()
    out2, _ = prepare_for_telegram(out, regop_budget=1000)
    assert hashlib.sha256(out2.read_bytes()).hexdigest() == h


@needs_ffmpeg
def test_marking_failure_keeps_original(tmp_path, monkeypatch):
    src = _open_gop(tmp_path / "s.mp4")
    bad = _rewrite_moov(src, tmp_path / "v.mp4", _keep_only_first_sync)
    h = hashlib.sha256(bad.read_bytes()).hexdigest()

    def boom(*a, **k):
        raise ValueError("x")

    monkeypatch.setattr(mp4_sync, "mark_intra_sync_samples", boom)
    out, _ = prepare_for_telegram(bad, regop_budget=0)
    assert hashlib.sha256(out.read_bytes()).hexdigest() == h
    assert not list(tmp_path.glob("*.tmp.mp4"))
