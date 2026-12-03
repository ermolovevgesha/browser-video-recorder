from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Primary selector from the QWFV integration Chrome extension (css/qAutocomplete.css),
# followed by generic accessible/autocomplete fallback selectors.
QWFV_SUGGESTION_SELECTOR = ".q-autocomplete-suggestions .q-autocomplete-suggestion"
GENERIC_SUGGESTION_SELECTORS: tuple[str, ...] = (
    "[role='option']",
    "[role='listbox'] li",
    ".ui-autocomplete .ui-menu-item",
    ".autocomplete-suggestions .autocomplete-suggestion",
    "[class*='autocomplete'] li",
    "[class*='suggestion'] li",
)

COUNTRY_SELECTORS: tuple[str, ...] = (
    "#shipping #shipping-country_id",
    "#shipping-country_id",
    ".checkout-shipping-address select[name='country_id']",
    "form.form-shipping-address select[name='country_id']",
    ".form-shipping-address select[name='country_id']",
    "select[name='country_id']",
    "select[name*='country' i]",
)

POSTCODE_SELECTORS: tuple[str, ...] = (
    "#shipping #shipping-postcode",
    "#shipping-postcode",
    ".checkout-shipping-address input[name='postcode']",
    "form.form-shipping-address input[name='postcode']",
    ".form-shipping-address input[name='postcode']",
    "input[name='postcode']",
    "input[name*='postcode' i]",
    "input[name*='zip' i]",
    "input[name*='plz' i]",
)

CITY_SELECTORS: tuple[str, ...] = (
    "#shipping #shipping-city",
    "#shipping-city",
    ".checkout-shipping-address input[name='city']",
    "form.form-shipping-address input[name='city']",
    ".form-shipping-address input[name='city']",
    "input[name='city']",
    "input[name*='city' i]",
    "input[name*='ort' i]",
)

STREET_SELECTORS: tuple[str, ...] = (
    "#shipping #shipping-street0",
    "#shipping-street0",
    ".checkout-shipping-address input[name='street[0]']",
    "form.form-shipping-address input[name='street[0]']",
    ".form-shipping-address input[name='street[0]']",
    "input[name='street[0]']",
    "input[name='street']",
    "input[name*='street' i]",
    "input[name*='strasse' i]",
)

HOUSE_NO_SELECTORS: tuple[str, ...] = (
    ".checkout-shipping-address input[name*='housenumber' i]",
    "form.form-shipping-address input[name*='housenumber' i]",
    "input[name*='housenumber' i]",
    "input[name*='house_no' i]",
    "input[name*='houseNo' i]",
    "input[name*='hausnummer' i]",
)

CHECKOUT_FORM_CONTAINER_SELECTORS: tuple[str, ...] = (
    "#checkout-step-shipping",
    ".checkout-shipping-address",
    "form.form-shipping-address",
    ".form-shipping-address",
    "#shipping",
)

DEFAULT_LETTER_DELAY_MIN_S = 0.50
DEFAULT_LETTER_DELAY_MAX_S = 0.70
DEFAULT_AUTOFILL_POLL_TOTAL_S = 2.4
DEFAULT_AUTOFILL_POLL_TICK_S = 0.20

_DEUTSCHLAND_ALIASES = frozenset({"de", "deu", "deutschland", "germany"})


@dataclass(frozen=True)
class AddressData:
    postcode: str
    city: str
    street: str
    house_no: str
    country: str = "Deutschland"


@dataclass
class AddressEntryResult:
    country: str
    city_autofilled: bool
    city_suggested: bool
    street_suggested: bool
    house_no_appended: bool
    separate_house_no_field: bool
    final_values: dict[str, str] = field(default_factory=dict)


def get_suggestion_selectors(custom_selector: str | None = None) -> tuple[str, ...]:
    """Build ordered suggestion selectors starting with configured/QWFV selectors."""
    env_sel = os.environ.get("QWFV_SUGGESTION_SELECTOR", "").strip()
    raw = [
        custom_selector.strip() if custom_selector else "",
        env_sel,
        QWFV_SUGGESTION_SELECTOR,
        *GENERIC_SUGGESTION_SELECTORS,
    ]
    seen: set[str] = set()
    ordered: list[str] = []
    for sel in raw:
        if sel and sel not in seen:
            seen.add(sel)
            ordered.append(sel)
    return tuple(ordered)


def normalize_suggestion_text(text: str | None) -> str:
    """Collapse internal whitespace and casefold for robust comparison."""
    if not text:
        return ""
    return " ".join(text.split()).casefold()


