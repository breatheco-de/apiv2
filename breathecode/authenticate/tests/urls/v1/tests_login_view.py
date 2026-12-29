"""
Test cases for GET/POST /v1/auth/view/login (hosted HTML login).
"""

import base64
import html
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
from django.contrib.auth.hashers import make_password
from django.http import HttpResponseRedirect
from django.urls.base import reverse_lazy
from rest_framework import status

from breathecode.authenticate.actions import get_app_url

@pytest.fixture(autouse=True)
def setup(db, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APPLY_CAPTCHA", "FALSE")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_ENABLED", "FALSE")
    yield


def test_login_view__get__without_url(client):
    url = reverse_lazy("authenticate:login_view")
    response = client.get(url)

    assert response.status_code == status.HTTP_200_OK
    assert b"You must specify a &#x27;url&#x27;" in response.content or b"You must specify a 'url'" in response.content


def test_login_view__get__with_url(client):
    url = reverse_lazy("authenticate:login_view") + "?url=https://4geeks.com/callback"
    response = client.get(url)

    assert response.status_code == status.HTTP_200_OK
    assert b"cf-turnstile" not in response.content
    assert b'name="email"' in response.content
    assert b'name="password"' in response.content


@pytest.mark.parametrize(
    "callback",
    [
        "https://evil.com/callback",
        "https://4geeks.com.evil.com/callback",
        base64.b64encode(b"https://evil.com/callback").decode("utf-8"),
    ],
)
def test_login_view__get__with_url_not_allowed(client, callback):
    url = reverse_lazy("authenticate:login_view") + "?" + urlencode({"url": callback})
    response = client.get(url)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert b"The redirect url is not allowed" in response.content
    assert b'name="password"' not in response.content


