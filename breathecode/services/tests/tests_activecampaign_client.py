from unittest.mock import patch

import pytest
import requests

from breathecode.services.activecampaign import ACOldClient


def get_error(status_code, body=b"", reason=""):
    response = requests.Response()
    response.status_code = status_code
    response._content = body
    response.encoding = "utf-8"
    response.reason = reason

    client = ACOldClient("https://example.api-us1.com", "fake-key")
    with patch("requests.request", return_value=response):
        with pytest.raises(Exception) as exc:
            client.contacts.create_contact({"email": "lead@example.com"})

    return str(exc.value)


@pytest.mark.parametrize(
    "status_code, body, reason, expected",
    [
        (429, b"", "Too Many Requests", "(HTTP 429): Too Many Requests"),
        (503, b"  ", "", "(HTTP 503): empty response"),
        (500, b"Server error", "Internal Server Error", "(HTTP 500): Server error"),
        (403, b'{"result_message": "Forbidden key"}', "Forbidden", "(HTTP 403): Forbidden key"),
        (422, b'{"errors": []}', "Unprocessable Entity", '(HTTP 422): {"errors": []}'),
    ],
)
def test_error_includes_status_code(status_code, body, reason, expected):
    assert get_error(status_code, body, reason) == f"Error when saving contact on AC {expected}"


def test_error_fits_in_storage_status_text():
    error = get_error(502, b"x" * 1000, "Bad Gateway")

    assert error.startswith("Error when saving contact on AC (HTTP 502): ")
    assert len(error) == 250
