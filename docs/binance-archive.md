# Binance history archive

Folio keeps executions, income (including funding and commissions), and Portfolio
Margin borrowing interest in an account-bound SQLite archive. It does not calculate
position profitability. Current positions and balances remain replaceable snapshots.

Binance connections default to automatic sync every 900 seconds, a 90-day initial
lookback, and futures symbol discovery. Existing explicit settings are preserved.
To enable these settings on an existing connection:

```sh
folio config set connections.binance.binance.history_days 90
folio config set connections.binance.binance.sync_interval_seconds 900
folio config set connections.binance.binance.discover_symbols true
```

Restart `folio.service` after changing configuration. Set the interval to `0` for
manual sync only. Scheduling applies to Binance; browser providers remain manual.
Rate-limit cooldowns take precedence. Authentication failures suspend automatic
attempts until an explicit `folio sync binance` succeeds, so credentials are not
requested repeatedly. Transient failures are retried on the next scheduled run.

```sh
folio sync binance --verbose
folio history binance
folio read binance trades --limit 1000
folio read binance income --limit 1000
folio read binance interest --limit 1000
```

Follow `next_offset` for stored reads. Live reads still return one native provider
page and do not write to the archive. Proposed Zond rules allow
[sync](binance-sync.zond), [coverage inspection](binance-coverage.zond), and
[paginated archive reads](binance-archive.zond) for the `binance`
connection. They contain no arbitrary endpoint, account, configuration or file input.
Review them before installing them on the receiver.

## Collection and coverage

Each successful history page commits its records and continuation atomically. A
failed or interrupted job keeps those pages; the next sync resumes the unfinished
work. `max_pages` bounds each job. Work is shared across streams, with time-window
splitting for full trade pages and persistent pagination for income. A daily overlap
reconciles late arrivals. Provider IDs deduplicate repeated pages and imports.

Futures symbols come from configured lists, current positions, archived income,
imported records and previously tracked symbols, including closed positions.
Spot pairs still need explicit configuration or imported history. Discovery cannot
prove that symbols absent from all available sources were never traded.

`folio history` reports account identities and, for each market/mode/resource/symbol,
requested bounds, completed ranges, missing ranges, pending/blocked windows, status
and last check. Range bounds are inclusive Unix milliseconds. `complete` describes
that stream's requested interval. `lifetime_complete` and
`symbol_discovery_complete` remain false; successful empty pages or empty symbol
lists do not prove complete account history. Imports alone do not certify coverage.
Data before the initial lookback is unknown even when every requested interval is complete.

Collection blocks uncovered income intervals older than its conservative 90-day
backfill horizon and other uncovered intervals older than 180 days, while continuing
newer intervals. Binance's ordinary futures income endpoint retains only three
months. Older history needs an export/import; the asynchronous download API has a
shared monthly request quota, so Folio does not request those exports automatically.
See [income history](https://developers.binance.com/docs/derivatives/portfolio-margin/account/Get-UM-Income-History)
and [transaction exports](https://developers.binance.com/docs/derivatives/portfolio-margin/account/Get-Download-Id-For-UM-Futures-Transaction-History).

Archive reads include retained records from both Classic and Portfolio source
ledgers. `source_mode` identifies that ledger and `archive_id` is unique across them;
provider IDs alone must not be joined across source ledgers. Records retain normalized fields and their native `source`, including income
`tradeId`/`info`. Decimals remain strings. Interest reads use Portfolio Margin's
margin-interest and negative-balance-interest endpoints and retain the source kind;
the two histories may overlap. Their amounts are account-level charges and must not
be blindly added together or attributed to a particular position. Negative-balance
interest has no provider transaction ID: its `identity_quality` is `content_derived`,
so identical source rows deduplicate but event multiplicity cannot be proven. Other account
modes explicitly report missing separate-interest coverage.

Disabling a market stops collection and removes its current snapshots, while its
archived history remains readable. A verified Binance UID survives key rotation.
When the UID cannot be read, a different key gets an isolated archive until its
identity can be verified. Switching accounts preserves the old archive:

```sh
folio history binance
folio read binance income --account binance:123456 --limit 1000
```

Old cached history migrates under its previously recorded UID/key without inventing
coverage. Back up `folio.sqlite3` using SQLite's backup API; the archive shares that
database with Folio's existing state.

## Importing older history

Imports are local and transactional. Select an account already listed by
`folio history`; the account is never inferred from a filename. Native JSON accepts
a row array or a successful live response's `items` wrapper. CSV accepts the same
native field names, or these export headings:

| Resource | Required CSV columns |
| --- | --- |
| Trades | Date(UTC), Symbol, Trade ID, Order ID, Side, Price, Quantity, Fee, Fee Coin |
| Income | Date(UTC), Symbol, Income Type, Income, Asset, Transaction ID |
| Interest | InterestAccuredTime, Asset, Interest; TxId distinguishes margin interest |

Trade imports also retain Realized PnL and Position Side when supplied. Income
imports retain Trade ID and Info. CSV times need an explicit timezone, a UTC heading,
or native millisecond timestamps. Missing IDs and ambiguous formats are rejected
instead of assigning guessed IDs that could duplicate live records. An export that
omits these identifiers must be obtained in a fuller format first. Imports are
limited to 16 MiB per file; split larger exports on row boundaries.

```sh
folio import binance income income.csv --market usdm \
  --account-mode portfolio --account binance:123456
folio import binance trades trades.json --market usdm \
  --account-mode portfolio --account binance:123456
```

Receipts record a file digest, count, account, market, mode and resource. Re-imports
are idempotent and do not overwrite an existing API record. Imported rows remain
available even if their timestamps fall outside API retention. They do not establish
that the export included every transaction or resolve a coverage gap automatically.
