from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import address_entry as ae
import capture_address_video as cav
from storage import companies as companies_store
from storage.companies import CompanyStatus


def _run_coro(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def test_extract_missing_address_fields_never_overwrites_existing() -> None:
    company = {
        "postcode": "10115",
        "city": "",
        "street": "Existing Str.",
        "house_no": None,
        "raw_json": {
            "postal_address": {
                "postcode": "99999",
                "city": "Berlin",
                "street": "Parsed Str. 42",
                "house_no": None,
            }
        },
    }
    resolved = cav.extract_missing_address_fields(company)
    assert resolved == {
        "postcode": "10115",
        "city": "Berlin",
        "street": "Existing Str.",
        "house_no": "42",
    }


def test_ensure_company_address_uses_db_when_complete() -> None:
    company = {
        "id": 1,
        "company_name": "ACME GmbH",
        "postcode": "10115",
        "city": "Berlin",
        "street": "Friedrichstraße",
        "house_no": "12",
    }
    addr, source, status = _run_coro(cav.ensure_company_address(company))
    assert addr == ae.AddressData(postcode="10115", city="Berlin", street="Friedrichstraße", house_no="12")
    assert source == "DB"
    assert status == CompanyStatus.OK


def test_ensure_company_address_impressum_fallback_and_incomplete_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    updates: list[dict[str, Any]] = []
    monkeypatch.setattr(cav.enrich_companies, "enrich_company", lambda c: CompanyStatus.OK)
    monkeypatch.setattr(
        cav,
        "get_company",
        lambda name: {
            "id": 7,
            "company_name": name,
            "postcode": None,
            "city": None,
            "street": None,
            "house_no": None,
            "raw_json": {
                "postal_address": {
                    "postcode": "20095",
                    "city": "Hamburg",
                    "street": "Mönckebergstraße 5",
                    "house_no": None,
                }
            },
        },
    )
    monkeypatch.setattr(cav, "update_company_address_fields", lambda cid, **kw: updates.append({"id": cid, **kw}))

    addr, source, status = _run_coro(
        cav.ensure_company_address(
            {"id": 7, "company_name": "Hanse Shop", "postcode": "20095", "city": "", "street": "", "house_no": ""}
        )
    )
    assert addr == ae.AddressData(postcode="20095", city="Hamburg", street="Mönckebergstraße", house_no="5")
    assert source == "Impressum"
    assert status == CompanyStatus.OK
    assert updates[-1]["status"] == CompanyStatus.OK

    # Incomplete after fallback -> marked ADDRESS_INCOMPLETE and returns None
    monkeypatch.setattr(
        cav,
        "get_company",
        lambda name: {
            "id": 8,
            "company_name": name,
            "postcode": "20095",
            "city": "Hamburg",
            "street": "",
            "house_no": "",
            "raw_json": {"postal_address": {"postcode": "20095", "city": "Hamburg"}},
        },
    )
    addr2, source2, status2 = _run_coro(
        cav.ensure_company_address(
            {"id": 8, "company_name": "Incomplete GmbH", "postcode": "", "city": "", "street": "", "house_no": ""}
        )
    )
    assert addr2 is None
    assert source2 == "Impressum"
    assert status2 == CompanyStatus.ADDRESS_INCOMPLETE
    assert updates[-1]["status"] == CompanyStatus.ADDRESS_INCOMPLETE


def test_validate_extension_dir_and_launch_kwargs(tmp_path: Path) -> None:
    extracted = Path(__file__).resolve().parent.parent / "extensions" / "qwfv-integration-chrome-extension-1.0.0"
    if extracted.is_dir():
        manifest = cav.validate_extension_dir(extracted)
        assert manifest["manifest_version"] == 3
        assert "content_scripts" in manifest

    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    (ext_dir / "manifest.json").write_text(json.dumps({"manifest_version": 3, "name": "test"}), encoding="utf-8")
    assert cav.validate_extension_dir(ext_dir)["name"] == "test"

    kwargs = cav.build_persistent_launch_kwargs(extension_dir=ext_dir, cdp_port=9222, width=1280, height=720)
    assert kwargs["headless"] is False
    assert "channel" not in kwargs
    assert f"--disable-extensions-except={ext_dir.resolve()}" in kwargs["args"]
    assert f"--load-extension={ext_dir.resolve()}" in kwargs["args"]


def test_verify_extension_loaded_worker_and_content_script(tmp_path: Path) -> None:
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    profile_dir = tmp_path / "profile"
    (profile_dir / "Default").mkdir(parents=True)
    (profile_dir / "Default" / "Preferences").write_text(
        json.dumps({"extensions": {"settings": {"abcdefghijklmnop": {"path": str(ext_dir.resolve())}}}}),
        encoding="utf-8",
    )

    fake_ctx_worker = SimpleNamespace(service_workers=[SimpleNamespace(url="chrome-extension://xyz123/sw.js")])
    ext_id = _run_coro(
        cav.verify_extension_loaded(
            fake_ctx_worker,
            ext_dir,
            profile_dir,
            {"manifest_version": 3, "background": {"service_worker": "sw.js"}},
        )
    )
    assert ext_id == "xyz123"

    fake_ctx_content = SimpleNamespace(service_workers=[])
    ext_id_2 = _run_coro(
        cav.verify_extension_loaded(
            fake_ctx_content,
            ext_dir,
            profile_dir,
            {"manifest_version": 3, "content_scripts": [{"js": ["content.bundle.js"]}]},
        )
    )
    assert ext_id_2 == "abcdefghijklmnop"


def test_storage_companies_without_video_and_address_update_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[tuple[str, tuple[Any, ...]]] = []

    class FakeCursor:
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            executed.append((sql, params))

        def fetchall(self) -> list[dict[str, Any]]:
            return [{"id": 1, "company_name": "ACME"}]

        def __enter__(self) -> FakeCursor:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    class FakeConn:
        def cursor(self) -> FakeCursor:
            return FakeCursor()

        def __enter__(self) -> FakeConn:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    from contextlib import contextmanager

    @contextmanager
    def fake_managed_db():
        yield FakeConn()

    monkeypatch.setattr(companies_store, "managed_db", fake_managed_db)

    rows = companies_store.get_companies_without_video(company_name="ACME", limit=5)
    assert rows == [{"id": 1, "company_name": "ACME"}]
    sql_sel, params_sel = executed[-1]
    assert "LEFT JOIN videos v ON v.company_name = c.company_name" in sql_sel
    assert "c.company_name = %s" in sql_sel
    assert "LIMIT %s" in sql_sel
    assert params_sel == ("ACME", 5)

    companies_store.update_company_address_fields(
        1, postcode="10115", city="Berlin", street="Hauptstr.", house_no="1", status=CompanyStatus.OK
    )
    sql_upd, params_upd = executed[-1]
    assert "COALESCE(NULLIF(TRIM(postcode), ''), %s)" in sql_upd
    assert params_upd == ("10115", "Berlin", "Hauptstr.", "1", int(CompanyStatus.OK), 1)


def test_process_company_happy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_navigate(**kwargs: Any):
        return SimpleNamespace(), None

    async def fake_record(page: Any, address: Any, video_path: Path, **kwargs: Any) -> ae.AddressEntryResult:
        video_path.parent.mkdir(parents=True, exist_ok=True)
        video_path.write_bytes(b"webm")
        return ae.AddressEntryResult(
            country="Deutschland",
            city_autofilled=True,
            city_suggested=False,
            street_suggested=True,
            house_no_appended=True,
            separate_house_no_field=False,
        )

    db_updates: list[dict[str, Any]] = []
    monkeypatch.setattr(cav, "navigate_to_checkout_form", fake_navigate)
    monkeypatch.setattr(cav, "record_address_entry_on_page", fake_record)
    monkeypatch.setattr(cav.video_client, "UploadVideo", lambda srv, p, name: f"{srv}/media/acme.webm")
    monkeypatch.setattr(cav, "update_company_address_fields", lambda cid, **kw: db_updates.append({"id": cid, **kw}))

    args = argparse.Namespace(
        video_dir=str(tmp_path / "video"),
        width=1280,
        height=720,
        suggestion_selector=None,
        server="http://localhost:8000",
        max_steps=15,
        timeout=60.0,
    )
    company = {
        "id": 10,
        "company_name": "ACME GmbH",
        "web": "https://acme.de",
        "postcode": "10115",
        "city": "Berlin",
        "street": "Friedrichstraße",
        "house_no": "12",
    }
    res = _run_coro(
        cav.process_company(
            company,
            context=SimpleNamespace(),
            cdp_url="http://127.0.0.1:9222",
            llm="deepseek:deepseek-flash",
            bu_browser=SimpleNamespace(),
            tools=SimpleNamespace(),
            http_cf_markers=[],
            args=args,
        )
    )
    assert res["status"] == "ok"
    assert res["video_url"] == "http://localhost:8000/media/acme.webm"
    assert res["address_source"] == "DB"
    assert res["city_autofilled"] is True
    assert res["street_suggested"] is True
    assert db_updates[-1]["status"] == CompanyStatus.OK


def test_resolve_host_db_env_maps_docker_host_on_local_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_HOST", "db")
    monkeypatch.setenv("DB_PORT", "5432")
    monkeypatch.setenv("DB_HOST_PORT", "5433")
    monkeypatch.setattr(cav.socket, "getaddrinfo", lambda *a, **kw: (_ for _ in ()).throw(OSError("unknown host")))

    cav.resolve_host_db_env()
    assert cav.os.environ["DB_HOST"] == "127.0.0.1"
    assert cav.os.environ["DB_PORT"] == "5433"

    cav.resolve_host_db_env(db_host="10.0.0.5", db_port=5434)
    assert cav.os.environ["DB_HOST"] == "10.0.0.5"
    assert cav.os.environ["DB_PORT"] == "5434"
