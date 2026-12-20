from __future__ import annotations

from enum import IntEnum
from typing import Any

from psycopg2.extras import Json

from storage.connection import managed_db


class CompanyStatus(IntEnum):
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


_COMPANY_COLUMN_LIST = (
    "id",
    "company_name",
    "language",
    "country",
    "postcode",
    "city",
    "street",
    "house_no",
    "web",
    "status",
    "impressum_url",
    "legal_name",
    "postal_address",
    "handelsregister",
    "vat_number",
    "phone",
    "email",
    "responsible_person",
    "raw_json",
    "video_opened",
    "TO_CHAR(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') AS created_at",
    "TO_CHAR(updated_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS') AS updated_at",
)


def _select_cols(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    parts: list[str] = []
    for col in _COMPANY_COLUMN_LIST:
        if "AT TIME ZONE" in col:
            if alias:
                parts.append(
                    col.replace("created_at", f"{alias}.created_at", 1).replace(
                        "updated_at", f"{alias}.updated_at", 1
                    )
                )
            else:
                parts.append(col)
        else:
            parts.append(f"{prefix}{col}")
    return ",\n    ".join(parts)


_COMPANY_SELECT_COLS = _select_cols()


def upsert_companies(rows: list[dict[str, Any]]) -> dict[str, int]:
    imported = 0
    updated = 0
    with managed_db() as db:
        with db:
            with db.cursor() as cur:
                for row in rows:
                    cur.execute(
                        """
                        INSERT INTO companies (
                            company_name,
                            language,
                            country,
                            postcode,
                            city,
                            street,
                            house_no,
                            web,
                            updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                        ON CONFLICT (company_name) DO UPDATE SET
                            language   = EXCLUDED.language,
                            country    = EXCLUDED.country,
                            postcode   = EXCLUDED.postcode,
                            city       = EXCLUDED.city,
                            street     = EXCLUDED.street,
                            house_no   = EXCLUDED.house_no,
                            web        = EXCLUDED.web,
                            updated_at = NOW()
                        RETURNING (xmax = 0) AS inserted;
                        """,
                        (
                            row["company_name"],
                            row.get("language"),
                            row.get("country"),
                            row.get("postcode"),
                            row.get("city"),
                            row.get("street"),
                            row.get("house_no"),
                            row.get("web"),
                        ),
                    )
                    res = cur.fetchone()
                    if res and res["inserted"]:
                        imported += 1
                    else:
                        updated += 1
    return {
        "imported": imported,
        "updated": updated,
        "total_rows": imported + updated,
    }


def get_all_companies(status: int | None = None) -> list[dict[str, Any]]:
    with managed_db() as db:
        with db.cursor() as cur:
            if status is not None:
                cur.execute(
                    f"SELECT {_COMPANY_SELECT_COLS} FROM companies WHERE status = %s ORDER BY id",
                    (status,),
                )
            else:
                cur.execute(f"SELECT {_COMPANY_SELECT_COLS} FROM companies ORDER BY id")
            rows = cur.fetchall()
    return [dict(row) for row in rows]


def get_company(company_name: str) -> dict[str, Any] | None:
    with managed_db() as db:
        with db.cursor() as cur:
            cur.execute(
                f"SELECT {_COMPANY_SELECT_COLS} FROM companies WHERE company_name = %s",
                (company_name,),
            )
            row = cur.fetchone()
    return dict(row) if row else None


def get_companies_for_enrichment(
    company_name: str | None = None,
    status: int | str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []

    if company_name:
        clauses.append("company_name = %s")
        params.append(company_name)
    elif status == "null":
        clauses.append("status IS NULL")
    elif status is not None:
        clauses.append("status = %s")
        params.append(int(status))
    else:
        clauses.append("(status IS NULL OR status <> %s)")
        params.append(int(CompanyStatus.OK))

    sql = f"SELECT {_COMPANY_SELECT_COLS} FROM companies"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(int(limit))

    with managed_db() as db:
        with db.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
    return [dict(row) for row in rows]


def update_company_status(
    company_id: int,
    status: CompanyStatus | int,
    impressum_url: str | None = None,
) -> None:
    with managed_db() as db:
        with db:
            with db.cursor() as cur:
                if impressum_url is not None:
                    cur.execute(
                        """
                        UPDATE companies
                        SET status = %s,
                            impressum_url = %s,
                            updated_at = NOW()
                        WHERE id = %s;
                        """,
                        (int(status), impressum_url, company_id),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE companies
                        SET status = %s,
                            updated_at = NOW()
                        WHERE id = %s;
                        """,
                        (int(status), company_id),
                    )


def update_company_enrichment(
    company_id: int,
    status: CompanyStatus | int,
    impressum_url: str | None,
    legal_name: str | None,
    postal_address: str | None,
    handelsregister: str | None,
    vat_number: str | None,
    phone: str | None,
    email: str | None,
    responsible_person: str | None,
    raw_json: dict[str, Any] | None,
) -> None:
    with managed_db() as db:
        with db:
            with db.cursor() as cur:
                cur.execute(
                    """
                    UPDATE companies
                    SET status = %s,
                        impressum_url = %s,
                        legal_name = %s,
                        postal_address = %s,
                        handelsregister = %s,
                        vat_number = %s,
                        phone = %s,
                        email = %s,
                        responsible_person = %s,
                        raw_json = %s,
                        updated_at = NOW()
                    WHERE id = %s;
                    """,
                    (
                        int(status),
                        impressum_url,
                        legal_name,
                        postal_address,
                        handelsregister,
                        vat_number,
                        phone,
                        email,
                        responsible_person,
                        Json(raw_json) if raw_json is not None else None,
                        company_id,
                    ),
                )


def get_companies_without_video(
    company_name: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return companies that do not yet have a non-empty video_url in videos."""
    clauses = ["(v.company_name IS NULL OR COALESCE(TRIM(v.video_url), '') = '')"]
    params: list[Any] = []
    if company_name:
        clauses.append("c.company_name = %s")
        params.append(company_name)

    sql = (
        f"SELECT {_select_cols('c')}\n"
        "FROM companies c\n"
        "LEFT JOIN videos v ON v.company_name = c.company_name\n"
        "WHERE " + " AND ".join(clauses) + "\n"
        "ORDER BY c.id"
    )
    if limit is not None:
        sql += "\nLIMIT %s"
        params.append(int(limit))

    with managed_db() as db:
        with db.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
    return [dict(row) for row in rows]


def update_company_address_fields(
    company_id: int,
    postcode: str | None = None,
    city: str | None = None,
    street: str | None = None,
    house_no: str | None = None,
    status: CompanyStatus | int | None = None,
) -> None:
    """Fill missing address columns on a company without overwriting existing values."""
    with managed_db() as db:
        with db:
            with db.cursor() as cur:
                cur.execute(
                    """
                    UPDATE companies
                    SET postcode   = COALESCE(NULLIF(TRIM(postcode), ''), %s),
                        city       = COALESCE(NULLIF(TRIM(city), ''), %s),
                        street     = COALESCE(NULLIF(TRIM(street), ''), %s),
                        house_no   = COALESCE(NULLIF(TRIM(house_no), ''), %s),
                        status     = COALESCE(%s, status),
                        updated_at = NOW()
                    WHERE id = %s;
                    """,
                    (
                        postcode,
                        city,
                        street,
                        house_no,
                        int(status) if status is not None else None,
                        company_id,
                    ),
                )


def get_companies_for_video_links(
    company_name: str | None = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    clauses = ["COALESCE(TRIM(v.video_url), '') <> ''"]
    params: list[Any] = []
    if not force:
        clauses.append("c.link_token IS NULL")
    if company_name:
        clauses.append("c.company_name = %s")
        params.append(company_name)

    sql = (
        "SELECT c.id, c.company_name, c.link_token\n"
        "FROM companies c\n"
        "JOIN videos v ON v.company_name = c.company_name\n"
        "WHERE " + " AND ".join(clauses) + "\n"
        "ORDER BY c.id"
    )
    with managed_db() as db:
        with db.cursor() as cur:
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
    return [dict(row) for row in rows]


def set_company_link_token(company_id: int, token: str) -> None:
    with managed_db() as db:
        with db:
            with db.cursor() as cur:
                cur.execute(
                    """
                    UPDATE companies
                    SET link_token = %s,
                        updated_at = NOW()
                    WHERE id = %s;
                    """,
                    (token, company_id),
                )


def get_watch_target_by_token(token: str) -> dict[str, Any] | None:
    with managed_db() as db:
        with db.cursor() as cur:
            cur.execute(
                """
                SELECT c.company_name,
                       COALESCE(NULLIF(TRIM(v.processed_video_url), ''), v.video_url) AS video_url
                FROM companies c
                JOIN videos v ON v.company_name = c.company_name
                WHERE c.link_token = %s;
                """,
                (token,),
            )
            row = cur.fetchone()
    return dict(row) if row else None


def record_video_opened(token: str, seconds: int) -> bool:
    with managed_db() as db:
        with db:
            with db.cursor() as cur:
                cur.execute(
                    """
                    UPDATE companies
                    SET video_opened = GREATEST(video_opened, %s),
                        updated_at = NOW()
                    WHERE link_token = %s;
                    """,
                    (seconds, token),
                )
                return cur.rowcount > 0
