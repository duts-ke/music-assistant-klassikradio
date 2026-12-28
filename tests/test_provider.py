"""Tests of the provider on real answers of its API (tests/fixtures), loaded by a real server."""

import asyncio
import importlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from music_assistant_models.enums import MediaType, ProviderTier, StreamType
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    UnplayableMediaError,
)
from music_assistant_models.media_items import BrowseFolder, Radio

from music_assistant.mass import MusicAssistant
from tests import DOMAIN

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant.providers.klassikradio.provider import KlassikRadioProvider

FIXTURES = Path(__file__).parent / "fixtures"
PIANO_JAZZ = "43"
PAGE = '<script>window.__APP_CONFIG__ = {\n    "API_KEY": "public-key",\n};</script>'


def _fixture(name: str) -> Any:
    """Return an answer of the API that was recorded."""
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def _answer(path: str) -> Any:
    """Answer an API path from the fixtures; categories without a fixture are empty."""
    if path.startswith("private/catalogue"):
        return _fixture("catalogue")
    if path.startswith("private/songs/"):
        return _fixture("songs")
    if path.startswith("private/song-url/"):
        return _fixture("song_url")
    slug = path.removeprefix("private/category/")
    if slug == "recently-played":
        return {key: value for key, value in _fixture("category_jazz").items() if key != "slug"}
    if (FIXTURES / f"category_{slug}.json").exists():
        return _fixture(f"category_{slug}")
    return {"slug": slug, "categories": [], "stations": []}


@pytest.fixture
def module(mass: MusicAssistant) -> Any:
    """Return the module of the provider, which the server imported when it started."""
    return importlib.import_module(f"music_assistant.providers.{DOMAIN}.provider")


