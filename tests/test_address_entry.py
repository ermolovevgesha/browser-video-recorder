from __future__ import annotations

import asyncio
import concurrent.futures
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import async_playwright

import address_entry as ae


def _run_coro(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _find_chromium_executable() -> str | None:
    for candidate in (
        "/run/current-system/sw/bin/chromium",
        "/usr/bin/chromium",
        "/usr/bin/google-chrome",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def test_get_suggestion_selectors_orders_custom_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QWFV_SUGGESTION_SELECTOR", ".custom-env-opt")
    sels = ae.get_suggestion_selectors(".explicit-opt")
    assert sels[0] == ".explicit-opt"
    assert sels[1] == ".custom-env-opt"
    assert sels[2] == ae.QWFV_SUGGESTION_SELECTOR
    assert "[role='option']" in sels


def test_is_suggestion_match_and_index_precision() -> None:
    assert ae.is_suggestion_match("  Berlin  ", "berlin")
    assert ae.is_suggestion_match("10115 Berlin", "Berlin")
    assert ae.is_suggestion_match("Be<b>rlin</b>", "Berlin", option_val="Berlin")
    assert not ae.is_suggestion_match("Berlinchen", "Berlin")

    idx = ae.find_matching_option_index(
        [("Berlinchen", None), ("Berlin", "Berlin"), ("Berlin-Mitte", None)],
        "berlin",
    )
    assert idx == 1


def _build_mock_checkout_html(*, autofill_city: bool, separate_house_no: bool) -> str:
    autofill_js = (
        """
        document.getElementById('shipping-postcode').addEventListener('input', (e) => {
          if (e.target.value.trim() === '10115') {
            setTimeout(() => {
              document.getElementById('shipping-city').value = 'Berlin';
            }, 150);
          }
        });
        """
        if autofill_city
        else ""
    )
    house_input_html = (
        '<label>Hausnummer <input id="shipping-houseno" name="housenumber" type="text" /></label>'
        if separate_house_no
        else ""
    )
    return f"""<!doctype html>
<html lang="de">
<head><meta charset="utf-8"><title>Mock Magento Checkout</title></head>
<body>
  <form class="form-shipping-address" id="checkout-step-shipping">
    <label>Land
      <select id="shipping-country_id" name="country_id">
        <option value="AT">Österreich</option>
        <option value="DE">Deutschland</option>
        <option value="CH">Schweiz</option>
      </select>
    </label>
    <label>PLZ <input id="shipping-postcode" name="postcode" type="text" /></label>
    <label>Stadt
      <input id="shipping-city" name="city" type="text" />
      <div id="city-suggestions" class="q-autocomplete-suggestions" style="display:none;">
        <div class="q-autocomplete-container"></div>
      </div>
    </label>
    <label>Straße
      <input id="shipping-street0" name="street[0]" type="text" />
      <ul id="street-suggestions" role="listbox" style="display:none;"></ul>
    </label>
    {house_input_html}
    <input id="customer-email" name="username" type="email" />
  </form>
  <script>
    {autofill_js}
    const cityInput = document.getElementById('shipping-city');
    const cityBox = document.getElementById('city-suggestions');
    const cityList = cityBox.querySelector('.q-autocomplete-container');
    cityInput.addEventListener('input', () => {{
      const v = cityInput.value.trim().toLowerCase();
      cityList.innerHTML = '';
      if (v.length >= 2 && 'münchen'.startsWith(v)) {{
        const item = document.createElement('div');
        item.className = 'q-autocomplete-suggestion';
        item.setAttribute('val', 'München');
        item.textContent = 'München';
        item.addEventListener('mousedown', () => {{
          cityInput.value = 'München';
          cityBox.style.display = 'none';
        }});
        cityList.appendChild(item);
        cityBox.style.display = 'block';
      }}
    }});

    const streetInput = document.getElementById('shipping-street0');
    const streetList = document.getElementById('street-suggestions');
    streetInput.addEventListener('input', () => {{
      const v = streetInput.value.trim().toLowerCase();
      streetList.innerHTML = '';
      if (v.length >= 2 && 'friedrichstraße'.startsWith(v)) {{
        const opt = document.createElement('li');
        opt.setAttribute('role', 'option');
        opt.textContent = 'Friedrichstraße';
        opt.addEventListener('click', () => {{
          streetInput.value = 'Friedrichstraße';
          streetList.style.display = 'none';
        }});
        streetList.appendChild(opt);
        streetList.style.display = 'block';
      }}
    }});
  </script>
</body>
</html>"""


def test_address_entry_autofill_city_and_append_house_no(tmp_path: Path) -> None:
    async def _run() -> None:
        launch_args: dict[str, object] = {"headless": True, "args": ["--no-sandbox"]}
        if exe := _find_chromium_executable():
            launch_args["executable_path"] = exe

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(**launch_args)
            page = await browser.new_page(viewport={"width": 1280, "height": 720})
            await page.set_content(_build_mock_checkout_html(autofill_city=True, separate_house_no=False))

            video_path = tmp_path / "checkout_autofill.webm"
            await page.screencast.show_actions(cursor="pointer", duration=200)
            await page.screencast.start(path=str(video_path), size={"width": 1280, "height": 720})
            try:
                res = await ae.run_address_entry_scenario(
                    page,
                    ae.AddressData(
                        postcode="10115",
                        city="Berlin",
                        street="Friedrichstraße",
                        house_no="12",
                    ),
                    letter_delay_min_s=0.02,
                    letter_delay_max_s=0.03,
                    autofill_poll_total_s=0.8,
                )
            finally:
                await page.screencast.stop()
                await browser.close()

            assert res.country == "Deutschland"
            assert res.city_autofilled is True
            assert res.city_suggested is False
            assert res.street_suggested is True
            assert res.separate_house_no_field is False
            assert res.final_values["postcode"] == "10115"
            assert res.final_values["city"] == "Berlin"
            assert res.final_values["street"] == "Friedrichstraße 12"
            assert video_path.is_file() and video_path.stat().st_size > 0

    _run_coro(_run())


def test_address_entry_city_by_letters_and_separate_house_no() -> None:
    async def _run() -> None:
        launch_args: dict[str, object] = {"headless": True, "args": ["--no-sandbox"]}
        if exe := _find_chromium_executable():
            launch_args["executable_path"] = exe

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(**launch_args)
            page = await browser.new_page(viewport={"width": 1280, "height": 720})
            await page.set_content(_build_mock_checkout_html(autofill_city=False, separate_house_no=True))

            res = await ae.run_address_entry_scenario(
                page,
                ae.AddressData(
                    postcode="80331",
                    city="München",
                    street="Friedrichstraße",
                    house_no="7a",
                ),
                letter_delay_min_s=0.02,
                letter_delay_max_s=0.03,
                autofill_poll_total_s=0.3,
            )
            await browser.close()

            assert res.city_autofilled is False
            assert res.city_suggested is True
            assert res.street_suggested is True
            assert res.separate_house_no_field is True
            assert res.final_values["city"] == "München"
            assert res.final_values["street"] == "Friedrichstraße"
            assert res.final_values["house_no"] == "7a"

    _run_coro(_run())
