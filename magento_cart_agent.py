from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import socket
import tempfile
import time
import urllib.parse
import urllib.request
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

logger = logging.getLogger("magento_cart_agent")

_CURRENT_CDP_URL: str | None = None
_CURRENT_TARGET_URL: str | None = None

DEFAULT_MODEL_BY_PROVIDER: dict[str, str] = {
    "deepseek": "deepseek-flash",
    "openai": "gpt-4o",
    "anthropic": "claude-sonnet-4-5",
    "google": "gemini-2.5-flash",
}

CHECKOUT_URL_KEYWORDS: tuple[str, ...] = (
    "checkout",
    "onepage",
    "kasse",
    "cassa",
    "bestell",
    "order",
    "shipping",
    "versand",
)

_MULTI_PART_TLDS: frozenset[str] = frozenset(
    {
        "co.uk",
        "org.uk",
        "ac.uk",
        "com.au",
        "net.au",
        "org.au",
        "co.nz",
        "co.jp",
        "com.br",
        "com.mx",
        "com.tr",
        "com.pl",
        "co.at",
        "co.za",
        "co.in",
    }
)

BASE_DIR = Path(__file__).resolve().parent
JS_DIR = BASE_DIR / "js"
PROMPTS_DIR = BASE_DIR / "prompts"


def _load_asset(directory: Path, filename: str) -> str:
    return (directory / filename).read_text(encoding="utf-8")


DEFAULT_STEALTH_JS: str = _load_asset(JS_DIR, "stealth.js")
MAGENTO_CART_JS: str = _load_asset(JS_DIR, "magento_cart.js")
PAGE_INSPECT_JS: str = _load_asset(JS_DIR, "page_inspect.js")
CHECKOUT_READY_JS: str = _load_asset(JS_DIR, "checkout_ready.js")
TASK_PROMPT_TEMPLATE: str = _load_asset(PROMPTS_DIR, "task.txt")


def normalize_url(url: str) -> str:
    cleaned = url.strip()
    return cleaned if "://" in cleaned else "https://" + cleaned


def load_urls(path: str | Path) -> list[str]:
    with open(path, encoding="utf-8") as fh:
        return [normalize_url(line) for raw in fh if (line := raw.strip()) and not line.startswith("#")]


def extract_host(url_or_host: str) -> str:
    if not url_or_host:
        return ""
    candidate = url_or_host.strip()
    if "://" not in candidate:
        candidate = "https://" + candidate
    host = (urllib.parse.urlparse(candidate).hostname or "").lower().rstrip(".")
    return host.removeprefix("www.")


def registrable_domain(host: str) -> str:
    clean = host.lower().strip().rstrip(".").removeprefix("www.")
    parts = [p for p in clean.split(".") if p]
    if len(parts) <= 2:
        return clean
    last_two = ".".join(parts[-2:])
    if last_two in _MULTI_PART_TLDS and len(parts) >= 3:
        return ".".join(parts[-3:])
    return last_two


def hosts_match(page_url: str, target_url: str) -> bool:
    if not page_url or not target_url:
        return False
    if urllib.parse.urlparse(page_url).scheme not in ("http", "https"):
        return False
    page_host = extract_host(page_url)
    target_host = extract_host(target_url)
    if not page_host or not target_host:
        return False
    if page_host == target_host or page_host.endswith("." + target_host) or target_host.endswith("." + page_host):
        return True
    return registrable_domain(page_host) == registrable_domain(target_host)


def sanitize_domain_for_filename(url: str) -> str:
    host = extract_host(url) or "unknown"
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", host).strip("_") or "unknown"


