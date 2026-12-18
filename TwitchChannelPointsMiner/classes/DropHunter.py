"""Drop hunter: finds live channels for the drops you want and ranks them by deadline.

Twitch no longer answers the drops dashboard and campaign details queries for
this client, so the old campaign sync sees nothing. These sources still work:

- the game directory, filtered to live streams with drops enabled,
- the campaigns a channel offers (DropsHighlightService_AvailableDrops),
- the user's inventory (progress of campaigns already started, claimed rewards).

A channel's list can leave out campaigns that do earn there, so started
campaigns from the inventory are matched with the game's live channels too.

Every `interval` seconds the hunter looks at the top live drop streams of each
wanted game, collects their campaigns, works out how many minutes are still
needed, and ranks the campaigns by end time: the campaign that ends first and
can still be finished is watched first. The minute watcher uses `plan` for its
DROPS priority slot.
"""

import copy
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.entities.Streamer import (
    Streamer,
    StreamerSettings,
)
from TwitchChannelPointsMiner.classes.Settings import Events
from TwitchChannelPointsMiner.constants import GQLOperations

logger = logging.getLogger(__name__)

# A campaign watched this long without any progress is skipped for a while:
# Twitch sometimes lists drops on a channel that you can't earn there.
STALL_AFTER = 25 * 60
STALL_SKIP = 2 * 3600

DIRECTORY_QUERY = """query DropHunterDirectory($name: String!, $first: Int!) {
  game(name: $name) {
    id
    name
    streams(first: $first, options: {systemFilters: [DROPS_ENABLED], sort: VIEWER_COUNT}) {
      edges { node { viewersCount broadcaster { id login } } }
    }
  }
}"""


@dataclass
class DropHunterSettings:
    # Game names as shown on Twitch, e.g. "Overwatch", "VALORANT".
    games: list = field(default_factory=list)
    # Watch slots the hunter may use (Twitch allows 2 in total).
    slots: int = 1
    # Seconds between scans.
    interval: int = 600
    # Live drop streams to look at per game.
    channels_per_game: int = 5
    # Watch only the drop channel while one is live (no second channel).
    exclusive: bool = False


@dataclass
class DropInfo:
    id: str
    required: int
    start_at: datetime
    end_at: datetime
    benefit_ids: list
    watched: int = 0
    claimed: bool = False


@dataclass
class CampaignPlan:
    id: str
    name: str
    game: str
    end_at: datetime
    drops: list
    # (login, channel_id, viewers) of live channels offering this campaign.
    channels: list = field(default_factory=list)
    needed: int = 0  # minutes still to watch for the last reachable drop
    streamer: object = None

    def describe(self, now):
        hours = (self.end_at - now).total_seconds() / 3600
        return (
            f"{self.game} '{self.name}' ends in {hours:.0f}h, "
            f"{self.needed} min left"
        )


def parse_time(value):
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def minutes_needed(drops, now):
    """Minutes still needed for the last drop that can be finished in time.

    Twitch counts watch time for every drop of a campaign at once, so the
    campaign needs the largest remaining amount among its reachable drops.
    Returns 0 when nothing is left (or nothing can be finished any more).
    """
    needed = 0
    for drop in drops:
        if drop.claimed or not (drop.start_at <= now < drop.end_at):
            continue
        remaining = max(drop.required - drop.watched, 0)
        if remaining == 0:
            continue
        minutes_left = (drop.end_at - now).total_seconds() / 60
        if remaining <= minutes_left:
            needed = max(needed, remaining)
    return needed


def rank(campaigns, now):
    """Campaigns worth watching, soonest end first."""
    todo = []
    for campaign in campaigns:
        campaign.needed = minutes_needed(campaign.drops, now)
        if campaign.needed > 0 and campaign.channels:
            todo.append(campaign)
    return sorted(todo, key=lambda c: (c.end_at, c.needed))


