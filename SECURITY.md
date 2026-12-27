# Security policy

This policy covers [CopyHarbor](https://copy.tgharbor.fyi/), the hosted copy-trading app, and this repository, which holds its open-source engine `hypertape-copy` and the read-only MCP server `io.github.ivanEremeev00/hypertape`. The app was called HyperTape until December 2026, and the repository and packages keep that name.

The bot can trade with your money, so check it before you use it. You can run it in two ways, and they ask you to trust different things.

| | Self-hosted CLI (`hypertape-copy`) | CopyHarbor hosted app ([/app/](https://copy.tgharbor.fyi/app/)) |
| --- | --- | --- |
| Main wallet key | Stays in your wallet | Stays in your wallet |
| Agent key, which signs the trades | Created and kept on your computer | Created and kept on our server, encrypted with AES-256-GCM |
| Withdraw or transfer funds with the agent key | Not possible | Not possible |
| Where trading decisions run | Your computer. None of our servers takes part in trading | Our server |
| Who could misuse the agent key to place losing trades | Someone who controls your computer | Someone who controls our server |
| Can you check the running code? | Yes, with the commands below | Only the engine's source. You trust us to run it |

**No external third-party security firm has audited CopyHarbor or HyperTape**, neither the bot nor the hosted app.

The [hosted app](#the-hosted-app) has its own section. The verification commands, the account rules and the list of hosts below are about the self-hosted bot.

## Verify in 30 seconds

These commands check the self-hosted bot and the code in this repository. They cannot check our server. Run them in a fresh clone, before you install anything. They need no wallet and no key.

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

## What the self-hosted bot can do to your account

You keep custody. The self-hosted bot runs on your computer and signs with a Hyperliquid **agent key** (also called an API wallet) that it creates there. We never receive that key, and none of our servers takes part in your trading.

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
- your wallet has not approved the builder fee, and the bot has no open position or unresolved order

Opening a position always needs the fee approval. Closing one does not. If the approval is missing while the bot still has a position or an unresolved order, it starts or keeps running for exits only: it sends reduce-only orders without the builder fee and opens nothing new.

Dry-run is the default and never reads the key. Live trading needs `mode = "live"` in the config and `--live` on the command line. Every order passes the hard limits in [`risk.py`](src/hypertape_copy/risk.py). The README describes [the limits](README.md#limits) and [how to stop the bot](README.md#stop).

### What this does not protect you from

- **A compromised computer.** Someone who can read `agent.key` can place losing trades until you remove the agent on Hyperliquid's API page.
- **Approving someone else's agent.** Approve only the address that `init` printed in your own terminal. Close any connect link that someone sent you.
- **Market losses.** A price gap can take more than your daily limit.
- **Your own trades in the same account.** Give the bot an account of its own. [Why](README.md#start-in-dry-run-5-minutes)

## The hosted app

The [CopyHarbor app](https://copy.tgharbor.fyi/app/) runs the same `hypertape-copy` engine on our server. The server code around it, which handles sign-in, key storage and the API, is not in this repository.

### What you sign

Your browser wallet signs the sign-in and the approvals below. Its private key and seed phrase never reach the page or our server. **Our server signs the orders**, with the agent key it stores.

| Signature | When | What it allows |
| --- | --- | --- |
| Sign-in message (EIP-191) | Each sign-in, also for Paper Mode | Proves that you own the address and opens a session, described below. The signature itself cannot move funds. |
| `ApproveAgent` (EIP-712) | Before live trading | Lets the agent key trade for 90 days. It cannot withdraw or transfer. |
| `ApproveBuilderFee` (EIP-712) | Before live trading | Allows a builder fee of at most 0.03% |

Paper Mode needs only the sign-in and sends no real orders.

### What a signed-in session can do

The sign-in opens a session in that browser for up to 24 hours. Without another wallet signature, it can:

- change the wallets you copy and your risk limits
- start or resume live trading, if the agent and the fee are already approved
- pause the bot and request that positions are closed

It cannot approve an agent or a fee, and it cannot withdraw. Anyone who can use that browser session can do all of the above, so sign out on a shared device. Signing out ends the session but does not stop the bot.

### The agent key on our server

- The server creates an agent key for you, and a new one when you replace it. It stores each key encrypted with AES-256-GCM. The encryption ties the key to your address and to that agent.
- The server has to decrypt the key in memory to sign orders. Encryption protects a stolen key file. It does not protect you from someone who controls the server.
- Such a person could place losing trades, ignoring your limits, until you remove the agent on Hyperliquid. They could not withdraw or transfer your funds with it.
- Pausing, signing out or revoking the fee does not delete the stored key. Once you remove the agent on Hyperliquid, the key can no longer trade.

The server also stores your public address, settings, bot activity and trading history.

### How to stop it

| Action | Where | Effect |
| --- | --- | --- |
| Pause | App | Stops the bot. Open positions stay open, and the bot does not manage them until you resume. |
| Close All Positions (flatten) | App | Stops the bot first, then tries to close the positions it tracks with reduce-only immediate-or-cancel orders. These can fill partly or fail. Whatever remains stays open, and the bot does not manage it. |
| Revoke the builder fee | App or [connect page](https://hypertape.tgharbor.fyi/connect.html) | Your wallet signs 0%. The bot opens nothing new but can still close, without the builder fee. The agent stays approved. |
| Remove the agent `copyharbor` | [Hyperliquid's API page](https://app.hyperliquid.xyz/API), not the app | Ends the key's access. The bot can then no longer close positions either, so close them first or manage them yourself. |

**Check the result of Close All before you remove the agent.** Look at your positions and open orders on Hyperliquid. If something is left, run Close All again or close it there by hand.

The hosted agent is named `copyharbor`. Before the app was renamed it was `hypertape-cloud`, and approving the new one does not remove the old one. If Hyperliquid lists both, remove both. The self-hosted bot's agent is named `hypertape-copy`, so remove the one you mean. Hyperliquid replaces an agent when you approve another one with the same name.

To end all access, in this order:

1. Press Close All Positions and check on Hyperliquid that no position or order of the bot is left.
2. Revoke the builder fee in the app.
3. Remove `copyharbor` on Hyperliquid's API page, and `hypertape-cloud` if it is listed.

Removing the agent and closing positions by hand on Hyperliquid work even when our server is down.

## What the self-hosted bot connects to

| Host | Used by | For |
| --- | --- | --- |
| `api.hyperliquid.xyz` (HTTPS and WebSocket) | bot, connect page, website | prices, positions, fills, orders and approvals |
| `api.hyperliquid-testnet.xyz` (HTTPS and WebSocket) | bot and connect page, if you choose testnet | the same on testnet |
| `hypertape.tgharbor.fyi/feed/wallets.json` | bot, only with `feed_leaders` or `hypertape-copy feed` | checks that a wallet still has its Swing or Intraday badge |

The feed can stop new entries. It cannot start a trade or change a limit. If you set your own `feed_url`, the bot uses that host instead.

The self-hosted bot has no telemetry, and the website has no analytics and loads no outside scripts or fonts. As with any request, the servers see your IP address. The hosted app also sends your sign-in, settings and commands to our server at `copy.tgharbor.fyi`. The [connect page](docs/connect.html) enforces its list of hosts with a content security policy, which also pins the page's only script by hash.

## The builder fee

The fee is the same for the self-hosted bot and the hosted app. It applies while your approval is active. Reduce-only exits can run without an approval, and then carry no builder fee.

| | |
| --- | --- |
| Rate | 0.03% of each live fill while approved, on top of Hyperliquid's fee. In orders it appears as `"f": 30`, in tenths of a basis point. |
| Paid to | `0xA166AB3eA874981B6758D110F7640aDa73974824` |
| Approved by | your main wallet, with an EIP-712 signature that sets the maximum to 0.03% |
| Revoked by | signing 0% on the [connect page](https://hypertape.tgharbor.fyi/connect.html) or in the hosted app, at any time |

Address and rate are fixed in [`constants.py`](src/hypertape_copy/constants.py), and the bot rejects a config with other values. Read what your account has approved (`30` means 0.03%, `0` means nothing):

```bash
curl -s https://api.hyperliquid.xyz/info -H 'Content-Type: application/json' \
  -d '{"type":"maxBuilderFee","user":"0xYOUR_ACCOUNT","builder":"0xA166AB3eA874981B6758D110F7640aDa73974824"}'
```

## A live test you can look up

On 26 December 2026 we opened and closed a small position on mainnet. Both orders were signed by an agent key of the self-hosted bot.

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

Before release, the bot's code also went through four rounds of review by an AI model, and the last one left no open finding of high or medium severity. That review is not an audit. No external third-party security firm has audited CopyHarbor or HyperTape.

## Report a vulnerability

Please do not post details in public first.

1. If the repository's [Security tab](https://github.com/ivanEremeev00/hypertape/security) offers **Report a vulnerability**, use it. Only the maintainers can read the report.
2. Otherwise [open an issue](https://github.com/ivanEremeev00/hypertape/issues/new?title=Security%20contact%20request) that asks for a private contact. Leave out what you found.

Tell us the version or commit, what an attacker could do, and how to reproduce it. Never send a private key or seed phrase. We will never ask for one.

Fixes go into the latest release and `main`. If a bug puts funds at risk, stop the bot with `hypertape-copy kill`, or with Pause in the hosted app, and remove its agent on Hyperliquid's API page. Open positions stay open until you close them.
