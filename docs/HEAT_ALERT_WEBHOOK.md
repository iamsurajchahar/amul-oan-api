# Partner Heat-Alert Webhook

Inbound partner alerts are accepted at:

`POST /api/webhooks/alerts`

The alert kind is not in the URL. `notification_type` in the body is required.
Today the only value is `heat`. Input is case-insensitive and stored as lowercase.
A missing or unknown value returns `422`.

Auth:
- `Authorization: Bearer <token>` (a static shared secret, not a JWT)
- token value must match `WEBHOOK_SHARED_TOKEN`
- missing/invalid token → `401`
- token unset in env → `503` (fail closed)

Request body uses the partner's wire keys (including spaces/casing), for example:
`alertID`, `deviceid`, `tag no`, `Pashuaadhar No`, `AI Window start_time`.
`Pashuaadhar No`, `tag no`, and `booking_url` must be non-empty because they are
sent to the single-farmer Sarlaben WhatsApp API. A missing value returns `422`
before the event is stored. `farmer_contact` is required and stored, but no one is
messaged or called on it.

The farmer is reached only on the mobile Amul Pashudhan registers for the animal:
`GET <AMULPASHUDHAN_BASE_URL>/GetFarmerMobileByTagNo?tagNo=<Pashuaadhar No>`
(bearer `PASHUGPT_TOKEN`), field `farmerMobileNo`, kept in `farmer_mobile`. For
each newly stored alert, the service looks it up and, when found, calls
`POST <SARLABEN_WHATSAPP_BASE_URL>/api/whatsapp/heat-alert` with this mapping:
- looked-up mobile → `mobile`
- `Pashuaadhar No` → `animalNo`
- `tag no` → `tagNo`
- `booking_url` → `bookingLink`

The database idempotency key (`alertID`, `farmer_contact`) also prevents a webhook
retry from sending the same WhatsApp message twice. The row is stored and its call
scheduled before the lookup and the send; a failed lookup or send is logged and the
webhook still returns `202`. No mobile found means no WhatsApp.

The internal `called` and `call_booked` status columns both default to `false`.
They are managed by application actions and are not accepted from webhook payloads.

## Outbound call

With `RAYA_HEAT_ALERT_AGENT_ID` and `RAYA_OUTBOUND_CALL_API_KEY` set, each new alert
gets a call `HEAT_ALERT_CALL_DELAY_SECONDS` (default 600) after it is stored, through
the Raya call API (`RAYA_OUTBOUND_CALL_API_URL`) with that agent. The agent receives
`agent_args`: `script` (`assets/prompts/heat_alert_call_script_gu.md` rendered
with the animal and tag numbers), `animal_no`, `tag_no`, `alert_id`.

Before dialling, the row is claimed by setting `called=true` in one statement that
also checks `call_booked=false` and that the AI window has not ended, so a second
replica or a restart cannot ring the same farmer twice. Calls due between 22:00 and
06:00 IST move to 06:00. With no `farmer_mobile` from ingest, the mobile is looked
up again: none registered stops the call (`mobile_not_found`); no answer (timeout,
5xx, auth) releases the claim (`mobile_lookup_failed`) and the call is tried again
2 to 4 minutes later while the AI window is open. Then two checks, each recorded in `call_error` when it
stops the call: `HEAT_ALERT_CALL_ONLY_NUMBERS` (test phase: when set, only those
looked-up mobiles are rung, `not_in_only_numbers`) and Amul Pashudhan's `GetFarmerTicketSummary`
for the alert's account (`pending_ticket`). The account is the alert's union, society
and farmer code; when the partner omits the union code it is taken from the farmer
cache entry for the looked-up mobile that matches the other two. A ticket lookup that fails
does not stop the call.

The provider's call id lands in `outbound_call_uuid`. A refused call (4xx) releases
the claim with the reason in `call_error`; a timeout or 5xx keeps `called=true`,
since the call may exist. Timers live in the process; on startup every row with a
due time and `called=false` is rescheduled.

When the farmer answers, Raya sends the voice turn with `session_id` equal to the
call UUID it returned on `POST /api/call`, `call_type=outbound` and the phone as
`+91…` (seen 2026-10-26). The voice adapter matches the session id to
`outbound_call_uuid`, or failing that the phone to the `farmer_mobile` of a call placed in the last three
hours, keeps the match on the session in Redis, skips the
milk-readout consent gate, and tells the agent which animal and account the call
is about so a "yes" runs the AI booking for it. A booking made on that session
sets `call_booked=true`.

