"""RF/CIS geography filter for lead locations.

HarvestAPI returns ``location.linkedinText`` as a free-form English string such
as ``"Moscow, Moscow City, Russia"``, ``"Almaty, Kazakhstan"`` or ``"Spain"``.
The filter keeps leads whose location mentions a RF/CIS country or a major
RF/CIS city, and keeps leads with an unknown (empty) location so that missing
data does not silently drop people.
"""

from __future__ import annotations

import re

_COUNTRY_KEYWORDS: tuple[str, ...] = (
    "russia",
    "russian federation",
    "россия",
    "российская федерация",
    "рф",
    "belarus",
    "беларусь",
    "белоруссия",
    "kazakhstan",
    "казахстан",
    "uzbekistan",
    "узбекистан",
    "kyrgyzstan",
    "кыргызстан",
    "киргизия",
    "armenia",
    "армения",
    "azerbaijan",
    "азербайджан",
    "tajikistan",
    "таджикистан",
    "turkmenistan",
    "туркменистан",
)

_CITY_KEYWORDS: tuple[str, ...] = (
    # Russia
    "moscow",
    "москва",
    "saint petersburg",
    "st petersburg",
    "st. petersburg",
    "санкт-петербург",
    "петербург",
    "спб",
    "novosibirsk",
    "новосибирск",
    "yekaterinburg",
    "ekaterinburg",
    "екатеринбург",
    "kazan",
    "казань",
    "nizhny novgorod",
    "нижний новгород",
    "chelyabinsk",
    "челябинск",
    "samara",
    "самара",
    "omsk",
    "омск",
    "rostov-on-don",
    "rostov on don",
    "ростов-на-дону",
    "ufa",
    "уфа",
    "krasnoyarsk",
    "красноярск",
    "voronezh",
    "воронеж",
    "perm",
    "пермь",
    "volgograd",
    "волгоград",
    "krasnodar",
    "краснодар",
    "saratov",
    "саратов",
    "tyumen",
    "тюмень",
    "vladivostok",
    "владивосток",
    "sochi",
    "сочи",
    "irkutsk",
    "иркутск",
    "khabarovsk",
    "хабаровск",
    # CIS
    "minsk",
    "минск",
    "gomel",
    "гомель",
    "almaty",
    "алматы",
    "alma-ata",
    "astana",
    "астана",
    "nur-sultan",
    "нур-султан",
    "shymkent",
    "шымкент",
    "tashkent",
    "ташкент",
    "bishkek",
    "бишкек",
    "yerevan",
    "ереван",
    "baku",
    "баку",
    "dushanbe",
    "душанбе",
    "ashgabat",
    "ашхабад",
)


def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![\w]){re.escape(keyword)}(?![\w])", re.IGNORECASE)


_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    _keyword_pattern(keyword) for keyword in (*_COUNTRY_KEYWORDS, *_CITY_KEYWORDS)
)


def is_rf_cis_location(location: str | None) -> bool:
    """Return True for RF/CIS locations and for unknown (empty) ones."""
    if not location or not location.strip():
        return True
    text = location.casefold().replace("ё", "е")
    return any(pattern.search(text) for pattern in _PATTERNS)
