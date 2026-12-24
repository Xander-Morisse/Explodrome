"""Checks a downloaded file and writes the MusicBrainz details into it."""

from pathlib import Path

from mutagen import MutagenError
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp3 import MP3, EasyMP3


class BadFile(Exception):
    """The file is damaged, or is not the song that was asked for."""


def check(path: Path, seconds: float | None, tolerance: float) -> None:
    try:
        audio = FLAC(path) if path.suffix == ".flac" else MP3(path)
    except MutagenError as error:
        raise BadFile("the file is damaged") from error
    if seconds and abs(audio.info.length - seconds) > tolerance:
        raise BadFile(f"it is {audio.info.length:.0f}s long instead of {seconds:.0f}s")


def write(path: Path, song: dict, cover: tuple[bytes, str] | None) -> None:
    """Replace the sharer's tags. Their cover stays when there is no better one."""
    values = {
        "title": song["title"],
        "artist": song["artist"],
        "album": song.get("album"),
        "albumartist": song.get("artist"),
        "date": song.get("year"),
        "tracknumber": song.get("track"),
        "discnumber": song.get("discNumber"),
        "musicbrainz_trackid": song.get("musicBrainzId"),
        "musicbrainz_releasegroupid": song.get("albumId", "").removeprefix("mb-al-"),
    }
    values = {key: str(value) for key, value in values.items() if value}
    try:
        if path.suffix == ".flac":
            _write_flac(path, values, cover)
        else:
            _write_mp3(path, values, cover)
    except MutagenError as error:
        # Mutagen hides the reason, such as a full disk, inside its own error.
        if error.args and isinstance(error.args[0], OSError):
            raise error.args[0] from error
        raise BadFile("the tags could not be written") from error


def write_place(path: Path, suffix: str, song: dict) -> None:
    """Add the track and disc number, which are only looked up for songs that are kept."""
    audio = FLAC(path) if suffix == ".flac" else EasyMP3(path)
    audio["tracknumber"] = str(song["track"])
    audio["discnumber"] = str(song.get("discNumber", 1))
    audio.save()


def _write_flac(path: Path, values: dict[str, str], cover: tuple[bytes, str] | None) -> None:
    audio = FLAC(path)
    if audio.tags is not None:
        audio.tags.clear()
    audio.update(values)
    if cover:
        picture = Picture()
        picture.data, picture.mime = cover
        picture.type = 3  # front cover
        audio.clear_pictures()
        audio.add_picture(picture)
    audio.save(deleteid3=True)


def _write_mp3(path: Path, values: dict[str, str], cover: tuple[bytes, str] | None) -> None:
    old = MP3(path).tags
    pictures = old.getall("APIC") if old else []
    audio = EasyMP3(path)
    audio.delete()
    audio = EasyMP3(path)
    if audio.tags is None:
        audio.add_tags()
    audio.update(values)
    audio.save()
    tags = ID3(path)
    if cover:
        pictures = [APIC(encoding=3, mime=cover[1], type=3, desc="", data=cover[0])]
    for picture in pictures:
        tags.add(picture)
    tags.save(path)
