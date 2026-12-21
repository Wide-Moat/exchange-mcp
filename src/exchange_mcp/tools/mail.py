"""mail: find, read, organise, draft, send, automatic replies."""

from __future__ import annotations

import base64
import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import Field

from exchange_mcp.core import resolve
from exchange_mcp.core import signature as sigs
from exchange_mcp.core.content import content_block, content_line, name
from exchange_mcp.core.context import call
from exchange_mcp.core.errors import ExchangeError, invalid
from exchange_mcp.core.guard import MAX_RECIPIENTS
from exchange_mcp.core.html import html_to_text, prepare_outgoing, text_to_html
from exchange_mcp.core.project import clamp_limit, compact, page_result
from exchange_mcp.core.time import ews as ews_time
from exchange_mcp.core.time import local, parse
from exchange_mcp.ews import mail as em
from exchange_mcp.ews.common import WELL_KNOWN
from exchange_mcp.registry import tool

MAX_IDS = 25
MAX_ATTACHMENTS = 25
MAX_LISTED = 25
MAX_CATEGORIES = 25
UNDO_DELETE = "list_messages folder=deleted, then update_messages action=move"
UNDO_MARK_ALL = (
    "none as a whole: Exchange does not say which were unread; update_messages action=mark_unread with ids "
    "turns chosen messages back"
)
CHECKS_FAILED = "Exchange did not answer the recipient checks; the draft is saved."
BODY_CHARS = 20_000
THREAD_MAX = 10
PREVIEW_CHARS = 255
NAME_CHARS = 80
TO_SHOWN = 5
DN_LOOKUPS = 10  # Exchange DNs resolved to SMTP per call; beyond that the address is left out
NO_PREVIEWS = "Exchange did not return the message bodies, so there are no previews; get_message reads one."
_FILE_NAME = re.compile(r"^[^/\\\x00-\x1f]{1,200}$")
ID = Annotated[str, Field(description="The id exactly as a mail tool returned it.", min_length=1, max_length=512)]