class DropHunter(object):
    def __init__(self, twitch, settings: DropHunterSettings, streamers: list):
        self.twitch = twitch
        self.settings = settings
        self.streamers = streamers  # the user's configured streamers
        self.hunters = {}  # login -> Streamer created by the hunter
        self.plan = []  # ranked CampaignPlan list, read by the minute watcher
        self.warned_unlinked = set()
        self.last_top = None
        self.watch_track = {}  # campaign id -> (watching since, progress then)
        self.stalled = {}  # campaign id -> skip until (time.time())

    # ---- read by the minute watcher -------------------------------------

    def extra_streamers(self):
        """Hunter channels that are not already in the configured list."""
        return [p.streamer for p in self.plan if getattr(p.streamer, "is_drop_hunter", False)]

    # ---- loop -------------------------------------------------------------

    def run(self):
        logger.info(
            f"Drop hunter on for: {', '.join(self.settings.games)}",
            extra={"emoji": ":mag:"},
        )
        while self.twitch.running:
            try:
                self.cycle()
            except Exception:
                logger.error("Drop hunter cycle failed", exc_info=True)
            end = time.time() + self.settings.interval
            while self.twitch.running and time.time() < end:
                time.sleep(5)

    def cycle(self):
        now = datetime.now(timezone.utc)
        progress, claimed_benefits, linked, started = self.read_inventory()

        campaigns = {}
        for game in self.settings.games:
            canonical, channels = self.live_drop_channels(game)
            for login, channel_id, viewers in channels:
                for raw in self.available_campaigns(channel_id):
                    if not raw.get("id"):
                        continue
                    game_name = (raw.get("game") or {}).get("name") or ""
                    if game_name.lower() != canonical.lower():
                        continue
                    campaign = campaigns.get(raw["id"])
                    if campaign is None:
                        campaign = self.build_campaign(raw, progress, claimed_benefits)
                        if campaign is None:
                            continue
                        campaigns[raw["id"]] = campaign
                    campaign.channels.append((login, channel_id, viewers))
            self.add_started_campaigns(
                campaigns, started, canonical, channels, progress, claimed_benefits
            )

        ranked = [
            c for c in rank(list(campaigns.values()), now)
            if self.stalled.get(c.id, 0) <= time.time()
        ]
        previous = {p.id: p.streamer for p in self.plan}
        for campaign in ranked:
            campaign.streamer = self.pick_channel(campaign, previous.get(campaign.id))
        ranked = [c for c in ranked if c.streamer is not None]

        for campaign in ranked:
            if linked.get(campaign.id) is False and campaign.id not in self.warned_unlinked:
                self.warned_unlinked.add(campaign.id)
                logger.warning(
                    f"Drops for {campaign.game} '{campaign.name}': your {campaign.game} "
                    "account is not linked to Twitch, so the in-game items may not arrive. "
                    "Link it under Twitch Settings > Connections.",
                    extra={"emoji": ":link:", "event": Events.DROP_STATUS},
                )

        self.plan = self.check_stalls(ranked, now)
        self.report(now)
        # Pending rewards (e.g. 30/30 watched) are claimed right away.
        self.twitch.claim_all_drops_from_inventory()

    def add_started_campaigns(
        self, campaigns, started, game, channels, progress, claimed_benefits
    ):
        """Add active inventory campaigns of this game that no channel listed."""
        for raw in started:
            if raw["id"] in campaigns or raw.get("status") != "ACTIVE":
                continue
            if ((raw.get("game") or {}).get("name") or "").lower() != game.lower():
                continue
            # Empty list: every channel streaming the game counts.
            allowed = {
                str(channel.get("id"))
                for channel in (raw.get("allow") or {}).get("channels") or []
            }
            usable = [c for c in channels if not allowed or str(c[1]) in allowed]
            if not usable:
                continue
            campaign = self.build_campaign(raw, progress, claimed_benefits)
            if campaign is not None:
                campaign.channels = usable
                campaigns[campaign.id] = campaign

    def check_stalls(self, ranked, now):
        """Drop campaigns that earned nothing while being watched."""
        watching = set(self.twitch.last_watching or [])
        keep = []
        for campaign in ranked:
            progress = max((d.watched for d in campaign.drops), default=0)
            if campaign.streamer.username not in watching:
                self.watch_track.pop(campaign.id, None)
                keep.append(campaign)
                continue
            since, before = self.watch_track.get(campaign.id, (time.time(), progress))
            if progress > before:
                since, before = time.time(), progress
            self.watch_track[campaign.id] = (since, before)
            if time.time() - since < STALL_AFTER:
                keep.append(campaign)
                continue
            self.watch_track.pop(campaign.id, None)
            self.stalled[campaign.id] = time.time() + STALL_SKIP
            logger.warning(
                f"Drop hunter: {campaign.game} '{campaign.name}' earned nothing in "
                f"{STALL_AFTER // 60} min on {campaign.streamer.username} "
                "(Twitch may show it as unavailable). Skipping it for 2h.",
                extra={"emoji": ":warning:", "event": Events.DROP_HUNT},
            )
        return keep

    def report(self, now):
        if not self.plan:
            if self.last_top is not None:
                logger.info("Drop hunter: nothing left to watch for", extra={"emoji": ":mag:"})
            self.last_top = None
            return
        for i, campaign in enumerate(self.plan[:5]):
            logger.info(
                f"Drop plan #{i + 1}: {campaign.describe(now)} -> {campaign.streamer.username}",
                extra={"emoji": ":mag:"},
            )
        top = (self.plan[0].id, self.plan[0].streamer.username)
        if top != self.last_top:
            self.last_top = top
            logger.info(
                f"Drop hunter now watching {self.plan[0].streamer.username} for "
                f"{self.plan[0].describe(now)}",
                extra={"emoji": ":package:", "event": Events.DROP_HUNT},
            )

    # ---- choosing a channel -----------------------------------------------

    def pick_channel(self, campaign, current):
        logins = [login for login, _, _ in campaign.channels]
        # Keep the current channel while it still offers the campaign.
        if current is not None and current.username in logins and current.is_online:
            return current
        # A configured streamer also earns channel points.
        for streamer in self.streamers:
            if streamer.username in logins and streamer.is_online:
                return streamer
        for login, channel_id, _ in sorted(campaign.channels, key=lambda c: -c[2]):
            streamer = self.hunter_streamer(login, channel_id)
            if streamer is not None and streamer.is_online:
                return streamer
        return None

    def hunter_streamer(self, login, channel_id):
        streamer = self.hunters.get(login)
        if streamer is None:
            streamer = Streamer(
                login,
                settings=StreamerSettings(
                    make_predictions=False,
                    follow_raid=False,
                    claim_drops=True,
                    claim_moments=False,
                    watch_streak=False,
                    community_goals=False,
                    chat=ChatPresence.NEVER,
                ),
            )
            streamer.settings.default()
            streamer.settings.bet.default()
            streamer.is_drop_hunter = True
            streamer.channel_id = channel_id
            try:
                self.twitch.load_channel_points_context(streamer)
            except Exception:
                logger.debug(f"No points context for {login}", exc_info=True)
            self.hunters[login] = streamer
        try:
            self.twitch.check_streamer_online(streamer)
        except Exception:
            logger.debug(f"Online check failed for {login}", exc_info=True)
            return None
        return streamer

    # ---- Twitch data ------------------------------------------------------

    def read_inventory(self):
        """Returns ({drop_id: (watched, claimed)}, {benefit_id: awarded_at}, {campaign_id: linked}, [raw campaigns])."""
        response = self.twitch.post_gql_request(GQLOperations.Inventory)
        inventory = (((response or {}).get("data") or {}).get("currentUser") or {}).get("inventory") or {}
        progress, linked = {}, {}
        started = inventory.get("dropCampaignsInProgress") or []
        for campaign in started:
            linked[campaign["id"]] = (campaign.get("self") or {}).get("isAccountConnected")
            for drop in campaign.get("timeBasedDrops") or []:
                me = drop.get("self") or {}
                progress[drop["id"]] = (
                    me.get("currentMinutesWatched") or 0,
                    bool(me.get("isClaimed")),
                )
        claimed_benefits = {}
        for reward in inventory.get("gameEventDrops") or []:
            claimed_benefits[reward["id"]] = parse_time(reward.get("lastAwardedAt"))
        return progress, claimed_benefits, linked, started

    def live_drop_channels(self, game):
        response = self.twitch.post_gql_request(
            {
                "operationName": "DropHunterDirectory",
                "query": DIRECTORY_QUERY,
                "variables": {"name": game, "first": self.settings.channels_per_game},
            }
        )
        found = ((response or {}).get("data") or {}).get("game")
        if not found:
            logger.debug(f"Drop hunter: no game called {game!r} on Twitch")
            return game, []
        channels = []
        for edge in (found.get("streams") or {}).get("edges") or []:
            node = edge.get("node") or {}
            broadcaster = node.get("broadcaster") or {}
            if broadcaster.get("login") and broadcaster.get("id"):
                channels.append(
                    (broadcaster["login"].lower(), broadcaster["id"], node.get("viewersCount") or 0)
                )
        return found.get("name") or game, channels

    def available_campaigns(self, channel_id):
        json_data = copy.deepcopy(GQLOperations.DropsHighlightService_AvailableDrops)
        json_data["variables"] = {"channelID": channel_id}
        response = self.twitch.post_gql_request(json_data)
        channel = ((response or {}).get("data") or {}).get("channel") or {}
        return channel.get("viewerDropCampaigns") or []

    @staticmethod
    def build_campaign(raw, progress, claimed_benefits):
        drops = []
        for drop in raw.get("timeBasedDrops") or []:
            start_at, end_at = parse_time(drop.get("startAt")), parse_time(drop.get("endAt"))
            if start_at is None or end_at is None:
                continue
            info = DropInfo(
                id=drop["id"],
                required=int(drop.get("requiredMinutesWatched") or 0),
                start_at=start_at,
                end_at=end_at,
                benefit_ids=[
                    (edge.get("benefit") or {}).get("id")
                    for edge in drop.get("benefitEdges") or []
                ],
            )
            if info.id in progress:
                info.watched, info.claimed = progress[info.id]
            else:
                # Not started, or finished and gone from the inventory: a
                # reward awarded during this drop's window means it's done.
                info.claimed = any(
                    claimed_benefits.get(b) is not None and claimed_benefits[b] >= start_at
                    for b in info.benefit_ids
                    if b
                )
            drops.append(info)
        end_at = parse_time(raw.get("endAt"))
        if not drops or end_at is None:
            return None
        return CampaignPlan(
            id=raw["id"],
            name=raw.get("name", "?"),
            game=(raw.get("game") or {}).get("name", "?"),
            end_at=end_at,
            drops=drops,
        )
