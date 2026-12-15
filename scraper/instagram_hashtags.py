"""Instagram hashtags, read through Apify: posts by anyone under a tag.

"Tienes que usar los #": the agencies' own accounts miss the agencies not
on the list and the owners selling themselves. A tag gathers them all. The
hashtag actor cannot be asked for a date, so each pass asks for a tag's
latest few posts and keeps only those published since the last pass —
the actor bills each post it returns (about 0,0023 $), new or not, which
is why the number per tag stays small.

Each post then goes the way of the agencies' posts (instagram_apify): the
cheap caption check, Claude for the facts, and the usual search.
"""
from __future__ import annotations

from scraper.instagram_apify import NEEDS_CONFIG, filter_items, to_raw  # noqa: F401

ACTOR = "apify~instagram-hashtag-scraper"


def actor_input(cfg: dict, since_iso: str | None) -> dict:
    base = dict(cfg.get("input") or {})
    base["hashtags"] = [h.lstrip("#") for h in base.get("hashtags") or []]
    base.setdefault("resultsType", "posts")
    base.setdefault("resultsLimit", 8)
    return base
