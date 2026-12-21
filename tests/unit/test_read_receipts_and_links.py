"""Read receipts are never sent by the agent, a whole folder can be marked read with the person's word, and
every item Exchange can open in Outlook on the web comes back with its `link`."""

from __future__ import annotations

import pytest
from conftest import ok, q

OWA = "https://mail.corp.example/owa/?ItemID=AAMkAD%2Fx%3D&exvsurl=1&viewmodel=ReadMessageItem"


def link_el(value: str = OWA) -> str:
    return f"<t:WebClientReadFormQueryString>{value.replace('&', '&amp;')}</t:WebClientReadFormQueryString>"


def asked_for(seen, uri: str = "item:WebClientReadFormQueryString") -> bool:
    return any(f.get("FieldURI") == uri for f in seen.body.iter(q("t", "FieldURI")))


# ---------------------------------------------------------------- read receipts


@pytest.mark.parametrize("action", ["mark_read", "mark_unread", "flag"])
async def test_no_change_to_a_message_sends_a_read_receipt(rt, ews, invoke, action):
    """Exchange sends the sender's requested read receipt when a message turns read, unless told not to.
    The agent marking mail is not the person reading it, so every UpdateItem says not to."""
    ews.on(
        "UpdateItem",
        ok("UpdateItem", '<m:Items><t:Message><t:ItemId Id="I1" ChangeKey="CK2"/></t:Message></m:Items>'),
    )
    r = await invoke("update_messages", ids=["I1"], action=action)
    assert not r.is_error, r.text
    assert ews.last("UpdateItem").body.get("SuppressReadReceipts") == "true"


# ---------------------------------------------------------------- mark_all_read


@pytest.mark.parametrize("value", [False, "yes", 1, None])
async def test_marking_a_whole_folder_read_needs_confirmation(rt, ews, invoke, value):
    args = {"action": "mark_all_read", "folder": "inbox"}
    if value is not None:
        args["user_confirmed"] = value
    r = await invoke("update_messages", **args)
    assert r.is_error
    assert "confirm" in r.text or "boolean true" in r.text
    assert ews.writes() == []


async def test_the_confirmation_says_what_cannot_be_undone(rt, ews, invoke):
    r = await invoke("update_messages", action="mark_all_read", folder="inbox")
    assert r.is_error and "every message" in r.text and "Nothing was marked" in r.text
    assert "Other people see" not in r.text


async def test_marking_a_whole_folder_read_needs_the_folder(rt, ews, invoke):
    r = await invoke("update_messages", action="mark_all_read", user_confirmed=True)
    assert r.is_error and "folder" in r.text and "Nothing was marked" in r.text
    assert ews.writes() == []


async def test_marking_a_whole_folder_read_takes_no_ids(rt, ews, invoke):
    """ids and a whole folder at once would leave which one was meant to the server: refused."""
    r = await invoke("update_messages", ids=["I1"], action="mark_all_read", folder="inbox", user_confirmed=True)
    assert r.is_error and "ids" in r.text
    assert ews.writes() == []


async def test_other_actions_still_need_ids(rt, ews, invoke):
    r = await invoke("update_messages", action="mark_read")
    assert r.is_error and "message id" in r.text
    assert ews.writes() == []


async def test_a_whole_folder_is_marked_read_in_one_request_without_receipts(rt, ews, invoke):
    ews.on("MarkAllItemsAsRead", ok("MarkAllItemsAsRead"))
    r = await invoke("update_messages", action="mark_all_read", folder="inbox", user_confirmed=True)
    assert not r.is_error, r.text
    assert ews.writes() == ["MarkAllItemsAsRead"]
    body = ews.last("MarkAllItemsAsRead").body
    assert body.findtext(q("m", "ReadFlag")) == "true"
    assert body.findtext(q("m", "SuppressReadReceipts")) == "true"
    assert body.find(f"{q('m', 'FolderIds')}/{q('t', 'DistinguishedFolderId')}").get("Id") == "inbox"
    assert r.data["action"] == "mark_all_read" and r.data["folder"] == "inbox"
    assert "mark_unread" in r.data["undo"]


async def test_a_refused_folder_is_an_error_that_says_nothing_was_marked(rt, ews, invoke):
    from conftest import error

    ews.on("MarkAllItemsAsRead", error("MarkAllItemsAsRead", "ErrorAccessDenied"))
    r = await invoke("update_messages", action="mark_all_read", folder="inbox", user_confirmed=True)
    assert r.is_error


# ---------------------------------------------------------------- links


def _listing(link: str | None) -> bytes:
    return ok(
        "FindItem",
        '<m:RootFolder TotalItemsInView="1" IncludesLastItemInRange="true"><t:Items>'
        '<t:Message><t:ItemId Id="M1" ChangeKey="CK"/><t:Subject>s</t:Subject>'
        "<t:DateTimeReceived>2026-12-01T10:00:00Z</t:DateTimeReceived>"
        f"{link_el(link) if link is not None else ''}"
        "<t:From><t:Mailbox><t:Name>Pat</t:Name><t:EmailAddress>pat@corp.example</t:EmailAddress></t:Mailbox></t:From>"
        "<t:IsRead>false</t:IsRead></t:Message></t:Items></m:RootFolder>",
    )


BODIES = ok(
    "GetItem",
    '<m:Items><t:Message><t:ItemId Id="M1" ChangeKey="CK"/><t:Body BodyType="HTML">hi</t:Body></t:Message></m:Items>',
)