Successful response (`202 Accepted`):
```json
{
  "accepted": true,
  "id": "<uuid>",
  "received_at": "<iso8601-utc>"
}
```

Persistence:
- rows are stored in a dedicated Postgres database (`WEBHOOK_DB_URL`)
- table: `heat_alert_webhook_events` (see `migrations/webhook/001_init.sql`)
- full payload is kept in `payload_raw` (JSONB) plus selected searchable columns
- DB missing/unconfigured → `503`

Retention:
- background worker hard-deletes rows older than `WEBHOOK_RETENTION_HOURS` (default `24`)
- cadence: `WEBHOOK_CLEANUP_INTERVAL_SECONDS` (default `900`)
- worker is a no-op when `WEBHOOK_DB_URL` is unset

Env reference: the heat-alert block in `example.env`.

## Calving reminder calls

Not a webhook, but the same database and Raya account: `app/services/calving_call.py`
rings farmers whose animal calved 45 to 60 days ago, to offer the AI booking again.
Off unless `CALVING_CALL_UNION_CODES` is set (plus the Raya key, an agent id and
`WEBHOOK_DB_URL`). One replica does the work, holding a Redis lease.

- Once a day, between 10:00 and 17:00 IST, each listed union's
  `GET <AMULPASHUDHAN_BASE_URL>/GetCalvingAnimals?unionCode=&minDays=45&maxDays=60`
  (bearer `PASHUGPT_TOKEN`) is read and up to `CALVING_CALL_DAILY_CAP` (default 100,
  next-day retries included) rows are added to `calving_calls`: one animal per mobile,
  the most recent calvings first, no animal already called for the same calving, no
  mobile rung in the last 7 days, no union barred from AI booking (Kutch). With
  `CALVING_CALL_ONLY_NUMBERS` set, only those mobiles are queued or rung.
- The queue is rung 10:00 to 17:00 IST, checked again just before each dial, only for
  unions still in `CALVING_CALL_UNION_CODES`. New calls start at least 25 s apart,
  counted from the previous dial (Raya allows one per 20 s per key), with at most
  `CALVING_CALL_MAX_CONCURRENT` (default 5) in progress. A pending ticket in
  `GetFarmerTicketSummary` skips the farmer; when that check cannot answer (an error,
  or a reply without `pendingTickets`), the farmer moves to the next day and dialling
  waits 5 minutes. A row becomes `dialling` before
  the dial, so it is never rung twice; a 429 or an unreachable Raya puts it back in the
  queue and pauses dialling.
- The agent (`RAYA_CALVING_CALL_AGENT_ID`, else `RAYA_HEAT_ALERT_AGENT_ID`) gets the
  collar call's `agent_args`: `script` is Amul's text
  (`assets/prompts/calving_call_script_gu.md`) with the species, the Pashu Aadhaar and
  the days since calving.
- The outcome is read from `GET <RAYA_OUTBOUND_CALL_API_URL>/<call uuid>`: `Failure`
  (not answered) is tried once more the next day if that is still within 60 days of
  the calving, else `unanswered`; `Completed` is `answered`, with `call_booked` from the
  voice session's booking. Once Raya has said `Pending` (`pending_at`), the call keeps
  counting as in progress, a failed poll included, up to 2 hours (then `unknown`, logged
  as `event=calving_call_stuck`). A call Raya never gave an outcome for stops counting
  after 20 minutes (`unknown`).
- A queued call not rung on its day moves to the next day, until its calving is more
  than 60 days old (`expired`); no call goes out past day 60.
- The voice side matches the call as for the collar call, a call UUID of either kind
  before a mobile, and the agent hint says it is a calving reminder: a farmer who says
  the animal is inseminated or pregnant is not booked.
- After 17:30 IST one log line per union (`event=calving_calls_day`) gives the day's
  counts by status. Rows are never deleted.

## Deploy checklist

1. Create a dedicated Postgres DB/user for webhook storage.
2. Apply the schema migration before deploying the matching application code:
   - fresh database: `psql "$WEBHOOK_DSN" -f migrations/webhook/001_init.sql`
   - existing database: apply `migrations/webhook/003_booking_url.sql`, `migrations/webhook/004_call_flags.sql`, `migrations/webhook/005_outbound_call.sql`, `migrations/webhook/006_farmer_mobile.sql`, then `migrations/webhook/007_calving_calls.sql`
