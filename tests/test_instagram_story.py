from utils.instagram_downloader import parse_story_url


def test_parse_story_url():
    assert parse_story_url(
        "https://www.instagram.com/stories/masoudtaghipur/40593338001418046860/?utm_source=ig_story_item_share"
    ) == ("masoudtaghipur", "40593338001418046860")


def test_parse_story_url_rejects_posts_and_other_hosts():
    assert parse_story_url("https://www.instagram.com/p/Dg6-R2JIHqO/") is None
    assert parse_story_url("https://example.com/stories/user/123") is None
    assert parse_story_url("") is None
