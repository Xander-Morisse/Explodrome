# PLACEHOLDER NAME proxy

A proxy between an OpenSubsonic player, such as Resonus, and Navidrome. The goal is to find
songs you don't own, download them through slskd when you play them, and add them to your library
when you like them or put them in a playlist.

**Current state: step 4.** When a search finds nothing in your library, the proxy shows songs,
albums and artists from MusicBrainz. Playing such a song downloads it through slskd.
The proxy never deletes a song.

## Start it

1. Copy this folder to the server that runs Navidrome and slskd. Keep it in a folder of its own.
2. Run `cp .env.example .env` and fill in `.env`: the addresses, slskd's network, API key and
   download folder.
3. Run `docker compose up -d --build`.
4. Run `docker compose logs proxy`. It should say "Connected to Navidrome" and "Connected to
   slskd". If not, it says what to check.
5. In Resonus, add a server with the address `http://<server>:4544` and your normal Navidrome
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
  `docker inspect <navidrome container> --format '{{json .NetworkSettings.Networks}}'`. In
  `.env`, set `DOCKER_NETWORK` to its name and `NAVIDROME_URL` to
  `http://<navidrome container>:4533`.
- **The page says "404 page not found", or the log says `NOT A MUSIC SERVER`.** Another server,
  such as Traefik, answers at `NAVIDROME_URL`. Use the address and port of Navidrome itself.
- **The browser cannot connect or keeps loading.** Run `docker compose ps`. If the proxy is
  running, the server's firewall probably blocks port 4544.

## MusicBrainz

Please fill in `MUSICBRAINZ_CONTACT` in `.env` with an e-mail address or website: MusicBrainz
asks for a way to reach whoever runs a program that uses it. It is sent to MusicBrainz with every
request, so leave it empty if you don't want that.

MusicBrainz allows one request per second. A search needs up to three, so the first results take
a few seconds. The same search is instant after that. MusicBrainz is sometimes too busy to answer.
The proxy then keeps trying for 12 seconds and shows what it has found.

## slskd

**Address.** The proxy joins slskd's Docker network, so slskd's port 5030 does not have to be open
on the server. Set `DOCKER_NETWORK` in `.env` to the name of that network, and `SLSKD_URL` to
`http://<slskd container>:5030`. This changes nothing about slskd or its network. If slskd does
not run in Docker, leave `DOCKER_NETWORK` empty and use `http://host.docker.internal:5030`.

**API key.** Add one to `slskd.yml`, and put the same key in `.env`. slskd has to restart if it
does not pick up the change by itself.

```yaml
web:
  authentication:
    api_keys:
      proxy:
        key: <16 to 255 letters and numbers, for example from "openssl rand -hex 24">
        role: readwrite
        cidr: 0.0.0.0/0,::/0
```

**Download folder.** `SLSKD_DOWNLOADS` is the folder on the server, not the path inside slskd's
container. Songs stay where slskd puts them: the proxy plays them from there and can't change or
delete anything in that folder. If the log says that it can't read there, set `PROXY_USER` in `.env`
to the folder's owner, as shown by `ls -ldn <folder>`. If it says `DISK FULL`, that disk has less
than 1 GB left, and nothing more is downloaded until there is space again.

**The first play takes a while**, sometimes more than a minute. The proxy searches Soulseek, picks a
file with the right name and length, and downloads all of it before the music starts. You can skip
through the song from the second play on. The log shows each step.

## Keep a song

Like a song or add it to a playlist, and the proxy copies it into your music library. This also
works for a song that you have not played yet. Navidrome notices the new file within seconds, and
then the proxy passes on the like or the playlist change. A song that you kept stays when you
unlike it later. Whole albums and artists can't be kept at once.

Set `MUSIC_FOLDER` in `.env` to Navidrome's music folder on the server. `PROXY_USER` has to be
able to write there. slskd's own copy stays in its download folder.

## Playing search results

Resonus puts all songs from a search in its queue when you click one, and asks for the next one
right away. The proxy only downloads the song you clicked. The next search result is downloaded
when you skip to it, or shortly before the current song ends. Songs of an album are downloaded one
ahead, so that they follow each other without a pause.

## Other settings

The rest has defaults that you normally don't have to touch, such as the file formats, or a wait
test for new players. They are listed in `placeholder_name_proxy/config.py`. To change one, add it in
capitals under `environment` in `docker-compose.yml`, for example `- SLSKD_FORMATS=flac`.

## Develop

```
uv sync
uv run pytest
uv run ruff check .
```