3. Set runtime env on this service:
   - `WEBHOOK_SHARED_TOKEN`
   - `WEBHOOK_DB_URL` (`postgresql+asyncpg://...`)
   - `SARLABEN_WHATSAPP_API_KEY`
   - optional: `SARLABEN_WHATSAPP_BASE_URL` (defaults to `https://comm.amul.in/sarlaben`)
   - optional: `SARLABEN_WHATSAPP_TIMEOUT_SECONDS` (defaults to `15`)
   - optional: `WEBHOOK_DB_POOL_SIZE`, `WEBHOOK_RETENTION_HOURS`, `WEBHOOK_CLEANUP_INTERVAL_SECONDS`
   - outbound call: `RAYA_OUTBOUND_CALL_API_KEY`, `RAYA_HEAT_ALERT_AGENT_ID`; optional `RAYA_OUTBOUND_CALL_API_URL`, `HEAT_ALERT_CALL_DELAY_SECONDS`, `HEAT_ALERT_CALL_ONLY_NUMBERS`
   - calving reminder calls (see below): `CALVING_CALL_UNION_CODES`; optional `CALVING_CALL_DAILY_CAP`, `CALVING_CALL_MAX_CONCURRENT`, `CALVING_CALL_ONLY_NUMBERS`, `RAYA_CALVING_CALL_AGENT_ID`
4. Restart the API process and confirm startup log includes webhook cleanup worker start (or the "not started: WEBHOOK_DB_URL not configured" skip line).
5. Smoke test:
   ```bash
   SMOKE_ALERT_ID="smoke-booking-url-$(date +%s)"
   SMOKE_TIMESTAMP="$(date -u +'%Y-%m-%dT%H:%M:%S.000Z')"
   SMOKE_RESPONSE_FILE="$(mktemp)"
   : "${SMOKE_FARMER_MOBILE:?stored only, not messaged}"
   : "${SMOKE_ANIMAL_NO:?a test animal whose registered mobile is a safe WhatsApp recipient}"
   : "${SMOKE_TAG_NO:?set a test tag number}"
   : "${SMOKE_BOOKING_URL:?set a test booking URL}"

   SMOKE_HTTP_STATUS="$(curl -sS -o "$SMOKE_RESPONSE_FILE" -w '%{http_code}' \
     -X POST "$BASE_URL/api/webhooks/alerts" \
     -H "Content-Type: application/json" \
     -H "Authorization: Bearer $WEBHOOK_SHARED_TOKEN" \
     -d "{
       \"alertID\": \"$SMOKE_ALERT_ID\",
       \"deviceid\": \"SMOKE-BOOKING-URL\",
       \"alert_type\": \"Amber\",
       \"notification_type\": \"heat\",
       \"AI Window start_time\": \"$SMOKE_TIMESTAMP\",
       \"AI Window end_time\": \"$SMOKE_TIMESTAMP\",
       \"timestamp\": \"$SMOKE_TIMESTAMP\",
       \"farmer_contact\": \"$SMOKE_FARMER_MOBILE\",
       \"Pashuaadhar No\": \"$SMOKE_ANIMAL_NO\",
       \"tag no\": \"$SMOKE_TAG_NO\",
       \"booking_url\": \"$SMOKE_BOOKING_URL\"
     }")"

   cat "$SMOKE_RESPONSE_FILE"
   test "$SMOKE_HTTP_STATUS" = "202"
   ```
6. Verify both persisted copies of the URL using the same shell variables:
   ```bash
   SMOKE_MATCHES="$(psql "$WEBHOOK_DSN" -Atc "
     SELECT count(*)
     FROM heat_alert_webhook_events
     WHERE alert_id = '$SMOKE_ALERT_ID'
       AND booking_url = '$SMOKE_BOOKING_URL'
       AND payload_raw->>'booking_url' = '$SMOKE_BOOKING_URL';
   ")"

   test "$SMOKE_MATCHES" = "1"
   echo "booking_url persistence smoke test passed"
   rm -f "$SMOKE_RESPONSE_FILE"
   ```
7. Confirm the smoke row disappears after the configured retention period.
