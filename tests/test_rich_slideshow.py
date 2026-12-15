"""تست‌های utils/rich_slideshow.py - ساخت Rich Message اسلایدی کاروسل."""

from utils.rich_slideshow import build_slideshow_rich_message


def _items(tmp_path, types):
    out = []
    for i, t in enumerate(types):
        p = tmp_path / f"{i}.{'mp4' if t == 'video' else 'jpg'}"
        p.write_bytes(b"x")
        out.append((t, p))
    return out


def test_ten_photos_slideshow(tmp_path):
    msg = build_slideshow_rich_message(
        "بدون عنوان", "\nchaxlyric on December 13, 2026\n",
        _items(tmp_path, ["photo"] * 10),
    )
    assert msg is not None
    assert msg.is_rtl is True
    assert "<tg-slideshow>" in msg.html
    assert msg.html.count('<img src="tg://photo?id=m') == 10
    assert "اسلایدشو — 10 عکس" in msg.html
    assert "chaxlyric on December 13, 2026" in msg.html
    assert "🔗 instagram" in msg.html
    assert len(msg.media) == 10
    assert [m.id for m in msg.media] == [f"m{i}" for i in range(10)]


def test_mixed_video_and_photo(tmp_path):
    msg = build_slideshow_rich_message(
        "عنوان", "", _items(tmp_path, ["photo", "video", "photo"]),
    )
    assert '<video src="tg://video?id=m1"></video>' in msg.html
    assert "اسلایدشو — 3 آیتم" in msg.html
    assert msg.media[1].media.type == "video"


def test_empty_returns_none():
    assert build_slideshow_rich_message("عنوان", "", []) is None
