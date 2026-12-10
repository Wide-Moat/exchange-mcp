"""Paging that survives the person acting on what they read.

A list is read page by page while the person marks the page read, moves it or deletes it. A cursor that
remembers an offset skips exactly as many messages as left the view; these tests run that loop against a
mailbox that keeps state, and count that every message was seen once.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import pytest
from conftest import ME, envelope, error, ok

from exchange_mcp.ews.soap import q

T0 = 1_796_000_000  # 2026-11-29, seconds


def _iso(ts: int) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(iso: str) -> int:
    from datetime import datetime

    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def _noise(seed: int, length: int) -> str:
    """Base64 that does not compress, as a real id's tail does not: the cursor is sealed compressed."""
    import base64
    import hashlib

    out = b""
    while len(out) * 4 // 3 < length:
        out += hashlib.sha512(f"{seed}:{len(out)}".encode()).digest()
    return base64.urlsafe_b64encode(out).decode()[: max(0, length)]


@dataclass
class Mail:
    id: str
    received: int
    read: bool = False
    folder: str = "inbox"


@dataclass
class Mailbox:
    """Exchange's view of one mailbox: FindItem applies the restriction, the sort and the indexed page to
    the current state; UpdateItem, MoveItem and DeleteItem change that state, and MoveItem gives the moved
    message a new id as Exchange does."""

    mails: list[Mail] = field(default_factory=list)
    moves: int = 0

    @classmethod
    def with_messages(cls, n: int, *, ties: int = 0, id_length: int = 0, every: int = 60) -> Mailbox:
        # The first `ties` messages share one second: delivery in bulk does that. A real EWS id is about 150
        # characters; `id_length` pads to that where the size of a cursor is the point.
        box = cls()
        for i in range(n):
            ts = T0 - (0 if i < ties else (i - ties + 1) * every)
            box.mails.append(Mail(f"M{i:03d}" + _noise(i, id_length - 4), ts))
        return box

    def find(self, seen) -> bytes:
        body = seen.body
        view = body.find(q("m", "IndexedPageItemView"))
        offset, limit = int(view.get("Offset")), int(view.get("MaxEntriesReturned"))
        folder = body.find(f"{q('m', 'ParentFolderIds')}/*").get("Id")
        rows = [m for m in self.mails if m.folder == folder]
        restriction = body.find(q("m", "Restriction"))
        if restriction is not None:
            for term in restriction.iter():
                tag = term.tag.rsplit("}", 1)[-1]
                uri = term.find(q("t", "FieldURI"))
                const = term.find(f"{q('t', 'FieldURIOrConstant')}/{q('t', 'Constant')}")
                if uri is None or const is None:
                    continue
                name, value = uri.get("FieldURI"), const.get("Value")
                if name == "message:IsRead":
                    rows = [m for m in rows if m.read == (value == "true")]
                elif name == "item:DateTimeReceived":
                    v = _ts(value)
                    cmp = {
                        "IsLessThanOrEqualTo": lambda a, v=v: a <= v,
                        "IsLessThan": lambda a, v=v: a < v,
                        "IsGreaterThanOrEqualTo": lambda a, v=v: a >= v,
                        "IsGreaterThan": lambda a, v=v: a > v,
                    }[tag]
                    rows = [m for m in rows if cmp(m.received)]
        aqs = body.find(q("m", "QueryString"))
        if aqs is not None:
            text = aqs.text or ""
            # Measured on Exchange 2016 (QA run 7): a date term without the colon, `received<=2026-12-11`,
            # matches nothing at all; `received:<=2026-12-11` and `received:>=...` match whole days, both ends
            # included. This stand-in answers the same.
            if re.search(r"received[<>]=?\d", text):
                rows = []
            for op, day in re.findall(r"received:([<>]=)(\d{4}-\d{2}-\d{2})", text):
                start = _ts(day + "T00:00:00Z")
                rows = [m for m in rows if (m.received < start + 86_400 if op == "<=" else m.received >= start)]
        rows.sort(key=lambda m: -m.received)  # stable: ties keep their order, as Exchange's index does
        page = rows[offset : offset + limit]
        last = offset + len(page) >= len(rows)
        items = "".join(
            f'<t:Message><t:ItemId Id="{m.id}" ChangeKey="CK"/><t:Subject>s</t:Subject>'
            f"<t:DateTimeReceived>{_iso(m.received)}</t:DateTimeReceived>"
            f"<t:From><t:Mailbox><t:Name>Pat</t:Name><t:EmailAddress>pat@corp.example</t:EmailAddress></t:Mailbox></t:From>"
            f"<t:IsRead>{'true' if m.read else 'false'}</t:IsRead></t:Message>"
            for m in page
        )
        return ok(
            "FindItem",
            f'<m:RootFolder TotalItemsInView="{len(rows)}" IncludesLastItemInRange="{"true" if last else "false"}">'
            f"<t:Items>{items}</t:Items></m:RootFolder>",
        )

    def _by_id(self, i: str) -> Mail | None:
        return next((m for m in self.mails if m.id == i), None)

    def get(self, seen) -> bytes:
        ids = [e.get("Id") for e in seen.body.iter(q("t", "ItemId"))]
        msgs = "".join(
            '<m:GetItemResponseMessage ResponseClass="Success"><m:ResponseCode>NoError</m:ResponseCode><m:Items>'
            f'<t:Message><t:ItemId Id="{i}" ChangeKey="CK"/><t:Body BodyType="HTML">hello</t:Body></t:Message>'
            "</m:Items></m:GetItemResponseMessage>"
            for i in ids
        )
        return envelope(f"<m:GetItemResponse><m:ResponseMessages>{msgs}</m:ResponseMessages></m:GetItemResponse>")

    def update(self, seen) -> bytes:
        out = []
        for change in seen.body.iter(q("t", "ItemChange")):
            i = change.find(q("t", "ItemId")).get("Id")
            m = self._by_id(i)
            if m is None:
                out.append(_fail("UpdateItem", "ErrorInvalidIdMalformed" if "!" in i else "ErrorItemNotFound"))
                continue
            read = change.find(f".//{q('t', 'IsRead')}")
            if read is not None:
                m.read = read.text == "true"
            out.append(
                _success(
                    "UpdateItem", f'<m:Items><t:Message><t:ItemId Id="{i}" ChangeKey="CK2"/></t:Message></m:Items>'
                )
            )
        return _many("UpdateItem", out)

    def move(self, seen) -> bytes:
        to = seen.body.find(f"{q('m', 'ToFolderId')}/*").get("Id")
        out = []
        for e in seen.body.find(q("m", "ItemIds")):
            m = self._by_id(e.get("Id"))
            if m is None:
                out.append(_fail("MoveItem", "ErrorInvalidIdMalformed" if "!" in e.get("Id") else "ErrorItemNotFound"))
                continue
            self.moves += 1
            m.folder = to
            m.id = f"{m.id}-m{self.moves}"
            out.append(
                _success(
                    "MoveItem", f'<m:Items><t:Message><t:ItemId Id="{m.id}" ChangeKey="CK"/></t:Message></m:Items>'
                )
            )
        return _many("MoveItem", out)

    def delete(self, seen) -> bytes:
        out = []
        for e in seen.body.find(q("m", "ItemIds")):
            m = self._by_id(e.get("Id"))
            if m is None:
                out.append(
                    _fail("DeleteItem", "ErrorInvalidIdMalformed" if "!" in e.get("Id") else "ErrorItemNotFound")
                )
                continue
            m.folder = "deleteditems"
            out.append(_success("DeleteItem"))
        return _many("DeleteItem", out)

    def serve(self, ews) -> None:
        ews.on("FindItem", self.find).on("GetItem", self.get).on("UpdateItem", self.update)
        ews.on("MoveItem", self.move).on("DeleteItem", self.delete)


