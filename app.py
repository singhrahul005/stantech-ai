"""
Stantech - Agent Tools API (CRM)

A small multi-tenant service that our AI sales agent and our human sales reps
both call. Tenants are separate customer companies sharing one database; every
request carries X-Tenant-Id (and X-User-Id for the acting rep or agent).

Run:  python app.py      (reseeds crm.db every time)
Docs: http://localhost:8000/docs
Tests: pytest
"""
from __future__ import annotations

import logging
import os
import random
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Integer, String,
                        Text, UniqueConstraint, create_engine, text, update)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, declarative_base, relationship, sessionmaker
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("stantech")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crm.db")
engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False, "timeout": 30},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()

ERROR_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    422: "validation_error",
}


# --------------------------------------------------------------------------- models
class Tenant(Base):
    __tablename__ = "tenants"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    timezone = Column(String, nullable=False, default="Asia/Kolkata")


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False)
    name = Column(String, nullable=False)
    is_agent = Column(Boolean, default=False)   # True for the AI agent's service user


class Lead(Base):
    __tablename__ = "leads"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    company = Column(String)
    phone = Column(String)
    stage = Column(String, default="new")       # new / contacted / qualified / won / lost
    owner_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    owner = relationship("User")
    notes = relationship("Note", back_populates="lead")


class Note(Base):
    __tablename__ = "notes"
    id = Column(Integer, primary_key=True)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False, index=True)
    author_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    lead = relationship("Lead", back_populates="notes")
    author = relationship("User")


class FollowUp(Base):
    __tablename__ = "followups"
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    due_at_utc = Column(DateTime, nullable=False)   # always stored in UTC
    note = Column(String)
    done = Column(Boolean, nullable=False, default=False)


class OutboundMessage(Base):
    __tablename__ = "outbound_messages"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_outbound_tenant_idempotency"),
    )
    id = Column(Integer, primary_key=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=False)
    channel = Column(String, default="whatsapp")
    body = Column(Text, nullable=False)
    idempotency_key = Column(String(255), nullable=True)
    status = Column(String, default="queued")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# --------------------------------------------------------------------------- app
app = FastAPI(title="Stantech Agent Tools API", version="0.4.1")


def get_db():
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def get_tenant(x_tenant_id: int = Header(...), db: Session = Depends(get_db)) -> Tenant:
    tenant = db.get(Tenant, x_tenant_id)
    if tenant is None:
        raise HTTPException(404, "unknown tenant")
    return tenant


def current_user(x_user_id: int = Header(...), tenant: Tenant = Depends(get_tenant),
                 db: Session = Depends(get_db)) -> User:
    user = db.query(User).filter(User.id == x_user_id, User.tenant_id == tenant.id).first()
    if not user:
        raise HTTPException(401, "unknown user for tenant")
    return user


def error_body(code: str, message: str, details: Optional[list] = None) -> dict:
    error = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return error


@app.exception_handler(HTTPException)
def http_exception_handler(request: Request, exc: HTTPException):
    message = exc.detail if isinstance(exc.detail, str) else "Request failed"
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "error": error_body(ERROR_CODES.get(exc.status_code, "error"), message),
        },
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
def validation_exception_handler(request: Request, exc: RequestValidationError):
    details = [
        {
            "loc": [str(part) for part in err.get("loc", [])],
            "message": err.get("msg", "invalid"),
            "type": err.get("type", "value_error"),
        }
        for err in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content={
            "detail": jsonable_encoder(exc.errors()),
            "error": error_body("validation_error", "Request validation failed", details),
        },
    )


@app.exception_handler(SQLAlchemyError)
def database_exception_handler(request: Request, exc: SQLAlchemyError):
    logger.exception("database error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "error": error_body("internal_error", "Internal server error")},
    )


@app.exception_handler(Exception)
def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "error": error_body("internal_error", "Internal server error")},
    )


# --------------------------------------------------------------------------- schemas
class LeadIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    company: Optional[str] = Field(None, max_length=200)
    phone: Optional[str] = Field(None, max_length=40)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("company", "phone")
    @classmethod
    def blank_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None


class LeadOut(BaseModel):
    id: int
    name: str
    company: Optional[str]
    phone: Optional[str]
    stage: str
    owner_id: Optional[int]
    owner_name: Optional[str]


