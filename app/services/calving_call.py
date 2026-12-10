"""The calving reminder call: Sarlaben rings farmers whose animal calved 45 to 60 days ago.

Amul Pashudhan's GetCalvingAnimals lists, for one union, every animal whose last
calving falls in a day range, with the farmer's codes and registered mobile. Once
a day, in calling hours, each union in CALVING_CALL_UNION_CODES is fetched and up
to CALVING_CALL_DAILY_CAP farmers are queued: one animal per mobile, the most
recent calvings first, never an animal already called for this calving, nobody
in a union barred from AI booking. The queue is then rung one call at a time,
DIAL_GAP apart and at most CALVING_CALL_MAX_CONCURRENT in progress, so these calls
stay under Raya's rate limit (one new call per 20 s per key) and never hold more
than a few of its lines. A call nobody answered is tried once more the next day.

One replica does the work at a time, holding a lease in Redis; a row's status
flips before its dial, so even two replicas never ring it twice. Rows are kept
(the webhook cleanup worker does not touch the table): a row is how an animal is
never rung twice for the same calving.

When the farmer answers, Raya sends the voice turns with the call UUID as
``session_id``; ``context_for_call`` matches it and the voice agent offers the AI
booking as on the collar heat-alert call (app/services/heat_alert_call.py).
"""
from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone

import httpx
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from agents.tools.beckn.amul import fetch_animal_profile
from agents.tools.farmer import normalize_phone_to_mobile
from agents.tools.farmer_cache import get_farmer_data_cached_only
from agents.tools.models.union import is_ai_call_banned_union
from app.config import get_config_value, settings
from app.core.cache import build_cache_key, redis_client
from app.core.webhook_db import get_webhook_session, webhook_db_configured
from app.models.webhook import CalvingCall
from app.services import outbound_call
from app.services.heat_alert_call import spoken
from app.turn.types import HeatAlertCall
from app.utils import get_cache, set_cache
from app.voice.outbound import is_outbound
from helpers.utils import get_logger, get_prompt

logger = get_logger(__name__)

SCRIPT_PROMPT = "calving_call_script_gu"
# The days after calving an animal is due for AI again; the script says how many have passed.
MIN_DAYS, MAX_DAYS = 45, 60
# Not at milking time: farmers are busy in the morning and the evening.
CALL_FROM, CALL_UNTIL = time(10, 0), time(17, 0)
REPORT_AT = time(17, 30)
# Raya allows one new call per 20 s per key.
DIAL_GAP = timedelta(seconds=25)
# An unanswered call is tried once more, the next day.
RETRIES = 1
# A mobile rung about one animal is not rung about another within this span.
MOBILE_GAP = timedelta(days=7)

_TICK_SECONDS = 5
_ERROR_PAUSE_SECONDS = 60
# Banas, the largest list, took 24 s for 45-100 days on 2026-12-09.
_LIST_TIMEOUT_S = 90
_LIST_RETRY_SECONDS = 30 * 60
_DAY_KEY_SECONDS = 36 * 60 * 60
# Raya settles a call's outcome after it ends; while it says Pending, the call holds a line.
_OUTCOME_FIRST_READ = timedelta(minutes=2)
_OUTCOME_READ_EVERY = timedelta(minutes=1)
# A call Raya has never said is in progress (its outcome API not answering for us) stops counting after this.
_NO_OUTCOME_AFTER = timedelta(minutes=20)
# A call still Pending after this is taken as stuck on Raya's side, so dialling never stops for good.
_PENDING_AT_MOST = timedelta(hours=2)
# Amul Pashudhan could not say whether a ticket is pending: the farmer waits a day, the others this long.
_TICKET_CHECK_PAUSE = timedelta(minutes=5)
# A row left in "dialling" by a process that died mid-request may have been placed: never dialled again.
_DIAL_INTERRUPTED_AFTER = timedelta(minutes=5)
# A farmer answers within minutes of the dial.
_ANSWER_WINDOW = timedelta(hours=3)
_SESSION_TTL = 4 * 60 * 60
_PROFILE_TIMEOUT_S = 3
# The provider's load balancer pins the session to one app server.
_PASHUDHAN_COOKIE = "SERVERID=APPSRV01"
_SPECIES_GU = {"cow": "ગાય", "buffalo": "ભેંસ"}

