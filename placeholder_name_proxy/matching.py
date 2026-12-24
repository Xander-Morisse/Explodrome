"""Picks the files on Soulseek that are most likely the song that was asked for."""

import re
import unicodedata
from dataclasses import dataclass

_BRACKETS = re.compile(r"[(\[{][^)\]}]*[)\]}]")


@dataclass(frozen=True)
class Wishes:
    formats: list[str]  # best first
    min_mp3_kbps: int
    max_megabytes: float
    prefer_hi_res: bool
    length_tolerance: float
    avoid_words: frozenset[str]


@dataclass(frozen=True)
class Candidate:
    username: str
    filename: str
    size: int
    format: str

    @property
    def name(self) -> str:
        return re.split(r"[\\/]", self.filename)[-1]


def queries(song: dict) -> list[str]:
    """What to search for: first everything, then without extras such as "(feat. X)"."""
    artist = song["artists"][0]["name"] if song.get("artists") else song["artist"]
    full = " ".join(_words(f"{artist} {song['title']}"))
    short = " ".join(_words(f"{artist} {_BRACKETS.sub(' ', song['title'])}"))
    return list(dict.fromkeys(query for query in (full, short) if query))


def candidates(responses: list[dict], song: dict, wishes: Wishes) -> list[Candidate]:
    """The usable files, best first, and at most one from each user."""
    title = _BRACKETS.sub(" ", song["title"])
    title = title if _words(title) else song["title"]
    artist = song["artists"][0]["name"] if song.get("artists") else song["artist"]
    asked = set(_words(f"{song['title']} {song['artist']} {song.get('album', '')}"))
    avoided = wishes.avoid_words - asked

    ranked = []
    for response in responses:
        # Without a free slot, a download usually waits in line for minutes or hours.
        waits = not response.get("hasFreeUploadSlot")
        speed = response.get("uploadSpeed", 0)
        for file in response.get("files", []):
            folder, _, name = file["filename"].replace("\\", "/").rpartition("/")
            stem, _, extension = name.rpartition(".")
            extension = extension.lower()
            nearby = f"{folder.rpartition('/')[2]} {stem}"
            if (
                extension not in wishes.formats
                or not 0 < file.get("size", 0) <= wishes.max_megabytes * 1_000_000
                or (extension == "mp3" and 0 < file.get("bitRate", 0) < wishes.min_mp3_kbps)
                or not _contains(stem, title)
                or not _contains(f"{folder} {stem}", artist)
                or avoided & set(_words(nearby))
            ):
                continue
            off = _length_difference(file, song)
            if off is not None and off > wishes.length_tolerance:
                continue
            hi_res = file.get("bitDepth", 16) > 16
            rank = (
                waits,
                wishes.formats.index(extension),
                off is None,
                hi_res != wishes.prefer_hi_res,
                not _contains(folder, song.get("album", "")),
                -speed,
            )
            found = Candidate(response["username"], file["filename"], file["size"], extension)
            ranked.append((rank, found))

    best: dict[str, Candidate] = {}
    for _, candidate in sorted(ranked, key=lambda item: item[0]):
        best.setdefault(candidate.username, candidate)
    return list(best.values())


def _length_difference(file: dict, song: dict) -> float | None:
    if not file.get("length") or not song.get("duration"):
        return None
    return abs(file["length"] - song["duration"])


def _contains(text: str, wanted: str) -> bool:
    """Whether all wanted words are in the text, or the same letters without spaces."""
    words = _words(wanted)
    return set(words) <= set(_words(text)) or "".join(words) in "".join(_words(text))


def _words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text.casefold())
    # Marks belong to a letter, and apostrophes don't split a word: "Don't" is "dont".
    text = "".join(c for c in text if not unicodedata.combining(c) and c not in "'’`´")
    return re.findall(r"[^\W_]+", text)
