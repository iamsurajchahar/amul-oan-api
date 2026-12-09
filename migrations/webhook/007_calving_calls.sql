-- Calving reminder calls (app/services/calving_call.py): one row per animal per
-- calving, picked from Amul Pashudhan's GetCalvingAnimals list. The webhook cleanup
-- worker does not touch this table: a kept row is how an animal is never rung
-- twice for the same calving.

CREATE TABLE IF NOT EXISTS calving_calls (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    picked_on DATE NOT NULL,
    due_on DATE NOT NULL,

    union_code VARCHAR(64) NOT NULL,
    society_code VARCHAR(64) NOT NULL,
    farmer_code VARCHAR(64) NOT NULL,
    farmer_mobile VARCHAR(32) NOT NULL,
    animal_tag_no VARCHAR(64) NOT NULL,
    last_calving_date DATE NOT NULL,
    species VARCHAR(16),

    status VARCHAR(16) NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    dialled_at TIMESTAMPTZ,
    outbound_call_uuid VARCHAR(64),
    outcome_checked_at TIMESTAMPTZ,
    pending_at TIMESTAMPTZ,
    call_error VARCHAR(64),
    call_booked BOOLEAN NOT NULL DEFAULT FALSE,

    CONSTRAINT uq_calving_calls_animal_calving UNIQUE (animal_tag_no, last_calving_date)
);

CREATE INDEX IF NOT EXISTS ix_calving_calls_status_due_on
    ON calving_calls (status, due_on);
CREATE INDEX IF NOT EXISTS ix_calving_calls_outbound_call_uuid
    ON calving_calls (outbound_call_uuid);
CREATE INDEX IF NOT EXISTS ix_calving_calls_union_calving
    ON calving_calls (union_code, last_calving_date);
