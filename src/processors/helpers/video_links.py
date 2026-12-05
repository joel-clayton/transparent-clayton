"""Read a meeting's uploaded backup-video parts (URL + captured duration) from Redis.

Impure companion to the pure ``video_deep_link`` mapper in ``enrich_links``: both the
enrich stage (wiki summary) and the summary PDF resolve their per-item "watch from here"
links through here, so a transcript timestamp maps to the same part + offset everywhere
(one resolver, no drift). Durations are captured at upload (``upload_video``) and, for
older meetings, by ``scripts/backfill_video_durations.py``; a part whose duration isn't
captured yet comes back as ``None`` — the mapper then omits that meeting's per-item links
while the parts stay linked whole.
"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional

from celery_app import r
from src.meeting_types import MeetingType
from src.processors.helpers.enrich_links import VideoPart

logger = logging.getLogger(__name__)


def resolve_video_parts(meeting_type: MeetingType, meeting_key: str) -> List[VideoPart]:
    """Ordered ``(url, duration_seconds | None)`` per uploaded part, from
    ``video_link.<type>.<key>.<part>`` paired with ``video_duration.<type>.<key>.<part>``.
    One entry for a single-part meeting, several for a multi-part one, ``[]`` for a
    meeting with no video yet. Read-only/best-effort — any Redis hiccup yields ``[]``."""
    try:
        link_prefix = f"video_link.{meeting_type.key}.{meeting_key}."
        by_part: Dict[int, VideoPart] = {}
        for key in r.scan_iter(match=link_prefix + "*"):
            key_s = key.decode("utf-8") if isinstance(key, bytes) else key
            try:
                part = int(key_s.rsplit(".", 1)[1])
            except (IndexError, ValueError):
                continue
            raw_url = r.get(key)
            if not raw_url:
                continue
            url = raw_url.decode("utf-8") if isinstance(raw_url, bytes) else raw_url
            raw_dur = r.get(
                meeting_type.video_duration_key_template.format(
                    meeting_key=meeting_key, part_num=part
                )
            )
            duration: Optional[float] = None
            if raw_dur is not None:
                try:
                    duration = float(
                        raw_dur.decode("utf-8")
                        if isinstance(raw_dur, bytes)
                        else raw_dur
                    )
                except (TypeError, ValueError):
                    duration = None
            by_part[part] = (url, duration)
        return [by_part[p] for p in sorted(by_part)]
    except Exception:
        logger.warning("Video parts skipped for %s", meeting_key, exc_info=True)
        return []
