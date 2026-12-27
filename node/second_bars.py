"""
In-node actor that builds the second bars (Patch 1.1a): live 1-second readings and the 5/10/15/30
second candles the recorder stores.

How it works (verified against the NautilusTrader v2 source):

* Subscribing an INTERNAL time bar type (`<ID>-5-SECOND-LAST-INTERNAL`) makes the `DataEngine` start
  a `TimeBarAggregator` fed by the instrument's trade ticks and subscribe the trade stream itself
  (crates/data/src/engine/bar.rs `start_bar_aggregator`, `bar_aggregator_source_command`). The bars
  are true OHLCV of ALL trades in the window; `ts_event` is the window close.
* Empty windows: the engine default `time_bars_build_with_no_updates=True` emits a flat candle
  (O=H=L=C=previous close, volume 0), so every window after the first trade produces a bar.
* Partial first candle: the subscription parameter `skip_first_non_full_bar=True` drops the bar of
  the window in which the aggregator started. To make that window the only incomplete one, the
  aggregators are started on the FIRST trade tick received for the instrument (when the trade feed
  is already flowing), not at node start (when the WebSocket may still be connecting). The node also
  sets the engine default `time_bars_skip_first_non_full_bar=True`
  (`run_node.build_data_engine_config`), because aggregators are shared per bar type and the first
  subscriber's options win: a second-candle strategy (Patch 1.1b) subscribes at start, before any
  trade, and without parameters.

The bars are published by the engine on `data.bars.<bar_type>` and reach Redis through the msgbus
streams like every other bar. This actor never reads them; it has no order API (a `DataActor`).
"""

from __future__ import annotations

import logging
from typing import Any

from nautilus_trader.common import DataActor
from nautilus_trader.config import DataActorConfig
from nautilus_trader.model import BarType, ClientId, InstrumentId

LOG = logging.getLogger("second_bars")
SKIP_FIRST_PARAM = "skip_first_non_full_bar"


class SecondBarsConfig(DataActorConfig):
    """
    Configuration of `SecondBars`. The custom fields travel on the config object (the pattern of
    `reporter.py`): the v2 `DataActor` constructor takes the config only.

    `plan` maps an instrument id to the bar type strings to aggregate for it.
    """

    def __init__(self, *, client_id: str, plan: dict[str, list[str]]) -> None:
        super().__init__()
        self.client_id = client_id
        self.plan = {instrument: list(types) for instrument, types in plan.items()}


class SecondBars(DataActor):
    """
    Starts the internal second-bar aggregation of every planned instrument once its trade feed is up.
    """

    def __init__(self, config: SecondBarsConfig) -> None:
        super().__init__(config)
        self._client_id = ClientId.from_str(config.client_id)
        self._plan: dict[str, list[str]] = config.plan
        self._started: set[str] = set()

    def on_start(self) -> None:
        # The data client de-duplicates trade subscriptions per instrument, so this does not double
        # the feed of an instrument the DataTester already subscribes to.
        for instrument in self._plan:
            self.subscribe_trades(InstrumentId.from_str(instrument), self._client_id)

    def on_trade(self, tick: Any) -> None:
        instrument = str(tick.instrument_id)
        if instrument in self._started or instrument not in self._plan:
            return
        self._started.add(instrument)
        for bar_type in self._plan[instrument]:
            try:
                self.subscribe_bars(
                    BarType.from_str(bar_type),
                    self._client_id,
                    {SKIP_FIRST_PARAM: True},
                )
            except Exception:  # never let one bad subscription take the node down
                LOG.exception("could not start the aggregation of %s", bar_type)
        LOG.info("second bars started for %s: %s", instrument, ", ".join(self._plan[instrument]))
