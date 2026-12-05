"""Safe Telegram custom-emoji helpers with Unicode fallback support.

The Telegram custom-emoji ID is never exposed as visible text.  When Telegram
cannot render a custom emoji, the visible fallback stored inside the
<tg-emoji> element is retained as a normal Unicode emoji.
"""

from __future__ import annotations

import html
import re
import unicodedata
from typing import Dict, Iterable, Iterator, Optional, Tuple

TG_EMOJI_RE = re.compile(
    r"<tg-emoji\b(?P<attrs>[^>]*)>(?P<body>.*?)</tg-emoji>",
    flags=re.IGNORECASE | re.DOTALL,
)
TG_EMOJI_SPLIT_RE = re.compile(
    r"(<tg-emoji\b[^>]*>.*?</tg-emoji>)",
    flags=re.IGNORECASE | re.DOTALL,
)
EMOJI_ID_RE = re.compile(r"\bemoji-id\s*=\s*['\"]?(\d+)", re.IGNORECASE)

_VARIATION_SELECTORS = {"\ufe0e", "\ufe0f"}
_SKIN_TONES = {chr(codepoint) for codepoint in range(0x1F3FB, 0x1F400)}
_TAG_CHAR_START = 0xE0020
_TAG_CHAR_END = 0xE007F
_REGIONAL_START = 0x1F1E6
_REGIONAL_END = 0x1F1FF


def _is_emoji_base(char: str) -> bool:
    cp = ord(char)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or 0x2B00 <= cp <= 0x2BFF
        or cp in {
            0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139,
            0x3030, 0x303D, 0x3297, 0x3299,
        }
    )


def _consume_emoji_component(value: str, index: int) -> int:
    """Return the end of one emoji component starting at index, or index."""
    if index >= len(value):
        return index

    char = value[index]
    cp = ord(char)

    # Country/region flags are pairs of regional-indicator code points.
    if _REGIONAL_START <= cp <= _REGIONAL_END:
        end = index + 1
        if end < len(value) and _REGIONAL_START <= ord(value[end]) <= _REGIONAL_END:
            end += 1
        while end < len(value) and value[end] in _VARIATION_SELECTORS:
            end += 1
        return end

    # Keycap emoji: 1️⃣, #️⃣, and *️⃣.
    if char in "#*0123456789":
        end = index + 1
        if end < len(value) and value[end] == "\ufe0f":
            end += 1
        if end < len(value) and value[end] == "\u20e3":
            return end + 1
        return index

    if not _is_emoji_base(char):
        return index

    end = index + 1
    while end < len(value):
        next_char = value[end]
        next_cp = ord(next_char)
        if next_char in _VARIATION_SELECTORS or next_char in _SKIN_TONES:
            end += 1
            continue
        if _TAG_CHAR_START <= next_cp <= _TAG_CHAR_END:
            end += 1
            continue
        break

    # Preserve complete ZWJ emoji such as family/profession sequences.
    while end + 1 < len(value) and value[end] == "\u200d":
        component_end = _consume_emoji_component(value, end + 1)
        if component_end == end + 1:
            break
        end = component_end

    return end


def _iter_emoji_tokens(value: str) -> Iterator[Tuple[int, int, str]]:
    """Yield (start, end, comparison-key) for Unicode/custom emoji tokens."""
    index = 0
    while index < len(value):
        tag_match = TG_EMOJI_RE.match(value, index)
        if tag_match:
            emoji_id_match = EMOJI_ID_RE.search(tag_match.group("attrs") or "")
            if emoji_id_match:
                key = "custom:" + emoji_id_match.group(1)
            else:
                fallback = (tag_match.group("body") or "").replace("\ufe0f", "").replace("\ufe0e", "")
                key = "emoji:" + fallback
            yield index, tag_match.end(), key
            index = tag_match.end()
            continue

        end = _consume_emoji_component(value, index)
        if end > index:
            token = value[index:end].replace("\ufe0f", "").replace("\ufe0e", "")
            yield index, end, "emoji:" + token
            index = end
            continue

        index += 1


