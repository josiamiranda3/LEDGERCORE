"""Account endpoints: create, list, detail, balance, statement, status."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from ledgercore.api.dependencies import DbSession, OrganizationId, SettingsDep, require
from ledgercore.api.schemas import (
    AccountCreateRequest,
    AccountResponse,
    AccountStatusRequest,
    BalanceResponse,
    PaginationParams,
    StatementLineResponse,
    StatementResponse,
)
from ledgercore.modules.accounts.models import HolderType
from ledgercore.modules.accounts.service import AccountService
from ledgercore.modules.audit.service import AuditService
from ledgercore.shared.schemas import PageResponse, page_meta

router = APIRouter(prefix="/accounts", tags=["Accounts"])


def _to_response(account) -> AccountResponse:
    return AccountResponse.model_validate(account)


@router.post(
    "",
    response_model=AccountResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an account",
    description=(
        "Creates a customer account and its dedicated ledger account in one "
        "transaction. The ledger account inherits the account currency and the "
        "correct accounting class (customer balances are liabilities)."
    ),
)
def create_account(
    payload: AccountCreateRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:write")],
) -> AccountResponse:
    service = AccountService(session, settings)
    account = service.create(
        organization_id=organization_id,
        account_type=payload.account_type,
        currency=payload.currency,
        display_name=payload.display_name,
        product_code=payload.product_code,
        holder_user_id=principal.user.id,  # type: ignore[attr-defined]
        holder_name=payload.holder_name or payload.display_name,
        holder_type=HolderType(payload.holder_type),
        document_number=payload.document_number,
        allows_overdraft=payload.allows_overdraft,
        overdraft_limit=payload.overdraft_limit,
        per_transaction_limit=payload.per_transaction_limit,
        daily_limit=payload.daily_limit,
        monthly_limit=payload.monthly_limit,
        created_by=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="account.created",
        resource_type="account",
        resource_id=account.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={
            "account_number": account.account_number,
            "status": account.status,
            "currency": account.currency,
        },
    )
    session.commit()
    return _to_response(account)


@router.get(
    "",
    response_model=PageResponse[AccountResponse],
    summary="List accounts",
    description="Paginated, filterable by status, type, currency and holder.",
)
def list_accounts(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
    pagination: Annotated[PaginationParams, Depends()],
    account_status: Annotated[str | None, Query(alias="status")] = None,
    account_type: Annotated[str | None, Query()] = None,
    currency: Annotated[str | None, Query(min_length=3, max_length=3)] = None,
    holder_user_id: Annotated[uuid.UUID | None, Query()] = None,
) -> PageResponse[AccountResponse]:
    service = AccountService(session, settings)
    rows, total = service.list_accounts(
        organization_id=organization_id,
        status=account_status,
        account_type=account_type,
        currency=currency.upper() if currency else None,
        holder_user_id=holder_user_id,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return PageResponse[AccountResponse](
        items=[_to_response(a) for a in rows],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.get(
    "/{account_id}",
    response_model=AccountResponse,
    summary="Get an account",
    description="Returns an account belonging to the caller's organization.",
)
def get_account(
    account_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
) -> AccountResponse:
    return _to_response(AccountService(session, settings).get(account_id, organization_id))


@router.get(
    "/{account_id}/balance",
    response_model=BalanceResponse,
    summary="Get account balances",
    description=(
        "Returns the ledger balance (source of truth, mirrored from the ledger), "
        "reserved and blocked amounts, and the derived available balance."
    ),
)
def get_balance(
    account_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
) -> BalanceResponse:
    summary = AccountService(session, settings).balance(account_id, organization_id)
    return BalanceResponse(
        account_id=summary.account_id,
        currency=summary.currency,
        ledger_balance=summary.ledger_balance,
        available_balance=summary.available_balance,
        reserved_amount=summary.reserved_amount,
        blocked_amount=summary.blocked_amount,
        pending_amount=summary.pending_amount,
        as_of=summary.as_of,
    )


@router.get(
    "/{account_id}/statement",
    response_model=StatementResponse,
    summary="Account statement",
    description=(
        "Journal-derived statement with a running balance. The opening balance is "
        "the net movement before the requested window, so partial pages still "
        "reconcile with the ledger."
    ),
)
def get_statement(
    account_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
    pagination: Annotated[PaginationParams, Depends()],
    date_from: Annotated[str | None, Query()] = None,
    date_to: Annotated[str | None, Query()] = None,
) -> StatementResponse:
    from datetime import datetime

    df = datetime.fromisoformat(date_from) if date_from else None
    dt = datetime.fromisoformat(date_to) if date_to else None
    statement = AccountService(session, settings).statement(
        account_id=account_id,
        organization_id=organization_id,
        limit=min(pagination.page_size, settings.statement_max_page_size),
        offset=pagination.offset,
        date_from=df,
        date_to=dt,
    )
    return StatementResponse(
        account_id=statement.account_id,
        account_number=statement.account_number,
        currency=statement.currency,
        opening_balance=statement.opening_balance,
        closing_balance=statement.closing_balance,
        total_debits=statement.total_debits,
        total_credits=statement.total_credits,
        page=pagination.page,
        page_size=pagination.page_size,
        total=statement.total,
        items=[StatementLineResponse.model_validate(line) for line in statement.lines],
    )


@router.post(
    "/{account_id}/status",
    response_model=AccountResponse,
    summary="Change account status",
    description=(
        "Transitions an account between ACTIVE, SUSPENDED, BLOCKED and CLOSED. "
        "Closing requires a zero ledger balance and no active reservations."
    ),
)
def change_account_status(
    account_id: uuid.UUID,
    payload: AccountStatusRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:write")],
) -> AccountResponse:
    from ledgercore.modules.accounts.models import AccountStatus

    account = AccountService(session, settings).change_status(
        account_id=account_id,
        organization_id=organization_id,
        status=AccountStatus(payload.status),
        reason=payload.reason,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="account.status_changed",
        resource_type="account",
        resource_id=account.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"status": account.status, "reason": payload.reason},
        justification=payload.reason,
    )
    session.commit()
    return _to_response(account)


@router.get(
    "/{account_id}/verify-balance",
    summary="Verify the balance projection against the ledger",
    description=(
        "Recomputes the natural balance directly from journal entries and "
        "compares it with the stored projection. Any drift is reported, never "
        "silently corrected."
    ),
)
def verify_balance(
    account_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("account:read")],
) -> dict:
    consistent, projection, derived = AccountService(session, settings).verify_balance(
        account_id, organization_id
    )
    return {
        "consistent": consistent,
        "projection": f"{projection:f}",
        "ledger_derived": f"{derived:f}",
        "drift": f"{projection - derived:f}",
    }
