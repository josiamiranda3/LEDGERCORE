"""Ledger endpoints: chart of accounts, journals and entries."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from ledgercore.api.dependencies import DbSession, OrganizationId, SettingsDep, require
from ledgercore.api.schemas import (
    JournalDetailResponse,
    JournalEntryResponse,
    JournalResponse,
    LedgerAccountResponse,
    PaginationParams,
)
from ledgercore.modules.ledger.models import Journal, JournalEntry, LedgerAccount
from ledgercore.shared.schemas import PageResponse, page_meta

router = APIRouter(prefix="/ledger", tags=["Ledger"])


@router.get(
    "/accounts",
    response_model=PageResponse[LedgerAccountResponse],
    summary="List ledger accounts (chart of accounts)",
    description=(
        "Returns the chart of accounts for the organization. Parent accounts are "
        "non-postable roll-ups; leaf accounts receive journal entries."
    ),
)
def list_ledger_accounts(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("ledger:read")],
    pagination: Annotated[PaginationParams, Depends()],
    account_class: Annotated[str | None, Query()] = None,
    currency: Annotated[str | None, Query(min_length=3, max_length=3)] = None,
    postable_only: Annotated[bool, Query()] = False,
) -> PageResponse[LedgerAccountResponse]:
    from sqlalchemy import func, select

    conditions = [LedgerAccount.organization_id == organization_id]
    if account_class:
        conditions.append(LedgerAccount.account_class == account_class.upper())
    if currency:
        conditions.append(LedgerAccount.currency == currency.upper())
    if postable_only:
        conditions.append(LedgerAccount.is_postable.is_(True))
    total = session.execute(select(func.count(LedgerAccount.id)).where(*conditions)).scalar_one()
    rows = list(
        session.execute(
            select(LedgerAccount)
            .where(*conditions)
            .order_by(LedgerAccount.code)
            .limit(pagination.limit)
            .offset(pagination.offset)
        ).scalars()
    )
    return PageResponse[LedgerAccountResponse](
        items=[LedgerAccountResponse.model_validate(r) for r in rows],
        meta=page_meta(int(total), pagination.page, pagination.page_size),
    )


@router.get(
    "/journals",
    response_model=PageResponse[JournalResponse],
    summary="List journals",
    description="Posted journals are immutable; corrections appear as REVERSAL journals.",
)
def list_journals(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("ledger:read")],
    pagination: Annotated[PaginationParams, Depends()],
    journal_type: Annotated[str | None, Query()] = None,
    journal_status: Annotated[str | None, Query(alias="status")] = None,
    currency: Annotated[str | None, Query(min_length=3, max_length=3)] = None,
) -> PageResponse[JournalResponse]:
    from sqlalchemy import func, select

    conditions = [Journal.organization_id == organization_id]
    if journal_type:
        conditions.append(Journal.journal_type == journal_type.upper())
    if journal_status:
        conditions.append(Journal.status == journal_status.upper())
    if currency:
        conditions.append(Journal.currency == currency.upper())
    total = session.execute(select(func.count(Journal.id)).where(*conditions)).scalar_one()
    rows = list(
        session.execute(
            select(Journal)
            .where(*conditions)
            .order_by(Journal.journal_number.desc())
            .limit(pagination.limit)
            .offset(pagination.offset)
        ).scalars()
    )
    return PageResponse[JournalResponse](
        items=[JournalResponse.model_validate(r) for r in rows],
        meta=page_meta(int(total), pagination.page, pagination.page_size),
    )


@router.get(
    "/journals/{journal_id}",
    response_model=JournalDetailResponse,
    summary="Get a journal with all of its entries",
    description="A posted journal always satisfies sum(debits) == sum(credits).",
)
def get_journal(
    journal_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("ledger:read")],
) -> JournalDetailResponse:
    from ledgercore.shared.exceptions import NotFoundError

    journal = session.get(Journal, journal_id)
    if journal is None or journal.organization_id != organization_id:
        raise NotFoundError(f"journal {journal_id} not found")
    return JournalDetailResponse(
        **JournalResponse.model_validate(journal).model_dump(),
        entries=[JournalEntryResponse.model_validate(e) for e in journal.entries],
    )


@router.get(
    "/entries",
    response_model=PageResponse[JournalEntryResponse],
    summary="List journal entries",
    description="Append-only entry ledger, filterable by account and journal.",
)
def list_entries(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("ledger:read")],
    pagination: Annotated[PaginationParams, Depends()],
    ledger_account_id: Annotated[uuid.UUID | None, Query()] = None,
    journal_id: Annotated[uuid.UUID | None, Query()] = None,
    direction: Annotated[str | None, Query()] = None,
) -> PageResponse[JournalEntryResponse]:
    from sqlalchemy import func, select

    conditions = [JournalEntry.organization_id == organization_id]
    if ledger_account_id:
        conditions.append(JournalEntry.ledger_account_id == ledger_account_id)
    if journal_id:
        conditions.append(JournalEntry.journal_id == journal_id)
    if direction:
        conditions.append(JournalEntry.direction == direction.upper())
    total = session.execute(select(func.count(JournalEntry.id)).where(*conditions)).scalar_one()
    rows = list(
        session.execute(
            select(JournalEntry)
            .where(*conditions)
            .order_by(JournalEntry.created_at.desc(), JournalEntry.line_number)
            .limit(pagination.limit)
            .offset(pagination.offset)
        ).scalars()
    )
    return PageResponse[JournalEntryResponse](
        items=[JournalEntryResponse.model_validate(r) for r in rows],
        meta=page_meta(int(total), pagination.page, pagination.page_size),
    )


@router.get(
    "/integrity",
    summary="Verify the accounting equation",
    description=(
        "Checks that no posted journal is unbalanced (transaction currency and "
        "functional currency), that every posted journal has both sides, and that "
        "no balance projection holds impossible values."
    ),
)
def ledger_integrity(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("ledger:read")],
) -> dict:
    from ledgercore.modules.administration.service import AdministrationService

    return AdministrationService(session, settings).ledger_integrity_report(organization_id)
