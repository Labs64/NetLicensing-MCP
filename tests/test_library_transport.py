"""The transport is ``netlicensing-client``; these pin the behaviour the server relies on."""

import json

import httpx
import pytest

from netlicensing_mcp import client, server
from netlicensing_mcp.errors import error_hint


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.delenv("NETLICENSING_ALLOW_DEMO", raising=False)
    token = client.api_key_ctx.set("tenant-key-1234")
    yield
    client.api_key_ctx.reset(token)


def _ok(**extra) -> httpx.Response:
    return httpx.Response(200, json={"infos": None, "items": None}, **extra)


async def test_requests_are_sent_by_the_client_library(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _ok(headers={"Set-Cookie": "JSESSIONID=abc; Path=/"})

    monkeypatch.setattr(
        client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    await client.nl_get("/product")
    client.api_key_ctx.set("tenant-key-5678")
    await client.nl_get("/product")

    assert seen[0].headers["User-Agent"].startswith("NetLicensing/Python")
    assert seen[0].headers["Authorization"] != seen[1].headers["Authorization"]
    assert "Cookie" not in seen[1].headers  # one tenant's session never reaches another


@pytest.mark.parametrize("method", ["get", "post", "delete"])
async def test_each_call_is_attempted_once(method, fake_http):
    mock = getattr(fake_http, method)
    mock.side_effect = httpx.ConnectError("refused")
    with pytest.raises(client.NetLicensingError) as exc:
        await getattr(client, f"nl_{method}")("/product")
    assert exc.value.status_code == 502
    assert isinstance(exc.value.__cause__, httpx.ConnectError)
    assert mock.await_count == 1


async def test_error_info_on_a_success_status_is_an_error(fake_http):
    fake_http.get.return_value = httpx.Response(
        200, json={"infos": {"info": [{"id": "Boom", "type": "ERROR", "value": "broken"}]}}
    )
    with pytest.raises(client.NetLicensingError) as exc:
        await client.nl_get("/product")
    assert (exc.value.detail, exc.value.info_ids) == ("broken", ("Boom",))


async def test_envelope_error_without_description_does_not_dump_the_body(fake_http):
    fake_http.get.return_value = httpx.Response(400, json={"infos": None, "items": None})
    with pytest.raises(client.NetLicensingError) as exc:
        await client.nl_get("/product")
    assert exc.value.detail == "NetLicensing returned HTTP 400 without a description."


async def test_retry_after_date_becomes_seconds(fake_http):
    fake_http.get.return_value = httpx.Response(
        429, text="busy", headers={"Retry-After": "Wed, 21 Oct 2099 07:28:00 GMT"}
    )
    with pytest.raises(client.NetLicensingError) as exc:
        await client.nl_get("/product")
    assert exc.value.retry_after > 0


async def test_blank_key_counts_as_no_key(fake_http):
    client.api_key_ctx.set("   ")
    with pytest.raises(client.NetLicensingError) as exc:
        await client.nl_get("/product")
    assert exc.value.status_code == 503
    assert "No NetLicensing API key configured" in exc.value.detail
    fake_http.get.assert_not_called()


async def test_malformed_base_url_is_a_configuration_error(fake_http, monkeypatch):
    monkeypatch.setattr(client, "BASE_URL", "http://user:hunter22@[::1/core")
    with pytest.raises(client.ConfigurationError) as exc:
        await client.nl_get("/product")
    assert "NETLICENSING_BASE_URL" in exc.value.detail
    assert "hunter22" not in exc.value.detail

    hint = error_hint(exc.value, "netlicensing_list_products")
    assert "NETLICENSING_BASE_URL" in hint["hint"] and hint["retryable"] is False

    info = json.loads(await server.netlicensing_server_info())
    assert info["status"] == "error"
    assert any("NETLICENSING_BASE_URL" in step for step in info["next_steps"])
    assert "hunter22" not in json.dumps(info)


def test_blank_key_with_demo_allowed_is_reported_as_demo_mode(monkeypatch):
    monkeypatch.setenv("NETLICENSING_ALLOW_DEMO", "true")
    client.api_key_ctx.set("   ")
    assert client._config().username == "demo"
    assert client.is_demo_mode() is True