def _success(op: str, inner: str = "") -> str:
    return f'<m:{op}ResponseMessage ResponseClass="Success"><m:ResponseCode>NoError</m:ResponseCode>{inner}</m:{op}ResponseMessage>'


def _fail(op: str, code: str) -> str:
    return f'<m:{op}ResponseMessage ResponseClass="Error"><m:MessageText>x</m:MessageText><m:ResponseCode>{code}</m:ResponseCode></m:{op}ResponseMessage>'


def _many(op: str, msgs: list[str]) -> bytes:
    return envelope(f"<m:{op}Response><m:ResponseMessages>{''.join(msgs)}</m:ResponseMessages></m:{op}Response>")


async def _walk(invoke, act, **args) -> list[str]:
    """Reads every page, acting on each page before asking for the next, and returns the ids seen."""
    seen: list[str] = []
    cursor = None
    for _ in range(50):
        r = (
            await invoke("list_messages", limit=10, cursor=cursor, **args)
            if cursor
            else await invoke("list_messages", limit=10, **args)
        )
        assert not r.is_error, r.text
        ids = [row["id"] for row in r.data["items"]]
        seen += ids
        if ids and act:
            a = await invoke("update_messages", ids=ids, **act)
            assert not a.is_error, a.text
        cursor = r.data.get("cursor")
        if not cursor:
            return seen
    raise AssertionError("the list never ended")


