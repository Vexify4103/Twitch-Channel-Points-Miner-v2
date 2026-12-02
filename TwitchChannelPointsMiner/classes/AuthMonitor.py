"""Notices when Twitch has logged the miner out.

When the saved login is revoked, every request fails with 401 but the
process keeps running, so nothing looks wrong from the outside. This class
sends one alert once requests have failed for `alert_after` seconds with no
success in between, and one more when requests work again.
"""

import time
from typing import Callable


class AuthMonitor(object):
    __slots__ = ["alert_after", "clock", "notify", "failing_since", "logged_out"]

    def __init__(
        self,
        notify: Callable[[str, bool], None],
        alert_after: float = 600,
        clock: Callable[[], float] = time.time,
    ):
        # notify(message, logged_out) sends the alert.
        self.notify = notify
        self.alert_after = alert_after
        self.clock = clock
        self.failing_since = None
        self.logged_out = False

    def record(self, ok: bool) -> None:
        if ok:
            self.failing_since = None
            if self.logged_out:
                self.logged_out = False
                self.notify("Twitch login works again. The miner is earning points.", False)
            return

        now = self.clock()
        if self.failing_since is None:
            self.failing_since = now
        if not self.logged_out and now - self.failing_since >= self.alert_after:
            self.logged_out = True
            minutes = int((now - self.failing_since) // 60)
            self.notify(
                "The miner is logged out of Twitch: every request has failed with "
                f"401 for {minutes} minutes, so it earns no points or drops. "
                "To log in again, delete cookies/<username>.pkl, restart the miner "
                "and enter the code it shows at twitch.tv/activate.",
                True,
            )

    @staticmethod
    def is_auth_error(status_code: int, body) -> bool:
        if status_code == 401:
            return True
        return isinstance(body, dict) and body.get("status") == 401
