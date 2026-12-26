"""A Beets plugin to auto-add songs to the MPD queue."""

from __future__ import annotations

import asyncio
import itertools
import os
from collections.abc import Iterator
from optparse import Values

from beets.dbcore import Results
from beets.dbcore.query import PathQuery
from beets.dbcore.sort import Sort
from beets.library import Album, Item, Library
from beets.ui import Subcommand, decargs
from mpd.asyncio import MPDClient

from beetsplug.mpd_utils import BaseMPDPlugin, debounce


class MPDDjPlugin(BaseMPDPlugin):
    """The mpd_dj plugin.

    Start the plugin by calling `beet dj`.
    """

    def __init__(self):
        super().__init__(name="mpd_dj")

    def commands(self) -> list[Subcommand]:
        cmd = Subcommand("dj", help="Auto-add songs to the MPD queue")
        cmd.parser.add_option(
            "-n",
            "--number",
            action="store",
            type="int",
            dest="items",
            default=20,
            help="number of items to maintain in the queue",
        )
        cmd.parser.add_album_option()
        cmd.func = lambda lib, opts, args: asyncio.run(self.run(lib, opts, args))

        return [cmd]

    async def run(
        self,
        lib: Library,
        opts: Values,
        args: list[str],
    ):
        """Main plugin function.
        Connect to MPD, upcoming items, and add accordingly.
        """

        client = await self.mpd_client()

        async for _ in debounce(client.idle(["playlist", "player"]), 0.5):
            upcoming_item_paths = await self.get_upcoming_item_paths(client)
            if upcoming_item_paths is None:
                continue

            upcoming_items = self.count_items(lib, opts, upcoming_item_paths)

            deficit = opts.items - len(upcoming_items)
            print(deficit)

            if deficit <= 0:
                continue

            to_queue = self.get_items(lib, opts, args, deficit)
            for uri in to_queue:
                await client.add(uri)

    async def get_upcoming_item_paths(self, client: MPDClient) -> Iterator[str] | None:
        """Return a list of paths to the items upcoming in the queue."""
        # Turn off random mode, as we need to know what songs are upcoming
        await client.random(0)

        status = await client.status()

        # Don't do anything if playlist is empty
        # (allows user to completely clear queue).
        if status["playlistlength"] == "0":
            return None

        return itertools.islice(
            await client.playlist(),
            int(status.get("song", 0)),
            None,
        )

    def count_items(
        self,
        lib: Library,
        opts: Values,
        item_paths: Iterator[str],
    ) -> set[int]:
        """From a list of paths to items, return a set of the unique
        items in the list.
        """

        items = set()

        for path in item_paths:
            full_path = os.path.join(self.music_dir, path.replace("file: ", ""))

            path_query = PathQuery("path", full_path.encode())
            if item := lib.items(path_query).get():
                if opts.album and (album := item.get_album()):
                    items.add(album.get("id", 0))
                elif item_id := item.id:
                    items.add(item_id)

        return items

    def get_items(
        self,
        lib: Library,
        opts: Values,
        args: list[str],
        num: int,
    ) -> Iterator[str]:
        """Get the specified number of items from the library, as paths."""
        items: Results[Item] | Results[Album]

        if opts.album:
            items = lib.albums(decargs(args), sort=RandomSort(num))
            item_paths = (item.item_dir().decode("utf-8") for item in items)
        else:
            items = lib.items(decargs(args), sort=RandomSort(num))
            item_paths = (item.destination().decode("utf-8") for item in items)

        for path in item_paths:
            yield os.path.relpath(path, start=os.path.expanduser(self.music_dir))


class RandomSort(Sort):
    """Subclass of Sort, to return random items from the query."""

    def __init__(self, count=None) -> None:
        super().__init__()

        self.count = count if count else 1

    def order_clause(self):
        return f"RANDOM() LIMIT {self.count}"
