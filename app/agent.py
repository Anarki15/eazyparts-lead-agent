"""The agent brain: one Claude tool-use loop per customer message."""
from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .catalogue import STORE_URL, Catalogue, checkout_link
from .leads import format_card, save_lead
from .prompt import SYSTEM_PROMPT, time_note
from .tracking import Tracker, is_opt_out_reason

MODEL = os.getenv("AGENT_MODEL", "claude-haiku-4-5")
MAX_TOOL_ROUNDS = 10
# Messages of history sent to Claude on each call. Every call re-sends this, so it is the main cost driver
# (Nov 2026: ~1,700 customer messages/day). Key facts survive trimming via the lead summary (lead_note).
MAX_HISTORY = int(os.getenv("MAX_HISTORY", "16"))
TRIM_STEP = int(os.getenv("TRIM_STEP", "6"))
DB_PATH = Path(os.getenv("AGENT_DB", Path(__file__).resolve().parent.parent / "data" / "conversations.db"))
PHOTO_DIR = DB_PATH.parent / "photos"
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
PHOTO_KEEP_DAYS = float(os.getenv("PHOTO_KEEP_DAYS", "30"))
log = logging.getLogger("eazyparts.agent")


def _safe(fn, *args, **kwargs):
    """Run a record-keeping call; log and carry on if it fails (e.g. disk full) instead of dropping the reply."""
    try:
        return fn(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        log.error("%s failed (customer still gets a reply): %s", getattr(fn, "__name__", fn), e)
        return None


def cleanup_photos(keep_days: float = PHOTO_KEEP_DAYS, root: Path | None = None) -> int:
    """Delete customer photo copies older than keep_days. They are only for the staff dashboard; the originals
    stay in Chatwoot. Without this the 1 GB disk filled up (28 Oct 2026). Returns the number of files removed."""
    root = root or PHOTO_DIR
    if keep_days <= 0 or not root.exists():
        return 0
    cutoff = time.time() - keep_days * 86400
    removed = 0
    for f in root.glob("*/*"):
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError as e:
            log.warning("could not delete old photo %s: %s", f, e)
    for d in root.iterdir():
        try:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    if removed:
        log.info("deleted %s customer photos older than %s days", removed, keep_days)
    return removed

TOOLS = [
    {
        "name": "search_stock",
        "description": "Search live eAZyparts Shopify stock. ALWAYS pass make + model + part (+ side, year). Add vin and/or part_number when known: they only narrow and rank results, they never replace make/model. Searches 2 years either side of the year given.",
        "input_schema": {
            "type": "object",
            "properties": {
                "make": {"type": "string", "description": "e.g. Toyota"},
                "model": {"type": "string", "description": "Model family as listed, e.g. Hilux, C-Class, 3 Series, Polo (not the engine variant like C200 or 320i)"},
                "chassis": {"type": "string", "description": "Chassis/generation code when the make uses them in listings: Mercedes W-code (W204, W205), BMW E/F/G code (E90, F30, G20). Work it out from model + year if you're confident."},
                "year": {"type": "integer"},
                "part": {"type": "string", "description": "e.g. headlight, front bumper, left door mirror"},
                "side": {"type": "string", "description": "left/right and/or front/rear, if relevant"},
                "part_number": {"type": "string"},
                "vin": {"type": "string"},
                "limit": {"type": "integer", "description": "How many results to show (default 5, max 8)"},
            },
            "required": ["make", "model", "part"],
        },
    },
    {
        "name": "search_parts_list",
        "description": "Search stock for SEVERAL parts for one vehicle in one go (a typed list, or a photo of a parts "
                       "list / quote / insurer parts order). Returns the best 2 matches per part, or not found.",
        "input_schema": {
            "type": "object",
            "properties": {
                "make": {"type": "string"}, "model": {"type": "string"}, "year": {"type": "integer"},
                "chassis": {"type": "string"}, "vin": {"type": "string"},
                "parts": {"type": "array", "description": "One entry per line of the list",
                          "items": {"type": "object", "properties": {
                              "part": {"type": "string", "description": "Plain part name, e.g. 'front bumper cover', 'bonnet emblem'"},
                              "side": {"type": "string", "description": "left/right/front/rear if the line says so (L/F = left front, R/F = right front)"},
                              "part_number": {"type": "string"},
                              "list_text": {"type": "string", "description": "The line exactly as written on the list"}},
                              "required": ["part"]}},
            },
            "required": ["make", "model", "parts"],
        },
    },
    {
        "name": "get_product",
        "description": "Get one product's details AND see its main photo. Use it when the customer pastes a product link "
                       "from eazyparts.co.za, and before you say a part looks like the customer's photo.",
        "input_schema": {"type": "object", "properties": {
            "variant_id": {"type": "integer", "description": "From search_stock results"},
            "link": {"type": "string", "description": "A product link or handle, e.g. https://eazyparts.co.za/products/li-636"}}},
    },
    {
        "name": "make_checkout_link",
        "description": "Create ONE checkout link for everything the customer chose. For several parts, put every part in "
                       "items so they all land in the same cart. Shipping is chosen at checkout.",
        "input_schema": {
            "type": "object",
            "properties": {
                "items": {"type": "array", "description": "Every part the customer wants to buy",
                          "items": {"type": "object", "properties": {
                              "variant_id": {"type": "integer"}, "quantity": {"type": "integer", "default": 1}},
                              "required": ["variant_id"]}},
                "variant_id": {"type": "integer", "description": "Shortcut for a single part"},
                "quantity": {"type": "integer", "default": 1}},
        },
    },
    {
        "name": "save_lead_card",
        "description": "Save/update the lead card for staff and the Google Sheets tracker. Call before hand_over, and when a checkout link is sent.",
        "input_schema": {
            "type": "object",
            "properties": {
                "customer_name": {"type": "string"}, "make": {"type": "string"}, "model": {"type": "string"},
                "year": {"type": "string"}, "vin": {"type": "string"}, "part": {"type": "string"},
                "side": {"type": "string"}, "part_number": {"type": "string"},
                "photos": {"type": "string", "description": "What the customer's photos show (disc, part, etc.)"},
                "preference": {"type": "string", "enum": ["OEM only", "Alternative or used is fine", "Show me both", "Not asked yet"]},
                "delivery_town": {"type": "string"},
                "stock_result": {"type": "string", "description": "What you searched and the closest matches"},
                "outcome": {"type": "string", "enum": ["checkout link sent", "sourcing request", "handover", "in progress"]},
            },
        },
    },
    {
        "name": "hand_over",
        "description": "Pass the chat to a human. The agent then stays silent in this conversation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
                "priority": {"type": "string", "enum": ["normal", "high", "urgent"]},
            },
            "required": ["reason", "priority"],
        },
    },
]


