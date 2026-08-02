"""Backfill v2 integrity hashes over existing memories.

Verify-on-read (INTEGRITY_READ_MODE) can only drop *mismatched* rows safely because unsigned
and legacy-v1 rows still exist from before v2 signing. This script closes that gap so a
deployment can move to the hardened posture (drop + INTEGRITY_REQUIRE_SIGNED=true):

  - unsigned rows (integrity_hash IS NULL)  -> sign with v2
  - legacy v1 rows (bare hex, no "v2:")     -> re-sign with v2 (which also covers scope +
                                                trust_level, closing the DB-scope-flip gap)
  - v2 rows                                  -> left untouched

It is idempotent (a second run signs nothing) and batched. Run it once per deployment before
enabling INTEGRITY_REQUIRE_SIGNED.

Usage:
    python scripts/backfill_integrity.py [--dry-run] [--project-id PROJ] [--batch-size N]

Requires the same env as the server (AEGIS_API_KEY / AEGIS_INTEGRITY_KEY, DATABASE_URL). On
Windows, asyncpg needs the selector event loop; this script sets it explicitly.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# Match the server's import layout (routers import bare module names).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

from sqlalchemy import select  # noqa: E402

import database  # noqa: E402
from config import get_settings  # noqa: E402
from integrity import V2_PREFIX, sign_memory  # noqa: E402
from models import Memory  # noqa: E402


async def backfill(*, dry_run: bool, project_id: str | None, batch_size: int, session_factory=None) -> dict:
    settings = get_settings()
    key = settings.get_integrity_key()
    counts = {"scanned": 0, "signed_unsigned": 0, "upgraded_v1": 0, "already_v2": 0}

    # Resolve the factory at call time, not import time: tests swap
    # database.AsyncSessionLocal onto the integration engine after this module is imported.
    factory = session_factory or database.AsyncSessionLocal

    last_id = ""
    async with factory() as db:
        while True:
            stmt = select(Memory).where(Memory.id > last_id).order_by(Memory.id).limit(batch_size)
            if project_id:
                stmt = stmt.where(Memory.project_id == project_id)
            rows = (await db.execute(stmt)).scalars().all()
            if not rows:
                break

            for mem in rows:
                counts["scanned"] += 1
                last_id = mem.id
                stored = mem.integrity_hash
                if stored and stored.startswith(V2_PREFIX):
                    counts["already_v2"] += 1
                    continue
                if not dry_run:
                    mem.integrity_hash = sign_memory(mem, key)
                counts["signed_unsigned" if not stored else "upgraded_v1"] += 1

            if not dry_run:
                await db.commit()

    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill v2 integrity hashes.")
    parser.add_argument("--dry-run", action="store_true", help="Report counts without writing.")
    parser.add_argument("--project-id", default=None, help="Limit to one project.")
    parser.add_argument("--batch-size", type=int, default=500)
    args = parser.parse_args()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    counts = asyncio.run(
        backfill(dry_run=args.dry_run, project_id=args.project_id, batch_size=args.batch_size)
    )
    prefix = "[dry-run] " if args.dry_run else ""
    print(
        f"{prefix}scanned={counts['scanned']} "
        f"signed_unsigned={counts['signed_unsigned']} "
        f"upgraded_v1={counts['upgraded_v1']} "
        f"already_v2={counts['already_v2']}"
    )


if __name__ == "__main__":
    main()
