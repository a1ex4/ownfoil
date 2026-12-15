"""Where /login sends the browser: a path on this site, never another origin."""
import html
import re

import pytest

from capture.fixture import PASSWORDS, WRONG_PASSWORD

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


def form_next(response):
    """The `next` value the rendered login form would post back."""
    return html.unescape(re.search(r'name="next" value="([^"]*)"', response.text).group(1))


@pytest.mark.parametrize("wrong_attempts", [0, 1, 2])
def test_login_returns_to_the_requested_page(shop_app, wrong_attempts):
    """A mistyped password must not lose the page either."""
    client, page = shop_app.client, "/title/0100000000010000?a=1&b=2"

    form = client.get(page, follow_redirects=True)
    for _ in range(wrong_attempts):
        form = client.post("/login", follow_redirects=True, data={
            "user": "admin", "password": WRONG_PASSWORD, "next": form_next(form)})

    assert login(client, next=form_next(form)).headers["Location"] == page


def test_the_form_never_carries_an_external_url(shop_app):
    response = shop_app.client.get("/login", query_string={"next": "https://evil.example/"})

    assert form_next(response) == "/"


@pytest.mark.parametrize("signed_in", [True, False])
def test_logout_leads_home_signed_out(shop_app, signed_in):
    """Signed out, it must not become the page to return to after logging in."""
    if signed_in:
        login(shop_app.client)

    assert shop_app.client.get("/logout").headers["Location"] == "/"
    assert "/login" in shop_app.client.get("/admin/settings").headers["Location"]
