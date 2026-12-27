"""
Put your own actors and strategies in this package.

The files of this directory are built into the node image as `/app/strategies`, and
`/app` is on `sys.path`, so a class defined in `strategies/my_module.py` is addressed as
`strategies.my_module:MyClass`. Users of the ready-made images cannot use this: a new or changed file is only
there in an image built on this computer. Enable it from `.env`:

    STRATEGY_PATH=strategies.quote_logger:QuoteLogger
    STRATEGY_KIND=actor                       # "actor" (DataActor) or "strategy" (Strategy)
    STRATEGY_CONFIG_PATH=strategies.quote_logger:QuoteLoggerConfig
    STRATEGY_CONFIG={"log_every_n": 50}

then build the node image again and start it: `docker compose up -d --build node`.

`quote_logger.py` is a working example. It subscribes to quotes and only logs them, so
it never places an order. A class that extends `nautilus_trader.trading.Strategy` can
submit orders, but only when an execution client is connected (API keys set for the
selected environment); on mainnet that means real funds. See
`nautilus_trader/docs/concepts/strategies.md` and `docs/concepts/actors.md`.

"""
