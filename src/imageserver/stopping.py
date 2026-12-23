"""Stopping a command (Ctrl-C, or SIGTERM from launchd or from the Toolkit app) without leaving
anything half done, and running only one command at a time that changes what is installed."""

from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import sys
from pathlib import Path

SIGNALS = (signal.SIGTERM, signal.SIGINT)


class Interrupted(BaseException):
    """The command was asked to stop. Not an Exception, so that no step mistakes it for its own failure."""


def _set(handler) -> list:
    """Install one handler for both signals; returns the previous ones ([] outside the main thread)."""
    try:
        return [(s, signal.signal(s, handler)) for s in SIGNALS]
    except ValueError:
        return []


def _restore(previous: list) -> None:
    for s, handler in previous:
        signal.signal(s, handler)


def ignore() -> None:
    """From here on nothing stops this command, nor the programs it starts."""
    _set(signal.SIG_IGN)


@contextlib.contextmanager
def stoppable():
    """The first signal raises Interrupted; later ones are ignored, so that they cannot cut short
    what puts things back."""
    def stop(signum, frame):
        ignore()
        raise Interrupted("stopped")
    previous = _set(stop)
    try:
        yield
    finally:
        _restore(previous)


@contextlib.contextmanager
def exit_on_stop(say):
    """For a step that has changed nothing yet: a signal calls `say` and ends the process at once.
    Raising would not do for a download, whose threads finish their file before Python goes on."""
    def stop(signum, frame):
        ignore()
        say()
        for f in (sys.stdout, sys.stderr, sys.__stdout__):
            with contextlib.suppress(Exception):
                f.flush()
        os._exit(1)
    previous = _set(stop)
    try:
        yield
    finally:
        _restore(previous)


@contextlib.contextmanager
def exclusive(folder: Path):
    """One update, or one change to the models, at a time: yields False if another one is running."""
    with open(folder / ".update.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