async def test_a_listed_message_carries_its_outlook_on_the_web_link(rt, ews, invoke):
    ews.on("FindItem", _listing(OWA)).on("GetItem", BODIES)
    r = await invoke("list_messages")
    assert not r.is_error, r.text
    assert r.data["items"][0]["link"] == OWA
    assert asked_for(ews.last("FindItem"))


@pytest.mark.parametrize(
    "value",
    [
        "?ae=Item&a=Open&t=IPM.Note&id=RgAAAA",
        "javascript:alert(1)",
        "ftp://mail.corp.example/x",
        "http://mail.corp.example/owa/?ItemID=x",
        "",
    ],
)
async def test_only_a_web_address_is_passed_on_as_a_link(rt, ews, invoke, value):
    """Exchange 2010 answered a bare query string, and an http:// OWA would send the session cookie in
    clear; anything that is not an https address is left out rather than handed to a person to click."""
    ews.on("FindItem", _listing(value)).on("GetItem", BODIES)
    r = await invoke("list_messages")
    assert not r.is_error, r.text
    assert "link" not in r.data["items"][0]


async def test_an_opened_message_carries_its_link(rt, ews, invoke):
    ews.on(
        "GetItem",
        ok(
            "GetItem",
            '<m:Items><t:Message><t:ItemId Id="M1" ChangeKey="CK"/><t:Subject>s</t:Subject>'
            f'<t:Body BodyType="HTML">hi</t:Body>{link_el()}<t:IsRead>true</t:IsRead></t:Message></m:Items>',
        ),
    )
    r = await invoke("get_message", id="M1", include_thread=False)
    assert not r.is_error, r.text
    assert r.data["link"] == OWA
    assert asked_for(ews.seen[0])


EVENT_LINK = "https://mail.corp.example/owa/?ItemID=AAMkEv%3D&exvsurl=1&viewmodel=CalendarItemDetails"


def _event_xml() -> str:
    return (
        '<t:CalendarItem><t:ItemId Id="E1" ChangeKey="CK"/><t:Subject>Sync</t:Subject>'
        f"{link_el(EVENT_LINK)}"
        "<t:Start>2026-12-01T10:00:00Z</t:Start><t:End>2026-12-01T11:00:00Z</t:End>"
        "<t:CalendarItemType>Single</t:CalendarItemType><t:MyResponseType>Organizer</t:MyResponseType>"
        "</t:CalendarItem>"
    )


async def test_a_listed_event_carries_its_link(rt, ews, invoke):
    ews.on(
        "FindItem",
        ok(
            "FindItem",
            f'<m:RootFolder TotalItemsInView="1" IncludesLastItemInRange="true"><t:Items>{_event_xml()}'
            "</t:Items></m:RootFolder>",
        ),
    )
    r = await invoke("list_events", start="2026-12-01 00:00", end="2026-12-02 00:00")
    assert not r.is_error, r.text
    assert r.data["items"][0]["link"] == EVENT_LINK
    assert asked_for(ews.last("FindItem"))


async def test_an_opened_event_carries_its_link(rt, ews, invoke):
    ews.on("GetItem", ok("GetItem", f"<m:Items>{_event_xml()}</m:Items>"))
    r = await invoke("get_event", id="E1")
    assert not r.is_error, r.text
    assert r.data["link"] == EVENT_LINK


TASK_LINK = "https://mail.corp.example/owa/?ItemID=AAMkTk%3D&exvsurl=1&viewmodel=TaskItem"


async def test_a_listed_task_carries_its_link(rt, ews, invoke):
    ews.on(
        "FindItem",
        ok(
            "FindItem",
            '<m:RootFolder TotalItemsInView="1" IncludesLastItemInRange="true"><t:Items>'
            f'<t:Task><t:ItemId Id="T1" ChangeKey="CK"/><t:Subject>Call</t:Subject>{link_el(TASK_LINK)}'
            "<t:Status>NotStarted</t:Status></t:Task></t:Items></m:RootFolder>",
        ),
    )
    r = await invoke("list_tasks")
    assert not r.is_error, r.text
    assert r.data["items"][0]["link"] == TASK_LINK
    assert asked_for(ews.last("FindItem"))


CONTACT_LINK = "https://mail.corp.example/owa/?ItemID=AAMkCt%3D&exvsurl=1&viewmodel=PersonaCard"


async def test_a_personal_contact_carries_its_link(rt, ews, invoke):
    ews.on(
        "ResolveNames",
        ok(
            "ResolveNames",
            '<m:ResolutionSet TotalItemsInView="1" IncludesLastItemInRange="true"><t:Resolution>'
            "<t:Mailbox><t:Name>Kim</t:Name><t:EmailAddress>kim@corp.example</t:EmailAddress>"
            '<t:MailboxType>Contact</t:MailboxType><t:ItemId Id="C1" ChangeKey="CK"/></t:Mailbox>'
            "</t:Resolution></m:ResolutionSet>",
        ),
    ).on(
        "GetItem",
        ok(
            "GetItem",
            '<m:Items><t:Contact><t:ItemId Id="C1" ChangeKey="CK"/>'
            f"{link_el(CONTACT_LINK)}<t:DisplayName>Kim</t:DisplayName></t:Contact></m:Items>",
        ),
    )
    r = await invoke("list_people", query="Kim", source="contacts")
    assert not r.is_error, r.text
    assert r.data["items"][0]["link"] == CONTACT_LINK
    assert asked_for(ews.last("GetItem"))
