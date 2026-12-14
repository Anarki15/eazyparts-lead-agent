"""Regression tests for 28 Oct 2026: the 1 GB disk filled up, every database write failed,
the bot stopped answering customers and re-sent the same follow-up every 10 minutes."""
import os, sqlite3, tempfile, time
from pathlib import Path
from types import SimpleNamespace

from app import followups
from app.agent import Agent, Store, cleanup_photos
from app.catalogue import Catalogue
from app.tracking import Tracker


class FakeClaude:
    def __init__(self, script):
        self.script = list(script)
        self.messages = SimpleNamespace(create=lambda **kw: SimpleNamespace(content=self.script.pop(0)))


def tb(text):
    return {"type": "text", "text": text}


def make_lead(t, lid, phone, variant, mins_ago=200):
    t.lead_started(lid, "WhatsApp", "Thabo", phone, "1")
    t.customer_message(lid, "polo vivo side panel")
    t.checkout_sent(lid, "Polo Vivo L side panel", f"https://eazyparts.co.za/cart/{variant}:1", variant)
    t.agent_message(lid, "here's your link")
    past = time.time() - mins_ago * 60
    t.db.execute("UPDATE leads SET last_customer_at=?, last_agent_at=?, checkout_last_at=NULL WHERE id=?",
                 (past - 60, past - 30, lid))
    t.db.commit()


def _disk_full(*_a, **_k):
    raise sqlite3.OperationalError("database or disk is full")


class FullTracker(Tracker):
    """A tracker whose every write fails like a full disk."""
    def _ensure(self, *a, **k):
        _disk_full()

    def event(self, *a, **k):
        _disk_full()


def test_customer_still_gets_reply_when_disk_full():
    fake = FakeClaude([[tb("Hi! Which vehicle is the part for?")]])
    store = Store(Path(tempfile.mktemp(suffix=".db")))
    store.save = _disk_full
    a = Agent(client=fake, catalogue=Catalogue("sample"), store=store,
              tracker=FullTracker(Path(tempfile.mktemp(suffix=".db"))))
    a.save_photo = lambda *a_, **k: _disk_full()
    r = a.handle("cw-900", "I'm looking for a Hilux rear bumper corner",
                 images=[{"data": "aGk=", "media_type": "image/jpeg"}])
    assert r.replies == ["Hi! Which vehicle is the part for?"]


def test_followups_never_repeat_when_recording_fails(monkeypatch):
    monkeypatch.setattr(followups, "sending_hours", lambda now=None: True)
    monkeypatch.setattr(followups, "MAX_PER_RUN", 15)
    followups._sent_at.clear()
    t = Tracker(Path(tempfile.mktemp(suffix=".db")))
    for i in range(20):
        make_lead(t, f"cw-{500+i}", f"2783000{i:04d}", 2000 + i, mins_ago=200)
    t.nudge_sent = _disk_full  # the disk fills up
    sent_to = []
    a = SimpleNamespace(tracker=t, record_agent_text=lambda *_: None)
    send = lambda lead, text: sent_to.append(lead["id"]) or True
    # 10 minutes later, and 10 minutes after that: nobody gets a second copy
    for _ in range(4):
        followups.run_once(a, send)
    assert len(sent_to) == len(set(sent_to)), "a customer got the same follow-up twice"
    assert len(sent_to) <= 4  # each run stops at the first message it can't record


def test_photo_cleanup_removes_only_old_photos():
    root = Path(tempfile.mkdtemp())
    old, new = root / "cw-1" / "old.jpg", root / "cw-2" / "new.jpg"
    for f in (old, new):
        f.parent.mkdir(parents=True)
        f.write_bytes(b"x")
    past = time.time() - 40 * 86400
    os.utime(old, (past, past))
    assert cleanup_photos(30, root) == 1
    assert not old.exists() and new.exists()
    assert not (root / "cw-1").exists()  # empty folder tidied away


