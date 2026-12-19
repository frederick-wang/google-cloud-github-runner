import re

from app.i18n import (
    SUPPORTED_LANG_CODES,
    SUPPORTED_LANGUAGES,
    get_catalog,
    get_lang_dir,
    get_lang_label,
    resolve_lang,
    translate,
)

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


class TestAdminI18nCatalog:
    def test_all_seven_languages_registered_with_directions(self):
        assert SUPPORTED_LANG_CODES == ("zh", "en", "fr", "ru", "es", "ja", "ar")
        assert len(SUPPORTED_LANGUAGES) == 7
        for code in ("zh", "en", "fr", "ru", "es", "ja"):
            assert get_lang_dir(code) == "ltr"
            assert get_lang_label(code)
        assert get_lang_dir("ar") == "rtl"
        assert get_lang_label("ar") == "العربية"

    def test_catalog_has_complete_key_and_placeholder_parity(self):
        strings = get_catalog()["strings"]
        assert len(strings) >= 100
        for key, entry in strings.items():
            assert isinstance(entry, dict), f"Key {key} must map to a dict"
            en_val = entry.get("en", "")
            en_placeholders = set(_PLACEHOLDER_RE.findall(en_val))
            en_newlines = en_val.count("\n")
            sample_vars = {p: "X" for p in en_placeholders}
            for code in SUPPORTED_LANG_CODES:
                val = entry.get(code)
                assert isinstance(val, str) and val.strip(), f"Missing {code} translation for {key}"
                assert set(_PLACEHOLDER_RE.findall(val)) == en_placeholders, (
                    f"Placeholder mismatch for {key} ({code})"
                )
                assert val.count("\n") == en_newlines, (
                    f"Newline count mismatch for {key} ({code}): {val.count(chr(10))} != {en_newlines}"
                )
                # Ensure no stray unescaped braces can trigger ValueError at format_map time.
                formatted = val.format_map(sample_vars)
                assert isinstance(formatted, str)

    def test_resolve_lang_precedence_and_subtags(self):
        assert resolve_lang("fr", "zh", "ja,en;q=0.8") == "fr"
        assert resolve_lang("zh-CN", None, None) == "zh"
        assert resolve_lang(None, "ar_SA", None) == "ar"
        assert resolve_lang(None, None, "de-DE, ru-RU;q=0.9, en;q=0.5") == "ru"
        assert resolve_lang(None, None, "es-MX;q=0.7, ja-JP;q=0.9") == "ja"
        assert resolve_lang("xx", "yy", "zz") == "en"

    def test_translate_interpolation_and_multiline_tooltips(self):
        assert translate("zh", "pool.state.cooldown", sec=45) == "冷却 45s"
        assert translate("ar", "pool.state.cooldown", sec=45) == "تهدئة 45ث"
        # Missing placeholder never raises KeyError.
        assert "{sec}" in translate("en", "pool.state.cooldown")
        # Multi-line tooltip strings preserve explicit newlines.
        assert "\n" in translate("zh", "help.pool_state")
        assert "\n" in translate("en", "help.pool_state")
        # Loopback error includes PUBLIC_BASE_URL in every language.
        for code in SUPPORTED_LANG_CODES:
            assert "PUBLIC_BASE_URL" in translate(code, "manifest.err_loopback")
