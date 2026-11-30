"""Store immutable, token-addressed career-test result snapshots.

Revision ID: d1f4c7a92b60
Revises: a419d3e81b7c
Create Date: 2026-11-29
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d1f4c7a92b60"
down_revision: str | None = "a419d3e81b7c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "prof_test_saved_results",
        sa.Column("token_sha256", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("release_key", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("payload_sha256", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "token_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_prof_test_saved_results_valid_token_sha256",
        ),
        sa.CheckConstraint(
            "payload_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_prof_test_saved_results_valid_payload_sha256",
        ),
        sa.CheckConstraint(
            "schema_version >= 1",
            name="ck_prof_test_saved_results_valid_schema_version",
        ),
        sa.CheckConstraint(
            "length(release_key) BETWEEN 1 AND 512",
            name="ck_prof_test_saved_results_valid_release_key",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'",
            name="ck_prof_test_saved_results_valid_payload_object",
        ),
        sa.CheckConstraint(
            "pg_column_size(payload) <= 65536",
            name="ck_prof_test_saved_results_bounded_payload",
        ),
        sa.PrimaryKeyConstraint(
            "token_sha256", name="pk_prof_test_saved_results"
        ),
    )

    # The result table is deliberately invisible to every public role. Only
    # the two routines below can read or append rows.
    op.execute(
        """REVOKE ALL ON TABLE public.prof_test_saved_results
            FROM PUBLIC, andromeda_api_readonly, andromeda_api_runtime,
                 andromeda_directus_readonly, andromeda_directus_runtime"""
    )

    op.execute(
        """CREATE FUNCTION public.prof_test_saved_result_create(
            p_token_sha256 text,
            p_payload jsonb,
            p_payload_sha256 text
        )
        RETURNS text
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $function$
        DECLARE
            existing_sha256 text;
        BEGIN
            IF p_token_sha256 IS NULL
               OR p_token_sha256 !~ '^[0-9a-f]{64}$'
               OR p_payload_sha256 IS NULL
               OR p_payload_sha256 !~ '^[0-9a-f]{64}$'
               OR p_payload IS NULL
               OR jsonb_typeof(p_payload) <> 'object' THEN
                RAISE EXCEPTION 'invalid career-test result payload'
                    USING ERRCODE = '22023';
            END IF;

            INSERT INTO public.prof_test_saved_results (
                token_sha256,
                schema_version,
                release_key,
                payload,
                payload_sha256
            )
            VALUES (
                p_token_sha256,
                COALESCE((p_payload->>'schemaVersion')::integer, 0),
                COALESCE(p_payload->>'releaseKey', ''),
                p_payload,
                p_payload_sha256
            )
            ON CONFLICT (token_sha256) DO NOTHING;

            IF FOUND THEN
                RETURN 'created';
            END IF;

            SELECT payload_sha256
              INTO existing_sha256
              FROM public.prof_test_saved_results
             WHERE token_sha256 = p_token_sha256;

            IF existing_sha256 IS NULL THEN
                RETURN 'conflict';
            END IF;

            IF existing_sha256 = p_payload_sha256 THEN
                RETURN 'existing';
            END IF;

            RETURN 'conflict';
        END
        $function$"""
    )

    op.execute(
        """CREATE FUNCTION public.prof_test_saved_result_resolve(
            p_token_sha256 text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $function$
        DECLARE
            stored_payload jsonb;
        BEGIN
            IF p_token_sha256 IS NULL
               OR p_token_sha256 !~ '^[0-9a-f]{64}$' THEN
                RETURN NULL;
            END IF;

            SELECT payload
              INTO stored_payload
              FROM public.prof_test_saved_results
             WHERE token_sha256 = p_token_sha256;

            RETURN stored_payload;
        END
        $function$"""
    )

    op.execute(
        """REVOKE ALL ON FUNCTION public.prof_test_saved_result_create(
            text, jsonb, text) FROM PUBLIC"""
    )
    op.execute(
        """REVOKE ALL ON FUNCTION public.prof_test_saved_result_resolve(
            text) FROM PUBLIC"""
    )
    op.execute(
        """GRANT EXECUTE ON FUNCTION public.prof_test_saved_result_create(
            text, jsonb, text) TO andromeda_api_runtime"""
    )
    op.execute(
        """GRANT EXECUTE ON FUNCTION public.prof_test_saved_result_resolve(
            text) TO andromeda_api_runtime"""
    )


def downgrade() -> None:
    op.execute(
        "DROP FUNCTION IF EXISTS public.prof_test_saved_result_resolve(text)"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS public.prof_test_saved_result_create(text, jsonb, text)"
    )
    op.drop_table("prof_test_saved_results")
