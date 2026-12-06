from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from sqlalchemy import JSON, Boolean, DateTime, Enum as SqlEnum, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, composite, mapped_column


class Base(DeclarativeBase):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_request_id() -> str:
    return f"PED-{uuid4().hex[:8].upper()}"


def _new_pending_id() -> str:
    return f"PEN-{uuid4().hex[:8].upper()}"


def _enum(enum_cls: type[Enum]) -> SqlEnum:
    """Store the enum VALUE (the contract vocabulary), not the member name."""
    return SqlEnum(enum_cls, values_callable=lambda members: [m.value for m in members], native_enum=False)


# Values follow the API contract vocabulary (PT-BR), names are English.
class RequestKind(str, Enum):
    ADMISSION = "admissao"
    TERMINATION = "desligamento"


class RequestStatus(str, Enum):
    PROCESSING = "processando"  # internal: the workflow is running
    AWAITING_RESPONSE = "aguardando_resposta"
    COMPLETED = "concluido"
    FAILED = "falhou"


class PendingKind(str, Enum):
    MISSING_DATA = "dado_faltante"
    APPROVAL = "aprovacao"


class System(str, Enum):
    EMAIL = "email"
    GITHUB = "github"
    CHAT = "chat"
    CLOUD = "nuvem"


class AccessAction(str, Enum):
    GRANT = "criar"
    REVOKE = "revogar"


class OperationStatus(str, Enum):
    PENDING = "pendente"
    DONE = "concluida"
    FAILED = "falhou"


@dataclass
class StructuredRequest:
    """Embedded value object (composite) — mirrors the extractor agent output.

    NOT a table: these fields become `req_*` columns on the `requests` row.
    """

    kind: RequestKind | None
    person: str | None
    team: str | None
    role: str | None
    level: str | None


class RequestModel(Base):
    """One HR request (admission or termination) and its current state."""

    __tablename__ = "requests"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_new_request_id)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[RequestStatus] = mapped_column(_enum(RequestStatus), default=RequestStatus.PROCESSING)
    structured: Mapped[StructuredRequest] = composite(
        mapped_column("req_kind", _enum(RequestKind), nullable=True),
        mapped_column("req_person", String(200), nullable=True),
        mapped_column("req_team", String(64), nullable=True),
        mapped_column("req_role", String(64), nullable=True),
        mapped_column("req_level", String(32), nullable=True),
    )
    person_email: Mapped[str | None] = mapped_column(String(200), nullable=True)
    current_pending_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class PendingModel(Base):
    """A question to HR or an approval request to the team manager.

    Its id is also the `interrupt_id` of the workflow pause (RequestInput).
    """

    __tablename__ = "pending_items"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_new_pending_id)
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[PendingKind] = mapped_column(_enum(PendingKind))
    message: Mapped[str] = mapped_column(Text)
    manager_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    manager_email: Mapped[str | None] = mapped_column(String(200), nullable=True)
    sensitive_accesses: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)
    answer: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class AccessOperationModel(Base):
    """Idempotency ledger: one row per (request, system, resource, action).

    A node that runs again skips every operation already DONE.
    """

    __tablename__ = "access_operations"
    __table_args__ = (UniqueConstraint("request_id", "system", "resource", "action", name="uq_access_operation"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    system: Mapped[System] = mapped_column(_enum(System))
    resource: Mapped[str] = mapped_column(String(200))
    action: Mapped[AccessAction] = mapped_column(_enum(AccessAction))
    sensitive: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[OperationStatus] = mapped_column(_enum(OperationStatus), default=OperationStatus.PENDING)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class AuditEntryModel(Base):
    """Audit trail of a request — insert only."""

    __tablename__ = "audit_entries"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    step: Mapped[str] = mapped_column(String(64))
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