_NAMESPACE = "calving-call"
_LEASE_KEY = build_cache_key("lease", namespace=_NAMESPACE)
_LEASE_SECONDS = 180
_LEASE_TOKEN = uuid.uuid4().hex

_task: asyncio.Task | None = None
_paused_until = datetime.min.replace(tzinfo=timezone.utc)


def _codes(value: str) -> list[str]:
    return [code.strip() for code in value.split(",") if code.strip()]


def _agent_id() -> str:
    return settings.raya_calving_call_agent_id or settings.raya_heat_alert_agent_id or ""


def enabled() -> bool:
    """No union codes, agent, API key or webhook DB: no calls."""
    return bool(
        _codes(settings.calving_call_union_codes)
        and _agent_id()
        and settings.raya_outbound_call_api_key
        and webhook_db_configured()
    )


def allowed(mobile: str) -> bool:
    """Test phase: with CALVING_CALL_ONLY_NUMBERS set, nobody else is queued or rung."""
    only = _codes(settings.calving_call_only_numbers)
    return not only or mobile in only


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _local(now: datetime) -> datetime:
    return now.astimezone(outbound_call.IST)


def in_calling_hours(at: datetime) -> bool:
    return CALL_FROM <= _local(at).time() < CALL_UNTIL


def in_window(row: CalvingCall, day: date) -> bool:
    """``day`` is still at most MAX_DAYS after the row's calving: a call or a retry may go out on it."""
    return (day - row.last_calving_date).days <= MAX_DAYS


# --- who is called ---

@dataclass(frozen=True)
class Candidate:
    society_code: str
    farmer_code: str
    farmer_mobile: str
    animal_tag_no: str
    last_calving_date: date


def _calving_date(value) -> date | None:
    try:
        return datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _barred_union(name) -> bool:
    """GetCalvingAnimals gives a union's long name cut at 30 characters ("Kachchh District cooperative M"),
    so each word of it is checked against the unions barred from AI booking, not the whole name."""
    return any(is_ai_call_banned_union(word) for word in re.findall(r"[a-z]+", str(name or "").lower()))


def candidates(records: list, today: date) -> list[Candidate]:
    """The listed animals worth a call, the most recent calving first.

    A record is left out when it lacks a code, a mobile or a calving date, when
    its calving is outside MIN_DAYS..MAX_DAYS, or when its union is barred from AI
    booking (Kutch).
    """
    found = []
    for record in records:
        if not isinstance(record, dict) or _barred_union(record.get("unionName")):
            continue
        society = str(record.get("societyCode") or "").strip()
        farmer = str(record.get("farmerCode") or "").strip()
        tag = str(record.get("animalTagNo") or "").strip()
        mobile = normalize_phone_to_mobile(str(record.get("farmerMobileNo") or "")) or normalize_phone_to_mobile(
            str(record.get("alternateMobileNo") or "")
        )
        calved = _calving_date(record.get("lastCalvingDate"))
        if society and farmer and tag and mobile and calved and MIN_DAYS <= (today - calved).days <= MAX_DAYS:
            found.append(Candidate(society, farmer, mobile, tag, calved))
    return sorted(found, key=lambda c: (-c.last_calving_date.toordinal(), c.animal_tag_no))


def choose(found: list[Candidate], called: set, recent_mobiles: set, room: int) -> list[Candidate]:
    """Up to ``room`` animals, one per mobile, none called for this calving or on a mobile rung lately."""
    chosen: list[Candidate] = []
    seen = set(recent_mobiles)
    for c in found:
        if len(chosen) >= room:
            break
        if (c.animal_tag_no, c.last_calving_date) in called or c.farmer_mobile in seen or not allowed(c.farmer_mobile):
            continue
        seen.add(c.farmer_mobile)
        chosen.append(c)
    return chosen