def is_suggestion_match(
    option_text: str | None,
    target_value: str,
    option_val: str | None = None,
) -> bool:
    """Return True if the suggestion option text (or val attribute) matches target_value."""
    target = normalize_suggestion_text(target_value)
    if not target:
        return False

    text_norm = normalize_suggestion_text(option_text)
    val_norm = normalize_suggestion_text(option_val)

    if text_norm == target or (val_norm and val_norm == target):
        return True

    # Allow optional leading German postcode prefix like "10115 Berlin" for city matching
    # without accidentally matching substrings such as "Berlinchen" for "Berlin".
    if text_norm and re.fullmatch(rf"(?:\d{{4,5}}\s+)?{re.escape(target)}", text_norm):
        return True
    return False


def find_matching_option_index(
    candidates: list[tuple[str, str | None]],
    target_value: str,
) -> int | None:
    """Pick the best matching option index, preferring exact text/val match."""
    target = normalize_suggestion_text(target_value)
    if not target:
        return None

    for idx, (text, val) in enumerate(candidates):
        if normalize_suggestion_text(text) == target or (val and normalize_suggestion_text(val) == target):
            return idx

    for idx, (text, val) in enumerate(candidates):
        if is_suggestion_match(text, target_value, val):
            return idx
    return None


async def _first_visible_locator(page: Any, selectors: tuple[str, ...]) -> Any | None:
    for selector in selectors:
        loc = page.locator(selector)
        count = 0
        with contextlib.suppress(Exception):
            count = await loc.count()
        for idx in range(count):
            candidate = loc.nth(idx)
            with contextlib.suppress(Exception):
                if await candidate.is_visible():
                    return candidate
    return None


async def _find_house_no_locator(page: Any) -> Any | None:
    explicit = await _first_visible_locator(page, HOUSE_NO_SELECTORS)
    if explicit is not None:
        return explicit

    # Some shops label street[1] explicitly as house number rather than "Address Line 2".
    line2 = await _first_visible_locator(
        page,
        (
            ".checkout-shipping-address input[name='street[1]']",
            "form.form-shipping-address input[name='street[1]']",
            "input[name='street[1]']",
        ),
    )
    if line2 is None:
        return None

    meta = await line2.evaluate(
        """el => {
            const label = el.labels && el.labels[0] ? el.labels[0].innerText : '';
            const ph = el.getAttribute('placeholder') || '';
            const aria = el.getAttribute('aria-label') || '';
            return `${label} ${ph} ${aria}`.toLowerCase();
        }"""
    )
    if any(tok in meta for tok in ("hausnummer", "house", "hnr", "nr.")):
        return line2
    return None


async def _mouse_move_and_click(page: Any, locator: Any) -> None:
    """Move the virtual pointer to the element center and perform a real mouse click."""
    await locator.scroll_into_view_if_needed()
    box = await locator.bounding_box()
    if box:
        cx = box["x"] + box["width"] / 2.0
        cy = box["y"] + box["height"] / 2.0
        await page.mouse.move(cx, cy, steps=8)
    await locator.click()


async def _clear_input_with_keyboard(page: Any, locator: Any) -> None:
    current = ""
    with contextlib.suppress(Exception):
        current = await locator.input_value()
    if current:
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")


async def _find_matching_suggestion_locator(
    page: Any,
    target_value: str,
    selectors: tuple[str, ...],
) -> Any | None:
    for selector in selectors:
        loc = page.locator(selector)
        count = 0
        with contextlib.suppress(Exception):
            count = await loc.count()
        if count == 0:
            continue

        visible_items: list[tuple[Any, str, str | None]] = []
        for idx in range(count):
            item = loc.nth(idx)
            try:
                if not await item.is_visible():
                    continue
                text = await item.inner_text()
                val = await item.get_attribute("val")
                visible_items.append((item, text, val))
            except Exception:
                continue

        if not visible_items:
            continue

        matched_idx = find_matching_option_index(
            [(text, val) for _, text, val in visible_items],
            target_value,
        )
        if matched_idx is not None:
            return visible_items[matched_idx][0]
    return None


