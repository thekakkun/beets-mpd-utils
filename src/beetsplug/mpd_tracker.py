"""A Beets plugin to track MPD playback status."""

import asyncio
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from typing import ClassVar, Literal, TypedDict, assert_never

from beets import config
from beets.dbcore import types
from beets.dbcore.query import PathQuery
from beets.library import Library
from beets.ui import Subcommand

from beetsplug.mpd_utils import BaseMPDPlugin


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

        song: Song | None = (await client.currentsong()) or None
        status: Status = await client.status()

        if song:
            tracker = PlaybackTracker(song, status)
        else:
            tracker = None

        async for _ in client.idle(["player"]):
            new_song: Song | None = (await client.currentsong()) or None
            new_status: Status = await client.status()

            if tracker is None:
                continue

            if new_song is None:
                song_change = True
            else:
                song_change = tracker.handle_event(new_song, new_status)

            if song_change:
                playback_outcome = tracker.calculate_playback_outcome(
                    self.config["play_time"].get(int),
                    self.config["play_percent"].get(float),
                    self.config["skip_time"].get(int),
                    self.config["skip_percent"].get(float),
                )

                match playback_outcome:
                    case PlaybackOutcome.PLAYED:
                        self.set_played(lib, tracker.song)
                    case PlaybackOutcome.SKIPPED:
                        self.set_skipped(lib, tracker.song)
                    case PlaybackOutcome.NEITHER:
                        pass

                if new_song:
                    tracker = PlaybackTracker(new_song, new_status)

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
        item["last_played"] = now
        item.store()
        self._log.info(
            f"{item} played {item['play_count']} times at {now.strftime(self.time_format)}"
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
        self._log.info(f"{item} skipped")
        item.store()


@dataclass
class PlaybackHistory:
    duration: float
    history: list[tuple[float, float | None]] = field(init=False)
    play_started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    expected_end: datetime = field(init=False)

    def __post_init__(self):
        self.history = [(0, None)]
        self.expected_end = datetime.now(UTC) + timedelta(seconds=self.duration)

    def play_from(self, position: float):
        start, end = self.history[-1]

        if end == None:
            self.history[-1] = (
                start,
                start + (datetime.now(UTC) - self.play_started_at).total_seconds(),
            )

        self.play_started_at = datetime.now(UTC)
        self.expected_end = datetime.now(UTC) + timedelta(
            seconds=(self.duration - position)
        )
        self.history.append((position, None))

    def play_to(self, position: float | None = None):
        start, _ = self.history[-1]

        if position is None:
            position = (
                start + (datetime.now(UTC) - self.play_started_at).total_seconds()
            )

        self.history[-1] = (start, position)

    def get_playtime(self) -> float:
        if not self.history:
            return 0

        history = sorted(self.history, key=lambda x: x[0])

        play_time: float = 0
        current_start, current_end = history[0]

        if current_end is None:
            return 0

        for start, end in history[1:]:
            if end is None:
                end = start

            if start <= current_end:
                current_end = max(current_end, end)
            else:
                play_time += current_end - current_start
                current_start = start
                current_end = end

        play_time += current_end - current_start

        return play_time


@dataclass
class PlaybackTracker:
    song: Song
    status: Status
    history: PlaybackHistory = field(init=False)

    def __post_init__(self):
        self.history = PlaybackHistory(float(self.song["duration"]))

    def handle_event(self, new_song: Song, new_status: Status) -> bool:
        event = self.get_event_type(new_song, new_status)

        match event:
            case PlaybackEvent.PLAY | PlaybackEvent.SEEK:
                self.history.play_from(float(new_status["elapsed"]))
                return False

            case PlaybackEvent.PAUSE:
                self.history.play_to(float(new_status["elapsed"]))
                return False

            case PlaybackEvent.REPLAY | PlaybackEvent.PLAYLIST_END:
                self.history.play_to(float(self.song["duration"]))
                return True

            case PlaybackEvent.NEW_SONG | PlaybackEvent.STOP:
                self.history.play_to()
                return True

            case _ as unreachable:
                assert_never(unreachable)

    def get_event_type(self, new_song: Song, new_status: Status) -> PlaybackEvent:
        if self.song != new_song:
            if new_status["state"] == "stop":
                return PlaybackEvent.STOP
            return PlaybackEvent.NEW_SONG

        near_song_end = abs(datetime.now(UTC) - self.history.expected_end) < timedelta(
            seconds=1
        )

        match new_status.get("state"):
            case "play" if self.status["state"] == "play":
                if near_song_end:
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
