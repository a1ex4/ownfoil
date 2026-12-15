"""Where /login sends the browser: a path on this site, never another origin."""
import pytest

from capture.fixture import PASSWORDS

# label, the `next` value, where the browser is sent
DESTINATIONS = [
    ("missing", None, "/"),
    ("empty", "", "/"),
    ("root", "/", "/"),
    ("local path", "/admin/settings", "/admin/settings"),
    ("local path with a query", "/title/01?a=1&b=2", "/title/01?a=1&b=2"),
    ("absolute url", "https://evil.example/", "/"),
    ("scheme without slashes", "https:evil.example", "/"),
    ("script url", "javascript:alert(1)", "/"),
    ("protocol-relative", "//evil.example", "/"),
    ("three slashes", "///evil.example", "/"),
    ("slash backslash", "/\\evil.example", "/"),
    ("two backslashes", "\\\\evil.example", "/"),
    ("tab between slashes", "/\t/evil.example", "/"),
    ("leading space", " //evil.example", "/"),
    ("relative path", "evil", "/"),
    ("malformed host", "//[", "/"),
    ("line break", "/x\r\nY: z", "/"),
]

destinations = pytest.mark.parametrize("target, expected", [case[1:] for case in DESTINATIONS],
                                       ids=[case[0] for case in DESTINATIONS])


def login(client, password=PASSWORDS["admin"], **extra):
    return client.post("/login", data={"user": "admin", "password": password, **extra})


@destinations
def test_a_signed_in_user_is_only_sent_to_a_local_path(shop_app, target, expected):
    login(shop_app.client)

    response = shop_app.client.get("/login", query_string={"next": target} if target is not None else {})

    assert (response.status_code, response.headers["Location"]) == (302, expected)


@destinations
def test_a_login_is_only_sent_to_a_local_path(shop_app, target, expected):
    response = login(shop_app.client, **({"next": target} if target is not None else {}))

    assert (response.status_code, response.headers["Location"]) == (302, expected)
