"""Request-scoped access to the career-test result store."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any

from andromeda_db.repositories.prof_test_results import (
    SQLAlchemyProfTestResultRepository,
)
from andromeda_db.settings import SettingsError
from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError

from andromeda_api.application.prof_test_results import (
    ProfTestResultStore,
    ProfTestResultStoreUnavailable,
)
from andromeda_api.dependencies.queries import _runtime_engine, _runtime_settings


class GuardedProfTestResultStore:
    """Translate adapter failures into an application-level signal."""

    def __init__(self, repository: SQLAlchemyProfTestResultRepository) -> None:
        self._repository = repository

    def save(
        self,
        *,
        token_sha256: str,
        payload: dict[str, Any],
        payload_sha256: str,
    ) -> str:
        try:
            return self._repository.save(
                token_sha256=token_sha256,
                payload=payload,
                payload_sha256=payload_sha256,
            )
        except (SQLAlchemyError, SettingsError) as error:
            raise ProfTestResultStoreUnavailable from error

    def resolve(self, *, token_sha256: str) -> dict[str, Any] | None:
        try:
            return self._repository.resolve(token_sha256=token_sha256)
        except (SQLAlchemyError, SettingsError) as error:
            raise ProfTestResultStoreUnavailable from error


def get_prof_test_result_repository(
    request: Request,
) -> Generator[ProfTestResultStore, None, None]:
    """Yield a repository backed by the shared API engine.

    No connection is opened until the route actually saves or resolves, so a
    rejected request never touches PostgreSQL.
    """
    settings = _runtime_settings(request)
    engine = _runtime_engine(request, settings)
    yield GuardedProfTestResultStore(
        SQLAlchemyProfTestResultRepository(
            engine,
            settings,
            statement_timeout_ms=settings.db_statement_timeout_ms,
        )
    )
