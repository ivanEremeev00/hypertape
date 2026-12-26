# Security policy

`hypertape-copy` can trade with your money, so check it before you run it. This page says what the bot can do to your account, what it connects to, and how to confirm both.

## Verify in 30 seconds

Run these in a fresh clone, before you install anything. They need no wallet and no key.

```bash
git clone https://github.com/ivanEremeev00/hypertape && cd hypertape

# 1. Where packages come from. Expect only files.pythonhosted.org and pypi.org.
grep -oE 'https?://[^/"]+' uv.lock | sort | uniq -c

# 2. Every host in the bot's source. Compare with the table below. The gitbook.io link is a comment.
grep -rInoE '(https?|wss?)://[^/" ,]+' src/hypertape_copy

# 3. Code that is built or launched at run time. Expect no output.
grep -rInE '\b(eval|exec|__import__)\(|subprocess|os\.system|importlib' src/hypertape_copy

# 4. All of this, plus hidden characters, off-screen code, imports and the connect page. Expect "All checks passed."
python3 scripts/verify_supply_chain.py
```

The script is part of the repository it checks, so a tampered copy could lie. It is one file without dependencies. Read it, or rely on the first three commands.

To run the tests as well (about a minute, installs the locked packages from PyPI):

```bash
uv sync --frozen
uv run --frozen pytest
node docs/test_connect.cjs    # needs Node.js, checks the connect page
```

[CI](https://github.com/ivanEremeev00/hypertape/actions/workflows/ci.yml) runs the same commands on every pull request and every push to `main`.

These checks look for known tricks. They cannot prove that the code is safe, and they do not look inside the dependencies.

## What the bot can do to your account

You keep custody. The bot runs on your computer and signs with a Hyperliquid **agent key** (also called an API wallet) that it creates there. HyperTape never receives a key and has no server that takes part in your trading.

| | |
| --- | --- |
| Withdraw, or send funds to another address | No. Hyperliquid does not accept these actions from an agent. |
| Place and cancel perp orders, change leverage | Yes, up to the limits in your config. |
| Lose money | Yes, through losing trades. Fund the account only with what you can afford to lose. |

Before live trading, the bot refuses to start if:

- the key belongs to the main wallet of the account
- Hyperliquid does not list the key as an approved agent, or the approval has expired
- the key was retired before
- the config or key file can be read by other users of the computer
- your wallet has not approved the builder fee

If the fee approval disappears while the bot holds positions, it still closes them but opens nothing new.

Dry-run is the default and never reads the key. Live trading needs `mode = "live"` in the config and `--live` on the command line. Every order passes the hard limits in [`risk.py`](src/hypertape_copy/risk.py). The README describes [the limits](README.md#limits) and [how to stop the bot](README.md#stop).

### What this does not protect you from

- **A compromised computer.** Someone who can read `agent.key` can place losing trades until you remove the agent on Hyperliquid's API page.
- **Approving someone else's agent.** Approve only the address that `init` printed in your own terminal. Close any connect link that someone sent you.
- **Market losses.** A price gap can take more than your daily limit.
- **Your own trades in the same account.** Give the bot an account of its own. [Why](README.md#start-in-dry-run-5-minutes)

## What it connects to

| Host | Used by | For |
| --- | --- | --- |
| `api.hyperliquid.xyz` (HTTPS and WebSocket) | bot, connect page, website | prices, positions, fills, orders and approvals |
| `api.hyperliquid-testnet.xyz` (HTTPS and WebSocket) | bot and connect page, if you choose testnet | the same on testnet |
| `hypertape.tgharbor.fyi/feed/wallets.json` | bot, only with `feed_leaders` or `hypertape-copy feed` | checks that a wallet still has its Swing or Intraday badge |

The feed can stop new entries. It cannot start a trade or change a limit. If you set your own `feed_url`, the bot uses that host instead.

The bot has no telemetry, and the website has no analytics and loads no outside scripts or fonts. As with any request, the servers see your IP address. The [connect page](docs/connect.html) enforces its list of hosts with a content security policy, which also pins the page's only script by hash.

## The builder fee

| | |
| --- | --- |
| Rate | 0.03% of each live fill, on top of Hyperliquid's fee. In orders it appears as `"f": 30`, in tenths of a basis point. |
| Paid to | `0xA166AB3eA874981B6758D110F7640aDa73974824` |
| Approved by | your main wallet, with an EIP-712 signature that sets the maximum to 0.03% |
| Revoked by | signing 0% on the [connect page](https://hypertape.tgharbor.fyi/connect.html), at any time |

Address and rate are fixed in [`constants.py`](src/hypertape_copy/constants.py), and the bot rejects a config with other values. Read what your account has approved (`30` means 0.03%, `0` means nothing):

```bash
curl -s https://api.hyperliquid.xyz/info -H 'Content-Type: application/json' \
  -d '{"type":"maxBuilderFee","user":"0xYOUR_ACCOUNT","builder":"0xA166AB3eA874981B6758D110F7640aDa73974824"}'
```

## A live test you can look up

On 26 December 2026 we opened and closed a small position on mainnet. Both orders were signed by an agent key.

| | |
| --- | --- |
| Open | 0.0074 ETH, [`0xc50a76c8f40dadd6c684044bd7b5f5018f008eae8f00cca868d3221bb30187c1`](https://app.hyperliquid.xyz/explorer/tx/0xc50a76c8f40dadd6c684044bd7b5f5018f008eae8f00cca868d3221bb30187c1) |
| Close | 0.0074 ETH, reduce-only, [`0x029429e0c42942fa040d044bd7b65502010100c65f2c61cca65cd533832d1ce4`](https://app.hyperliquid.xyz/explorer/tx/0x029429e0c42942fa040d044bd7b65502010100c65f2c61cca65cd533832d1ce4) |
| Builder fee | 0.003494 + 0.003493 = 0.006987 USDC |
| Afterwards | no position left, fee approval set back to 0% |

Read either order from Hyperliquid, including the builder address and `"f": 30`:

```bash
curl -s https://rpc.hyperliquid.xyz/explorer -H 'Content-Type: application/json' \
  -d '{"type":"txDetails","hash":"0xc50a76c8f40dadd6c684044bd7b5f5018f008eae8f00cca868d3221bb30187c1"}'
```

It shows that signing, the fee and the close work on mainnet. It says nothing about profit.

Before release, the bot's code also went through four rounds of review by an AI model, and the last one left no open finding of high or medium severity. No outside security firm has audited it.

## Report a vulnerability

Please do not post details in public first.

1. If the repository's [Security tab](https://github.com/ivanEremeev00/hypertape/security) offers **Report a vulnerability**, use it. Only the maintainers can read the report.
2. Otherwise [open an issue](https://github.com/ivanEremeev00/hypertape/issues/new?title=Security%20contact%20request) that asks for a private contact. Leave out what you found.

Tell us the version or commit, what an attacker could do, and how to reproduce it. Never send a private key or seed phrase. We will never ask for one.

Fixes go into the latest release and `main`. If a bug puts funds at risk, stop the bot with `hypertape-copy kill` and remove its agent on Hyperliquid's API page. Open positions stay open until you close them.
