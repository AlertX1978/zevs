"""
In-node reporter actor: every few seconds writes the venue account (balances) and, for the paper
account, the open positions with their unrealized PnL to a local status file. The supervisor
merges it into the published node status and stores the paper account state in Redis so it can be
carried over across node restarts (see `paper_state.py`).

It is read-only: a `DataActor` has no order API. Prices come from the cache (mark price, else the
quote mid price, else the last trade).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from nautilus_trader.common import DataActor
from nautilus_trader.config import DataActorConfig
from nautilus_trader.model import InstrumentId, PriceType, Venue

import node_status
import paper_state

REPORT_INTERVAL_SECS = 2
TIMER_NAME = "account-report"


class ReporterConfig(DataActorConfig):
    """
    Configuration of `Reporter`. The custom fields travel on the config object (the pattern of
    `strategies/quote_logger.py`): the v2 `DataActor` constructor takes the config only.
    """

    def __init__(
        self,
        *,
        venue: str,
        paper: bool,
        epoch: str | None,
        currency: str,
        status_path: str = node_status.ACCOUNT_STATUS_FILE,
    ) -> None:
        super().__init__()
        self.venue = venue
        self.paper = paper
        self.epoch = epoch
        self.currency = currency
        self.status_path = status_path


def _text(value: Any) -> str:
    """
    Plain fixed-point text of a Money/Decimal amount (no exponent form such as `0E-8`).
    """
    number = value.as_decimal() if hasattr(value, "as_decimal") else Decimal(str(value))
    return format(number, "f")


class Reporter(DataActor):
    """
    Publishes account state for the dashboard-independent node status.
    """

    def __init__(self, config: ReporterConfig) -> None:
        super().__init__(config)
        self._venue = Venue.from_str(config.venue)
        self._paper = bool(config.paper)
        self._epoch = config.epoch
        self._currency = config.currency
        self._status_path = config.status_path

    def on_start(self) -> None:
        self.clock.set_timer(TIMER_NAME, timedelta(seconds=REPORT_INTERVAL_SECS))
        self._write()

    def on_stop(self) -> None:
        self._write()
        self.clock.cancel_timer(TIMER_NAME)

    def on_time_event(self, event: Any) -> None:
        self._write()

    # ---- extraction (Nautilus objects -> plain data) ---------------------------------------
    def _price(self, instrument_id: InstrumentId) -> Decimal | None:
        mark = self.cache.mark_price(instrument_id)
        if mark is not None:
            return Decimal(str(mark.value))
        for price_type in (PriceType.MID, PriceType.LAST):
            price = self.cache.price(instrument_id, price_type)
            if price is not None:
                return Decimal(str(price))
        return None

    def _balances(self, account: Any) -> list[dict[str, str]]:
        rows: list[dict[str, str]] = []
        for currency, total in account.balances_total().items():
            rows.append(
                {
                    "currency": currency.code,
                    "total": _text(total),
                    "free": _text(account.balance_free(currency)),
                    "locked": _text(account.balance_locked(currency)),
                }
            )
        return rows

    def _positions(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for position in self.cache.positions_open(venue=self._venue):
            instrument_id = position.instrument_id
            price = self._price(instrument_id)
            signed = Decimal(str(position.signed_qty))
            avg = Decimal(str(position.avg_px_open))
            rows.append(
                {
                    "instrument_id": str(instrument_id),
                    "side": str(position.side).split(".")[-1],
                    "quantity": str(position.quantity),
                    "avg_px_open": str(avg),
                    "last_px": None if price is None else str(price),
                    # linear (USDT-margined) contracts: (price - entry) * signed quantity
                    "unrealized": None if price is None else str((price - avg) * signed),
                }
            )
        return rows

    def _orders_open(self) -> int | None:
        """
        Orders of the venue that are working or in flight (Patch D25: the engine switch needs the
        account flat, orders included). None when the cache cannot say.
        """
        try:
            return len(self.cache.orders_open(venue=self._venue)) + len(
                self.cache.orders_inflight(venue=self._venue)
            )
        except Exception:
            return None

    def _write(self) -> None:
        try:
            account = self.cache.account_for_venue(self._venue)
            if account is None:
                return
            report = paper_state.build_account_report(
                account_id=str(account.id),
                balances=self._balances(account),
                positions=self._positions(),
                paper=self._paper,
                epoch=self._epoch,
                currency=self._currency,
                orders_open=self._orders_open(),
            )
            node_status.write_account_status(report, self._status_path)
        except Exception as exc:  # a reporting problem must never disturb trading
            self.log.warning(f"account report failed: {type(exc).__name__}")
