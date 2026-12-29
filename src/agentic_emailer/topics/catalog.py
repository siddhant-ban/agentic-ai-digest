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

# Bilingual (EN + FR) keyword sets for deterministic filtering of broad court/legal feeds
CANADIAN_IP_KEYWORDS: tuple[str, ...] = (
    # Core statutory IP (EN + FR)
    "patent",
    "trademark",
    "trade-mark",
    "copyright",
    "industrial design",
    "intellectual property",
    "ip",
    "brevet",
    "marque de commerce",
    "droit d'auteur",
    "propriété intellectuelle",
    "dessin industriel",
    # Commercial IP, trade secrets & passing off
    "trade secret",
    "secret commercial",
    "passing off",
    "confidential information",
    "breach of confidence",
    "ip licensing",
    # Tribunals, regulators & IP associations
    "cipo",
    "tmob",
    "ipic",
    "wipo",
    "copyright board",
    "patent appeal board",
    "commissioner of patents",
    "socan",
    # Pharma / life sciences IP
    "pm(noc)",
    "patented medicines",
    "noc regulations",
    "biosimilar",
    "data protection",
    # Domain names & anti-counterfeiting
    "cira",
    "cdrp",
    "udrp",
    "domain name",
    "anti-counterfeit",
    "counterfeit",
    "border enforcement",
    # Statutory & litigation doctrine + annual reports
    "patent act",
    "trademarks act",
    "copyright act",
    "infringement",
    "obviousness",
    "anticipation",
    "expungement",
    "s. 45",
    "fair dealing",
    "resale right",
    "ip canada report",
)

CANADIAN_IP_AND_AI_POLICY_KEYWORDS: tuple[str, ...] = CANADIAN_IP_KEYWORDS + (
    "ai training",
    "generative ai",
    "artificial intelligence",
    "data privacy",
    "pipeda",
    "ai sovereignty",
    "text and data mining",
)

LSO_KEYWORDS: tuple[str, ...] = (
    "law society of ontario",
    "lso",
    "bencher",
    "convocation",
    "cpd",
    "continuing professional development",
    "rules of professional conduct",
    "annual report",
    "ontario bar",
    "licensing process",
    "law society tribunal",
    "rules of civil procedure",
    "practice direction",
)

