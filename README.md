# PLACEHOLDER NAME proxy

A proxy between an OpenSubsonic player, such as Resonus, and Navidrome. The goal is to find
songs you don't own, download them through slskd when you play them, and delete them later
unless you like them or add them to a playlist.

**Current state: step 1.** The proxy passes everything through to Navidrome and has a wait
test. It does not search MusicBrainz, use slskd or delete anything yet.

## Start it

1. Copy this folder to the server that runs Navidrome.
2. Check `PLACEHOLDER_NAME_NAVIDROME_URL` in `docker-compose.yml`.
3. Run `docker compose up -d --build`.
4. In Resonus, add a server with the address `http://<server>:4544` and your normal Navidrome
   login.

Your Navidrome setup does not change, and its own address keeps working.

If the proxy can't reach Navidrome, Navidrome's port is probably not published on the server.
Put both containers on the same Docker network and use `http://<navidrome container>:4533`.

The proxy has no HTTPS of its own. If you use it over the internet, put it behind the same
reverse proxy or VPN as Navidrome.

## Run the wait test

1. Search for `placeholder name wait test` in Resonus. You see songs such as "Wait 15s (silent)".
2. Play them one at a time, starting with the shortest. Each one is a 10-second tone.
3. Run `docker compose logs placeholder-name-proxy`. The log says `PLAYER WAITED` or `PLAYER GAVE UP`
   for each try. "Request 2" means the player tried again by itself.

| Name | What the player gets while it waits |
| --- | --- |
| silent | Nothing |
| headers | The start of the answer, then nothing |
| trickle | A few empty bytes every second |

Afterwards, set `PLACEHOLDER_NAME_WAIT_TEST` to `"false"` and run `docker compose up -d`.

## Develop

```
uv sync
uv run pytest
uv run ruff check .
```