def test_login_view__post__with_url_not_allowed__does_not_issue_token(client, database):
    password = "Pain!$%"
    user = {"email": "konan@naruto.io", "password": make_password(password)}
    user_invite = {"email": "konan@naruto.io", "status": "ACCEPTED", "is_email_validated": True}
    model = database.create(user=user, user_invite=user_invite)

    url = reverse_lazy("authenticate:login_view")
    response = client.post(
        url,
        {
            "email": model.user.email,
            "password": password,
            "url": base64.b64encode(b"https://evil.com/callback").decode("utf-8"),
        },
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert b"The redirect url is not allowed" in response.content
    assert database.list_of("authenticate.Token") == []


def test_login_view__post__with_encoded_url(client, database):
    password = "Pain!$%"
    user = {"email": "konan@naruto.io", "password": make_password(password)}
    user_invite = {"email": "konan@naruto.io", "status": "ACCEPTED", "is_email_validated": True}
    model = database.create(user=user, user_invite=user_invite)

    url = reverse_lazy("authenticate:login_view")
    response = client.post(
        url,
        {
            "email": model.user.email,
            "password": password,
            "url": base64.b64encode(b"https://app.4geeks.com/callback").decode("utf-8"),
        },
    )

    assert response.status_code == status.HTTP_302_FOUND
    assert response.url.startswith("https://app.4geeks.com/callback?")
    assert "token=" in response.url


def test_login_view__get__with_captcha_enabled(client, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APPLY_CAPTCHA", "TRUE")
    monkeypatch.setenv("CLOUDFLARE_TURNSTILE_SITE_KEY", "test-site-key")

    url = reverse_lazy("authenticate:login_view") + "?url=https://4geeks.com/callback"
    response = client.get(url)

    assert response.status_code == status.HTTP_200_OK
    assert b"cf-turnstile" in response.content
    assert b"test-site-key" in response.content
    assert b"challenges.cloudflare.com/turnstile/v0/api.js" in response.content


def test_login_view__post__success(client, database):
    password = "Pain!$%"
    user = {"email": "konan@naruto.io", "password": make_password(password)}
    user_invite = {"email": "konan@naruto.io", "status": "ACCEPTED", "is_email_validated": True}
    model = database.create(user=user, user_invite=user_invite)

    url = reverse_lazy("authenticate:login_view")
    response = client.post(
        url,
        {
            "email": model.user.email,
            "password": password,
            "url": "https://4geeks.com/callback",
        },
    )

    assert response.status_code == status.HTTP_302_FOUND
    assert isinstance(response, HttpResponseRedirect)
    assert response.url.startswith("https://4geeks.com/callback?")
    assert "token=" in response.url
    assert "attempt=1" in response.url


def test_login_view__post__bad_credentials(client, database):
    password = "Pain!$%"
    user = {"email": "konan@naruto.io", "password": make_password(password)}
    user_invite = {"email": "konan@naruto.io", "status": "ACCEPTED", "is_email_validated": True}
    model = database.create(user=user, user_invite=user_invite)

    url = reverse_lazy("authenticate:login_view")
    response = client.post(
        url,
        {
            "email": model.user.email,
            "password": "wrong-password",
            "url": "https://4geeks.com/callback",
        },
    )

    assert response.status_code == status.HTTP_200_OK
    assert b"Unable to log in with provided credentials." in response.content


@patch(
    "breathecode.authenticate.utils.login_protection.Turnstile.verify_token",
    MagicMock(side_effect=Exception("should not be called")),
)
def test_login_view__post__captcha_disabled_skips_turnstile(client, database):
    password = "Pain!$%"
    user = {"email": "konan@naruto.io", "password": make_password(password)}
    user_invite = {"email": "konan@naruto.io", "status": "ACCEPTED", "is_email_validated": True}
    model = database.create(user=user, user_invite=user_invite)

    url = reverse_lazy("authenticate:login_view")
    response = client.post(
        url,
        {
            "email": model.user.email,
            "password": password,
            "url": "https://4geeks.com/callback",
        },
    )

    assert response.status_code == status.HTTP_302_FOUND


def test_login_view__post__captcha_enabled_missing_token(client, database, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APPLY_CAPTCHA", "TRUE")
    monkeypatch.setenv("CLOUDFLARE_TURNSTILE_SECRET_KEY", "test-secret")

    password = "Pain!$%"
    user = {"email": "konan@naruto.io", "password": make_password(password)}
    user_invite = {"email": "konan@naruto.io", "status": "ACCEPTED", "is_email_validated": True}
    model = database.create(user=user, user_invite=user_invite)

    url = reverse_lazy("authenticate:login_view")
    response = client.post(
        url,
        {
            "email": model.user.email,
            "password": password,
            "url": "https://4geeks.com/callback",
        },
    )

    assert response.status_code == status.HTTP_200_OK
    assert b"Missing Turnstile token" in response.content or b"Turnstile" in response.content


def test_login_view__post__captcha_enabled_with_mocked_verify(client, database, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APPLY_CAPTCHA", "TRUE")
    monkeypatch.setenv("CLOUDFLARE_TURNSTILE_SECRET_KEY", "test-secret")

    password = "Pain!$%"
    user = {"email": "konan@naruto.io", "password": make_password(password)}
    user_invite = {"email": "konan@naruto.io", "status": "ACCEPTED", "is_email_validated": True}
    model = database.create(user=user, user_invite=user_invite)

    with patch(
        "breathecode.authenticate.utils.login_protection.Turnstile.verify_token",
        MagicMock(return_value={"success": True}),
    ) as mock_verify:
        url = reverse_lazy("authenticate:login_view")
        response = client.post(
            url,
            {
                "email": model.user.email,
                "password": password,
                "url": "https://4geeks.com/callback",
                "cf-turnstile-response": "fake-token",
            },
        )

        mock_verify.assert_called_once()
        assert response.status_code == status.HTTP_302_FOUND
        assert "token=" in response.url


def test_login_view__post__rate_limited(client, database, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LOGIN_RATE_LIMIT_ENABLED", "TRUE")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "900")

    password = "Pain!$%"
    user = {"email": "konan@naruto.io", "password": make_password(password)}
    user_invite = {"email": "konan@naruto.io", "status": "ACCEPTED", "is_email_validated": True}
    model = database.create(user=user, user_invite=user_invite)

    url = reverse_lazy("authenticate:login_view")
    payload = {
        "email": model.user.email,
        "password": "wrong-password",
        "url": "https://4geeks.com/callback",
    }

    assert client.post(url, payload).status_code == status.HTTP_200_OK
    assert client.post(url, payload).status_code == status.HTTP_200_OK

    response = client.post(url, payload)
    assert response.status_code == status.HTTP_200_OK
    assert b"Too many login attempts" in response.content


def _signup_href_from_response(content: bytes) -> str:
    marker = b'href="'
    signup_label = b">Sign up</a>"
    label_idx = content.find(signup_label)
    assert label_idx != -1

    href_start = content.rfind(marker, 0, label_idx)
    assert href_start != -1
    href_start += len(marker)
    href_end = content.find(b'"', href_start)
    assert href_end != -1
    return html.unescape(content[href_start:href_end].decode("utf-8"))


def test_login_view__get__signup_link_default_plan(client):
    callback = "https://roleplay.4geeks.com/"
    url = reverse_lazy("authenticate:login_view") + "?" + urlencode({"url": callback})
    response = client.get(url)

    assert response.status_code == status.HTTP_200_OK
    assert b"Don't have an account?" in response.content

    signup_href = _signup_href_from_response(response.content)
    parsed = urlparse(signup_href)
    query = parse_qs(parsed.query)

    assert signup_href.startswith(f"{get_app_url()}/checkout?")
    assert query["plan"] == ["4geeks-basic-subscription"]
    assert query["callback"] == [callback]


def test_login_view__get__signup_link_custom_plan(client):
    callback = "https://roleplay.4geeks.com/"
    plan = "custom-plan"
    url = reverse_lazy("authenticate:login_view") + "?" + urlencode({"url": callback, "plan": plan})
    response = client.get(url)

    assert response.status_code == status.HTTP_200_OK

    signup_href = _signup_href_from_response(response.content)
    query = parse_qs(urlparse(signup_href).query)

    assert signup_href.startswith(f"{get_app_url()}/checkout?")
    assert query["plan"] == [plan]
    assert query["callback"] == [callback]
