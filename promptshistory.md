# Prompt history — stantech-ai

Summary of the prompts in this project session and the result of each one. This covers only the Stantech agent-tools API work in this chat.

## 1. `pip3 install -r requirements.txt` fails

**Prompt.** Installing from `requirements.txt` failed. The terminal showed pip ignoring every FastAPI release from 0.104 onward because those releases require a different Python, then:

`No matching distribution found for fastapi>=0.110`

**Result.** `pip3` on this machine is Python 3.7 (`/usr/local/bin/python3`). FastAPI 0.110 and later need Python 3.8 or newer, and current releases need 3.10+. The requirements file was valid. Homebrew already had Python 3.14 at `/opt/homebrew/bin/python3`.

A project virtualenv was created with that interpreter and the requirements were installed into it:

| Package | Installed |
|---|---|
| fastapi | 0.166.0 |
| uvicorn | 0.56.0 |
| sqlalchemy | 2.1.10 |
| pydantic | 2.14.4 |
| tzdata | 2026.6 |

The app is started with `source .venv/bin/activate` and then `python app.py`. Using `pip3` without activating the virtualenv still hits Python 3.7.

## 2. Startup log shows `GET /` and `GET /json/version` as 404

**Prompt.** After `python app.py`, the log contained:

- `GET /` → 404
- `GET /json/version` → 404

The question was why those appear when the app does not define those two routes.

**Result.** The server had started correctly. Those lines are requests that arrived from this machine, not routes the app is missing.

- `GET /` is a browser opening `http://localhost:8000`. There is no home page.
- `GET /json/version` is Cursor or Chrome checking whether port 8000 is a Chrome DevTools target. This service is not Chrome.
- The next line in the same log was `GET /docs` → 200. That is the page the README says to open: http://localhost:8000/docs

No route was added for `/` or `/json/version`.

## 3. Were all requirements installed?

**Prompt.** Confirm whether every package in `requirements.txt` was installed.

**Result.** Yes. `pip check` reported no broken dependencies. All five direct requirements are installed in `.venv`, at the versions in the table above. The other packages in the environment (`starlette`, `anyio`, `pydantic-core`, and the rest) are dependencies those five pulled in. The running server was using this virtualenv.

## 4. Why was a virtualenv created?

**Prompt.** Explain why `.venv` was created.

**Result.** So this project can run on Python 3.14 without changing the Python 3.7 that `pip3` uses.

- `/usr/local/bin/python3` is 3.7 and cannot install `fastapi>=0.110`.
- `/opt/homebrew/bin/python3` is 3.14 and can.

`.venv` is a project-local Python created from the 3.14 interpreter. The requirements live only inside it. After `source .venv/bin/activate`, `python` and `pip` point at that environment.

## 5. Review the README, fix the gaps, add tests and error handling

**Prompt.** Act as a full-stack Python developer. Read `README.md`, find what is missing, fix it, write a gaps file for the gaps and the fixes, add unit tests for the behavior, and add a proper error-handling mechanism.

**Result.** `app.py` was updated. Added `GAPS.md`, `tests/test_api.py`, `tests/conftest.py`, and `requirements-dev.txt` (`pytest`, `httpx`). The first full run had 46 passing tests and 1 failure: the parallel-claim test read the wrong field from its own result tuple. That assertion was corrected. The suite then finished with 47 passed.

Fixes:

| Gap | Fix |
|---|---|
| #4127 Follow-ups fired at 14:30 instead of 09:00 | Naive local time is converted from the tenant timezone to UTC before storage. 09:00 Asia/Kolkata is stored as 03:30 UTC. |
| #4131 `GET /leads?q=O'Brien` returned 500 | Search uses bound parameters. `%` and `_` are escaped. |
| #4140 Page 2 repeated the last lead of page 1 | List limit is `page_size`, not `page_size + 1`. |
| The same WhatsApp message was sent twice | `Idempotency-Key` returns the original message. A unique key per tenant covers two retries at once. |
| Two reps could own the same lead | One `UPDATE ... WHERE owner_id IS NULL`. The loser gets 409. A retry by the winner gets 200. |
| Acme could read Zenith's confidential note on lead 50 | Notes load only after the lead is found in the caller's tenant. |
| No way to finish a follow-up | `POST /followups/{id}/done`. Overdue items stay visible until this is called. |
| Errors were inconsistent, and unexpected errors could leak detail | JSON body keeps `detail` and adds `error.code` / `error.message`. Database and unexpected failures return "Internal server error". Writes require `X-User-Id`. |

The note rule was kept: on an owned lead, only that owner or the agent can add a note. `GAPS.md` also lists what was deliberately left alone, including the reseed on `python app.py`, the bare list response, and no real WhatsApp delivery.

## 6. Test all the changes

**Prompt.** Test all of the changes.

**Result.** Both layers passed.

- Automated: `pytest -v` — 47 passed, 1 deprecation warning from Starlette about `httpx` versus `httpx2`. No test failed.
- Live API on http://127.0.0.1:8000 — 26 checks passed, 0 failed. The running server already had this code.

Live checks included search for `O'Brien`, `D'Souza`, and `%`; pages of 10 with no repeated boundary row (page 1 ended at lead 33, page 2 started at 32); Acme blocked from lead 50's notes while Zenith could read the confidential note; a 09:00 follow-up stored as `2026-12-15T03:30:00` and shown as `2026-12-15 09:00 IST`; mark-done and a repeat of mark-done; claim, same-rep retry, and a 409 for the second rep; a 403 for the non-owner note and a 200 for the agent; one WhatsApp row for two calls with the same idempotency key, and a 409 when that key was reused with a different body; tenant isolation for messages; and the error envelope for a missing tenant header (422), an unknown user (401), a blank name (422), a missing lead (404), and an unknown tenant (404).

The two parallel cases (two workers claiming one lead, two workers retrying one message) were covered by the automated tests. Each left a single owner and a single message.

Those live calls added lead 61 and one queued message to the current `crm.db`. The next `python app.py` reseeds the database and clears them.

## 7. Write this history

**Prompt.** Provide a summary of all prompts and the result of each prompt for this project only, in a file named promptshistory.

**Result.** This file.
