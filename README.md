# PLACEHOLDER NAME proxy

A proxy between an OpenSubsonic player, such as Resonus, and Navidrome. The goal is to find
songs you don't own, download them through slskd when you play them, and delete them later
unless you like them or add them to a playlist.

**Current state: step 2.** The proxy passes everything through to Navidrome. When a search
finds nothing in your library, it shows songs, albums and artists from MusicBrainz. They can't
be played yet, because slskd is not connected.

## Start it

1. Copy this folder to the server that runs Navidrome. Keep it in a folder of its own.
2. Check `NAVIDROME_URL` in `docker-compose.yml`.
3. Run `docker compose up -d --build`.
4. In Resonus, add a server with the address `http://<server>:4544` and your normal Navidrome
   login.

Your Navidrome setup does not change, and its own address keeps working.

**Keep Navidrome's Docker Compose file separate.** Don't replace it with this one, paste this one
into it, or run these commands in its folder. Don't add `--remove-orphans` either: in a shared
Compose project, it removes every container that is not in the file, which can include Navidrome.

The proxy has no HTTPS of its own. If you use it over the internet, put it behind the same
reverse proxy or VPN as Navidrome.

## If it does not open

Open `http://<server>:4544` in a browser, with `http` and not `https`. You should see
Navidrome's login page. If not:

- **The page says the proxy cannot reach Navidrome.** Navidrome's port is not reachable from
  the container. Find Navidrome's network with
  `docker inspect <navidrome container> --format '{{json .NetworkSettings.Networks}}'`, then
  put the proxy on it by adding this to `docker-compose.yml`:

  ```yaml
  services:
    proxy:
      # ...keep what is already here
      networks:
        - navidrome

  networks:
    navidrome:
      external: true
      name: <network name>
  ```

  Set `NAVIDROME_URL` to `http://<navidrome container>:4533`.
- **The page says "404 page not found", or the log says `NOT A MUSIC SERVER`.** Another server,
  such as Traefik, answers at `NAVIDROME_URL`. Use the address and port of Navidrome itself.
- **The browser cannot connect or keeps loading.** Run `docker compose ps`. If the proxy is
  running, the server's firewall probably blocks port 4544.

## MusicBrainz

All settings are in `docker-compose.yml`. Please fill in `MUSICBRAINZ_CONTACT` with an e-mail
address or website: MusicBrainz asks for a way to reach whoever runs a program that uses it. It
is sent to MusicBrainz with every request, so leave it empty if you don't want that.

MusicBrainz allows one request per second. A search needs up to three, so the first results take
a few seconds. The same search is instant after that. MusicBrainz is sometimes too busy to answer.
The proxy then keeps trying until `MUSICBRAINZ_TIMEOUT_SECONDS` and shows what it has found.

## Run the wait test

1. Search for `wait test` in Resonus, another Subsonic player, or Navidrome's web page at
   `http://<server>:4544`. You see songs such as "Wait 15s (silent)", and an album with all of
   them. On the web page, search under Songs or Albums.
2. Play them one at a time, starting with the shortest. Each one is a 10-second tone.
3. Run `docker compose logs proxy`. The log says `PLAYER WAITED` or `PLAYER GAVE UP`
   for each try. "Request 2" means the player tried again by itself.

| Name | What the player gets while it waits |
| --- | --- |
| silent | Nothing |
| headers | The start of the answer, then nothing |
| trickle | A few empty bytes every second |

Afterwards, set `WAIT_TEST` to `false` and run `docker compose up -d`.

## Develop

```
uv sync
uv run pytest
uv run ruff check .
```