@dataclass
class Conversation:
    id: str
    channel: str = "test"
    customer_name: str = ""
    phone: str = ""
    campaign: str = ""
    messages: list = field(default_factory=list)
    lead: dict = field(default_factory=dict)
    handed_over: bool = False
    context: str = ""  # e.g. what the customer filled in on a Meta lead form


class Store:
    """Tiny SQLite store for conversation state."""

    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.lock = threading.Lock()
        self.db.execute("CREATE TABLE IF NOT EXISTS conv (id TEXT PRIMARY KEY, data TEXT)")

    def load(self, conv_id: str) -> Conversation | None:
        with self.lock:
            row = self.db.execute("SELECT data FROM conv WHERE id=?", (conv_id,)).fetchone()
        return Conversation(**json.loads(row[0])) if row else None

    def save(self, c: Conversation) -> None:
        with self.lock:
            self.db.execute("REPLACE INTO conv VALUES (?,?)", (c.id, json.dumps(c.__dict__)))
            self.db.commit()


@dataclass
class TurnResult:
    replies: list[str]
    handed_over: bool = False
    handover_reason: str = ""
    priority: str = ""
    lead_note: str = ""
    opted_out: bool = False  # customer said STOP / not interested: label it, but it's not a job for staff


STOP_REPLY = ("No problem, we won't send you any more reminders. If you need a part later, just message us here. 👍")


