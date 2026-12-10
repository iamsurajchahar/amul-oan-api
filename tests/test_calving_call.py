"""Calving reminder calls: who is rung, how fast, what happens to an unanswered call,
and what the voice agent is told when the farmer answers.

Each statement the worker sends is compiled for Postgres against a fake session
that answers from a script; Redis, Raya and Amul Pashudhan are fakes. No network.
"""
import asyncio
import os
import uuid
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy.dialects import postgresql

os.environ.setdefault("OPENAI_API_KEY", "test-key")

import agents.tools.ai_call as ai_call
from app.config import settings
from app.core import webhook_db
from app.models.webhook import CalvingCall
from app.services import calving_call as cc
from app.services import voice as voice_service
from app.services.outbound_call import OutboundCallError
from app.turn.types import HeatAlertCall
from app.voice import agent_input

NOW = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)  # 11:30 IST
TODAY = date(2026, 12, 10)


class _DB:
    """Answers each SELECT, and each UPDATE ... RETURNING, from ``answers`` in order."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.sql = []
        self.params = []

    def session(self):
        return _Session(self)


class _Session:
    def __init__(self, db):
        self.db = db

    async def execute(self, stmt):
        compiled = stmt.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.db.sql.append(sql)
        self.db.params.append(compiled.params)
        if sql.startswith(("INSERT", "UPDATE")) and "RETURNING" not in sql:
            return _Result(None)
        return _Result(self.db.answers.pop(0))

    async def commit(self):
        pass

    async def rollback(self):
        pass

    async def close(self):
        pass


class _Result:
    def __init__(self, value):
        self.value = value

    def one(self):
        return self.value

    scalar_one = scalar_one_or_none = one

    def scalars(self):
        return self

    def all(self):
        return self.value


class _Redis:
    def __init__(self):
        self.keys = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    async def exists(self, *keys):
        return sum(key in self.keys for key in keys)

    async def get(self, key):
        return self.keys.get(key)

    async def expire(self, key, seconds):
        return key in self.keys

    async def delete(self, key):
        self.keys.pop(key, None)


@pytest.fixture
def redis(monkeypatch):
    fake = _Redis()
    monkeypatch.setattr(settings, "calving_call_union_codes", "2021")
    monkeypatch.setattr(settings, "calving_call_daily_cap", 100)
    monkeypatch.setattr(settings, "calving_call_max_concurrent", 5)
    monkeypatch.setattr(settings, "calving_call_only_numbers", "")
    monkeypatch.setattr(settings, "raya_calving_call_agent_id", None)
    monkeypatch.setattr(settings, "raya_heat_alert_agent_id", "agent-1")
    monkeypatch.setattr(settings, "raya_outbound_call_api_key", "test-key")
    monkeypatch.setattr(settings, "webhook_db_url", "postgresql+asyncpg://fake/db")
    monkeypatch.setattr(cc, "redis_client", fake)
    monkeypatch.setattr(cc, "_paused_until", datetime.min.replace(tzinfo=timezone.utc))
    monkeypatch.setattr(cc, "_now", lambda: NOW)
    return fake


def _clock(monkeypatch, *times):
    """cc._now gives these times in turn, then keeps the last."""
    left = list(times)
    monkeypatch.setattr(cc, "_now", lambda: left.pop(0) if len(left) > 1 else left[0])


def _use(monkeypatch, db):
    monkeypatch.setattr(webhook_db, "_get_sessionmaker", lambda: db.session)
    return db


def _row(**values):
    row = dict(
        id=uuid.uuid4(), union_code="2021", society_code="S1", farmer_code="F1", farmer_mobile="9000000001",
        animal_tag_no="123456789012", last_calving_date=TODAY - timedelta(days=50), species=None,
        status="dialling", attempts=0, dialled_at=NOW, outbound_call_uuid=None,
    )
    row.update(values)
    return CalvingCall(**row)


def _listed(tag, mobile="9000000001", days=50, union="Kaira"):
    return {
        "unionName": union, "societyCode": "S1", "farmerCode": "F1", "farmerMobileNo": mobile,
        "alternateMobileNo": "", "animalTagNo": tag,
        "lastCalvingDate": f"{(TODAY - timedelta(days=days)).isoformat()}T00:00:00",
        "daysSinceLastCalving": days,
    }


def _recorder(monkeypatch):
    recorded = {}

    async def record(row_id, **values):
        recorded[row_id] = values

    monkeypatch.setattr(cc, "_record", record)
    return recorded


# --- who is called ---

def test_only_animals_45_to_60_days_after_calving_with_a_mobile_most_recent_first():
    other_mobile = {**_listed("H", mobile=""), "alternateMobileNo": "+91 90000 00002"}
    records = [
        _listed("A", days=44), _listed("C", days=60), _listed("B", days=45), _listed("D", days=61),
        _listed("E", union="Kutch"), _listed("F", mobile=""), {"animalTagNo": "G"}, "not a record", other_mobile,
    ]

    found = cc.candidates(records, TODAY)

    assert [(c.animal_tag_no, c.farmer_mobile) for c in found] == [
        ("B", "9000000001"), ("H", "9000000002"), ("C", "9000000001"),
    ]


def test_kutch_is_left_out_under_the_long_union_name_amul_sends():
    # Kutch's own list (union 2032) as sent on 2026-12-09, cut at 30 characters, then other spellings.
    barred = ["Kachchh District cooperative M", "KUTCH DIST.CO-OP.MILK PROD.UNI", "Sarhad Dairy"]
    kept = [
        "Kaira District Co-operative Mi", "BANASKANTHA DISTRICT CO OPERAT", "GHANDHINAGAR DIST.CO-OP.MILK P",
        "Mehsana District Co-operative ", "Panchmahal dairy", "Shree Morbi Jilla Mahila Coope",
    ]
    names = barred + kept
    records = [_listed(f"T{i}", mobile=f"90000000{i:02d}", union=name) for i, name in enumerate(names)]

    assert sorted(names[int(c.animal_tag_no[1:])] for c in cc.candidates(records, TODAY)) == sorted(kept)


def test_one_call_per_mobile_never_twice_for_a_calving_nor_soon_after_another(monkeypatch, redis):
    calved = TODAY - timedelta(days=50)
    found = [
        cc.Candidate("S1", "F1", "9000000001", "A", calved),
        cc.Candidate("S1", "F1", "9000000001", "B", calved),
        cc.Candidate("S1", "F2", "9000000002", "C", calved),
        cc.Candidate("S1", "F3", "9000000003", "D", calved),
        cc.Candidate("S1", "F4", "9000000004", "E", calved),
    ]

    chosen = cc.choose(found, called={("C", calved)}, recent_mobiles={"9000000003"}, room=5)

    assert [c.animal_tag_no for c in chosen] == ["A", "E"]
    assert [c.animal_tag_no for c in cc.choose(found, set(), set(), room=1)] == ["A"]
    monkeypatch.setattr(settings, "calving_call_only_numbers", "9000000004")
    assert [c.animal_tag_no for c in cc.choose(found, set(), set(), room=5)] == ["E"]


def test_a_union_is_queued_once_a_day_up_to_its_cap(monkeypatch, redis):
    fetched = []

    async def animals(union_code):
        fetched.append(union_code)
        return [_listed(f"T{i}", mobile=f"90000000{i:02d}") for i in range(10)]

    monkeypatch.setattr(cc, "calving_animals", animals)
    monkeypatch.setattr(settings, "calving_call_daily_cap", 4)
    # One row is already planned today (a retry); nothing was called before.
    db = _use(monkeypatch, _DB(1, []))

    asyncio.run(cc._pick("2021", TODAY))
    asyncio.run(cc._pick("2021", TODAY))

    assert fetched == ["2021"]
    insert = next(i for i, sql in enumerate(db.sql) if sql.startswith("INSERT"))
    assert "ON CONFLICT ON CONSTRAINT uq_calving_calls_animal_calving DO NOTHING" in db.sql[insert]
    queued = {key: value for key, value in db.params[insert].items() if key.startswith("animal_tag_no")}
    assert sorted(queued.values()) == ["T0", "T1", "T2"]


def test_an_unavailable_list_is_asked_again_later_not_every_tick(monkeypatch, redis):
    fetched = []

    async def animals(union_code):
        fetched.append(union_code)
        raise cc.ListUnavailable("http_503")

    monkeypatch.setattr(cc, "calving_animals", animals)
    db = _use(monkeypatch, _DB(0, 0))

    asyncio.run(cc._pick("2021", TODAY))
    asyncio.run(cc._pick("2021", TODAY))

    assert fetched == ["2021"]
    assert not any(sql.startswith("INSERT") for sql in db.sql)


# --- the call ---

def test_the_script_is_amuls_text_on_one_line_with_the_days_since_calving():
    text = cc.script(_row(species="buffalo", last_calving_date=TODAY - timedelta(days=47)), TODAY)

    assert "\n" not in text
    assert "47 દિવસ" in text and "ભેંસ" in text and cc.spoken("123456789012") in text
    assert "પશુ નંબર" in cc.script(_row(), TODAY)


def test_calls_wait_for_the_gap_and_for_room_among_calls_in_progress(monkeypatch, redis):
    row = _row(status="queued")
    for last_dial, in_progress, expected in [
        (NOW - timedelta(seconds=10), 0, None),
        (NOW - timedelta(seconds=30), 5, None),
        (NOW - timedelta(seconds=30), 4, row),
        (None, 0, row),
    ]:
        answers = [(last_dial, in_progress)] + ([row] if expected else [])
        db = _use(monkeypatch, _DB(*answers))

        assert asyncio.run(cc._claim_next(NOW, TODAY)) is expected

    assert "count(*) FILTER (WHERE" in db.sql[0] and "dialled_at >" not in db.sql[0]
    assert db.sql[1].startswith("UPDATE calving_calls SET status=") and "RETURNING" in db.sql[1]


def test_a_union_taken_off_the_list_is_not_rung_from_the_queue(monkeypatch, redis):
    monkeypatch.setattr(settings, "calving_call_union_codes", "2017")
    db = _use(monkeypatch, _DB((None, 0), None))

    assert asyncio.run(cc._claim_next(NOW, TODAY)) is None

    assert "calving_calls.union_code IN" in db.sql[1]
    assert ["2017"] in db.params[1].values()


def test_a_calving_past_60_days_is_not_rung_from_the_queue(monkeypatch, redis):
    db = _use(monkeypatch, _DB((None, 0), None))

    asyncio.run(cc._claim_next(NOW, TODAY))

    assert "calving_calls.last_calving_date >=" in db.sql[1]
    assert TODAY - timedelta(days=60) in db.params[1].values()


def _dial(monkeypatch, error=None, pending=False):
    row, placed, claims = _row(), [], []

    async def claim(now, today):
        claims.append(now)
        return row

    async def ticket(_row):
        return pending

    async def species(_row):
        return "cow"

    async def initiate(agent_id, to_number, agent_args):
        placed.append((agent_id, to_number, agent_args))
        if error:
            raise error
        return "call-uuid-1"

    monkeypatch.setattr(cc, "_claim_next", claim)
    monkeypatch.setattr(cc, "_pending_ticket", ticket)
    monkeypatch.setattr(cc, "_species", species)
    monkeypatch.setattr(cc.outbound_call, "initiate_call", initiate)
    recorded = _recorder(monkeypatch)
    asyncio.run(cc._dial_next(TODAY))
    return row, placed, recorded.get(row.id), claims


def test_a_placed_call_carries_the_script_and_is_recorded(monkeypatch, redis):
    row, placed, recorded, _ = _dial(monkeypatch)

    (agent_id, to_number, args), = placed
    assert (agent_id, to_number) == ("agent-1", "9000000001")
    assert set(args) == {"script", "animal_no", "tag_no", "alert_id"} and "ગાય" in args["script"]
    assert recorded == {
        "status": "dialled", "outbound_call_uuid": "call-uuid-1", "attempts": 1, "species": "cow",
        "dialled_at": NOW, "outcome_checked_at": None, "pending_at": None, "call_error": None,
    }


def test_a_rate_limited_call_goes_back_in_the_queue_and_dialling_pauses(monkeypatch, redis):
    _, placed, recorded, claims = _dial(monkeypatch, OutboundCallError("rate_limited", retry_after=20))

    assert recorded == {"status": "queued", "call_error": "rate_limited"}
    _clock(monkeypatch, NOW + timedelta(seconds=10))
    asyncio.run(cc._dial_next(TODAY))
    assert len(claims) == 1


def test_a_call_that_may_have_been_placed_is_never_dialled_again(monkeypatch, redis):
    _, _, recorded, _ = _dial(monkeypatch, OutboundCallError("ReadTimeout", ambiguous=True))

    assert recorded["status"] == "failed" and recorded["call_error"] == "ReadTimeout"


class _TicketSummary:
    """Stands in for httpx.AsyncClient on GetFarmerTicketSummary."""

    def __init__(self, status, body):
        self.status, self.body = status, body

    def __call__(self, **_kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params, headers):
        return httpx.Response(self.status, json=self.body, request=httpx.Request("GET", url))


@pytest.mark.parametrize(
    "status, body, pending",
    [
        (503, {}, None),
        (200, ["not", "a", "summary"], None),
        (200, {}, None),
        (200, {"farmerDetails": {"farmerCode": "F1"}}, None),
        (200, {"pendingTickets": None}, False),
        (200, {"pendingTickets": []}, False),
        (200, {"pendingTickets": [{"ticketNumber": "T1"}]}, True),
    ],
)
def test_the_ticket_check_says_unknown_when_amul_pashudhan_cannot_answer(monkeypatch, status, body, pending):
    monkeypatch.setattr(cc, "get_config_value", lambda name: "test-token")
    monkeypatch.setattr(cc.httpx, "AsyncClient", _TicketSummary(status, body))

    assert asyncio.run(cc._pending_ticket(_row())) is pending


def test_a_call_waits_when_the_ticket_check_cannot_answer(monkeypatch, redis):
    _, placed, recorded, _ = _dial(monkeypatch, pending=None)

    # Tomorrow, so a farmer whose check never answers cannot hold the queue all day.
    assert placed == [] and recorded == {
        "status": "queued", "due_on": TODAY + timedelta(days=1), "call_error": "ticket_check_failed",
    }
    assert cc._paused_until == NOW + timedelta(minutes=5)


def test_no_call_is_placed_once_the_checks_run_past_five(monkeypatch, redis):
    _clock(monkeypatch, NOW + timedelta(hours=5, minutes=29, seconds=59), NOW + timedelta(hours=5, minutes=30, seconds=5))

    _, placed, recorded, claims = _dial(monkeypatch)

    assert len(claims) == 1 and placed == []
    assert recorded == {"status": "queued", "call_error": "after_hours"}


def test_a_farmer_with_a_pending_ticket_or_outside_the_test_numbers_is_not_rung(monkeypatch, redis):
    _, placed, recorded, _ = _dial(monkeypatch, pending=True)
    assert placed == [] and recorded == {"status": "skipped", "call_error": "pending_ticket"}

    monkeypatch.setattr(settings, "calving_call_only_numbers", "9000000099")
    _, placed, recorded, _ = _dial(monkeypatch)
    assert placed == [] and recorded == {"status": "skipped", "call_error": "not_allowed"}


def test_an_unanswered_call_is_tried_once_more_the_next_day(monkeypatch, redis):
    five_min_ago = NOW - timedelta(minutes=5)
    first = _row(status="dialled", attempts=1, dialled_at=five_min_ago, outbound_call_uuid="u1")
    second = _row(status="dialled", attempts=2, dialled_at=five_min_ago, outbound_call_uuid="u2")
    answered = _row(status="dialled", attempts=1, dialled_at=five_min_ago, outbound_call_uuid="u3")
    silent = _row(status="dialled", attempts=1, dialled_at=NOW - timedelta(minutes=25), outbound_call_uuid="u4")
    ringing = _row(status="dialled", attempts=1, dialled_at=five_min_ago, outbound_call_uuid="u5")
    long_call = _row(status="dialled", attempts=1, dialled_at=NOW - timedelta(minutes=25), outbound_call_uuid="u6")
    stuck = _row(status="dialled", attempts=1, dialled_at=NOW - timedelta(hours=2), outbound_call_uuid="u7")
    lost_poll = _row(
        status="dialled", attempts=1, dialled_at=NOW - timedelta(minutes=23), pending_at=NOW - timedelta(minutes=2),
        outbound_call_uuid="u8",
    )
    day_60 = _row(
        status="dialled", attempts=1, dialled_at=five_min_ago, last_calving_date=TODAY - timedelta(days=60),
        outbound_call_uuid="u9",
    )
    outcomes = {
        "u1": "Failure", "u2": "Failure", "u3": "Completed", "u4": None, "u5": "Pending", "u6": "Pending",
        "u7": "Pending", "u8": None, "u9": "Failure",
    }

    async def outcome(call_uuid):
        return outcomes[call_uuid]

    async def booked(session_id):
        return session_id == "u3"

    monkeypatch.setattr(cc.outbound_call, "call_outcome", outcome)
    monkeypatch.setattr(ai_call, "session_booking_confirmed", booked)
    recorded = _recorder(monkeypatch)
    db = _use(monkeypatch, _DB([first, second, answered, silent, ringing, long_call, stuck, lost_poll, day_60]))

    asyncio.run(cc._settle(NOW, TODAY))

    assert recorded == {
        first.id: {"status": "queued", "due_on": TODAY + timedelta(days=1), "call_error": "unanswered"},
        second.id: {"status": "unanswered", "outcome_checked_at": NOW},
        answered.id: {"status": "answered", "call_booked": True, "outcome_checked_at": NOW},
        # Raya never said Pending: its outcome API is not answering, so the line is freed after 20 minutes.
        silent.id: {"status": "unknown", "call_booked": False, "outcome_checked_at": NOW},
        ringing.id: {"outcome_checked_at": NOW, "pending_at": NOW},
        # Raya still has it in progress: it keeps its line, however long the call.
        long_call.id: {"outcome_checked_at": NOW, "pending_at": NOW},
        stuck.id: {"status": "unknown", "call_booked": False, "outcome_checked_at": NOW},
        # One failed poll after a Pending does not free the line.
        lost_poll.id: {"outcome_checked_at": NOW},
        # Its retry would fall on day 61.
        day_60.id: {"status": "unanswered", "outcome_checked_at": NOW},
    }
    assert db.sql[0].startswith("UPDATE calving_calls SET status=")  # dials cut off by a restart


def test_a_call_not_rung_on_its_day_moves_to_the_next_until_the_calving_is_60_days_old(monkeypatch, redis):
    tomorrow = TODAY + timedelta(days=1)
    db = _use(monkeypatch, _DB())

    asyncio.run(cc._carry_over(TODAY, hours_over=True))

    expire, move = db.params
    assert expire["status"] == "expired" and tomorrow - timedelta(days=60) in expire.values()
    assert move["due_on"] == tomorrow and "status" not in move
    assert all("due_on <" in sql for sql in db.sql)


def test_only_the_lease_holder_works_and_only_in_calling_hours(monkeypatch, redis):
    ran = []
    for name in ("_carry_over", "_settle", "_pick", "_dial_next", "_report"):
        async def step(*args, _name=name, **kwargs):
            ran.append(_name)

        monkeypatch.setattr(cc, name, step)

    asyncio.run(cc.tick(NOW))
    assert ran == ["_carry_over", "_settle", "_pick", "_dial_next"]

    ran.clear()
    redis.keys[cc._LEASE_KEY] = "another replica"
    asyncio.run(cc.tick(NOW))
    assert ran == []

    del redis.keys[cc._LEASE_KEY]
    asyncio.run(cc.tick(NOW + timedelta(hours=7)))  # 18:30 IST
    asyncio.run(cc.tick(NOW - timedelta(hours=3)))  # 08:30 IST
    assert ran == ["_carry_over", "_settle", "_report", "_carry_over", "_settle"]


# --- the voice side ---

def test_an_answered_calving_call_gets_its_own_hint(monkeypatch, redis):
    row, cache = _row(status="dialled", outbound_call_uuid="u1", species="cow"), {}

    async def placed(session_id, mobile):
        return row if session_id == "u1" else None

    async def get_cache(key):
        return cache.get(key)

    async def set_cache(key, value, ttl):
        cache[key] = value

    monkeypatch.setattr(cc, "_placed_call", placed)
    monkeypatch.setattr(cc, "get_cache", get_cache)
    monkeypatch.setattr(cc, "set_cache", set_cache)

    assert asyncio.run(cc.context_for_call("u1", None, "inbound")) is None
    call = asyncio.run(cc.context_for_call("u1", None, "outbound"))
    assert (call.kind, call.event_id, call.society_code, call.species) == ("calving", str(row.id), "S1", "cow")
    assert asyncio.run(cc.context_for_call("u1", None, "outbound")) == call

    hint = agent_input._heat_alert_hint(call)
    assert "calving reminder call" in hint and "already inseminated or pregnant" in hint
    assert "collar" not in hint and "WhatsApp" not in hint
    collar = agent_input._heat_alert_hint(HeatAlertCall(event_id="e1", alert_id="a1", animal_no="1", tag_no="1"))
    assert "digital collar" in collar and "WhatsApp link" in collar


def test_the_call_uuid_wins_over_a_recent_collar_call_on_the_same_mobile(monkeypatch):
    collar = HeatAlertCall(event_id="collar", alert_id="a1", animal_no="1", tag_no="1")
    calving = HeatAlertCall(event_id="calving", alert_id="", animal_no="2", tag_no="", kind="calving")

    async def collar_call(session_id, mobile, call_type):
        return collar if session_id == "collar-uuid" or mobile == "9000000001" else None

    async def calving_call(session_id, mobile, call_type):
        return calving if session_id == "calving-uuid" else None

    monkeypatch.setattr(voice_service.heat_alert_call, "context_for_call", collar_call)
    monkeypatch.setattr(voice_service.calving_call, "context_for_call", calving_call)
    sarlaben_call = voice_service._sarlaben_call

    assert asyncio.run(sarlaben_call("calving-uuid", "9000000001", "outbound")) is calving
    assert asyncio.run(sarlaben_call("another-uuid", "9000000001", "outbound")) is collar
    assert asyncio.run(sarlaben_call("another-uuid", None, "outbound")) is None


def test_an_inbound_turn_looks_up_the_collar_call_once(monkeypatch):
    looked = []

    async def collar_call(session_id, mobile, call_type):
        looked.append(("collar", mobile, call_type))

    async def calving_call(session_id, mobile, call_type):
        looked.append(("calving", mobile, call_type))

    monkeypatch.setattr(voice_service.heat_alert_call, "context_for_call", collar_call)
    monkeypatch.setattr(voice_service.calving_call, "context_for_call", calving_call)

    assert asyncio.run(voice_service._sarlaben_call("a-session", "9000000001", "inbound")) is None
    assert looked == [("collar", "9000000001", "inbound")]
