"""گروه: بات فقط به لینک قابل دانلود واقعی جواب می‌ده؛ اطلاعیه و لینک
بی‌ربط (بله، دعوت تلگرام، سایت دانشگاه، پروفایل) نادیده گرفته می‌شن."""
from utils.link_detector import LinkDetector


def test_bale_channel_ignored():
    text = "«ریاضیات گسسته»\n🆔 شناسه:\nhttps://ble.ir/riyazigosaste"
    assert LinkDetector.find_group_download_url(text) is None


def test_university_announcement_ignored():
    text = (
        "⭕️ اطلاعیه دانشگاه آزاد\n"
        "🔎 گروه جامع دانشجویان: https://t.me/+xHINMGC7OSRhNzQ0\n"
        "❤️ https://wtiau.amooda.com\n"
        "❤️ t.me/wtiau_ac\n"
        "🧐 instagram.com/wtiau_ac"
    )
    assert LinkDetector.find_group_download_url(text) is None


def test_instagram_profile_ignored_but_post_kept():
    assert LinkDetector.find_group_download_url("https://instagram.com/wtiau_ac") is None
    post = "https://www.instagram.com/p/Dg6-R2JIHqO/"
    assert LinkDetector.find_group_download_url(f"ببین {post}") == post
    reel = "https://www.instagram.com/reel/ABC123/"
    assert LinkDetector.find_group_download_url(reel) == reel


def test_supported_links_kept():
    for url in [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC",
        "https://open.spotify.com/album/1ATL5GLyefJaxhQzSPVrLX",
        "https://soundcloud.com/artist/track-name",
        "https://www.tiktok.com/@user/video/7291234567890",
        "https://x.com/user/status/1234567890",
        "https://example.com/file.mp4",
        "https://example.com/app.apk",
    ]:
        assert LinkDetector.find_group_download_url(url) == url, url


def test_profile_and_home_pages_ignored():
    for url in [
        "https://www.youtube.com/@somechannel",
        "https://soundcloud.com/artist",
        "https://x.com/someuser",
        "https://www.aparat.com/somechannel",
    ]:
        assert LinkDetector.find_group_download_url(url) is None, url


def test_mixed_message_picks_downloadable():
    text = "اطلاعیه https://ble.ir/riyazigosaste و این آهنگ https://open.spotify.com/track/ABC123"
    assert LinkDetector.find_group_download_url(text) == "https://open.spotify.com/track/ABC123"