class ListUnavailable(Exception):
    """GetCalvingAnimals gave no usable list: asked again after _LIST_RETRY_SECONDS."""


async def calving_animals(union_code: str) -> list:
    token = str(get_config_value("PASHUGPT_TOKEN") or "").strip()
    if not token:
        raise ListUnavailable("no_token")
    try:
        async with httpx.AsyncClient(timeout=_LIST_TIMEOUT_S) as client:
            response = await client.get(
                f"{settings.amulpashudhan_base_url}/GetCalvingAnimals",
                params={"unionCode": union_code, "minDays": MIN_DAYS, "maxDays": MAX_DAYS},
                headers={"Accept": "application/json", "Authorization": f"Bearer {token}", "Cookie": _PASHUDHAN_COOKIE},
            )
    except httpx.HTTPError as exc:
        raise ListUnavailable(type(exc).__name__) from None
    if response.status_code != 200:
        raise ListUnavailable(f"http_{response.status_code}")
    try:
        data = response.json()
    except ValueError:
        raise ListUnavailable("invalid_json") from None
    if not isinstance(data, list):
        raise ListUnavailable("not_a_list")
    return data


async def _pick(union_code: str, today: date) -> None:
    """Queue today's farmers for one union, once a day. Retries due today count against the cap."""
    picked_key = build_cache_key(f"picked:{union_code}:{today.isoformat()}", namespace=_NAMESPACE)
    failed_key = build_cache_key(f"list-failed:{union_code}", namespace=_NAMESPACE)
    if await redis_client.exists(picked_key, failed_key):
        return
    async with get_webhook_session() as session:
        planned = (
            await session.execute(
                select(func.count()).select_from(CalvingCall).where(
                    CalvingCall.union_code == union_code,
                    or_(CalvingCall.picked_on == today, CalvingCall.due_on == today),
                )
            )
        ).scalar_one()
    room = settings.calving_call_daily_cap - planned
    if room <= 0:
        await redis_client.set(picked_key, "1", ex=_DAY_KEY_SECONDS)
        return
    try:
        records = await calving_animals(union_code)
    except ListUnavailable as exc:
        logger.warning(
            "Calving list unavailable union=%s reason=%s", union_code, exc,
            extra={"event": "calving_list_unavailable", "step": "calving_call", "error_type": str(exc)[:64],
                   "outcome": "degraded"},
        )
        await redis_client.set(failed_key, "1", ex=_LIST_RETRY_SECONDS)
        return

    found = candidates(records, today)
    async with get_webhook_session() as session:
        known = (
            await session.execute(
                select(
                    CalvingCall.animal_tag_no, CalvingCall.last_calving_date, CalvingCall.farmer_mobile,
                    CalvingCall.picked_on,
                ).where(
                    CalvingCall.union_code == union_code,
                    CalvingCall.last_calving_date >= today - timedelta(days=MAX_DAYS) - MOBILE_GAP,
                )
            )
        ).all()
        chosen = choose(
            found,
            called={(row.animal_tag_no, row.last_calving_date) for row in known},
            recent_mobiles={row.farmer_mobile for row in known if row.picked_on > today - MOBILE_GAP},
            room=room,
        )
        if chosen:
            await session.execute(
                insert(CalvingCall)
                .values([
                    {**asdict(c), "id": uuid.uuid4(), "picked_on": today, "due_on": today, "union_code": union_code}
                    for c in chosen
                ])
                .on_conflict_do_nothing(constraint="uq_calving_calls_animal_calving")
            )
            await session.commit()
    await redis_client.set(picked_key, "1", ex=_DAY_KEY_SECONDS)
    logger.info(
        "Calving calls queued union=%s listed=%s in_window=%s queued=%s room=%s only_numbers=%s",
        union_code, len(records), len(found), len(chosen), room, bool(_codes(settings.calving_call_only_numbers)),
        extra={"event": "calving_calls_queued", "step": "calving_call", "outcome": "ok"},
    )


