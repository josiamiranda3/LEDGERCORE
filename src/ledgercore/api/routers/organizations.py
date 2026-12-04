"""Organization endpoints: tenants, membership and active organization."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, status

from ledgercore.api.dependencies import DbSession, OrganizationId, Principal, SettingsDep, require
from ledgercore.api.schemas import (
    MemberInviteRequest,
    MembershipResponse,
    OrganizationCreateRequest,
    OrganizationResponse,
)
from ledgercore.modules.audit.service import AuditService
from ledgercore.modules.organizations.service import OrganizationService

router = APIRouter(prefix="/organizations", tags=["Organizations"])


@router.post(
    "",
    response_model=OrganizationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create an organization",
    description=(
        "Creates a tenant and makes the caller its OWNER. The standard chart of "
        "accounts, default products, fee rules, limits and risk rules are "
        "provisioned in the same transaction."
    ),
)
def create_organization(
    payload: OrganizationCreateRequest,
    session: DbSession,
    settings: SettingsDep,
    principal: Principal,
) -> OrganizationResponse:
    from ledgercore.bootstrap import bootstrap_organization

    service = OrganizationService(session, settings)
    organization = service.create(
        slug=payload.slug,
        legal_name=payload.legal_name,
        trade_name=payload.trade_name,
        organization_type=payload.organization_type,
        country_code=payload.country_code,
        functional_currency=payload.functional_currency,
        owner_user_id=principal.user.id,
    )
    from ledgercore.modules.identity.service import IdentityService

    IdentityService(session, settings).assign_role(
        user_id=principal.user.id,
        role_code="OWNER",
        organization_id=organization.id,
        granted_by=principal.user.id,
    )
    bootstrap_organization(session, organization.id, settings=settings)
    AuditService(session, settings).record(
        action="organization.created",
        resource_type="organization",
        resource_id=organization.id,
        organization_id=organization.id,
        actor_id=principal.user.id,
        after_state={"slug": organization.slug, "legal_name": organization.legal_name},
    )
    session.commit()
    return OrganizationResponse.model_validate(organization)


@router.get(
    "/current",
    response_model=OrganizationResponse,
    summary="Get the active organization",
    description="The organization bound to the current access token.",
)
def get_current_organization(
    session: DbSession, settings: SettingsDep, organization_id: OrganizationId
) -> OrganizationResponse:
    return OrganizationResponse.model_validate(
        OrganizationService(session, settings).get(organization_id)
    )


@router.get(
    "/mine",
    response_model=list[OrganizationResponse],
    summary="List the organizations the caller belongs to",
)
def list_my_organizations(
    session: DbSession, settings: SettingsDep, principal: Principal
) -> list[OrganizationResponse]:
    service = OrganizationService(session, settings)
    return [
        OrganizationResponse.model_validate(org)
        for org in service.list_for_user(principal.user.id)
    ]


@router.get(
    "/members",
    response_model=list[MembershipResponse],
    summary="List organization members",
)
def list_members(
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("member:manage")],
) -> list[MembershipResponse]:
    service = OrganizationService(session, settings)
    return [
        MembershipResponse.model_validate(m) for m in service.memberships(organization_id)
    ]


@router.post(
    "/members",
    response_model=MembershipResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add a member",
    description="Grants a role in the organization. The last OWNER cannot be removed.",
)
def add_member(
    payload: MemberInviteRequest,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("member:manage")],
) -> MembershipResponse:
    membership = OrganizationService(session, settings).add_member(
        organization_id=organization_id,
        user_id=payload.user_id,
        role=payload.role,
        invited_by=principal.user.id,  # type: ignore[attr-defined]
    )
    from ledgercore.modules.identity.service import IdentityService

    IdentityService(session, settings).assign_role(
        user_id=payload.user_id,
        role_code=payload.role,
        organization_id=organization_id,
        granted_by=principal.user.id,  # type: ignore[attr-defined]
    )
    AuditService(session, settings).record(
        action="membership.granted",
        resource_type="membership",
        resource_id=membership.id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
        after_state={"user_id": str(payload.user_id), "role": payload.role},
    )
    session.commit()
    return MembershipResponse.model_validate(membership)


@router.delete(
    "/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a member",
    description="Deactivates the membership. The last owner cannot be removed.",
)
def remove_member(
    user_id: uuid.UUID,
    session: DbSession,
    settings: SettingsDep,
    organization_id: OrganizationId,
    principal: Annotated[object, require("member:manage")],
) -> None:
    OrganizationService(session, settings).remove_member(
        organization_id=organization_id, user_id=user_id
    )
    AuditService(session, settings).record(
        action="membership.revoked",
        resource_type="membership",
        resource_id=user_id,
        organization_id=organization_id,
        actor_id=principal.user.id,  # type: ignore[attr-defined]
    )
    session.commit()
