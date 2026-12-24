"""The web application: decides which requests the proxy answers itself."""

import contextlib
import logging

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .config import Settings
from .discovery import Discovery
from .downloads import Downloads
from .keeper import Keeper
from .likes import Likes
from .matching import Wishes
from .musicbrainz import MusicBrainz
from .native import target_of
from .slskd import Slskd
from .subsonic import endpoint_of
from .upstream import Upstream
from .wait_test import WaitTest

log = logging.getLogger("placeholder_name")

VERSION = "0.4.0"
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def create_app(settings: Settings) -> Starlette:
    upstream = Upstream(settings.navidrome_url, settings.connect_timeout_seconds)
    # Asked in this order. The first one with an answer wins; otherwise Navidrome answers.
    features: list[WaitTest | Likes | Discovery] = []
    if settings.wait_test:
        features.append(
            WaitTest(
                upstream,
                settings.waits,
                settings.wait_test_query,
                settings.wait_test_reset_seconds,
            )
        )
    musicbrainz = slskd = downloads = keeper = likes = None
    if settings.musicbrainz != "off":
        contact = settings.musicbrainz_contact.strip()
        musicbrainz = MusicBrainz(
            settings.musicbrainz_url,
            settings.covers_url,
            f"placeholder-name-proxy/{VERSION}" + (f" ( {contact} )" if contact else ""),
            settings.musicbrainz_requests_per_second,
            settings.musicbrainz_timeout_seconds,
            settings.musicbrainz_cache_hours,
            settings.album_types,
        )
        if settings.slskd_url:
            slskd = Slskd(settings.slskd_url, settings.slskd_api_key, settings.slskd_search_seconds)
            downloads = _downloads(settings, slskd)
        if downloads and settings.music_folder:
            keeper = Keeper(
                downloads,
                settings.library_folder,
                settings.keep_as,
                settings.songs_folder / "kept.json",
            )
            likes = Likes(keeper, musicbrainz, upstream)
            features.append(likes)
        limits = {
            "song": settings.musicbrainz_songs,
            "album": settings.musicbrainz_albums,
            "artist": settings.musicbrainz_artists,
        }
        features.append(
            Discovery(
                musicbrainz,
                upstream,
                settings.musicbrainz == "always",
                settings.musicbrainz_min_letters,
                settings.musicbrainz_timeout_seconds,
                limits,
                downloads,
            )
        )

    async def handle(request: Request) -> Response:
        endpoint, target = endpoint_of(request), target_of(request)
        if endpoint or target:
            for feature in features:
                if endpoint:
                    response = await feature.answer(request, endpoint)
                else:
                    response = await feature.answer_native(request, *target)
                if response is not None:
                    return response
        elif likes and (response := await likes.add_on_web_page(request)) is not None:
            return response
        return await upstream.forward(request)

    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette):
        if settings.wait_test:
            log.info('Wait test is on: search for "%s" in your player', settings.wait_test_query)
        if musicbrainz and not settings.musicbrainz_contact.strip():
            log.info("MusicBrainz asks for contact details: please set MUSICBRAINZ_CONTACT")
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(upstream.report_connection)
            if slskd and downloads:
                downloads.check_folders()
                if keeper:
                    keeper.start()
                tasks.start_soon(slskd.report_connection)
                tasks.start_soon(downloads.delete_old_songs)
            yield
            tasks.cancel_scope.cancel()
        if keeper:
            await keeper.close()
        if slskd and downloads:
            await downloads.close()
            await slskd.close()
        await upstream.close()
        if musicbrainz:
            await musicbrainz.close()

    return Starlette(
        routes=[
            Route("/placeholder-name/health", health),
            Route("/{path:path}", handle, methods=METHODS),
        ],
        lifespan=lifespan,
    )


def _downloads(settings: Settings, slskd: Slskd) -> Downloads:
    wishes = Wishes(
        settings.formats,
        settings.slskd_min_mp3_kbps,
        settings.slskd_max_megabytes,
        settings.slskd_prefer_hi_res,
        settings.slskd_length_tolerance_seconds,
        settings.avoid_words,
    )
    return Downloads(
        slskd,
        settings.songs_folder,
        settings.slskd_folder,
        wishes,
        settings.slskd_tries,
        settings.slskd_stall_seconds,
        settings.slskd_timeout_seconds,
        settings.slskd_downloads_at_once,
        settings.delete_after_days,
        settings.slskd_min_free_megabytes,
    )
