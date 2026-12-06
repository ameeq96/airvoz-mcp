"""Playwright adapter for Airvoz's public text-to-speech interface."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
from typing import AsyncIterator
from urllib.parse import urlparse

from playwright.async_api import Error, Locator, Page, Response, async_playwright, expect


_HOME = "https://airvoz.com/#ttsDemo"
_LANGUAGE_PAGES = {
    "hi-IN": "https://airvoz.com/text-to-speech/hindi",
    "ur-PK": "https://airvoz.com/text-to-speech/urdu",
}
_NAVIGATION_TIMEOUT_MS = 30_000
_CONTROL_TIMEOUT_MS = 15_000
_GENERATION_TIMEOUT_SECONDS = 90
_DOWNLOAD_TIMEOUT_MS = 30_000
_RESTRICTED_HTTP = {401, 403, 429}
_RESTRICTION_TEXT = re.compile(
    r"verify (?:that )?you(?: are|'re) human|human verification|captcha|"
    r"too many requests|rate limit|out of credits|(?:quota|credits) (?:reached|exceeded|exhausted)|"
    r"(?:daily|monthly|usage|account|generation) limit (?:reached|exceeded)|"
    r"(?:reached|exceeded) [^.\n]{0,45}(?:quota|limit)|"
    r"(?:please |must )(?:sign|log)\s*in|(?:sign|log)\s*in (?:required|to (?:continue|generate))|"
    r"access denied|unusual traffic",
    re.IGNORECASE,
)
_GENERATION_ERROR_TEXT = re.compile(
    r"error|failed|unable to|try again|something went wrong", re.IGNORECASE
)


class AirvozError(RuntimeError):
    """Airvoz did not complete an operation through its public interface."""


class AirvozRestricted(AirvozError):
    """Airvoz or a network access control refused the requested operation."""


def _airvoz_host(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and (host == "airvoz.com" or host.endswith(".airvoz.com"))


class AirvozForm:
    def __init__(self, page: Page, locale: str, scope: str):
        self.page = page
        self.scope = page.locator(scope)
        self.locale = locale
        self.editor = self.scope.locator("textarea")
        self.voice = self.scope.get_by_role("combobox", name="Voice", exact=True)
        self.options = page.get_by_role("listbox", name="Suggestions", exact=True).get_by_role(
            "option"
        )
        self.restricted_status: int | None = None

    def record_response(self, response: Response) -> None:
        if (
            response.status in _RESTRICTED_HTTP
            and _airvoz_host(response.url)
            and response.request.resource_type in {"fetch", "xhr"}
        ):
            self.restricted_status = response.status

    async def _notices(self) -> str:
        region = self.page.get_by_role("region", name="Notifications alt+T", exact=True)
        return "\n".join(await region.all_inner_texts())

    async def require_access(self, notices: str | None = None) -> None:
        if self.restricted_status is not None:
            raise AirvozRestricted(f"Airvoz refused the request (HTTP {self.restricted_status}).")
        if not _airvoz_host(self.page.url):
            raise AirvozRestricted("Airvoz redirected outside its public HTTPS site.")
        title = await self.page.title()
        if re.search(r"just a moment|attention required|access denied", title, re.IGNORECASE):
            raise AirvozRestricted("Airvoz is showing an access verification page.")
        if notices is None:
            notices = await self._notices()
        if _RESTRICTION_TEXT.search(notices):
            raise AirvozRestricted("Airvoz requires authentication or verification, or has limited access.")
        for element in await self.page.get_by_role("dialog").filter(has_text=_RESTRICTION_TEXT).all():
            if await element.is_visible():
                raise AirvozRestricted("Airvoz is showing a sign-in, verification, or usage-limit dialog.")
        verification = self.page.get_by_text(
            re.compile(r"verify (?:that )?you(?: are|'re) human|checking your browser", re.IGNORECASE)
        )
        login = self.page.get_by_role("heading", name=re.compile(r"^(?:sign|log) in\b", re.IGNORECASE))
        for element in await verification.or_(login).all():
            if await element.is_visible():
                raise AirvozRestricted("Airvoz is showing an access verification or sign-in prompt.")

    async def _expect_selection(self, attribute: str, value: str) -> None:
        try:
            await expect(self.voice).to_have_attribute(attribute, value, timeout=_CONTROL_TIMEOUT_MS)
        except AssertionError:
            await self.require_access()
            raise AirvozError(f"Airvoz did not confirm selection of {value}.") from None

    async def load(self, url: str, select_locale: bool) -> None:
        response = await self.page.goto(url, wait_until="domcontentloaded", timeout=_NAVIGATION_TIMEOUT_MS)
        if response is not None and response.status in _RESTRICTED_HTTP:
            raise AirvozRestricted(f"Airvoz refused the request (HTTP {response.status}).")
        if response is not None and response.status >= 400:
            await self.require_access()
            raise AirvozError(f"The Airvoz page returned HTTP {response.status}.")
        await self.require_access()
        await self.voice.wait_for(state="visible")
        if select_locale and await self.voice.get_attribute("data-selected-voice-locale") != self.locale:
            trigger = self.scope.locator('button[role="combobox"]:not([aria-label="Voice"])')
            await trigger.click()
            search = self.page.get_by_placeholder("Search language...", exact=True)
            await search.fill(self.locale)
            option = self.options.and_(self.page.locator(f"[data-value={json.dumps(self.locale)}]"))
            try:
                await option.click()
            except Error:
                await self.require_access()
                raise AirvozError(f"Locale {self.locale} was not found in the Airvoz picker.") from None
        await self._expect_selection("data-selected-voice-locale", self.locale)
        await self.require_access()

    async def character_limit(self) -> int:
        value = await self.editor.get_attribute("maxlength")
        if value is None or not value.isdecimal() or int(value) < 1:
            raise AirvozError("The Airvoz editor no longer advertises a valid per-request character limit.")
        return int(value)

    async def _show_voices(self) -> None:
        await self.require_access()
        await self.voice.click()
        await self.options.first.wait_for(state="visible")

    async def voices(self) -> list[dict]:
        await self._show_voices()
        options = await self.options.evaluate_all(
            "options => options.map(option => [option.getAttribute('data-value'), option.innerText])"
        )
        await self.page.keyboard.press("Escape")
        voices = []
        for voice_id, label in options:
            if not voice_id or not label.strip():
                continue
            name, *details = (field.strip() for field in label.strip().splitlines())
            description = " ".join(details).strip()
            gender = re.match(r"\((Male|Female|Neutral)\)", description, re.IGNORECASE)
            voices.append({
                "id": voice_id,
                "name": name,
                "gender": gender.group(1).lower() if gender else None,
                "description": description or None,
            })
        if not voices:
            raise AirvozError("The Airvoz voice menu did not publish any identifiable voices.")
        return voices

    async def select_voice(self, voice_id: str | None) -> str:
        await self.require_access()
        current = await self.voice.get_attribute("data-selected-voice-id")
        if voice_id is None:
            if not current:
                raise AirvozError("Airvoz did not select a default voice for this locale.")
            return current
        if voice_id == current:
            return voice_id
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", voice_id):
            raise AirvozError("Use a voice ID returned by list_voices.")
        await self._show_voices()
        option = self.options.and_(self.page.locator(f"[data-value={json.dumps(voice_id)}]"))
        if not await option.count():
            raise AirvozError(f"Voice {voice_id} is unavailable for {self.locale}. Use list_voices.")
        await option.click()
        await self._expect_selection("data-selected-voice-id", voice_id)
        return voice_id

    async def setup(self, speed: int, pitch: int, volume: int) -> None:
        await self.require_access()
        await self.scope.get_by_role("button", name="Voice Settings", exact=True).click()
        dialog = self.page.get_by_role("dialog", name="Voice Settings", exact=True)
        for name, value, min_value, max_value in (
            ("speed", speed, -50, 100),
            ("pitch", pitch, -50, 50),
            ("volume", volume, 10, 100),
        ):
            if value < min_value or value > max_value:
                raise AirvozError(f"Airvoz {name} must be between {min_value} and {max_value} percent.")
            selector = f'[aria-valuemin="{min_value}"][aria-valuemax="{max_value}"]'
            slider = dialog.get_by_role("slider").and_(dialog.locator(selector))
            await _set_slider(slider, name, value, min_value, max_value)
        await self.page.keyboard.press("Escape")
        await dialog.wait_for(state="hidden")

    async def _audio_sources(self) -> tuple[str, ...]:
        return tuple(await self.scope.locator("audio[src], audio source[src]").evaluate_all(
            "elements => elements.map(element => element.getAttribute('src')).filter(Boolean)"
        ))

    async def synthesize(self, text: str, destination: Path) -> None:
        await self.require_access()
        if not text.strip():
            raise AirvozError("Airvoz requires non-blank text.")
        limit = await self.character_limit()
        if len(text.encode("utf-16-le")) // 2 > limit:
            raise AirvozError(f"The text exceeds the Airvoz editor limit of {limit} characters.")
        await self.editor.fill(text)
        submitted_text = await self.editor.input_value()
        if submitted_text != text.replace("\r\n", "\n").replace("\r", "\n"):
            raise AirvozError("The Airvoz editor did not retain all of the supplied text.")

        generate = self.scope.get_by_role("button", name="Generate", exact=True)
        download = self.scope.get_by_role("button", name="Download audio", exact=True)
        previous_download = await download.is_visible()
        previous_sources = await self._audio_sources()
        await generate.click()

        deadline = asyncio.get_running_loop().time() + _GENERATION_TIMEOUT_SECONDS
        while asyncio.get_running_loop().time() < deadline:
            notices = await self._notices()
            await self.require_access(notices)
            if _GENERATION_ERROR_TEXT.search(notices):
                raise AirvozError("Airvoz reported an error while generating the audio.")
            if await download.is_visible() and await generate.is_visible() and await generate.is_enabled():
                sources = await self._audio_sources()
                if not previous_download or sources and sources != previous_sources:
                    break
            await asyncio.sleep(0.25)
        else:
            raise AirvozError("Airvoz did not publish a fresh audio result before the timeout.")

        async with self.page.expect_download(timeout=_DOWNLOAD_TIMEOUT_MS) as event:
            await download.click()
        result = await event.value
        try:
            await asyncio.wait_for(result.save_as(destination), timeout=_DOWNLOAD_TIMEOUT_MS / 1000)
        except TimeoutError:
            raise AirvozError("The Airvoz MP3 download did not finish before the timeout.") from None
        if not destination.is_file() or destination.stat().st_size == 0:
            raise AirvozError("Airvoz returned an empty audio download.")


async def _set_slider(slider: Locator, name: str, target: int, low: int, high: int) -> None:
    async def position() -> int:
        value = await slider.get_attribute("aria-valuenow")
        if value is None or not re.fullmatch(r"-?\d+", value):
            raise AirvozError(f"Airvoz did not report a whole-number value for {name}.")
        return int(value)

    start = await position()
    if target == start:
        return
    if target in {low, high}:
        await slider.press("Home" if target == low else "End")
    else:
        key = "ArrowRight" if target > start else "ArrowLeft"
        await slider.press(key)
        moved = await position()
        step = moved - start
        if step == 0 or (target - moved) % step:
            raise AirvozError(f"Airvoz does not support {name} {target}% with its current slider increments.")
        for _ in range((target - moved) // step):
            await slider.press(key)
    if await position() != target:
        raise AirvozError(f"Airvoz did not set {name} to {target}%.")


@asynccontextmanager
async def open_form(locale: str) -> AsyncIterator[AirvozForm]:
    """Open the selected locale through the public form and close its browser on exit."""
    if not re.fullmatch(r"[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})+", locale):
        raise AirvozError("Use an Airvoz locale code such as hi-IN, ur-PK, or en-US.")
    specialized = _LANGUAGE_PAGES.get(locale)
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch()
        except Error as exc:
            if "Executable doesn't exist" in str(exc):
                raise AirvozError("Chromium is missing. Run python -m playwright install chromium.") from None
            raise AirvozError("Playwright could not start Chromium.") from None
        try:
            page = await browser.new_page(accept_downloads=True)
            page.set_default_timeout(_CONTROL_TIMEOUT_MS)
            form = AirvozForm(page, locale, "main" if specialized else "#ttsDemo")
            page.on("response", form.record_response)
            try:
                await form.load(specialized or _HOME, select_locale=specialized is None)
                yield form
            except Error:
                if not page.is_closed() and page.url != "about:blank":
                    await form.require_access()
                raise AirvozError("The Airvoz page did not finish loading or a required control changed.") from None
        finally:
            await browser.close()
