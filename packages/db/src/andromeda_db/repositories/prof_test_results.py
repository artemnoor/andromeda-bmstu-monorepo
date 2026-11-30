"""Least-privilege access to immutable career-test result snapshots.

The API runtime role has no table privileges. Reads and idempotent writes go
through SECURITY DEFINER routines created by the dedicated migration, so the
runtime can never list, update or delete stored results.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from sqlalchemy import Engine, text
from sqlalchemy.engine import Connection

from andromeda_db.connection import verify_server_identity
from andromeda_db.settings import DatabaseSettings

SaveOutcome = Literal["created", "existing", "conflict"]

_CREATE_SQL = text(
    "SELECT public.prof_test_saved_result_create("
    ":token_sha256, CAST(:payload AS jsonb), :payload_sha256)"
)
_RESOLVE_SQL = text(
    "SELECT public.prof_test_saved_result_resolve(:token_sha256)"
)


class SQLAlchemyProfTestResultRepository:
    """Call the migration-owned routines without exposing the result table."""

    def __init__(
        self,
        engine: Engine,
        settings: DatabaseSettings,
        *,
        statement_timeout_ms: int = 5000,
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._statement_timeout = f"{statement_timeout_ms}ms"

    def _prepare(self, connection: Connection) -> None:
        verify_server_identity(connection, self._settings)
        connection.execute(
            text("SELECT set_config('statement_timeout', :timeout, true)"),
            {"timeout": self._statement_timeout},
        )

    def save(
        self,
        *,
        token_sha256: str,
        payload: dict[str, Any],
        payload_sha256: str,
    ) -> SaveOutcome:
        with self._engine.begin() as connection:
            self._prepare(connection)
            outcome = connection.execute(
                _CREATE_SQL,
                {
                    "token_sha256": token_sha256,
                    "payload": json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":")
                    ),
                    "payload_sha256": payload_sha256,
                },
            ).scalar_one()
        if outcome not in {"created", "existing", "conflict"}:
            raise RuntimeError("The result routine returned an unknown outcome")
        return outcome

    def resolve(self, *, token_sha256: str) -> dict[str, Any] | None:
        with self._engine.connect() as connection:
            self._prepare(connection)
            value = connection.execute(
                _RESOLVE_SQL, {"token_sha256": token_sha256}
            ).scalar_one()
        if value is None:
            return None
        if not isinstance(value, dict):
            raise TypeError("The stored result payload is not a JSON object")
        return value
