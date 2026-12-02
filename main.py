# -*- coding: utf-8 -*-

import logging
import os
from pathlib import Path
from colorama import Fore
from TwitchChannelPointsMiner import TwitchChannelPointsMiner
from TwitchChannelPointsMiner.logger import LoggerSettings, ColorPalette
from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.Discord import Discord
from TwitchChannelPointsMiner.classes.DropHunter import DropHunterSettings
from TwitchChannelPointsMiner.classes.Settings import Priority, Events, FollowersOrder
from TwitchChannelPointsMiner.classes.entities.Bet import (
    Strategy,
    BetSettings,
    Condition,
    OutcomeKeys,
    FilterCondition,
    DelayMode,
)
from TwitchChannelPointsMiner.classes.entities.Streamer import Streamer, StreamerSettings


def load_dotenv(dotenv_path=".env"):
    path = Path(dotenv_path)
    if not path.exists():
        return

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if len(value) >= 2 and value[0] == value[-1] and value[0] in ['"', "'"]:
            value = value[1:-1]

        os.environ.setdefault(key, value)


load_dotenv()

TWITCH_USERNAME = os.getenv("TWITCH_USERNAME", "your-twitch-username")
TWITCH_PASSWORD = os.getenv("TWITCH_PASSWORD")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL")

twitch_miner = TwitchChannelPointsMiner(
    username=TWITCH_USERNAME,
    password=TWITCH_PASSWORD,
    claim_drops_startup=True,       # Claim any pending drops on startup
    priority=[
        Priority.FIRST,             # 1. Slot 1 always goes to the first online streamer in the list (caedrel)
        Priority.DROPS,             # 2. Slot 2: active drops campaigns
        Priority.STREAK,            # 3. Catch time-sensitive watch streaks next
        Priority.SUBSCRIBED,        # 4. Gifted/Prime subs count toward the points multiplier
        Priority.ORDER,             # 5. Fall back to array order below
    ],
    # Drops: find live channels for these games and watch the campaign that ends first.
    drop_hunter=DropHunterSettings(
        games=[
            "Overwatch",
            "Rainbow Six Siege",
            "Dead by Daylight",
            "Sea of Thieves",
            "League of Legends",
            "Fortnite",
            "Star Citizen",
            "VALORANT",
        ],
        slots=1,        # Drops use at most one of the two watch slots
        interval=600,   # Rescan every 10 minutes
    ),
    enable_analytics=False,
    disable_ssl_cert_verification=False,
    disable_at_in_nickname=False,
    logger_settings=LoggerSettings(
        save=True,
        console_level=logging.INFO,
        console_username=False,
        auto_clear=True,
        time_zone="",
        file_level=logging.INFO,    # DEBUG wrote ~3MB/day to the SD card and logged the auth token
        emoji=True,
        less=False,
        colored=True,
        color_palette=ColorPalette(
            STREAMER_online="GREEN",
            streamer_offline="red",
            BET_wiN=Fore.MAGENTA,
        ),
        discord=Discord(
            webhook_api=DISCORD_WEBHOOK_URL,
            events=[
                Events.STREAMER_ONLINE,
                Events.STREAMER_OFFLINE,
                Events.BET_START,
                Events.BET_WIN,
                Events.BET_REFUND,
                Events.BET_LOSE,
                Events.BONUS_CLAIM,
                Events.DROP_CLAIM,
                Events.DROP_HUNT,
                Events.GAIN_FOR_RAID,
                Events.GAIN_FOR_CLAIM,
                Events.GAIN_FOR_WATCH,
                Events.GAIN_FOR_WATCH_STREAK,
            ],
        ) if DISCORD_WEBHOOK_URL else None,
    ),
    streamer_settings=StreamerSettings(
        make_predictions=False,     # Safe global default — each streamer opts in explicitly
        follow_raid=True,
        claim_drops=True,
        claim_moments=True,
        watch_streak=True,
        community_goals=False,
        chat=ChatPresence.ONLINE,
        bet=BetSettings(
            strategy=Strategy.PERCENTAGE,
            percentage=5,
            percentage_gap=25,
            max_points=50000,
            stealth_mode=True,
            delay_mode=DelayMode.FROM_END,
            delay=6,
            minimum_points=50000,
            filter_condition=FilterCondition(
                by=OutcomeKeys.TOTAL_USERS,
                where=Condition.GT,
                value=20,
            ),
        ),
    ),
)