def dedupe_emojis(value: str) -> str:
    """Collapse identical adjacent emoji, including variation-selector variants.

    Only whitespace-separated or directly adjacent duplicates are collapsed;
    separate emoji used on different lines or in different phrases are kept.
    Custom emojis are compared by their actual Telegram ID, not merely by their
    fallback character, so different club logos are not accidentally merged.
    """
    if not value:
        return value

    output = []
    cursor = 0
    previous_key = None

    for start, end, key in _iter_emoji_tokens(value):
        gap = value[cursor:start]
        is_horizontal_space_only = all(char in " \t\u00a0\u200b" for char in gap)
        if previous_key == key and is_horizontal_space_only:
            # Skip both the separating spaces and the repeated emoji.
            cursor = end
            continue

        output.append(gap)
        output.append(value[start:end])
        cursor = end
        previous_key = key

    output.append(value[cursor:])
    return "".join(output)


def apply_premium_emojis(value: str, emoji_ids: Dict[str, str]) -> str:
    """Wrap configured emoji in Telegram HTML custom-emoji tags safely."""
    if value is None:
        return value

    text = dedupe_emojis(str(value))
    if not emoji_ids:
        return text

    parts = TG_EMOJI_SPLIT_RE.split(text)
    configured = sorted(emoji_ids.items(), key=lambda item: len(item[0]), reverse=True)

    for index in range(0, len(parts), 2):
        segment = parts[index]
        for emoji, emoji_id in configured:
            if not emoji or not str(emoji_id).isdigit():
                continue
            pattern = re.compile(re.escape(emoji) + r"(?:\ufe0f)?")
            segment = pattern.sub(
                lambda _match, fallback=emoji, custom_id=str(emoji_id): (
                    f'<tg-emoji emoji-id="{custom_id}">{fallback}</tg-emoji>'
                ),
                segment,
            )
        parts[index] = segment

    return dedupe_emojis("".join(parts))


def standard_emojis(value: str) -> str:
    """Remove custom-emoji markup and preserve one ordinary fallback emoji."""
    if value is None:
        return value
    text = dedupe_emojis(str(value))
    text = TG_EMOJI_RE.sub(lambda match: match.group("body") or "", text)
    # Once converted to ordinary emoji, identical fallbacks are visually equal.
    return dedupe_emojis(text)


def plain_text_from_html(value: str) -> str:
    """Last-resort fallback for a message that cannot be parsed as HTML."""
    text = standard_emojis(value)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(?:p|div|li|blockquote|h[1-6])\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]*>", "", text)
    return dedupe_emojis(html.unescape(text))