# --- the call ---

def script(row: CalvingCall, on: date) -> str:
    """Amul's script for this animal, as one line: Raya drops line breaks, running the words together."""
    context = {
        "species": _SPECIES_GU.get(row.species or "", "પશુ"),
        "animal_no": spoken(row.animal_tag_no),
        "days": (on - row.last_calving_date).days,
    }
    return " ".join(get_prompt(SCRIPT_PROMPT, context).split())


async def _species(row: CalvingCall) -> str:
    """"cow" or "buffalo", from the farmer's cached animals or else the animal profile; "" when unknown."""
    try:
        envelope = await get_farmer_data_cached_only(row.farmer_mobile)
        for record in (envelope.farmers if envelope else None) or []:
            for animal in record.animals or []:
                if str(animal.tagNumber or "").strip() == row.animal_tag_no:
                    return _species_name(animal.animalType)
        profile = await asyncio.wait_for(
            fetch_animal_profile(row.animal_tag_no, union_code=row.union_code), _PROFILE_TIMEOUT_S
        )
        return _species_name(profile.animal_type if profile else None)
    except Exception as exc:  # degraded: the script says "પશુ" and the agent asks
        logger.warning("Calving call species lookup failed id=%s reason=%s", row.id, type(exc).__name__)
        return ""


def _species_name(value: str | None) -> str:
    species = (value or "").strip().lower()
    return species if species in _SPECIES_GU else ""


async def _pending_ticket(row: CalvingCall) -> bool | None:
    """Whether Amul Pashudhan lists a pending ticket for the farmer; None when it cannot say.

    Unlike the collar call, unknown is not none: nothing here is urgent, so the call waits.
    """
    token = str(get_config_value("PASHUGPT_TOKEN") or "").strip()
    if not token:
        return None
    try:
        async with httpx.AsyncClient(timeout=settings.farmer_backend_http_timeout_seconds) as client:
            response = await client.get(
                f"{settings.amulpashudhan_base_url}/GetFarmerTicketSummary",
                params={"unionCode": row.union_code, "societyCode": row.society_code, "farmerCode": row.farmer_code},
                headers={"Authorization": f"Bearer {token}"},
            )
        data = response.json() if response.status_code == 200 else None
    except Exception as exc:
        logger.warning("Calving call ticket check failed id=%s reason=%s", row.id, type(exc).__name__)
        return None
    # A summary always carries the list; null or [] is no ticket. Without it, the answer says nothing.
    if not isinstance(data, dict) or "pendingTickets" not in data:
        logger.warning("Calving call ticket check unusable id=%s status=%s", row.id, response.status_code)
        return None
    return bool(data["pendingTickets"])


async def _claim_next(now: datetime, today: date) -> CalvingCall | None:
    """The next queued row, flipped to "dialling", when the gap and the concurrency limit allow one."""
    async with get_webhook_session() as session:
        last_dial, in_progress = (
            await session.execute(
                select(
                    func.max(CalvingCall.dialled_at),
                    func.count().filter(CalvingCall.status.in_(("dialling", "dialled"))),
                )
            )
        ).one()
        if (last_dial and now - last_dial < DIAL_GAP) or in_progress >= settings.calving_call_max_concurrent:
            return None
        # Only unions still on the list and calvings still in the window; retries first, then the most recent.
        next_id = (
            select(CalvingCall.id)
            .where(
                CalvingCall.status == "queued",
                CalvingCall.due_on == today,
                CalvingCall.union_code.in_(_codes(settings.calving_call_union_codes)),
                CalvingCall.last_calving_date >= today - timedelta(days=MAX_DAYS),
            )
            .order_by(CalvingCall.attempts.desc(), CalvingCall.last_calving_date.desc(), CalvingCall.created_at)
            .limit(1)
            .scalar_subquery()
        )
        row = (
            await session.execute(
                update(CalvingCall)
                .where(CalvingCall.id == next_id, CalvingCall.status == "queued")
                .values(status="dialling", dialled_at=now)
                .returning(CalvingCall)
            )
        ).scalar_one_or_none()
        await session.commit()
    return row