@pytest.mark.parametrize(
    "act",
    [
        {"action": "mark_read"},
        {"action": "move", "folder": "junk"},
        {"action": "delete"},
        None,
    ],
    ids=["mark_read", "move", "delete", "read_only"],
)
async def test_every_unread_message_is_seen_once_while_the_person_works_through_them(rt, ews, invoke, act):
    box = Mailbox.with_messages(35, ties=4)
    box.serve(ews)
    seen = await _walk(invoke, act, unread_only=True)
    originals = [i.split("-m")[0] for i in seen]
    assert sorted(originals) == sorted(f"M{i:03d}" for i in range(35)), (len(seen), originals)


async def test_every_message_is_seen_once_while_moving_a_whole_folder(rt, ews, invoke):
    box = Mailbox.with_messages(27, ties=12)
    box.serve(ews)
    seen = await _walk(invoke, {"action": "move", "folder": "junk"})
    assert len(seen) == 27 and len(set(seen)) == 27


async def test_a_search_is_paged_by_time_too(rt, ews, invoke):
    """With a query, Exchange takes no restriction: the page is bounded by the query's day and cut to the
    last time seen, so moving what was read skips nothing there either."""
    box = Mailbox.with_messages(23, ties=3)
    box.serve(ews)
    seen = await _walk(invoke, {"action": "move", "folder": "junk"}, query="report")
    assert sorted(i.split("-m")[0] for i in seen) == sorted(f"M{i:03d}" for i in range(23))


async def test_a_search_read_without_acting_repeats_nothing(rt, ews, invoke):
    """Mail newer than the cursor on the same day comes back from the query again; the page leaves it out."""
    Mailbox.with_messages(23, ties=3).serve(ews)
    seen = await _walk(invoke, None, query="report")
    assert len(seen) == 23 and len(set(seen)) == 23


async def test_each_page_is_one_request_to_exchange(rt, ews, invoke):
    """The bound goes to Exchange, so a page deep in a folder does not read past everything before it."""
    Mailbox.with_messages(60, ties=2).serve(ews)
    await _walk(invoke, None)
    finds = ews.ops().count("FindItem")
    assert finds == 6, finds  # 60 messages, 10 a page


async def test_a_cursor_from_before_this_version_is_refused_with_the_next_step(rt, ews, invoke):
    cursor = await rt.cursors.make(
        "list_messages",
        _person(rt),
        {"o": 10},
        {"f": "inbox", "r": False, "q": "", "u": False, "s": "", "a": "", "b": "", "h": False},
    )
    r = await invoke("list_messages", cursor=cursor)
    assert r.is_error and "start the list again" in r.text.lower()
    assert ews.ops() == []


def _person(rt) -> str:
    from exchange_mcp.auth.credential import person_key

    return person_key(rt.cred.login if hasattr(rt, "cred") else ME)


# ---------------------------------------------------------------- one result per message


