"""OpenAI-compatible LLM story synthesizer for multi-source neutral news briefings."""
import json
import logging
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx

from app.config import settings
from app.services.stop_words import SUPPORTED_LANGUAGES
from app.services.visualization import extract_cluster_keywords

logger = logging.getLogger(__name__)


SYSTEM_PROMPT = """You are an objective, non-partisan news editor creating a concise daily press review from multiple news sources (similar to Kagi News / Kite).

Strict editorial rules:
1. Synthesize ONLY facts explicitly present in the provided source articles. Never invent facts, numbers, dates, or quotes.
2. Write in a calm, neutral, opinion-free journalistic tone. Avoid clickbait, loaded adjectives, and speculation.
3. Attribute claims, disagreements, and viewpoints to specific outlets, officials, or stakeholders when sources differ.
4. Omit optional fields (set background or quote to null, perspectives to []) if the sources do not support them.
5. Output ONLY valid JSON matching the exact schema requested—no markdown prose outside the JSON object."""


def _is_local_or_custom_base(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").lower()
    if not host:
        return False
    return host not in ("api.openai.com", "openrouter.ai", "api.anthropic.com", "generativelanguage.googleapis.com")


def extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    """Robustly parse a JSON object from an LLM response (handles markdown fences and preamble)."""
    if not raw_text:
        return None
    text = raw_text.strip()

    # Strip ```json ... ``` fences if present
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Fallback: slice from first '{' to last '}'
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def normalize_synthesis_payload(payload: Dict[str, Any], fallback: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize an LLM synthesis JSON payload with safe fallbacks."""
    headline = str(payload.get("headline") or "").strip() or fallback["headline"]
    short_summary = str(payload.get("short_summary") or "").strip() or fallback["short_summary"]
    category_tag = str(payload.get("category_tag") or "").strip() or fallback.get("category_tag")
    if category_tag and len(category_tag) > 120:
        category_tag = category_tag[:120].strip()

    raw_points = payload.get("talking_points")
    talking_points: List[str] = []
    if isinstance(raw_points, list):
        for point in raw_points:
            cleaned = str(point).strip().lstrip("-•* ").strip()
            if cleaned:
                talking_points.append(cleaned)
    talking_points = talking_points[:6]

    raw_perspectives = payload.get("perspectives")
    perspectives: List[Dict[str, str]] = []
    if isinstance(raw_perspectives, list):
        for item in raw_perspectives:
            if not isinstance(item, dict):
                continue
            source = str(item.get("source") or item.get("actor") or item.get("actor_or_outlet") or "").strip()
            viewpoint = str(item.get("viewpoint") or item.get("perspective") or item.get("text") or "").strip()
            if source and viewpoint:
                perspectives.append({"source": source, "viewpoint": viewpoint})
    perspectives = perspectives[:5]

    background_raw = payload.get("background")
    background = str(background_raw).strip() if isinstance(background_raw, str) and background_raw.strip() else None

    quote = None
    raw_quote = payload.get("quote")
    if isinstance(raw_quote, dict):
        q_text = str(raw_quote.get("text") or "").strip().strip('"“”')
        q_attr = str(raw_quote.get("attribution") or raw_quote.get("source") or "").strip() or None
        if q_text:
            quote = {"text": q_text, "attribution": q_attr}

    return {
        "headline": headline[:300],
        "short_summary": short_summary,
        "category_tag": category_tag,
        "talking_points": talking_points,
        "perspectives": perspectives,
        "background": background,
        "quote": quote,
        "synthesized": True,
    }


def build_fallback_story(
    articles: List[Dict[str, Any]],
    language: str = "en",
) -> Dict[str, Any]:
    """Build a deterministic, non-LLM story card from cluster articles when LLM synthesis is unavailable."""
    if not articles:
        return {
            "headline": "Untitled Story",
            "short_summary": "",
            "category_tag": None,
            "talking_points": [],
            "perspectives": [],
            "background": None,
            "quote": None,
            "synthesized": False,
        }

    # Prefer the article closest to the cluster centroid (highest similarity)
    sorted_by_sim = sorted(articles, key=lambda a: a.get("similarity", 0.0), reverse=True)
    lead = sorted_by_sim[0]

    # Pick best non-empty summary from lead or next closest article
    best_summary = ""
    for art in sorted_by_sim:
        candidate = (art.get("summary") or "").strip()
        if candidate:
            best_summary = candidate
            break
    if len(best_summary) > 450:
        best_summary = best_summary[:447].rstrip() + "..."

    # Use distinct headlines from other sources as basic bullet highlights
    talking_points: List[str] = []
    seen_titles = {lead.get("title", "").strip().lower()}
    for art in sorted_by_sim[1:]:
        title = (art.get("title") or "").strip()
        if title and title.lower() not in seen_titles:
            seen_titles.add(title.lower())
            pub = art.get("publisher") or art.get("domain") or ""
            talking_points.append(f"{title} ({pub})" if pub else title)
        if len(talking_points) >= 4:
            break

    keywords = extract_cluster_keywords(articles, num_keywords=3, language=language)
    category_tag = keywords.split(",")[0].strip() if keywords and keywords != "Uncategorized" else None

    return {
        "headline": lead.get("title") or "Untitled Story",
        "short_summary": best_summary or lead.get("title") or "",
        "category_tag": category_tag,
        "talking_points": talking_points,
        "perspectives": [],
        "background": None,
        "quote": None,
        "synthesized": False,
    }


class StorySynthesizer:
    """Synthesizes a cluster of multi-source articles into a structured briefing card."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        enabled: Optional[bool] = None,
        timeout: Optional[int] = None,
        temperature: Optional[float] = None,
    ):
        self.enabled = settings.LLM_ENABLED if enabled is None else enabled
        self.api_key = api_key if api_key is not None else settings.LLM_API_KEY
        self.base_url = (base_url or settings.LLM_BASE_URL or "https://api.openai.com/v1").rstrip("/")
        self.model = model or settings.LLM_MODEL
        self.timeout = timeout or settings.LLM_TIMEOUT
        self.temperature = settings.LLM_TEMPERATURE if temperature is None else temperature
        self.max_retries = 2

    def is_configured(self) -> bool:
        """Return True when LLM synthesis is enabled and has credentials or a local endpoint."""
        if not self.enabled or not self.model or not self.base_url:
            return False
        if self.api_key:
            return True
        return _is_local_or_custom_base(self.base_url)

    def _build_user_prompt(
        self,
        articles: List[Dict[str, Any]],
        topic_name: str,
        language: str,
        prior_timeline: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        lang_label = SUPPORTED_LANGUAGES.get(language, language or "English")
        max_articles = settings.EDITION_MAX_ARTICLES_PER_STORY
        max_chars = settings.EDITION_MAX_CHARS_PER_ARTICLE

        # Pick diverse sources first so the prompt represents multiple publishers
        selected: List[Dict[str, Any]] = []
        seen_domains = set()
        remaining: List[Dict[str, Any]] = []
        for art in sorted(articles, key=lambda a: a.get("similarity", 0.0), reverse=True):
            dom = art.get("domain") or ""
            if dom and dom not in seen_domains:
                selected.append(art)
                seen_domains.add(dom)
            else:
                remaining.append(art)
            if len(selected) >= max_articles:
                break
        for art in remaining:
            if len(selected) >= max_articles:
                break
            selected.append(art)

        source_blocks = []
        for idx, art in enumerate(selected, start=1):
            pub = art.get("publisher") or art.get("domain") or "Unknown source"
            title = (art.get("title") or "").strip()
            summary = (art.get("summary") or "").strip()
            if len(summary) > max_chars:
                summary = summary[:max_chars].rstrip() + "..."
            pub_time = art.get("published_at") or art.get("first_seen_at") or ""
            block = f"[{idx}] Publisher: {pub}"
            if pub_time:
                block += f" | Published: {pub_time}"
            block += f"\nTitle: {title}"
            if summary:
                block += f"\nExcerpt: {summary}"
            source_blocks.append(block)

        timeline_note = ""
        if prior_timeline:
            lines = [f"- {t['date']}: {t['headline']}" for t in prior_timeline[-3:]]
            timeline_note = "\nPrior coverage in earlier editions (for context only):\n" + "\n".join(lines) + "\n"

        return (
            f"Topic section: {topic_name}\n"
            f"Output language: {lang_label} (write ALL text fields in {lang_label}).\n"
            f"{timeline_note}\n"
            f"Source articles ({len(selected)} articles from {len(seen_domains) or 1} outlets):\n\n"
            + "\n\n".join(source_blocks)
            + """

Return a single JSON object with this exact schema:
{
  "headline": "Neutral, factual headline (max 110 chars)",
  "short_summary": "2-3 sentence factual summary grounded in the sources above.",
  "category_tag": "Concise 1-3 word subtopic label",
  "talking_points": ["3 to 5 concise factual highlights"],
  "perspectives": [
    {"source": "Stakeholder or outlet name", "viewpoint": "Their stated position or framing"}
  ],
  "background": "Optional 1-2 sentences of context supported by sources, or null",
  "quote": {"text": "Verbatim quote from sources", "attribution": "Speaker / outlet"} or null
}"""
        )

    async def _call_chat_completion(self, user_prompt: str) -> Optional[str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload: Dict[str, Any] = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
        }

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
            )
            # Some OpenAI-compatible servers reject response_format; retry once without it
            if response.status_code == 400 and "response_format" in response.text.lower():
                payload.pop("response_format", None)
                response = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
            response.raise_for_status()
            data = response.json()

        choices = data.get("choices") or []
        if not choices:
            return None
        message = choices[0].get("message") or {}
        return message.get("content")

    async def synthesize_story(
        self,
        articles: List[Dict[str, Any]],
        topic_name: str,
        language: str = "en",
        prior_timeline: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Synthesize a cluster of articles into a structured briefing card with safe fallback."""
        fallback = build_fallback_story(articles, language=language)
        if not self.is_configured():
            return fallback

        user_prompt = self._build_user_prompt(
            articles=articles,
            topic_name=topic_name,
            language=language,
            prior_timeline=prior_timeline,
        )

        for attempt in range(self.max_retries):
            try:
                raw_content = await self._call_chat_completion(user_prompt)
                parsed = extract_json_object(raw_content or "")
                if parsed:
                    return normalize_synthesis_payload(parsed, fallback)
                logger.warning(f"LLM returned unparseable JSON on attempt {attempt + 1}/{self.max_retries}")
            except Exception as exc:
                logger.warning(
                    f"LLM synthesis error ({self.model}, attempt {attempt + 1}/{self.max_retries}): {exc}"
                )

        return fallback

    async def translate_story(
        self,
        story_payload: Dict[str, Any],
        target_language: str,
    ) -> Optional[Dict[str, Any]]:
        """Translate a synthesized story's editorial text fields into target_language via LLM."""
        if not self.is_configured():
            return None

        lang_label = SUPPORTED_LANGUAGES.get(target_language, target_language)
        source_json = json.dumps(
            {
                "headline": story_payload.get("headline") or "",
                "short_summary": story_payload.get("short_summary") or "",
                "category_tag": story_payload.get("category_tag"),
                "talking_points": story_payload.get("talking_points") or [],
                "perspectives": story_payload.get("perspectives") or [],
                "background": story_payload.get("background"),
                "quote": story_payload.get("quote"),
            },
            ensure_ascii=False,
        )

        prompt = (
            f"Translate all human-readable text values in the following JSON news briefing into {lang_label} ({target_language}).\n"
            "Rules:\n"
            "1. Preserve the exact JSON structure and keys.\n"
            "2. Keep proper nouns, organization names, and numbers accurate.\n"
            "3. Keep null values as null and empty lists as [].\n"
            "4. Output ONLY valid JSON.\n\n"
            f"Source JSON:\n{source_json}"
        )

        fallback = {
            "headline": story_payload.get("headline") or "",
            "short_summary": story_payload.get("short_summary") or "",
            "category_tag": story_payload.get("category_tag"),
        }

        for attempt in range(self.max_retries):
            try:
                raw_content = await self._call_chat_completion(prompt)
                parsed = extract_json_object(raw_content or "")
                if parsed:
                    return normalize_synthesis_payload(parsed, fallback)
            except Exception as exc:
                logger.warning(
                    f"LLM translation error ({self.model} -> {target_language}, attempt {attempt + 1}/{self.max_retries}): {exc}"
                )

        return None

