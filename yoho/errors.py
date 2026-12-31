"""Exception types used across the bot."""

from __future__ import annotations


class BotError(Exception):
    """Base class for every error the bot raises."""


class ConnectionClosed(BotError):
    """The socket dropped or could not be opened."""


class ProtocolError(BotError):
    """A frame could not be parsed or had an unexpected shape."""


class AuthFailed(BotError):
    """Login was rejected by the server."""


class RequestTimeout(BotError):
    """No reply arrived in time."""


class JoinDenied(BotError):
    """The server refused to let the bot enter a room."""

    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(f"join denied (code={code}): {message}" if message else f"join denied (code={code})")
        self.code = code
        self.message = message


class BoxDenied(BotError):
    """The server refused to open a box (empty / locked / rate limited ...)."""

    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(f"box denied (code={code}): {message}" if message else f"box denied (code={code})")
        self.code = code
        self.message = message
