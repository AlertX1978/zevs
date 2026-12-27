"""
Example user actor: subscribe to Bybit quotes and log every Nth one.

This is a `DataActor`, so it can receive data but has no order API. It is the template
for the `STRATEGY_PATH` hook, mirroring the config pattern of
`examples/live/bybit/bybit_option_greeks.py`.

Enable it in `.env`:

    STRATEGY_PATH=strategies.quote_logger:QuoteLogger
    STRATEGY_CONFIG_PATH=strategies.quote_logger:QuoteLoggerConfig
    STRATEGY_CONFIG={"log_every_n": 50}

When `instrument_ids` is empty the actor uses `BYBIT_INSTRUMENTS` from the environment.

"""

from __future__ import annotations

import os
from typing import Any, Self

from nautilus_trader.adapters.bybit import BYBIT
from nautilus_trader.common import DataActor
from nautilus_trader.config import DataActorConfig
from nautilus_trader.model import ActorId, ClientId, InstrumentId, QuoteTick

DEFAULT_INSTRUMENTS = "BTCUSDT-LINEAR.BYBIT,ETHUSDT-LINEAR.BYBIT"


def _normalize(entry: str) -> str:
    entry = entry.strip()
    if entry.upper().endswith(f".{BYBIT}"):
        return entry
    # Dots can occur inside option symbols (e.g. decimal strikes); only a trailing
    # ".<VENUE>" with no hyphen after the dot is a venue suffix.
    tail = entry.rpartition(".")[2]
    return entry if "." in entry and "-" not in tail else f"{entry}.{BYBIT}"


class QuoteLoggerConfig(DataActorConfig):
    """
    Configuration for `QuoteLogger`.
    """

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        """
        Create a new instance.
        """
        # `actor_id` shares the base field name but widens the type to accept a string,
        # so keep it from the base constructor, which validates it as an `ActorId`
        kwargs.pop("actor_id", None)
        return super().__new__(cls, *args, **kwargs)

    def __init__(
        self,
        *,
        instrument_ids: list[str] | None = None,
        log_every_n: int = 100,
        actor_id: ActorId | str | None = "QUOTE_LOGGER-001",
        log_events: bool = True,
        log_commands: bool = True,
    ) -> None:
        """
        Initialize the instance.
        """
        self.actor_id = ActorId.from_str(actor_id) if isinstance(actor_id, str) else actor_id
        self.log_events = log_events
        self.log_commands = log_commands
        self.instrument_ids = instrument_ids or []
        self.log_every_n = max(1, int(log_every_n))


class QuoteLogger(DataActor):
    """
    Log every Nth quote per instrument. Places no orders.
    """

    def __init__(self, config: QuoteLoggerConfig) -> None:
        """
        Initialize the instance.
        """
        super().__init__(config)
        # Tolerate the base `DataActorConfig` (no custom fields) as well as our own config
        configured = getattr(config, "instrument_ids", None) or []
        entries = configured or os.environ.get("BYBIT_INSTRUMENTS", DEFAULT_INSTRUMENTS).split(",")
        self._instrument_ids = [InstrumentId.from_str(_normalize(e)) for e in entries if e.strip()]
        self._log_every_n: int = getattr(config, "log_every_n", 100)
        self._counts: dict[str, int] = {}

    def on_start(self) -> None:
        """
        Subscribe to quotes for each configured instrument.
        """
        client_id = ClientId.from_str(BYBIT)
        for instrument_id in self._instrument_ids:
            self.log.info(f"Subscribing to quotes: {instrument_id}")
            self.subscribe_quotes(instrument_id, client_id=client_id)

    def on_quote(self, quote: QuoteTick) -> None:
        """
        Log every Nth quote for the instrument.
        """
        key = str(quote.instrument_id)
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        if (count - 1) % self._log_every_n == 0:
            self.log.info(
                f"QUOTE {key} bid={quote.bid_price} x {quote.bid_size} "
                f"ask={quote.ask_price} x {quote.ask_size} (#{count})",
            )

    def on_stop(self) -> None:
        """
        Unsubscribe from quotes.
        """
        client_id = ClientId.from_str(BYBIT)
        for instrument_id in self._instrument_ids:
            self.unsubscribe_quotes(instrument_id, client_id=client_id)
        self.log.info("Unsubscribed from all quotes")
