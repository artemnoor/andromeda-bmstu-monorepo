"""Immutable, token-addressed career-test results saved outside academic data."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from andromeda_db.models.base import Base


class ProfTestSavedResultModel(Base):
    """One opaque-token result snapshot; never joined to academic records."""

    __tablename__ = "prof_test_saved_results"
    __table_args__ = (
        CheckConstraint(
            "token_sha256 ~ '^[0-9a-f]{64}$'",
            name="valid_token_sha256",
        ),
        CheckConstraint(
            "payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="valid_payload_sha256",
        ),
        CheckConstraint("schema_version >= 1", name="valid_schema_version"),
        CheckConstraint(
            "length(release_key) BETWEEN 1 AND 512",
            name="valid_release_key",
        ),
        CheckConstraint(
            "jsonb_typeof(payload) = 'object'",
            name="valid_payload_object",
        ),
        CheckConstraint(
            "pg_catalog.pg_column_size(payload) <= 65536",
            name="bounded_payload",
        ),
    )

    token_sha256: Mapped[str] = mapped_column(Text, primary_key=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    release_key: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    payload_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