twitch_miner.mine(
    [
        # ── caedrel ──────────────────────────────────────────────────────────────
        # Main points target. Listed FIRST so Priority.FIRST always gives it a
        # watch slot when live.
        # Predictions: bet the UNDERDOG (HIGH_ODDS). Backtest of 538 past bets:
        # following the favourite returned -5.3%, the other side +10.4%.
        # Small stakes, long-shot filter, and a 15k floor so a bad run cannot wipe the bank.
        Streamer(
            "caedrel",
            settings=StreamerSettings(
                make_predictions=True,
                follow_raid=True,
                claim_drops=True,
                watch_streak=True,
                community_goals=False,
                chat=ChatPresence.ONLINE,
                bet=BetSettings(
                    strategy=Strategy.HIGH_ODDS,
                    percentage=3,               # ~735 per bet at 24.5k
                    stealth_mode=True,
                    max_points=5000,
                    minimum_points=15000,       # stop betting below 15k
                    # Caedrel locks predictions early; FROM_END missed 40% of bets.
                    # Payout is fixed at close, so betting early costs nothing.
                    delay_mode=DelayMode.FROM_START,
                    delay=90,
                    filter_condition=FilterCondition(
                        by=OutcomeKeys.ODDS_PERCENTAGE,
                        where=Condition.GT,
                        value=25,               # skip outcomes with odds above 4.0
                    ),
                ),
            ),
        ),

        # ── august ───────────────────────────────────────────────────────────────
        # Main drops-only target (Overwatch).
        # No predictions, no raid-following (leaving a drops stream kills watch time).
        Streamer(
            "august",
            settings=StreamerSettings(
                make_predictions=False,
                follow_raid=False,
                claim_drops=True,
                watch_streak=True,
                community_goals=False,
                chat=ChatPresence.ONLINE,
            ),
        ),

        # ── rainbow6 ─────────────────────────────────────────────────────────────
        # Second drops-only target (R6 Siege). Same reasoning as august.
        # Official Twitch channel so drops are reliable and frequent during events.
        Streamer(
            "rainbow6",
            settings=StreamerSettings(
                make_predictions=False,
                follow_raid=False,
                claim_drops=True,
                watch_streak=True,
                community_goals=False,
                chat=ChatPresence.ONLINE,
            ),
        ),

        Streamer(
            "flats",
            settings=StreamerSettings(
                make_predictions=False,
                follow_raid=False,
                claim_drops=True,
                watch_streak=True,
                community_goals=False,
                chat=ChatPresence.ONLINE,
            ),
        ),

        Streamer(
            "warn",
            settings=StreamerSettings(
                make_predictions=False,
                follow_raid=False,
                claim_drops=True,
                watch_streak=True,
                community_goals=False,
                chat=ChatPresence.ONLINE,
            ),
        ),

        # ── boxyfresh ────────────────────────────────────────────────────────────
        # Favourite streamer, Prime sub here.
        # SoT predictions (steal item / W/L hourglass) are situational — keep
        # minimum_points high so we only bet when the bank is comfortable.
        Streamer(
            "boxyfresh",
            settings=StreamerSettings(
                make_predictions=True,
                follow_raid=True,
                claim_drops=True,
                watch_streak=True,
                community_goals=False,
                chat=ChatPresence.ONLINE,
                bet=BetSettings(
                    strategy=Strategy.PERCENTAGE,
                    percentage=5,
                    stealth_mode=True,
                    percentage_gap=25,
                    max_points=50000,
                    minimum_points=100000,
                    delay_mode=DelayMode.FROM_END,
                    delay=6,
                    filter_condition=FilterCondition(
                        by=OutcomeKeys.TOTAL_USERS,
                        where=Condition.GT,
                        value=20,
                    ),
                ),
            ),
        ),

        # ── insym ────────────────────────────────────────────────────────────────
        # Follow the lower-odds favorite. For rare-ghost questions this normally
        # selects "No" even when many viewers chase the high-payout "Yes" side.
        Streamer(
            "insym",
            settings=StreamerSettings(
                make_predictions=True,
                follow_raid=True,
                claim_drops=True,
                watch_streak=True,
                community_goals=False,
                chat=ChatPresence.ONLINE,
                bet=BetSettings(
                    strategy=Strategy.PERCENTAGE,
                    percentage=2,
                    max_points=5000,
                    minimum_points=30000,
                    stealth_mode=True,
                    delay_mode=DelayMode.FROM_END,
                    delay=6,
                    filter_condition=FilterCondition(
                        by=OutcomeKeys.TOTAL_USERS,
                        where=Condition.GT,
                        value=30,
                    ),
                ),
            ),
        ),

        # ── lauchgruen ───────────────────────────────────────────────────────────
        # IRL friend, small streamer. Predictions off: nobody bets
        # the other side so wins pay near-zero while losses are full stake.
        # Pure passive accumulation — watch, streak, claim.
        Streamer(
            "lauchgruen",
            settings=StreamerSettings(
                make_predictions=False,
                follow_raid=True,
                claim_drops=True,
                watch_streak=True,
                community_goals=False,
                chat=ChatPresence.ONLINE,
            ),
        ),

        Streamer(
            "mcdev_tv",
            settings=StreamerSettings(
                make_predictions=False,
                follow_raid=True,
                claim_drops=True,
                watch_streak=True,
                community_goals=False,
                chat=ChatPresence.ONLINE,
            ),
        ),
    ],
    followers=False,
    followers_order=FollowersOrder.ASC,
)