async def _type_by_letters_and_select(
    page: Any,
    input_locator: Any,
    text: str,
    *,
    suggestion_selectors: tuple[str, ...],
    delay_min_s: float = DEFAULT_LETTER_DELAY_MIN_S,
    delay_max_s: float = DEFAULT_LETTER_DELAY_MAX_S,
) -> bool:
    """Type text letter by letter (500-700 ms pause per letter) and click matching suggestion."""
    await _mouse_move_and_click(page, input_locator)
    await _clear_input_with_keyboard(page, input_locator)

    for ch in text:
        await page.keyboard.type(ch, delay=35)
        await asyncio.sleep(random.uniform(delay_min_s, delay_max_s))

        option_loc = await _find_matching_suggestion_locator(
            page,
            text,
            suggestion_selectors,
        )
        if option_loc is not None:
            await _mouse_move_and_click(page, option_loc)
            await asyncio.sleep(0.25)
            return True

    # Brief final check in case the suggestion list rendered just after the last pause.
    await asyncio.sleep(0.35)
    option_loc = await _find_matching_suggestion_locator(
        page,
        text,
        suggestion_selectors,
    )
    if option_loc is not None:
        await _mouse_move_and_click(page, option_loc)
        await asyncio.sleep(0.25)
        return True

    return False


async def select_country_deutschland(
    page: Any,
    country_target: str = "Deutschland",
) -> str:
    """Locate the checkout country <select>, set it to Deutschland/Germany, and confirm."""
    country_loc = await _first_visible_locator(page, COUNTRY_SELECTORS)
    if country_loc is None:
        raise RuntimeError("Checkout country <select> control not found or not visible")

    options = await country_loc.evaluate(
        """sel => Array.from(sel.options || []).map(o => ({
            value: (o.value || '').trim(),
            text: (o.textContent || '').trim()
        }))"""
    )

    chosen_value: str | None = None
    chosen_label: str | None = None
    for opt in options:
        val_norm = normalize_suggestion_text(opt.get("value"))
        txt_norm = normalize_suggestion_text(opt.get("text"))
        if val_norm == "de" or txt_norm in _DEUTSCHLAND_ALIASES or txt_norm == normalize_suggestion_text(country_target):
            chosen_value = str(opt["value"])
            chosen_label = str(opt["text"])
            break

    if chosen_value is None:
        raise RuntimeError(f"Could not find Deutschland/DE option in country <select>: {options[:10]}")

    await country_loc.scroll_into_view_if_needed()
    box = await country_loc.bounding_box()
    if box:
        await page.mouse.move(box["x"] + box["width"] / 2.0, box["y"] + box["height"] / 2.0, steps=6)

    await country_loc.select_option(value=chosen_value)
    await asyncio.sleep(0.2)

    confirmed = await country_loc.evaluate(
        """sel => {
            const opt = sel.options[sel.selectedIndex];
            return { value: sel.value || '', text: opt ? (opt.textContent || '').trim() : '' };
        }"""
    )
    conf_val = normalize_suggestion_text(confirmed.get("value"))
    conf_txt = normalize_suggestion_text(confirmed.get("text"))
    if conf_val != normalize_suggestion_text(chosen_value) and conf_txt not in _DEUTSCHLAND_ALIASES:
        raise RuntimeError(f"Country confirmation failed: got {confirmed!r}")

    logger.info("Country set and confirmed: %s (%s)", confirmed.get("text") or chosen_label, confirmed.get("value"))
    return str(confirmed.get("text") or chosen_label or country_target)


async def scroll_checkout_form_into_view(page: Any) -> bool:
    """Scroll the checkout shipping address form (or its first input) into view."""
    for selectors in (CHECKOUT_FORM_CONTAINER_SELECTORS, COUNTRY_SELECTORS, POSTCODE_SELECTORS, STREET_SELECTORS):
        loc = await _first_visible_locator(page, selectors)
        if loc is not None:
            await loc.scroll_into_view_if_needed()
            await asyncio.sleep(0.2)
            return True
    return False


async def is_address_form_visible(page: Any) -> bool:
    """Return True when the core postal-address inputs are visible on the page."""
    postcode = await _first_visible_locator(page, POSTCODE_SELECTORS)
    street = await _first_visible_locator(page, STREET_SELECTORS)
    return postcode is not None and street is not None


async def _poll_city_autofill(
    postcode_loc: Any,
    city_loc: Any,
    *,
    total_s: float = DEFAULT_AUTOFILL_POLL_TOTAL_S,
    tick_s: float = DEFAULT_AUTOFILL_POLL_TICK_S,
) -> bool:
    """Wait briefly in short ticks for async city autofill after entering postcode."""
    steps = max(1, int(total_s / tick_s))
    change_fired = False
    for step in range(steps):
        val = ""
        with contextlib.suppress(Exception):
            val = (await city_loc.input_value()).strip()
        if val:
            return True
        if not change_fired and step >= steps // 2:
            with contextlib.suppress(Exception):
                await postcode_loc.dispatch_event("change")
            change_fired = True
        await asyncio.sleep(tick_s)
    return False


