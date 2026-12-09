"""SQLAlchemy ORM model for partner webhook payload storage.

This model is intentionally denormalized and short-lived (24h retention by
default). We keep key lookup columns plus the full payload for compatibility
with schema changes from the sender.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class WebhookBase(DeclarativeBase):
    pass


class HeatAlertWebhookEvent(WebhookBase):
    """One inbound partner heat-alert webhook payload."""

    __tablename__ = "heat_alert_webhook_events"
    __table_args__ = (
        Index("ix_heat_alert_events_received_at", "received_at"),
        Index("ix_heat_alert_events_farmer_contact", "farmer_contact"),
        Index("ix_heat_alert_events_device_id", "device_id"),
        UniqueConstraint(
            "alert_id",
            "farmer_contact",
            name="uq_heat_alert_events_alert_id_farmer_contact",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    alert_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    device_id: Mapped[str] = mapped_column(String(128), nullable=False)
    notification_type: Mapped[str | None] = mapped_column(String(64))
    alert_type: Mapped[str | None] = mapped_column(String(32))
    heat_score: Mapped[str | None] = mapped_column(String(32))

    tag_no: Mapped[str | None] = mapped_column(String(64))
    system_tag_no: Mapped[str | None] = mapped_column(String(64))
    pashuaadhar_no: Mapped[str | None] = mapped_column(String(64))

    farm_name: Mapped[str | None] = mapped_column(String(256))
    farm_id: Mapped[str | None] = mapped_column(String(64))
    union_code: Mapped[str | None] = mapped_column(String(64))
    society_code: Mapped[str | None] = mapped_column(String(64), index=True)
    farmer_code: Mapped[str | None] = mapped_column(String(64), index=True)
    farmer_contact: Mapped[str | None] = mapped_column(String(32))

    ai_window_start_time_raw: Mapped[str | None] = mapped_column(Text)
    ai_window_end_time_raw: Mapped[str | None] = mapped_column(Text)
    alert_time_raw: Mapped[str | None] = mapped_column(Text)
    timestamp_raw: Mapped[str | None] = mapped_column(Text)
    msg_title: Mapped[str | None] = mapped_column(Text)
    msg_body: Mapped[str | None] = mapped_column(Text)
    booking_url: Mapped[str | None] = mapped_column(Text)
    called: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    call_booked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # The outbound call (app/services/heat_alert_call.py): when it is due, the
    # provider's id once placed, and why it was not.
    call_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outbound_call_uuid: Mapped[str | None] = mapped_column(String(64))
    call_error: Mapped[str | None] = mapped_column(String(64))
    # The farmer's mobile from Amul Pashudhan by the alert's Pashu Aadhaar: the only
    # number the call and the WhatsApp go to (farmer_contact is the partner's, unused).
    farmer_mobile: Mapped[str | None] = mapped_column(String(32))

    # Parsed timestamps (if parseable) improve queryability.
    ai_window_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ai_window_end_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    partner_timestamp_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    partner_alert_epoch_s: Mapped[int | None] = mapped_column(BigInteger)

    payload_raw: Mapped[dict] = mapped_column(JSONB, nullable=False)


class CalvingCall(WebhookBase):
    """One animal's calving reminder call (app/services/calving_call.py).

    Not cleaned up: a kept row is how an animal is never rung twice for the same calving.
    """

    __tablename__ = "calving_calls"
    __table_args__ = (
        Index("ix_calving_calls_status_due_on", "status", "due_on"),
        Index("ix_calving_calls_outbound_call_uuid", "outbound_call_uuid"),
        Index("ix_calving_calls_union_calving", "union_code", "last_calving_date"),
        UniqueConstraint("animal_tag_no", "last_calving_date", name="uq_calving_calls_animal_calving"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    picked_on: Mapped[date] = mapped_column(Date, nullable=False)
    # The day it is rung: the day it was picked, or the next day for its one retry.
    due_on: Mapped[date] = mapped_column(Date, nullable=False)

    union_code: Mapped[str] = mapped_column(String(64), nullable=False)
    society_code: Mapped[str] = mapped_column(String(64), nullable=False)
    farmer_code: Mapped[str] = mapped_column(String(64), nullable=False)
    farmer_mobile: Mapped[str] = mapped_column(String(32), nullable=False)
    # The Pashu Aadhaar (ear tag) Amul Pashudhan lists the animal under.
    animal_tag_no: Mapped[str] = mapped_column(String(64), nullable=False)
    last_calving_date: Mapped[date] = mapped_column(Date, nullable=False)
    # "cow" or "buffalo" when known at dial time, so the script and the agent need not ask.
    species: Mapped[str | None] = mapped_column(String(16))

    # queued, dialling, dialled (in progress), then answered, unanswered, unknown (Raya gave no
    # outcome), skipped, failed or expired.
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued", server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    dialled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outbound_call_uuid: Mapped[str | None] = mapped_column(String(64))
    outcome_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When Raya last said the call was in progress: a poll that fails after that does not free its line.
    pending_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    call_error: Mapped[str | None] = mapped_column(String(64))
    call_booked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