def test_fixed_instructions_are_cacheable_and_identical():
    """The cached system block must be the same on every call (no time/customer inside it), and the history must
    carry a cache point, otherwise every call pays full price (Nov 2026 credit top-ups)."""
    calls = []

    class Spy(FakeClaude):
        def __init__(self, script):
            super().__init__(script)
            self.messages = SimpleNamespace(create=lambda **kw: calls.append(kw) or
                                            SimpleNamespace(content=self.script.pop(0), usage=None))

    store = Store(Path(tempfile.mktemp(suffix=".db")))
    a = Agent(client=Spy([[tb("Hi Thabo!")], [tb("Hi Lerato!")]]), catalogue=Catalogue("sample"), store=store,
              tracker=Tracker(Path(tempfile.mktemp(suffix=".db"))))
    a.handle("cw-1", "hello", customer_name="Thabo")
    a.handle("cw-2", "hi", customer_name="Lerato")
    first, second = calls[0]["system"][0], calls[1]["system"][0]
    assert first == second and "cache_control" in first
    assert "Current time" not in first["text"] and "Thabo" not in first["text"]
    assert len(calls[0]["system"]) == 1  # nothing that changes per call may sit in the system prompt
    first_user_text = calls[0]["messages"][-1]["content"][0]["text"]
    assert "Thabo" in first_user_text and "Current time" in first_user_text
    last_block = calls[0]["messages"][-1]["content"][-1]
    assert last_block.get("cache_control") == {"type": "ephemeral"}
    # the stored history must not keep the cache marker
    assert all("cache_control" not in b for m in store.load("cw-1").messages
               for b in (m["content"] if isinstance(m["content"], list) else []))


def test_history_is_capped_and_lead_facts_survive():
    from app.agent import MAX_HISTORY, lead_note, trim_history
    assert MAX_HISTORY <= 20
    msgs = []
    for i in range(30):
        msgs.append({"role": "user", "content": [{"type": "text", "text": f"msg {i}"}]})
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": f"reply {i}"}]})
    assert len(trim_history(msgs)) <= MAX_HISTORY
    note = lead_note({"vehicle": "VW Polo 2018", "vin": "AAVZZZ6RZJU000001", "part": "left headlight", "photos": []})
    assert "VW Polo 2018" in note and "AAVZZZ6RZJU000001" in note and "photos" not in note


def _strip_cache(msgs):
    return [{**m, "content": [{k: v for k, v in b.items() if k != "cache_control"} for b in m["content"]]}
            for m in msgs]


def test_history_prefix_is_stable_between_turns():
    """Turn 2 must start with exactly what turn 1 sent, so the prompt cache written by turn 1 is read back
    (Dec 2026: the time sat in the system prompt, the prefix changed every call and nothing was ever read)."""
    calls = []

    class Spy(FakeClaude):
        def __init__(self, script):
            super().__init__(script)
            self.messages = SimpleNamespace(create=lambda **kw: calls.append(kw) or
                                            SimpleNamespace(content=self.script.pop(0), usage=None))

    store = Store(Path(tempfile.mktemp(suffix=".db")))
    a = Agent(client=Spy([[tb("Which car?")], [tb("Which year?")]]), catalogue=Catalogue("sample"), store=store,
              tracker=Tracker(Path(tempfile.mktemp(suffix=".db"))))
    a.handle("cw-9", "need a headlight", customer_name="Sipho")
    a.handle("cw-9", "Polo")
    assert calls[0]["system"] == calls[1]["system"]
    sent1, sent2 = _strip_cache(calls[0]["messages"]), _strip_cache(calls[1]["messages"])
    assert sent2[:len(sent1)] == sent1


def test_trim_history_moves_in_steps():
    """The trimmed window's first message only moves every TRIM_STEP messages, so the cache prefix survives."""
    from app.agent import MAX_HISTORY, TRIM_STEP, trim_history
    msgs = []
    for i in range(40):
        msgs += [{"role": "user", "content": [tb(f"q{i}")]}, {"role": "assistant", "content": [tb(f"a{i}")]}]
    starts = []
    for n in range(MAX_HISTORY + 1, MAX_HISTORY + 1 + 3 * TRIM_STEP):
        out = trim_history(msgs[:n])
        assert len(out) <= MAX_HISTORY and out[0]["role"] == "user"
        starts.append(out[0]["content"][0]["text"])
    assert len(set(starts)) <= 4  # a sliding window would give a new start on every turn