def parse_proxy(proxy_url: str | None) -> dict[str, str] | None:
    if not proxy_url or not proxy_url.strip():
        return None
    raw = proxy_url.strip()
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urllib.parse.urlparse(raw)
    if not parsed.hostname:
        raise ValueError(f"Invalid proxy URL: {proxy_url!r}")
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname and not parsed.hostname.startswith("[") else parsed.hostname
    server = f"{parsed.scheme}://{host}" + (f":{parsed.port}" if parsed.port is not None else "")
    proxy: dict[str, str] = {"server": server}
    if parsed.username is not None:
        proxy["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password is not None:
        proxy["password"] = urllib.parse.unquote(parsed.password)
    return proxy


def load_cookies_file(path: str | Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return [c for c in data if isinstance(c, dict)]
    if isinstance(data, dict) and isinstance(data.get("cookies"), list):
        return [c for c in data["cookies"] if isinstance(c, dict)]
    raise ValueError(f"Cookies file {path} must contain a JSON list or {{\"cookies\": [...]}}")


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return int(sock.getsockname()[1])


async def wait_for_cdp_ready(cdp_url: str, timeout: float = 20.0) -> dict[str, Any]:
    version_url = f"{cdp_url.rstrip('/')}/json/version"
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None

    def _probe() -> dict[str, Any]:
        req = urllib.request.Request(version_url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} from {version_url}")
            return json.loads(resp.read().decode("utf-8"))

    while time.monotonic() < deadline:
        try:
            data = await asyncio.to_thread(_probe)
            if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
                return data
        except Exception as exc:
            last_err = exc
        await asyncio.sleep(0.2)

    raise TimeoutError(f"CDP endpoint {version_url} did not become ready within {timeout:.1f}s: {last_err}")


@contextlib.asynccontextmanager
async def connect_cdp(cdp_url: str) -> AsyncIterator[Any]:
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        cdp_browser = await pw.chromium.connect_over_cdp(cdp_url)
        try:
            yield cdp_browser
        finally:
            await cdp_browser.close()


def _matching_pages(cdp_browser: Any, target_url: str) -> list[Any]:
    matched: list[Any] = []
    for ctx in cdp_browser.contexts:
        for page in ctx.pages:
            with contextlib.suppress(Exception):
                if hosts_match(page.url, target_url):
                    matched.append(page)
    return matched


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        if value is None or value == "":
            return default
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _to_subtotal(cart: dict[str, Any]) -> float | str | None:
    amount = cart.get("subtotalAmount")
    if amount is not None and amount != "":
        try:
            return round(float(str(amount).replace(",", ".")), 2)
        except (TypeError, ValueError):
            return str(amount)
    raw_sub = cart.get("subtotal")
    if raw_sub is None or raw_sub == "":
        return None
    if isinstance(raw_sub, (int, float)):
        return round(float(raw_sub), 2)
    return re.sub(r"<[^>]+>", "", str(raw_sub)).strip() or None


def _empty_cart(found: bool = False, page_url: str | None = None) -> dict[str, Any]:
    return {
        "in_cart": False,
        "found": found,
        "summary_count": 0,
        "items_count": 0,
        "subtotal": None,
        "skus": [],
        "page_url": page_url,
    }


def normalize_magento_cart(raw_result: dict[str, Any] | None, page_url: str | None = None) -> dict[str, Any]:
    if not isinstance(raw_result, dict) or not raw_result.get("found"):
        return _empty_cart(found=False, page_url=page_url)

    cart = raw_result.get("cart")
    if not isinstance(cart, dict):
        return _empty_cart(found=True, page_url=page_url)

    summary_count = _to_int(cart.get("summary_count"))
    items = cart["items"] if isinstance(cart.get("items"), list) else []
    items_count = max(len(items), _to_int(cart.get("items_count")))
    skus = [
        str(sku).strip()
        for item in items
        if isinstance(item, dict) and (sku := item.get("product_sku") or item.get("sku")) is not None and str(sku).strip()
    ]
    return {
        "in_cart": bool(summary_count > 0 or items_count > 0 or items),
        "found": True,
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal": _to_subtotal(cart),
        "skus": skus,
        "page_url": page_url,
    }


async def read_magento_cart_over_cdp(cdp_url: str, target_url: str) -> dict[str, Any]:
    best_found: dict[str, Any] | None = None
    best_in_cart: dict[str, Any] | None = None
    last_matching_url: str | None = None

    async with connect_cdp(cdp_url) as cdp_browser:
        for page in reversed(_matching_pages(cdp_browser, target_url)):
            try:
                p_url = page.url
                last_matching_url = last_matching_url or p_url
                raw = await page.evaluate(MAGENTO_CART_JS)
            except Exception as exc:
                logger.debug("Skipping page during cart evaluation: %s", exc)
                continue
            summary = normalize_magento_cart(raw, page_url=p_url)
            if summary["in_cart"]:
                if best_in_cart is None or summary["summary_count"] > best_in_cart["summary_count"]:
                    best_in_cart = summary
            elif summary["found"] and best_found is None:
                best_found = summary

    return best_in_cart or best_found or _empty_cart(found=False, page_url=last_matching_url)


def classify_platform_from_signals(signals: dict[str, list[str]]) -> tuple[str, list[str]]:
    if not signals:
        return "unknown", []

    weights: dict[str, int] = {}
    for platform, markers in signals.items():
        if not markers:
            continue
        weights[platform] = sum(
            4 if m.startswith(("localStorage:mage-cache-storage", "global:", "script:text/x-magento-init", "meta:"))
            else 2 if m.startswith(("dom:", "body:"))
            else 1
            for m in markers
        )

    if not weights:
        return "unknown", []

    order = ["magento", "shopify", "woocommerce", "shopware", "jtl", "prestashop", "oxid"]
    best_platform = max(weights, key=lambda p: (weights[p], -order.index(p) if p in order else -99))
    return best_platform, list(signals.get(best_platform, []))


def infer_platform_from_text(text: str | None) -> str:
    if not text:
        return "unknown"
    low = text.lower()
    explicit = re.search(
        r"(?:platform|plattform|shop[- ]?system)\s*[:=]\s*['\"]?(magento|shopify|woocommerce|shopware|jtl(?:-shop)?|prestashop|oxid|bigcommerce|opencart|squarespace|wix)",
        low,
    )
    if explicit:
        found = explicit.group(1)
        return "jtl" if found.startswith("jtl") else found

    for platform, pattern in (
        ("shopify", r"\bshopify\b"),
        ("woocommerce", r"\bwoocommerce\b"),
        ("shopware", r"\bshopware\b"),
        ("jtl", r"\bjtl(?:-shop)?\b"),
        ("prestashop", r"\bprestashop\b"),
        ("oxid", r"\boxid\b"),
        ("magento", r"\bmagento\b"),
    ):
        if platform == "magento" and re.search(r"\b(?:not|non)[- ]magento\b", low):
            continue
        if re.search(pattern, low):
            return platform
    return "unknown"


def agent_reported_cloudflare_block(text: str | None) -> bool:
    if not text:
        return False
    low = text.lower()
    if re.search(r"""["']?cloudflare["']?\s*[:=]\s*["']?(?:none|false|no|not\s+blocked|clear)\b""", low):
        return False
    if re.search(r"\bnot\s+blocked\s+by\s+cloudflare\b", low):
        return False
    positive_patterns = (
        r"""["']?cloudflare["']?\s*[:=]\s*["']?(?:blocked|true)\b""",
        r"\bblocked\s+by\s+cloudflare\b",
        r"\bcloudflare\s+(?:challenge|captcha|interstitial|turnstile)\s+(?:block(?:ed|ing)?|detected|prevented)",
        r"\bhttp\s*403\s+(?:from|by)\s+cloudflare\b",
    )
    return any(re.search(p, low) for p in positive_patterns)


def _append_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


async def inspect_site_over_cdp(
    cdp_url: str,
    target_url: str,
    http_cf_markers: list[str] | None = None,
) -> dict[str, Any]:
    aggregated_signals: dict[str, list[str]] = {}
    cf_blocking_markers: list[str] = list(http_cf_markers or [])
    cf_cookie_markers: list[str] = []
    inspected_urls: list[str] = []
    last_title = ""

    async with connect_cdp(cdp_url) as cdp_browser:
        for ctx in cdp_browser.contexts:
            cookies: list[dict[str, Any]] = []
            with contextlib.suppress(Exception):
                cookies = await ctx.cookies()
            for cookie in cookies:
                c_name = str(cookie.get("name", ""))
                c_domain = str(cookie.get("domain", "")).lstrip(".")
                if c_name in ("__cf_bm", "cf_clearance") and c_domain and hosts_match(f"https://{c_domain}/", target_url):
                    _append_unique(cf_cookie_markers, f"cookie:{c_name}")

        for page in reversed(_matching_pages(cdp_browser, target_url)):
            try:
                p_url = page.url
                inspected_urls.append(p_url)
                info = await page.evaluate(PAGE_INSPECT_JS)
            except Exception as exc:
                logger.debug("Skipping page during site inspection: %s", exc)
                continue
            if not isinstance(info, dict):
                continue
            if not last_title and info.get("title"):
                last_title = str(info["title"])
            for marker in info.get("cfMarkers") or []:
                _append_unique(cf_blocking_markers, str(marker))
            for c_name in info.get("documentCookieNames") or []:
                if c_name in ("__cf_bm", "cf_clearance"):
                    _append_unique(cf_cookie_markers, f"cookie:{c_name}")
            for plat, markers in (info.get("signals") or {}).items():
                bucket = aggregated_signals.setdefault(plat, [])
                for marker in markers or []:
                    _append_unique(bucket, str(marker))

    platform, platform_markers = classify_platform_from_signals(aggregated_signals)
    all_cf_markers = cf_blocking_markers + [m for m in cf_cookie_markers if m not in cf_blocking_markers]

    return {
        "platform": platform,
        "platform_markers": platform_markers,
        "all_platform_signals": {k: v for k, v in aggregated_signals.items() if v},
        "cloudflare_blocking_markers": cf_blocking_markers,
        "cloudflare_cookie_markers": cf_cookie_markers,
        "cloudflare_markers": all_cf_markers,
        "inspected_urls": inspected_urls,
        "title": last_title,
    }


def evaluate_run_outcome(
    *,
    cart: dict[str, Any],
    inspection: dict[str, Any],
    agent_status: str,
    agent_final_result: str | None,
    agent_error: str | None,
) -> dict[str, Any]:
    platform = inspection.get("platform") or "unknown"
    platform_markers = list(inspection.get("platform_markers") or [])
    if platform == "unknown":
        inferred = infer_platform_from_text(agent_final_result)
        if inferred != "unknown":
            platform = inferred
            platform_markers.append(f"agent_report:{inferred}")

    cf_blocking = list(inspection.get("cloudflare_blocking_markers") or [])
    cf_all = list(inspection.get("cloudflare_markers") or [])
    agent_cf = agent_reported_cloudflare_block(agent_final_result)

    cf_blocked = bool(cf_blocking) or (agent_cf and not cart.get("in_cart"))
    if agent_cf and not cf_all:
        cf_all.append("agent_report:cloudflare_block")

    if cart.get("in_cart"):
        if platform == "unknown":
            platform = "magento"
        status, cloudflare_flag = "success", False
    elif cf_blocked:
        status, cloudflare_flag = "blocked_cloudflare", True
    elif platform not in ("magento", "unknown") and not cart.get("found"):
        status, cloudflare_flag = "platform_mismatch", False
    elif agent_status in ("error", "timeout") or agent_error:
        status = agent_status if agent_status in ("error", "timeout") else "error"
        cloudflare_flag = False
    else:
        status, cloudflare_flag = "cart_not_verified", False

    return {
        "platform": platform,
        "platform_markers": platform_markers,
        "cloudflare": cloudflare_flag,
        "cloudflare_markers": cf_all,
        "status": status,
    }


def is_checkout_url(url: str) -> bool:
    low = (url or "").lower()
    return any(kw in low for kw in CHECKOUT_URL_KEYWORDS)


async def capture_checkout_screenshot(
    cdp_url: str,
    target_url: str,
    screenshot_dir: Path,
    index: int,
) -> str | None:
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    out_path = screenshot_dir / f"{index:02d}_{sanitize_domain_for_filename(target_url)}.png"

    async with connect_cdp(cdp_url) as cdp_browser:
        matching_pages = _matching_pages(cdp_browser, target_url)
        if not matching_pages:
            logger.warning("No matching tab found for screenshot of %s", target_url)
            return None

        checkout_pages = [p for p in matching_pages if is_checkout_url(p.url)]
        chosen = checkout_pages[-1] if checkout_pages else matching_pages[-1]
        logger.info("Capturing checkout screenshot from %s -> %s", chosen.url, out_path)

        with contextlib.suppress(Exception):
            await chosen.bring_to_front()
        with contextlib.suppress(Exception):
            await chosen.wait_for_function(CHECKOUT_READY_JS, timeout=5000)
        await asyncio.sleep(0.4)
        await chosen.screenshot(path=str(out_path))
        return str(out_path)


async def close_domain_tabs_over_cdp(cdp_url: str, target_url: str) -> None:
    async with connect_cdp(cdp_url) as cdp_browser:
        for ctx in cdp_browser.contexts:
            pages = list(ctx.pages)
            to_close = [p for p in pages if hosts_match(getattr(p, "url", ""), target_url)]
            if not to_close:
                continue
            if len(to_close) >= len(pages):
                try:
                    await ctx.new_page()
                except Exception:
                    to_close = to_close[:-1]
            for page in to_close:
                with contextlib.suppress(Exception):
                    await page.close()


def build_tools() -> Any:
    from browser_use import Tools

    tools = Tools()

    @tools.action(
        "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the "
        "page's localStorage and reports whether an item is actually in the cart. Call this "
        "after clicking 'Add to Cart' to confirm the item landed in the cart. Returns JSON "
        "with 'in_cart', 'summary_count', 'items_count', 'subtotal' and 'skus'."
    )
    async def verify_magento_cart() -> str:
        if not _CURRENT_CDP_URL or not _CURRENT_TARGET_URL:
            return json.dumps({**_empty_cart(), "error": "CDP URL or target URL is not configured"})
        summary = await read_magento_cart_over_cdp(_CURRENT_CDP_URL, _CURRENT_TARGET_URL)
        return json.dumps(summary, ensure_ascii=False)

    return tools


def resolve_llm(provider: str, model: str | None, api_key: str | None) -> Any:
    chosen = (provider or "auto").strip().lower()

    if chosen == "auto":
        if os.environ.get("DEEPSEEK_API_KEY") or (
            api_key
            and not any(
                os.environ.get(k) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY")
            )
        ):
            chosen = "deepseek"
        elif os.environ.get("OPENAI_API_KEY"):
            chosen = "openai"
        elif os.environ.get("ANTHROPIC_API_KEY"):
            chosen = "anthropic"
        elif os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"):
            chosen = "google"
        else:
            raise RuntimeError(
                "No LLM API key found. Set DEEPSEEK_API_KEY in your environment or .env file "
                "(or pass --llm and --api-key)."
            )

    model_name = (model or "").strip() or DEFAULT_MODEL_BY_PROVIDER.get(chosen, "")

    if chosen == "deepseek":
        if api_key:
            os.environ["DEEPSEEK_API_KEY"] = api_key.strip()
        if not os.environ.get("DEEPSEEK_API_KEY"):
            raise RuntimeError("DEEPSEEK_API_KEY is not set. Export it, put it in .env, or pass --api-key.")
        return model_name if ":" in model_name else f"deepseek:{model_name}"

    if chosen == "openai":
        from browser_use import ChatOpenAI

        return ChatOpenAI(model_name, api_key=api_key or os.environ.get("OPENAI_API_KEY"))

    if chosen == "anthropic":
        from browser_use import ChatAnthropic

        return ChatAnthropic(model_name, api_key=api_key or os.environ.get("ANTHROPIC_API_KEY"))

    if chosen == "google":
        from browser_use import ChatGoogle

        key = api_key or os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
        return ChatGoogle(model_name, api_key=key)

    raise ValueError(f"Unsupported --llm provider: {provider!r}")


def build_task_prompt(url: str) -> str:
    return TASK_PROMPT_TEMPLATE.format(url=url)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() in ("1", "true", "yes", "on")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    pre_args, _ = pre.parse_known_args(argv)

    env_path = Path(pre_args.env_file)
    load_dotenv(env_path if env_path.is_file() else None, override=False)

    parser = argparse.ArgumentParser(
        description="AI browser agent (Playwright + Browser-Use 1.0 + DeepSeek) for Magento cart & checkout verification.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--env-file", default=pre_args.env_file, help="Path to .env file loaded before defaults.")
    parser.add_argument("--urls", default=os.environ.get("MAGENTO_URLS", "urls.txt"), help="Plain-text file with one URL per line.")
    parser.add_argument(
        "--llm",
        choices=("auto", "deepseek", "openai", "anthropic", "google"),
        default=os.environ.get("MAGENTO_LLM", "auto"),
        help="LLM provider.",
    )
    parser.add_argument("--model", default=os.environ.get("MAGENTO_MODEL"), help="Model name override (e.g. deepseek-flash).")
    parser.add_argument("--api-key", default=os.environ.get("MAGENTO_API_KEY"), help="Explicit API key override.")
    parser.add_argument("--cdp-port", type=int, default=int(os.environ.get("MAGENTO_CDP_PORT", "0")), help="Local CDP port (0 = auto).")
    parser.add_argument("--profile-dir", default=os.environ.get("MAGENTO_PROFILE_DIR"), help="Persistent Chromium user_data_dir.")
    parser.add_argument("--channel", default=os.environ.get("MAGENTO_CHANNEL"), help="Playwright browser channel (chrome, msedge).")
    parser.add_argument("--executable-path", default=os.environ.get("MAGENTO_EXECUTABLE_PATH"), help="Path to Chromium/Chrome/Edge binary.")
    parser.add_argument(
        "--headless",
        action=argparse.BooleanOptionalAction,
        default=_env_bool("MAGENTO_HEADLESS", default=True),
        help="Run Chromium headless (--no-headless for a visible window).",
    )
    parser.add_argument("--proxy", default=os.environ.get("MAGENTO_PROXY"), help="Proxy URL (scheme://[user:pass@]host[:port]).")
    parser.add_argument("--user-agent", default=os.environ.get("MAGENTO_USER_AGENT"), help="Custom User-Agent string.")
    parser.add_argument("--cookies", default=os.environ.get("MAGENTO_COOKIES"), help="Path to JSON cookies file to preload.")
    parser.add_argument("--stealth-js", default=os.environ.get("MAGENTO_STEALTH_JS"), help="Custom stealth init JS path (or 'off').")
    parser.add_argument("--max-steps", type=int, default=int(os.environ.get("MAGENTO_MAX_STEPS", "25")), help="Max agent steps per URL.")
    parser.add_argument("--timeout", type=float, default=float(os.environ.get("MAGENTO_TIMEOUT", "180")), help="Timeout in seconds per URL.")
    parser.add_argument(
        "--stop-on-success",
        action="store_true",
        default=_env_bool("MAGENTO_STOP_ON_SUCCESS", default=False),
        help="Stop after the first verified Magento cart.",
    )
    parser.add_argument(
        "--screenshot-dir",
        default=os.environ.get("MAGENTO_SCREENSHOT_DIR", "checkout_screenshots"),
        help="Directory for checkout form screenshots.",
    )
    parser.add_argument("--output", default=os.environ.get("MAGENTO_OUTPUT", "magento_cart_results.json"), help="Output JSON path.")
    return parser.parse_args(argv)


def find_system_chromium() -> str | None:
    for candidate in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge"):
        if found := shutil.which(candidate):
            return found
    return None


async def launch_persistent_chromium(pw: Any, user_data_dir: str, launch_kwargs: dict[str, Any]) -> Any:
    try:
        return await pw.chromium.launch_persistent_context(user_data_dir, **launch_kwargs)
    except Exception as exc:
        if launch_kwargs.get("channel") or launch_kwargs.get("executable_path"):
            raise
        system_bin = find_system_chromium()
        if not system_bin:
            raise
        logger.warning(
            "Default Playwright Chromium launch failed (%s); retrying with system browser %s",
            str(exc).splitlines()[0],
            system_bin,
        )
        return await pw.chromium.launch_persistent_context(user_data_dir, **{**launch_kwargs, "executable_path": system_bin})


def _build_launch_kwargs(args: argparse.Namespace, cdp_port: int) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "headless": args.headless,
        "viewport": {"width": 1366, "height": 900},
        "locale": "de-DE",
        "args": [
            f"--remote-debugging-port={cdp_port}",
            "--remote-allow-origins=*",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ],
    }
    if args.channel:
        kwargs["channel"] = args.channel
    if args.executable_path:
        kwargs["executable_path"] = args.executable_path
    if proxy := parse_proxy(args.proxy):
        kwargs["proxy"] = proxy
    if args.user_agent:
        kwargs["user_agent"] = args.user_agent
    return kwargs


def _resolve_stealth_script(stealth_arg: str | None) -> str | None:
    if not stealth_arg:
        return DEFAULT_STEALTH_JS
    if stealth_arg.strip().lower() in ("off", "none", "false", "0"):
        return None
    return Path(stealth_arg).read_text(encoding="utf-8")


def _attach_cf_response_listener(context: Any, markers_sink: list[str]) -> None:
    def _on_response(response: Any) -> None:
        if not _CURRENT_TARGET_URL:
            return
        with contextlib.suppress(Exception):
            if not hosts_match(response.url, _CURRENT_TARGET_URL) or response.request.resource_type != "document":
                return
            headers = {k.lower(): v for k, v in (response.headers or {}).items()}
            if "cloudflare" in headers.get("server", "").lower() and response.status in (403, 503, 429):
                _append_unique(markers_sink, f"http:{response.status}+server:cloudflare")
            if cf_mitigated := headers.get("cf-mitigated", "").lower():
                _append_unique(markers_sink, f"header:cf-mitigated:{cf_mitigated}")

    context.on("response", _on_response)


def _save_results(output_path: Path, results: list[dict[str, Any]]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")


async def process_url(
    *,
    idx: int,
    total: int,
    url: str,
    cdp_url: str,
    llm: Any,
    bu_browser: Any,
    tools: Any,
    http_cf_markers: list[str],
    args: argparse.Namespace,
) -> dict[str, Any]:
    from browser_use import Agent

    logger.info("[%d/%d] Processing %s", idx, total, url)
    http_cf_markers.clear()

    agent_status = "error"
    agent_success: bool | None = None
    agent_error: str | None = None
    agent_final_result: str | None = None
    agent_steps: int | None = None
    agent_duration_s: float | None = None
    agent_usage: dict[str, int] | None = None

    try:
        agent = Agent(
            task=build_task_prompt(url),
            llm=llm,
            browser=bu_browser,
            tools=tools,
            highlight_actions=False,
            judge=False,
        )
        run_result = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
        agent_status = str(getattr(run_result, "status", "unknown"))
        agent_success = getattr(run_result, "success", None)
        agent_error = getattr(run_result, "error", None)
        agent_final_result = run_result.final_result() if hasattr(run_result, "final_result") else None
        agent_steps = getattr(run_result, "steps", None)
        duration = getattr(run_result, "duration_s", None)
        agent_duration_s = round(float(duration), 1) if duration is not None else None
        raw_usage = getattr(run_result, "usage", None)
        agent_usage = dict(raw_usage) if raw_usage else None
    except Exception as exc:
        logger.exception("Agent run failed on %s: %s", url, exc)
        agent_error = str(exc)

    try:
        cart = await read_magento_cart_over_cdp(cdp_url, url)
    except Exception as exc:
        logger.warning("Independent cart read failed on %s: %s", url, exc)
        cart = {**_empty_cart(), "read_error": str(exc)}

    try:
        inspection = await inspect_site_over_cdp(cdp_url, url, http_cf_markers=http_cf_markers)
    except Exception as exc:
        logger.warning("Independent site inspection failed on %s: %s", url, exc)
        inspection = {
            "platform": "unknown",
            "platform_markers": [],
            "cloudflare_blocking_markers": list(http_cf_markers),
            "cloudflare_cookie_markers": [],
            "cloudflare_markers": list(http_cf_markers),
        }

    verdict = evaluate_run_outcome(
        cart=cart,
        inspection=inspection,
        agent_status=agent_status,
        agent_final_result=agent_final_result,
        agent_error=agent_error,
    )

    screenshot_path: str | None = None
    if verdict["status"] == "success":
        try:
            screenshot_path = await capture_checkout_screenshot(cdp_url, url, Path(args.screenshot_dir), idx)
        except Exception as exc:
            logger.warning("Failed to capture checkout screenshot for %s: %s", url, exc)

    record: dict[str, Any] = {
        "url": url,
        "platform": verdict["platform"],
        "platform_markers": verdict["platform_markers"],
        "cloudflare": verdict["cloudflare"],
        "cloudflare_markers": verdict["cloudflare_markers"],
        "status": verdict["status"],
        "agent_status": agent_status,
        "agent_success": agent_success,
        "steps": agent_steps,
        "duration_s": agent_duration_s,
        "usage": agent_usage,
        "error": agent_error,
        "final_result": agent_final_result,
        "cart": cart,
        "screenshot": screenshot_path,
    }
    logger.info(
        "[%d/%d] %s -> status=%s platform=%s cloudflare=%s in_cart=%s steps=%s screenshot=%s",
        idx,
        total,
        url,
        record["status"],
        record["platform"],
        record["cloudflare"],
        cart.get("in_cart"),
        agent_steps,
        screenshot_path,
    )
    return record


async def run_pipeline(args: argparse.Namespace) -> list[dict[str, Any]]:
    global _CURRENT_CDP_URL, _CURRENT_TARGET_URL

    from browser_use import Browser
    from playwright.async_api import async_playwright

    urls = load_urls(args.urls)
    if not urls:
        raise ValueError(f"No URLs found in {args.urls}")

    llm = resolve_llm(args.llm, args.model, args.api_key)
    logger.info("Using LLM: %s", llm if isinstance(llm, str) else type(llm).__name__)

    cdp_port = args.cdp_port if args.cdp_port and args.cdp_port > 0 else find_free_port()
    cdp_url = f"http://127.0.0.1:{cdp_port}"

    temp_profile_dir: str | None = None
    if args.profile_dir:
        user_data_dir = str(Path(args.profile_dir).expanduser().resolve())
        Path(user_data_dir).mkdir(parents=True, exist_ok=True)
    else:
        temp_profile_dir = tempfile.mkdtemp(prefix="magento_cart_agent_")
        user_data_dir = temp_profile_dir

    stealth_script = _resolve_stealth_script(args.stealth_js)
    cookies_to_load = load_cookies_file(args.cookies) if args.cookies else None
    launch_kwargs = _build_launch_kwargs(args, cdp_port)
    output_path = Path(args.output)

    results: list[dict[str, Any]] = []
    http_cf_markers: list[str] = []

    pw = await async_playwright().start()
    context = None
    bu_browser = None

    try:
        logger.info("Launching Playwright persistent Chromium context on %s (headless=%s)", cdp_url, args.headless)
        context = await launch_persistent_chromium(pw, user_data_dir, launch_kwargs)

        if stealth_script:
            await context.add_init_script(stealth_script)
        if cookies_to_load:
            await context.add_cookies(cookies_to_load)
            logger.info("Loaded %d cookies from %s", len(cookies_to_load), args.cookies)

        _attach_cf_response_listener(context, http_cf_markers)

        version_info = await wait_for_cdp_ready(cdp_url)
        logger.info("CDP ready: %s (%s)", cdp_url, version_info.get("Browser", "Chromium"))

        _CURRENT_CDP_URL = cdp_url
        tools = build_tools()
        bu_browser = Browser(cdp_url=cdp_url, keep_alive=True)

        for idx, url in enumerate(urls, start=1):
            _CURRENT_TARGET_URL = url
            record = await process_url(
                idx=idx,
                total=len(urls),
                url=url,
                cdp_url=cdp_url,
                llm=llm,
                bu_browser=bu_browser,
                tools=tools,
                http_cf_markers=http_cf_markers,
                args=args,
            )
            results.append(record)
            _save_results(output_path, results)

            if args.stop_on_success and record["status"] == "success":
                logger.info("--stop-on-success active; stopping after first verified Magento cart.")
                break
            if idx < len(urls):
                with contextlib.suppress(Exception):
                    await close_domain_tabs_over_cdp(cdp_url, url)
    finally:
        _CURRENT_CDP_URL = None
        _CURRENT_TARGET_URL = None
        if bu_browser is not None:
            with contextlib.suppress(Exception):
                await bu_browser.stop()
        if context is not None:
            with contextlib.suppress(Exception):
                await context.close()
        with contextlib.suppress(Exception):
            await pw.stop()
        if temp_profile_dir:
            shutil.rmtree(temp_profile_dir, ignore_errors=True)

    logger.info("Saved %d result(s) to %s", len(results), output_path)
    return results


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    args = parse_args(argv)
    results = asyncio.run(run_pipeline(args))
    verified = sum(1 for r in results if r["status"] == "success")
    blocked = sum(1 for r in results if r["status"] == "blocked_cloudflare")
    mismatch = sum(1 for r in results if r["status"] == "platform_mismatch")
    print(
        f"Done: {len(results)} URL(s) processed — "
        f"{verified} verified Magento cart(s), {blocked} Cloudflare blocked, {mismatch} non-Magento. "
        f"Results written to {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