async def _dial_next(today: date) -> None:
    """Ring the next queued farmer, if any is due and Raya has room.

    The clock is read afresh at each step: a list fetch or a ticket check can take
    long enough to cross closing time, or to bring two dials closer than DIAL_GAP.
    """
    global _paused_until
    now = _now()
    if now < _paused_until or not in_calling_hours(now):
        return
    row = await _claim_next(now, today)
    if row is None:
        return
    if not allowed(row.farmer_mobile):
        await _record(row.id, status="skipped", call_error="not_allowed")
        return
    pending = await _pending_ticket(row)
    if pending is None:
        # Tomorrow for this farmer, so one farmer's bad answer cannot hold the queue all day;
        # a short pause for the rest, in case the check is down for everyone.
        _paused_until = _now() + _TICKET_CHECK_PAUSE
        await _record(row.id, status="queued", due_on=today + timedelta(days=1), call_error="ticket_check_failed")
        return
    if pending:
        logger.info("Calving call skipped id=%s reason=pending_ticket", row.id)
        await _record(row.id, status="skipped", call_error="pending_ticket")
        return
    row.species = await _species(row) or None
    if not in_calling_hours(_now()):
        await _record(row.id, status="queued", call_error="after_hours")
        return
    try:
        call_uuid = await outbound_call.initiate_call(
            _agent_id(),
            row.farmer_mobile,
            # The collar call's keys, so the heat-alert agent can speak this script too.
            {"script": script(row, today), "animal_no": row.animal_tag_no, "tag_no": "", "alert_id": str(row.id)},
        )
    except outbound_call.OutboundCallError as exc:
        if exc.retry_after is not None:
            # Raya's limit, or it was unreachable: nothing was placed. Back in the queue, after a pause.
            _paused_until = _now() + timedelta(seconds=exc.retry_after)
            await _record(row.id, status="queued", call_error=str(exc)[:64])
            return
        # A refusal, or an ambiguous answer that may have placed the call: never dialled again.
        logger.error(
            "Calving call not placed id=%s reason=%s", row.id, exc,
            extra={"event": "calving_call_not_placed", "step": "calving_call", "error_type": str(exc)[:64],
                   "outcome": "error"},
        )
        await _record(row.id, status="failed", call_error=str(exc)[:64], species=row.species, dialled_at=_now())
        return
    logger.info("Calving call placed id=%s call_uuid=%s attempt=%s", row.id, call_uuid, row.attempts + 1)
    # The dial's own time, not the claim's: DIAL_GAP is measured from it.
    await _record(
        row.id, status="dialled", outbound_call_uuid=call_uuid, attempts=row.attempts + 1, species=row.species,
        dialled_at=_now(), outcome_checked_at=None, pending_at=None, call_error=None,
    )