async def run_address_entry_scenario(
    page: Any,
    address: AddressData,
    *,
    suggestion_selector: str | None = None,
    letter_delay_min_s: float = DEFAULT_LETTER_DELAY_MIN_S,
    letter_delay_max_s: float = DEFAULT_LETTER_DELAY_MAX_S,
    autofill_poll_total_s: float = DEFAULT_AUTOFILL_POLL_TOTAL_S,
) -> AddressEntryResult:
    """Execute the deterministic Task 5 address-entry scenario on the checkout form.

    Order of operations:
      1. Set country = Deutschland and confirm.
      2. Click postcode input and type postcode.
      3. Check if city was autofilled by the QWFV extension.
      4. If not autofilled, type city letter by letter (500-700 ms pause) and click suggestion.
      5. Type street letter by letter (500-700 ms pause) and click suggestion.
      6. Append ' ' + house_no after street (or fill dedicated house-number input).
    """
    selectors = get_suggestion_selectors(suggestion_selector)

    # 1. Country = Deutschland
    confirmed_country = await select_country_deutschland(page, address.country)

    # 2. Postcode
    postcode_loc = await _first_visible_locator(page, POSTCODE_SELECTORS)
    if postcode_loc is None:
        raise RuntimeError("Checkout postcode input not found or not visible")

    await _mouse_move_and_click(page, postcode_loc)
    await _clear_input_with_keyboard(page, postcode_loc)
    await page.keyboard.type(address.postcode, delay=60)

    # 3. Check city autofill
    city_loc = await _first_visible_locator(page, CITY_SELECTORS)
    if city_loc is None:
        raise RuntimeError("Checkout city input not found or not visible")

    city_autofilled = await _poll_city_autofill(
        postcode_loc,
        city_loc,
        total_s=autofill_poll_total_s,
    )
    city_suggested = False

    # 4. City by letters (only if not autofilled)
    if not city_autofilled:
        logger.info("City was not autofilled after postcode '%s'; typing city letter by letter", address.postcode)
        city_suggested = await _type_by_letters_and_select(
            page,
            city_loc,
            address.city,
            suggestion_selectors=selectors,
            delay_min_s=letter_delay_min_s,
            delay_max_s=letter_delay_max_s,
        )
    else:
        logger.info("City autofilled by extension: %r", (await city_loc.input_value()).strip())

    # 5. Street by letters
    street_loc = await _first_visible_locator(page, STREET_SELECTORS)
    if street_loc is None:
        raise RuntimeError("Checkout street input not found or not visible")

    street_suggested = await _type_by_letters_and_select(
        page,
        street_loc,
        address.street,
        suggestion_selectors=selectors,
        delay_min_s=letter_delay_min_s,
        delay_max_s=letter_delay_max_s,
    )

    # 6. House number (separate input if present, otherwise append ' ' + house_no)
    house_loc = await _find_house_no_locator(page)
    house_no_appended = False
    separate_house_no_field = house_loc is not None

    if house_loc is not None:
        await _mouse_move_and_click(page, house_loc)
        await _clear_input_with_keyboard(page, house_loc)
        await page.keyboard.type(address.house_no, delay=60)
        house_no_appended = True
    else:
        await _mouse_move_and_click(page, street_loc)
        await page.keyboard.press("End")
        current_street = (await street_loc.input_value()).rstrip()
        if not current_street.endswith(address.house_no):
            prefix = "" if not current_street else " "
            await page.keyboard.type(f"{prefix}{address.house_no}", delay=60)
        house_no_appended = True

    await asyncio.sleep(0.3)

    final_values = {
        "country": confirmed_country,
        "postcode": (await postcode_loc.input_value()).strip(),
        "city": (await city_loc.input_value()).strip(),
        "street": (await street_loc.input_value()).strip(),
    }
    if house_loc is not None:
        final_values["house_no"] = (await house_loc.input_value()).strip()

    return AddressEntryResult(
        country=confirmed_country,
        city_autofilled=city_autofilled,
        city_suggested=city_suggested,
        street_suggested=street_suggested,
        house_no_appended=house_no_appended,
        separate_house_no_field=separate_house_no_field,
        final_values=final_values,
    )
