"""A Beets plugin to track MPD playback status."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto
from time import monotonic
from typing import ClassVar, Literal, TypedDict, assert_never

from beets import config
from beets.dbcore import types
from beets.dbcore.query import PathQuery
from beets.library import Library
from beets.ui import Subcommand
from mpd.asyncio import MPDClient

from beetsplug.mpd_utils import BaseMPDPlugin, debounce


class Song(TypedDict, total=False):
    file: str
    artist: str
    title: str
    duration: str


class Status(TypedDict):
    state: Literal["play", "pause", "stop"]
    elapsed: str


class PlaybackEvent(Enum):
    PLAY = auto()
    PAUSE = auto()
    SEEK = auto()
    REPLAY = auto()
    NEW_SONG = auto()
    STOP = auto()
    PLAYLIST_END = auto()


class PlaybackOutcome(Enum):
    PLAYED = auto()
    SKIPPED = auto()
    NEITHER = auto()


class MPDTrackerPlugin(BaseMPDPlugin):
    """The mpd_tracker plugin.

    Start the plugin by calling `beet tracker`.
    """

    item_types: ClassVar[dict[str, types.Type]] = {
        "play_count": types.INTEGER,
        "skip_count": types.INTEGER,
        "last_played": types.DATE,
    }
    album_types: ClassVar[dict[str, types.Type]] = {
        "last_played": types.DATE,
    }

    def __init__(self):
        super().__init__(name="mpd_tracker")
        self.time_format = config["time_format"].as_str()

        self.config.add(
            {
                "play_time": 240,
                "play_percent": 0.5,
                "skip_time": 20,
                "skip_percent": 0,
            }
        )

    def commands(self) -> list[Subcommand]:
        cmd = Subcommand(
            "tracker",
            help="Log play count, skip count, and last played from MPD",
        )
        cmd.func = lambda lib, _opts, _args: asyncio.run(self.run(lib))

        return [cmd]

    async def run(self, lib: Library):
        """Main plugin function. Connect to MPD, then start tracking songs."""

        client = await self.mpd_client()
        _, _, tracker = await self.current_tracker(client)

        async for _ in debounce(client.idle(["player"]), 0.5):
            song, status, next_tracker = await self.current_tracker(client)

            if tracker and song and not tracker.handle_event(song, status):
                continue

            if tracker:
                self.record_outcome(lib, tracker)

            tracker = next_tracker

    async def current_tracker(
        self,
        client: MPDClient,
    ) -> tuple[Song | None, Status, PlaybackTracker | None]:
        song: Song | None = (await client.currentsong()) or None
        status: Status = await client.status()
        tracker = PlaybackTracker(song, status) if song else None

        return song, status, tracker

    def record_outcome(self, lib: Library, tracker: PlaybackTracker) -> None:
        outcome = tracker.calculate_playback_outcome(
            self.config["play_time"].get(int),
            self.config["play_percent"].get(float),
            self.config["skip_time"].get(int),
            self.config["skip_percent"].get(float),
        )

        match outcome:
            case PlaybackOutcome.PLAYED:
                self.set_played(lib, tracker.song)
            case PlaybackOutcome.SKIPPED:
                self.set_skipped(lib, tracker.song)
            case PlaybackOutcome.NEITHER:
                pass

    def set_played(self, lib: Library, song: Song):
        """Increment the `play_count` flexible attribute for the item, and set `last_played`

        In addition, if all songs in the album have been played at some point,
        set the album's `last_played` flexible attribute as the oldest `last_played`
        attribuite of the songs in the album.
        """

        query = PathQuery(
            "path",
            os.path.join(self.music_dir, song["file"]),
        )
        item = lib.items(query).get()

        if not item:
            self._log.error(f"Could not find song: {song['artist']} - {song['title']}")
            return

        # set song metadata
        item["play_count"] = item.get("play_count", 0) + 1
        now = datetime.now(UTC)
        item["last_played"] = now.timestamp()
        item.store()
        self._log.info(
            f"{item} played at {now.astimezone().strftime(self.time_format)} ({item['play_count']} times)"
        )

        # set album metadata
        album = item.get_album()
        if album:
            songs_last_played_at = [song.get("last_played") for song in album.items()]

            if all(songs_last_played_at):
                album["last_played"] = min(songs_last_played_at)
                album.store(inherit=False)

    def set_skipped(self, lib: Library, song: Song):
        """Increment the `skip_count` flexible attribute for the item."""

        query = PathQuery(
            "path",
            os.path.join(self.music_dir, song["file"]),
        )
        item = lib.items(query).get()

        if not item:
            self._log.error(f"Could not find song: {song['artist']} - {song['title']}")
            return

        item["skip_count"] = item.get("skip_count", 0) + 1
        self._log.info(
            f"{item} skipped at {datetime.now(UTC).astimezone().strftime(self.time_format)}"
        )
        item.store()


@dataclass
class PlaybackHistory:
    def __init__(self, duration: float, position: float, playing: bool):
        self.duration = duration
        self.position = position
        self.started_at = monotonic() if playing else None
        self.segments: list[tuple[float, float]] = [(0.0, position)]

    def current_position(self) -> float:
        if self.started_at is None:
            return self.position
        return min(self.position + monotonic() - self.started_at, self.duration)

    def pause(self) -> None:
        if self.started_at is not None:
            end = self.current_position()
            self.segments.append((self.position, end))
            self.position, self.started_at = end, None

    def play_from(self, position: float) -> None:
        self.pause()
        self.position, self.started_at = position, monotonic()

    def get_playtime(self) -> float:
        segments = list(self.segments)
        if self.started_at is not None:
            segments.append((self.position, self.current_position()))

        total = covered_to = 0.0
        for start, end in sorted(segments):
            total += max(0.0, end - max(start, covered_to))
            covered_to = max(covered_to, end)
        return total


@dataclass
class PlaybackTracker:
    song: Song
    status: Status
    history: PlaybackHistory = field(init=False)

    def __post_init__(self):
        self.history = PlaybackHistory(
            float(self.song["duration"]),
            float(self.status.get("elapsed", 0)),
            self.status["state"] == "play",
        )

    def handle_event(self, new_song: Song, new_status: Status) -> bool:
        event = self.get_event_type(new_song, new_status)
        self.status = new_status

        match event:
            case PlaybackEvent.PLAY | PlaybackEvent.SEEK:
                self.history.play_from(float(new_status["elapsed"]))
                return False
            case PlaybackEvent.PAUSE:
                self.history.pause()
                self.history.position = float(new_status["elapsed"])
                return False
            case (
                PlaybackEvent.REPLAY
                | PlaybackEvent.PLAYLIST_END
                | PlaybackEvent.NEW_SONG
                | PlaybackEvent.STOP
            ):
                self.history.pause()
                return True
            case _ as unreachable:
                assert_never(unreachable)

    def get_event_type(self, new_song: Song, new_status: Status) -> PlaybackEvent:
        if self.song != new_song:
            if new_status["state"] == "stop":
                return PlaybackEvent.STOP
            return PlaybackEvent.NEW_SONG

        near_song_end = self.history.duration - self.history.current_position() < 1

        match new_status.get("state"):
            case "play" if self.status["state"] == "play":
                if near_song_end and float(new_status["elapsed"]) < 1:
                    return PlaybackEvent.REPLAY
                return PlaybackEvent.SEEK

            case "play":
                return PlaybackEvent.PLAY

            case "pause":
                return PlaybackEvent.PAUSE

            case "stop":
                if near_song_end:
                    return PlaybackEvent.PLAYLIST_END
                return PlaybackEvent.STOP

            case _ as unreachable:
                assert_never(unreachable)

    def calculate_playback_outcome(
        self,
        play_time: int,
        play_percent: float,
        skip_time: int,
        skip_percent: float,
    ) -> PlaybackOutcome:
        time_listened = self.history.get_playtime()

        play_threshold = min(play_time, float(self.song["duration"]) * play_percent)
        skip_threshold = max(skip_time, float(self.song["duration"]) * skip_percent)

        if play_threshold < time_listened:
            return PlaybackOutcome.PLAYED
        if time_listened < skip_threshold:
            return PlaybackOutcome.SKIPPED
        return PlaybackOutcome.NEITHER
