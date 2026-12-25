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
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

import enrich_companies
import impressum
import magento_cart_agent as agent_mod
import video_client
from address_entry import (
    AddressData,
    AddressEntryResult,
    is_address_form_visible,
    run_address_entry_scenario,
    scroll_checkout_form_into_view,
)
from storage.companies import (
    CompanyStatus,
    get_companies_without_video,
    get_company,
    update_company_address_fields,
    update_company_status,
)
from storage.connection import init_db

logger = logging.getLogger("capture_address_video")

DEFAULT_EXTENSION_DIR = "./extensions/qwfv-integration-chrome-extension-1.0.0"
DEFAULT_PROFILE_DIR = "./.chrome-profile"
DEFAULT_VIDEO_DIR = "./video"
DEFAULT_OUTPUT_PATH = "address_video_results.json"
DEFAULT_VIDEO_WIDTH = 1280
DEFAULT_VIDEO_HEIGHT = 720


def _clean_field(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    return cleaned or "company"


def has_complete_address(company: dict[str, Any]) -> bool:
    return all(
        bool(_clean_field(company.get(col)))
        for col in ("postcode", "city", "street", "house_no")
    )


def extract_missing_address_fields(
    company: dict[str, Any],
    raw_json: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Extract missing (postcode, city, street, house_no) from raw_json without overwriting DB values."""
    source_json = raw_json if isinstance(raw_json, dict) else company.get("raw_json")
    addr = source_json.get("postal_address") if isinstance(source_json, dict) else None
    addr_dict = addr if isinstance(addr, dict) else {}

    parsed_street, parsed_house_no = impressum._split_house_no(
        impressum._clean_str(addr_dict.get("street")),
        impressum._clean_str(addr_dict.get("house_no")),
    )
    candidates = {
        "postcode": impressum._clean_str(addr_dict.get("postcode")) or "",
        "city": impressum._clean_str(addr_dict.get("city")) or "",
        "street": parsed_street or "",
        "house_no": parsed_house_no or "",
    }

    resolved: dict[str, str] = {}
    for col in ("postcode", "city", "street", "house_no"):
        existing = _clean_field(company.get(col))
        resolved[col] = existing if existing else candidates[col]
    return resolved


async def ensure_company_address(
    company: dict[str, Any],
) -> tuple[AddressData | None, str, CompanyStatus]:
    """Ensure all 4 address fields exist for a company, falling back to Task 3 Impressum extraction."""
    company_id = int(company["id"])
    company_name = str(company["company_name"])

    if has_complete_address(company):
        return (
            AddressData(
                postcode=_clean_field(company["postcode"]),
                city=_clean_field(company["city"]),
                street=_clean_field(company["street"]),
                house_no=_clean_field(company["house_no"]),
            ),
            "DB",
            CompanyStatus.OK,
        )

    logger.info("[%s] Missing address columns in DB; running Task 3 Impressum fallback", company_name)
    enrich_status = await asyncio.to_thread(enrich_companies.enrich_company, company)
    refreshed = await asyncio.to_thread(get_company, company_name) or company

    # Preserve any non-empty columns already present on the original row.
    merged_seed = dict(refreshed)
    for col in ("postcode", "city", "street", "house_no"):
        if _clean_field(company.get(col)):
            merged_seed[col] = company[col]

    resolved = extract_missing_address_fields(merged_seed)
    complete = all(bool(resolved[col]) for col in ("postcode", "city", "street", "house_no"))

    if complete:
        await asyncio.to_thread(
            update_company_address_fields,
            company_id,
            postcode=resolved["postcode"],
            city=resolved["city"],
            street=resolved["street"],
            house_no=resolved["house_no"],
            status=CompanyStatus.OK,
        )
        return (
            AddressData(
                postcode=resolved["postcode"],
                city=resolved["city"],
                street=resolved["street"],
                house_no=resolved["house_no"],
            ),
            "Impressum",
            CompanyStatus.OK,
        )

    # Persist any partial fields found without overwriting non-empty columns, and mark incomplete.
    final_status = (
        enrich_status
        if enrich_status in (CompanyStatus.NO_WEBSITE, CompanyStatus.NO_IMPRESSUM_LINK_FOUND, CompanyStatus.ERROR)
        else CompanyStatus.ADDRESS_INCOMPLETE
    )
    await asyncio.to_thread(
        update_company_address_fields,
        company_id,
        postcode=resolved["postcode"] or None,
        city=resolved["city"] or None,
        street=resolved["street"] or None,
        house_no=resolved["house_no"] or None,
        status=final_status,
    )

    return None, "Impressum", final_status


def validate_extension_dir(extension_dir: Path) -> dict[str, Any]:
    """Validate that extension_dir exists and contains a valid manifest.json."""
    resolved = extension_dir.expanduser().resolve()
    manifest_path = resolved / "manifest.json"
    if not resolved.is_dir() or not manifest_path.is_file():
        raise FileNotFoundError(
            f"Unpacked QWFV extension not found at '{resolved}' (expected manifest.json). "
            "Download and unzip qwfv-integration-chrome-extension-1.0.0.zip first."
        )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError(f"Invalid manifest.json in '{resolved}'")
    return manifest


def _extract_extension_id_from_workers(context: Any) -> str | None:
    for worker in getattr(context, "service_workers", []) or []:
        url = getattr(worker, "url", "") or ""
        if url.startswith("chrome-extension://"):
            parts = url.split("/")
            if len(parts) >= 3 and parts[2]:
                return parts[2]
    return None


def _read_extension_id_from_profile(profile_dir: Path, ext_dir: Path) -> str | None:
    """Fallback check in Chromium Preferences for content-script-only MV3 extensions."""
    target = str(ext_dir.resolve())
    for prefs_name in ("Default/Preferences", "Default/Secure Preferences", "Preferences"):
        prefs_path = profile_dir / prefs_name
        if not prefs_path.is_file():
            continue
        with contextlib.suppress(Exception):
            data = json.loads(prefs_path.read_text(encoding="utf-8"))
            settings = (data.get("extensions") or {}).get("settings") or {}
            for ext_id, meta in settings.items():
                if isinstance(meta, dict) and str(Path(meta.get("path", "")).resolve()) == target:
                    return str(ext_id)
    return None


async def verify_extension_loaded(
    context: Any,
    extension_dir: Path,
    profile_dir: Path,
    manifest: dict[str, Any],
    timeout_s: float = 5.0,
) -> str:
    """Verify the QWFV extension is loaded in the persistent Chromium context."""
    ext_id = _extract_extension_id_from_workers(context)
    has_bg_worker = bool((manifest.get("background") or {}).get("service_worker"))

    if not ext_id and has_bg_worker:
        try:
            worker = await context.wait_for_event("serviceworker", timeout=timeout_s * 1000)
            url = getattr(worker, "url", "") or ""
            if url.startswith("chrome-extension://"):
                ext_id = url.split("/")[2]
        except Exception as exc:
            raise RuntimeError(
                "QWFV extension service worker did not start. Ensure headless=False, "
                "launch_persistent_context(), and Playwright's bundled Chromium (no --channel chrome)."
            ) from exc

    if ext_id:
        logger.info("QWFV extension loaded (service worker id=%s)", ext_id)
        return ext_id

    # Content-script-only MV3 extensions (like qwfv-integration-chrome-extension-1.0.0)
    # do not spawn a background service worker; verify via Chromium profile preferences.
    deadline = time.monotonic() + min(timeout_s, 3.0)
    while time.monotonic() < deadline:
        ext_id = _read_extension_id_from_profile(profile_dir, extension_dir)
        if ext_id:
            logger.info("QWFV extension loaded (content-script MV3 id=%s)", ext_id)
            return ext_id
        await asyncio.sleep(0.2)

    if manifest.get("content_scripts"):
        logger.info(
            "QWFV content-script MV3 extension '%s' configured from %s",
            manifest.get("name", "qWFV"),
            extension_dir,
        )
        return "content-script-only"

    raise RuntimeError("QWFV extension failed to register in the persistent Chrome profile.")


def build_persistent_launch_kwargs(
    *,
    extension_dir: Path,
    cdp_port: int,
    width: int,
    height: int,
    proxy: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """Build launch_persistent_context kwargs using Playwright's bundled Chromium (headed)."""
    ext_resolved = str(extension_dir.expanduser().resolve())
    kwargs: dict[str, Any] = {
        "headless": False,
        "viewport": {"width": max(width, 1280), "height": max(height, 800)},
        "locale": "de-DE",
        "args": [
            f"--disable-extensions-except={ext_resolved}",
            f"--load-extension={ext_resolved}",
            f"--remote-debugging-port={cdp_port}",
            "--remote-allow-origins=*",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ],
    }
    if parsed_proxy := agent_mod.parse_proxy(proxy):
        kwargs["proxy"] = parsed_proxy
    if user_agent:
        kwargs["user_agent"] = user_agent
    return kwargs


async def _find_checkout_page(context: Any, target_url: str) -> Any | None:
    pages = list(getattr(context, "pages", []) or [])
    matching = [p for p in pages if agent_mod.hosts_match(getattr(p, "url", ""), target_url)]
    if not matching:
        return None
    checkout_pages = [p for p in matching if agent_mod.is_checkout_url(getattr(p, "url", ""))]
    return checkout_pages[-1] if checkout_pages else matching[-1]


async def _close_domain_tabs(context: Any, target_url: str) -> None:
    pages = list(getattr(context, "pages", []) or [])
    to_close = [p for p in pages if agent_mod.hosts_match(getattr(p, "url", ""), target_url)]
    if not to_close:
        return
    if len(to_close) >= len(pages):
        with contextlib.suppress(Exception):
            await context.new_page()
    for page in to_close:
        with contextlib.suppress(Exception):
            await page.close()


async def navigate_to_checkout_form(
    *,
    target_url: str,
    context: Any,
    cdp_url: str,
    llm: Any,
    bu_browser: Any,
    tools: Any,
    http_cf_markers: list[str],
    max_steps: int,
    timeout_s: float,
) -> tuple[Any | None, str | None]:
    """Reuse Task 4's Browser-Use agent inside the same persistent context to reach checkout."""
    from browser_use import Agent

    http_cf_markers.clear()
    agent_mod._CURRENT_CDP_URL = cdp_url
    agent_mod._CURRENT_TARGET_URL = target_url

    agent_status = "error"
    agent_final_result: str | None = None
    agent_error: str | None = None

    try:
        agent = Agent(
            task=agent_mod.build_task_prompt(target_url),
            llm=llm,
            browser=bu_browser,
            tools=tools,
            highlight_actions=False,
            judge=False,
        )
        run_result = await agent.run(max_steps=max_steps, timeout=timeout_s)
        agent_status = str(getattr(run_result, "status", "unknown"))
        agent_final_result = run_result.final_result() if hasattr(run_result, "final_result") else None
    except Exception as exc:
        logger.exception("Task 4 checkout agent failed on %s: %s", target_url, exc)
        agent_error = str(exc)

    cart = await agent_mod.read_magento_cart_over_cdp(cdp_url, target_url)
    inspection = await agent_mod.inspect_site_over_cdp(cdp_url, target_url, http_cf_markers=http_cf_markers)
    verdict = agent_mod.evaluate_run_outcome(
        cart=cart,
        inspection=inspection,
        agent_status=agent_status,
        agent_final_result=agent_final_result,
        agent_error=agent_error,
    )

    if verdict["status"] != "success":
        return None, f"checkout_not_reached:{verdict['status']}" + (f" ({agent_error})" if agent_error else "")

    page = await _find_checkout_page(context, target_url)
    if page is None:
        return None, "checkout_tab_not_found"

    with contextlib.suppress(Exception):
        await page.bring_to_front()
    with contextlib.suppress(Exception):
        await page.wait_for_function(agent_mod.CHECKOUT_READY_JS, timeout=6000)

    await scroll_checkout_form_into_view(page)
    if not await is_address_form_visible(page):
        return None, "checkout_address_form_not_visible"

    return page, None


async def record_address_entry_on_page(
    page: Any,
    address: AddressData,
    video_path: Path,
    *,
    width: int,
    height: int,
    suggestion_selector: str | None = None,
) -> AddressEntryResult:
    """Start screencast on visible form, execute address entry with pointer highlight, and stop."""
    video_path.parent.mkdir(parents=True, exist_ok=True)
    await scroll_checkout_form_into_view(page)

    await page.screencast.show_actions(cursor="pointer", duration=600)
    await page.screencast.start(path=str(video_path), size={"width": width, "height": height})
    try:
        result = await run_address_entry_scenario(
            page,
            address,
            suggestion_selector=suggestion_selector,
        )
        # Brief pause so the completed address remains readable at the end of the recording.
        await asyncio.sleep(0.6)
        return result
    finally:
        with contextlib.suppress(Exception):
            await page.screencast.stop()
        with contextlib.suppress(Exception):
            await page.screencast.hide_actions()


def _save_results(output_path: Path, results: list[dict[str, Any]]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")


async def process_company(
    company: dict[str, Any],
    *,
    context: Any,
    cdp_url: str,
    llm: Any,
    bu_browser: Any,
    tools: Any,
    http_cf_markers: list[str],
    args: argparse.Namespace,
) -> dict[str, Any]:
    company_name = str(company["company_name"])
    raw_web = _clean_field(company.get("web"))

    result: dict[str, Any] = {
        "company_name": company_name,
        "status": "error",
        "video_path": None,
        "video_url": None,
        "address_source": None,
        "country": "Deutschland",
        "city_autofilled": False,
        "street_suggested": False,
        "error": None,
    }

    if not raw_web:
        await asyncio.to_thread(update_company_status, int(company["id"]), CompanyStatus.NO_WEBSITE)
        result["status"] = "no_website"
        result["error"] = "Company has no website URL"
        return result

    target_url = agent_mod.normalize_url(raw_web)

    # §3. Ensure postal address (DB or Task 3 Impressum fallback)
    address, address_source, addr_status = await ensure_company_address(company)
    result["address_source"] = address_source
    if address is None:
        result["status"] = "address_incomplete"
        result["error"] = f"Postal address incomplete after Impressum extraction (status={addr_status.name})"
        logger.warning("[%s] Skipping: %s", company_name, result["error"])
        return result

    # §4. Cart -> checkout inside the same persistent context
    page, nav_error = await navigate_to_checkout_form(
        target_url=target_url,
        context=context,
        cdp_url=cdp_url,
        llm=llm,
        bu_browser=bu_browser,
        tools=tools,
        http_cf_markers=http_cf_markers,
        max_steps=args.max_steps,
        timeout_s=args.timeout,
    )
    if page is None:
        result["status"] = "checkout_failed"
        result["error"] = nav_error
        logger.warning("[%s] Could not reach checkout address form: %s", company_name, nav_error)
        return result

    # §5 & §6. Start recording on visible form & perform address entry
    video_path = Path(args.video_dir) / f"{sanitize_filename(company_name)}.webm"
    try:
        entry = await record_address_entry_on_page(
            page,
            address,
            video_path,
            width=args.width,
            height=args.height,
            suggestion_selector=args.suggestion_selector,
        )
    except Exception as exc:
        logger.exception("[%s] Address entry / recording failed: %s", company_name, exc)
        result["status"] = "recording_failed"
        result["error"] = str(exc)
        if video_path.is_file():
            result["video_path"] = str(video_path)
        return result

    result["video_path"] = str(video_path)
    result["country"] = entry.country
    result["city_autofilled"] = entry.city_autofilled
    result["street_suggested"] = entry.street_suggested

    # §7. Upload video (if --server is set) and ensure companies row is up to date
    if args.server:
        try:
            video_url = await asyncio.to_thread(
                video_client.UploadVideo,
                args.server,
                str(video_path),
                company_name,
            )
            result["video_url"] = video_url
        except Exception as exc:
            logger.exception("[%s] Upload failed: %s", company_name, exc)
            result["status"] = "upload_failed"
            result["error"] = str(exc)
            return result

    await asyncio.to_thread(
        update_company_address_fields,
        int(company["id"]),
        postcode=address.postcode,
        city=address.city,
        street=address.street,
        house_no=address.house_no,
        status=CompanyStatus.OK,
    )
    result["status"] = "ok"
    return result


def resolve_host_db_env(db_host: str | None = None, db_port: int | None = None) -> None:
    """Resolve DB_HOST/DB_PORT when running on the host against a Dockerized Postgres."""
    if db_host:
        os.environ["DB_HOST"] = db_host
    if db_port is not None:
        os.environ["DB_PORT"] = str(db_port)

    current_host = os.environ.get("DB_HOST", "")
    if current_host == "db" and not Path("/.dockerenv").exists():
        try:
            socket.getaddrinfo(current_host, None)
        except OSError:
            os.environ["DB_HOST"] = "127.0.0.1"
            if host_port := os.environ.get("DB_HOST_PORT"):
                os.environ["DB_PORT"] = str(host_port)
            logger.info(
                "Docker-internal DB_HOST='db' is not resolvable from host; connecting via 127.0.0.1:%s",
                os.environ.get("DB_PORT", "5432"),
            )


def _find_system_chromium_for_extension() -> str | None:
    for candidate in ("/run/current-system/sw/bin/chromium", "chromium", "chromium-browser"):
        if candidate.startswith("/"):
            if Path(candidate).exists():
                return candidate
        elif found := shutil.which(candidate):
            return found
    return None


async def _launch_persistent_chromium(
    pw: Any,
    user_data_dir: str,
    launch_kwargs: dict[str, Any],
) -> Any:
    try:
        return await pw.chromium.launch_persistent_context(user_data_dir, **launch_kwargs)
    except Exception as exc:
        if launch_kwargs.get("channel") or launch_kwargs.get("executable_path"):
            raise
        system_bin = _find_system_chromium_for_extension()
        if not system_bin:
            raise
        logger.warning(
            "Bundled Playwright Chromium launch failed (%s); retrying with system Chromium %s",
            str(exc).splitlines()[0],
            system_bin,
        )
        return await pw.chromium.launch_persistent_context(
            user_data_dir,
            **{**launch_kwargs, "executable_path": system_bin},
        )


async def run_pipeline(args: argparse.Namespace) -> list[dict[str, Any]]:
    from browser_use import Browser
    from playwright.async_api import async_playwright

    resolve_host_db_env(getattr(args, "db_host", None), getattr(args, "db_port", None))

    ext_dir = Path(args.extension_dir).expanduser().resolve()
    manifest = validate_extension_dir(ext_dir)

    await asyncio.to_thread(init_db)
    companies = await asyncio.to_thread(
        get_companies_without_video,
        company_name=args.company,
        limit=args.limit,
    )

    output_path = Path(args.output)
    if not companies:
        logger.info("No companies without a video found.")
        _save_results(output_path, [])
        return []

    logger.info("Selected %d compan%s without video.", len(companies), "y" if len(companies) == 1 else "ies")

    llm = agent_mod.resolve_llm(args.llm, args.model, args.api_key)
    cdp_port = args.cdp_port if args.cdp_port and args.cdp_port > 0 else agent_mod.find_free_port()
    cdp_url = f"http://127.0.0.1:{cdp_port}"

    profile_dir = Path(args.profile_dir).expanduser().resolve()
    if args.clean_profile and profile_dir.exists():
        shutil.rmtree(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    launch_kwargs = build_persistent_launch_kwargs(
        extension_dir=ext_dir,
        cdp_port=cdp_port,
        width=args.width,
        height=args.height,
        proxy=args.proxy,
        user_agent=args.user_agent,
    )

    results: list[dict[str, Any]] = []
    http_cf_markers: list[str] = []

    pw = await async_playwright().start()
    context = None
    bu_browser = None

    try:
        logger.info("Launching Playwright Chromium (headed) with profile %s", profile_dir)
        context = await _launch_persistent_chromium(pw, str(profile_dir), launch_kwargs)
        await verify_extension_loaded(context, ext_dir, profile_dir, manifest)

        if agent_mod.DEFAULT_STEALTH_JS:
            await context.add_init_script(agent_mod.DEFAULT_STEALTH_JS)
        if args.cookies:
            cookies = agent_mod.load_cookies_file(args.cookies)
            await context.add_cookies(cookies)

        agent_mod._attach_cf_response_listener(context, http_cf_markers)
        await agent_mod.wait_for_cdp_ready(cdp_url)

        tools = agent_mod.build_tools()
        bu_browser = Browser(cdp_url=cdp_url, keep_alive=True)

        for idx, company in enumerate(companies, start=1):
            logger.info("[%d/%d] Processing company: %s", idx, len(companies), company["company_name"])
            raw_web = _clean_field(company.get("web"))
            agent_mod._CURRENT_TARGET_URL = agent_mod.normalize_url(raw_web) if raw_web else None
            record = await process_company(
                company,
                context=context,
                cdp_url=cdp_url,
                llm=llm,
                bu_browser=bu_browser,
                tools=tools,
                http_cf_markers=http_cf_markers,
                args=args,
            )
            results.append(record)
            _save_results(output_path, results)

            if args.stop_on_first and record["status"] == "ok":
                logger.info("--stop-on-first active; stopping after first recorded company.")
                break

            if idx < len(companies) and company.get("web"):
                await _close_domain_tabs(context, agent_mod.normalize_url(company["web"]))
    finally:
        agent_mod._CURRENT_CDP_URL = None
        agent_mod._CURRENT_TARGET_URL = None
        if bu_browser is not None:
            with contextlib.suppress(Exception):
                await bu_browser.stop()
        if context is not None:
            with contextlib.suppress(Exception):
                await context.close()
        with contextlib.suppress(Exception):
            await pw.stop()

    logger.info("Finished %d compan%s. Results written to %s", len(results), "y" if len(results) == 1 else "ies", output_path)
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--env-file", default=".env")
    pre_args, _ = pre.parse_known_args(argv)

    env_path = Path(pre_args.env_file)
    load_dotenv(env_path if env_path.is_file() else None, override=False)

    parser = argparse.ArgumentParser(
        description="Record Magento checkout postal-address entry with the QWFV Chrome extension.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--env-file", default=pre_args.env_file, help="Path to .env file loaded before defaults.")
    parser.add_argument("--db-host", help="Override DB_HOST (defaults to .env; auto-maps 'db' -> 127.0.0.1 on host).")
    parser.add_argument("--db-port", type=int, help="Override DB_PORT (defaults to DB_HOST_PORT/DB_PORT from .env).")
    parser.add_argument("--company", help="Process only a single company_name.")
    parser.add_argument("--limit", type=int, help="Maximum number of companies to process.")
    parser.add_argument(
        "--extension-dir",
        default=os.environ.get("QWFV_EXTENSION_DIR", DEFAULT_EXTENSION_DIR),
        help="Path to unpacked QWFV extension folder containing manifest.json.",
    )
    parser.add_argument(
        "--profile-dir",
        default=os.environ.get("QWFV_PROFILE_DIR", DEFAULT_PROFILE_DIR),
        help="Persistent Chromium user_data_dir (Chrome profile).",
    )
    parser.add_argument(
        "--clean-profile",
        action="store_true",
        help="Delete the persistent profile directory before launching.",
    )
    parser.add_argument(
        "--server",
        default=os.environ.get("QWFV_SERVER_URL"),
        help="Web service base URL for POST /upload (e.g. http://localhost:8000).",
    )
    parser.add_argument(
        "--video-dir",
        default=os.environ.get("QWFV_VIDEO_DIR", DEFAULT_VIDEO_DIR),
        help="Directory for recorded checkout .webm videos.",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=int(os.environ.get("QWFV_VIDEO_WIDTH", str(DEFAULT_VIDEO_WIDTH))),
        help="Screencast video width.",
    )
    parser.add_argument(
        "--height",
        type=int,
        default=int(os.environ.get("QWFV_VIDEO_HEIGHT", str(DEFAULT_VIDEO_HEIGHT))),
        help="Screencast video height.",
    )
    parser.add_argument(
        "--stop-on-first",
        action="store_true",
        help="Stop after the first successfully recorded company.",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("QWFV_OUTPUT", DEFAULT_OUTPUT_PATH),
        help="Output JSON results file path.",
    )
    parser.add_argument(
        "--suggestion-selector",
        default=os.environ.get("QWFV_SUGGESTION_SELECTOR"),
        help="Optional CSS selector override for extension suggestion items.",
    )
    parser.add_argument("--llm", choices=("auto", "deepseek", "openai", "anthropic", "google"), default=os.environ.get("MAGENTO_LLM", "auto"))
    parser.add_argument("--model", default=os.environ.get("MAGENTO_MODEL"), help="LLM model override.")
    parser.add_argument("--api-key", default=os.environ.get("MAGENTO_API_KEY"), help="LLM API key override.")
    parser.add_argument("--cdp-port", type=int, default=int(os.environ.get("MAGENTO_CDP_PORT", "0")), help="Local CDP port (0 = auto).")
    parser.add_argument("--max-steps", type=int, default=int(os.environ.get("MAGENTO_MAX_STEPS", "25")), help="Max agent steps per company.")
    parser.add_argument("--timeout", type=float, default=float(os.environ.get("MAGENTO_TIMEOUT", "180")), help="Checkout agent timeout in seconds.")
    parser.add_argument("--proxy", default=os.environ.get("MAGENTO_PROXY"), help="Optional proxy URL.")
    parser.add_argument("--user-agent", default=os.environ.get("MAGENTO_USER_AGENT"), help="Optional User-Agent override.")
    parser.add_argument("--cookies", default=os.environ.get("MAGENTO_COOKIES"), help="Optional JSON cookies file.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    args = parse_args(argv)
    results = asyncio.run(run_pipeline(args))
    ok = sum(1 for r in results if r["status"] == "ok")
    print(f"Done: {len(results)} company(ies) processed — {ok} recorded. Results: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