_conv_locks: dict[str, threading.Lock] = {}
_conv_locks_guard = threading.Lock()


def conv_lock(conv_id: str) -> threading.Lock:
    """One lock per chat, so messages sent seconds apart are answered one after the other, never in parallel."""
    with _conv_locks_guard:
        return _conv_locks.setdefault(conv_id, threading.Lock())


def photo_url(url: str, width: int = 800) -> str:
    """Ask Shopify's image CDN for a smaller copy (cheaper for the AI to look at)."""
    if "cdn.shopify.com" not in url:
        return url
    return url + ("&" if "?" in url else "?") + f"width={width}"


class Agent:
    def __init__(self, client=None, catalogue: Catalogue | None = None, store: Store | None = None,
                 tracker: Tracker | None = None):
        if client is None:
            import anthropic
            client = anthropic.Anthropic()
        self.client = client
        self.catalogue = catalogue or Catalogue()
        self.store = store or Store()
        self.tracker = tracker or Tracker(self.store_path().parent / "tracking.db")

    def store_path(self) -> Path:
        return DB_PATH

    def save_photo(self, conv_id: str, data_b64: str, media_type: str) -> str:
        """Keep a copy of every customer photo so staff can see it on the dashboard. Returns the file name."""
        folder = PHOTO_DIR / conv_id
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{int(time.time() * 1000)}.{IMAGE_TYPES.get(media_type, 'jpg')}"
        (folder / name).write_bytes(base64.b64decode(data_b64))
        return name

    # ---------- tools ----------
    def _run_tool(self, conv: Conversation, name: str, args: dict, result: TurnResult) -> dict:
        if name == "search_stock":
            args = {k: v for k, v in args.items() if v not in (None, "")}
            out = self.catalogue.search(**args)
            conv.lead["stock_result"] = (
                "; ".join(r["title"] for r in out["results"]) if out["found"] else f"no match for {args}"
            )
            if not out.get("catalogue_unavailable"):
                _safe(self.tracker.stock_search, conv.id, args, out["found"], conv.lead["stock_result"])
            return out
        if name == "search_parts_list":
            base = {k: args.get(k) for k in ("make", "model", "year", "chassis", "vin") if args.get(k)}
            lines, found_titles = [], []
            for i, it in enumerate(args.get("parts") or [], 1):
                q = dict(base, part=it.get("part", ""), side=it.get("side", ""), part_number=it.get("part_number", ""), limit=2)
                r = self.catalogue.search(**{k: v for k, v in q.items() if v not in (None, "")})
                if r.get("catalogue_unavailable"):
                    return r
                slim = lambda x: {k: x[k] for k in ("title", "price_zar", "condition", "origin", "product_url", "variant_id", "match")}
                line = {"line": i, "asked": it.get("list_text") or " ".join(filter(None, [it.get("side"), it.get("part")])),
                        "found": r["found"], "options": [slim(x) for x in r["results"]]}
                if not r["found"] and r.get("other_side_or_position"):
                    line["other_side_only"] = [slim(x) for x in r["other_side_or_position"][:1]]
                lines.append(line)
                if r["found"]:
                    found_titles.append(r["results"][0]["title"])
            n_found = sum(1 for l in lines if l["found"])
            conv.lead["stock_result"] = f"list of {len(lines)}: {n_found} in stock; " + "; ".join(found_titles)[:250]
            _safe(self.tracker.stock_search, conv.id, base | {"part": f"{len(lines)}-part list"}, n_found > 0, conv.lead["stock_result"])
            return {"summary": f"{n_found} of {len(lines)} parts in stock", "lines": lines}
        if name == "get_product":
            ref = args.get("variant_id") or args.get("link") or ""
            p = self.catalogue.find(ref)
            if not p:
                return {"error": "Not found or no longer in stock (used parts sell quickly). Say so and offer to search again."}
            return p.summary("lookup", "high") | {"tags": p.tags, "photo_attached": bool(p.image)}
        if name == "make_checkout_link":
            wanted = list(args.get("items") or [])
            if args.get("variant_id"):
                wanted.append({"variant_id": args["variant_id"], "quantity": args.get("quantity", 1)})
            lines, sold_out, seen = [], [], set()
            for it in wanted:
                vid = int(it.get("variant_id") or 0)
                if vid in seen:
                    continue
                seen.add(vid)
                p = self.catalogue.get(vid)
                if not p or not self.catalogue.still_available(p):
                    sold_out.append(p.title if p else str(vid))
                    continue
                lines.append((p, max(1, int(it.get("quantity") or 1))))
            if not lines:
                return {"error": "Sold out: " + ", ".join(sold_out) + ". Apologise, then offer to search again or start a sourcing request."}
            conv.lead["outcome"] = "checkout link sent"
            if len(lines) == 1:
                url = checkout_link(lines[0][0].variant_id, lines[0][1], conv.id)
            else:
                cart = ",".join(f"{p.variant_id}:{q}" for p, q in lines)
                url = f"{STORE_URL}/cart/{cart}?attributes[lead_id]={conv.id}&ref=wa-agent"
            for p, q in lines:
                _safe(self.tracker.checkout_sent, conv.id, " + ".join(x.title for x, _ in lines), url, p.variant_id)
            out = {"checkout_url": url,
                   "items": [{"title": p.title, "quantity": q, "price_zar": p.price} for p, q in lines],
                   "total_zar": round(sum(p.price * q for p, q in lines), 2),
                   "note": "All items are in this one link. Delivery calculated at checkout, or collect in Bloemfontein."}
            if sold_out:
                out["sold_out_not_included"] = sold_out
            return out
        if name == "save_lead_card":
            conv.lead.update({k: v for k, v in args.items() if v})
            return {"ok": True}
        if name == "hand_over" and is_opt_out_reason(args.get("reason", "")):
            # Not a handover: staff have nothing to do, and the agent should still answer if they come back.
            result.opted_out = True
            _safe(self.tracker.opted_out, conv.id, args.get("reason") or "opt-out")
            return {"ok": True, "note": "Reminders are off for this customer. Don't message them again unless they write."}
        if name == "hand_over":
            conv.handed_over = True
            result.handed_over = True
            result.handover_reason = args["reason"]
            result.priority = args["priority"]
            card = {**conv.lead, "lead_id": conv.id, "channel": conv.channel,
                    "customer_name": conv.lead.get("customer_name") or conv.customer_name,
                    "phone": conv.phone, "campaign": conv.campaign,
                    "handover_reason": args["reason"], "priority": args["priority"],
                    "outcome": conv.lead.get("outcome") or ("sourcing request" if "sourcing" in args["reason"] else "handover")}
            saved = save_lead(card)
            result.lead_note = format_card(saved["row"])
            _safe(self.tracker.handed_over, conv.id, args["reason"], args["priority"], card)
            return {"ok": True, "google_sheet": saved["google_sheet"]}
        return {"error": f"unknown tool {name}"}

    # ---------- main turn ----------
    def handle(self, conv_id: str, text: str = "", image_urls: list[str] | None = None,
               channel: str = "test", customer_name: str = "", phone: str = "", campaign: str = "",
               context: str = "", images: list[dict] | None = None, account_id: str = "") -> TurnResult:
        """images: [{"data": <base64>, "media_type": "image/jpeg"}] (photos the customer sent)."""
        with conv_lock(conv_id):
            return self._handle(conv_id, text, image_urls, channel, customer_name, phone, campaign, context,
                                images, account_id)

    def _handle(self, conv_id, text, image_urls, channel, customer_name, phone, campaign, context, images,
                account_id) -> TurnResult:
        conv = self.store.load(conv_id) or Conversation(id=conv_id, channel=channel, customer_name=customer_name,
                                                        phone=phone, campaign=campaign, context=context)
        # Record-keeping (tracking DB, photo copies) must never stop the customer getting an answer:
        # on 28 Oct 2026 a full disk made every one of these writes fail and the bot went silent.
        _safe(self.tracker.lead_started, conv_id, channel, customer_name, phone, account_id)
        photo_names = []
        for im in images or []:
            name = _safe(self.save_photo, conv_id, im["data"], im.get("media_type", "image/jpeg"))
            if name:
                photo_names.append(name)
        said = _safe(self.tracker.customer_message, conv_id, text, photo_names)
        if conv.handed_over:
            return TurnResult(replies=[], handed_over=True)  # staff are handling it
        if said == "opt-out" and not images:
            # STOP is handled in code with a fixed reply, so it can't be "confirmed" without actually stopping.
            conv.messages.append({"role": "user", "content": [{"type": "text", "text": text}]})
            conv.messages.append({"role": "assistant", "content": [{"type": "text", "text": STOP_REPLY}]})
            _safe(self.tracker.agent_message, conv.id, STOP_REPLY)
            _safe(self.store.save, conv)
            return TurnResult(replies=[STOP_REPLY], opted_out=True)

        # Things that change every turn (time, office hours, what we already know) go INTO this customer message,
        # not into the system prompt. The system prompt and the stored history then stay byte-for-byte the same
        # from call to call, so Anthropic's prompt cache can re-read them at 0.1x instead of re-writing at 1.25x.
        # (Dec 2026: with the time in the system prompt, every call missed the cache: ~75% of the API bill was
        # cache writes and almost nothing was read back.)
        note = time_note()
        if conv.customer_name:
            note += f"\nCustomer name from the platform: {conv.customer_name}."
        if conv.context:
            note += f"\nAlready known about this lead (don't re-ask): {conv.context}"
        lead = lead_note(conv.lead)
        if lead:
            note += f"\nCollected so far in this chat (older messages may be trimmed; don't re-ask): {lead}"
        content = [{"type": "text", "text": f"[Context for this message, not from the customer]\n{note}"}]
        for url in image_urls or []:
            content.append({"type": "image", "source": {"type": "url", "url": url}})
        for im in images or []:
            content.append({"type": "image", "source": {"type": "base64", "media_type": im.get("media_type", "image/jpeg"),
                                                        "data": im["data"]}})
        content.append({"type": "text", "text": text or "(customer sent a photo)"})
        conv.messages.append({"role": "user", "content": content})

        result = TurnResult(replies=[], opted_out=(said == "decline"))
        # Fixed instructions only: identical on every call (see the note on the customer message above).
        system = [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]

        for _ in range(MAX_TOOL_ROUNDS):
            resp = self.client.messages.create(
                model=MODEL, max_tokens=2000, tools=TOOLS, system=system,
                messages=with_cache_point(trim_history(conv.messages)),
            )
            log_usage(conv.id, getattr(resp, "usage", None))
            blocks = [b.model_dump(exclude_none=True) if hasattr(b, "model_dump") else b for b in resp.content]
            conv.messages.append({"role": "assistant", "content": blocks})
            texts = [b["text"] for b in blocks if b["type"] == "text" and b["text"].strip()]
            result.replies.extend(texts)
            for t in texts:
                _safe(self.tracker.agent_message, conv.id, t)
            tool_uses = [b for b in blocks if b["type"] == "tool_use"]
            if not tool_uses:
                break
            tool_results = []
            for tu in tool_uses:
                out = self._run_tool(conv, tu["name"], tu["input"] or {}, result)
                content = [{"type": "text", "text": json.dumps(out)}]
                if tu["name"] == "get_product" and out.get("image"):
                    content.append({"type": "image", "source": {"type": "url", "url": photo_url(out["image"])}})
                tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": content})
            conv.messages.append({"role": "user", "content": tool_results})

        # Photos are big: once Claude has looked at them, keep only a note in the stored history.
        for m in conv.messages:
            if m["role"] == "user" and isinstance(m["content"], list):
                m["content"] = [c if c.get("type") != "image" or c["source"].get("type") != "base64"
                                else {"type": "text", "text": "[customer photo - already viewed above; details are in your replies/lead card]"}
                                for c in m["content"]]
                for c in m["content"]:  # product photos seen via get_product: keep only a note
                    if c.get("type") == "tool_result" and isinstance(c.get("content"), list):
                        c["content"] = [x if x.get("type") != "image"
                                        else {"type": "text", "text": "[product photo - already viewed]"}
                                        for x in c["content"]]
        _safe(self.store.save, conv)
        return result


    def record_agent_text(self, conv_id: str, text: str) -> None:
        """Add a message sent outside a normal turn (e.g. a follow-up) to the chat history, so the agent knows it said it."""
        conv = self.store.load(conv_id)
        if not conv:
            return
        block = {"type": "text", "text": f"[Automatic follow-up sent] {text}"}
        if conv.messages and conv.messages[-1]["role"] == "assistant":
            conv.messages[-1]["content"].append(block)
        else:
            conv.messages.append({"role": "assistant", "content": [block]})
        _safe(self.store.save, conv)


