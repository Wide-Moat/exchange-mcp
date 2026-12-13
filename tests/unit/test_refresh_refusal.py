"""What a client hears when its refresh is refused, through the real /token endpoint.

A session ends when its refresh token is not used for the idle limit (EXCHANGE_MCP_REFRESH_HOURS). The
token is then past its time, the sealer will not open it, and `load_refresh_token` used to answer None.
The MCP SDK's token handler answers that itself -- `invalid_grant`, "refresh token does not exist" -- and
never calls `exchange_refresh_token`, whose description names the next step. So the end people actually
meet, an idle one, told them nothing, while the ceiling, which does reach `exchange_refresh_token`, did.
Measured 2026-12-10 against stock Open WebUI 0.12.3 with a 1-hour idle limit: the refresh at 18:03:35 was
answered "refresh token does not exist".

The provider tests (test_oauth.py) could not see it: they call `exchange_refresh_token` themselves with a
token built by hand, which is the call the SDK skips. These go through the handler.
"""

from __future__ import annotations

import os
import time
from urllib.parse import parse_qs, urlsplit

from conftest import PUBLIC
from test_signin import RESOLVED, Flow, _pkce

from exchange_mcp.keys.seal import LocalSealer

CB = "https://client.example.org/cb"


async def _signed_in(ews, now, **env):
    ews.on("ResolveNames", RESOLVED)
    f = Flow(ews, sealer=LocalSealer([("k1", os.urandom(32))], clock=lambda: now[0]), REFRESH_HOURS="1", **env)
    cid = await f.register()
    verifier, challenge = _pkce()
    rid = await f.request_id(cid, challenge)
    r = await f.submit(rid, "alex", "pw-not-in-logs-1")
    assert r.status_code == 302, r.text
    code = parse_qs(urlsplit(r.headers["location"]).query)["code"][0]
    tok = await f.client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CB,
            "client_id": cid,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200, tok.text
    return f, cid, tok.json()


async def _refresh(f, cid, refresh_token, **extra):
    return await f.client.post(
        "/token", data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": cid, **extra}
    )


def _names_the_next_step(r) -> None:
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["error"] == "invalid_grant"
    assert "connect Exchange again" in body["error_description"], body
    assert f"{PUBLIC}/signin" in body["error_description"], body


async def test_a_session_left_idle_past_the_limit_says_where_to_sign_in(ews):
    now = [time.time()]
    f, cid, tok = await _signed_in(ews, now)
    now[0] += 3600 + 60  # an hour and a minute without a refresh: past the idle limit
    _names_the_next_step(await _refresh(f, cid, tok["refresh_token"]))


async def test_a_damaged_refresh_token_says_where_to_sign_in(ews):
    now = [time.time()]
    f, cid, tok = await _signed_in(ews, now)
    _names_the_next_step(await _refresh(f, cid, tok["refresh_token"][:-4] + "AAAA"))


async def test_a_live_refresh_token_still_refreshes(ews):
    now = [time.time()]
    f, cid, tok = await _signed_in(ews, now)
    now[0] += 3000  # fifty minutes: inside the idle limit
    r = await _refresh(f, cid, tok["refresh_token"])
    assert r.status_code == 200, r.text
    assert r.json()["refresh_token"] != tok["refresh_token"]


async def test_another_clients_refresh_token_is_still_refused_as_unknown(ews):
    now = [time.time()]
    # A token that opens but belongs to another client says nothing about that client's session.
    f, cid, tok = await _signed_in(ews, now)
    other = await f.register()
    r = await _refresh(f, other, tok["refresh_token"])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert "connect Exchange again" not in r.json().get("error_description", "")
