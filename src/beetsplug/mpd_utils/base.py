"""A Beets plugin to track MPD playback status."""

import logging
import os

from beets import config
from beets.exceptions import UserError
from beets.plugins import BeetsPlugin
from confuse import Subview
from mpd import MPDError
from mpd.asyncio import MPDClient

logger = logging.getLogger(__name__)


class BaseMPDPlugin(BeetsPlugin):
    def __init__(self, name: str | None = None):
        super().__init__(name)

        self.mpd_config = self.init_mpd_config()
        self.music_dir = config["directory"].as_filename()

    def init_mpd_config(self) -> Subview:
        mpd_config = config["mpd"]
        mpd_config["password"].redact = True

        password_host = os.environ.get("MPD_HOST", "localhost")
        if "@" in password_host:
            password, host = password_host.split("@", maxsplit=1)
        else:
            password, host = "", password_host

        mpd_config.add(
            {
                "host": host,
                "port": int(os.environ.get("MPD_PORT", "6600")),
                "password": password,
            }
        )

        return mpd_config

    async def mpd_client(self) -> MPDClient:
        client = MPDClient()
        host = self.mpd_config["host"].as_str()
        port = self.mpd_config["port"].get(int)
        password = self.mpd_config["password"].as_str()

        try:
            await client.connect(host, port)
            if password:
                await client.password(password)

            await client.status()

        except (OSError, MPDError) as exc:
            client.disconnect()
            raise UserError(f"MPD connection to {host}:{port} failed: {exc}") from exc

        return client
