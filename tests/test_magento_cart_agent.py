from __future__ import annotations

import asyncio
import concurrent.futures
import json
import shutil
import tempfile
from pathlib import Path

import pytest

import magento_cart_agent as agent_mod


def test_normalize_url_bare_domain_and_scheme() -> None:
    assert agent_mod.normalize_url("rupp-onlineshop.de") == "https://rupp-onlineshop.de"
    assert agent_mod.normalize_url("  samenfest.de/shop  ") == "https://samenfest.de/shop"
    assert agent_mod.normalize_url("https://example.de") == "https://example.de"
    assert agent_mod.normalize_url("http://example.de/cart") == "http://example.de/cart"


def test_load_urls_ignores_blanks_and_comments(tmp_path: Path) -> None:
    urls_file = tmp_path / "urls.txt"
    urls_file.write_text(
        "\n# comment line\n  # indented comment\nrupp-onlineshop.de\n\nhttps://samenfest.de/de/\n",
        encoding="utf-8",
    )
    assert agent_mod.load_urls(urls_file) == [
        "https://rupp-onlineshop.de",
        "https://samenfest.de/de/",
    ]


def test_hosts_match_subdomains_and_blocks_cross_domain() -> None:
    assert agent_mod.hosts_match("https://www.rupp-onlineshop.de/checkout/", "https://rupp-onlineshop.de")
    assert agent_mod.hosts_match("https://shop.example.de/cart", "https://www.example.de")
    assert agent_mod.hosts_match("https://checkout.shop.co.uk/onepage", "https://www.shop.co.uk")
    assert not agent_mod.hosts_match("https://samenfest.de/checkout/", "https://rupp-onlineshop.de")
    assert not agent_mod.hosts_match("about:blank", "https://rupp-onlineshop.de")
    assert not agent_mod.hosts_match("chrome://newtab/", "https://rupp-onlineshop.de")


def test_parse_proxy_with_and_without_auth() -> None:
    assert agent_mod.parse_proxy(None) is None
    assert agent_mod.parse_proxy("http://proxy.local:8080") == {"server": "http://proxy.local:8080"}
    assert agent_mod.parse_proxy("socks5://alice:p%40ss@10.0.0.2:1080") == {
        "server": "socks5://10.0.0.2:1080",
        "username": "alice",
        "password": "p@ss",
    }


def test_load_cookies_file_list_and_storage_state(tmp_path: Path) -> None:
    list_file = tmp_path / "cookies_list.json"
    list_file.write_text(json.dumps([{"name": "a", "value": "1", "domain": ".example.de", "path": "/"}]), encoding="utf-8")
    assert len(agent_mod.load_cookies_file(list_file)) == 1

    state_file = tmp_path / "storage_state.json"
    state_file.write_text(json.dumps({"cookies": [{"name": "b", "value": "2"}]}), encoding="utf-8")
    assert agent_mod.load_cookies_file(state_file) == [{"name": "b", "value": "2"}]


def test_normalize_magento_cart_found_and_empty() -> None:
    empty = agent_mod.normalize_magento_cart({"found": False}, page_url="https://shop.de")
    assert empty == {
        "in_cart": False,
        "found": False,
        "summary_count": 0,
        "items_count": 0,
        "subtotal": None,
        "skus": [],
        "page_url": "https://shop.de",
    }

    populated = agent_mod.normalize_magento_cart(
        {
            "found": True,
            "cart": {
                "summary_count": 2,
                "subtotalAmount": "39.98",
                "items": [
                    {"product_sku": "SKU-100", "qty": 1},
                    {"sku": "SKU-200", "qty": 1},
                ],
            },
        },
        page_url="https://shop.de/checkout/",
    )
    assert populated["in_cart"] is True
    assert populated["found"] is True
    assert populated["summary_count"] == 2
    assert populated["items_count"] == 2
    assert populated["subtotal"] == 39.98
    assert populated["skus"] == ["SKU-100", "SKU-200"]


def test_normalize_magento_cart_items_only_still_counts_in_cart() -> None:
    res = agent_mod.normalize_magento_cart(
        {"found": True, "cart": {"summary_count": 0, "subtotal": "<span class='price'>12,50 €</span>", "items": [{"sku": "A1"}]}},
    )
    assert res["in_cart"] is True
    assert res["items_count"] == 1
    assert res["subtotal"] == "12,50 €"
    assert res["skus"] == ["A1"]


