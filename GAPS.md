# Gaps and fixes

Reviewed `app.py` against the README. The three support tickets were real, and the same file had a tenant data leak plus two races the agent can hit because it retries timed-out calls and runs several workers at once.

Run the tests with the project virtualenv:

```bash
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

`python app.py` still drops and reseeds `crm.db` on startup. Restart it to load these fixes. The seed data itself was not rewritten.

## #4127 — follow-ups fired 5 hours 30 minutes late

Acme's timezone is `Asia/Kolkata` (UTC+5:30). A rep who scheduled 09:00 was called at 14:30.

`schedule_followup` stripped the timezone and stored the wall-clock time as if it were already UTC. The column comment says `due_at_utc` is always UTC, the seed rows really are UTC (09:00 IST is stored as 03:30), and `GET /followups/due` compares that column with UTC now. So a 09:00 appointment became due at 09:00 UTC, which is 14:30 in Kolkata. Every tenant would be off by its own UTC offset, not by a hardcoded 5:30.

**Fix.** Naive `due_local` is read in the tenant timezone and converted to UTC before it is stored. A value that already has an offset keeps that instant and is only converted to UTC, so it is not shifted twice. Display still goes through `to_local`, which treats the stored value as UTC. Seeded follow-ups were already stored correctly and were left as they are.

A missed poll used to stay in `GET /followups/due` forever, and nothing in the API could set `done`. Overdue unfinished follow-ups are still returned, so a down agent does not skip the call. `POST /followups/{id}/done` marks one complete and is safe to retry.

## #4131 — `GET /leads?q=O'Brien` returned 500

Search built SQL with an f-string:

```text
lower(name) LIKE lower('%O'Brien%')
```

The apostrophe closed the string. The same interpolation would let a caller break out of the tenant filter. `%` and `_` were also LIKE wildcards, so a search for `%` matched every lead.

**Fix.** The term, tenant id, limit, and offset are bound parameters. `%`, `_`, and `\` in the term are escaped. `O'Brien` and `D'Souza` match the seeded leads, and a search from Acme cannot return Zenith's rows.

## #4140 — page 2 repeated the last lead from page 1

The list query used `limit(page_size + 1)` while the offset was already `(page - 1) * page_size`. Page size 10 returned 11 rows, and row 11 was the first row of the next page.

**Fix.** The limit is `page_size`. Order is still `id DESC`, which is stable. The response is still a plain list, so existing clients keep the same shape.

## Same WhatsApp message delivered twice

`POST /messages` accepted `Idempotency-Key` and stored it, then always inserted a new row. The agent retries a timed-out call with the same request, so one send became two.

**Fix.** For a given tenant, a key returns the original message and the original id. The same key with a different lead, body, or channel is `409`. A unique constraint on `(tenant_id, idempotency_key)` covers the case where two retries insert at the same time; SQLite still allows several rows with a null key. A blank key is treated as "no key".

Two identical texts without a key stay two sends. A rep can intentionally send the same sentence twice, and the server cannot tell that apart from a retry. Callers that retry have to send the same `Idempotency-Key`.

## Two reps ended up on the same lead

`POST /leads/{id}/claim` read `owner_id`, checked that it was empty, then wrote it. Two workers both saw an unowned lead and both got `200`.

**Fix.** One `UPDATE ... WHERE owner_id IS NULL`, using SQLite `RETURNING`. Only the worker that changes a row wins. The other gets `409`. A retry by the winner returns `200` with the same lead, because the agent retries timed-out calls. A `new` lead still moves to `contacted`. A later stage, such as `won`, is left alone.

SQLite's busy timeout is 30 seconds so the loser waits for the winner's write instead of failing with "database is locked".

## Zenith's confidential note was readable by Acme

`GET /leads/{id}/notes` filtered by lead id only. Lead 50 belongs to Zenith and the seed puts a confidential discount note on it. Acme could read it with `X-Tenant-Id: 1`. The other lead routes already checked the tenant.

**Fix.** Notes are loaded only after the lead is found inside the caller's tenant. A lead from another tenant is `404`, the same response as a missing lead, and the body does not include the note. The same check is used for create, claim, follow-ups, and messages.

## Error handling

Failures now use one JSON shape. `detail` is still present so an existing client that reads FastAPI's field keeps working.

```json
{"detail": "lead not found", "error": {"code": "not_found", "message": "lead not found"}}
```

| Status | `error.code` | When |
|---|---|---|
| 400 | `bad_request` | Idempotency key longer than 255 characters, unknown tenant timezone |
| 401 | `unauthorized` | `X-User-Id` is not a user of this tenant |
| 403 | `forbidden` | A rep who is not the owner notes an owned lead |
| 404 | `not_found` | Unknown tenant, or a lead / follow-up outside this tenant |
| 409 | `conflict` | Lead owned by someone else, or an idempotency key reused for a different payload |
| 422 | `validation_error` | Missing headers, blank name or body, bad paging |
| 500 | `internal_error` | Unexpected or database errors. The message is always "Internal server error"; the driver text is logged, not returned |

The request session is rolled back if the handler raises. Writes require `X-User-Id`, which matches the README. Reads still require only `X-Tenant-Id`. Empty names, notes, and message bodies are rejected. `page` is capped and `within_minutes` must be between 0 and 10080.

## Product rule that was kept

On an owned lead, only that owner or the tenant's agent user can add a note. An unowned lead still accepts a note from any user of the tenant. Tests cover both sides.

## Left alone on purpose

- Starting `app.py` still reseeds `crm.db`. That is how the exercise boots, and it would be the wrong behavior for a real production process.
- There is no login system beyond the two headers the clients already send.
- Message responses still omit the body, and a queued message stays `queued`. Nothing here talks to WhatsApp.
- The lead list is still a bare array. Adding `total` or `has_next` would break clients that expect a list.
- Overdue follow-ups stay visible until something calls `POST /followups/{id}/done`. Hiding them after a short window would drop a call when the agent was down. The agent has to call the new endpoint after it acts, or the same follow-up will keep coming back every minute.
- Follow-ups can be scheduled by any user of the tenant, not only the lead's owner. The README does not restrict that.
- Notes do not grow their own `tenant_id`. The lead's tenant is the boundary, and every note route now checks it.
- The hand-written search SQL stayed. It is parameterized now. Rewriting it as `ilike` would not change the result for this data.
- `GET /` is still 404. The page to open is `/docs`.
