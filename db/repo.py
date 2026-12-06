from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from db.engine import async_session
from db.models import (
    AccessAction,
    AccessOperationModel,
    AuditEntryModel,
    PendingModel,
    RequestModel,
    System,
)


# REQUEST ############################
async def create_request(model: RequestModel) -> RequestModel:
    async with async_session.begin() as session:
        session.add(model)
        await session.flush()
        return model


async def update_request(model: RequestModel) -> RequestModel:
    async with async_session.begin() as session:
        await session.merge(model)
        await session.flush()
        return model


async def get_request(request_id: str) -> RequestModel | None:
    async with async_session.begin() as session:
        return await session.get(RequestModel, request_id)


# PENDING ############################
async def create_pending(model: PendingModel) -> PendingModel:
    async with async_session.begin() as session:
        session.add(model)
        await session.flush()
        return model


async def update_pending(model: PendingModel) -> PendingModel:
    async with async_session.begin() as session:
        await session.merge(model)
        await session.flush()
        return model


async def get_pending(pending_id: str) -> PendingModel | None:
    async with async_session.begin() as session:
        return await session.get(PendingModel, pending_id)


async def list_pendings(request_id: str) -> list[PendingModel]:
    async with async_session.begin() as session:
        result = await session.execute(
            select(PendingModel).where(PendingModel.request_id == request_id).order_by(PendingModel.created_at)
        )
        return list(result.scalars().all())


# ACCESS OPERATION ############################
async def get_or_create_access_operation(
    request_id: str,
    system: System,
    resource: str,
    action: AccessAction,
    sensitive: bool = False,
) -> AccessOperationModel:
    """Ledger row for this operation; created PENDING on first sight (unique key)."""
    filters = (
        AccessOperationModel.request_id == request_id,
        AccessOperationModel.system == system,
        AccessOperationModel.resource == resource,
        AccessOperationModel.action == action,
    )
    async with async_session.begin() as session:
        existing = (await session.execute(select(AccessOperationModel).where(*filters))).scalars().first()
        if existing is not None:
            return existing
    try:
        async with async_session.begin() as session:
            model = AccessOperationModel(
                request_id=request_id, system=system, resource=resource, action=action, sensitive=sensitive
            )
            session.add(model)
            await session.flush()
            return model
    except IntegrityError:
        async with async_session.begin() as session:
            return (await session.execute(select(AccessOperationModel).where(*filters))).scalars().one()


async def update_access_operation(model: AccessOperationModel) -> AccessOperationModel:
    async with async_session.begin() as session:
        await session.merge(model)
        await session.flush()
        return model


async def list_access_operations(request_id: str) -> list[AccessOperationModel]:
    async with async_session.begin() as session:
        result = await session.execute(
            select(AccessOperationModel)
            .where(AccessOperationModel.request_id == request_id)
            .order_by(AccessOperationModel.id)
        )
        return list(result.scalars().all())


# AUDIT ENTRY ############################
async def add_audit_entry(request_id: str, step: str, detail: dict[str, Any] | None = None) -> AuditEntryModel:
    async with async_session.begin() as session:
        model = AuditEntryModel(request_id=request_id, step=step, detail=detail or {})
        session.add(model)
        await session.flush()
        return model


async def list_audit_entries(request_id: str) -> list[AuditEntryModel]:
    async with async_session.begin() as session:
        result = await session.execute(
            select(AuditEntryModel)
            .where(AuditEntryModel.request_id == request_id)
            # By time: parallel branches stamp `at` before writing, and the database may
            # commit their rows (and assign ids) in a slightly different order.
            .order_by(AuditEntryModel.at, AuditEntryModel.id)
        )
        return list(result.scalars().all())