def test_evaluate_outcome_does_not_trust_agent_self_report() -> None:
    cart = agent_mod.normalize_magento_cart({"found": True, "cart": {"summary_count": 0, "items": []}})
    inspection = {
        "platform": "magento",
        "platform_markers": ["localStorage:mage-cache-storage"],
        "cloudflare_blocking_markers": [],
        "cloudflare_markers": [],
    }
    verdict = agent_mod.evaluate_run_outcome(
        cart=cart,
        inspection=inspection,
        agent_status="completed",
        agent_final_result="Cart verified: true, added item successfully!",
        agent_error=None,
    )
    assert verdict["status"] == "cart_not_verified"
    assert verdict["platform"] == "magento"
    assert verdict["cloudflare"] is False


def test_evaluate_outcome_cloudflare_blocked() -> None:
    cart = agent_mod.normalize_magento_cart({"found": False})
    inspection = {
        "platform": "unknown",
        "platform_markers": [],
        "cloudflare_blocking_markers": ["title:Just a moment...", "dom:#challenge-running"],
        "cloudflare_markers": ["title:Just a moment...", "dom:#challenge-running", "cookie:__cf_bm"],
    }
    verdict = agent_mod.evaluate_run_outcome(
        cart=cart,
        inspection=inspection,
        agent_status="completed",
        agent_final_result="Blocked by Cloudflare (Just a moment...)",
        agent_error=None,
    )
    assert verdict["status"] == "blocked_cloudflare"
    assert verdict["cloudflare"] is True
    assert "title:Just a moment..." in verdict["cloudflare_markers"]


def test_evaluate_outcome_non_magento_platform_mismatch() -> None:
    cart = agent_mod.normalize_magento_cart({"found": False})
    inspection = {
        "platform": "shopify",
        "platform_markers": ["global:window.Shopify", "html:shopify-assets"],
        "cloudflare_blocking_markers": [],
        "cloudflare_markers": ["cookie:__cf_bm"],
    }
    verdict = agent_mod.evaluate_run_outcome(
        cart=cart,
        inspection=inspection,
        agent_status="completed",
        agent_final_result=(
            "Platform: shopify\n"
            "Cloudflare: none (title normal, no #challenge-form / #challenge-running / "
            'no "Just a moment..." title; no 403)\n'
            "Cart verified: false — not Magento, no mage-cache-storage."
        ),
        agent_error=None,
    )
    assert verdict["status"] == "platform_mismatch"
    assert verdict["platform"] == "shopify"
    assert verdict["cloudflare"] is False
    assert "agent_report:cloudflare_block" not in verdict["cloudflare_markers"]


def test_agent_reported_cloudflare_block_distinguishes_none_vs_blocked() -> None:
    assert agent_mod.agent_reported_cloudflare_block("Cloudflare: none (no #challenge-form, no 403)") is False
    assert agent_mod.agent_reported_cloudflare_block('{"cloudflare": "none", "note": "no Just a moment"}') is False
    assert agent_mod.agent_reported_cloudflare_block("Blocked by Cloudflare (Just a moment...)") is True
    assert agent_mod.agent_reported_cloudflare_block("Cloudflare: blocked (title: Just a moment...)") is True


def test_evaluate_outcome_verified_magento_cart_behind_cloudflare_cdn() -> None:
    cart = agent_mod.normalize_magento_cart(
        {"found": True, "cart": {"summary_count": 1, "subtotalAmount": 25.0, "items": [{"sku": "M-1"}]}}
    )
    inspection = {
        "platform": "magento",
        "platform_markers": ["localStorage:mage-cache-storage"],
        "cloudflare_blocking_markers": [],
        "cloudflare_markers": ["cookie:__cf_bm"],
    }
    verdict = agent_mod.evaluate_run_outcome(
        cart=cart,
        inspection=inspection,
        agent_status="completed",
        agent_final_result="Platform: magento. Cart verified: true.",
        agent_error=None,
    )
    assert verdict["status"] == "success"
    assert verdict["platform"] == "magento"
    assert verdict["cloudflare"] is False


def test_infer_platform_ignores_negated_magento() -> None:
    assert agent_mod.infer_platform_from_text("This is a non-Magento site running Shopify.") == "shopify"
    assert agent_mod.infer_platform_from_text("Site is not Magento; detected Shopware 6.") == "shopware"


