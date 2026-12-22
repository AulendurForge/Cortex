"""Model registry persistence utilities."""

import json
import logging
import re

from sqlalchemy import select

from ..models import ConfigKV, Model
from ..state import get_model_registry, set_model_registry

logger = logging.getLogger(__name__)


def durable_entries(entries: dict, managed_names: set[str], pool_urls: set[str]) -> dict:
    """Keep explicit admin routes. Older snapshots mixed all three kinds of entries."""
    transient_urls = pool_urls | {
        entry["url"] for name, entry in entries.items()
        if isinstance(entry, dict) and isinstance(entry.get("url"), str)
        and (name in managed_names or entry.get("source") == "managed")
    }
    result = {}
    for name, entry in entries.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("url"), str) or not entry["url"].strip():
            continue
        if name in managed_names or not name.strip():
            continue
        source = entry.get("source")
        if not source:
            # A legacy stop removed the primary route but could leave aliases
            # pointing at an engine's generated container name.
            if entry["url"] in transient_urls or re.fullmatch(r"http://(?:vllm|llamacpp)-model-\d+:\d+/?", entry["url"]):
                continue
        elif source != "manual":
            continue
        result[name] = {**entry, "source": "manual"}
    return result


async def restore_model_registry(session_factory, pool_urls: set[str]) -> None:
    """Start with durable routes only, before health discovery or reconciliation."""
    set_model_registry({})
    try:
        async with session_factory() as session:
            row = (await session.execute(select(ConfigKV).where(ConfigKV.key == "model_registry"))).scalar_one_or_none()
            if not row or not row.value:
                return
            data = json.loads(row.value)
            if not isinstance(data, dict):
                return
            names = set((await session.execute(select(Model.served_model_name))).scalars().all())
            routes = durable_entries(data, names, pool_urls)
            set_model_registry(routes)
            if routes != data:
                row.value = json.dumps(routes)
                await session.commit()
    except Exception:
        logger.exception("Failed to restore model registry")


async def persist_model_registry() -> bool:
    """Persist manual routes. The supervisor and static pools rebuild the rest.
    
    Returns:
        bool: True if persisted successfully, False otherwise
    """
    try:
        # Lazy imports to avoid circular dependencies
        from ..main import SessionLocal  # type: ignore
        
        if SessionLocal is None:
            logger.warning("SessionLocal not available, cannot persist registry")
            return False
        
        async with SessionLocal() as session:
            registry_data = {name: entry for name, entry in get_model_registry().items()
                             if entry.get("source") == "manual"}
            val = json.dumps(registry_data)
            
            row = (await session.execute(
                select(ConfigKV).where(ConfigKV.key == "model_registry")
            )).scalar_one_or_none()
            
            if row:
                row.value = val
            else:
                session.add(ConfigKV(key="model_registry", value=val))
            
            await session.commit()
            logger.debug(f"Registry persisted: {len(registry_data)} entries")
            return True
            
    except Exception as e:
        logger.error(f"Failed to persist model registry: {e}")
        return False
