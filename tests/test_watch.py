from __future__ import annotations

import hashlib
import hmac
import json

import pytest

import make_video_links
import routes.watch as watch_routes
import web_service


class FakeWatchStore:
    def __init__(self) -> None:
        self.companies: dict[int, dict] = {}
        self.videos: dict[str, str] = {}

    def add_company(self, company_id: int, company_name: str, video_url: str | None = None) -> None:
        self.companies[company_id] = {
            "id": company_id,
            "company_name": company_name,
            "link_token": None,
            "video_opened": 0,
        }
        if video_url is not None:
            self.videos[company_name] = video_url

    def get_companies_for_video_links(
        self,
        company_name: str | None = None,
        force: bool = False,
    ) -> list[dict]:
        rows: list[dict] = []
        for company in sorted(self.companies.values(), key=lambda c: c["id"]):
            url = self.videos.get(company["company_name"])
            if not url or not url.strip():
                continue
            if not force and company["link_token"] is not None:
                continue
            if company_name and company["company_name"] != company_name:
                continue
            rows.append(
                {
                    "id": company["id"],
                    "company_name": company["company_name"],
                    "link_token": company["link_token"],
                }
            )
        return rows

    def set_company_link_token(self, company_id: int, token: str) -> None:
        self.companies[company_id]["link_token"] = token

    def get_watch_target_by_token(self, token: str) -> dict | None:
        for company in self.companies.values():
            if company["link_token"] == token:
                video_url = self.videos.get(company["company_name"])
                if video_url:
                    return {
                        "company_name": company["company_name"],
                        "video_url": video_url,
                    }
        return None

    def record_video_opened(self, token: str, seconds: int) -> bool:
        for company in self.companies.values():
            if company["link_token"] == token:
                company["video_opened"] = max(company["video_opened"], seconds)
                return True
        return False


def test_compute_link_token_uses_keyed_hmac():
    secret = "test-secret-key"
    token = make_video_links.compute_link_token(123, secret)
    expected = hmac.new(secret.encode("utf-8"), b"123", hashlib.sha256).hexdigest()
    plain_sha = hashlib.sha256(b"123").hexdigest()
    other_secret_token = make_video_links.compute_link_token(123, "different-secret")
    neighbour_token = make_video_links.compute_link_token(124, secret)

    assert token == expected
    assert len(token) == 64
    assert token != plain_sha
    assert token != other_secret_token
    assert token != neighbour_token


def test_generate_video_links_idempotent_and_force(monkeypatch: pytest.MonkeyPatch):
    store = FakeWatchStore()
    store.add_company(1, "Acme GmbH", "http://localhost:8000/media/Acme_GmbH.webm")
    store.add_company(2, "Beta AG", "http://localhost:8000/media/Beta_AG.mp4")
    store.add_company(3, "NoVideo LLC", None)

    monkeypatch.setattr(make_video_links, "get_companies_for_video_links", store.get_companies_for_video_links)
    monkeypatch.setattr(make_video_links, "set_company_link_token", store.set_company_link_token)
    monkeypatch.setenv("VIDEO_LINK_SECRET", "secret-one")
    monkeypatch.setenv("VIDEO_BASE_URL", "http://example.test:8000/")

    first = make_video_links.generate_video_links()
    assert len(first) == 2
    assert first[0].startswith("http://example.test:8000/watch?id=")
    assert store.companies[1]["link_token"] is not None
    assert store.companies[2]["link_token"] is not None
    assert store.companies[3]["link_token"] is None

    second = make_video_links.generate_video_links()
    assert second == []

    only_beta = make_video_links.generate_video_links(company_name="Beta AG", force=True)
    assert len(only_beta) == 1
    assert only_beta[0].endswith(store.companies[2]["link_token"])

    old_token_1 = store.companies[1]["link_token"]
    monkeypatch.setenv("VIDEO_LINK_SECRET", "secret-two")
    rotated = make_video_links.generate_video_links(force=True)
    assert len(rotated) == 2
    assert store.companies[1]["link_token"] != old_token_1