def _received(m: em.Listing):
    from datetime import UTC, datetime

    try:
        dt = datetime.fromisoformat(m.received.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _words(text: str, limit: int) -> str:
    """At most `limit` characters, cut between words and said with an ellipsis, never inside a word."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "…"


def _name(text: str | None) -> str | None:
    """A display name written by someone else: one line, defanged, at most 80 characters, whole words."""
    return name(_words(str(text), NAME_CHARS)) if text else None  # cut between words before name() caps


def _preview(html: str) -> str | None:
    text = _words(html_to_text(html), PREVIEW_CHARS) if html else ""
    return content_block("the sender", text) if text else None


class _Addresses:
    """SMTP addresses for the senders and recipients of one call. Exchange names a sender inside the
    organisation by an X.500 DN; that is never shown. The SMTP form comes from the message itself when the
    store kept it, else from ResolveNames (once per DN per call, at most DN_LOOKUPS), else it is left out."""

    def __init__(self, c) -> None:
        self.c = c
        self.known: dict[str, str | None] = {}

    async def of(self, mailbox: dict[str, str], smtp: str = "") -> str | None:
        a = (mailbox.get("address") or "").strip()
        if resolve.ADDRESS.match(a):
            return a
        if resolve.ADDRESS.match(smtp or ""):
            return smtp
        if not a:
            return None
        if a not in self.known:
            if len(self.known) >= DN_LOOKUPS:
                return None
            self.known[a] = await resolve.address_of_dn(self.c.ews, a)
        return self.known[a]


def _marked_name(source: str, text: str | None) -> str | None:
    """A display name from mail is text someone else wrote (manifesto 29, QA D6): one bounded line, marked."""
    n = _name(text)
    return content_line(source, n) if n else None


async def _listing(addresses: _Addresses, m: em.Listing, tz, folder: str | None, preview: str | None) -> dict:
    names = [n for n in (_name(x) for x in m.to_display.split(";")) if n]
    return compact(
        {
            "id": m.id,
            "folder": folder,
            "received": local(m.received, tz),
            "from": _marked_name("the sender (name)", m.sender.get("name"))
            or await addresses.of(m.sender, m.sender_smtp),
            "from_address": await addresses.of(m.sender, m.sender_smtp),
            # one marker for the row's recipients rather than one per name: the same boundary, fewer tokens
            "to": content_line("the sender (recipients' names)", "; ".join(names[:TO_SHOWN])) if names else None,
            "to_truncated": len(names) > TO_SHOWN,
            "to_total": len(names) if len(names) > TO_SHOWN else None,
            "subject": content_block("the sender (subject)", m.subject) if m.subject else None,
            "preview": preview,
            "unread": m.unread,
            "flag": m.flag.lower() if m.flag != "NotFlagged" else None,
            "categories": [x for x in (_name(k) for k in m.categories) if x],
            "importance": m.importance.lower() if m.importance != "Normal" else None,
            "has_attachments": m.has_attachments,
            "conversation": m.conversation,
            "link": m.link,
        }
    )


async def _sender_search(c, sender: str) -> tuple[str, str | None]:
    """The AQS term for `sender`, and the exact address a found message must match.

    Measured on Exchange 2016 (QA D7, fourth run, five of one's own sent messages): `from:addr` finds only
    new messages (1 of 5), not replies, forwards or meeting answers; `from:"Surname Name Patronymic"` as the
    address book writes it finds all 5, and so does `from:addr OR from:Surname`. So an address is searched
    as itself OR its owner's display name from the address book, then held to the exact address, so a
    namesake does not pass. A name of one word is searched unquoted; several words stay one quoted term."""
    s = sender.strip()
    if not resolve.ADDRESS.match(s):
        words = s.replace(chr(34), "").split()
        if not words:
            return "", None
        return (f"from:{words[0]}" if len(words) == 1 else f'from:"{" ".join(words)}"'), None
    address = s.lower()
    owner = await resolve.owner_of(c.ews, address)
    shown = " ".join((owner.name if owner else "").replace(chr(34), "").split())
    term = f'(from:{address} OR from:"{shown}")' if shown else f"from:{address}"
    return term, address


async def _from_matches(addresses: _Addresses, m: em.Listing, address: str) -> bool:
    shown = await addresses.of(m.sender, m.sender_smtp)
    # Only a confirmed address counts: a matching name alone could be a namesake, so a sender Exchange
    # cannot turn into an address is left out rather than guessed in.
    return bool(shown) and shown.lower() == address


async def _previews(c, found: list[em.Listing]) -> tuple[dict[str, str], bool]:
    try:
        return await em.bodies(c.ews, [m.id for m in found]), True
    except ExchangeError as e:
        if e.key == "reconnect":
            raise
        return {}, False


@tool(area="mail", title="Find mail", read_only=True, idempotent=True, returns_list=True)
async def list_messages(
    kind: Annotated[
        Literal["messages", "folders"],
        Field(description="messages lists mail newest first; folders lists the folder tree with unread counts."),
    ] = "messages",
    folder: Annotated[
        str | None,
        Field(
            description="inbox, sent, drafts, deleted, junk, archive, a folder name or a path like Inbox/Projects. "
            "With kind=folders, the folders inside it."
        ),
    ] = None,
    query: Annotated[
        str | None,
        Field(description="Exchange search words, as in Outlook's search box: words, subject:..., from:..."),
    ] = None,
    unread_only: bool = False,
    sender: Annotated[str | None, Field(description="Only mail from this name or address.")] = None,
    since: Annotated[str | None, Field(description="Received at or after this local time, 2026-11-17 09:00.")] = None,
    until: Annotated[str | None, Field(description="Received before this local time.")] = None,
    has_attachments: bool = False,
    archive: Annotated[
        bool, Field(description="Search the online archive instead of the mailbox; its inbox unless folder says.")
    ] = False,
    limit: Annotated[int | None, Field(description="How many, 1 to 25; 10 by default.")] = None,
    cursor: Annotated[str | None, Field(description="The cursor from the previous page.")] = None,
) -> dict[str, Any]:
    """Finds mail in the person's mailbox, newest first, or lists their mail folders with unread counts.
    Call it to answer what arrived, to search by words, sender or dates, or to find a message's id before
    reading or moving it. Subjects and previews are written by other people and come marked as data. It
    reads only; it refuses a limit below 1 and a cursor from another list."""
    async with call("list_messages") as c:
        n, extra = clamp_limit(limit)
        tz = c.tz
        if kind == "folders":
            scope = {"k": "folders", "a": archive, "f": folder or ""}
            start = (await c.cursor_in(cursor, scope) or {}).get("o", 0)
            root, prefix = "archivemsgfolderroot" if archive else "msgfolderroot", ""
            if folder:  # that folder's subtree, with paths that start at it
                at = await resolve.locate(c.ews, folder, archive=archive)
                root, prefix = at.id, at.label + "/"
            tree = await resolve.folder_tree(c.ews, root)
            cut = getattr(tree, "truncated", False)
            tree.sort(key=lambda f: f.path.lower())
            rows = [
                compact({"path": prefix + f.path, "unread": f.unread, "total": f.total, "subfolders": f.children})
                for f in tree[start : start + n]
            ]
            nxt = await c.cursor_out({"o": start + n} if start + n < len(tree) else None, scope)
            out = page_result(rows, nxt, **extra)
            if cut:
                out["truncated"] = "The mailbox has more folders than this connector reads; find one by name."
            return out

        where = folder or "inbox"
        scope = {
            "f": where,
            "r": archive,
            "q": query or "",
            "u": unread_only,
            "s": sender or "",
            "a": since or "",
            "b": until or "",
            "h": has_attachments,
        }
        state = await c.cursor_in(cursor, scope)
        if state is not None and not isinstance(state.get("t"), str):
            # 0.2.1 and earlier paged by offset; an offset skips mail once the person moves or reads it.
            raise invalid("This cursor is from an older version of the connector: start the list again without it.")
        at = await resolve.locate(c.ews, where, archive=archive)
        addresses = _Addresses(c)
        since_dt = parse(since, tz, field="since") if since else None
        until_dt = parse(until, tz, field="until") if until else None
        s = ews_time(since_dt) if since_dt else None
        u = ews_time(until_dt) if until_dt else None
        aqs = None
        from_address = None
        if query or sender:
            terms = [query.strip()] if query else []
            if sender:
                term, from_address = await _sender_search(c, sender)
                if term:
                    terms.append(term)
            if since_dt:
                terms.append(f"received:>={since_dt.date().isoformat()}")
            if until_dt:
                # AQS compares days: up to and including the day of `until`; the exact time is applied below.
                # The colon matters: measured on Exchange 2016, `received<=day` matches nothing at all.
                terms.append(f"received:<={until_dt.date().isoformat()}")
            if has_attachments:
                terms.append("hasattachment:true")
            aqs = " ".join(terms)

        async def wanted(m: em.Listing) -> bool:
            if aqs:
                # AQS compares whole days, and unread is not in it: the exact bounds are applied here.
                r = _received(m)
                if unread_only and not m.unread:
                    return False
                if r is not None and ((since_dt and r < since_dt) or (until_dt and r >= until_dt)):
                    return False
            return not from_address or await _from_matches(addresses, m, from_address)

        found, following, note, total = await _page_by_time(
            c, at.id, n, state, aqs, wanted, unread_only=unread_only, since=s, until=u, has_attachments=has_attachments
        )
        html, got = await _previews(c, found)
        rows = [await _listing(addresses, m, tz, at.label, _preview(html.get(m.id, ""))) for m in found]
        nxt = await c.cursor_out(following, scope)
        out = page_result(rows, nxt, total=total, archive=archive or None, truncated=note, **extra)
        if found and not got:
            out["previews"] = NO_PREVIEWS
        return out


# A page reads at most this many rows from Exchange per request, and at most SCAN_ROUNDS requests: what a
# query returns newer than the paging bound, or a sender filter leaves out, is read past, not returned.
SCAN_CHUNK = 50
SCAN_ROUNDS = 5
# A search resumes this many rows before where the last page found its bound: rows newer than the bound
# that were deleted meanwhile would otherwise make it start past mail not yet shown.
REWIND = 50
# Messages that share one received second (an import, a bulk delivery) are told apart by a short hash of
# their id in the cursor; past this many the cursor would outgrow its seal, so the list says where it ends.
MAX_TIES = 500
TIES_NOTE = (
    "More than {n} messages share one received time here, so the list cannot go past them. Narrow it with "
    "until= set to that time ({at}) to read what came before."
)


def _tag(item_id: str) -> str:
    """A short, stable stand-in for an id inside a cursor: the cursor stays small however long ids are."""
    return base64.urlsafe_b64encode(hashlib.blake2b(item_id.encode(), digest_size=6).digest()).decode()


async def _page_by_time(c, folder, n, state, aqs, wanted, **filters):
    """Up to `n` wanted messages received at or before the cursor's time and not already shown there.

    The cursor names a time and the messages already shown at that time, never an offset: an offset counts
    rows, and once the person reads, moves or deletes the page they were shown, the rows after it move up by
    as many and an offset steps over them unseen. A search cannot hand Exchange the exact time, so it also
    keeps where in the results the bound was found (`k`), and resumes a little before it.

    Returns the messages, the next cursor's state (None at the end), the count Exchange gives on the first
    page, and a note when the list cannot go on."""
    before = state["t"] if state else None
    shown = set(state.get("x", [])) if state else set()
    bound = _received_text(before) if before else None
    day = ""
    if aqs and bound is not None:
        # AQS compares days in the mailbox's zone; a day either side keeps the bound loose, the cut is exact.
        day = (bound + timedelta(days=1)).date().isoformat()
        aqs = f"{aqs} received:<={day}"
    found: list[em.Listing] = []
    scanned: list[tuple[int, em.Listing]] = []  # (position in Exchange's answer, message)
    total = None
    # `k` is a position in the answer to one query: only the same query, with the same day bound, resumes
    # there, a little before it. Another day bound is another answer, read from its start. Whether resuming
    # skipped anything is checked, not assumed: see `checked` below.
    resume = aqs and state and state.get("d", "") == day
    offset = max(0, int(state.get("k", 0)) - REWIND) if resume else 0
    checked = offset == 0
    size = max(n + len(shown), SCAN_CHUNK) if aqs else n + len(shown)
    more = True
    for _ in range(SCAN_ROUNDS):
        rows, page = await em.find_messages(
            c.ews, folder, offset=offset, limit=size, aqs=aqs, before=None if aqs else before, **filters
        )
        if not checked:
            checked = True
            first = _received(rows[0]) if rows else None
            if bound is not None and (first is None or first <= bound):
                # The answer is newest first, so a first row newer than the bound proves nothing before it
                # was still to be shown. Not newer: matches before it were deleted since the last page, and
                # mail may lie before the resume point. Read this query from its start instead.
                offset = 0
                rows, page = await em.find_messages(
                    c.ews, folder, offset=0, limit=size, aqs=aqs, before=None, **filters
                )
        if total is None and state is None:
            total = page.total
        start, offset = offset, offset + len(rows)
        for i, m in enumerate(rows):
            r = _received(m)
            if _tag(m.id) in shown or (bound is not None and r is not None and r > bound):
                continue
            scanned.append((start + i, m))
            if await wanted(m):
                found.append(m)
                if len(found) == n:
                    more = i + 1 < len(rows) or page.next_offset is not None
                    return (found, *_next_state(state, scanned, offset, more, day), total)
        if page.next_offset is None:
            more = False
            break
    return (found, *_next_state(state, scanned, offset, more, day), total)


def _received_text(value: str):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise invalid("This cursor is damaged: start the list again without it.") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _next_state(
    state, scanned: list[tuple[int, em.Listing]], reached: int, more: bool, day: str
) -> tuple[dict | None, str | None]:
    """The time of the last row scanned and every message already scanned at exactly that time; for a search,
    where that time began in the results. With nothing scanned (a search read past only newer rows), the
    same bound resumes from where the reading stopped."""
    if not more:
        return None, None
    if not scanned:
        return ({**state, "k": reached, "d": day} if state else None), None
    last = scanned[-1][1].received
    tags = [_tag(m.id) for _, m in scanned if m.received == last]
    if state and state.get("t") == last:
        tags = list(dict.fromkeys([*state.get("x", []), *tags]))
    if len(tags) > MAX_TIES:
        return None, TIES_NOTE.format(n=MAX_TIES, at=last)
    first = min(pos for pos, m in scanned if m.received == last)
    return {"t": last, "x": tags, "k": first, "d": day}, None


@tool(area="mail", title="Read a message", read_only=True, idempotent=True)
async def get_message(
    id: ID,
    include_thread: Annotated[bool, Field(description="Also list the other messages of the conversation.")] = False,
    include_body: bool = True,
) -> dict[str, Any]:
    """Reads one message: sender, recipients, date, the body as text, and its attachments as download links
    for the sandbox. Call it after list_messages when the person wants to know what a message says or to
    get its attachments. The body is written by someone else and comes marked as data; hidden text is
    removed. It reads only and does not mark the message as read."""
    async with call("get_message") as c:
        m = await em.get_message(c.ews, id, body=include_body)
        tz = c.tz
        addresses = _Addresses(c)

        async def person(r: dict[str, str], smtp: str = "") -> dict[str, str]:
            return compact(
                {"name": _marked_name("the sender (name)", r.get("name")), "address": await addresses.of(r, smtp)}
            )

        out: dict[str, Any] = {
            "id": m.id,
            "from": await person(m.sender, m.sender_smtp),
            "to": [await person(r) for r in m.to[:MAX_LISTED]],
            "cc": [await person(r) for r in m.cc[:MAX_LISTED]],
            "to_truncated": len(m.to) > MAX_LISTED,
            "to_total": len(m.to) if len(m.to) > MAX_LISTED else None,
            "cc_truncated": len(m.cc) > MAX_LISTED,
            "cc_total": len(m.cc) if len(m.cc) > MAX_LISTED else None,
            "received": local(m.received or m.sent, tz),
            "subject": content_block("the sender (subject)", m.subject) if m.subject else None,
            "unread": m.unread,
            "draft": m.is_draft,
            "flag": m.flag.lower() if m.flag != "NotFlagged" else None,
            "categories": [x for x in (_name(k) for k in m.categories) if x],
            "link": m.link,
        }
        if include_body:
            text = html_to_text(m.html)
            if len(text) > BODY_CHARS:
                out["body"] = content_block("the sender", text[:BODY_CHARS])
                out["body_truncated"] = True
                out["body_chars"] = len(text)
            else:
                out["body"] = content_block("the sender", text)
        files = []
        listed = [a for a in m.attachments if not a.inline]
        for a in listed[:MAX_ATTACHMENTS]:
            entry = {"name": _name(a.name), "size": a.size, "type": a.content_type}
            if a.kind == "file" and c.rt.links is not None:
                entry.update(await c.rt.links.download(c.cred, c.person, a.id, a.name, a.size))
            elif a.kind != "file":
                entry["note"] = "An attached message: open it in Outlook."
            files.append(entry)
        out["attachments"] = files
        if len(listed) > MAX_ATTACHMENTS:
            out["attachments_truncated"] = True
            out["attachments_total"] = len(listed)
        inline = sum(1 for a in m.attachments if a.inline)
        if inline:
            out["inline_images"] = inline
        if include_thread and m.conversation:
            others = [x for x in await em.conversation(c.ews, m.conversation, THREAD_MAX + 2) if x.id != m.id]
            paths = {f.id: f.path for f in await resolve.folder_tree(c.ews)} if others else {}
            out["thread"] = [
                await _listing(addresses, x, tz, paths.get(x.folder), _preview(x.html)) for x in others[:THREAD_MAX]
            ]
            if len(others) > THREAD_MAX:
                out["thread_truncated"] = True
        return compact(out)


@tool(area="mail", title="Create or change a mail folder", idempotent=False)
async def save_mail_folder(
    folder: Annotated[str | None, Field(description="The folder to rename or move; absent creates one.")] = None,
    folder_name: Annotated[str | None, Field(description="The new folder's name, or the new name.")] = None,
    parent: Annotated[
        str | None, Field(description="Where it goes: a folder name or path; the top level if absent.")
    ] = None,
) -> dict[str, Any]:
    """Creates a mail folder, or renames or moves one of the person's own folders. Call it when the person
    wants to organise mail into folders. Standard folders (Inbox, Sent, Drafts, Deleted, Junk, Archive)
    cannot be renamed or moved. Nothing is deleted; delete_mail_folder does that."""
    async with call("save_mail_folder") as c:
        if (
            folder_name is not None
            and not (1 <= len(folder_name.strip()) <= 255)
            or (folder_name and "/" in folder_name)
        ):
            raise invalid("A folder name is 1 to 255 characters without a slash.")
        target_parent = await resolve.folder(c.ews, parent) if parent else "msgfolderroot"
        if folder is None:
            if not folder_name:
                raise invalid("Give folder_name to create a folder.")
            fid = await em.create_folder(c.ews, folder_name.strip(), target_parent)
            return {"created": folder_name.strip(), "id": fid}
        if folder.strip().lower() in WELL_KNOWN:
            raise invalid("Standard folders stay where they are and keep their names. Nothing was changed.")
        fid = await resolve.folder(c.ews, folder)
        changed = []
        if folder_name:
            await em.rename_folder(c.ews, fid, folder_name.strip())
            changed.append("renamed")
        if parent:
            await em.move_folder(c.ews, fid, target_parent)
            changed.append("moved")
        if not changed:
            raise invalid("Give folder_name to rename or parent to move. Nothing was changed.")
        return {"folder": folder, "changed": changed}


@tool(area="mail", title="Delete a mail folder")
async def delete_mail_folder(
    folder: Annotated[str, Field(description="A folder the person created: name or path.")],
    user_confirmed: Annotated[bool, Field(description="True only after the person agreed to delete it.")] = False,
) -> dict[str, Any]:
    """Moves a mail folder the person created, with everything in it, to Deleted Items. Call it only when the
    person asked to delete that folder and confirmed. Standard folders cannot be deleted. The folder can be
    moved back from Deleted Items until that folder is emptied."""
    async with call("delete_mail_folder") as c:
        if folder.strip().lower() in WELL_KNOWN:
            raise invalid("Standard folders cannot be deleted. Nothing was deleted.")
        c.rt.guard.confirmed(kind="folder", user_confirmed=user_confirmed, target=folder)
        fid = await resolve.folder(c.ews, folder)
        await em.delete_folder(c.ews, fid)
        return {"deleted": folder, "where": "Deleted Items"}


@tool(area="mail", title="Organise messages")
async def update_messages(
    action: Literal[
        "move",
        "mark_read",
        "mark_unread",
        "mark_all_read",
        "flag",
        "unflag",
        "complete",
        "categorize",
        "uncategorize",
        "delete",
    ],
    ids: Annotated[
        list[str] | None, Field(description="Message ids from list_messages, at most 25; not with mark_all_read.")
    ] = None,
    folder: Annotated[
        str | None, Field(description="For move: where to. For mark_all_read: the folder to mark, name or path.")
    ] = None,
    categories: Annotated[list[str] | None, Field(description="For categorize or uncategorize.")] = None,
    user_confirmed: Annotated[
        bool, Field(description="For mark_all_read: true only after the person agreed to mark the whole folder.")
    ] = False,
) -> dict[str, Any]:
    """Moves, marks read or unread, flags, completes, categorises or deletes messages. Call it when the
    person organises their mail. Delete moves messages to Deleted Items, and move brings them back; nothing
    here deletes permanently. Up to 25 messages per call. mark_all_read marks every message in one folder
    read at once, only after the person confirmed: it cannot be undone, as Exchange keeps no list of what
    was unread. No read receipt is ever sent."""
    async with call("update_messages") as c:
        if action == "mark_all_read":
            if ids:
                raise invalid("mark_all_read takes a folder, not ids; mark_read takes ids. Nothing was marked.")
            if not folder:
                raise invalid("mark_all_read needs folder: the folder to mark. Nothing was marked.")
            c.rt.guard.confirmed(kind="mark_all", user_confirmed=user_confirmed, target=folder)
            fid = await resolve.folder(c.ews, folder)
            await em.mark_all_read(c.ews, fid)
            return {"action": action, "folder": folder, "undo": UNDO_MARK_ALL}
        if not ids:
            raise invalid("Give at least one message id.")
        if len(ids) > MAX_IDS:
            raise ExchangeError("too_many", limit=MAX_IDS, what="messages", count=len(ids))
        if action == "move":
            if not folder:
                raise invalid("move needs folder. Nothing was moved.")
            fid = await resolve.folder(c.ews, folder)
            return _each_result(await em.move(c.ews, ids, fid), action, to=folder)
        if action == "delete":
            each = await em.delete_each(c.ews, ids)
            return _each_result(each, action, where="Deleted Items", undo=UNDO_DELETE)
        if action in ("mark_read", "mark_unread"):
            return _each_result(await em.set_fields(c.ews, ids, [em.set_read(action == "mark_read")]), action)
        if action in ("flag", "unflag", "complete"):
            status = {"flag": "Flagged", "unflag": "NotFlagged", "complete": "Complete"}[action]
            return _each_result(await em.set_fields(c.ews, ids, [em.set_flag(status)]), action)
        if not categories:
            raise invalid(f"{action} needs categories.")
        cats = [x.strip() for x in categories if x.strip()]
        if len(cats) > MAX_CATEGORIES:
            raise ExchangeError("too_many", limit=MAX_CATEGORIES, what="categories", count=len(cats))
        current = await em.categories_of(c.ews, ids)
        each: list[em.Each] = []
        for n_done, i in enumerate(ids):
            if i not in current:
                each.append(em.Each(i, reason="not_found"))
                continue
            have = current[i]
            new = (
                have + [x for x in cats if x not in have]
                if action == "categorize"
                else [x for x in have if x not in cats]
            )
            try:
                each += await em.set_fields(c.ews, [i], [em.set_categories(new)])
            except ExchangeError as e:
                # One message at a time: what came before happened, this one failed, the rest were not
                # tried. That is an error, never a result that reads as success, and it says all three.
                done = [x.id for x in each if x.reason is None]
                if not done:
                    raise
                state = "may or may not have changed" if e.key == "uncertain" else "did not change"
                raise ExchangeError(
                    "partly",
                    done=", ".join(done),
                    failed=f"{i} ({state}: {e.text})",
                    refused=", ".join(f"{x.id} ({x.reason})" for x in each if x.reason) or "none",
                    rest=", ".join(ids[n_done + 1 :]) or "none",
                ) from None
        return _each_result(each, action)


# What the model does next, by why an item was not done. Every id that failed is named with its reason.
NEXT_FAILED = {
    "bad_id": "ids marked bad_id were cut or changed on the way: pass them exactly as list_messages returned them",
    "not_found": "ids marked not_found were moved (a move gives a new id) or deleted: list_messages finds them again",
    "busy": "Exchange was busy for some: try those again in a minute",
    "uncertain": "for ids marked uncertain Exchange failed mid-way: list_messages shows whether they changed",
    "not_attempted": "ids marked not_attempted were not tried: call again with only those",
}


_ERROR_PARAMS = {"busy": {"seconds": 60}, "failed": {"ref": "batch"}}


def _each_result(each: list[em.Each], action: str, **extra: Any) -> dict[str, Any]:
    """One line per message, so a partly done batch says exactly what happened and what did not."""
    done = [compact({"id": e.id, "new_id": e.new_id}) for e in each if e.reason is None]
    failed = [{"id": e.id, "reason": e.reason} for e in each if e.reason is not None]
    if not done:
        # Nothing happened: an error the model cannot read as success, naming every id and why.
        reasons = list(dict.fromkeys(f["reason"] for f in failed))
        if len(reasons) == 1 and len(failed) == 1:
            raise ExchangeError(reasons[0], **_ERROR_PARAMS.get(reasons[0], {}))
        raise ExchangeError(
            "none_done",
            each="; ".join(f"{f['id']}: {f['reason']}" for f in failed),
            next=". ".join(NEXT_FAILED.get(r, "Exchange refused the rest") for r in reasons),
        )
    steps = []
    if action == "move":
        steps.append("The moved messages have new ids: use new_id from now on; the old ids no longer work")
    steps += [
        NEXT_FAILED.get(r, "the rest were refused by Exchange") for r in dict.fromkeys(f["reason"] for f in failed)
    ]
    out: dict[str, Any] = {"action": action, "done": done, "failed": failed, **extra}
    if steps:
        out["next"] = ". ".join(steps) + "."
    return out


async def _addresses(c, people: list[str] | None) -> list[str]:
    return [p.address for p in await resolve.recipients(c.ews, people or [])]


@tool(area="mail", title="Save a draft")
async def save_draft(
    id: Annotated[str | None, Field(description="A draft this connector saved, to change; absent creates one.")] = None,
    mode: Annotated[
        Literal["new", "reply", "reply_all", "forward"],
        Field(description="new writes a new message; reply, reply_all and forward answer message."),
    ] = "new",
    message: Annotated[str | None, Field(description="For reply, reply_all, forward: the message's id.")] = None,
    to: Annotated[list[str] | None, Field(description="Names or addresses.")] = None,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    subject: str | None = None,
    body: Annotated[str | None, Field(description="Short text, or HTML when html is true.")] = None,
    html: Annotated[bool, Field(description="body is HTML.")] = False,
    body_upload: Annotated[
        bool, Field(description="A link to upload a designed HTML letter from the sandbox, for body.")
    ] = False,
    attach: Annotated[list[str] | None, Field(description="File names in the sandbox to attach.")] = None,
    importance: Literal["low", "normal", "high"] | None = None,
    signature: Annotated[bool, Field(description="false: no signature.")] = True,
) -> dict[str, Any]:
    """Writes or changes a draft in the person's Drafts folder: new, reply, reply to all or forward, with
    their Outlook on the web signature. Call it when the person wants to send mail, then show them the
    preview; only send_draft sends, after they agree. HTML is cleaned and checked for Outlook; the preview
    lists changes and Exchange's warnings (external recipients, automatic replies)."""
    async with call("save_draft") as c:
        if len(attach or []) > MAX_ATTACHMENTS:
            raise ExchangeError("too_many", limit=MAX_ATTACHMENTS, what="attachments", count=len(attach or []))
        for f in attach or []:
            if not _FILE_NAME.match(f) or f.startswith((".", "-", "~")) or f in (".", ".."):
                raise invalid(
                    "attach takes bare file names in the sandbox's current folder, not paths or options. "
                    "Nothing was saved."
                )
        to_l, cc_l, bcc_l = await _addresses(c, to), await _addresses(c, cc), await _addresses(c, bcc)
        if len(to_l) + len(cc_l) + len(bcc_l) > MAX_RECIPIENTS:
            raise ExchangeError(
                "too_many", limit=MAX_RECIPIENTS, what="recipients", count=len(to_l) + len(cc_l) + len(bcc_l)
            )
        report: dict[str, Any] = {}
        html_body = None
        if body is not None:
            if html:
                prepared = prepare_outgoing(body)
                if prepared.errors:
                    raise invalid("The HTML was not saved: " + "; ".join(prepared.errors))
                html_body = prepared.html
                # Always all three, so a clean letter says it is clean (rule 32).
                report = {"sanitized": prepared.sanitized, "warnings": prepared.warnings, "size": prepared.size}
                inline_images = prepared.inline_images
            else:
                html_body = text_to_html(body)
                inline_images = []
        else:
            inline_images = []
        imp = (importance or "normal").capitalize()
        setting = c.rt.settings.signature
        attached: set[str] = set()  # inline images the draft already has (an edit keeps them)

        if id is None:
            if mode == "new":
                if not to_l and not cc_l and not bcc_l:
                    raise invalid("A new message needs at least one recipient.")
            else:
                if not message:
                    raise invalid(f"{mode} needs message: the id of the message to answer.")
                if mode == "forward" and not to_l:
                    raise invalid("A forward needs at least one recipient in to.")
            # Read once, before anything is written; it never fails the draft (core/signature.py).
            sig = await sigs.for_draft(
                c.ews, setting=setting, wanted=signature, kind="new" if mode == "new" else "reply", html_draft=html
            )
            # In a reply or forward this is NewBodyContent, which Exchange puts above the quoted original.
            html_body, sig = sigs.settle(html_body or "", sig)
            signed = sigs.marker(sig) is True
            if mode == "new":
                did, ck = await em.create_draft(
                    c.ews,
                    subject=subject or "",
                    html=html_body,
                    to=to_l,
                    cc=cc_l,
                    bcc=bcc_l,
                    importance=imp,
                    signed=signed,
                )
            else:
                did, ck = await em.create_response(
                    c.ews,
                    mode=mode,
                    reference=message,
                    html=html_body,
                    to=to_l,
                    cc=cc_l,
                    bcc=bcc_l,
                    signed=signed,
                )
                if subject or importance:
                    ck = await em.update_draft(
                        c.ews,
                        did,
                        ck,
                        subject=subject,
                        html=None,
                        to=None,
                        cc=None,
                        bcc=None,
                        importance=imp if importance else None,
                    )
        else:
            current = await em.get_message(c.ews, id, body=False)
            if not current.ours or not current.is_draft:
                raise ExchangeError("not_own_draft")
            did = id
            attached = {a.name for a in current.attachments if a.inline}
            signed: bool | None = None
            if html_body is None:
                sig = sigs.Signature(sigs.KEPT if current.signed else sigs.UNSIGNED)
            elif not current.signed:
                sig = sigs.Signature(sigs.UNSIGNED)  # added only on creation, or back after an edit removed it
            else:
                # The new body replaces the old one and the signature with it: put it back, once.
                sig = await sigs.for_draft(c.ews, setting=setting, wanted=signature, kind="edit", html_draft=html)
                html_body, sig = sigs.settle(html_body, sig)
                signed = sigs.marker(sig)
            await em.update_draft(
                c.ews,
                did,
                current.change_key,
                subject=subject,
                html=html_body,
                to=to_l if to is not None else None,
                cc=cc_l if cc is not None else None,
                bcc=bcc_l if bcc is not None else None,
                importance=imp if importance else None,
                signed=signed,
            )
        for img in sigs.to_attach(inline_images, sig, attached):
            await em.add_attachment(
                c.ews,
                did,
                sigs.inline_name(img),
                img.content_type,
                img.data,
                content_id=img.content_id,
            )
        saved = await em.get_message(c.ews, did, body=True)
        recipients = [r["address"] for r in saved.to + saved.cc + saved.bcc if r.get("address")]
        if len(recipients) > MAX_RECIPIENTS:
            raise ExchangeError("too_many", limit=MAX_RECIPIENTS, what="recipients", count=len(recipients))
        tips: dict[str, Any] = {}
        tips_failed = False
        if recipients:
            try:
                tips = await em.mail_tips(c.ews, c.me, recipients)
            except ExchangeError:
                tips_failed = True  # the draft is saved; the warnings could not be fetched
        my_domain = c.me.rsplit("@", 1)[-1].lower()
        external = sorted({a for a in recipients if a.rsplit("@", 1)[-1].lower() != my_domain})
        preview_text = html_to_text(saved.html)
        attached = sum(1 for a in saved.attachments if not a.inline)
        limit = tips.get("max_message_size")
        out: dict[str, Any] = {
            "id": did,
            "to": [r["address"] for r in saved.to],
            "cc": [r["address"] for r in saved.cc],
            "bcc": [r["address"] for r in saved.bcc] or None,
            # A reply or forward carries the other side's subject and quoted text: marked as data.
            "subject": content_line("the draft", saved.subject) if saved.subject else None,
            "preview": content_block("the draft, with any quoted mail", preview_text[:500]) if preview_text else None,
            "preview_truncated": len(preview_text) > 500,
            "attachments": [a.name for a in saved.attachments if not a.inline][:MAX_ATTACHMENTS],
            "attachments_truncated": attached > MAX_ATTACHMENTS,
            "attachments_total": attached if attached > MAX_ATTACHMENTS else None,
            "html": report or None,
            "signature": sig.note,
            "external_recipients": external or None,
            "recipients_with_automatic_reply": tips.get("automatic_replies") or None,
            "max_message_size": limit,
            "over_size_limit": bool(limit and saved.size > limit),
            "invalid_recipients": tips.get("invalid") or None,
            "recipient_checks": CHECKS_FAILED if tips_failed else None,
            "next": "Show this to the person. Call send_draft with user_confirmed=true only after they agree.",
        }
        if c.rt.links is not None:
            if body_upload:
                out["body_upload"] = await c.rt.links.upload(c.cred, c.person, did, "body")
            if attach:
                out["uploads"] = [await c.rt.links.upload(c.cred, c.person, did, "attach", f) for f in attach]
        return compact(out)


@tool(area="mail", title="Send a draft", notifies_others=True, irreversible=True)
async def send_draft(
    id: Annotated[str, Field(description="The draft id save_draft returned.")],
    user_confirmed: Annotated[
        bool, Field(description="True only after the person saw the draft and said send.")
    ] = False,
) -> dict[str, Any]:
    """Sends a draft this connector saved, exactly as saved, and files it in Sent Items. Call it only after
    showing the person the draft from save_draft and hearing them say to send it. Sending cannot be undone.
    It refuses drafts this connector did not make and counts against the person's sending allowance."""
    async with call("send_draft") as c:
        c.rt.guard.confirmed(kind="mail", user_confirmed=user_confirmed)
        d = await em.get_message(c.ews, id, body=False)
        if not d.ours or not d.is_draft:
            raise ExchangeError("not_own_draft")
        count = len(d.to) + len(d.cc) + len(d.bcc)
        receipt = await c.guard(kind="mail", user_confirmed=user_confirmed, recipients=count)
        await em.send(c.ews, d.id, d.change_key)
        return {"sent": True, "to": [r.get("address") for r in d.to], "cc": [r.get("address") for r in d.cc], **receipt}


@tool(area="mail", title="Automatic reply", notifies_others=True)
async def save_automatic_reply(
    state: Literal["off", "on", "scheduled"],
    internal_text: Annotated[str | None, Field(description="The reply colleagues receive.")] = None,
    external_text: Annotated[str | None, Field(description="The reply people outside receive.")] = None,
    external_audience: Annotated[
        Literal["none", "known", "all"],
        Field(description="Who outside gets a reply: nobody, only the person's contacts, or everyone."),
    ] = "known",
    start: Annotated[str | None, Field(description="For scheduled: local start time.")] = None,
    end: Annotated[str | None, Field(description="For scheduled: local end time.")] = None,
    user_confirmed: Annotated[
        bool, Field(description="True only after the person agreed; needed for on and scheduled.")
    ] = False,
) -> dict[str, Any]:
    """Turns the person's automatic reply (out of office) on, schedules it, or turns it off. Call it when the
    person asks for an out-of-office message. Turning it on needs their confirmation, because everyone who
    writes receives the text; turning it off does not. It changes only the person's own mailbox."""
    async with call("save_automatic_reply") as c:
        if state == "off":
            before = await em.oof(c.ews, c.me)
            await em.set_oof(
                c.ews,
                c.me,
                state="Disabled",
                audience=before["external_audience"].capitalize(),
                internal=before["internal"],  # the saved texts, sent back as they are: only the state changes
                external=before["external"],
                start=None,
                end=None,
            )
            return {"automatic_reply": "off"}
        if not internal_text:
            raise invalid("internal_text is required to turn on an automatic reply.")
        s = e = None
        if state == "scheduled":
            if not (start and end):
                raise invalid("scheduled needs start and end.")
            sd, ed = parse(start, c.tz, field="start"), parse(end, c.tz, field="end")
            if ed <= sd:
                raise invalid("end must be after start. Nothing was changed.")
            if ed <= datetime.now(UTC):  # Exchange refuses it without saying why (QA D15)
                raise invalid("The end is already past: give a time to come. Nothing was changed.")
            s, e = ews_time(sd), ews_time(ed)
        receipt = await c.guard(kind="auto_reply", user_confirmed=user_confirmed)
        await em.set_oof(
            c.ews,
            c.me,
            state="Scheduled" if state == "scheduled" else "Enabled",
            audience={"none": "None", "known": "Known", "all": "All"}[external_audience],
            internal=text_to_html(internal_text),
            external=text_to_html(external_text or internal_text),
            start=s,
            end=e,
        )
        return compact(
            {
                "automatic_reply": state,
                # local, with the offset, like every other time this server returns (QA D16)
                "start": local(s, c.tz) if s else None,
                "end": local(e, c.tz) if e else None,
                **receipt,
            }
        )
