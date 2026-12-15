import os

from utils.cookies_file import has_cookie, ytdlp_cookie_args


def _write(tmp_path, name, lines):
    p = tmp_path / name
    p.write_text("# Netscape HTTP Cookie File\n" + "\n".join(lines) + "\n")
    return str(p)


def _line(domain, cname, value="x"):
    return "\t".join([domain, "TRUE", "/", "TRUE", "9999999999", cname, value])


def test_has_cookie_sessionid(tmp_path):
    anon = _write(tmp_path, "instagram.txt", [_line(".instagram.com", "csrftoken")])
    full = _write(
        tmp_path,
        "cookies.txt",
        [_line(".instagram.com", "sessionid"), _line(".youtube.com", "PREF")],
    )
    assert not has_cookie(anon, "sessionid", "instagram.com")
    assert has_cookie(full, "sessionid", "instagram.com")
    assert not has_cookie(full, "sessionid", "youtube.com")
    assert not has_cookie(str(tmp_path / "nope.txt"), "sessionid")


def test_ytdlp_cookie_args_uses_copy(tmp_path):
    src = _write(tmp_path, "cookies.txt", [_line(".instagram.com", "sessionid")])
    args = ytdlp_cookie_args(src)
    assert args[0] == "--cookies"
    assert args[1] != src
    assert os.path.isfile(args[1])
    assert ytdlp_cookie_args(None) == []
    assert ytdlp_cookie_args(str(tmp_path / "missing.txt")) == []
