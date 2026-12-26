"""Checks before live trading: the key is an approved agent and the user approved the builder fee."""

import logging
from dataclasses import dataclass

from .api import InfoClient
from .config import Config
from .constants import fee_percent
from .signing import address_from_key

log = logging.getLogger("hypertape_copy")
DAY_MS = 86_400_000
EXPIRY_WARNINGS = (1, 7, 14)


class LiveRefused(Exception):
    pass


@dataclass(frozen=True)
class Approval:
    agent: str
    valid_until_ms: int
    builder_ok: bool


def disclosure(config: Config) -> str:
    fee = fee_percent(config.builder_fee_tenths_bp)
    return (
        f"Builder fee: {fee} builder fee per fill, on top of Hyperliquid's fee.\n"
        f"Builder address: {config.builder_address}\n"
        f"You can revoke it at any time: {config.connect_url()}"
    )


def agent_address(config: Config) -> str:
    """Derive the agent address and refuse a main wallet key in every mode."""
    if not config.agent_private_key:
        raise LiveRefused("No agent_private_key in the config. Create one with: hypertape-copy init")
    try:
        address = address_from_key(config.agent_private_key)
    except ValueError as error:
        raise LiveRefused(str(error)) from None
    if address == config.account_address:
        raise LiveRefused(
            "agent_private_key belongs to account_address itself. That is a MAIN wallet key. "
            "Remove it from the config and create an agent key with: hypertape-copy init --rotate-agent"
        )
    return address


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


def check_approvals(config: Config, info: InfoClient, now_ms: int) -> Approval:
    """Read both approvals. Raise LiveRefused when the key is not an active agent of the account."""
    if not config.account_address:
        raise LiveRefused("Set account_address in the config to the public address of your trading account")
    agent = agent_address(config)
    valid_until = info.agents(config.account_address).get(agent)
    url = config.connect_url(agent)
    if valid_until is None:
        raise LiveRefused(f"{agent} is not an approved agent of {config.account_address}. Approve it at {url}")
    if valid_until <= now_ms:
        raise LiveRefused(f"The agent approval for {agent} has expired. Run hypertape-copy init --rotate-agent")
    needed = config.builder_fee_tenths_bp
    approved = info.max_builder_fee(config.account_address, config.builder_address) if needed else 0
    return Approval(agent, valid_until, approved >= needed)


def require_live_approvals(config: Config, info: InfoClient, now_ms: int) -> Approval:
    approval = check_approvals(config, info, now_ms)
    if not approval.builder_ok:
        raise LiveRefused(
            f"The {fee_percent(config.builder_fee_tenths_bp)} builder fee is not approved for this account. "
            f"Approve it at {config.connect_url()} (with your agent: {config.connect_url(approval.agent)})"
        )
    return approval
