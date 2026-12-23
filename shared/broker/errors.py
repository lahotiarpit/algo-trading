class BrokerAuthError(RuntimeError):
    """Not logged in to the broker, or it no longer accepts the login."""


class LoginRejected(BrokerAuthError):
    """Adapters raise this when a call fails because the login ended. Services look for the word "token"
    in an error to know they must reconnect, so the message always carries it."""

    def __init__(self, message: str = "") -> None:
        super().__init__(f"Login token rejected. {message}".strip())


class BrokerSetupError(RuntimeError):
    """The chosen broker isn't usable here: unknown name, incomplete adapter, or another broker's database."""