async def _settle(now: datetime, today: date) -> None:
    """Read the outcome of calls in progress; an unanswered one is queued for its retry tomorrow."""
    from agents.tools.ai_call import session_booking_confirmed

    async with get_webhook_session() as session:
        await session.execute(
            update(CalvingCall)
            .where(CalvingCall.status == "dialling", CalvingCall.dialled_at <= now - _DIAL_INTERRUPTED_AFTER)
            .values(status="failed", call_error="dial_interrupted")
        )
        rows = (
            await session.execute(
                select(CalvingCall)
                .where(
                    CalvingCall.status == "dialled",
                    CalvingCall.dialled_at <= now - _OUTCOME_FIRST_READ,
                    or_(
                        CalvingCall.outcome_checked_at.is_(None),
                        CalvingCall.outcome_checked_at <= now - _OUTCOME_READ_EVERY,
                    ),
                )
                .order_by(CalvingCall.dialled_at)
                .limit(10)
            )
        ).scalars().all()
        await session.commit()
    for row in rows:
        outcome = await outbound_call.call_outcome(row.outbound_call_uuid)
        age = now - row.dialled_at
        tomorrow = today + timedelta(days=1)
        if outcome == "Failure":
            if row.attempts <= RETRIES and in_window(row, tomorrow):
                await _record(row.id, status="queued", due_on=tomorrow, call_error="unanswered")
            else:
                await _record(row.id, status="unanswered", outcome_checked_at=now)
        elif (
            outcome == "Completed"
            # Once Raya has said Pending, a poll that fails does not free the call's line; only the ceiling does.
            or (outcome is None and row.pending_at is None and age >= _NO_OUTCOME_AFTER)
            or age >= _PENDING_AT_MOST
        ):
            if outcome != "Completed" and age >= _PENDING_AT_MOST:
                logger.error(
                    "Calving call still in progress after 2 h, its line freed id=%s call_uuid=%s outcome=%s",
                    row.id, row.outbound_call_uuid, outcome,
                    extra={"event": "calving_call_stuck", "step": "calving_call", "outcome": "error"},
                )
            # Raya's outcome API may not answer; the booking marker on the voice session (the call UUID) still does.
            booked = await session_booking_confirmed(row.outbound_call_uuid)
            status = "answered" if outcome == "Completed" or booked else "unknown"
            await _record(row.id, status=status, call_booked=booked, outcome_checked_at=now)
        elif outcome == "Pending":
            await _record(row.id, outcome_checked_at=now, pending_at=now)
        else:
            await _record(row.id, outcome_checked_at=now)


async def _carry_over(today: date, hours_over: bool) -> None:
    """A queued call not rung on its day moves to the next calling day, until its calving is past MAX_DAYS.

    The row would otherwise keep the animal from ever being picked again for this calving.
    """
    next_due = today + timedelta(days=1) if hours_over else today
    missed = (CalvingCall.status == "queued", CalvingCall.due_on < next_due)
    async with get_webhook_session() as session:
        await session.execute(
            update(CalvingCall)
            .where(*missed, CalvingCall.last_calving_date < next_due - timedelta(days=MAX_DAYS))
            .values(status="expired")
        )
        await session.execute(update(CalvingCall).where(*missed).values(due_on=next_due))
        await session.commit()


async def _report(today: date) -> None:
    """One log line per union with the day's calls, once a day after calling hours."""
    key = build_cache_key(f"reported:{today.isoformat()}", namespace=_NAMESPACE)
    if not await redis_client.set(key, "1", ex=_DAY_KEY_SECONDS, nx=True):
        return
    start = datetime.combine(today, time(0), tzinfo=outbound_call.IST)
    async with get_webhook_session() as session:
        rows = (
            await session.execute(
                select(CalvingCall.union_code, CalvingCall.status, CalvingCall.call_booked, func.count())
                .where(or_(CalvingCall.picked_on == today, CalvingCall.dialled_at >= start))
                .group_by(CalvingCall.union_code, CalvingCall.status, CalvingCall.call_booked)
            )
        ).all()
    unions: dict[str, dict[str, int]] = {}
    for union_code, status, booked, count in rows:
        counts = unions.setdefault(union_code, {})
        counts[status] = counts.get(status, 0) + count
        if booked:
            counts["booked"] = counts.get("booked", 0) + count
    for union_code, counts in sorted(unions.items()):
        logger.info(
            "Calving calls day=%s union=%s %s", today.isoformat(), union_code,
            " ".join(f"{name}={count}" for name, count in sorted(counts.items())),
            extra={"event": "calving_calls_day", "step": "calving_call", "outcome": "ok"},
        )


async def _record(row_id: uuid.UUID, **values) -> None:
    async with get_webhook_session() as session:
        await session.execute(update(CalvingCall).where(CalvingCall.id == row_id).values(**values))
        await session.commit()


# --- the worker ---

async def _lead() -> bool:
    """Hold the lease that lets one replica do the work; it lapses if that replica stops."""
    if await redis_client.set(_LEASE_KEY, _LEASE_TOKEN, ex=_LEASE_SECONDS, nx=True):
        return True
    if await redis_client.get(_LEASE_KEY) == _LEASE_TOKEN:
        await redis_client.expire(_LEASE_KEY, _LEASE_SECONDS)
        return True
    return False


