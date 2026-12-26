import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.core.rbac import RoleScope, UserStatus


class IdSequence(Base):
    """Atomic sequence counter backing app/core/id_generator.py."""

    __tablename__ = "id_sequences"

    sequence_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_value: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        CheckConstraint("last_value >= 0", name="non_negative_last_value"),
    )


class User(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "users"

    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    full_name: Mapped[str] = mapped_column(String(160), nullable=False)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)

    staff_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    loan_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # FK to client_orgs.id will be attached in the Phase 4 Platform Users migration
    claimant_org_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),ForeignKey("client_orgs.id", ondelete="SET NULL"), nullable=True, index=True
    )
    client_org_role: Mapped[str | None] = mapped_column(String(24), nullable=True)
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("courier_vendors.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    scope: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=UserStatus.ACTIVE.value,
        server_default=UserStatus.ACTIVE.value,
        index=True,
    )
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    failed_login_attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    locked_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    user_roles: Mapped[list["UserRole"]] = relationship(
        back_populates="user",
        foreign_keys="UserRole.user_id",
        cascade="all, delete-orphan",
    )
    delegations: Mapped[list["AdminDelegation"]] = relationship(
        back_populates="target_user",
        foreign_keys="AdminDelegation.target_user_id",
        cascade="all, delete-orphan",
    )
    staff_code_history: Mapped[list["StaffCodeHistory"]] = relationship(
        back_populates="user",
        foreign_keys="StaffCodeHistory.user_id",
        order_by="StaffCodeHistory.effective_at.desc()",
    )

    __table_args__ = (
        CheckConstraint(
            "client_org_role IS NULL OR client_org_role IN "
            "('CLIENT_ADMIN','CLIENT_OPERATOR','CLIENT_VIEWER')",
            name="valid_client_org_role",
        ),
        CheckConstraint(
            f"scope IN ('{RoleScope.PLATFORM.value}','{RoleScope.CASE_PARTY.value}')",
            name="valid_scope",
        ),
        CheckConstraint(
            "status IN ('ACTIVE','INACTIVE','SUSPENDED','LOCKED','PENDING')",
            name="valid_status",
        ),
        CheckConstraint("token_version >= 1", name="positive_token_version"),
        CheckConstraint("failed_login_attempts >= 0", name="non_negative_failed_logins"),
        Index(
            "uq_users_email_lower",
            text("lower(email)"),
            unique=True,
            postgresql_where=text("email IS NOT NULL"),
        ),
        Index(
            "uq_users_staff_code",
            "staff_code",
            unique=True,
            postgresql_where=text("staff_code IS NOT NULL"),
        ),
        Index(
            "uq_users_loan_id",
            "loan_id",
            unique=True,
            postgresql_where=text("loan_id IS NOT NULL"),
        ),
    )


class Role(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "roles"

    code: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    scope: Mapped[str] = mapped_column(String(24), nullable=False)
    is_system_role: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    role_permissions: Mapped[list["RolePermission"]] = relationship(
        back_populates="role",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint(
            f"scope IN ('{RoleScope.PLATFORM.value}','{RoleScope.CASE_PARTY.value}')",
            name="valid_scope",
        ),
    )


class Permission(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "permissions"

    code: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    namespace: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class RolePermission(Base):
    __tablename__ = "role_permissions"

    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("roles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    permission_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("permissions.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    role: Mapped["Role"] = relationship(back_populates="role_permissions")
    permission: Mapped["Permission"] = relationship()


class UserRole(Base):
    __tablename__ = "user_roles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    role_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("roles.id", ondelete="RESTRICT"),
        primary_key=True,
        index=True,
    )
    assigned_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    user: Mapped["User"] = relationship(
        back_populates="user_roles", foreign_keys=[user_id]
    )
    role: Mapped["Role"] = relationship()


class AdminDelegation(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "admin_delegations"

    target_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    permission_code: Mapped[str] = mapped_column(
        String(100),
        ForeignKey("permissions.code", ondelete="RESTRICT"),
        nullable=False,
    )
    granted_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    target_user: Mapped["User"] = relationship(
        back_populates="delegations", foreign_keys=[target_user_id]
    )

    __table_args__ = (
        Index(
            "uq_admin_delegations_active_perm",
            "target_user_id",
            "permission_code",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index("ix_admin_delegations_target_expires", "target_user_id", "expires_at"),
    )


class StaffCodeHistory(Base, UUIDPrimaryKeyMixin):
    """Preserves prior role-bound badge IDs (e.g., IIDRC-CM-001 -> IIDRC-AD-001) on promotion."""

    __tablename__ = "staff_code_history"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    old_staff_code: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    new_staff_code: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    old_role_code: Mapped[str] = mapped_column(String(64), nullable=False)
    new_role_code: Mapped[str] = mapped_column(String(64), nullable=False)
    promoted_by_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    effective_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    user: Mapped["User"] = relationship(
        back_populates="staff_code_history", foreign_keys=[user_id]
    )

    __table_args__ = (
        Index(
            "ix_staff_code_history_user_effective_at",
            "user_id",
            text("effective_at DESC"),
        ),
    )