CANADIAN_IP_AND_LSO_KEYWORDS: tuple[str, ...] = CANADIAN_IP_KEYWORDS + LSO_KEYWORDS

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
            RssFeedConfig(
                name="TechCrunch AI",
                url="https://techcrunch.com/category/artificial-intelligence/feed/",
                max_items=6,
            ),
            RssFeedConfig(
                name="The Verge AI",
                url="https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
                max_items=6,
            ),
            RssFeedConfig(
                name="The Decoder",
                url="https://the-decoder.com/feed/",
                max_items=5,
            ),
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
            RssFeedConfig(
                name="Simon Willison's Weblog",
                url="https://simonwillison.net/atom/everything/",
                max_items=5,
            ),
            RssFeedConfig(
                name="MarkTechPost",
                url="https://www.marktechpost.com/feed/",
                max_items=5,
            ),
            RssFeedConfig(
                name="Ars Technica AI",
                url="https://arstechnica.com/ai/feed/",
                max_items=5,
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
    # World/Policy (3)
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
    StarterTopic(
        id="ontario-canadian-ip-law",
        name="Ontario & Canadian IP Law",
        category="World/Policy",
        description=(
            "Canadian & Ontario IP judgments (SCC, FC, FCA, ONCA, ONSC, TMOB, PAB, "
            "Copyright Board), CIPO/LSO updates & annual reports, plus key US/EU IP developments."
        ),
        search_topic="Ontario and Canadian IP law (patents, trademarks, copyright)",
        default_feeds=[
            # Tier 1: Federal IP Tribunals (100% IP — unfiltered)
            RssFeedConfig(
                name="CanLII Trademarks Opposition Board (TMOB)",
                url="https://www.canlii.org/en/ca/tmob/rss_new.xml",
                max_items=4,
            ),
            RssFeedConfig(
                name="CanLII Commissioner of Patents (PAB)",
                url="https://www.canlii.org/en/ca/cacp/rss_new.xml",
                max_items=4,
            ),
            RssFeedConfig(
                name="CanLII Copyright Board of Canada",
                url="https://www.canlii.org/en/ca/cb/rss_new.xml",
                max_items=4,
            ),
            # Tier 1: Primary Appellate & Trial Courts (strict EN + FR IP keyword filter)
            RssFeedConfig(
                name="CanLII Supreme Court of Canada",
                url="https://www.canlii.org/en/ca/scc/rss_new.xml",
                include_keywords=list(CANADIAN_IP_KEYWORDS),
                max_items=5,
            ),
            RssFeedConfig(
                name="CanLII Federal Court of Appeal",
                url="https://www.canlii.org/en/ca/fca/rss_new.xml",
                include_keywords=list(CANADIAN_IP_KEYWORDS),
                max_items=5,
            ),
            RssFeedConfig(
                name="CanLII Federal Court",
                url="https://www.canlii.org/en/ca/fct/rss_new.xml",
                include_keywords=list(CANADIAN_IP_KEYWORDS),
                max_items=6,
            ),
            RssFeedConfig(
                name="CanLII Court of Appeal for Ontario (ONCA)",
                url="https://www.canlii.org/en/on/onca/rss_new.xml",
                include_keywords=list(CANADIAN_IP_KEYWORDS),
                max_items=5,
            ),
            RssFeedConfig(
                name="CanLII Ontario Superior Court (ONSC)",
                url="https://www.canlii.org/en/on/onsc/rss_new.xml",
                include_keywords=list(CANADIAN_IP_KEYWORDS),
                max_items=5,
            ),
            # Tier 2: Official Regulators, Societies, Annual Reports & Firm Bulletins
            RssFeedConfig(
                name="ISED / CIPO Official News (Canada.ca)",
                url=(
                    "https://api.io.canada.ca/io-server/gc/news/en/v2"
                    "?dept=departmentofindustry&sort=publishedDate&orderBy=desc"
                    "&pick=20&format=atom&atomtitle=ISED"
                ),
                include_keywords=list(CANADIAN_IP_AND_AI_POLICY_KEYWORDS),
                max_items=3,
            ),
            RssFeedConfig(
                name="Law Society of Ontario (LSO) News & Reports",
                url=(
                    "https://news.google.com/rss/search?q="
                    "%28%22Law+Society+of+Ontario%22+OR+site%3Also.ca%29+"
                    "%28%22annual+report%22+OR+bencher+OR+CPD+OR+practice+"
                    "OR+%22rules+of+professional+conduct%22+OR+licensing%29"
                    "&hl=en-CA&gl=CA&ceid=CA:en"
                ),
                include_keywords=list(LSO_KEYWORDS),
                max_items=3,
            ),
            RssFeedConfig(
                name="CIPO, Copyright Board & IPIC Reports",
                url=(
                    "https://news.google.com/rss/search?q="
                    "%28%22Canadian+Intellectual+Property+Office%22+OR+CIPO+"
                    "OR+%22IP+Canada+Report%22+OR+%22Copyright+Board+of+Canada%22+"
                    "OR+%22Intellectual+Property+Institute+of+Canada%22+OR+IPIC%29+"
                    "%28patent+OR+trademark+OR+copyright+OR+%22industrial+design%22+"
                    "OR+%22annual+report%22+OR+%22practice+notice%22%29"
                    "&hl=en-CA&gl=CA&ceid=CA:en"
                ),
                include_keywords=list(CANADIAN_IP_KEYWORDS),
                max_items=3,
            ),
            RssFeedConfig(
                name="Canadian IP Law Firm Bulletins",
                url=(
                    "https://news.google.com/rss/search?q="
                    "%28site%3Asmartbiggar.ca+OR+site%3Agowlingwlg.com+OR+site%3Atorys.com+"
                    "OR+site%3Ablakes.com+OR+site%3Amccarthy.ca+OR+site%3Aosler.com%29+"
                    "%28patent+OR+trademark+OR+copyright+OR+%22trade+secret%22+"
                    "OR+%22industrial+design%22+OR+%22passing+off%22+OR+CIPO+"
                    "OR+TMOB+OR+%22PM%28NOC%29%22%29"
                    "&hl=en-CA&gl=CA&ceid=CA:en"
                ),
                include_keywords=list(CANADIAN_IP_KEYWORDS),
                max_items=4,
            ),
            RssFeedConfig(
                name="Ontario & Federal Courts IP News",
                url=(
                    "https://news.google.com/rss/search?q="
                    "%28%22Ontario+Court+of+Appeal%22+OR+%22Ontario+Superior+Court%22+"
                    "OR+%22Federal+Court+of+Canada%22+OR+%22Federal+Court+of+Appeal%22+"
                    "OR+%22Supreme+Court+of+Canada%22%29+"
                    "%28patent+OR+trademark+OR+copyright+OR+%22trade+secret%22+"
                    "OR+%22passing+off%22+OR+%22intellectual+property%22%29"
                    "&hl=en-CA&gl=CA&ceid=CA:en"
                ),
                include_keywords=list(CANADIAN_IP_KEYWORDS),
                max_items=3,
            ),
            # Tier 3: Verifiable Canadian IP Commentary & Legal Media
            RssFeedConfig(
                name="IPPractice.ca (Canadian IP Tracker)",
                url="https://www.ippractice.ca/feed/",
                max_items=5,
            ),
            RssFeedConfig(
                name="Barry Sookman (Canadian IP & AI Law)",
                url="https://barrysookman.com/feed/",
                max_items=4,
            ),
            RssFeedConfig(
                name="Excess Copyright (Howard Knopf)",
                url="https://excesscopyright.blogspot.com/feeds/posts/default",
                max_items=3,
            ),
            RssFeedConfig(
                name="IPilogue (Osgoode Hall Law School)",
                url="https://www.yorku.ca/osgoode/iposgoode/feed/",
                max_items=3,
            ),
            RssFeedConfig(
                name="Michael Geist (Copyright & Digital Policy)",
                url="https://www.michaelgeist.ca/feed/",
                include_keywords=list(CANADIAN_IP_AND_AI_POLICY_KEYWORDS),
                max_items=2,
            ),
            RssFeedConfig(
                name="Slaw.ca (Canadian Legal Commentary)",
                url="https://www.slaw.ca/feed/",
                include_keywords=list(CANADIAN_IP_AND_LSO_KEYWORDS),
                max_items=3,
            ),
            RssFeedConfig(
                name="Law Times (Ontario Legal News)",
                url="https://www.lawtimesnews.com/rss",
                include_keywords=list(CANADIAN_IP_AND_LSO_KEYWORDS),
                max_items=2,
            ),
            RssFeedConfig(
                name="Canadian Lawyer Magazine",
                url="https://www.canadianlawyermag.com/rss",
                include_keywords=list(CANADIAN_IP_AND_LSO_KEYWORDS),
                max_items=2,
            ),
            # Tier 4: Selective Cross-Border US/EU/International IP (strictly capped)
            RssFeedConfig(
                name="WIPO Press Releases & Reports",
                url="https://www.wipo.int/pressroom/en/rss.xml",
                max_items=2,
            ),
            RssFeedConfig(
                name="Patently-O (US Patent Law)",
                url="https://patentlyo.com/feed",
                max_items=2,
            ),
            RssFeedConfig(
                name="The IPKat (EU/UK & Global IP)",
                url="https://feeds.feedburner.com/theipkat",
                max_items=2,
            ),
        ],
    ),
)

