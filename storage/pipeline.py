from __future__ import annotations

from typing import Any

from psycopg2.extras import Json

from storage.connection import managed_db

_CANDIDATE_SELECT = """
SELECT
    c.id,
    c.company_name,
    c.status,
    c.postcode,
    c.city,
    c.street,
    c.house_no,
    c.link_token,
    v.video_url
FROM companies c
LEFT JOIN videos v ON v.company_name = c.company_name
"""


def select_candidates(
    company_name: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if company_name:
        clauses.append("c.company_name = %s")
        params.append(company_name)

    sql = _CANDIDATE_SELECT
    if clauses:
        sql += "WHERE " + " AND ".join(clauses) + "\n"
    sql += "ORDER BY c.id"
    if limit is not None:
        sql += "\nLIMIT %s"
        params.append(int(limit))

    with managed_db() as db:
        with db.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
    return [dict(row) for row in rows]


def fetch_company(company_id: int) -> dict[str, Any] | None:
    sql = _CANDIDATE_SELECT + "WHERE c.id = %s"
    with managed_db() as db:
        with db.cursor() as cur:
            cur.execute(sql, (int(company_id),))
            row = cur.fetchone()
    return dict(row) if row else None


def get_pipeline_states(
    company_ids: list[int] | None = None,
) -> dict[int, dict[str, dict[str, Any]]]:
    if company_ids is not None and not company_ids:
        return {}

    sql = """
        SELECT id, company_id, stage, status, started_at, finished_at, error, detail
        FROM pipeline_state
    """
    params: tuple[Any, ...] = ()
    if company_ids is not None:
        sql += " WHERE company_id = ANY(%s)"
        params = ([int(cid) for cid in company_ids],)
    sql += " ORDER BY company_id, id"

    with managed_db() as db:
        with db.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    grouped: dict[int, dict[str, dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        cid = int(item["company_id"])
        grouped.setdefault(cid, {})[str(item["stage"])] = item
    return grouped


def upsert_pipeline_state(
    company_id: int,
    stage: str,
    status: str,
    error: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    is_running = status == "running"
    is_finished = status in ("done", "skipped", "failed")
    json_detail = Json(detail) if detail is not None else None

    with managed_db() as db:
        with db:
            with db.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO pipeline_state (
                        company_id, stage, status, started_at, finished_at, error, detail
                    )
                    VALUES (
                        %s,
                        %s,
                        %s,
                        CASE WHEN %s THEN NOW() ELSE NULL END,
                        CASE WHEN %s THEN NOW() ELSE NULL END,
                        %s,
                        %s
                    )
                    ON CONFLICT (company_id, stage) DO UPDATE SET
                        status      = EXCLUDED.status,
                        started_at  = CASE
                            WHEN %s THEN NOW()
                            ELSE COALESCE(pipeline_state.started_at, NOW())
                        END,
                        finished_at = CASE
                            WHEN %s THEN NOW()
                            ELSE NULL
                        END,
                        error       = EXCLUDED.error,
                        detail      = EXCLUDED.detail;
                    """,
                    (
                        int(company_id),
                        stage,
                        status,
                        is_running or is_finished,
                        is_finished,
                        error,
                        json_detail,
                        is_running,
                        is_finished,
                    ),
                )


def open_pipeline_run(total: int) -> int:
    with managed_db() as db:
        with db:
            with db.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO pipeline_runs (status, total)
                    VALUES ('running', %s)
                    RETURNING id;
                    """,
                    (int(total),),
                )
                row = cur.fetchone()
                return int(row["id"])


def close_pipeline_run(
    run_id: int,
    status: str,
    summary: dict[str, Any],
) -> None:
    with managed_db() as db:
        with db:
            with db.cursor() as cur:
                cur.execute(
                    """
                    UPDATE pipeline_runs
                    SET finished_at = NOW(),
                        status      = %s,
                        summary     = %s
                    WHERE id = %s;
                    """,
                    (status, Json(summary), int(run_id)),
                )