def test_make_video_links_cli_requires_secret(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    monkeypatch.delenv("VIDEO_LINK_SECRET", raising=False)
    monkeypatch.setattr(make_video_links, "load_dotenv", lambda: None)
    code = make_video_links.main([])
    assert code == 1
    assert "VIDEO_LINK_SECRET" in capsys.readouterr().err


def test_watch_route_and_player_html(monkeypatch: pytest.MonkeyPatch):
    store = FakeWatchStore()
    store.add_company(123456, "Acme GmbH", "http://localhost:8000/media/Acme_GmbH.webm")
    store.add_company(2, "Beta AG", "http://localhost:8000/media/Beta_AG.mp4")

    monkeypatch.setattr(make_video_links, "get_companies_for_video_links", store.get_companies_for_video_links)
    monkeypatch.setattr(make_video_links, "set_company_link_token", store.set_company_link_token)
    monkeypatch.setattr(watch_routes, "get_watch_target_by_token", store.get_watch_target_by_token)
    monkeypatch.setattr(watch_routes, "record_video_opened", store.record_video_opened)

    make_video_links.generate_video_links(secret="watch-secret")
    token_webm = store.companies[123456]["link_token"]
    token_mp4 = store.companies[2]["link_token"]

    client = web_service.app.test_client()

    assert client.get("/watch").status_code == 400
    assert client.get("/watch?id=").status_code == 400
    assert client.get("/watch?id=%20%20").status_code == 400

    unknown_resp = client.get("/watch?id=nonexistent-token")
    assert unknown_resp.status_code == 404
    assert unknown_resp.get_json()["error"] == "link invalid or unknown"

    resp_webm = client.get(f"/watch?id={token_webm}")
    assert resp_webm.status_code == 200
    html = resp_webm.get_data(as_text=True)
    assert '<video id="player" width="640" height="360" controls>' in html
    assert '<source src="http://localhost:8000/media/Acme_GmbH.webm" type="video/webm">' in html
    assert "Acme GmbH" in html
    assert "123456" not in html
    assert '<div id="endscreen" hidden>' in html
    assert "Try our Demo Shop" in html
    assert "https://demo.magento.qaddress.com" in html
    assert "sendBeacon" in html
    assert "pagehide" in html
    assert "seeking" in html
    assert "waiting" in html

    resp_mp4 = client.get(f"/watch?id={token_mp4}")
    assert resp_mp4.status_code == 200
    assert 'type="video/mp4"' in resp_mp4.get_data(as_text=True)


def test_watch_progress_threshold_greatest_and_validation(monkeypatch: pytest.MonkeyPatch):
    store = FakeWatchStore()
    store.add_company(10, "Acme GmbH", "http://localhost:8000/media/Acme_GmbH.webm")

    monkeypatch.setattr(make_video_links, "get_companies_for_video_links", store.get_companies_for_video_links)
    monkeypatch.setattr(make_video_links, "set_company_link_token", store.set_company_link_token)
    monkeypatch.setattr(watch_routes, "get_watch_target_by_token", store.get_watch_target_by_token)
    monkeypatch.setattr(watch_routes, "record_video_opened", store.record_video_opened)

    make_video_links.generate_video_links(secret="progress-secret")
    token = store.companies[10]["link_token"]
    client = web_service.app.test_client()

    r_short = client.post("/watch_progress", json={"token": token, "seconds": 5})
    assert r_short.status_code == 200
    assert store.companies[10]["video_opened"] == 0

    r_just_over = client.post("/watch_progress", json={"token": token, "seconds": 5.2})
    assert r_just_over.status_code == 200
    assert store.companies[10]["video_opened"] == 6

    r_longer = client.post(
        "/watch_progress",
        data=json.dumps({"token": token, "seconds": 18.4}),
        content_type="text/plain;charset=UTF-8",
    )
    assert r_longer.status_code == 200
    assert store.companies[10]["video_opened"] == 18

    r_shorter = client.post("/watch_progress", json={"token": token, "seconds": 11.9})
    assert r_shorter.status_code == 200
    assert store.companies[10]["video_opened"] == 18

    r_huge = client.post("/watch_progress", json={"token": token, "seconds": 999999})
    assert r_huge.status_code == 200
    assert store.companies[10]["video_opened"] == 86400

    assert client.post("/watch_progress", json={"token": "unknown", "seconds": 10}).status_code == 404
    assert client.post("/watch_progress", json={"token": token, "seconds": -1}).status_code == 400
    assert client.post("/watch_progress", json={"token": token, "seconds": True}).status_code == 400
    assert client.post("/watch_progress", json={"token": token, "seconds": "10"}).status_code == 400
    assert client.post("/watch_progress", json={"seconds": 10}).status_code == 400
    assert client.post(
        "/watch_progress",
        data='{"token":"' + token + '","seconds":NaN}',
        content_type="application/json",
    ).status_code == 400


def test_get_watch_target_by_token_prefers_processed_video_url(monkeypatch: pytest.MonkeyPatch):
    captured: list[tuple[str, tuple]] = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params):
            captured.append((sql, params))

        def fetchone(self):
            return {
                "company_name": "Acme E-Commerce",
                "video_url": "http://localhost:8000/media/Acme_E-Commerce_zoomed.webm",
            }

    class FakeConn:
        def cursor(self):
            return FakeCursor()

    class FakeManagedDB:
        def __enter__(self):
            return FakeConn()

        def __exit__(self, *args):
            return False

    import storage.companies as company_storage

    monkeypatch.setattr(company_storage, "managed_db", FakeManagedDB)
    result = company_storage.get_watch_target_by_token("tok123")
    assert result == {
        "company_name": "Acme E-Commerce",
        "video_url": "http://localhost:8000/media/Acme_E-Commerce_zoomed.webm",
    }
    assert "COALESCE(NULLIF(TRIM(v.processed_video_url), ''), v.video_url)" in captured[0][0]
    assert captured[0][1] == ("tok123",)
