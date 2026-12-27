"""
Which environment a node service runs in (Patch D62a: a demo node and a mainnet node side by side).

Until Patch D62a the environment was ONE global value, the `mode` of `settings.json`, and the single
node followed it. Now the environment is a property of the node SERVICE: the compose file sets
`NODE_ENVIRONMENT` (`demo` | `testnet` | `mainnet`) for each node service, and the node ignores the
`mode` of the settings file (and `PLATFORM_MODE_FROM_ENV` / `BYBIT_ENVIRONMENT`) when it is set.

* `NODE_ENVIRONMENT` absent: the node behaves exactly as before Patch D62a (the old global mode drives
  it). This is what a node container that was started before the patch does until it is recreated.
* `NODE_ENVIRONMENT=demo`: local paper trading, always. The node never reads the key store and gets no
  exchange key and no master key from the supervisor.
* `NODE_ENVIRONMENT=mainnet` (or `testnet`): the Bybit live execution client, always, with the key pair
  of THAT environment only. The node never runs paper.

Standard library only (no Nautilus import), so it can be unit tested anywhere.
"""

from __future__ import annotations

from collections.abc import Mapping

ENV_VAR = "NODE_ENVIRONMENT"
# The trader id of the other node service. A real-money node refuses to start with the same id (the two
# nodes would share their Redis keys: status, cache scope, streams).
PEER_VAR = "PEER_TRADER_ID"
ENVIRONMENTS = ("demo", "testnet", "mainnet")
REAL_ENVIRONMENTS = ("testnet", "mainnet")
# exchange key variables per environment (the same table as `settings.CREDENTIAL_VARS`; a test keeps them equal)
KEY_VARS: dict[str, tuple[str, str]] = {
    "demo": ("BYBIT_DEMO_API_KEY", "BYBIT_DEMO_API_SECRET"),
    "testnet": ("BYBIT_TESTNET_API_KEY", "BYBIT_TESTNET_API_SECRET"),
    "mainnet": ("BYBIT_API_KEY", "BYBIT_API_SECRET"),
}
ALL_KEY_VARS = tuple(name for pair in KEY_VARS.values() for name in pair)
MASTER_KEY_VARS = ("PLATFORM_SECRETS_KEY", "PLATFORM_SECRETS_KEY_OLD")


class IdentityError(ValueError):
    """
    The `NODE_ENVIRONMENT` value is not one of the three environments.
    """


def pinned_environment(env: Mapping[str, str]) -> str | None:
    """
    The environment this node service is pinned to, or None when `NODE_ENVIRONMENT` is absent or blank
    (legacy behaviour). A value that is not `demo` / `testnet` / `mainnet` is an error: a node must never
    guess which exchange it is on.
    """
    raw = (env.get(ENV_VAR) or "").strip()
    if not raw:
        return None
    value = raw.lower()
    if value not in ENVIRONMENTS:
        raise IdentityError(
            f"{ENV_VAR}={raw!r} is invalid; expected one of {', '.join(ENVIRONMENTS)}"
        )
    return value


def key_environments(pinned: str | None) -> tuple[str, ...]:
    """
    The real environments whose key pair this node may look at: both when it is not pinned (legacy), only
    its own when it is pinned to a real environment, none when it is pinned to demo.
    """
    if pinned is None:
        return REAL_ENVIRONMENTS
    return (pinned,) if pinned in REAL_ENVIRONMENTS else ()


def allowed_secret_names(pinned: str | None, names: tuple[str, ...]) -> tuple[str, ...]:
    """
    The secret names the supervisor may hand to the node process. Unpinned: all of `names` (legacy).
    Pinned: every name that is not an exchange key or a master key, plus the key pair of the pinned
    real environment, plus the master key only for a real node (the demo node never reads the store).
    """
    if pinned is None:
        return names
    own = {n for pair in (KEY_VARS[e] for e in key_environments(pinned)) for n in pair}
    out = []
    for name in names:
        if name in ALL_KEY_VARS:
            if name in own:
                out.append(name)
        elif name in MASTER_KEY_VARS:
            if pinned in REAL_ENVIRONMENTS:
                out.append(name)
        else:
            out.append(name)
    return tuple(out)


def check_trader_ids(env: Mapping[str, str]) -> str | None:
    """
    A message when a real-money node shares its trader id with the peer node service, else None.
    """
    pinned = pinned_environment(env)
    peer = (env.get(PEER_VAR) or "").strip()
    mine = (env.get("TRADER_ID") or "TRADER-001").strip()
    if pinned in REAL_ENVIRONMENTS and peer and peer == mine:
        return (
            f"TRADER_ID {mine!r} is also the trader id of the other node service ({PEER_VAR}): two "
            "nodes must never share their Redis keys. Give this node its own TRADER_ID."
        )
    return None


def peer_conflict(
    own_environment: str, own_paper: bool, peer_status: Mapping[str, object] | None
) -> str | None:
    """
    A message when the peer node's published status shows it trading the SAME real exchange account as
    this node would (two nodes must never trade one account at once), else None. `peer_status` is the
    peer's status document from Redis (it expires 30 s after the peer stops publishing).
    """
    if (
        own_paper
        or own_environment not in REAL_ENVIRONMENTS
        or not isinstance(peer_status, Mapping)
    ):
        return None
    if peer_status.get("environment") == own_environment and not peer_status.get("paper"):
        return (
            f"the other node service already runs on {own_environment.upper()} (its status is "
            "published): two nodes must never trade the same exchange account at once. This node "
            "does not start."
        )
    return None
