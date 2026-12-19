"""
Multi-language i18n helper for the /admin dashboard and login pages.
Loads the shared catalog from app/static/i18n/admin.json once at import time.
"""
import json
import os

_CATALOG_PATH = os.path.join(os.path.dirname(__file__), "static", "i18n", "admin.json")

with open(_CATALOG_PATH, "r", encoding="utf-8") as _f:
    _CATALOG = json.load(_f)

SUPPORTED_LANGUAGES = list(_CATALOG["languages"])
SUPPORTED_LANG_CODES = tuple(item["code"] for item in SUPPORTED_LANGUAGES)
_LANG_META = {item["code"]: item for item in SUPPORTED_LANGUAGES}
_STRINGS = _CATALOG["strings"]


def _normalize_tag(raw):
    """Map a BCP-47 language tag (e.g. zh-CN, fr-FR, ar-SA) to a supported code or None."""
    if not raw:
        return None
    cleaned = str(raw).strip().lower().replace("_", "-")
    if cleaned in _LANG_META:
        return cleaned
    primary = cleaned.split("-", 1)[0]
    if primary in _LANG_META:
        return primary
    return None


def resolve_lang(explicit_arg=None, cookie_val=None, accept_header=None):
    """Resolve UI language from query param, cookie, or Accept-Language header."""
    for candidate in (explicit_arg, cookie_val):
        code = _normalize_tag(candidate)
        if code:
            return code

    if accept_header:
        weighted = []
        for idx, part in enumerate(str(accept_header).split(",")):
            pieces = [p.strip() for p in part.split(";") if p.strip()]
            if not pieces:
                continue
            tag = pieces[0]
            q = 1.0
            for param in pieces[1:]:
                if param.lower().startswith("q="):
                    try:
                        q = float(param[2:])
                    except ValueError:
                        q = 0.0
            if q > 0:
                weighted.append((q, -idx, tag))
        weighted.sort(reverse=True)
        for _, _, tag in weighted:
            code = _normalize_tag(tag)
            if code:
                return code

    return "en"


def get_lang_dir(lang):
    """Return 'rtl' for Arabic and 'ltr' for all other supported languages."""
    meta = _LANG_META.get(lang)
    return meta["dir"] if meta else "ltr"


def get_lang_label(lang):
    """Return the native display label for a supported language code."""
    meta = _LANG_META.get(lang)
    return meta["label"] if meta else "English"


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def translate(lang, msg_key, /, **kwargs):
    """Translate a catalog key into lang (falling back to English, then key)."""
    entry = _STRINGS.get(msg_key)
    if not isinstance(entry, dict):
        return msg_key
    text = entry.get(lang) or entry.get("en") or msg_key
    if kwargs:
        return text.format_map(_SafeDict(**kwargs))
    return text


def get_catalog():
    """Return the parsed i18n catalog for embedding into templates."""
    return _CATALOG
