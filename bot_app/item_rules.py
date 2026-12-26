"""Item rules shared by statistics and match embeds."""

from __future__ import annotations

from typing import Any, Mapping

from .ddragon import ItemMetadata

# Data Dragon normally supplies the ``Boots`` tag. Keep the common IDs as a
# fallback because historical matches must remain classifiable during a CDN
# outage or when an older item catalog is incomplete.
KNOWN_BOOT_IDS = frozenset({
    1001, 3005, 3006, 3008, 3009, 3010, 3013, 3020, 3047, 3111, 3117, 3158,
    3168, 3170, 3171, 3172, 3173, 3174, 3175, 3176,
})


def is_boot_item(identifier: int, item: ItemMetadata | None) -> bool:
    """Classify a completed boot even when historical tags are incomplete.

    Data Dragon's ``Boots`` tag is authoritative when present, but older or
    partially cached catalogs have omitted that tag for named boot upgrades.
    The name check is deliberately limited to the vocabulary used by League's
    boot items so ordinary items such as Manamune are not misclassified.
    """
    if identifier in KNOWN_BOOT_IDS:
        return True
    if item is None:
        return False
    tags = {tag.casefold() for tag in item.tags}
    if "boots" in tags or "boot" in tags:
        return True
    name = item.name.casefold()
    return any(word in name for word in ("boots", "shoes", "greaves", "treads"))


def is_completed_item(item: ItemMetadata | None) -> bool:
    """Classify a non-boot final item across Data Dragon catalog revisions.

    Current Data Dragon normally marks legendary items with depth 3. Some
    patch catalogs have supplied a different depth (or omitted it) while
    still retaining the item's component list. The ``into`` list prevents
    that fallback from promoting an intermediate component into a final
    item: an item with an upgrade path is not a completed item.
    """
    if item is None:
        return False
    if item.depth == 3 or (item.depth is not None and item.depth > 3):
        return True
    return bool(item.from_ids) and not item.into_ids and item.depth != 1


def last_held_boot(
    timeline: Mapping[str, Any] | None,
    participant_id: Any,
    metadata: Mapping[int, ItemMetadata] | None = None,
) -> tuple[int, str] | None:
    """Return the latest still-held boot purchase for one participant."""
    if not timeline or participant_id is None:
        return None
    try:
        wanted_id = int(participant_id)
    except (TypeError, ValueError):
        return None
    active: dict[int, tuple[int, str]] = {}
    for frame in (timeline.get("info", {}).get("frames", []) or []):
        for event in (frame.get("events", []) or []):
            try:
                if int(event.get("participantId")) != wanted_id:
                    continue
            except (TypeError, ValueError):
                continue
            event_type = event.get("type")
            item_id = event.get("itemId")
            try:
                identifier = int(item_id)
            except (TypeError, ValueError):
                identifier = 0
            is_boot = is_boot_item(identifier, (metadata or {}).get(identifier))
            if event_type == "ITEM_PURCHASED" and is_boot:
                active[identifier] = (int(event.get("timestamp", 0)), str(identifier))
            elif event_type == "ITEM_SOLD":
                active.pop(identifier, None)
            elif event_type == "ITEM_DESTROYED":
                # In the 2026 bot-lane role quest, Riot removes the boots
                # from the normal six-slot inventory and places them in the
                # dedicated role-quest slot. The timeline reports that move
                # as ITEM_DESTROYED, so preserve the purchase for ADC stats.
                if not is_boot:
                    active.pop(identifier, None)
            elif event_type == "ITEM_UNDO":
                for key in (event.get("beforeId"), event.get("itemId")):
                    try:
                        active.pop(int(key), None)
                    except (TypeError, ValueError):
                        pass
                try:
                    after_id = int(event.get("afterId"))
                except (TypeError, ValueError):
                    after_id = 0
                if is_boot_item(after_id, (metadata or {}).get(after_id)):
                    active[after_id] = (int(event.get("timestamp", 0)), str(after_id))
    if not active:
        return None
    return max(active.values(), key=lambda row: row[0])