def _normalized_team_name(value: str) -> str:
    """Normalize stored club names while ignoring the league-country flag."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    for flag in ("🏴", "🇬🇧", "🇪🇸", "🇮🇹", "🇩🇪", "🇫🇷"):
        text = text.replace(flag, "")
    text = re.sub(r"[\U000E0020-\U000E007F]", "", text)
    text = text.replace("\u200c", "").replace("\u200b", "").replace("\ufeff", "")
    # Normalize common Arabic/Persian keyboard variants so a stored club name
    # still resolves to its configured Premium Emoji ID.
    text = text.translate(str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه"}))
    text = re.sub(r"[\u064b-\u065f\u0670]", "", text)
    text = re.sub(r"[.،,؛:()\[\]{}_-]+", "", text)
    # Ignore spaces in club names (e.g. «منچستر یونایتد» vs «منچستریونایتد»).
    text = re.sub(r"\s+", "", text)
    return text.casefold()


def render_team_display(
    name: str,
    team_logo_ids: Dict[str, str],
    team_logo_fallbacks: Dict[str, str],
    team_logo_aliases: Optional[Dict[str, str]] = None,
    *,
    use_custom_emoji: bool = True,
) -> Optional[str]:
    """Render a club's premium logo with a club-specific Unicode fallback.

    Returns None when the club has no configured premium logo. This function
    renders message HTML; keyboard buttons use icon_custom_emoji_id separately
    through aiogram's Bot API 9.4+ fields, with a Unicode fallback when needed.
    """
    original = str(name or "").strip()
    normalized = _normalized_team_name(original)
    if not normalized:
        return None

    # Resolve a direct Persian name first, then an explicit English alias.
    # Aliases never duplicate IDs: they point to the one canonical team key.
    team_names = list(team_logo_ids)
    team_names.extend(team_name for team_name in team_logo_fallbacks if team_name not in team_logo_ids)
    resolved_name = next((team_name for team_name in team_names
                          if _normalized_team_name(team_name) == normalized), None)
    if resolved_name is None:
        for alias, canonical in (team_logo_aliases or {}).items():
            if _normalized_team_name(alias) == normalized:
                resolved_name = next((team_name for team_name in team_names
                                      if _normalized_team_name(team_name) == _normalized_team_name(canonical)), None)
                if resolved_name is not None:
                    break
    if resolved_name is not None:
        team_name = resolved_name

        emoji_id = team_logo_ids.get(team_name)
        fallback = str(team_logo_fallbacks.get(team_name, "⚽")).strip()
        # A custom emoji fallback must be exactly one Unicode emoji sequence;
        # otherwise a malformed config could leak text inside the Telegram tag.
        fallback_end = _consume_emoji_component(fallback, 0) if fallback else 0
        if not fallback or fallback_end != len(fallback):
            fallback = "⚽"

        cleaned_name = original
        for flag in ("🏴", "🇬🇧", "🇪🇸", "🇮🇹", "🇩🇪", "🇫🇷"):
            cleaned_name = cleaned_name.replace(flag, "")
        cleaned_name = re.sub(r"[\U000E0020-\U000E007F]", "", cleaned_name)
        cleaned_name = re.sub(r"\s+", " ", cleaned_name).strip()
        safe_name = html.escape(cleaned_name)

        if use_custom_emoji and emoji_id and str(emoji_id).isdigit():
            logo = f'<tg-emoji emoji-id="{str(emoji_id)}">{fallback}</tg-emoji>'
        else:
            logo = fallback
        return f"{logo} {safe_name}" if safe_name else logo

    return None


def load_emoji_config(
    path: str,
) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, str], Dict[str, str]]:
    """Load and validate common emoji IDs, team-logo IDs and logo fallbacks."""
    import json
    import logging

    try:
        with open(path, "r", encoding="utf-8") as source:
            raw = json.load(source)
    except FileNotFoundError:
        logging.warning("Premium emoji config not found at %s; using standard emojis", path)
        return {}, {}, {}, {}
    except Exception:
        logging.exception("Could not read premium emoji config at %s", path)
        return {}, {}, {}, {}

    if not isinstance(raw, dict):
        logging.error("Premium emoji config must be a JSON object; using standard emojis")
        return {}, {}, {}, {}

    team_logos_raw = raw.get("team_logos", {})
    team_fallbacks_raw = raw.get("team_logo_fallbacks", {})
    team_aliases_raw = raw.get("team_logo_aliases", {})
    special_keys = {"team_logos", "team_logo_fallbacks", "team_logo_aliases", "unassigned_team_emojis"}
    custom_raw = {key: value for key, value in raw.items() if key not in special_keys}

    def validate_ids(items, label):
        result = {}
        for key, value in items.items() if isinstance(items, dict) else []:
            emoji_id = str(value).strip()
            if isinstance(key, str) and key and emoji_id.isdigit():
                result[key] = emoji_id
            else:
                logging.warning("Ignoring invalid %s emoji entry: %r", label, key)
        return result

    def validate_fallbacks(items):
        result = {}
        for key, value in items.items() if isinstance(items, dict) else []:
            fallback = str(value or "").strip()
            fallback_end = _consume_emoji_component(fallback, 0) if fallback else 0
            if isinstance(key, str) and key and fallback and fallback_end == len(fallback):
                result[key] = fallback
            else:
                logging.warning("Ignoring invalid team-logo fallback: %r", key)
        return result

    custom_emojis = validate_ids(custom_raw, "standard")
    team_logos = validate_ids(team_logos_raw, "team logo")
    team_fallbacks = validate_fallbacks(team_fallbacks_raw)

    canonical_by_normalized = {_normalized_team_name(name): name for name in team_logos}
    team_aliases = {}
    if isinstance(team_aliases_raw, dict):
        for alias, canonical in team_aliases_raw.items():
            if not isinstance(alias, str) or not alias.strip() or not isinstance(canonical, str):
                logging.warning("Ignoring invalid team-logo alias: %r", alias)
                continue
            canonical_name = canonical_by_normalized.get(_normalized_team_name(canonical))
            if canonical_name is None:
                logging.warning("Ignoring team-logo alias with unknown canonical team: %s -> %s", alias, canonical)
                continue
            team_aliases[alias] = canonical_name

    missing_fallbacks = sorted(set(team_logos) - set(team_fallbacks))
    if missing_fallbacks:
        logging.warning(
            "Team logos without a configured Unicode fallback will use ⚽: %s",
            ", ".join(missing_fallbacks),
        )

    return custom_emojis, team_logos, team_fallbacks, team_aliases
