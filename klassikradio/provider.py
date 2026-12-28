"""Klassik Radio Plus music provider for Music Assistant."""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any

import aiohttp
from music_assistant_models.enums import ContentType, ImageType, MediaType, StreamType
from music_assistant_models.errors import (
    LoginFailed,
    MediaNotFoundError,
    ProviderUnavailableError,
    RateLimited,
    ResourceTemporarilyUnavailable,
    UnplayableMediaError,
)
from music_assistant_models.media_items import (
    Album,
    Artist,
    AudioFormat,
    BrowseFolder,
    ItemMapping,
    MediaItemImage,
    MediaItemType,
    ProviderMapping,
    Radio,
    SearchResults,
    Track,
    UniqueList,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.constants import CONF_PASSWORD, CONF_USERNAME
from music_assistant.controllers.cache import use_cache
from music_assistant.helpers.throttle_retry import (
    ThrottlerManager,
    parse_retry_after,
    throttle_with_retries,
)
from music_assistant.models.music_provider import MusicProvider

SITE = "https://klassikradioplus.de"
API = f"{SITE}/en/api"
TIMEOUT = aiohttp.ClientTimeout(total=15)
# the API answers in other shapes for other versions, these are the ones the web player asks for
ACCEPT_V2 = "application/vnd.krs.api+json;version=2.0"
ACCEPT_V3 = "application/vnd.krs.api+json;version=3.0"
CATALOGUE_CACHE_SECONDS = 6 * 3600
# changes with every station the user plays, so it is never served from the cache
RECENTLY_PLAYED = "recently-played"
# the stations and category pictures seen while browsing, kept for the lookups of the library
KNOWN_CACHE_KEY = "known"
KNOWN_CACHE_SECONDS = 10 * 365 * 24 * 3600
# the service's own picture for a category without one
FALLBACK_IMAGE = "https://krs3.fra1.cdn.digitaloceanspaces.com/images/fallback/krs-category.jpg"
# the songs premium channels served, kept to look them up again
MAX_SONGS = 500


def _unavailable(err: aiohttp.ClientResponseError) -> Exception:
    """Return the error for a refused call: a server error may pass, a refusal would only repeat."""
    if err.status >= 500:
        return ResourceTemporarilyUnavailable(f"Klassik Radio Plus is unavailable: {err}")
    return ProviderUnavailableError(f"Klassik Radio Plus refused the request: {err}")


class KlassikRadioProvider(MusicProvider):
    """Klassik Radio Plus music provider for Music Assistant."""

    _api_key: str
    _token: str | None = None
    premium: bool = False

    async def handle_async_init(self) -> None:
        """Log in, which also checks the credentials."""
        # the web player has no stated limit, so keep to a polite pace of our own
        self.throttler = ThrottlerManager(
            rate_limit=5, period=1, retry_attempts=3, initial_backoff=2
        )
        self._songs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._login_lock = asyncio.Lock()
        known = await self.mass.cache.get(KNOWN_CACHE_KEY, provider=self.instance_id) or {}
        self._stations: dict[str, dict[str, Any]] = known.get("stations", {})
        self._images: dict[str, str] = known.get("images", {})
        if known:
            # versions up to 0.1.2 stored it as an entry that goes when the cache is cleared
            await self._store_known()
        await self._login()

    async def unload(self, is_removed: bool = False) -> None:  # noqa: FBT001, FBT002 - as the server declares it
        """
        Forget the known stations when the provider is removed.

        :param is_removed: Whether the provider is removed from the configuration.
        """
        if is_removed:
            await self.mass.cache.delete(KNOWN_CACHE_KEY, provider=self.instance_id)
        await super().unload(is_removed)

    @property
    def max_concurrent_streams(self) -> None:
        """Allow unlimited concurrent upstream source streams."""
        return None

    @property
    def supported_media_types(self) -> set[MediaType]:
        """Return the media types this provider can serve."""
        return {MediaType.RADIO, MediaType.TRACK}

    async def browse(self, path: str) -> Sequence[MediaItemType | ItemMapping | BrowseFolder]:
        """
        Return the categories of the catalogue, or the sub categories and stations of one.

        :param path: The path to browse: the root, or the slug of a category as last part.
        """
        slug = path.partition("://")[2].rstrip("/").rpartition("/")[2]
        if not slug:
            # one request: the pictures of the categories are only known once they were opened
            return [
                self._folder(path, item)
                for item in await self._fetch_catalogue()
                if item.get("itemType") == "category"
            ]
        if slug == RECENTLY_PLAYED:
            category = await self._load_category(slug)
        else:
            category = await self._fetch_category(slug)
        await self._remember(slug, category)
        return [
            *(self._folder(path, sub) for sub in category.get("categories") or []),
            *(self._parse_radio(station) for station in category.get("stations") or []),
        ]

    async def get_radio(self, prov_radio_id: str) -> Radio:
        """
        Return the details of a station.

        :param prov_radio_id: The id of the station.
        """
        return self._parse_radio(await self._get_station(prov_radio_id))

    async def get_dynamic_radio_tracks(self, prov_radio_id: str) -> list[Track]:
        """
        Return the next songs a premium channel plays.

        :param prov_radio_id: The id of the station.
        """
        songs = await self._get(f"private/songs/{prov_radio_id}")
        if not songs:
            # an empty batch would end the queue, which is not what an endless channel does
            raise MediaNotFoundError(
                f"Klassik Radio Plus sent no songs for station {prov_radio_id}"
            )
        for song in songs:
            self._songs[str(song["song_id"])] = song
            self._songs.move_to_end(str(song["song_id"]))
        while len(self._songs) > MAX_SONGS:
            self._songs.popitem(last=False)
        return [self._parse_track(song) for song in songs]

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """
        Return an artist of a song, which the API only names.

        :param prov_artist_id: The name of the artist, which stands in for an id.
        """
        return Artist(
            provider=self.instance_id,
            item_id=prov_artist_id,
            name=prov_artist_id,
            provider_mappings={self._mapping(prov_artist_id)},
        )

    async def get_album(self, prov_album_id: str) -> Album:
        """
        Return the album of a song, which the API only names.

        :param prov_album_id: The name of the album, which stands in for an id.
        """
        return Album(
            provider=self.instance_id,
            item_id=prov_album_id,
            name=prov_album_id,
            provider_mappings={self._mapping(prov_album_id)},
        )

    async def get_album_tracks(self, prov_album_id: str) -> list[Track]:
        """
        Return the songs of an album that premium channels served since start.

        :param prov_album_id: The name of the album, which stands in for an id.
        """
        return [
            self._parse_track(s) for s in self._songs.values() if s.get("album") == prov_album_id
        ]

    def _mapping(self, item_id: str) -> ProviderMapping:
        """Return the mapping of an item of this provider."""
        return ProviderMapping(
            item_id=item_id, provider_domain=self.domain, provider_instance=self.instance_id
        )

    async def get_track(self, prov_track_id: str) -> Track:
        """
        Return a song a premium channel served.

        :param prov_track_id: The id of the song.
        """
        # shortcut: the API has no lookup by song id, so only songs served since start are known
        if (song := self._songs.get(prov_track_id)) is None:
            raise MediaNotFoundError(f"Unknown song: {prov_track_id}")
        return self._parse_track(song)

    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """
        Search the stations that were seen while browsing by name.

        :param search_query: The text to find in the station names.
        :param media_types: The media types to search for.
        :param limit: The maximum number of stations to return.
        """
        results = SearchResults()
        query = search_query.lower().strip()
        if MediaType.RADIO not in media_types or not query:
            return results
        matches = [
            station for station in self._stations.values() if query in station["title"].lower()
        ]
        results.radio = [self._parse_radio(station) for station in matches[:limit]]
        return results

    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """
        Return the stream of a station.

        :param item_id: The id of the station.
        :param media_type: The media type of the item, only radio is offered.
        """
        if media_type == MediaType.TRACK:
            return await self._song_stream_details(item_id)
        if media_type != MediaType.RADIO:
            raise UnplayableMediaError(f"Unsupported media type: {media_type}")
        station = await self._get_station(item_id)
        if not station.get("stream_url"):
            # premium channels play as their songs, through get_dynamic_radio_tracks
            raise UnplayableMediaError(f"{station['title']} has no stream")
        return StreamDetails(
            item_id=item_id,
            provider=self.instance_id,
            audio_format=AudioFormat(content_type=ContentType.AAC, bit_rate=128, channels=2),
            media_type=MediaType.RADIO,
            stream_type=StreamType.HTTP,
            path=station["stream_url"],
            allow_seek=False,
            can_seek=False,
            duration=0,
        )

    async def _song_stream_details(self, song_id: str) -> StreamDetails:
        """Return the stream of a song: a signed download of an AAC file in MP4, valid for hours."""
        song = self._songs.get(song_id) or {}
        answer = await self._get(f"private/song-url/{song_id}/320")
        if not isinstance(answer, dict) or not answer.get("url"):
            raise UnplayableMediaError(f"Klassik Radio Plus sent no file for song {song_id}")
        duration = int(song.get("cut_length") or 0) // 1000
        return StreamDetails(
            item_id=song_id,
            provider=self.instance_id,
            audio_format=AudioFormat(
                content_type=ContentType.MP4, codec_type=ContentType.AAC, bit_rate=320
            ),
            media_type=MediaType.TRACK,
            stream_type=StreamType.HTTP,
            path=answer["url"],
            duration=duration,
            can_seek=bool(duration),
            allow_seek=bool(duration),
        )

    async def _get_station(self, station_id: str) -> dict[str, Any]:
        """Return one station seen while browsing, or raise."""
        # the API has no lookup by id and the catalogue is not walked for one action
        station = self._stations.get(station_id)
        if station is None:
            raise MediaNotFoundError(
                f"Unknown station {station_id}: open its category under Browse once"
            )
        return station

    async def _remember(self, slug: str, category: dict[str, Any]) -> None:
        """Keep the stations and the picture of a category that was opened."""
        stations = {str(s["id"]): s for s in category.get("stations") or []}
        image = self._category_image(category)
        if stations.items() <= self._stations.items() and (
            image is None or self._images.get(slug) == image.path
        ):
            return
        self._stations.update(stations)
        if image is not None:
            self._images[slug] = image.path
        await self._store_known()

    async def _store_known(self) -> None:
        """Store the known stations and pictures, which the library needs after a restart."""
        await self.mass.cache.set(
            KNOWN_CACHE_KEY,
            {"stations": self._stations, "images": self._images},
            expiration=KNOWN_CACHE_SECONDS,
            provider=self.instance_id,
            # the server clears its cache whenever any provider is removed
            persistent=True,
        )

    @use_cache(CATALOGUE_CACHE_SECONDS, allow_expired_cache=True)
    async def _fetch_catalogue(self) -> list[dict[str, Any]]:
        """Return the items of the home page: categories and banners."""
        return list(await self._get("private/catalogue?platform=web", ACCEPT_V3))

    @use_cache(CATALOGUE_CACHE_SECONDS, allow_expired_cache=True)
    async def _fetch_category(self, slug: str) -> dict[str, Any]:
        """Return a category with its sub categories and stations, from the cache if it can."""
        return await self._load_category(slug)

    async def _load_category(self, slug: str) -> dict[str, Any]:
        """Return a category with its sub categories and stations as they are now."""
        return dict(await self._get(f"private/category/{slug}", ACCEPT_V2))

    def _folder(self, path: str, category: dict[str, Any]) -> BrowseFolder:
        """Return the browse folder of a category."""
        return BrowseFolder(
            item_id=category["slug"],
            provider=self.instance_id,
            path=f"{path}{category['slug']}"
            if path.endswith("/")
            else f"{path}/{category['slug']}",
            name=category["title"],
            image=self._category_image(category) or self._known_image(category["slug"]),
        )

    def _known_image(self, slug: str) -> MediaItemImage:
        """Return the picture of a category that was opened before, else the generic one."""
        return MediaItemImage(
            provider=self.instance_id,
            type=ImageType.THUMB,
            path=self._images.get(slug, FALLBACK_IMAGE),
            remotely_accessible=True,
        )

    def _category_image(self, category: dict[str, Any]) -> MediaItemImage | None:
        """Return the picture of a category: its own, else that of its first station or sub category."""
        candidates = [
            category.get("image"),
            *(item.get("image") for item in category.get("stations") or []),
            *(item.get("image") for item in category.get("categories") or []),
        ]
        # the station's generic category picture says nothing about the category
        url = next((u for u in candidates if u and "/fallback/" not in u), None)
        if not url:
            return None
        return MediaItemImage(
            provider=self.instance_id, type=ImageType.THUMB, path=url, remotely_accessible=True
        )

    def _parse_radio(self, station: dict[str, Any]) -> Radio:
        """Return the radio item of a station."""
        station_id = str(station["id"])
        radio = Radio(
            provider=self.instance_id,
            item_id=station_id,
            name=station["title"],
            provider_mappings={
                ProviderMapping(
                    item_id=station_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    # premium channels only play for premium accounts
                    available=bool(station.get("stream_url")) or self.premium,
                )
            },
            # premium channels are a feed of songs instead of a stream
            is_dynamic=not station.get("stream_url"),
        )
        radio.metadata.description = station.get("description")
        if station.get("image"):
            radio.metadata.add_image(
                MediaItemImage(
                    provider=self.instance_id,
                    type=ImageType.THUMB,
                    path=station["image"],
                    remotely_accessible=True,
                )
            )
        return radio

    async def _login(self) -> None:
        """Log in with the stored credentials and keep the token."""
        # the web player's public client key, read from its page so a new key is picked up
        page = await self._load_page()
        match = re.search(r'"API_KEY":\s*"([^"]+)"', page)
        if not match:
            raise ProviderUnavailableError("Klassik Radio Plus changed its web player")
        self._api_key = match.group(1)
        self._token = None
        login = await self._request(
            "POST",
            "login_check",
            json={
                "username": self.get_setup_value(CONF_USERNAME),
                "password": self.get_setup_value(CONF_PASSWORD),
            },
        )
        self._token = login["token"]
        subscription = (login.get("user_profile") or {}).get("subscription") or {}
        self.premium = subscription.get("type") == "premium"

    async def _get(self, path: str, accept: str = "application/json") -> Any:
        """Return the answer of a private endpoint, logging in again once when the token expired."""
        token = self._token
        try:
            return await self._request("GET", path, accept=accept)
        except LoginFailed:
            async with self._login_lock:
                # a call that ran into the same expiry may have logged in meanwhile
                if self._token == token:
                    # shortcut: logs in again instead of using the refresh token
                    try:
                        await self._login()
                    except LoginFailed as err:
                        # only the user can solve this, more attempts could lock the account
                        self.unload_with_error(err)
                        raise
            return await self._request("GET", path, accept=accept)

    @throttle_with_retries
    async def _load_page(self) -> str:
        """Return the page of the web player, which holds its public client key."""
        try:
            async with self.mass.http_session.get(f"{SITE}/en", timeout=TIMEOUT) as response:
                self._check_status(response)
                return await response.text()
        except aiohttp.ClientResponseError as err:
            raise _unavailable(err) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ResourceTemporarilyUnavailable(
                f"Klassik Radio Plus is unavailable: {err}"
            ) from err

    @throttle_with_retries
    async def _request(
        self, /, method: str, path: str, accept: str = "application/json", **kwargs: Any
    ) -> Any:
        """Call the API and return its JSON answer."""
        headers = {"X-API-KEY": self._api_key, "Accept": accept}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        try:
            async with self.mass.http_session.request(
                method, f"{API}/{path}", headers=headers, timeout=TIMEOUT, **kwargs
            ) as response:
                if response.status == 401:
                    raise LoginFailed("Klassik Radio Plus refused the login")
                self._check_status(response)
                return await response.json(content_type=None)
        except aiohttp.ClientResponseError as err:
            raise _unavailable(err) from err
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise ResourceTemporarilyUnavailable(
                f"Klassik Radio Plus is unavailable: {err}"
            ) from err

    @staticmethod
    def _check_status(response: aiohttp.ClientResponse) -> None:
        """Raise for an answer that is not a success, waiting as long as the service asks."""
        if response.status == 429:
            retry_after = parse_retry_after(response.headers.get("Retry-After"))
            raise RateLimited("Klassik Radio Plus asks to slow down", backoff_time=retry_after)
        response.raise_for_status()

    def _parse_track(self, song: dict[str, Any]) -> Track:
        """Return the track item of a song of a premium channel."""
        song_id = str(song["song_id"])
        track = Track(
            provider=self.instance_id,
            item_id=song_id,
            name=song["title"],
            duration=int(song.get("cut_length") or 0) // 1000,
            provider_mappings={
                ProviderMapping(
                    item_id=song_id,
                    provider_domain=self.domain,
                    provider_instance=self.instance_id,
                    audio_format=AudioFormat(
                        content_type=ContentType.MP4, codec_type=ContentType.AAC
                    ),
                )
            },
        )
        # the API names no artist ids, so names stand in; composers are separated by ";"
        names = [name.strip() for name in (song.get("composer") or "").split(";") if name.strip()]
        track.artists = UniqueList(
            ItemMapping(
                item_id=name, provider=self.instance_id, name=name, media_type=MediaType.ARTIST
            )
            for name in names
        )
        if album := song.get("album"):
            track.album = ItemMapping(
                item_id=album, provider=self.instance_id, name=album, media_type=MediaType.ALBUM
            )
        if song.get("image"):
            track.metadata.add_image(
                MediaItemImage(
                    provider=self.instance_id,
                    type=ImageType.THUMB,
                    path=song["image"],
                    remotely_accessible=True,
                )
            )
        return track