def with_cache_point(messages: list) -> list:
    """Mark the end of the conversation so far as cacheable. The next tool round (and the customer's next message)
    then re-reads the whole history from cache instead of paying full price for it again. Returns a copy."""
    if not messages:
        return messages
    out = list(messages)
    last = dict(out[-1])
    content = last["content"]
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    content = [dict(b) for b in content]
    if content:
        content[-1]["cache_control"] = {"type": "ephemeral"}
    last["content"] = content
    out[-1] = last
    return out


# Running token totals since the server started, so the cost is visible in the logs.
USAGE = {"calls": 0, "input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
_usage_lock = threading.Lock()


def log_usage(conv_id: str, usage) -> None:
    if usage is None:
        return
    get = (lambda k: (usage.get(k) if isinstance(usage, dict) else getattr(usage, k, 0)) or 0)
    u = {"input": get("input_tokens"), "cache_write": get("cache_creation_input_tokens"),
         "cache_read": get("cache_read_input_tokens"), "output": get("output_tokens")}
    with _usage_lock:
        USAGE["calls"] += 1
        for k, v in u.items():
            USAGE[k] += v
        calls = USAGE["calls"]
    log.info("claude usage %s: in=%s cache_write=%s cache_read=%s out=%s", conv_id, u["input"], u["cache_write"],
             u["cache_read"], u["output"])
    if calls % 50 == 0:
        log.info("claude usage totals since start: %s", USAGE)


def lead_note(lead: dict) -> str:
    """One-line summary of what the lead card holds, so trimming old messages never loses the vehicle/VIN/part."""
    parts = []
    for k, v in (lead or {}).items():
        if v in (None, "", [], {}):
            continue
        v = ", ".join(map(str, v)) if isinstance(v, list) else str(v)
        parts.append(f"{k}: {v[:200]}")
    return "; ".join(parts)[:1200]


def trim_history(messages: list) -> list:
    """Keep the last MAX_HISTORY messages, cutting only at a real customer message (never mid tool call)."""
    if len(messages) <= MAX_HISTORY:
        return messages
    # Cut in steps of TRIM_STEP, not one message at a time: a window that slides on every turn changes the start
    # of the prompt every turn, and then the prompt cache can never be re-used. Stepped, the start stays the same
    # for several turns. The window holds between MAX_HISTORY - TRIM_STEP and MAX_HISTORY messages.
    over = len(messages) - MAX_HISTORY
    start = -(-over // TRIM_STEP) * TRIM_STEP
    while start < len(messages):
        m = messages[start]
        if m["role"] == "user" and not any(c.get("type") == "tool_result" for c in m["content"]):
            return messages[start:]
        start += 1
    return messages[-1:]


def new_conversation_id() -> str:
    return uuid.uuid4().hex[:10]
