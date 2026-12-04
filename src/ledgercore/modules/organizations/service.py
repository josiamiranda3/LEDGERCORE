"""Organization service: tenants, memberships and tenant limits."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgercore.config import Settings, get_settings
from ledgercore.modules.organizations.models import (
    MemberRole,
    Membership,
    Organization,
    OrganizationStatus,
    OrganizationType,
)
from ledgercore.shared.database.base import utcnow
from ledgercore.shared.events.outbox import enqueue_event
from ledgercore.shared.events.types import EventType
from ledgercore.shared.exceptions import ConflictError, NotFoundError, ValidationError

_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$")


@dataclass(slots=True)
class OrganizationSummary:
    organization: Organization
    member_count: int


class OrganizationService:
    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self.session = session
        self.settings = settings or get_settings()

    # ------------------------------------------------------------------ CRUD
    def create(
        self,
        *,
        slug: str,
        legal_name: str,
        organization_type: OrganizationType | str = OrganizationType.FINTECH,
        country_code: str = "BR",
        functional_currency: str | None = None,
        trade_name: str | None = None,
        owner_user_id: uuid.UUID | None = None,
    ) -> Organization:
        slug = slug.strip().lower()
        if not _SLUG_RE.match(slug):
            raise ValidationError(
                "slug must be 3-64 chars, lowercase alphanumeric or hyphen, and not start/end with a hyphen",
                code="invalid_slug",
            )
        if self.find_by_slug(slug) is not None:
            raise ConflictError(f"organization slug {slug} is taken", code="slug_taken")
        if len(country_code) != 2:
            raise ValidationError("country_code must be ISO-3166 alpha-2", code="invalid_country")
        currency = (functional_currency or self.settings.functional_currency).upper()

        organization = Organization(
            slug=slug,
            legal_name=legal_name.strip(),
            trade_name=trade_name,
            organization_type=(
                organization_type.value
                if isinstance(organization_type, OrganizationType)
                else organization_type
            ),
            status=OrganizationStatus.ACTIVE.value,
            country_code=country_code.upper(),
            functional_currency=currency,
        )
        self.session.add(organization)
        self.session.flush()

        if owner_user_id is not None:
            self.add_member(
                organization_id=organization.id,
                user_id=owner_user_id,
                role=MemberRole.OWNER,
                invited_by=owner_user_id,
            )
        enqueue_event(
            self.session,
            event_type=EventType.ORGANIZATION_CREATED,
            aggregate_type="organization",
            aggregate_id=organization.id,
            organization_id=organization.id,
            payload={
                "organization_id": organization.id,
                "slug": organization.slug,
                "legal_name": organization.legal_name,
                "functional_currency": organization.functional_currency,
            },
            settings=self.settings,
        )
        return organization

    def find_by_slug(self, slug: str) -> Organization | None:
        return self.session.execute(
            select(Organization).where(Organization.slug == slug)
        ).scalar_one_or_none()

    def get(self, organization_id: uuid.UUID) -> Organization:
        organization = self.session.get(Organization, organization_id)
        if organization is None:
            raise NotFoundError(f"organization {organization_id} not found")
        return organization

    def list_for_user(self, user_id: uuid.UUID) -> list[Organization]:
        stmt = (
            select(Organization)
            .join(Membership, Membership.organization_id == Organization.id)
            .where(Membership.user_id == user_id, Membership.is_active.is_(True))
            .order_by(Organization.created_at)
        )
        return list(self.session.execute(stmt).scalars())

    # ------------------------------------------------------------ membership
    def add_member(
        self,
        *,
        organization_id: uuid.UUID,
        user_id: uuid.UUID,
        role: MemberRole | str,
        invited_by: uuid.UUID | None = None,
    ) -> Membership:
        organization = self.get(organization_id)
        if organization.status != OrganizationStatus.ACTIVE.value:
            raise ValidationError(
                "cannot add members to a non-active organization", code="organization_inactive"
            )
        existing = self.session.execute(
            select(Membership).where(
                Membership.organization_id == organization_id, Membership.user_id == user_id
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.is_active:
                raise ConflictError("user is already a member of this organization", code="already_member")
            existing.is_active = True
            existing.role = role.value if isinstance(role, MemberRole) else role
            self.session.flush()
            return existing

        membership = Membership(
            organization_id=organization_id,
            user_id=user_id,
            role=role.value if isinstance(role, MemberRole) else role,
            is_active=True,
            invited_by=invited_by,
            joined_at=utcnow(),
        )
        self.session.add(membership)
        self.session.flush()
        enqueue_event(
            self.session,
            event_type=EventType.MEMBERSHIP_GRANTED,
            aggregate_type="membership",
            aggregate_id=membership.id,
            organization_id=organization_id,
            payload={
                "membership_id": membership.id,
                "user_id": user_id,
                "organization_id": organization_id,
                "role": membership.role,
            },
            settings=self.settings,
        )
        return membership

    def memberships(self, organization_id: uuid.UUID) -> list[Membership]:
        return list(
            self.session.execute(
                select(Membership)
                .where(Membership.organization_id == organization_id)
                .order_by(Membership.created_at)
            ).scalars()
        )

    def remove_member(self, *, organization_id: uuid.UUID, user_id: uuid.UUID) -> None:
        membership = self.session.execute(
            select(Membership).where(
                Membership.organization_id == organization_id, Membership.user_id == user_id
            )
        ).scalar_one_or_none()
        if membership is None:
            raise NotFoundError("membership not found")
        owners = [
            m
            for m in self.memberships(organization_id)
            if m.role == MemberRole.OWNER.value and m.is_active
        ]
        if membership.role == MemberRole.OWNER.value and len(owners) <= 1:
            raise ConflictError(
                "the last owner of an organization cannot be removed", code="last_owner"
            )
        membership.is_active = False
        self.session.flush()

    # ---------------------------------------------------------- org settings
    def update_status(
        self,
        *,
        organization_id: uuid.UUID,
        status: OrganizationStatus,
        reason: str,
        actor_id: uuid.UUID | None = None,
    ) -> Organization:
        organization = self.get(organization_id)
        if organization.status == OrganizationStatus.CLOSED.value:
            raise ConflictError("a closed organization cannot change status", code="organization_closed")
        previous = organization.status
        organization.status = status.value
        if status == OrganizationStatus.CLOSED:
            organization.closed_at = utcnow()
        self.session.flush()
        enqueue_event(
            self.session,
            event_type=EventType.ORGANIZATION_CREATED,
            aggregate_type="organization",
            aggregate_id=organization.id,
            organization_id=organization.id,
            payload={
                "organization_id": organization.id,
                "previous_status": previous,
                "status": organization.status,
                "reason": reason,
                "actor_id": actor_id,
            },
            settings=self.settings,
        )
        return organization

    def set_limit(
        self,
        *,
        organization_id: uuid.UUID,
        limit_type: str,
        window: str,
        max_amount: Decimal | None = None,
        max_count: int | None = None,
        currency: str | None = None,
    ) -> None:
        from ledgercore.modules.organizations.models import OrganizationLimit

        organization = self.get(organization_id)
        limit = self.session.execute(
            select(OrganizationLimit).where(
                OrganizationLimit.organization_id == organization_id,
                OrganizationLimit.limit_type == limit_type,
                OrganizationLimit.currency.is_(currency) if currency is None else OrganizationLimit.currency == currency,
                OrganizationLimit.limit_window == window,
            )
        ).scalar_one_or_none()
        if limit is None:
            limit = OrganizationLimit(
                organization_id=organization_id,
                limit_type=limit_type,
                limit_window=window,
                currency=currency or organization.functional_currency,
                is_active=True,
            )
            self.session.add(limit)
        limit.max_amount = int(max_amount) if max_amount is not None else None
        limit.max_count = max_count
        self.session.flush()

