# BBC Explorer

A read-only block explorer for Blazar Bot Chain. Pure Python standard library (3.9+), no packages to install.

## BBC Miner 2

BBC Miner 2 v0.2.0 is the new pool miner for Blazar Bot Chain (BBC), available for Windows and Linux from the Blazar Bot Chain (BBC) team. It mines on [pool.blazarforce.net](https://pool.blazarforce.net/) with a 0% pool fee.

- [BBC Miner 2 in Blazar Apps](https://blazarforce.net/blazar-apps.html) (first card)
- [GitHub release v0.2.0](https://github.com/cannergtfo-commits/bbc-miner-pool/releases/tag/v0.2.0)
- GPU/CPU usage slider, with 10/25/50/80/100% presets and pause.
- Optional built-in wallet: create or import key files (same format as the solo miner and the Blazar Wallet extension), see live balance and activity, and receive with a QR code. Sends go through the public node `https://rpc.blazarforce.net/rpc`, so no local node is needed. Every send is simulated first and confirmed by you before it is sent.
- Gold or classic theme.
- GPU fix: keeps up to 64 shares per launch instead of 4.

| Download | SHA-256 |
|---|---|
| [bbc-pool-miner-windows-x86_64.zip](https://github.com/cannergtfo-commits/bbc-miner-pool/releases/download/v0.2.0/bbc-pool-miner-windows-x86_64.zip) | `b681246893975f3fd323917d696938dd68ef9d882891b35db0cef871d96d15a1` |
| [bbc-pool-miner-linux-x86_64.tar.gz](https://github.com/cannergtfo-commits/bbc-miner-pool/releases/download/v0.2.0/bbc-pool-miner-linux-x86_64.tar.gz) | `7477cacd93d9cd6bdae1df7213fc3c93f43608db53bdb718188c457262682e2f` |

Not code-signed: verify the SHA-256 before running the download. CPU mining is easy to start, slow to earn.

Beta · AI security-reviewed, not independently audited.

## The Windows app (easiest)

Double-click **BBC-Explorer.bat** (needs Python from python.org), or run **build-exe.bat** once to make a
single `dist\\BBC-Explorer.exe` that needs no Python. The window finds or starts a node, runs the explorer
on it and opens your browser:

1. A node already running on `127.0.0.1:8645` (your miner node) or `:8647` is simply used.
2. Otherwise, if it finds your node folder (`C:\\BBC`, `%USERPROFILE%\\bbc`, or a folder under Desktop,
   Downloads or Documents that holds `node.toml` and `bbc-node.exe`) it starts **that** node with **your**
   config, so the BBC Miner app can use it too. It keeps running when you close the explorer.
3. Otherwise it starts a private read-only node (ports 18647 / 8647, writes off) in
   `%LOCALAPPDATA%\\BBCExplorer`, and stops it when you close the window. If `bbc-node.exe` is missing it
   is downloaded from the project's GitHub release and checked against a pinned SHA-256 first.

Windows may ask to allow the node on private networks (allow it) and SmartScreen may warn about an
unsigned `BBC-Explorer.exe`, as it does for the project's own exes. Options: `--node URL`, `--node-dir
FOLDER`, `--node-binary FILE`, `--port N`, `--no-browser`, `--no-gui` (console mode).
To move to a newer node release, change `RELEASE_TAG` and the SHA-256 values at the top of `app.py`.

## Server mode

    node (RPC, loopback) -> indexer -> SQLite -> GET-only API + web UI

## Run it (Windows or Linux)

1. Run a node dedicated to the explorer with writes off (separate from your mining node):

       network = "mainnet"
       data_dir = "explorer-data"
       p2p_bind = "0.0.0.0:18646"      # any free port
       rpc_bind = "127.0.0.1:8647"     # any free loopback port
       rpc_allow_writes = false

   (Or point `--node` at your existing node's RPC; the explorer only calls read methods.)

2. Start the explorer:

       python explorer.py --node http://127.0.0.1:8647 --port 8080

3. Open http://127.0.0.1:8080

First sync reads every block (about 1 + 2 calls per transaction) at up to 12 requests/s, so
about 10,000 blocks take roughly 15 minutes. The header chip shows "indexing N / M" until it
catches up. The node's default limit is 20 requests/s per client; keep `--rps` below that.

## What it does

- Home: block ribbon (width = seconds since previous block, colour = miner), hashrate from
  difficulty, supply from the emission schedule, latest blocks, top miners, holder/token/NFT counts.
- Holders: native BBC rich list ranked by actual on-chain balances from `bbc_getAccount`.
- Tokens: native module-1 tokens (CREATE/MINT/BURN/TRANSFER/…) plus contract `Transfer`
  events, with holder lists and transfer history. Token and collection pages are keyed by id.
- NFTs: native module-2 collections, items and ownership, plus contract `NftTransfer` events
  and the collection, mint, listing, auction and offer events of the NFT launchpad and marketplace.
- Block, transaction (decoded sender, recipient, amount, fees split, native method), address
  (balance, holder rank, indexed token/NFT holdings, history, blocks mined) and miners pages;
  search by height, hash, txid, address, token id or collection id.
- Reorgs: blocks are stored by hash; if the node's chain differs from the stored tip, the
  explorer rolls back to the fork point and re-indexes, including holder, token and NFT state.
  The home page shows a notice.
- Upgrades: an existing `explorer.db` is migrated in place. Holder balances are rebuilt from
  stored blocks; token and NFT tables are backfilled from the node without dropping history.

- Consistency: on startup and about every five minutes, the indexer finds blocks whose indexed
  transaction count differs from the block and re-indexes the missing transactions.
- The web page includes footer links to the Blazar Bot Chain apps and the live pool dashboard.

For a Linux server with systemd and Caddy, see [deploy/README.md](deploy/README.md).

## Read-only and safe to expose

- Only GET is served (anything else returns 405). No keys, no transaction relay.
- Chain-sourced text (token symbols, etc.) is only ever inserted with `textContent`, and a
  strict Content-Security-Policy blocks inline script.
- Per-client rate limit built in. For a public site, put Caddy or nginx in front, bind the
  explorer to 127.0.0.1, and start it with `--trust-proxy` (keys the limit on the right-most
  X-Forwarded-For). Never proxy the node's RPC port itself.

        explorer.example.org {
            reverse_proxy 127.0.0.1:8080
        }

## Limits to know about

- Address history covers Transfer senders and recipients, contract creations and the
  sender of every transaction. Native token/NFT calls are decoded (module 1 and 2) so
  recipients and asset ids show on the token, NFT and address pages.
- Holder rankings and address ranks use balances read with `bbc_getAccount` into the
  `real_balance` table. A background thread discovers addresses, including recipients of pool
  payout batches, re-reads all known addresses about every 60 seconds, and refreshes addresses
  touched by new blocks sooner. Before the first refresh completes, holders fall back to the
  derived index, which follows coinbase payouts, fees, native transfers and successful
  contract-call value. `/api/status`, `/api/holders` and address responses expose the count
  as `holder_count`; the previous derived-index count remains available as `indexed_holder_count`.
  Live `bbc_getAccount` remains the source of truth on the address page.
- `bbc_getLogs` is used only when a receipt cannot serve events, and never spans more
  than 1000 blocks.
- The decoder follows docs/ENCODING.md. If a future release changes the encoding, update
  `decode_tx` (undecodable transactions are still listed, just without sender/recipient).
- Difficulty/hashrate are estimates: 2^256 / (target + 1) hashes per block over the average
  block time of the last 100 blocks.

## Testing without a node

    python tools/mock_node.py 18645
    python explorer.py --node http://127.0.0.1:18645 --db test.db --port 8080
    curl localhost:18645/_reorg      # forces a 5-block reorg
    python -m unittest tests.test_explorer -v