@pytest.fixture
def calls(module: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answer the web player and its API from the fixtures; return the paths asked for."""
    asked: list[str] = []

    async def page(self: KlassikRadioProvider) -> str:
        return PAGE

    async def request(
        self: KlassikRadioProvider, method: str, path: str, accept: str = "", **kwargs: Any
    ) -> Any:
        if path == "login_check":
            return {"token": "jwt", "user_profile": {"subscription": {"type": "premium"}}}
        asked.append(path)
        return _answer(path)

    monkeypatch.setattr(module.KlassikRadioProvider, "_load_page", page)
    monkeypatch.setattr(module.KlassikRadioProvider, "_request", request)
    return asked


@pytest.fixture
async def provider(mass: MusicAssistant, module: Any, calls: list[str]) -> KlassikRadioProvider:
    """Return the provider, set up through its setup flow with an account the API accepts."""
    step = await mass.config.setup_provider(DOMAIN)
    step = await mass.config.submit_setup_flow(
        step.flow_id, {"username": "listener", "password": "secret"}
    )
    assert step.result is not None
    prov = mass.get_provider(step.result["instance_id"])
    assert isinstance(prov, module.KlassikRadioProvider)
    calls.clear()
    return prov


class Service:
    """The web player and its API on a local server, for the code that makes the calls."""

    def __init__(self) -> None:
        """Start without a login."""
        self.logins = 0
        self.token = ""
        self.song_calls: list[tuple[str | None, str | None]] = []
        self.busy = 0

    async def page(self, request: web.Request) -> web.Response:
        """Return the page that holds the client key."""
        return web.Response(text=PAGE)

    async def login(self, request: web.Request) -> web.Response:
        """Hand out a new token for the right password."""
        self.logins += 1
        account = {"username": "listener", "password": "secret"}
        if request.headers.get("X-API-KEY") != "public-key" or await request.json() != account:
            return web.Response(status=401)
        self.token = f"jwt-{self.logins}"
        return web.json_response({"token": self.token})

    async def songs(self, request: web.Request) -> web.Response:
        """Return songs to a call with the key and the current token, unless busy."""
        headers = request.headers
        self.song_calls.append((headers.get("X-API-KEY"), headers.get("Authorization")))
        if self.song_calls[-1] != ("public-key", f"Bearer {self.token}"):
            return web.Response(status=401)
        if self.busy:
            self.busy -= 1
            return web.Response(status=429, headers={"Retry-After": "0"})
        return web.json_response(_fixture("songs"))


@pytest.fixture
async def service(module: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Service]:
    """Run the service on a local server and point the provider at it."""
    fake = Service()
    app = web.Application()
    app.router.add_get("/en", fake.page)
    app.router.add_post("/en/api/login_check", fake.login)
    app.router.add_get("/en/api/private/songs/{station}", fake.songs)
    async with TestServer(app) as server:
        site = str(server.make_url("")).rstrip("/")
        monkeypatch.setattr(module, "SITE", site)
        monkeypatch.setattr(module, "API", f"{site}/en/api")
        yield fake


async def _set_up(mass: MusicAssistant, password: str) -> Any:
    """Go through the setup flow; return the provider, or None when it was refused."""
    step = await mass.config.setup_provider(DOMAIN)
    step = await mass.config.submit_setup_flow(
        step.flow_id, {"username": "listener", "password": password}
    )
    return mass.get_provider(step.result["instance_id"]) if step.result else None


async def test_wrong_password_is_refused(mass: MusicAssistant, service: Service) -> None:
    """The setup does not finish with a password the service refuses."""
    assert await _set_up(mass, "wrong") is None
    assert service.logins == 1


async def test_calls_send_key_and_token(mass: MusicAssistant, service: Service) -> None:
    """A call carries the client key and the token of the login."""
    provider = await _set_up(mass, "secret")
    assert len(await provider.get_dynamic_radio_tracks(PIANO_JAZZ)) == 6
    assert service.song_calls == [("public-key", "Bearer jwt-1")]


async def test_expired_token_is_replaced(mass: MusicAssistant, service: Service) -> None:
    """A call the service answers with 401 logs in again and is repeated with the new token."""
    provider = await _set_up(mass, "secret")
    service.token = "expired"
    assert await provider.get_dynamic_radio_tracks(PIANO_JAZZ)
    assert [token for _, token in service.song_calls] == ["Bearer jwt-1", "Bearer jwt-2"]


async def test_busy_service_is_asked_again(mass: MusicAssistant, service: Service) -> None:
    """A call the service answers with 429 is retried."""
    provider = await _set_up(mass, "secret")
    provider.throttler.initial_backoff = 0
    service.busy = 1
    assert await provider.get_dynamic_radio_tracks(PIANO_JAZZ)
    assert len(service.song_calls) == 2


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_login_reads_api_key_and_subscription(provider: KlassikRadioProvider) -> None:
    """The setup logged in: the client key comes from the page, premium from the account."""
    assert provider._api_key == "public-key"
    assert provider._token == "jwt"
    assert provider.premium


async def test_browse_root_is_one_request(provider: KlassikRadioProvider, calls: list[str]) -> None:
    """The root lists the categories of the home page without opening each of them."""
    items = await provider.browse("klassikradio://")
    assert all(isinstance(item, BrowseFolder) for item in items)
    assert items[0].name == "Live Stations"
    assert items[0].path == "klassikradio://radio-stations"
    assert calls == ["private/catalogue?platform=web"]


async def test_browsed_category_gives_the_root_its_picture(provider: KlassikRadioProvider) -> None:
    """A category that was opened shows its picture at the root."""
    items = await provider.browse("klassikradio://")
    # the list of categories has no pictures, so all start with the generic one of the service
    assert all(item.image and "/fallback/" in item.image.path for item in items)
    await provider.browse("klassikradio://radio-stations")
    image = (await provider.browse("klassikradio://"))[0].image
    assert image
    assert image.path.endswith(".jpg")
    assert "/fallback/" not in image.path


async def test_browse_category_without_slug(provider: KlassikRadioProvider) -> None:
    """A category whose answer lacks its slug opens and still gives the root its picture."""
    assert await provider.browse("klassikradio://recently-played")
    folders = await provider.browse("klassikradio://")
    image = next(f for f in folders if f.item_id == "recently-played").image
    assert image
    assert "/fallback/" not in image.path


async def test_recently_played_is_not_cached(
    provider: KlassikRadioProvider, calls: list[str]
) -> None:
    """The recently played stations are asked for on every visit, other categories once."""
    for slug in ("recently-played", "jazz"):
        await provider.browse(f"klassikradio://{slug}")
        await asyncio.sleep(0.1)  # the server stores a result in its cache in the background
        await provider.browse(f"klassikradio://{slug}")
    assert calls.count("private/category/recently-played") == 2
    assert calls.count("private/category/jazz") == 1


async def test_browse_category_group_lists_sub_categories(provider: KlassikRadioProvider) -> None:
    """A group of categories lists its sub categories with their pictures."""
    items = await provider.browse("klassikradio://moods")
    assert items
    assert all(isinstance(item, BrowseFolder) for item in items)
    assert items[0].path.startswith("klassikradio://moods/")
    assert all(item.image and "/images/categories/" in item.image.path for item in items)


async def test_browse_category_lists_stations(provider: KlassikRadioProvider) -> None:
    """A category lists its stations."""
    items = await provider.browse("klassikradio://moods/jazz")
    assert all(isinstance(item, Radio) for item in items)
    smooth = next(item for item in items if item.name == "Smooth Jazz")
    assert smooth.metadata.images
    assert next(iter(smooth.provider_mappings)).available


async def test_station_lookup_asks_nothing(
    provider: KlassikRadioProvider, calls: list[str]
) -> None:
    """A station that was browsed is found again without a request, never by a walk."""
    await provider.browse("klassikradio://moods/jazz")
    calls.clear()
    assert (await provider.get_radio(PIANO_JAZZ)).name
    assert calls == []
    with pytest.raises(MediaNotFoundError):
        await provider.get_radio("999999")
    assert calls == []


async def test_known_stations_survive_a_restart(
    mass: MusicAssistant, provider: KlassikRadioProvider
) -> None:
    """The stations that were browsed are kept, so the library plays after a restart."""
    await provider.browse("klassikradio://moods/jazz")
    await mass.unload_provider(provider.instance_id)
    await mass.load_provider(provider.instance_id)
    again = mass.get_provider(provider.instance_id)
    assert isinstance(again, type(provider))
    assert (await again.get_radio(PIANO_JAZZ)).name


@pytest.mark.parametrize("persistent", [True, False], ids=["current", "stored by 0.1.2"])
async def test_known_stations_survive_a_cleared_cache(
    mass: MusicAssistant, provider: KlassikRadioProvider, *, persistent: bool
) -> None:
    """Clearing the cache, as the server does when any provider is removed, keeps the stations."""
    await provider.browse("klassikradio://moods/jazz")
    if not persistent:
        known = await mass.cache.get("known", provider=provider.instance_id)
        await mass.cache.set("known", known, provider=provider.instance_id)
        await mass.unload_provider(provider.instance_id)
        await mass.load_provider(provider.instance_id)
    await mass.cache.clear()
    await mass.unload_provider(provider.instance_id)
    await mass.load_provider(provider.instance_id)
    again = mass.get_provider(provider.instance_id)
    assert isinstance(again, type(provider))
    assert (await again.get_radio(PIANO_JAZZ)).name


async def test_removed_provider_forgets_its_stations(
    mass: MusicAssistant, provider: KlassikRadioProvider
) -> None:
    """Removing the provider leaves none of its stations in the cache."""
    await provider.browse("klassikradio://moods/jazz")
    assert await mass.cache.get("known", provider=provider.instance_id)
    await mass.config.remove_provider_config(provider.instance_id)
    assert await mass.cache.get("known", provider=provider.instance_id) is None


async def test_live_station_streams_its_url(provider: KlassikRadioProvider) -> None:
    """A live station streams from the address the API gives, without its tracking context."""
    await provider.browse("klassikradio://radio-stations")
    details = await provider.get_stream_details("1", MediaType.RADIO)
    assert details.stream_type == StreamType.HTTP
    assert details.path == "https://stream.klassikradio.de/klr-select/aac-128/select"


async def test_premium_channel_is_a_dynamic_radio(provider: KlassikRadioProvider) -> None:
    """A premium channel plays as its songs, not as a stream."""
    await provider.browse("klassikradio://moods/jazz")
    radio = await provider.get_radio(PIANO_JAZZ)
    assert radio.is_dynamic
    assert next(iter(radio.provider_mappings)).available
    with pytest.raises(UnplayableMediaError):
        await provider.get_stream_details(PIANO_JAZZ, MediaType.RADIO)


async def test_premium_channel_needs_premium(provider: KlassikRadioProvider) -> None:
    """A free account sees a premium channel as unavailable."""
    await provider.browse("klassikradio://moods/jazz")
    provider.premium = False
    radio = await provider.get_radio(PIANO_JAZZ)
    assert not next(iter(radio.provider_mappings)).available


async def test_premium_channel_plays_its_songs(
    provider: KlassikRadioProvider, calls: list[str]
) -> None:
    """The songs of a premium channel come with their details and a stream."""
    tracks = await provider.get_dynamic_radio_tracks(PIANO_JAZZ)
    assert len(tracks) == 6
    stardust = tracks[0]
    assert (stardust.item_id, stardust.name, stardust.duration) == ("88647", "Stardust", 189)
    assert [artist.name for artist in stardust.artists] == ["Eric Rowland"]
    assert stardust.album
    assert stardust.album.name == "Stardust - Single"
    assert stardust.metadata.images
    # a song with several composers
    assert [artist.name for artist in tracks[4].artists] == ["Jan Lundgren Trio", "Jan Lundgren"]
    assert (await provider.get_track("88647")).name == "Stardust"
    # Music Assistant looks up the artists and album of a track it plays
    assert (await provider.get_artist(stardust.artists[0].item_id)).name == "Eric Rowland"
    assert (await provider.get_album(stardust.album.item_id)).name == "Stardust - Single"
    assert [t.name for t in await provider.get_album_tracks("Stardust - Single")] == ["Stardust"]

    details = await provider.get_stream_details("88647", MediaType.TRACK)
    assert details.stream_type == StreamType.HTTP
    assert details.path.startswith("https://10024.dl.audalaxy.cloud/")
    assert details.duration == 189
    assert "private/song-url/88647/320" in calls


async def test_served_songs_are_kept_within_a_limit(
    provider: KlassikRadioProvider, module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endless channel does not grow the memory: the oldest songs are forgotten."""
    monkeypatch.setattr(module, "MAX_SONGS", 3)
    await provider.get_dynamic_radio_tracks(PIANO_JAZZ)
    assert len(provider._songs) == 3
    with pytest.raises(MediaNotFoundError):
        await provider.get_track("88647")


async def test_unknown_song(provider: KlassikRadioProvider) -> None:
    """A song no channel served is not found."""
    with pytest.raises(MediaNotFoundError):
        await provider.get_track("1")


async def test_search_finds_browsed_stations_by_name(provider: KlassikRadioProvider) -> None:
    """Search covers the stations that were browsed, without a request."""
    assert not (await provider.search("smooth", [MediaType.RADIO])).radio
    await provider.browse("klassikradio://moods/jazz")
    results = await provider.search("smooth", [MediaType.RADIO])
    assert [radio.name for radio in results.radio] == ["Smooth Jazz"]


async def test_expired_token_logs_in_once(
    provider: KlassikRadioProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calls that run into the same expired token log in once between them."""
    expired = {"jwt": True}
    logins = AsyncMock(side_effect=lambda: setattr(provider, "_token", "fresh"))

    async def request(method: str, path: str, accept: str = "") -> Any:
        if expired.get(provider._token or ""):
            raise LoginFailed("expired")
        return {"ok": path}

    monkeypatch.setattr(provider, "_login", logins)
    monkeypatch.setattr(provider, "_request", request)
    answers = await asyncio.gather(provider._get("a"), provider._get("b"), provider._get("c"))
    assert list(answers) == [{"ok": "a"}, {"ok": "b"}, {"ok": "c"}]
    logins.assert_awaited_once()


async def test_refused_login_unloads_the_provider(
    mass: MusicAssistant, provider: KlassikRadioProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login that is refused later on, as after a new password, stops the provider."""
    monkeypatch.setattr(provider, "_request", AsyncMock(side_effect=LoginFailed("refused")))
    with pytest.raises(LoginFailed):
        await provider.get_dynamic_radio_tracks(PIANO_JAZZ)
    async with asyncio.timeout(10):
        while mass.get_provider(provider.instance_id):  # noqa: ASYNC110 - the server has no event for it
            await asyncio.sleep(0.1)


def _response(status: int, headers: dict[str, str] | None = None) -> MagicMock:
    """Return the answer of the service with the given status."""
    response = MagicMock(spec=aiohttp.ClientResponse)
    response.status = status
    response.headers = headers or {}
    response.raise_for_status.side_effect = aiohttp.ClientResponseError(
        MagicMock(), (), status=status
    )
    return response


def test_rate_limit_is_honored(module: Any) -> None:
    """A 429 raises the rate limit with the wait the service asks for."""
    with pytest.raises(RateLimited) as limited:
        module.KlassikRadioProvider._check_status(_response(429, {"Retry-After": "30"}))
    assert limited.value.backoff_time == 30


def test_a_refusal_is_not_retried(module: Any) -> None:
    """A server error may pass; a refusal would only repeat."""
    _unavailable = module._unavailable
    error = aiohttp.ClientResponseError(MagicMock(), (), status=503)
    assert isinstance(_unavailable(error), ResourceTemporarilyUnavailable)
    error = aiohttp.ClientResponseError(MagicMock(), (), status=404)
    assert not isinstance(_unavailable(error), ResourceTemporarilyUnavailable)
