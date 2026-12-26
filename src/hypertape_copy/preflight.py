"""Checks before live trading: the key is an active agent and the user approved the builder fee."""

import logging
from dataclasses import dataclass

from .api import ApiError, InfoClient
from .config import Config
from .constants import BUILDER_ADDRESS, BUILDER_FEE_TENTHS_BP, fee_percent
from .keys import KeyRefused, SignerHistory

log = logging.getLogger("hypertape_copy")
DAY_MS = 86_400_000
EXPIRY_WARNINGS = (1, 7, 14)
FEE = fee_percent(BUILDER_FEE_TENTHS_BP)


class LiveRefused(Exception):
    pass


@dataclass(frozen=True)
class Approval:
    agent: str
    valid_until_ms: int
    builder_ok: bool | None  # None: Hyperliquid did not answer


def disclosure(config: Config) -> str:
    return (
        f"Builder fee: {FEE} builder fee per fill, on top of Hyperliquid's fee.\n"
        f"Builder address: {BUILDER_ADDRESS}\n"
        f"You can revoke it at any time: {config.connect_url()}"
    )


def expiry_warning(valid_until_ms: int, now_ms: int) -> tuple[int, str] | None:
    """Return the tightest threshold crossed (1, 7 or 14 days) and a message."""
    left = valid_until_ms - now_ms
    for days in EXPIRY_WARNINGS:
        if left <= days * DAY_MS:
            text = f"The agent approval expires in {max(left, 0) / DAY_MS:.1f} days. " + (
                "Stop the bot, run hypertape-copy init --rotate-agent and approve the new agent"
            )
            return days, text
    return None


def check_approvals(config: Config, info: InfoClient, now_ms: int, live: bool = False) -> Approval:
    """Read both approvals. Raise LiveRefused when the agent may not act for the account.

    live also keeps the history of agents, which refuses a key whose approval ever ended.
    """
    if not config.account_address:
        raise LiveRefused("Set account_address in the config to the public address of your trading account")
    if not config.agent_address:
        raise LiveRefused("No agent_address in the config. Create an agent with: hypertape-copy init")
    agent, history = config.agent_address, SignerHistory(config.network)
    try:
        if live:
            history.check(agent, now_ms)
    except KeyRefused as error:
        raise LiveRefused(str(error)) from None
    valid_until = info.agents(config.account_address).get(agent)
    if valid_until is None:
        if live:
            history.retire(agent, "its approval was removed", only_known=True)
        raise LiveRefused(
            f"{agent} is not an approved agent of {config.account_address}. Approve it at {config.connect_url(agent)}"
        )
    if valid_until <= now_ms:
        if live:
            history.retire(agent, "its approval expired")
        raise LiveRefused(f"The agent approval for {agent} has expired. Run hypertape-copy init --rotate-agent")
    if live:
        try:
            history.accept(agent, valid_until, now_ms)
        except KeyRefused as error:
            raise LiveRefused(str(error)) from None
    try:
        builder_ok = info.max_builder_fee(config.account_address, BUILDER_ADDRESS) >= BUILDER_FEE_TENTHS_BP
    except ApiError:
        builder_ok = None  # our fee must never decide whether an exit is possible
    return Approval(agent, valid_until, builder_ok)


def require_builder(config: Config, approval: Approval) -> None:
    """New exposure needs the disclosed fee approval."""
    if approval.builder_ok is None:
        raise LiveRefused("Hyperliquid did not answer whether the builder fee is approved. Try again in a minute")
    if not approval.builder_ok:
        raise LiveRefused(
            f"The {FEE} builder fee is not approved for this account. "
            f"Approve it at {config.connect_url()} (with your agent: {config.connect_url(approval.agent)})"
        )