STARTER_TOPICS_BY_ID: dict[str, StarterTopic] = {topic.id: topic for topic in STARTER_TOPICS}


def merge_feed_configs(existing: RssFeedConfig, incoming: RssFeedConfig) -> RssFeedConfig:
    """Merge two RssFeedConfigs sharing a URL into their least-restrictive union.

    - If either config is unfiltered (`include_keywords == []`), the merged fetch is unfiltered.
    - Otherwise, `include_keywords` is the case-insensitive deduplicated union of both lists.
    - If either config has `max_items is None`, the merged cap is `None`; else the larger cap.
    """
    if not existing.include_keywords or not incoming.include_keywords:
        merged_keywords: list[str] = []
    else:
        merged_keywords = list(existing.include_keywords)
        seen_kw = {kw.lower() for kw in merged_keywords}
        for kw in incoming.include_keywords:
            if kw.lower() not in seen_kw:
                seen_kw.add(kw.lower())
                merged_keywords.append(kw)

    if existing.max_items is None or incoming.max_items is None:
        merged_max: int | None = None
    else:
        merged_max = max(existing.max_items, incoming.max_items)

    return existing.model_copy(
        update={
            "include_keywords": merged_keywords,
            "max_items": merged_max,
        }
    )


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
    feed_index_by_url: dict[str, int] = {}

    def _add_topic(raw: str) -> None:
        cleaned = raw.strip()
        key = cleaned.lower()
        if cleaned and key not in seen_topics_lower:
            seen_topics_lower.add(key)
            resolved_topics.append(cleaned)

    def _add_feed(feed: RssFeedConfig) -> None:
        norm = normalize_url(feed.url)
        existing_idx = feed_index_by_url.get(norm)
        if existing_idx is None:
            feed_index_by_url[norm] = len(resolved_feeds)
            resolved_feeds.append(feed)
        else:
            resolved_feeds[existing_idx] = merge_feed_configs(
                resolved_feeds[existing_idx], feed
            )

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
