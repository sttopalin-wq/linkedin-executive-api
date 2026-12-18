import re
from difflib import SequenceMatcher
from typing import Any


_BRAND_ALIASES: dict[str, str] = {
    "яндекс": "Yandex",
    "сбер": "Sber",
    "сбербанк": "Sber",
    "тинькофф": "T-Bank",
    "тбанк": "T-Bank",
    "озон": "Ozon",
    "вк": "VK",
    "авито": "Avito",
    "мтс": "MTS",
    "билайн": "Beeline",
    "мегафон": "Megafon",
    "альфабанк": "Alfa-Bank",
    "втб": "VTB",
}

_TRANSLITERATION: dict[str, str] = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d",
    "е": "e", "ё": "yo", "ж": "zh", "з": "z", "и": "i",
    "й": "y", "к": "k", "л": "l", "м": "m", "н": "n",
    "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch",
    "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "yu", "я": "ya",
}


def normalize_company_text(value: str) -> str:
    return re.sub(r"[^a-z0-9а-яё]+", "", value.casefold())


def transliterate_ru_to_en(value: str) -> str:
    return "".join(_TRANSLITERATION.get(char, char) for char in value.casefold())


def _brand_translation(value: str) -> str | None:
    normalized = normalize_company_text(value)
    for alias, brand in _BRAND_ALIASES.items():
        normalized_alias = normalize_company_text(alias)
        if normalized == normalized_alias:
            return brand
        if len(normalized_alias) >= 4 and normalized_alias in normalized:
            return brand
    return None


def company_variants(company: str) -> list[str]:
    original = company.strip()
    if not original:
        return []
    translated = _brand_translation(original) or transliterate_ru_to_en(original).strip()
    result = [original]
    if translated and translated.casefold() != original.casefold():
        result.append(translated)
    return result[:2]


def _company_name(item: dict[str, Any]) -> str | None:
    for key in ("companyName", "name", "title", "company"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _company_url(item: dict[str, Any]) -> str | None:
    for key in ("linkedinUrl", "companyLinkedinUrl", "url"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def company_search_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("elements", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _name_similarity(query: str, candidate: str) -> float:
    normalized_query = normalize_company_text(query)
    normalized_candidate = normalize_company_text(candidate)
    if not normalized_query or not normalized_candidate:
        return 0.0
    if normalized_query == normalized_candidate:
        return 1.0
    if min(len(normalized_query), len(normalized_candidate)) >= 3 and (
        normalized_query in normalized_candidate or normalized_candidate in normalized_query
    ):
        return 0.88
    return SequenceMatcher(None, normalized_query, normalized_candidate).ratio()


def choose_company_candidate(
    query_variants: list[str],
    results: list[dict[str, Any]],
    min_score: float = 0.4,
) -> tuple[str | None, str | None]:
    best_name: str | None = None
    best_url: str | None = None
    best_score = 0.0
    for item in results:
        name = _company_name(item)
        if not name:
            continue
        score = max((_name_similarity(query, name) for query in query_variants), default=0.0)
        if score > best_score:
            best_name = name
            best_url = _company_url(item)
            best_score = score
    if best_score < min_score:
        return None, None
    return best_name, best_url


def company_url_matches(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    return left.rstrip("/").casefold() == right.rstrip("/").casefold()


def _loose_name_match(left: str, right: str) -> bool:
    """Match names conservatively: equal, a sub-brand of the same length class, or very similar."""
    if not left or not right:
        return False
    if left == right:
        return True
    short, long_ = sorted((left, right), key=len)
    if len(short) >= 4 and short in long_ and len(short) / len(long_) >= 0.5:
        return True
    return SequenceMatcher(None, left, right).ratio() >= 0.85


def position_company_matches(
    company_name: str | None,
    company_url: str | None,
    target_company_url: str | None,
    query_variants: list[str],
    found_company_name: str | None,
) -> bool:
    if company_url_matches(company_url, target_company_url):
        return True
    if not company_name:
        return False
    targets = list(query_variants)
    if found_company_name:
        targets.append(found_company_name)
    right = normalize_company_text(company_name)
    for target in targets:
        if _loose_name_match(normalize_company_text(target), right):
            return True
    return False
