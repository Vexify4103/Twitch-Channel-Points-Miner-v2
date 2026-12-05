"""Keeps the drop channel's video stream "playing" so Twitch credits drop time.

Since Twitch's change in October 2026, drop progress only advances while the
stream's HLS media segments are being requested, the way a real player does.
The minute-watched event alone still earns channel points, but no drops.

For each target channel this thread fetches the lowest-quality media playlist
every few seconds and sends a HEAD request for every new segment. No video is
downloaded.
"""

import copy
import logging
import threading
import time
from urllib.parse import urljoin

import requests

from TwitchChannelPointsMiner.constants import GQLOperations

logger = logging.getLogger(__name__)

POLL_EVERY = 6  # seconds between playlist fetches (segments are ~2s each)
PLAYLIST_TTL = 10 * 60  # refresh the signed playlist URL this often
TIMEOUT = (5, 10)


class SegmentWatcher(object):
    def __init__(self, twitch):
        self.twitch = twitch
        self.targets = []  # Streamer objects, set by the minute watcher
        self.playlists = {}  # login -> (media playlist URL, fetched at)
        self.seen = {}  # login -> set of segment URLs already requested
        self.stats = {}  # login -> segments requested since last log
        self.last_log = time.time()

    def set_targets(self, streamers):
        self.targets = list(streamers)

    def run(self):
        while self.twitch.running:
            started = time.time()
            for streamer in list(self.targets):
                if not streamer.is_online:
                    continue
                try:
                    self.tick(streamer)
                except Exception as e:
                    logger.debug(f"Segment watch failed for {streamer.username}: {e}")
                    self.playlists.pop(streamer.username, None)
            active = {s.username for s in self.targets}
            for login in list(self.playlists):
                if login not in active:
                    self.playlists.pop(login, None)
                    self.seen.pop(login, None)
            self.log_stats()
            time.sleep(max(1.0, POLL_EVERY - (time.time() - started)))

    def tick(self, streamer):
        login = streamer.username
        url, fetched_at = self.playlists.get(login, (None, 0))
        if url is None or time.time() - fetched_at > PLAYLIST_TTL:
            url = self.media_playlist_url(login)
            if url is None:
                return
            self.playlists[login] = (url, time.time())

        response = requests.get(
            url, headers={"User-Agent": self.twitch.user_agent}, timeout=TIMEOUT
        )
        if response.status_code != 200:
            # Signed URL expired or stream restarted: get a new one next time.
            self.playlists.pop(login, None)
            return

        seen = self.seen.setdefault(login, set())
        new = [
            urljoin(url, line.strip())
            for line in response.text.splitlines()
            if line.strip() and not line.startswith("#")
        ]
        for segment in new:
            if segment in seen:
                continue
            head = requests.head(
                segment, headers={"User-Agent": self.twitch.user_agent}, timeout=TIMEOUT
            )
            if head.status_code == 200:
                seen.add(segment)
                self.stats[login] = self.stats.get(login, 0) + 1
        if len(seen) > 300:
            # Keep only what the current playlist still lists.
            self.seen[login] = seen & set(new)

    def media_playlist_url(self, login):
        json_data = copy.deepcopy(GQLOperations.PlaybackAccessToken)
        json_data["variables"] = {
            "login": login,
            "isLive": True,
            "isVod": False,
            "vodID": "",
            "playerType": "site",
            "platform": "web",
        }
        response = self.twitch.post_gql_request(json_data)
        token = ((response or {}).get("data") or {}).get("streamPlaybackAccessToken") or {}
        if not token.get("signature") or not token.get("value"):
            return None
        master = requests.get(
            f"https://usher.ttvnw.net/api/channel/hls/{login}.m3u8",
            params={"sig": token["signature"], "token": token["value"]},
            headers={"User-Agent": self.twitch.user_agent},
            timeout=TIMEOUT,
        )
        if master.status_code != 200:
            return None
        variants = [
            line.strip()
            for line in master.text.splitlines()
            if line.strip() and not line.startswith("#")
        ]
        # The last variant is the lowest quality (audio only / 160p).
        return urljoin(master.url, variants[-1]) if variants else None

    def log_stats(self):
        if time.time() - self.last_log < 600:
            return
        self.last_log = time.time()
        if self.stats:
            summary = ", ".join(f"{k}: {v}" for k, v in self.stats.items())
            logger.info(f"Video segments requested for drops (10 min): {summary}")
        self.stats = {}


def start(twitch):
    watcher = SegmentWatcher(twitch)
    thread = threading.Thread(target=watcher.run, daemon=True, name="Segment watcher")
    thread.start()
    return watcher