async def tick(now: datetime) -> None:
    if not await _lead():
        return
    today, at = _local(now).date(), _local(now).time()
    await _carry_over(today, hours_over=at >= CALL_UNTIL)
    await _settle(now, today)
    if in_calling_hours(now):
        for union_code in _codes(settings.calving_call_union_codes):
            await _pick(union_code, today)
        await _dial_next(today)
    elif at >= REPORT_AT:
        await _report(today)


async def _run() -> None:
    while True:
        pause = _TICK_SECONDS
        try:
            await tick(_now())
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Calving call worker tick failed",
                extra={"event": "calving_call_tick_failed", "step": "calving_call", "outcome": "error"},
            )
            pause = _ERROR_PAUSE_SECONDS
        await asyncio.sleep(pause)


async def start() -> None:
    global _task
    if _task is not None or not enabled():
        return
    _task = asyncio.create_task(_run(), name="calving-call-worker")
    logger.info(
        "Calving call worker started unions=%s daily_cap=%s max_concurrent=%s only_numbers=%s",
        ",".join(_codes(settings.calving_call_union_codes)), settings.calving_call_daily_cap,
        settings.calving_call_max_concurrent, bool(_codes(settings.calving_call_only_numbers)),
    )


async def stop() -> None:
    """Stop the worker and give up the lease, so another replica takes over at once."""
    global _task
    if _task is None:
        return
    _task.cancel()
    await asyncio.gather(_task, return_exceptions=True)
    _task = None
    try:
        if await redis_client.get(_LEASE_KEY) == _LEASE_TOKEN:
            await redis_client.delete(_LEASE_KEY)
    except Exception:
        logger.warning("Calving call lease not released", exc_info=True)


# --- the voice side ---

def _session_key(session_id: str) -> str:
    return f"{session_id}_calving_call"


async def context_for_call(session_id: str, mobile: str | None, call_type: str | None) -> HeatAlertCall | None:
    """The calving call this outbound voice session answers, if it is one of ours.

    Raya's session id for a call we placed is the call UUID it returned, so the
    match is exact; the mobile we rang in the last few hours is the fallback.
    Inbound turns never look. A failure here leaves the call a plain one.
    """
    if not (enabled() and is_outbound(call_type)):
        return None
    try:
        cached = await get_cache(_session_key(session_id))
        if isinstance(cached, dict) and cached.get("event_id"):
            return HeatAlertCall(**cached)
        row = await _placed_call(session_id, mobile)
        if row is None:
            return None
        call = HeatAlertCall(
            event_id=str(row.id),
            alert_id="",
            animal_no=row.animal_tag_no,
            tag_no="",
            union_code=row.union_code,
            society_code=row.society_code,
            farmer_code=row.farmer_code,
            script=script(row, _local(row.dialled_at).date()),
            species=row.species or "",
            kind="calving",
        )
        await set_cache(_session_key(session_id), asdict(call), ttl=_SESSION_TTL)
    except Exception:
        logger.warning("Calving call lookup failed session_id=%s", session_id, exc_info=True)
        return None
    logger.info("Voice session is a calving call session_id=%s row_id=%s", session_id, call.event_id)
    return call


async def _placed_call(session_id: str, mobile: str | None) -> CalvingCall | None:
    placed = CalvingCall.outbound_call_uuid.is_not(None)
    async with get_webhook_session() as session:
        row = (
            await session.execute(
                select(CalvingCall).where(placed, CalvingCall.outbound_call_uuid == session_id).limit(1)
            )
        ).scalar_one_or_none()
        if row is None and mobile:
            row = (
                await session.execute(
                    select(CalvingCall)
                    .where(
                        placed,
                        CalvingCall.farmer_mobile == mobile,
                        CalvingCall.dialled_at > _now() - _ANSWER_WINDOW,
                    )
                    .order_by(CalvingCall.dialled_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
    return row
