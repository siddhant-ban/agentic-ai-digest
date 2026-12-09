"""Curated starter topic catalog and profile topic/feed resolution."""

from __future__ import annotations

from agentic_emailer.ingestion.rss import normalize_url
from agentic_emailer.models import RecipientProfile, RssFeedConfig, StarterTopic, TopicCategory

STARTER_CATEGORIES: tuple[TopicCategory, ...] = (
    "AI/Tech",
    "Startups/Business",
    "Markets/Finance",
    "Science/Health",
    "World/Policy",
)

STARTER_TOPICS: tuple[StarterTopic, ...] = (
    # AI/Tech (3)
    StarterTopic(
        id="ai-llm-releases",
        name="LLM & Foundation Models",
        category="AI/Tech",
        description="New model launches, open-weights releases, benchmarks, and frontier labs.",
        search_topic="LLM model releases",
        default_feeds=[
            RssFeedConfig(name="OpenAI News", url="https://openai.com/news/rss.xml"),
            RssFeedConfig(name="Hugging Face Blog", url="https://huggingface.co/blog/feed.xml"),
        ],
    ),
    StarterTopic(
        id="ai-agents-tooling",
        name="AI Agents & Developer Tooling",
        category="AI/Tech",
        description="Agentic frameworks, coding assistants, evals, and AI engineering tooling.",
        search_topic="AI agents and developer tooling",
        default_feeds=[
            RssFeedConfig(name="Google AI Blog", url="https://blog.google/technology/ai/rss/"),
            RssFeedConfig(
                name="MIT Tech Review AI",
                url="https://www.technologyreview.com/topic/artificial-intelligence/feed/",
            ),
        ],
    ),
    StarterTopic(
        id="cloud-cybersecurity",
        name="Cloud Infrastructure & Cybersecurity",
        category="AI/Tech",
        description="Cloud platforms, distributed systems, zero-days, and security advisories.",
        search_topic="cloud infrastructure and cybersecurity",
        default_feeds=[
            RssFeedConfig(
                name="Ars Technica Tech",
                url="https://feeds.arstechnica.com/arstechnica/technology-lab",
            ),
            RssFeedConfig(name="Krebs on Security", url="https://krebsonsecurity.com/feed/"),
        ],
    ),
    # Startups/Business (3)
    StarterTopic(
        id="startups-venture-capital",
        name="Startups & Venture Capital",
        category="Startups/Business",
        description="Seed-to-growth funding rounds, founder news, and venture trends.",
        search_topic="startups and venture capital",
        default_feeds=[
            RssFeedConfig(
                name="TechCrunch Startups",
                url="https://techcrunch.com/category/startups/feed/",
            ),
        ],
    ),
    StarterTopic(
        id="enterprise-saas",
        name="Enterprise Software & SaaS",
        category="Startups/Business",
        description="B2B software, enterprise AI adoption, GTM shifts, and cloud vendors.",
        search_topic="enterprise software and SaaS",
        default_feeds=[
            RssFeedConfig(
                name="TechCrunch Enterprise",
                url="https://techcrunch.com/category/enterprise/feed/",
            ),
        ],
    ),
    StarterTopic(
        id="semiconductors-compute",
        name="Semiconductors & Compute Hardware",
        category="Startups/Business",
        description="AI accelerators, chip manufacturing, NVIDIA/AMD/TSMC, and data centers.",
        search_topic="semiconductors and AI hardware",
        default_feeds=[
            RssFeedConfig(
                name="IEEE Spectrum Semiconductors",
                url="https://spectrum.ieee.org/feeds/topic/semiconductors.rss",
            ),
        ],
    ),
    # Markets/Finance (3)
    StarterTopic(
        id="macro-central-banks",
        name="Macroeconomics & Central Banks",
        category="Markets/Finance",
        description="Inflation, interest rates, Federal Reserve decisions, and global macro.",
        search_topic="macroeconomics and central banks",
        default_feeds=[
            RssFeedConfig(
                name="The Economist Finance",
                url="https://www.economist.com/finance-and-economics/rss.xml",
            ),
        ],
    ),
    StarterTopic(
        id="public-markets-earnings",
        name="Public Markets & Tech Earnings",
        category="Markets/Finance",
        description="Quarterly earnings, IPOs, M&A activity, and equity market movers.",
        search_topic="public markets and tech earnings",
        default_feeds=[
            RssFeedConfig(
                name="MarketWatch Top Stories",
                url="https://feeds.marketwatch.com/marketwatch/topstories/",
            ),
        ],
    ),
    StarterTopic(
        id="fintech-payments",
        name="Fintech & Digital Payments",
        category="Markets/Finance",
        description="Banking infrastructure, payment rails, stablecoins, and consumer fintech.",
        search_topic="fintech and digital payments",
        default_feeds=[
            RssFeedConfig(
                name="TechCrunch Fintech",
                url="https://techcrunch.com/category/fintech/feed/",
            ),
            RssFeedConfig(
                name="Payments Dive",
                url="https://www.paymentsdive.com/feeds/news/",
            ),
        ],
    ),
    # Science/Health (3)
    StarterTopic(
        id="biotech-digital-health",
        name="Biotech & Digital Health",
        category="Science/Health",
        description="Drug discovery, clinical trials, genomics, and healthcare AI.",
        search_topic="biotech and medical research",
        default_feeds=[
            RssFeedConfig(name="STAT News", url="https://www.statnews.com/feed/"),
        ],
    ),
    StarterTopic(
        id="climate-clean-energy",
        name="Climate Tech & Clean Energy",
        category="Science/Health",
        description="Grid storage, solar/nuclear power, EVs, and industrial decarbonization.",
        search_topic="climate tech and clean energy",
        default_feeds=[
            RssFeedConfig(name="Canary Media", url="https://www.canarymedia.com/feed"),
        ],
    ),
    StarterTopic(
        id="space-frontier-science",
        name="Space & Frontier Science",
        category="Science/Health",
        description="Launch vehicles, planetary exploration, physics, and quantum computing.",
        search_topic="space exploration and frontier science",
        default_feeds=[
            RssFeedConfig(
                name="NASA Breaking News",
                url="https://www.nasa.gov/rss/dyn/breaking_news.rss",
            ),
            RssFeedConfig(
                name="ScienceDaily Top Science",
                url="https://www.sciencedaily.com/rss/top/science.xml",
            ),
        ],
    ),
    # World/Policy (2)
    StarterTopic(
        id="tech-regulation-ai-policy",
        name="Tech Regulation & AI Policy",
        category="World/Policy",
        description="AI safety legislation, antitrust rulings, privacy rules, and export controls.",
        search_topic="AI policy and tech regulation",
        default_feeds=[
            RssFeedConfig(
                name="EFF Deeplinks",
                url="https://www.eff.org/rss/updates.xml",
            ),
            RssFeedConfig(
                name="Ars Technica Policy",
                url="https://feeds.arstechnica.com/arstechnica/tech-policy",
            ),
        ],
    ),
    StarterTopic(
        id="geopolitics-global-affairs",
        name="Geopolitics & Global Affairs",
        category="World/Policy",
        description="International diplomacy, trade policy, supply chains, and global events.",
        search_topic="geopolitics and global affairs",
        default_feeds=[
            RssFeedConfig(
                name="BBC World News",
                url="https://feeds.bbci.co.uk/news/world/rss.xml",
            ),
        ],
    ),
)

