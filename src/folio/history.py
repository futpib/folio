"""Account-bound Binance archives and resumable, bounded history collection.

Successful pages and their continuation are committed together. Coverage describes
queried intervals, never an account's lifetime or the completeness of symbol discovery.
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from .models import SchemaChanged, Snapshot, SnapshotScope

DAY = 86_400_000
HISTORY_RESOURCES = {"trades", "income", "interest"}


def packed(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def source_mode(data):
    return "portfolio" if data.get("account_mode") == "portfolio" else "classic"


def gaps(start, end, intervals):
    """Inclusive complement; overlapping ranges and tasks are harmless."""
    cursor = start
    for low, high in sorted(intervals):
        if high < cursor:
            continue
        if low > end:
            break
        if cursor < low:
            yield cursor, min(end, low - 1)
        cursor = max(cursor, high + 1)
    if cursor <= end:
        yield cursor, end


class Archive:
    def __init__(self, store, connection):
        self.store, self.connection, self.identity = store, connection, None

    @staticmethod
    def initialize(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS history_accounts (
                connection TEXT NOT NULL, identity TEXT NOT NULL, created REAL NOT NULL,
                PRIMARY KEY(connection,identity));
            CREATE TABLE IF NOT EXISTS history_bindings (
                connection TEXT NOT NULL, fingerprint TEXT NOT NULL, identity TEXT NOT NULL,
                PRIMARY KEY(connection,fingerprint));
            CREATE TABLE IF NOT EXISTS history_active (
                connection TEXT PRIMARY KEY, identity TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS history_records (
                connection TEXT NOT NULL, identity TEXT NOT NULL, mode TEXT NOT NULL,
                resource TEXT NOT NULL, id TEXT NOT NULL, occurred_at TEXT,
                data TEXT NOT NULL, observed REAL NOT NULL,
                PRIMARY KEY(connection,identity,mode,resource,id));
            CREATE TABLE IF NOT EXISTS history_streams (
                connection TEXT NOT NULL, identity TEXT NOT NULL, stream TEXT NOT NULL,
                market TEXT NOT NULL, mode TEXT NOT NULL, resource TEXT NOT NULL,
                symbol TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
                checked REAL, status TEXT NOT NULL, error TEXT,
                PRIMARY KEY(connection,identity,stream));
            CREATE TABLE IF NOT EXISTS history_ranges (
                connection TEXT NOT NULL, identity TEXT NOT NULL, stream TEXT NOT NULL,
                low INTEGER NOT NULL, high INTEGER NOT NULL,
                PRIMARY KEY(connection,identity,stream,low,high));
            CREATE TABLE IF NOT EXISTS history_tasks (
                connection TEXT NOT NULL, identity TEXT NOT NULL, stream TEXT NOT NULL,
                low INTEGER NOT NULL, high INTEGER NOT NULL, page INTEGER NOT NULL DEFAULT 1,
                digest TEXT, blocked INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(connection,identity,stream,low,high));
            CREATE TABLE IF NOT EXISTS history_imports (
                connection TEXT NOT NULL, identity TEXT NOT NULL, digest TEXT NOT NULL,
                resource TEXT NOT NULL, market TEXT NOT NULL, mode TEXT NOT NULL,
                imported REAL NOT NULL, records INTEGER NOT NULL,
                PRIMARY KEY(connection,identity,digest,resource,market,mode));
        """)

    def bind(self, owner, fingerprint):
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            known = db.execute(
                "SELECT identity FROM history_bindings WHERE connection=? AND fingerprint=?",
                (self.connection, fingerprint),
            ).fetchone()
            self.identity = (
                f"binance:{owner}"
                if owner is not None
                else (known[0] if known else f"key:{fingerprint}")
            )
            # Migrate the old cache before any account switch can remove it. Its previous
            # verified UID/key, not the credentials of this request, identifies its owner.
            account = db.execute(
                "SELECT account_identity FROM connection_accounts WHERE id=?", (self.connection,)
            ).fetchone()
            key = db.execute(
                "SELECT credential_identity FROM connection_credentials WHERE id=?",
                (self.connection,),
            ).fetchone()
            old_identity = account[0] if account else f"key:{key[0]}" if key else None
            if old_identity:
                db.execute(
                    "INSERT OR IGNORE INTO history_accounts VALUES (?,?,?)",
                    (self.connection, old_identity, time.time()),
                )
                for row in db.execute(
                    "SELECT * FROM records WHERE connection=? AND resource IN "
                    "('trades','income','interest')",
                    (self.connection,),
                ).fetchall():
                    data = json.loads(row["data"])
                    db.execute(
                        "INSERT OR IGNORE INTO history_records VALUES (?,?,?,?,?,?,?,?)",
                        (
                            self.connection,
                            old_identity,
                            source_mode(data),
                            row["resource"],
                            row["id"],
                            row["occurred_at"],
                            row["data"],
                            row["observed"],
                        ),
                    )
            db.execute(
                "INSERT OR IGNORE INTO history_accounts VALUES (?,?,?)",
                (self.connection, self.identity, time.time()),
            )
            # A UID learned later can safely associate records collected with this same key.
            if owner is not None and known and known[0].startswith("key:"):
                db.execute(
                    "INSERT OR IGNORE INTO history_records "
                    "SELECT connection,?,mode,resource,id,occurred_at,data,observed "
                    "FROM history_records WHERE connection=? AND identity=?",
                    (self.identity, self.connection, known[0]),
                )
            previous = db.execute(
                "SELECT identity FROM history_active WHERE connection=?", (self.connection,)
            ).fetchone()
            previous_identity = previous[0] if previous else old_identity
            if previous_identity and previous_identity != self.identity:
                for table in ("records", "snapshots", "snapshot_scopes"):
                    db.execute(f"DELETE FROM {table} WHERE connection=?", (self.connection,))
            db.execute(
                "INSERT OR REPLACE INTO history_active VALUES (?,?)",
                (self.connection, self.identity),
            )
            db.execute(
                "INSERT OR REPLACE INTO history_bindings VALUES (?,?,?)",
                (self.connection, fingerprint, self.identity),
            )

    def active(self):
        with self.store.db() as db:
            row = db.execute(
                "SELECT identity FROM history_active WHERE connection=?", (self.connection,)
            ).fetchone()
        return row[0] if row else None

    def select(self, identity=None):
        identity = identity or self.active()
        if identity is None:
            return None
        with self.store.db() as db:
            exists = db.execute(
                "SELECT 1 FROM history_accounts WHERE connection=? AND identity=?",
                (self.connection, identity),
            ).fetchone()
        if not exists:
            raise ValueError("unknown archived account; inspect 'folio history CONNECTION'")
        self.identity = identity
        return identity

    def symbols(self, market, mode):
        with self.store.db() as db:
            values = db.execute(
                "SELECT DISTINCT json_extract(data,'$.symbol') FROM history_records "
                "WHERE connection=? AND identity=? AND mode=? "
                "AND json_extract(data,'$.market')=? UNION "
                "SELECT symbol FROM history_streams WHERE connection=? AND identity=? "
                "AND market=? AND mode=? AND resource='trades'",
                (
                    self.connection,
                    self.identity,
                    mode,
                    market,
                    self.connection,
                    self.identity,
                    market,
                    mode,
                ),
            ).fetchall()
        return {
            v[0] for v in values if isinstance(v[0], str) and re.fullmatch(r"[A-Z0-9_]{1,40}", v[0])
        }

    def plan(self, market, mode, resource, symbol, start, end):
        stream = packed([market, mode, resource, symbol])
        prefix = (self.connection, self.identity, stream)
        step = DAY if market == "spot" else 7 * DAY
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT start,end FROM history_streams "
                "WHERE connection=? AND identity=? AND stream=?",
                prefix,
            ).fetchone()
            if old:
                start = min(start, old["start"])
            db.execute(
                "INSERT INTO history_streams VALUES (?,?,?,?,?,?,?,?,?,NULL,'pending',NULL) "
                "ON CONFLICT(connection,identity,stream) DO UPDATE SET "
                "start=MIN(start,excluded.start),end=MAX(end,excluded.end)",
                (*prefix, market, mode, resource, symbol, start, end),
            )
            intervals = [
                tuple(r)
                for r in db.execute(
                    "SELECT low,high FROM history_ranges WHERE connection=? AND identity=? "
                    "AND stream=? UNION SELECT low,high FROM history_tasks "
                    "WHERE connection=? AND identity=? AND stream=?",
                    (*prefix, *prefix),
                )
            ]
            for low, high in gaps(start, end, intervals):
                for a in range(low, high + 1, step):
                    db.execute(
                        "INSERT OR IGNORE INTO history_tasks "
                        "(connection,identity,stream,low,high) VALUES (?,?,?,?,?)",
                        (*prefix, a, min(a + step - 1, high)),
                    )
            # Reconcile late arrivals at the boundary, without restarting a pending page.
            if old and end > old["end"]:
                low = max(start, old["end"] - DAY + 1)
                db.execute(
                    "INSERT OR IGNORE INTO history_tasks "
                    "(connection,identity,stream,low,high) VALUES (?,?,?,?,?)",
                    (*prefix, low, old["end"]),
                )
        return stream

    def task(self, stream):
        with self.store.db() as db:
            row = db.execute(
                "SELECT * FROM history_tasks WHERE connection=? AND identity=? "
                "AND stream=? AND blocked=0 ORDER BY low,high LIMIT 1",
                (self.connection, self.identity, stream),
            ).fetchone()
        return dict(row) if row else None

    def state(self, stream, status, error=None):
        with self.store.db() as db:
            blocked = db.execute(
                "SELECT 1 FROM history_tasks WHERE connection=? AND identity=? AND stream=? "
                "AND blocked=1 LIMIT 1",
                (self.connection, self.identity, stream),
            ).fetchone()
            if blocked and status in {"complete", "pending"}:
                status, error = "gap", "Blocked intervals require an export or investigation"
            db.execute(
                "UPDATE history_streams SET status=?,error=?,checked=? "
                "WHERE connection=? AND identity=? AND stream=?",
                (status, error, time.time(), self.connection, self.identity, stream),
            )

    def expire(self, task, floor):
        prefix = (self.connection, self.identity, task["stream"])
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM history_tasks WHERE connection=? AND identity=? "
                "AND stream=? AND low=? AND high=?",
                (*prefix, task["low"], task["high"]),
            )
            db.execute(
                "INSERT OR IGNORE INTO history_tasks "
                "(connection,identity,stream,low,high,blocked) VALUES (?,?,?,?,?,1)",
                (*prefix, task["low"], min(task["high"], floor - 1)),
            )
            if task["high"] >= floor:
                db.execute(
                    "INSERT OR IGNORE INTO history_tasks "
                    "(connection,identity,stream,low,high) VALUES (?,?,?,?,?)",
                    (*prefix, floor, task["high"]),
                )

    def priorities(self):
        with self.store.db() as db:
            return {
                r[0]: r[1] or 0
                for r in db.execute(
                    "SELECT stream,checked FROM history_streams WHERE connection=? AND identity=?",
                    (self.connection, self.identity),
                )
            }

    def checkpoint(self, task, records, *, more=False, split=False, blocked=False):
        prefix = (self.connection, self.identity, task["stream"])
        bounds = (*prefix, task["low"], task["high"])
        digest = hashlib.sha256(packed(sorted(r.id for r in records)).encode()).hexdigest()
        if more and task["digest"] == digest:
            blocked = True
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.save_records(db, records)
            if blocked:
                db.execute(
                    "UPDATE history_tasks SET blocked=1 WHERE connection=? "
                    "AND identity=? AND stream=? AND low=? AND high=?",
                    bounds,
                )
            elif more:
                db.execute(
                    "UPDATE history_tasks SET page=page+1,digest=? WHERE connection=? "
                    "AND identity=? AND stream=? AND low=? AND high=?",
                    (digest, *bounds),
                )
            else:
                db.execute(
                    "DELETE FROM history_tasks WHERE connection=? AND identity=? "
                    "AND stream=? AND low=? AND high=?",
                    bounds,
                )
                if split:
                    middle = (task["low"] + task["high"]) // 2
                    for low, high in ((task["low"], middle), (middle + 1, task["high"])):
                        db.execute(
                            "INSERT OR IGNORE INTO history_tasks "
                            "(connection,identity,stream,low,high) VALUES (?,?,?,?,?)",
                            (*prefix, low, high),
                        )
                else:
                    low, high = task["low"], task["high"]
                    overlaps = db.execute(
                        "SELECT low,high FROM history_ranges WHERE connection=? AND identity=? "
                        "AND stream=? AND low<=? AND high>=?",
                        (*prefix, high + 1, low - 1),
                    ).fetchall()
                    for a, b in overlaps:
                        low, high = min(low, a), max(high, b)
                        db.execute(
                            "DELETE FROM history_ranges WHERE connection=? AND identity=? "
                            "AND stream=? AND low=? AND high=?",
                            (*prefix, a, b),
                        )
                    db.execute(
                        "INSERT OR IGNORE INTO history_ranges VALUES (?,?,?,?,?)",
                        (*prefix, low, high),
                    )
            pending, blocked_count = db.execute(
                "SELECT COUNT(*),COALESCE(SUM(blocked),0) FROM history_tasks "
                "WHERE connection=? AND identity=? AND stream=?",
                prefix,
            ).fetchone()
            state = "gap" if blocked_count else "pending" if pending else "complete"
            db.execute(
                "UPDATE history_streams SET status=?,checked=?,error=? "
                "WHERE connection=? AND identity=? AND stream=?",
                (
                    state,
                    time.time(),
                    "Blocked history interval" if blocked_count else None,
                    *prefix,
                ),
            )
        return blocked

    def save_records(self, db, records, *, replace=True):
        for row in records:
            db.execute(
                "INSERT INTO history_records VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(connection,identity,mode,resource,id) "
                + (
                    "DO UPDATE SET data=excluded.data,occurred_at=excluded.occurred_at,"
                    "observed=excluded.observed"
                    if replace
                    else "DO NOTHING"
                ),
                (
                    self.connection,
                    self.identity,
                    source_mode(row.data),
                    row.resource,
                    row.id,
                    row.occurred_at,
                    packed(row.data),
                    time.time(),
                ),
            )

    def status(self, identity=None):
        with self.store.db() as db:
            accounts = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM history_accounts WHERE connection=? ORDER BY created",
                    (self.connection,),
                )
            ]
        if self.select(identity) is None:
            return {
                "accounts": accounts,
                "account": None,
                "streams": [],
                "lifetime_complete": False,
                "symbol_discovery_complete": False,
            }
        prefix = (self.connection, self.identity)
        with self.store.db() as db:
            streams = []
            for row in db.execute(
                "SELECT * FROM history_streams WHERE connection=? AND identity=? ORDER BY stream",
                prefix,
            ):
                key = (*prefix, row["stream"])
                ranges = [
                    tuple(r)
                    for r in db.execute(
                        "SELECT low,high FROM history_ranges WHERE connection=? AND identity=? "
                        "AND stream=? ORDER BY low",
                        key,
                    )
                ]
                pending = db.execute(
                    "SELECT COUNT(*) FROM history_tasks WHERE connection=? "
                    "AND identity=? AND stream=?",
                    key,
                ).fetchone()[0]
                missing = list(gaps(row["start"], row["end"], ranges))
                blocked = [
                    tuple(r)
                    for r in db.execute(
                        "SELECT low,high FROM history_tasks WHERE connection=? AND identity=? "
                        "AND stream=? AND blocked=1 ORDER BY low",
                        key,
                    )
                ]
                streams.append(
                    {
                        **dict(row),
                        "ranges": ranges,
                        "missing": missing,
                        "pending_windows": pending,
                        "blocked_windows": blocked,
                        "complete": not missing and not pending and row["status"] == "complete",
                    }
                )
            imports = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM history_imports WHERE connection=? AND identity=?", prefix
                )
            ]
        return {
            "accounts": accounts,
            "account": self.identity,
            "streams": streams,
            "imports": imports,
            "lifetime_complete": False,
            "symbol_discovery_complete": False,
            "uncollected_interest_modes": ["classic", "portfolio_pro", "portfolio_pro_span"],
            "timestamps": "inclusive Unix milliseconds; checked/observed are Unix seconds",
        }

    def read(self, resource, since, limit, offset, identity=None):
        if resource not in HISTORY_RESOURCES or self.select(identity) is None:
            return None
        with self.store.db() as db:
            values = db.execute(
                "SELECT * FROM history_records WHERE connection=? AND identity=? AND resource=? "
                "AND (? IS NULL OR occurred_at IS NULL OR occurred_at>=?) "
                "ORDER BY COALESCE(occurred_at,''),mode,id LIMIT ? OFFSET ?",
                (self.connection, self.identity, resource, since, since, limit + 1, offset),
            ).fetchall()
        return {
            "connection": self.connection,
            "resource": resource,
            "account": self.identity,
            "source": "archive",
            "history": self.status(self.identity),
            "items": [
                {
                    "id": r["id"],
                    "archive_id": f"{r['mode']}:{r['id']}",
                    "source_mode": r["mode"],
                    "occurred_at": r["occurred_at"],
                    "observed_at": r["observed"],
                    **json.loads(r["data"]),
                }
                for r in values[:limit]
            ],
            "next_offset": offset + limit if len(values) > limit else None,
            "undated_included": since is not None,
        }


