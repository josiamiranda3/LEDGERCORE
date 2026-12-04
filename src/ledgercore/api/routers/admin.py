"""Administrative endpoints: health, readiness, metrics and operations."""

from __future__ import annotations

from fastapi import APIRouter, Response, status

from ledgercore.api.dependencies import DbSession, OrganizationId, SettingsDep
from ledgercore.api.schemas import HealthResponse, OperationsResponse
from ledgercore.modules.administration.service import AdministrationService
from ledgercore.shared.observability.metrics import render_metrics

router = APIRouter(prefix="/admin", tags=["Administration"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Liveness and dependency health",
    description=(
        "Reports process liveness plus database, Redis and outbox status. Does not "
        "require authentication so orchestrators can probe it."
    ),
)
def health(session: DbSession, settings: SettingsDep) -> HealthResponse:
    payload = AdministrationService(session, settings).health()
    return HealthResponse(**payload)


@router.get(
    "/ready",
    summary="Readiness probe",
    description="Succeeds only when the database answers and the schema is present.",
)
def ready(session: DbSession, settings: SettingsDep, response: Response) -> dict:
    ok, detail = AdministrationService(session, settings).readiness()
    if not ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return detail


@router.get(
    "/metrics",
    summary="Prometheus metrics",
    description=(
        "Exposes the Prometheus registry. Metrics carry no account numbers, holder "
        "names or amounts: only bounded-cardinality labels."
    ),
    response_class=Response,
)
def metrics(settings: SettingsDep) -> Response:
    payload, content_type = render_metrics()
    return Response(content=payload, media_type=content_type)


@router.get(
    "/operations",
    response_model=OperationsResponse,
    summary="Operational status",
    description=(
        "Outbox backlog, worker state, reservation sweep candidates, in-flight "
        "idempotency records and open reconciliation exceptions."
    ),
)
def operations(
    session: DbSession, settings: SettingsDep, organization_id: OrganizationId
) -> OperationsResponse:
    return OperationsResponse(**AdministrationService(session, settings).operations(organization_id))


@router.get(
    "/integrity/ledger",
    summary="Ledger integrity audit",
    description=(
        "Verifies that no posted journal is unbalanced, in both the transaction "
        "currency and the functional currency, and that every balance row is sane."
    ),
)
def ledger_integrity(
    session: DbSession, settings: SettingsDep, organization_id: OrganizationId
) -> dict:
    return AdministrationService(session, settings).ledger_integrity_report(organization_id)


@router.get(
    "/integrity/balances",
    summary="Projection vs ledger reconciliation",
    description=(
        "Recomputes every customer balance from journal entries and reports drift. "
        "Drift is surfaced, never silently corrected."
    ),
)
def balances_integrity(
    session: DbSession, settings: SettingsDep, organization_id: OrganizationId
) -> dict:
    return AdministrationService(session, settings).reconciliation_of_balances(organization_id)


@router.get(
    "/counts",
    summary="Row counts for operational dashboards",
)
def counts(session: DbSession, settings: SettingsDep, organization_id: OrganizationId) -> dict:
    return AdministrationService(session, settings).counts()
