"""Cancellation scope shared by the daemon worker and its action handlers only."""

import threading


class TurnCancelled(Exception):
    pass


class TurnControl:
    def __init__(self, channel):
        self.channel = channel
        self.cancelled = threading.Event()
        self.ids = []
        self.finished = 0.0

    def check(self):
        if self.cancelled.is_set():
            raise TurnCancelled()


worker = threading.local()


def check():
    control = getattr(worker, "current", None)
    if control:
        control.check()