async def test_move_says_which_new_id_belongs_to_which_message(rt, ews, invoke):
    box = Mailbox.with_messages(3)
    box.serve(ews)
    r = await invoke("update_messages", ids=["M000", "M001"], action="move", folder="junk")
    assert not r.is_error, r.text
    assert r.data["done"] == [{"id": "M000", "new_id": "M000-m1"}, {"id": "M001", "new_id": "M001-m2"}]
    assert "new_id" in r.data["next"]


async def test_a_batch_with_one_bad_id_reports_each_message(rt, ews, invoke):
    box = Mailbox.with_messages(3)
    box.serve(ews)
    r = await invoke("update_messages", ids=["M000", "M00!cut", "GONE", "M002"], action="move", folder="junk")
    assert not r.is_error, r.text
    assert [d["id"] for d in r.data["done"]] == ["M000", "M002"]
    assert all(d["new_id"] for d in r.data["done"])
    failed = {f["id"]: f["reason"] for f in r.data["failed"]}
    assert failed == {"M00!cut": "bad_id", "GONE": "not_found"}
    assert "exactly" in r.data["next"] and "list_messages" in r.data["next"]


async def test_mark_read_reports_each_message(rt, ews, invoke):
    box = Mailbox.with_messages(2)
    box.serve(ews)
    r = await invoke("update_messages", ids=["M000", "GONE"], action="mark_read")
    assert not r.is_error, r.text
    assert [d["id"] for d in r.data["done"]] == ["M000"]
    assert r.data["failed"] == [{"id": "GONE", "reason": "not_found"}]
    assert box.mails[0].read


async def test_nothing_done_is_an_error_that_says_why(rt, ews, invoke):
    Mailbox.with_messages(1).serve(ews)
    r = await invoke("update_messages", ids=["M00!cut"], action="mark_read")
    assert r.is_error and "exactly" in r.text


async def test_a_damaged_id_is_told_apart_from_a_message_that_moved(rt, ews, invoke):
    ews.on("GetItem", error("GetItem", "ErrorInvalidIdMalformed"))
    r = await invoke("get_message", id="AAMk-cut")
    assert r.is_error and "exactly" in r.text and "does not exist" not in r.text


async def test_an_answer_that_does_not_match_the_batch_is_not_read_as_done(rt, ews, invoke):
    """One answer for two ids: which one happened cannot be told, so nothing is claimed."""
    ews.on("UpdateItem", ok("UpdateItem"))
    r = await invoke("update_messages", ids=["A", "B"], action="mark_read")
    assert r.is_error and "may or may not" in r.text


# ---------------------------------------------------------------- the session


async def test_get_connection_says_how_long_the_session_lasts(rt, ews, invoke):
    from exchange_mcp.core import context

    ews.on("GetUserOofSettings", ok("GetUserOofSettings"))
    token = context.ceiling_override.set(int(rt.clock()) + 5 * 24 * 3600)
    try:
        r = await invoke("get_connection")
    finally:
        context.ceiling_override.reset(token)
    assert not r.is_error, r.text
    assert "72 hours unused" in r.data["session"] and "connect Exchange again" in r.data["session"]


@pytest.mark.parametrize(("left", "warned"), [(30 * 60, True), (2 * 3600, False), (None, False)])
async def test_the_last_hour_before_the_ceiling_is_said_in_every_answer(rt, ews, invoke, left, warned):
    from exchange_mcp.core import context

    Mailbox.with_messages(2).serve(ews)
    token = context.ceiling_override.set(None if left is None else int(rt.clock()) + left)
    try:
        r = await invoke("list_messages", limit=1)
    finally:
        context.ceiling_override.reset(token)
    assert not r.is_error, r.text
    assert ("session_ends" in r.data) is warned
    assert ("connect Exchange again" in r.text) is warned


# ---------------------------------------------------------------- review: bounds that must hold


