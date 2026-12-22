"""Durable admission control for the standard OpenAI embedding models."""

import argparse
import logging
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterator, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

BudgetMode = Literal["migration", "weekly"]
SMALL = "text-embedding-3-small"
LARGE = "text-embedding-3-large"
CENTS_PER_MILLION = {SMALL: 2, LARGE: 13}
BASE_URL = "https://api.openai.com/v1"
# Keep v2's unit ($0.00000002, one original Small token) for both models.
# Existing limits, charges and in-flight reservations need no conversion.
_UNITS_PER_DOLLAR = 50_000_000
_APPLICATION_ID = 0x4F4D4542  # "OMEB"
_SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE allowances (
    mode TEXT PRIMARY KEY CHECK (mode IN ('migration', 'weekly')),
    token_limit INTEGER NOT NULL CHECK (token_limit > 0)
) STRICT;
CREATE TABLE active_allowance (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL REFERENCES allowances(mode)
) STRICT;
CREATE TABLE periods (
    period TEXT PRIMARY KEY,
    spent INTEGER NOT NULL CHECK (spent >= 0),
    warned INTEGER NOT NULL CHECK (warned IN (0, 1))
) STRICT;
CREATE TABLE reservations (
    id TEXT PRIMARY KEY,
    period TEXT NOT NULL REFERENCES periods(period),
    upper_tokens INTEGER NOT NULL CHECK (upper_tokens > 0)
) STRICT;
"""


def allowance_units(amount: Decimal) -> int:
    """Convert USD to ledger units, rounding the allowance down."""
    if not amount.is_finite() or not Decimal("0.00000002") <= amount < Decimal("200000000000"):
        raise ValueError("OPENAI_EMBEDDING_BUDGET_USD is outside the ledger's supported range")
    numerator, denominator = amount.as_integer_ratio()
    units = numerator * _UNITS_PER_DOLLAR // denominator
    if not 0 < units <= 2**63 - 1:
        raise ValueError("OPENAI_EMBEDDING_BUDGET_USD is outside the ledger's supported range")
    return units


def init_ledger(path: Path, allowances: dict[BudgetMode, int]) -> None:
    """Provision deliberately, outside the app. A used ledger cannot be replaced."""
    if not path.is_absolute():
        raise ValueError("The embedding budget ledger path must be absolute")
    if not allowances:
        raise ValueError("Provide at least one allowance")

    # An interrupted initialization leaves an unusable file. Runtime opens an
    # existing ledger read-write, so it cannot turn that file into fresh quota.
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("PRAGMA synchronous=FULL")
        db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        with db:
            db.executemany("INSERT INTO allowances VALUES (?, ?)", allowances.items())
            mode = "migration" if "migration" in allowances else "weekly"
            db.execute("INSERT INTO active_allowance VALUES (1, ?)", (mode,))
            db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
            db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class EmbeddingBudgetError(RuntimeError):
    """The provider cannot safely make an outbound request."""


def charge_units(model: str, tokens: int) -> int:
    """Round up per request. An odd Large token count costs one extra $0.00000001."""
    if model not in CENTS_PER_MILLION:
        raise EmbeddingBudgetError("OpenAI embedding price could not be verified.")
    return (tokens * CENTS_PER_MILLION[model] + 1) // 2


def _weekly_period() -> str:
    local = datetime.now(timezone.utc).astimezone(ZoneInfo("Europe/Madrid"))
    monday = local.date() - timedelta(days=local.weekday())
    return f"weekly:{monday.isoformat()}"


def _actual_usage(data: dict, upper_tokens: int, model: str) -> int | None:
    if data.get("model") != model:
        return None
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens")
    total = usage.get("total_tokens")
    # Require consistent prompt and total counts for this input-only model.
    # Bools, zero counts, and counts above the bound are unverifiable.
    if type(prompt) is int and type(total) is int and 0 < prompt == total <= upper_tokens:
        return prompt
    return None


@contextmanager
def _transaction(path: Path) -> Iterator[sqlite3.Connection]:
    try:
        with closing(sqlite3.connect(
            path.as_uri() + "?mode=rw", uri=True, timeout=1.0,
        )) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            application_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (application_id, version) != (_APPLICATION_ID, _SCHEMA_VERSION):
                raise EmbeddingBudgetError("OpenAI embedding budget ledger has an unknown format.")
            yield db
    except (sqlite3.Error, OSError, ZoneInfoNotFoundError, ValueError):
        raise EmbeddingBudgetError("OpenAI embedding budget ledger is unavailable.") from None


def activate_weekly(path: Path) -> None:
    """Retire migration spending across the fleet. Never reset a period."""
    with _transaction(path) as db:
        if not db.execute("SELECT 1 FROM allowances WHERE mode='weekly'").fetchone():
            raise EmbeddingBudgetError("The ledger has no weekly enrollment.")
        if db.execute("UPDATE active_allowance SET mode='weekly' WHERE id=1").rowcount != 1:
            raise EmbeddingBudgetError("The ledger has no active allowance.")


@dataclass(frozen=True)
class BudgetLedger:
    path: Path
    mode: BudgetMode
    limit: int
    model: str = SMALL

    def _key(self, reservation_id: str) -> str:
        # Legacy unqualified IDs always refer to Small at 2 cents/million.
        # A late reply can only release a reservation at its original rate.
        price = CENTS_PER_MILLION[self.model]
        if self.model == SMALL and price == 2:
            return reservation_id
        return f"{self.model}@{price}:{reservation_id}"

    def reserve(self, upper_tokens: int, *, following_units: int = 0) -> str:
        # Even an empty input is charged at least one token if its outcome is
        # uncertain. The byte bound covers any nonempty text sent to this model.
        upper_tokens = max(1, upper_tokens)
        cost = charge_units(self.model, upper_tokens)
        reservation_id = uuid4().hex
        with _transaction(self.path) as db:
            allowance = db.execute(
                "SELECT token_limit FROM allowances JOIN active_allowance USING (mode) WHERE mode=?",
                (self.mode,),
            ).fetchone()
            if allowance != (self.limit,):
                raise EmbeddingBudgetError(
                    "OpenAI embedding budget settings do not match the shared ledger enrollment."
                )

            period = _weekly_period() if self.mode == "weekly" else "migration"
            row = db.execute(
                "SELECT spent, warned FROM periods WHERE period=?", (period,)
            ).fetchone()
            spent, warned = row if row is not None else (0, 0)
            if cost + max(0, following_units) > self.limit - spent:
                logger.warning("embedding_budget_refused local")
                renewal = (
                    " It renews Monday at midnight in Europe/Madrid."
                    if self.mode == "weekly" else ""
                )
                raise EmbeddingBudgetError(
                    f"OpenAI embedding paused. The {self.mode} budget cannot cover the next "
                    f"operation.{renewal} Keyword search is available."
                )

            spent += cost
            warn = self.mode == "weekly" and not warned and spent >= (self.limit + 1) // 2
            db.execute(
                """
                INSERT INTO periods VALUES (?, ?, ?)
                ON CONFLICT(period) DO UPDATE SET spent=excluded.spent, warned=excluded.warned
                """,
                (period, spent, int(warn or warned)),
            )
            db.execute(
                "INSERT INTO reservations VALUES (?, ?, ?)",
                (self._key(reservation_id), period, upper_tokens),
            )
        # Commit before either the warning or permission to issue the request.
        if warn:
            logger.warning("OpenAI weekly embedding budget reached 50%, including reservations")
        return reservation_id

    def reconcile(self, reservation_id: str, data: dict, upper_tokens: int) -> None:
        upper_tokens = max(1, upper_tokens)
        actual = _actual_usage(data, upper_tokens, self.model)
        if actual is None:
            return
        try:
            with _transaction(self.path) as db:
                row = db.execute(
                    "SELECT period, upper_tokens FROM reservations WHERE id=?", (self._key(reservation_id),)
                ).fetchone()
                if row is None:
                    return
                period, reserved = row
                if reserved != upper_tokens:
                    return
                refund = charge_units(self.model, reserved) - charge_units(self.model, actual)
                db.execute(
                    "UPDATE periods SET spent=spent-? WHERE period=?", (refund, period)
                )
                db.execute("DELETE FROM reservations WHERE id=?", (self._key(reservation_id),))
        except EmbeddingBudgetError:
            # Authorization was already committed. Keeping the full reservation
            # is safe, and the valid vectors can still be used.
            logger.warning("OpenAI embedding budget could not reconcile provider usage")


def _main() -> None:
    parser = argparse.ArgumentParser(description="Provision an OpenAI embedding budget ledger")
    subparsers = parser.add_subparsers(dest="command", required=True)
    init = subparsers.add_parser("init")
    init.add_argument("path", type=Path)
    init.add_argument("--migration-usd", type=Decimal)
    init.add_argument("--weekly-usd", type=Decimal)
    switch = subparsers.add_parser("activate-weekly", help="Permanently end migration spending")
    switch.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "activate-weekly":
            activate_weekly(args.path)
            return
        amounts: dict[BudgetMode, Decimal | None] = {
            "migration": args.migration_usd,
            "weekly": args.weekly_usd,
        }
        init_ledger(args.path, {
            mode: allowance_units(amount) for mode, amount in amounts.items() if amount is not None
        })
    except (OSError, sqlite3.Error, ValueError, EmbeddingBudgetError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    _main()