STARTER_TOPICS_BY_ID: dict[str, StarterTopic] = {topic.id: topic for topic in STARTER_TOPICS}


def list_starter_topics_by_category() -> dict[TopicCategory, list[StarterTopic]]:
    """Group starter topics into their 5 ordered catalog categories."""
    grouped: dict[TopicCategory, list[StarterTopic]] = {cat: [] for cat in STARTER_CATEGORIES}
    for topic in STARTER_TOPICS:
        grouped[topic.category].append(topic)
    return grouped


def resolve_profile_topics_and_feeds(
    profile: RecipientProfile,
) -> tuple[list[str], list[RssFeedConfig]]:
    """Resolve effective deduplicated topics and RSS feeds for a RecipientProfile.

    Combines curated `starter_topic_ids`, moderated `custom_topics`, legacy `topics`,
    starter `default_feeds`, validated `custom_feeds`, and legacy `rss_feeds`.
    """
    resolved_topics: list[str] = []
    seen_topics_lower: set[str] = set()
    resolved_feeds: list[RssFeedConfig] = []
    seen_feed_urls: set[str] = set()

    def _add_topic(raw: str) -> None:
        cleaned = raw.strip()
        key = cleaned.lower()
        if cleaned and key not in seen_topics_lower:
            seen_topics_lower.add(key)
            resolved_topics.append(cleaned)

    def _add_feed(feed: RssFeedConfig) -> None:
        norm = normalize_url(feed.url)
        if norm not in seen_feed_urls:
            seen_feed_urls.add(norm)
            resolved_feeds.append(feed)

    for topic_id in profile.starter_topic_ids:
        starter = STARTER_TOPICS_BY_ID.get(topic_id.strip())
        if starter is None:
            continue
        _add_topic(starter.search_topic)
        for feed in starter.default_feeds:
            _add_feed(feed)

    for custom_topic in profile.custom_topics:
        _add_topic(custom_topic)

    for legacy_topic in profile.topics:
        _add_topic(legacy_topic)

    for custom_feed in profile.custom_feeds:
        _add_feed(custom_feed)

    for legacy_feed in profile.rss_feeds:
        _add_feed(legacy_feed)

    return resolved_topics, resolved_feeds