async def test_a_search_goes_on_past_hundreds_of_newer_matches(rt, ews, invoke):
    """Mail that arrived after the first page is newer than the cursor; a search reads past it (more than
    its five-request budget here) and still reaches every older match, in more than one call if need be."""
    box = Mailbox.with_messages(30)
    box.serve(ews)
    r = await invoke("list_messages", limit=10, query="report")
    seen = [row["id"] for row in r.data["items"]]
    for i in range(300):  # arrives after the first page, all on the same day
        box.mails.append(Mail(f"N{i:03d}", T0 + 1 + i))
    cursor = r.data["cursor"]
    for _ in range(20):
        r = await invoke("list_messages", limit=10, query="report", cursor=cursor)
        assert not r.is_error, r.text
        seen += [row["id"] for row in r.data["items"]]
        cursor = r.data.get("cursor")
        if not cursor:
            break
    assert sorted(seen) == sorted(f"M{i:03d}" for i in range(30))


async def test_a_cursor_stays_small_when_hundreds_share_one_second(rt, ews, invoke):
    box = Mailbox.with_messages(230, ties=210, id_length=152)
    box.serve(ews)
    seen = await _walk(invoke, None)
    assert len(seen) == 230 and len(set(seen)) == 230


async def test_more_ties_than_a_cursor_holds_end_the_list_with_the_next_step(rt, ews, invoke, monkeypatch):
    from exchange_mcp.tools import mail

    monkeypatch.setattr(mail, "MAX_TIES", 25)
    Mailbox.with_messages(40, ties=35).serve(ews)
    cursor, notes, seen = None, [], []
    for _ in range(10):
        args = {"limit": 10, **({"cursor": cursor} if cursor else {})}
        r = await invoke("list_messages", **args)
        assert not r.is_error, r.text
        seen += [row["id"] for row in r.data["items"]]
        if r.data.get("truncated"):
            notes.append(r.data["truncated"])
        cursor = r.data.get("cursor")
        if not cursor:
            break
    assert notes and "until=" in notes[0]
    assert len(seen) == len(set(seen))


async def test_categories_already_set_are_reported_when_a_later_one_fails(rt, ews, invoke):
    def current(seen):
        ids = [e.get("Id") for e in seen.body.iter(q("t", "ItemId"))]
        msgs = "".join(
            '<m:GetItemResponseMessage ResponseClass="Success"><m:ResponseCode>NoError</m:ResponseCode><m:Items>'
            f'<t:Message><t:ItemId Id="{i}" ChangeKey="CK"/></t:Message></m:Items></m:GetItemResponseMessage>'
            for i in ids
        )
        return envelope(f"<m:GetItemResponse><m:ResponseMessages>{msgs}</m:ResponseMessages></m:GetItemResponse>")

    ews.on("GetItem", current)
    ews.on("UpdateItem", ok("UpdateItem"), 502)  # the second request dies mid-way
    r = await invoke("update_messages", ids=["A", "B", "C"], action="categorize", categories=["Done"])
    # B may or may not have changed: an error, which still says what happened.
    assert r.is_error
    assert "Done: A." in r.text and "may or may not" in r.text and "Not tried: C." in r.text
    assert ews.ops().count("UpdateItem") == 2


async def test_a_category_refused_part_way_is_reported_per_message(rt, ews, invoke):
    ids_answer = envelope(
        "<m:GetItemResponse><m:ResponseMessages>"
        + "".join(
            '<m:GetItemResponseMessage ResponseClass="Success"><m:ResponseCode>NoError</m:ResponseCode><m:Items>'
            f'<t:Message><t:ItemId Id="{i}" ChangeKey="CK"/></t:Message></m:Items></m:GetItemResponseMessage>'
            for i in ("A", "B", "C")
        )
        + "</m:ResponseMessages></m:GetItemResponse>"
    )
    ews.on("GetItem", ids_answer)
    ews.on("UpdateItem", ok("UpdateItem"), error("UpdateItem", "ErrorAccessDenied"))
    r = await invoke("update_messages", ids=["A", "B", "C"], action="categorize", categories=["Done"])
    assert not r.is_error, r.text
    assert [d["id"] for d in r.data["done"]] == ["A"]
    # A refusal is an answer, not a failure: the next message is still tried (here refused the same way).
    assert r.data["failed"] == [{"id": "B", "reason": "forbidden"}, {"id": "C", "reason": "forbidden"}]
    assert ews.ops().count("UpdateItem") == 3


