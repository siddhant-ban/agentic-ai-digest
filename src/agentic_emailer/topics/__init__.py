"""Curated starter topics, deterministic validation, and LLM topic moderation."""

from agentic_emailer.topics.catalog import (
    STARTER_CATEGORIES,
    STARTER_TOPICS,
    STARTER_TOPICS_BY_ID,
    list_starter_topics_by_category,
    merge_feed_configs,
    resolve_profile_topics_and_feeds,
)
from agentic_emailer.topics.moderator import moderate_custom_topic
from agentic_emailer.topics.validation import (
    is_domain_blocked,
    is_profile_due,
    lookback_hours_for_cadence,
    sanitize_subject_prefix,
    sanitize_topic_for_prompt,
    validate_and_sanitize_topic,
    validate_rss_feed_url,
)

__all__ = [
    "STARTER_CATEGORIES",
    "STARTER_TOPICS",
    "STARTER_TOPICS_BY_ID",
    "is_domain_blocked",
    "is_profile_due",
    "list_starter_topics_by_category",
    "lookback_hours_for_cadence",
    "merge_feed_configs",
    "moderate_custom_topic",
    "resolve_profile_topics_and_feeds",
    "sanitize_subject_prefix",
    "sanitize_topic_for_prompt",
    "validate_and_sanitize_topic",
    "validate_rss_feed_url",
]