def test_resolve_llm_uses_pydantic_ai_deepseek_string(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-123")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert agent_mod.resolve_llm("auto", None, None) == "deepseek:deepseek-flash"
    assert agent_mod.resolve_llm("deepseek", "deepseek-v4-pro", None) == "deepseek:deepseek-v4-pro"


def test_parse_args_loads_env_file_before_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAGENTO_MAX_STEPS", raising=False)
    monkeypatch.delenv("MAGENTO_OUTPUT", raising=False)
    env_file = tmp_path / "custom.env"
    env_file.write_text("MAGENTO_MAX_STEPS=42\nMAGENTO_OUTPUT=custom_out.json\n", encoding="utf-8")

    args = agent_mod.parse_args(["--env-file", str(env_file)])
    assert args.max_steps == 42
    assert args.output == "custom_out.json"


def test_build_tools_registers_verify_magento_cart() -> None:
    tools = agent_mod.build_tools()
    names = [t.name for t in tools.functions]
    assert "verify_magento_cart" in names


def test_cdp_bridge_cart_scoping_and_screenshot(tmp_path: Path) -> None:
    from playwright.async_api import async_playwright

    async def _run() -> None:
        port = agent_mod.find_free_port()
        cdp_url = f"http://127.0.0.1:{port}"
        profile_dir = tempfile.mkdtemp(prefix="test_cdp_bridge_")
        pw = await async_playwright().start()
        context = None
        try:
            context = await agent_mod.launch_persistent_chromium(
                pw,
                profile_dir,
                {
                    "headless": True,
                    "args": [f"--remote-debugging-port={port}", "--remote-allow-origins=*"],
                },
            )
            await agent_mod.wait_for_cdp_ready(cdp_url, timeout=15.0)

            async def _serve_shop_a(route):
                await route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<html><head><title>Shop A Checkout</title></head><body><h1>Shipping Address</h1><script type='text/x-magento-init'>{}</script></body></html>",
                )

            async def _serve_shop_b(route):
                await route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<html><head><title>Shop B</title></head><body><script>window.Shopify = {shop: 'b'};</script></body></html>",
                )

            await context.route("https://shop-a.example/**", _serve_shop_a)
            await context.route("https://shop-b.example/**", _serve_shop_b)

            page_a = context.pages[0] if context.pages else await context.new_page()
            await page_a.goto("https://shop-a.example/checkout/")
            await page_a.evaluate(
                """() => {
                    localStorage.setItem('mage-cache-storage', JSON.stringify({
                        cart: { summary_count: 1, subtotalAmount: 49.5, items: [{ product_sku: 'MAG-001' }] }
                    }));
                }"""
            )

            page_b = await context.new_page()
            await page_b.goto("https://shop-b.example/")

            cart_a = await agent_mod.read_magento_cart_over_cdp(cdp_url, "https://shop-a.example")
            assert cart_a["in_cart"] is True
            assert cart_a["summary_count"] == 1
            assert cart_a["subtotal"] == 49.5
            assert cart_a["skus"] == ["MAG-001"]

            cart_b = await agent_mod.read_magento_cart_over_cdp(cdp_url, "https://shop-b.example")
            assert cart_b["in_cart"] is False
            assert cart_b["found"] is False

            insp_a = await agent_mod.inspect_site_over_cdp(cdp_url, "https://shop-a.example")
            assert insp_a["platform"] == "magento"
            insp_b = await agent_mod.inspect_site_over_cdp(cdp_url, "https://shop-b.example")
            assert insp_b["platform"] == "shopify"

            shot = await agent_mod.capture_checkout_screenshot(cdp_url, "https://shop-a.example", tmp_path, 1)
            assert shot is not None
            shot_path = Path(shot)
            assert shot_path.is_file()
            assert shot_path.name == "01_shop-a.example.png"
            assert shot_path.stat().st_size > 100

            await agent_mod.close_domain_tabs_over_cdp(cdp_url, "https://shop-a.example")
            assert not any(agent_mod.hosts_match(p.url, "https://shop-a.example") for p in context.pages)
        finally:
            if context is not None:
                await context.close()
            await pw.stop()
            shutil.rmtree(profile_dir, ignore_errors=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, _run()).result()