async def test_a_search_across_days_with_many_matches_a_day_skips_nothing(rt, ews, invoke):
    """Each page bounds the query by a day; a position from one day's query is not one in the next."""
    box = Mailbox.with_messages(400, every=15 * 60)  # four days, 96 a day
    box.serve(ews)
    seen = await _walk(invoke, None, query="report")
    assert len(seen) == 400 and len(set(seen)) == 400


async def test_a_search_resumes_safely_when_newer_matches_were_deleted_meanwhile(rt, ews, invoke):
    """New mail pushes the bound deep into the results; when much of it is deleted before the next page,
    the old resume point lies past mail not yet shown, and the page notices and reads from the start."""
    box = Mailbox.with_messages(120)
    box.serve(ews)
    r = await invoke("list_messages", limit=10, query="report")
    seen = [row["id"] for row in r.data["items"]]
    for i in range(200):
        box.mails.append(Mail(f"N{i:03d}", T0 + 1 + i))
    r = await invoke("list_messages", limit=10, query="report", cursor=r.data["cursor"])
    seen += [row["id"] for row in r.data["items"]]
    box.mails = [m for m in box.mails if not m.id.startswith("N0")]  # 100 of the newer ones deleted
    cursor = r.data["cursor"]
    for _ in range(30):
        r = await invoke("list_messages", limit=10, query="report", cursor=cursor)
        seen += [row["id"] for row in r.data["items"]]
        cursor = r.data.get("cursor")
        if not cursor:
            break
    assert sorted(seen) == sorted(f"M{i:03d}" for i in range(120))


async def test_exchange_busy_part_way_through_categories_is_an_error_that_says_what_happened(rt, ews, invoke):
    busy = envelope(
        '<m:UpdateItemResponse><m:ResponseMessages><m:UpdateItemResponseMessage ResponseClass="Error">'
        "<m:MessageText>busy</m:MessageText><m:ResponseCode>ErrorServerBusy</m:ResponseCode><m:MessageXml>"
        '<t:Value Name="BackOffMilliseconds">1</t:Value></m:MessageXml></m:UpdateItemResponseMessage>'
        "</m:ResponseMessages></m:UpdateItemResponse>"
    )
    ews.on("GetItem", _three)
    ews.on("UpdateItem", ok("UpdateItem"), busy)
    r = await invoke("update_messages", ids=["A", "B", "C"], action="categorize", categories=["Done"])
    assert r.is_error
    assert "Done: A." in r.text and "B (did not change" in r.text and "Not tried: C." in r.text


async def test_a_batch_where_nothing_happened_names_every_message_and_why(rt, ews, invoke):
    Mailbox.with_messages(1).serve(ews)
    r = await invoke("update_messages", ids=["GONE", "M00!cut"], action="move", folder="junk")
    assert r.is_error
    assert "GONE: not_found" in r.text and "M00!cut: bad_id" in r.text
    assert "exactly" in r.text and "list_messages finds them again" in r.text


def _three(seen):
    ids = [e.get("Id") for e in seen.body.iter(q("t", "ItemId"))]
    msgs = "".join(
        '<m:GetItemResponseMessage ResponseClass="Success"><m:ResponseCode>NoError</m:ResponseCode><m:Items>'
        f'<t:Message><t:ItemId Id="{i}" ChangeKey="CK"/></t:Message></m:Items></m:GetItemResponseMessage>'
        for i in ids
    )
    return envelope(f"<m:GetItemResponse><m:ResponseMessages>{msgs}</m:ResponseMessages></m:GetItemResponse>")


async def test_a_search_with_dates_finds_mail_on_exchange_2016(rt, ews, invoke):
    """since and until with a query travel as AQS date terms; without the colon Exchange finds nothing."""
    Mailbox.with_messages(30, every=6 * 3600).serve(ews)  # a week and a half, four a day
    r = await invoke("list_messages", query="report", since="2026-11-25 00:00", until="2026-11-28 00:00", limit=25)
    assert not r.is_error, r.text
    assert r.data["count"] > 0
    aqs = ews.last("FindItem").body.find(q("m", "QueryString")).text
    assert "received:>=" in aqs and "received:<=" in aqs, aqs
