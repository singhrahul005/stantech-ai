"""API tests for the support tickets and the production gaps around them."""
from __future__ import annotations

import threading
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

import app as app_module
from app import FollowUp, Lead, OutboundMessage, User

ACME = 1
ZENITH = 2
RAVI = 1
POOJA = 2
ACME_AGENT = 3
KARAN = 4


def headers(tenant: int, user: int | None = None, idempotency_key: str | None = None) -> dict[str, str]:
    result = {"X-Tenant-Id": str(tenant)}
    if user is not None:
        result["X-User-Id"] = str(user)
    if idempotency_key is not None:
        result["Idempotency-Key"] = idempotency_key
    return result


@contextmanager
def db_session():
    db = app_module.SessionLocal()
    try:
        yield db
    finally:
        db.close()


def create_lead(client: TestClient, name: str = "New Lead", tenant: int = ACME, user: int = RAVI) -> dict:
    response = client.post("/leads", json={"name": name, "company": "Oakwood Motors"}, headers=headers(tenant, user))
    assert response.status_code == 200, response.text
    return response.json()


class TestFollowUpTimezone:
    def test_seeded_rows_are_already_utc_and_display_as_nine_am(self, client):
        with db_session() as db:
            followup = db.query(FollowUp).filter(FollowUp.note == "Demo call").one()
            assert followup.due_at_utc == datetime(2026, 12, 15, 3, 30)
            assert app_module.to_local(followup.due_at_utc, "Asia/Kolkata").startswith("2026-12-15 09:00")

    def test_nine_am_local_is_stored_as_three_thirty_utc(self, client):
        lead = create_lead(client)
        response = client.post(
            f"/leads/{lead['id']}/followups",
            json={"due_local": "2026-12-15T09:00:00", "note": "Morning call"},
            headers=headers(ACME, RAVI),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["due_at_utc"].startswith("2026-12-15T03:30:00")
        assert body["due_local"].startswith("2026-12-15 09:00")
        assert "14:30" not in body["due_local"]
        with db_session() as db:
            stored = db.get(FollowUp, body["id"])
            assert stored.due_at_utc == datetime(2026, 12, 15, 3, 30)

    def test_explicit_offset_is_converted_once(self, client):
        lead = create_lead(client)
        response = client.post(
            f"/leads/{lead['id']}/followups",
            json={"due_local": "2026-12-15T09:00:00+05:30"},
            headers=headers(ACME, RAVI),
        )
        assert response.status_code == 200, response.text
        assert response.json()["due_at_utc"].startswith("2026-12-15T03:30:00")

    def test_followup_becomes_due_at_nine_am_ist_not_two_thirty_pm(self, client, monkeypatch):
        lead = create_lead(client)
        created = client.post(
            f"/leads/{lead['id']}/followups",
            json={"due_local": "2026-12-15T09:00:00"},
            headers=headers(ACME, RAVI),
        )
        followup_id = created.json()["id"]

        monkeypatch.setattr(app_module, "utc_now", lambda: datetime(2026, 12, 15, 3, 0))
        too_early = client.get("/followups/due", params={"within_minutes": 20}, headers=headers(ACME))
        assert followup_id not in {row["id"] for row in too_early.json()}

        monkeypatch.setattr(app_module, "utc_now", lambda: datetime(2026, 12, 15, 3, 30))
        due_now = client.get("/followups/due", params={"within_minutes": 0}, headers=headers(ACME))
        assert followup_id in {row["id"] for row in due_now.json()}

    def test_overdue_followup_stays_until_marked_done(self, client, monkeypatch):
        lead = create_lead(client)
        created = client.post(
            f"/leads/{lead['id']}/followups",
            json={"due_local": "2026-12-15T09:00:00"},
            headers=headers(ACME, RAVI),
        )
        followup_id = created.json()["id"]
        monkeypatch.setattr(app_module, "utc_now", lambda: datetime(2026, 12, 15, 8, 0))
        still_due = client.get("/followups/due", params={"within_minutes": 0}, headers=headers(ACME))
        assert followup_id in {row["id"] for row in still_due.json()}

        done = client.post(f"/followups/{followup_id}/done", headers=headers(ACME, RAVI))
        assert done.status_code == 200, done.text
        assert done.json()["done"] is True
        again = client.post(f"/followups/{followup_id}/done", headers=headers(ACME, RAVI))
        assert again.status_code == 200
        assert again.json()["id"] == followup_id

        after = client.get("/followups/due", params={"within_minutes": 0}, headers=headers(ACME))
        assert followup_id not in {row["id"] for row in after.json()}

    def test_other_tenant_cannot_complete_a_followup(self, client):
        lead = create_lead(client)
        created = client.post(
            f"/leads/{lead['id']}/followups",
            json={"due_local": "2026-12-15T09:00:00"},
            headers=headers(ACME, RAVI),
        )
        response = client.post(f"/followups/{created.json()['id']}/done", headers=headers(ZENITH, KARAN))
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    def test_schedule_requires_a_user(self, client):
        lead = create_lead(client)
        response = client.post(
            f"/leads/{lead['id']}/followups",
            json={"due_local": "2026-12-15T09:00:00"},
            headers=headers(ACME),
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"


class TestSearch:
    def test_apostrophe_in_the_name_does_not_crash(self, client):
        obrien = client.get("/leads", params={"q": "O'Brien"}, headers=headers(ACME))
        assert obrien.status_code == 200, obrien.text
        assert "Siobhan O'Brien" in {row["name"] for row in obrien.json()}

        dsouza = client.get("/leads", params={"q": "D'Souza"}, headers=headers(ACME))
        assert dsouza.status_code == 200, dsouza.text
        assert "Marcus D'Souza" in {row["name"] for row in dsouza.json()}

    def test_search_is_case_insensitive(self, client):
        response = client.get("/leads", params={"q": "o'brien"}, headers=headers(ACME))
        assert response.status_code == 200
        assert "Siobhan O'Brien" in {row["name"] for row in response.json()}

    def test_search_does_not_treat_wildcards_as_match_everything(self, client):
        for term in ("%", "_", "' OR 1=1 --"):
            response = client.get("/leads", params={"q": term}, headers=headers(ACME))
            assert response.status_code == 200, response.text
            assert response.json() == []

    def test_search_stays_inside_the_tenant(self, client):
        zenith_lead = client.get("/leads/50", headers=headers(ZENITH))
        assert zenith_lead.status_code == 200
        response = client.get("/leads", params={"q": zenith_lead.json()["name"]}, headers=headers(ACME))
        assert response.status_code == 200
        assert all(row["id"] != 50 for row in response.json())

    def test_search_pages_do_not_overlap_or_grow(self, client):
        for index in range(15):
            create_lead(client, name=f"Pat O'Brien {index:02d}")
        page1 = client.get("/leads", params={"q": "Pat O'Brien", "page": 1, "page_size": 10}, headers=headers(ACME))
        page2 = client.get("/leads", params={"q": "Pat O'Brien", "page": 2, "page_size": 10}, headers=headers(ACME))
        assert page1.status_code == 200 and page2.status_code == 200
        rows1, rows2 = page1.json(), page2.json()
        assert len(rows1) == 10
        assert len(rows2) == 5
        assert {row["id"] for row in rows1}.isdisjoint({row["id"] for row in rows2})


class TestPagination:
    def test_pages_are_the_requested_length_and_do_not_repeat(self, client):
        seen: list[int] = []
        previous_last = None
        for page in range(1, 10):
            response = client.get("/leads", params={"page": page, "page_size": 10}, headers=headers(ACME))
            assert response.status_code == 200, response.text
            rows = response.json()
            if not rows:
                break
            assert len(rows) <= 10
            if page < 5:
                assert len(rows) == 10
            if previous_last is not None:
                assert rows[0]["id"] != previous_last
            previous_last = rows[-1]["id"]
            assert rows[0]["id"] > rows[-1]["id"]
            seen.extend(row["id"] for row in rows)
            if len(rows) < 10:
                break
        everyone = client.get("/leads", params={"page_size": 100}, headers=headers(ACME))
        assert len(seen) == len(set(seen)) == len(everyone.json())
        assert set(seen) == {row["id"] for row in everyone.json()}


class TestClaim:
    def test_claim_sets_owner_and_moves_new_leads_to_contacted(self, client):
        lead = create_lead(client)
        response = client.post(f"/leads/{lead['id']}/claim", headers=headers(ACME, RAVI))
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["owner_id"] == RAVI
        assert body["owner_name"] == "Ravi (rep)"
        assert body["stage"] == "contacted"

    def test_same_rep_can_retry_a_claim(self, client):
        lead = create_lead(client)
        first = client.post(f"/leads/{lead['id']}/claim", headers=headers(ACME, RAVI))
        second = client.post(f"/leads/{lead['id']}/claim", headers=headers(ACME, RAVI))
        assert first.status_code == 200 and second.status_code == 200
        assert first.json()["id"] == second.json()["id"]
        assert second.json()["owner_id"] == RAVI

    def test_a_second_rep_cannot_take_an_owned_lead(self, client):
        lead = create_lead(client)
        client.post(f"/leads/{lead['id']}/claim", headers=headers(ACME, RAVI))
        response = client.post(f"/leads/{lead['id']}/claim", headers=headers(ACME, POOJA))
        assert response.status_code == 409
        assert response.json()["error"]["message"] == f"lead already owned by user {RAVI}"

    def test_claim_does_not_rewind_a_later_stage(self, client):
        lead = create_lead(client)
        with db_session() as db:
            row = db.get(Lead, lead["id"])
            row.stage = "won"
            db.commit()
        response = client.post(f"/leads/{lead['id']}/claim", headers=headers(ACME, RAVI))
        assert response.status_code == 200
        assert response.json()["stage"] == "won"

    def test_parallel_claims_leave_one_owner(self, client):
        lead = create_lead(client)
        barrier = threading.Barrier(2)
        results: list[tuple] = []
        lock = threading.Lock()

        def worker(user_id: int):
            db = app_module.SessionLocal()
            try:
                user = db.get(User, user_id)
                barrier.wait(timeout=5)
                try:
                    owned = app_module.claim_unowned_lead(db, lead["id"], ACME, user)
                    outcome = ("ok", owned.owner_id)
                except HTTPException as exc:
                    outcome = ("error", exc.status_code)
            finally:
                db.close()
            with lock:
                results.append(outcome)

        threads = [threading.Thread(target=worker, args=(user_id,)) for user_id in (RAVI, POOJA)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()

        assert len(results) == 2
        winners = [owner_id for status, owner_id in results if status == "ok"]
        conflicts = [code for status, code in results if status == "error"]
        assert len(winners) == 1
        assert conflicts == [409]
        with db_session() as db:
            stored = db.get(Lead, lead["id"])
            assert stored.owner_id == winners[0]
            assert stored.stage == "contacted"

    def test_claim_does_not_cross_tenants(self, client):
        lead = create_lead(client)
        missing = client.post(f"/leads/{lead['id']}/claim", headers=headers(ZENITH, KARAN))
        wrong_user = client.post(f"/leads/{lead['id']}/claim", headers=headers(ACME, KARAN))
        assert missing.status_code == 404
        assert wrong_user.status_code == 401


class TestMessages:
    def test_retry_with_the_same_key_does_not_send_twice(self, client):
        lead = create_lead(client)
        payload = {"lead_id": lead["id"], "body": "Your demo is at 9 AM", "channel": "whatsapp"}
        key = "wa-demo-9am"
        first = client.post("/messages", json=payload, headers=headers(ACME, ACME_AGENT, key))
        second = client.post("/messages", json=payload, headers=headers(ACME, ACME_AGENT, key))
        assert first.status_code == 200 and second.status_code == 200
        assert first.json() == second.json()
        listed = client.get("/messages", params={"lead_id": lead["id"]}, headers=headers(ACME))
        assert len(listed.json()) == 1

    def test_same_key_with_a_different_body_conflicts(self, client):
        lead = create_lead(client)
        key = "wa-once"
        first = client.post(
            "/messages",
            json={"lead_id": lead["id"], "body": "First text"},
            headers=headers(ACME, RAVI, key),
        )
        second = client.post(
            "/messages",
            json={"lead_id": lead["id"], "body": "Different text"},
            headers=headers(ACME, RAVI, key),
        )
        assert first.status_code == 200
        assert second.status_code == 409
        assert second.json()["error"]["code"] == "conflict"

    def test_requests_without_a_key_are_separate_sends(self, client):
        lead = create_lead(client)
        payload = {"lead_id": lead["id"], "body": "Hello again"}
        first = client.post("/messages", json=payload, headers=headers(ACME, RAVI))
        second = client.post("/messages", json=payload, headers=headers(ACME, RAVI, ""))
        assert first.status_code == 200 and second.status_code == 200
        assert first.json()["id"] != second.json()["id"]

    def test_the_same_key_is_allowed_in_another_tenant(self, client):
        acme = create_lead(client, tenant=ACME, user=RAVI)
        zenith = create_lead(client, name="Zenith Lead", tenant=ZENITH, user=KARAN)
        payload_for = lambda lead_id: {"lead_id": lead_id, "body": "Hello"}
        first = client.post("/messages", json=payload_for(acme["id"]), headers=headers(ACME, RAVI, "shared-key"))
        second = client.post("/messages", json=payload_for(zenith["id"]), headers=headers(ZENITH, KARAN, "shared-key"))
        assert first.status_code == 200 and second.status_code == 200
        assert first.json()["id"] != second.json()["id"]

    def test_parallel_retries_insert_one_row(self, client):
        lead = create_lead(client)
        barrier = threading.Barrier(2)
        ids: list[int] = []
        lock = threading.Lock()

        def worker():
            db = app_module.SessionLocal()
            try:
                barrier.wait(timeout=5)
                message = app_module.queue_message(
                    db,
                    tenant_id=ACME,
                    lead_id=lead["id"],
                    body="Same WhatsApp",
                    channel="whatsapp",
                    idempotency_key="parallel-key",
                )
                outcome = message.id
            finally:
                db.close()
            with lock:
                ids.append(outcome)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            assert not thread.is_alive()
        assert ids[0] == ids[1]
        with db_session() as db:
            stored = db.query(OutboundMessage).filter(OutboundMessage.idempotency_key == "parallel-key").all()
            assert len(stored) == 1

    def test_message_for_another_tenants_lead_is_not_found(self, client):
        lead = create_lead(client)
        response = client.post(
            "/messages",
            json={"lead_id": lead["id"], "body": "Hello"},
            headers=headers(ZENITH, KARAN),
        )
        assert response.status_code == 404

    def test_overlong_idempotency_key_is_rejected(self, client):
        lead = create_lead(client)
        response = client.post(
            "/messages",
            json={"lead_id": lead["id"], "body": "Hello"},
            headers=headers(ACME, RAVI, "k" * 256),
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "bad_request"


class TestTenantIsolation:
    def test_acme_cannot_read_zeniths_confidential_note(self, client):
        leaked = client.get("/leads/50/notes", headers=headers(ACME))
        assert leaked.status_code == 404
        assert "CONFIDENTIAL" not in leaked.text
        assert leaked.json()["error"]["code"] == "not_found"

        visible = client.get("/leads/50/notes", headers=headers(ZENITH))
        assert visible.status_code == 200
        assert any("CONFIDENTIAL" in note["body"] for note in visible.json())

    def test_acme_cannot_add_a_note_to_a_zenith_lead(self, client):
        response = client.post("/leads/50/notes", json={"body": "hello"}, headers=headers(ACME, RAVI))
        assert response.status_code == 404

    def test_get_lead_is_tenant_scoped(self, client):
        assert client.get("/leads/50", headers=headers(ACME)).status_code == 404
        assert client.get("/leads/50", headers=headers(ZENITH)).status_code == 200

    def test_unknown_tenant_is_a_not_found(self, client):
        response = client.get("/leads", headers=headers(99))
        assert response.status_code == 404
        assert response.json()["detail"] == "unknown tenant"
        assert response.json()["error"] == {"code": "not_found", "message": "unknown tenant"}

    def test_messages_are_not_listed_across_tenants(self, client):
        lead = create_lead(client)
        sent = client.post(
            "/messages",
            json={"lead_id": lead["id"], "body": "Private"},
            headers=headers(ACME, RAVI, "acme-only"),
        )
        assert sent.status_code == 200
        zenith = client.get("/messages", headers=headers(ZENITH))
        assert zenith.json() == []
        missing_lead = client.get("/messages", params={"lead_id": lead["id"]}, headers=headers(ZENITH))
        assert missing_lead.status_code == 404


class TestNoteRules:
    def test_any_rep_can_note_an_unowned_lead(self, client):
        lead = create_lead(client)
        response = client.post(
            f"/leads/{lead['id']}/notes",
            json={"body": "Left a voicemail"},
            headers=headers(ACME, POOJA),
        )
        assert response.status_code == 200, response.text
        assert response.json()["author"] == "Pooja (rep)"

    def test_only_the_owner_or_the_agent_can_note_an_owned_lead(self, client):
        lead = create_lead(client)
        client.post(f"/leads/{lead['id']}/claim", headers=headers(ACME, RAVI))
        rejected = client.post(
            f"/leads/{lead['id']}/notes",
            json={"body": "I will take this"},
            headers=headers(ACME, POOJA),
        )
        assert rejected.status_code == 403
        assert rejected.json()["error"]["message"] == "only the lead owner can add notes"

        owner = client.post(
            f"/leads/{lead['id']}/notes",
            json={"body": "Called the buyer"},
            headers=headers(ACME, RAVI),
        )
        agent = client.post(
            f"/leads/{lead['id']}/notes",
            json={"body": "Agent logged the call"},
            headers=headers(ACME, ACME_AGENT),
        )
        assert owner.status_code == 200
        assert agent.status_code == 200
        listed = client.get(f"/leads/{lead['id']}/notes", headers=headers(ACME))
        assert {note["body"] for note in listed.json()} >= {"Called the buyer", "Agent logged the call"}


class TestErrors:
    def test_missing_tenant_header_is_a_validation_error(self, client):
        response = client.get("/leads")
        assert response.status_code == 422
        body = response.json()
        assert body["error"]["code"] == "validation_error"
        assert body["detail"]

    def test_unknown_user_is_unauthorized(self, client):
        response = client.post("/leads", json={"name": "Nope"}, headers=headers(ACME, 99))
        assert response.status_code == 401
        assert response.json()["detail"] == "unknown user for tenant"
        assert response.json()["error"]["code"] == "unauthorized"

    def test_writes_require_a_user(self, client):
        assert client.post("/leads", json={"name": "No user"}, headers=headers(ACME)).status_code == 422
        lead = create_lead(client)
        message = client.post("/messages", json={"lead_id": lead["id"], "body": "Hi"}, headers=headers(ACME))
        assert message.status_code == 422
        assert message.json()["error"]["code"] == "validation_error"

    def test_blank_name_and_blank_note_are_rejected(self, client):
        blank_lead = client.post("/leads", json={"name": "   "}, headers=headers(ACME, RAVI))
        assert blank_lead.status_code == 422
        lead = create_lead(client)
        blank_note = client.post(f"/leads/{lead['id']}/notes", json={"body": " "}, headers=headers(ACME, RAVI))
        assert blank_note.status_code == 422
        assert blank_note.json()["error"]["code"] == "validation_error"

    def test_missing_lead_is_not_found(self, client):
        response = client.get("/leads/9999", headers=headers(ACME))
        assert response.status_code == 404
        assert response.json()["error"]["message"] == "lead not found"

    def test_bad_path_parameter_is_a_validation_error(self, client):
        response = client.get("/leads/not-a-number", headers=headers(ACME))
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_error"

    def test_within_minutes_is_bounded(self, client):
        assert client.get("/followups/due", params={"within_minutes": -1}, headers=headers(ACME)).status_code == 422
        assert client.get("/followups/due", params={"within_minutes": 10081}, headers=headers(ACME)).status_code == 422

    def test_database_failures_do_not_leak_the_driver_message(self, client):
        def broken():
            raise SQLAlchemyError("disk exploded at /secret/crm.db")

        app_module.app.dependency_overrides[app_module.get_db] = broken
        try:
            with TestClient(app_module.app, raise_server_exceptions=False) as raw:
                response = raw.get("/leads", headers=headers(ACME))
        finally:
            app_module.app.dependency_overrides.clear()
        assert response.status_code == 500
        assert "disk exploded" not in response.text
        assert response.json()["error"]["code"] == "internal_error"
        assert response.json()["detail"] == "Internal server error"

    def test_unexpected_errors_are_generic(self, client):
        def boom():
            raise RuntimeError("secret traceback detail")

        app_module.app.dependency_overrides[app_module.get_db] = boom
        try:
            with TestClient(app_module.app, raise_server_exceptions=False) as raw:
                response = raw.get("/leads", headers=headers(ACME))
        finally:
            app_module.app.dependency_overrides.clear()
        assert response.status_code == 500
        assert "secret traceback detail" not in response.text
        assert response.json()["error"]["message"] == "Internal server error"

    def test_docs_still_load(self, client):
        assert client.get("/docs").status_code == 200
        assert client.get("/openapi.json").status_code == 200


class TestTimeHelpers:
    def test_naive_kolkata_wall_time_converts_to_utc(self):
        converted = app_module.local_to_utc_naive(datetime(2026, 12, 15, 9, 0), "Asia/Kolkata")
        assert converted == datetime(2026, 12, 15, 3, 30)

    def test_aware_utc_instant_is_not_shifted_again(self):
        aware = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
        assert app_module.local_to_utc_naive(aware, "Asia/Kolkata") == datetime(2026, 12, 15, 9, 0)

    def test_unknown_timezone_is_a_client_error(self):
        with pytest.raises(HTTPException) as caught:
            app_module.local_to_utc_naive(datetime(2026, 12, 15, 9, 0), "Mars/Olympus")
        assert caught.value.status_code == 400

    def test_like_pattern_escapes_wildcards_and_apostrophes(self):
        assert app_module.like_contains("O'Brien") == "%O'Brien%"
        assert app_module.like_contains("100%") == "%100\\%%"
        assert app_module.like_contains("a_b") == "%a\\_b%"