class NoteIn(BaseModel):
    body: str = Field(..., min_length=1, max_length=5000)

    @field_validator("body")
    @classmethod
    def body_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class NoteOut(BaseModel):
    id: int
    lead_id: int
    author: str
    body: str
    created_at: datetime


class FollowUpIn(BaseModel):
    due_local: datetime = Field(..., description="Local wall-clock time, e.g. 2026-12-15T09:00:00")
    note: Optional[str] = Field(None, max_length=500)

    @field_validator("note")
    @classmethod
    def blank_note_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = value.strip()
        return value or None


class FollowUpOut(BaseModel):
    id: int
    lead_id: int
    due_at_utc: datetime
    due_local: str
    note: Optional[str]
    done: bool


class MessageIn(BaseModel):
    lead_id: int
    body: str = Field(..., min_length=1, max_length=4000)
    channel: str = Field(default="whatsapp", min_length=1, max_length=32)

    @field_validator("body", "channel")
    @classmethod
    def strip_required(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class MessageOut(BaseModel):
    id: int
    lead_id: int
    channel: str
    status: str


# --------------------------------------------------------------------------- helpers
def utc_now() -> datetime:
    """Naive UTC, matching the datetimes stored in SQLite."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def lead_out(lead: Lead) -> LeadOut:
    return LeadOut(id=lead.id, name=lead.name, company=lead.company, phone=lead.phone, stage=lead.stage,
                   owner_id=lead.owner_id, owner_name=lead.owner.name if lead.owner else None)


def to_local(dt_utc: datetime, tz: str) -> str:
    if dt_utc.tzinfo is None:
        aware = dt_utc.replace(tzinfo=timezone.utc)
    else:
        aware = dt_utc.astimezone(timezone.utc)
    return aware.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M %Z")


def local_to_utc_naive(local_dt: datetime, tz_name: str) -> datetime:
    """Convert a tenant wall-clock time to the naive UTC we store.

    A naive value is read in the tenant timezone. A value that already carries
    an offset keeps that instant and is only converted to UTC.
    """
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        raise HTTPException(400, f"unknown tenant timezone: {tz_name}")
    if local_dt.tzinfo is None:
        aware = local_dt.replace(tzinfo=tz)
    else:
        aware = local_dt.astimezone(timezone.utc)
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


def like_contains(term: str) -> str:
    """A LIKE pattern that matches the term literally, including % and _."""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def require_lead(db: Session, lead_id: int, tenant_id: int) -> Lead:
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant_id).first()
    if lead is None:
        raise HTTPException(404, "lead not found")
    return lead


def followup_out(followup: FollowUp, tz: str) -> FollowUpOut:
    return FollowUpOut(id=followup.id, lead_id=followup.lead_id, due_at_utc=followup.due_at_utc,
                       due_local=to_local(followup.due_at_utc, tz), note=followup.note, done=followup.done)


def message_out(message: OutboundMessage) -> MessageOut:
    return MessageOut(id=message.id, lead_id=message.lead_id, channel=message.channel, status=message.status)


def clean_idempotency_key(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    key = value.strip()
    if not key:
        return None
    if len(key) > 255:
        raise HTTPException(400, "Idempotency-Key must be 255 characters or fewer")
    return key


def claim_unowned_lead(db: Session, lead_id: int, tenant_id: int, user: User) -> Lead:
    """Assign an unowned lead with one conditional UPDATE.

    Two workers can request the same lead together. The UPDATE only matches a
    row that is still unowned, so exactly one of them wins. A retry by the
    winner returns the lead again instead of a conflict.
    """
    if user.tenant_id != tenant_id:
        raise HTTPException(403, "user does not belong to tenant")
    user_id = user.id
    stmt = (
        update(Lead)
        .where(Lead.id == lead_id, Lead.tenant_id == tenant_id, Lead.owner_id.is_(None))
        .values(owner_id=user_id)
        .returning(Lead.id)
        .execution_options(synchronize_session=False)
    )
    won = db.execute(stmt).first() is not None
    if won:
        lead = db.get(Lead, lead_id)
        if lead is None:
            db.rollback()
            raise HTTPException(404, "lead not found")
        if lead.stage == "new":
            lead.stage = "contacted"
        db.commit()
        db.refresh(lead)
        return lead
    db.rollback()
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.tenant_id == tenant_id).first()
    if lead is None:
        raise HTTPException(404, "lead not found")
    if lead.owner_id == user_id:
        return lead
    raise HTTPException(409, f"lead already owned by user {lead.owner_id}")


def queue_message(db: Session, *, tenant_id: int, lead_id: int, body: str, channel: str,
                  idempotency_key: Optional[str]) -> OutboundMessage:
    """Queue a message. The same Idempotency-Key for a tenant returns the original row."""
    lead = require_lead(db, lead_id, tenant_id)
    if idempotency_key:
        existing = _message_for_key(db, tenant_id, idempotency_key)
        if existing is not None:
            _require_same_message(existing, lead.id, body, channel)
            return existing
    message = OutboundMessage(tenant_id=tenant_id, lead_id=lead.id, channel=channel,
                              body=body, idempotency_key=idempotency_key)
    db.add(message)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if not idempotency_key:
            raise
        existing = _message_for_key(db, tenant_id, idempotency_key)
        if existing is None:
            raise
        _require_same_message(existing, lead.id, body, channel)
        return existing
    db.refresh(message)
    return message


def _message_for_key(db: Session, tenant_id: int, key: str) -> Optional[OutboundMessage]:
    return (db.query(OutboundMessage)
            .filter(OutboundMessage.tenant_id == tenant_id, OutboundMessage.idempotency_key == key)
            .first())


def _require_same_message(existing: OutboundMessage, lead_id: int, body: str, channel: str) -> None:
    if existing.lead_id != lead_id or existing.body != body or existing.channel != channel:
        raise HTTPException(409, "idempotency key reused with a different payload")


# --------------------------------------------------------------------------- leads
@app.post("/leads", response_model=LeadOut)
def create_lead(payload: LeadIn, user: User = Depends(current_user), tenant: Tenant = Depends(get_tenant),
                db: Session = Depends(get_db)):
    lead = Lead(tenant_id=tenant.id, name=payload.name, company=payload.company, phone=payload.phone)
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead_out(lead)


@app.get("/leads", response_model=list[LeadOut])
def list_leads(q: Optional[str] = Query(None, max_length=200), page: int = Query(1, ge=1, le=100_000),
               page_size: int = Query(20, ge=1, le=100), tenant: Tenant = Depends(get_tenant),
               db: Session = Depends(get_db)):
    """List leads for the tenant, newest first. `q` does a case-insensitive match on name or company."""
    offset = (page - 1) * page_size
    term = q.strip() if q else ""
    if term:
        # Bound parameters: the term is data, so an apostrophe cannot break the SQL.
        sql = text(
            "SELECT id FROM leads WHERE tenant_id = :tenant_id AND "
            "(lower(name) LIKE lower(:pattern) ESCAPE '\\' OR lower(company) LIKE lower(:pattern) ESCAPE '\\') "
            "ORDER BY id DESC LIMIT :limit OFFSET :offset"
        )
        ids = [row[0] for row in db.execute(sql, {
            "tenant_id": tenant.id,
            "pattern": like_contains(term),
            "limit": page_size,
            "offset": offset,
        })]
        rows = db.query(Lead).filter(Lead.id.in_(ids)).order_by(Lead.id.desc()).all() if ids else []
    else:
        rows = (db.query(Lead).filter(Lead.tenant_id == tenant.id)
                .order_by(Lead.id.desc()).offset(offset).limit(page_size).all())
    return [lead_out(lead) for lead in rows]


@app.get("/leads/{lead_id}", response_model=LeadOut)
def get_lead(lead_id: int, tenant: Tenant = Depends(get_tenant), db: Session = Depends(get_db)):
    return lead_out(require_lead(db, lead_id, tenant.id))


@app.post("/leads/{lead_id}/claim", response_model=LeadOut)
def claim_lead(lead_id: int, user: User = Depends(current_user), tenant: Tenant = Depends(get_tenant),
               db: Session = Depends(get_db)):
    """A rep (or the agent on a rep's behalf) takes ownership of an unowned lead."""
    return lead_out(claim_unowned_lead(db, lead_id, tenant.id, user))


# --------------------------------------------------------------------------- notes
@app.get("/leads/{lead_id}/notes", response_model=list[NoteOut])
def list_notes(lead_id: int, tenant: Tenant = Depends(get_tenant), db: Session = Depends(get_db)):
    lead = require_lead(db, lead_id, tenant.id)
    notes = db.query(Note).filter(Note.lead_id == lead.id).order_by(Note.created_at.desc()).all()
    return [NoteOut(id=note.id, lead_id=note.lead_id, author=note.author.name, body=note.body,
                    created_at=note.created_at) for note in notes]


@app.post("/leads/{lead_id}/notes", response_model=NoteOut)
def add_note(lead_id: int, payload: NoteIn, user: User = Depends(current_user),
             tenant: Tenant = Depends(get_tenant), db: Session = Depends(get_db)):
    lead = require_lead(db, lead_id, tenant.id)
    # Product rule: only the lead's owner (or the agent) may write notes on an owned lead.
    if lead.owner_id is not None and lead.owner_id != user.id and not user.is_agent:
        raise HTTPException(403, "only the lead owner can add notes")
    note = Note(lead_id=lead.id, author_id=user.id, body=payload.body)
    db.add(note)
    db.commit()
    db.refresh(note)
    return NoteOut(id=note.id, lead_id=note.lead_id, author=user.name, body=note.body, created_at=note.created_at)


# --------------------------------------------------------------------------- follow-ups
@app.post("/leads/{lead_id}/followups", response_model=FollowUpOut)
def schedule_followup(lead_id: int, payload: FollowUpIn, user: User = Depends(current_user),
                      tenant: Tenant = Depends(get_tenant), db: Session = Depends(get_db)):
    """Schedule a follow-up at a local wall-clock time in the tenant's timezone."""
    lead = require_lead(db, lead_id, tenant.id)
    due_utc = local_to_utc_naive(payload.due_local, tenant.timezone)
    followup = FollowUp(tenant_id=tenant.id, lead_id=lead.id, due_at_utc=due_utc, note=payload.note)
    db.add(followup)
    db.commit()
    db.refresh(followup)
    return followup_out(followup, tenant.timezone)


@app.get("/followups/due", response_model=list[FollowUpOut])
def due_followups(within_minutes: int = Query(60, ge=0, le=10_080), tenant: Tenant = Depends(get_tenant),
                  db: Session = Depends(get_db)):
    """Follow-ups the agent should act on.

    Unfinished follow-ups that are already due stay in the list, and ones due
    within `within_minutes` are included too. They remain until marked done, so
    a missed poll is not dropped. The agent polls this about once a minute.
    """
    now = utc_now()
    horizon = now + timedelta(minutes=within_minutes)
    rows = (db.query(FollowUp)
            .filter(FollowUp.tenant_id == tenant.id, FollowUp.done.is_(False), FollowUp.due_at_utc <= horizon)
            .order_by(FollowUp.due_at_utc, FollowUp.id)
            .all())
    return [followup_out(followup, tenant.timezone) for followup in rows]


@app.post("/followups/{followup_id}/done", response_model=FollowUpOut)
def complete_followup(followup_id: int, user: User = Depends(current_user), tenant: Tenant = Depends(get_tenant),
                      db: Session = Depends(get_db)):
    """Mark a follow-up done. Repeating the call returns the same follow-up."""
    followup = db.query(FollowUp).filter(FollowUp.id == followup_id, FollowUp.tenant_id == tenant.id).first()
    if followup is None:
        raise HTTPException(404, "follow-up not found")
    if not followup.done:
        followup.done = True
        db.commit()
        db.refresh(followup)
    return followup_out(followup, tenant.timezone)


# --------------------------------------------------------------------------- messages
@app.post("/messages", response_model=MessageOut)
def send_message(payload: MessageIn, idempotency_key: Optional[str] = Header(None),
                 user: User = Depends(current_user), tenant: Tenant = Depends(get_tenant),
                 db: Session = Depends(get_db)):
    """Queue an outbound message. A repeated Idempotency-Key returns the original message."""
    message = queue_message(
        db,
        tenant_id=tenant.id,
        lead_id=payload.lead_id,
        body=payload.body,
        channel=payload.channel,
        idempotency_key=clean_idempotency_key(idempotency_key),
    )
    return message_out(message)


@app.get("/messages", response_model=list[MessageOut])
def list_messages(lead_id: Optional[int] = None, tenant: Tenant = Depends(get_tenant),
                  db: Session = Depends(get_db)):
    if lead_id is not None:
        require_lead(db, lead_id, tenant.id)
    query = db.query(OutboundMessage).filter(OutboundMessage.tenant_id == tenant.id)
    if lead_id is not None:
        query = query.filter(OutboundMessage.lead_id == lead_id)
    return [message_out(message) for message in query.order_by(OutboundMessage.id).all()]


# --------------------------------------------------------------------------- seed
FIRST = ["Aarav", "Diya", "Kabir", "Meera", "Rohan", "Sana", "Vihaan", "Zara", "Ishaan", "Nisha",
         "Arjun", "Priya", "Dev", "Anaya", "Kian", "Riya", "Neil", "Tara", "Yash", "Mira"]
LAST = ["Sharma", "Mehta", "O'Brien", "Kapoor", "Iyer", "D'Souza", "Bose", "Nair", "Gill", "Rao",
        "Khan", "Malhotra", "Reddy", "Joshi", "Sethi", "Pillai", "Chawla", "Dutta", "Verma", "Bhatia"]
COMPANIES = ["Northwind Traders", "Ridgeline Logistics", "Bluegrass Foods", "Harbor Textiles", "Pinecrest Pharma",
             "Summit Realty", "Oakwood Motors", "Lumen Energy", "Copperline Metals", "Vantage Retail"]


def seed():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    rnd = random.Random(42)
    db = SessionLocal()
    acme = Tenant(id=1, name="Acme Motors", timezone="Asia/Kolkata")
    zen = Tenant(id=2, name="Zenith Pharma", timezone="Asia/Kolkata")
    db.add_all([acme, zen])
    users = [User(id=1, tenant_id=1, name="Ravi (rep)"), User(id=2, tenant_id=1, name="Pooja (rep)"),
             User(id=3, tenant_id=1, name="acme-agent", is_agent=True),
             User(id=4, tenant_id=2, name="Karan (rep)"), User(id=5, tenant_id=2, name="Sneha (rep)"),
             User(id=6, tenant_id=2, name="zenith-agent", is_agent=True)]
    db.add_all(users)
    db.flush()
    leads = []
    for i in range(1, 61):
        t = 1 if i <= 42 else 2
        owner = None
        if rnd.random() < 0.5:
            owner = rnd.choice([1, 2] if t == 1 else [4, 5])
        leads.append(Lead(id=i, tenant_id=t, name=f"{rnd.choice(FIRST)} {rnd.choice(LAST)}",
                          company=rnd.choice(COMPANIES), phone=f"9{rnd.randint(100000000, 999999999)}",
                          stage=rnd.choice(["new", "new", "contacted", "qualified", "won", "lost"]) if owner else "new",
                          owner_id=owner, created_at=datetime(2026, 11, 1) + timedelta(hours=i * 7)))
    # a few guaranteed search targets
    leads[4].name = "Siobhan O'Brien"; leads[4].company = "Harbor Textiles"
    leads[9].name = "Marcus D'Souza"; leads[9].company = "Ridgeline Logistics"
    db.add_all(leads)
    db.flush()
    notes = []
    for i in range(1, 61):
        t = 1 if i <= 42 else 2
        for _ in range(rnd.randint(0, 2)):
            notes.append(Note(lead_id=i, author_id=rnd.choice([1, 2] if t == 1 else [4, 5]),
                              body=rnd.choice(["Called, no answer.", "Interested, wants a demo next week.",
                                               "Asked for pricing sheet.", "Decision maker is the CFO.",
                                               "Follow up after their board meeting."]),
                              created_at=datetime(2026, 11, 20) + timedelta(hours=rnd.randint(1, 300))))
    # Zenith Pharma's lead 50 carries a sensitive note
    notes.append(Note(lead_id=50, author_id=4, created_at=datetime(2026, 12, 1, 10, 0),
                      body="CONFIDENTIAL - Zenith internal: offered 38% off list to win against Acme Motors. Do not share."))
    db.add_all(notes)
    db.add_all([FollowUp(tenant_id=1, lead_id=3, due_at_utc=datetime(2026, 12, 15, 3, 30), note="Demo call"),
                FollowUp(tenant_id=1, lead_id=7, due_at_utc=datetime(2026, 12, 16, 5, 0), note="Send proposal"),
                FollowUp(tenant_id=2, lead_id=47, due_at_utc=datetime(2026, 12, 15, 4, 0), note="Pricing discussion")])
    db.commit()
    db.close()


if __name__ == "__main__":
    import uvicorn
    seed()
    print(f"seeded {DB_PATH}")
    uvicorn.run(app, host="0.0.0.0", port=8000)