def interest_record(kind, row):
    from .binance import decimal, ident, iso, record, text

    when, asset = row["interestAccuredTime"], text(row["asset"])
    key = (
        ident(row["txId"])
        if kind == "margin"
        else f"{asset}:{when}:{hashlib.sha256(packed(row).encode()).hexdigest()}"
    )
    return record(
        "interest",
        f"{kind}:{key}",
        "portfolio",
        {
            "interest_kind": kind,
            "asset": asset,
            "amount": decimal(row["interest"]),
            "source": row,
            "account_mode": "portfolio",
            "allocation": "account",
            "amount_convention": "positive charge",
            "identity_quality": "provider_id" if kind == "margin" else "content_derived",
        },
        iso(when),
    )


async def collect_history(
    connector, client, current, scopes, warnings, denials, mode, api_modes, owner, binding
):
    from .binance import (
        PAGE_SIZE,
        AccessDenied,
        ModeUnavailable,
        income_record,
        iso,
        millis,
        rows,
        trade_record,
    )

    archive = connector.archive
    archive.bind(owner, binding)
    options = connector.options
    streams = {}
    ends = {m: connector.clocks[m][0] for m in options.markets}

    def plan(market, selected, resource, symbol=""):
        end = ends.get(market, connector.clocks["spot"][0])
        stream = archive.plan(
            market, selected, resource, symbol, end - options.history_days * DAY + 1, end
        )
        streams[stream] = (market, selected, resource, symbol)
        return stream

    def discover():
        for market in options.markets:
            selected = api_modes.get(market, "classic")
            symbols = set(getattr(options, f"{market}_symbols"))
            if options.discover_symbols:
                symbols.update(archive.symbols(market, selected))
                symbols.update(
                    r.data["symbol"]
                    for r in current
                    if r.resource == "positions" and r.data["market"] == market
                )
            for symbol in sorted(symbols):
                key = packed([market, selected, "trades", symbol])
                if key not in streams:
                    plan(market, selected, "trades", symbol)

    for market in options.markets:
        if market != "spot":
            plan(market, api_modes.get(market, "classic"), "income")
    if mode == "portfolio":
        plan("portfolio", "portfolio", "interest", "margin")
        plan("portfolio", "portfolio", "interest", "negative")
    discover()
    skipped = set()
    touched = set()
    count = 0
    # One page per stream per round prevents a busy symbol from starving the rest.
    while count < connector.connection.max_pages:
        progressed = False
        priorities = archive.priorities()
        for stream in sorted(streams, key=lambda key: priorities.get(key, 0)):
            market, selected, resource, symbol = streams[stream]
            if stream in skipped or count >= connector.connection.max_pages:
                continue
            task = archive.task(stream)
            if task is None:
                continue
            # Never certify silently truncated data after an outage exceeds API retention.
            retention = 90 * DAY if resource == "income" else 180 * DAY
            floor = ends.get(market, connector.clocks["spot"][0]) - retention + 1
            if task["low"] < floor:
                archive.expire(task, floor)
                archive.state(
                    stream, "gap", "Outside the automatic API backfill horizon; import history"
                )
                progressed = True
                continue
            count += 1
            progressed = True
            limit = 100 if resource == "interest" else PAGE_SIZE
            params = {"startTime": task["low"], "endTime": task["high"]}
            if resource == "trades":
                params.update(symbol=symbol, limit=limit)
                operation = "trades"
            elif resource == "income":
                params.update(page=task["page"], limit=limit)
                operation = "income"
            else:
                params["size"] = limit
                if symbol == "margin":
                    params["current"] = task["page"]
                operation = f"{symbol}_interest"
            try:
                payload = await connector.request(
                    client, market, operation, api_mode=selected, **params
                )
            except (AccessDenied, ModeUnavailable) as error:
                denials.append(error)
                warnings.append(str(error))
                archive.state(stream, "denied", "Provider denied this history section")
                skipped.add(stream)
                continue
            values = rows(
                payload["rows"] if resource == "interest" and symbol == "margin" else payload
            )
            touched.add((market, resource))
            records = []
            for row in values:
                when = millis(row["interestAccuredTime"] if resource == "interest" else row["time"])
                if not task["low"] <= when <= task["high"]:
                    raise SchemaChanged("Binance returned history outside the requested range.")
                normalized = (
                    trade_record(market, symbol, row)
                    if resource == "trades"
                    else income_record(market, row)
                    if resource == "income"
                    else interest_record(symbol, row)
                )
                normalized.data["account_mode"] = mode if mode != "classic" else selected
                records.append(normalized)
            full = len(values) >= limit
            paged = resource == "income" or (resource == "interest" and symbol == "margin")
            blocked = archive.checkpoint(
                task,
                records,
                more=full and paged,
                split=full and not paged and task["low"] < task["high"],
                blocked=full and not paged and task["low"] == task["high"],
            )
            if blocked:
                archive.state(stream, "gap", "Pagination did not advance or timestamp is too dense")
                skipped.add(stream)
            else:
                archive.state(stream, "pending" if archive.task(stream) else "complete")
            if resource == "income":
                discover()
        if not progressed:
            break

    report = archive.status(archive.identity)
    relevant = [s for s in report["streams"] if s["stream"] in streams]
    for key in {(s["market"], s["resource"]) for s in relevant}:
        group = [s for s in relevant if (s["market"], s["resource"]) == key]
        status = (
            "complete"
            if all(s["complete"] for s in group)
            else "denied"
            if all(s["status"] == "denied" for s in group)
            else "incomplete"
        )
        scopes[key] = SnapshotScope(
            market=key[0], resource=key[1], refreshed=key in touched, status=status
        )
    for market in options.markets:
        if not any(s["market"] == market and s["resource"] == "trades" for s in relevant):
            scopes[(market, "trades")] = SnapshotScope(
                market=market, resource="trades", refreshed=False, status="incomplete"
            )
            warnings.append(
                f"{market}: no trade symbols discovered or configured; history unverified"
            )
    complete = not warnings and all(s.status == "complete" for s in scopes.values())
    if not any(s.refreshed for s in scopes.values()) and not touched and denials:
        raise denials[0]
    return Snapshot(
        records=current,
        resources=list(connector.connection.resources),
        complete=complete,
        coverage=f"account mode={mode} | durable archive; {count} history requests; "
        f"through {iso(max(ends.values()))}; consult structured history coverage; "
        "symbol discovery and lifetime coverage are not certified",
        account_identity=f"binance:{owner}" if owner is not None else None,
        credential_identity=binding,
        scopes=list(scopes.values()),
        warnings=warnings,
    )
