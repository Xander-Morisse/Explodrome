"""Talks to slskd, which searches Soulseek and downloads from it."""

import logging
from urllib.parse import quote

import anyio
import httpx

log = logging.getLogger("placeholder_name.slskd")


class SlskdError(Exception):
    """slskd did not do what was asked."""


class Slskd:
    def __init__(self, url: str, api_key: str, search_seconds: float):
        self._url = url
        self._search_seconds = search_seconds
        self._client = httpx.AsyncClient(
            base_url=f"{url}/api/v0",
            headers={"x-api-key": api_key},
            timeout=httpx.Timeout(30, connect=10),
            trust_env=False,
        )
        # slskd refuses a second search or download that is requested at the same moment.
        self._one_at_a_time = anyio.Lock()

    async def close(self) -> None:
        await self._client.aclose()

    # --- Checking the connection ---

    async def report_connection(self) -> None:
        """Log whether slskd can be used, and keep trying until it can."""
        reported = None
        while (problem := await self._problem()) is not None:
            if problem != reported:
                log.error("%s Trying again every 30 seconds.", problem)
                reported = problem
            await anyio.sleep(30)
        log.info("Connected to slskd at %s", self._url)

    async def _problem(self) -> str | None:
        try:
            answer = await self._client.get("/application")
            if answer.status_code in {401, 403}:
                return "SLSKD REFUSED THE API KEY. Check SLSKD_API_KEY."
            server = answer.json()["server"]
        except httpx.HTTPError as error:
            reason = str(error) or type(error).__name__
            return f"CANNOT REACH SLSKD at {self._url} ({reason}). Check SLSKD_URL."
        except (ValueError, KeyError, TypeError):
            return f"NOT SLSKD: something else answers at {self._url}. Check SLSKD_URL."
        if not server.get("isLoggedIn"):
            return "SLSKD IS NOT LOGGED IN to Soulseek. Check slskd's own page."
        return None

    # --- Searching ---

    async def search(self, text: str) -> list[dict]:
        """What each user has to offer. Ends at the latest after the set number of seconds."""
        # slskd stops by itself after 5 seconds without a new answer, or at 100 answers.
        search = await self._post("/searches", {"searchText": text, "searchTimeout": 5000})
        path = f"/searches/{search['id']}"
        try:
            with anyio.move_on_after(self._search_seconds) as limit:
                await self._ended(path)
            if limit.cancelled_caught:
                await self._send("PUT", path)
                with anyio.move_on_after(5):
                    await self._ended(path)
            return (await self._send("GET", f"{path}/responses")).json()
        finally:
            # Keep the search list on slskd's own page tidy.
            with anyio.CancelScope(shield=True), anyio.move_on_after(5):
                try:
                    await self._client.delete(path)
                except httpx.HTTPError:
                    pass

    async def _ended(self, path: str) -> None:
        # The answers are saved together with the end time, a moment after the search stops.
        while not (await self._send("GET", path)).json().get("endedAt"):
            await anyio.sleep(0.5)

    # --- Downloading ---

    async def download(self, username: str, filename: str, size: int) -> None:
        file = {"filename": filename, "size": size}
        try:
            answer = await self._post(
                "/transfers/downloads/batches", {"username": username, "files": [file]}
            )
        except _Missing:
            # slskd versions without batches
            answer = await self._post(f"/transfers/downloads/{_part(username)}", [file])
        problems = answer.get("failures") or answer.get("failed") if answer else None
        if problems:
            raise SlskdError(f"slskd did not accept the download: {problems[0]}")

    async def transfer(self, username: str, filename: str) -> dict | None:
        """The newest download of this file, with its state and progress."""
        try:
            user = (await self._send("GET", f"/transfers/downloads/{_part(username)}")).json()
        except _Missing:
            return None
        found = [
            file
            for directory in user.get("directories", [])
            for file in directory.get("files", [])
            if file["filename"] == filename
        ]
        return max(found, key=lambda file: file.get("requestedAt", ""), default=None)

    async def cancel(self, username: str, transfer_id: str) -> None:
        """Stop a download and take it off slskd's list."""
        path = f"/transfers/downloads/{_part(username)}/{transfer_id}"
        try:
            await self._send("DELETE", path, params={"remove": "true"})
        except SlskdError as error:
            log.debug("Could not cancel a download: %s", error)

    # --- Requests ---

    async def _post(self, path: str, body) -> dict:
        async with self._one_at_a_time:
            for _ in range(10):
                answer = await self._send("POST", path, json=body, busy_ok=True)
                if answer.status_code != 429:
                    return answer.json() if answer.content else {}
                await anyio.sleep(0.5)
        raise SlskdError("slskd is busy")

    async def _send(
        self, method: str, path: str, *, busy_ok: bool = False, **options
    ) -> httpx.Response:
        try:
            answer = await self._client.request(method, path, **options)
        except httpx.HTTPError as error:
            raise SlskdError(f"slskd did not answer ({type(error).__name__})") from error
        if answer.is_success or (busy_ok and answer.status_code == 429):
            return answer
        message = f"slskd said {answer.status_code}: {answer.text[:200]}"
        raise (_Missing if answer.status_code in {404, 405} else SlskdError)(message)


class _Missing(SlskdError):
    """slskd does not know the address or the item."""


def _part(value: str) -> str:
    return quote(value, safe="")
