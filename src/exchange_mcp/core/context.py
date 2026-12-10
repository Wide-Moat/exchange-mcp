"""What one tool call runs with: the runtime of the server, and the person behind the token.

`call()` opens the access token and takes the person's credential out of it: the server keeps none of
its own. A tool never sees a token, a host or a mailbox argument (manifesto rule 16): the person is
whoever the token belongs to, and the EWS address is the operator's.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token

from exchange_mcp.auth.credential import Credential, person_key
from exchange_mcp.config import Settings
from exchange_mcp.core.cursor import Cursors
from exchange_mcp.core.errors import ExchangeError
from exchange_mcp.core.guard import Guard
from exchange_mcp.core.time import windows_zone
from exchange_mcp.ews.client import Ews
from exchange_mcp.keys.seal import Sealer


@dataclass
class Runtime:
    settings: Settings
    http: httpx.AsyncClient
    sealer: Sealer
    store: Any = None  # state.store.StateStore; in this process when not given
    clock: Callable[[], float] = time.time
    cursors: Cursors = field(init=False)
    guard: Guard = field(init=False)
    links: Any = None  # links.Links, set by the app
    health: dict = field(default_factory=dict)  # path -> handler, set by the app

    def __post_init__(self) -> None:
        if self.store is None:
            from exchange_mcp.state.store import MemoryStore, Namer

            self.store = MemoryStore(Namer(self.sealer.derive, "exchange-mcp:"))
        self.cursors = Cursors(self.sealer)
        self.guard = Guard(self.store)


_RUNTIME: Runtime | None = None
# Set by tests (and nothing else) to act as a person without an HTTP request.
credential_override: ContextVar[Credential | None] = ContextVar("credential_override", default=None)
ceiling_override: ContextVar[int | None] = ContextVar("ceiling_override", default=None)
# Set by the server around each tool call: what the call learnt about the person's session, so the answer
# can warn before the session's ceiling comes. A dict, so a value set inside the tool reaches the server.
session_notes: ContextVar[dict | None] = ContextVar("session_notes", default=None)


def install(rt: Runtime) -> None:
    global _RUNTIME
    _RUNTIME = rt


def runtime() -> Runtime:
    if _RUNTIME is None:
        raise RuntimeError("runtime not installed")
    return _RUNTIME


@dataclass
class Call:
    tool: str
    person: str
    cred: Credential
    ews: Ews
    rt: Runtime
    ceiling: int | None = None  # when the session ends however busy the person is; None: no ceiling

    async def guard(
        self, *, kind: str, user_confirmed: bool | None, recipients: int = 0, target: str | None = None
    ) -> dict:
        return await self.rt.guard.check(
            self.person, kind=kind, user_confirmed=user_confirmed, recipients=recipients, target=target
        )

    async def cursor_in(self, cursor: str | None, scope: dict | None = None) -> dict | None:
        return await self.rt.cursors.read(self.tool, self.person, cursor, scope) if cursor else None

    async def cursor_out(self, state: dict | None, scope: dict | None = None) -> str | None:
        return await self.rt.cursors.make(self.tool, self.person, state, scope) if state else None

    @property
    def me(self) -> str:
        return self.cred.address

    @property
    def tz(self):
        from zoneinfo import ZoneInfo

        return ZoneInfo(self.rt.settings.timezone)


async def _credential(rt: Runtime) -> tuple[Credential | None, int | None]:
    """The person's credential and the time their session ends however busy they are (None: no ceiling)."""
    override = credential_override.get()
    if override is not None:
        return override, ceiling_override.get()
    token = get_access_token()
    if token is None:
        return None, None
    body = await rt.sealer.open("access", token.token)
    if not body:
        return None, None
    ceiling = body.get("se")
    return Credential.from_payload(body["c"]), ceiling if isinstance(ceiling, int) else None


@asynccontextmanager
async def call(tool: str) -> AsyncIterator[Call]:
    rt = runtime()
    cred, ceiling = await _credential(rt)
    notes = session_notes.get()
    if notes is not None:
        notes["ceiling"] = ceiling
    if cred is None:
        raise ExchangeError("reconnect", signin=f"{rt.settings.public_url}/signin")
    # The person's zone, so the text Exchange writes itself (the header quoted in a reply or a forward)
    # shows local time, not UTC (QA D20). Times this server sends and reads stay explicit UTC.
    ews = Ews(rt.http, rt.settings.ews_url, cred.auth(), timezone_id=windows_zone(rt.settings.timezone))
    yield Call(tool=tool, person=person_key(cred.login), cred=cred, ews=ews, rt=rt, ceiling=ceiling)
