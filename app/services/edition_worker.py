#!/usr/bin/env python3
"""Standalone CLI / worker entrypoint for publishing due scheduled editions."""
import asyncio
import logging

from app.services.db import AsyncSessionLocal, init_db
from app.services.edition_service import publish_due_editions

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


async def main():
    await init_db()
    async with AsyncSessionLocal() as session:
        editions = await publish_due_editions(session)
        logger.info(f"Edition worker run completed: published {len(editions)} edition(s)")


if __name__ == "__main__":
    asyncio.run(main())
