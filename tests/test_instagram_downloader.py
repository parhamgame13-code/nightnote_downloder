"""پارس صفحه‌ی embed اینستاگرام (fallback کاروسل وقتی API داخلی 401 می‌ده)."""
import json

from utils.instagram_downloader import _parse_embed_html


def _embed_html(media: dict) -> str:
    context = {"context": {"type": media.get("__typename")}, "gql_data": {"shortcode_media": media}}
    encoded = json.dumps(json.dumps(context))
    return f'<html><script>[{{"contextJSON":{encoded}}}]</script></html>'


def _photo_node(name: str) -> dict:
    return {
        "is_video": False,
        "display_url": f"https://cdn.example/{name}.jpg",
        "display_resources": [
            {"src": f"https://cdn.example/{name}-320.jpg", "config_width": 320, "config_height": 427},
            {"src": f"https://cdn.example/{name}-1170.jpg", "config_width": 1170, "config_height": 1560},
        ],
    }


def test_embed_sidecar_returns_all_items_full_size():
    media = {
        "__typename": "GraphSidecar",
        "shortcode": "Dg6-R2JIHqO",
        "is_video": False,
        "display_url": "https://cdn.example/first.jpg",
        "edge_media_to_caption": {"edges": [{"node": {"text": "کپشن"}}]},
        "edge_sidecar_to_children": {
            "edges": [{"node": _photo_node(f"p{i}")} for i in range(10)]
        },
    }
    post = _parse_embed_html(_embed_html(media), "Dg6-R2JIHqO")
    assert post is not None
    assert len(post.items) == 10
    assert all(item.type == "photo" for item in post.items)
    # بزرگ‌ترین display_resource، نه کراپ مربعی og:image
    assert post.items[0].url == "https://cdn.example/p0-1170.jpg"
    assert post.caption == "کپشن"


def test_embed_single_video_and_shortcode_mismatch():
    media = {
        "__typename": "GraphVideo",
        "shortcode": "abc123",
        "is_video": True,
        "video_url": "https://cdn.example/v.mp4",
        "display_url": "https://cdn.example/cover.jpg",
    }
    post = _parse_embed_html(_embed_html(media), "abc123")
    assert post is not None
    assert [(i.type, i.url) for i in post.items] == [("video", "https://cdn.example/v.mp4")]
    assert _parse_embed_html(_embed_html(media), "other") is None
    assert _parse_embed_html("<html>login wall</html>", "abc123") is None
