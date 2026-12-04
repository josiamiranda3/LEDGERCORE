"""Transaction endpoints: transfers, deposits, withdrawals, reversals."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from ledgercore.api.dependencies import (
    DbSession,
    IdempotencyKey,
    OrganizationId,
    SettingsDep,
    require,
)
from ledgercore.api.schemas import (
    DepositRequest,
    PaginationParams,
    ReversalRequest,
    ReversalResponse,
    TransactionDetailResponse,
    TransactionEventResponse,
    TransactionResponse,
    TransferRequest,
    WithdrawalRequest,
)
from ledgercore.modules.audit.service import AuditService
from ledgercore.modules.idempotency.service import IdempotencyEngine
from ledgercore.modules.reversals.service import ReversalService
from ledgercore.modules.transactions.service import TransactionService
from ledgercore.shared.schemas import PageResponse, page_meta

router = APIRouter(tags=["Transactions"])


@router.post(
    "/transfers",
    response_model=TransactionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an internal transfer",
    description=(
        "Moves value between two accounts of the same organization and currency. "
        "The operation posts a balanced double-entry journal and updates both "
        "balance projections inside one database transaction.\n\n"
        "Send an `Idempotency-Key` header to make retries safe: replaying the same "
        "key with the same payload returns the original result instead of moving "
        "money twice."
    ),
)
def create_transfer(
    payload: TransferRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("transaction:write")],
    idempotency_key: IdempotencyKey,
) -> TransactionResponse:
    service = TransactionService(session, settings)
    payload_dict = payload.model_dump(mode="json")

    def _execute() -> tuple[int, dict, uuid.UUID | None]:
        result = service.create_transfer(
            organization_id=organization_id,
            source_account_id=payload.source_account_id,
            destination_account_id=payload.destination_account_id,
            amount=payload.amount,
            currency=payload.currency,
            description=payload.description,
            created_by=principal.user.id,  # type: ignore[attr-defined]
            idempotency_key=idempotency_key,
            scheduled_for=payload.scheduled_for,
        )
        body = TransactionResponse.model_validate(result.transaction).model_dump(mode="json")
        return status.HTTP_201_CREATED, body, result.transaction.id

    if idempotency_key:
        engine = IdempotencyEngine(session, settings)
        outcome = engine.execute(
            scope="transfers",
            key=idempotency_key,
            payload=payload_dict,
            operation=_execute,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            request_method="POST",
            request_path="/transfers",
        )
        AuditService(session, settings).record(
            action="transfer.created",
            resource_type="transaction",
            resource_id=outcome.resource_id,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            after_state={"idempotent_replay": outcome.replayed},
        )
        session.commit()
        return TransactionResponse.model_validate(outcome.response_body)

    _, body, _ = _execute()
    AuditService(session, settings).record(
        action="transfer.created",
        resource_type="transaction",
        resource_id=uuid.UUID(body["id"]),
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"amount": body["amount"], "currency": body["currency"]},
    )
    session.commit()
    return TransactionResponse.model_validate(body)


@router.post(
    "/deposits",
    response_model=TransactionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Simulated deposit",
    description=(
        "Simulated inbound funding: debits the cash/vault ledger account and "
        "credits the customer account. No real money moves."
    ),
)
def create_deposit(
    payload: DepositRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("transaction:write")],
    idempotency_key: IdempotencyKey,
) -> TransactionResponse:
    service = TransactionService(session, settings)

    def _execute() -> tuple[int, dict, uuid.UUID | None]:
        result = service.create_deposit(
            organization_id=organization_id,
            account_id=payload.account_id,
            amount=payload.amount,
            currency=payload.currency,
            description=payload.description,
            created_by=principal.user.id,  # type: ignore[attr-defined]
            idempotency_key=idempotency_key,
            external_reference=payload.external_reference,
        )
        return (
            status.HTTP_201_CREATED,
            TransactionResponse.model_validate(result.transaction).model_dump(mode="json"),
            result.transaction.id,
        )

    if idempotency_key:
        outcome = IdempotencyEngine(session, settings).execute(
            scope="deposits",
            key=idempotency_key,
            payload=payload.model_dump(mode="json"),
            operation=_execute,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            request_method="POST",
            request_path="/deposits",
        )
        session.commit()
        return TransactionResponse.model_validate(outcome.response_body)

    _, body, _ = _execute()
    session.commit()
    return TransactionResponse.model_validate(body)


@router.post(
    "/withdrawals",
    response_model=TransactionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Simulated withdrawal",
    description="Simulated cash-out: debits the customer account and credits the cash vault.",
)
def create_withdrawal(
    payload: WithdrawalRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("transaction:write")],
    idempotency_key: IdempotencyKey,
) -> TransactionResponse:
    service = TransactionService(session, settings)

    def _execute() -> tuple[int, dict, uuid.UUID | None]:
        result = service.create_withdrawal(
            organization_id=organization_id,
            account_id=payload.account_id,
            amount=payload.amount,
            currency=payload.currency,
            description=payload.description,
            created_by=principal.user.id,  # type: ignore[attr-defined]
            idempotency_key=idempotency_key,
        )
        return (
            status.HTTP_201_CREATED,
            TransactionResponse.model_validate(result.transaction).model_dump(mode="json"),
            result.transaction.id,
        )

    if idempotency_key:
        outcome = IdempotencyEngine(session, settings).execute(
            scope="withdrawals",
            key=idempotency_key,
            payload=payload.model_dump(mode="json"),
            operation=_execute,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            request_method="POST",
            request_path="/withdrawals",
        )
        session.commit()
        return TransactionResponse.model_validate(outcome.response_body)

    _, body, _ = _execute()
    session.commit()
    return TransactionResponse.model_validate(body)


@router.get(
    "/transactions",
    response_model=PageResponse[TransactionResponse],
    summary="List transactions",
    description="Paginated transaction history with filters and deterministic ordering.",
)
def list_transactions(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("transaction:read")],
    pagination: Annotated[PaginationParams, Depends()],
    account_id: Annotated[uuid.UUID | None, Query()] = None,
    tx_status: Annotated[str | None, Query(alias="status")] = None,
    transaction_type: Annotated[str | None, Query()] = None,
    currency: Annotated[str | None, Query(min_length=3, max_length=3)] = None,
    date_from: Annotated[str | None, Query()] = None,
    date_to: Annotated[str | None, Query()] = None,
) -> PageResponse[TransactionResponse]:
    from datetime import datetime

    rows, total = TransactionService(session, settings).list_transactions(
        organization_id=organization_id,
        account_id=account_id,
        status=tx_status,
        transaction_type=transaction_type,
        currency=currency.upper() if currency else None,
        date_from=datetime.fromisoformat(date_from) if date_from else None,
        date_to=datetime.fromisoformat(date_to) if date_to else None,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return PageResponse[TransactionResponse](
        items=[TransactionResponse.model_validate(row) for row in rows],
        meta=page_meta(total, pagination.page, pagination.page_size),
    )


@router.get(
    "/transactions/{transaction_id}",
    response_model=TransactionDetailResponse,
    summary="Get a transaction with its lifecycle events",
)
def get_transaction(
    transaction_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("transaction:read")],
) -> TransactionDetailResponse:
    tx = TransactionService(session, settings).get_transaction(transaction_id, organization_id)
    return TransactionDetailResponse(
        **TransactionResponse.model_validate(tx).model_dump(),
        events=[TransactionEventResponse.model_validate(e) for e in tx.events],
    )


@router.post(
    "/transactions/{transaction_id}/reversals",
    response_model=ReversalResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Reverse a transaction (full or partial)",
    description=(
        "Creates a compensating journal and a linked REVERSAL transaction. The "
        "original journal is never edited or deleted: for a full reversal it is "
        "marked REVERSED and superseded by its mirror image.\n\n"
        "Omitting `amount` reverses the entire remaining amount. Partial reversals "
        "cap every mirrored line, so the books stay balanced."
    ),
)
def reverse_transaction(
    transaction_id: uuid.UUID,
    payload: ReversalRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("transaction:write")],
    idempotency_key: IdempotencyKey,
) -> ReversalResponse:
    service = ReversalService(session, settings)

    def _execute() -> tuple[int, dict, uuid.UUID | None]:
        result = service.reverse_transaction(
            organization_id=organization_id,
            transaction_id=transaction_id,
            amount=payload.amount,
            reason=payload.reason,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
        )
        return (
            status.HTTP_201_CREATED,
            {
                "original_transaction_id": str(result.original.id),
                "reversal_transaction_id": str(result.reversal.id),
                "original_status": result.original.status,
                "reversed_amount": f"{result.reversed_amount:f}",
                "is_full": result.is_full,
                "journal_id": str(result.reversal.journal_id) if result.reversal.journal_id else None,
            },
            result.reversal.id,
        )

    if idempotency_key:
        outcome = IdempotencyEngine(session, settings).execute(
            scope=f"reversal:{transaction_id}",
            key=idempotency_key,
            payload=payload.model_dump(mode="json"),
            operation=_execute,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            request_method="POST",
            request_path=f"/transactions/{transaction_id}/reversals",
        )
        AuditService(session, settings).record(
            action="transaction.reversed",
            resource_type="transaction",
            resource_id=transaction_id,
            organization_id=organization_id,
            actor_id=principal.user.id,  # type: ignore[attr-defined]
            justification=payload.reason,
        )
        session.commit()
        return ReversalResponse.model_validate(outcome.response_body)

    _, body, _ = _execute()
    AuditService(session, settings).record(
        action="transaction.reversed",
        resource_type="transaction",
        resource_id=transaction_id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        justification=payload.reason,
    )
    session.commit()
    return ReversalResponse.model_validate(body)


@router.get(
    "/transactions/{transaction_id}/reversals",
    response_model=list[ReversalResponse],
    summary="List the reversals of a transaction",
)
def list_reversals(
    transaction_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("transaction:read")],
) -> list[ReversalResponse]:
    service = ReversalService(session, settings)
    reversals = service.list_reversals(transaction_id, organization_id)
    return [
        ReversalResponse(
            original_transaction_id=transaction_id,
            reversal_transaction_id=r.id,
            original_status=service.transactions.get_transaction(
                transaction_id, organization_id
            ).status,
            reversed_amount=r.amount,
            is_full=False,
            journal_id=r.journal_id,
        )
        for r in reversals
    ]
