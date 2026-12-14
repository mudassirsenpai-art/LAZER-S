"""Manual (no-API) translation mode: export OCR text to JSON, import translations, render.

Hooks the engine by subclassing MangaTranslator; no engine file is modified.
Block ids are a hash of the OCR text, so they stay stable between the two passes
(identical lines share one translation).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading

import manga

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_FONT = os.path.join(HERE, "fonts", "Vazirmatn-Medium.ttf")

LANGS = {
    "fa": "Persian (conversational, Persian script)",
    "roman-urdu": "Roman Urdu (Urdu in Latin letters only)",
    "hinglish": "Hinglish (casual Hindi-English mix in Latin letters only)",
    "en": "English",
}

INSTRUCTIONS = """You are an expert comic translator. Translate every text field into {lang}.
The text was OCR'd and may contain typos; infer the meaning. Keep tone and character voice, short enough for speech bubbles.
Write each translation into its translation field. Do not change, add or remove any id or block.
Return ONLY the complete valid JSON (escape double quotes inside strings), without markdown fences or explanations."""


def block_id(text: str) -> str:
    return "t_" + hashlib.sha1(" ".join(text.split()).encode("utf-8")).hexdigest()[:10]


class ManualTranslator(manga.MangaTranslator):
    def __init__(self, *args, translations=None, lang="fa", bubbles_only=False, **kwargs):
        # fake_translate switches off every API side path (brief, review, retries)
        kwargs.update(api_key=["manual"], fake_translate=True)
        super().__init__(*args, **kwargs)
        self.latin = lang != "fa"
        self.bubbles_only = bubbles_only
        self.translations = translations      # None = export pass
        self.seen: dict[str, str] = {}        # id -> OCR text, in discovery order
        self._manual_lock = threading.Lock()

    def extract_regions_phase(self, *args, **kwargs):
        regions, debug, context = super().extract_regions_phase(*args, **kwargs)
        if self.bubbles_only:
            for r in regions:
                if r.kind == "dialogue" and r.det_class == "text_free":
                    r.kind = "sfx"            # engine leaves SFX pixels untouched
        return regions, debug, context

    def _render_arc_text(self, *args, **kwargs):
        # arc renderer places words right-to-left; Latin text uses the normal renderer
        return False if self.latin else super()._render_arc_text(*args, **kwargs)

    def translate_regions(self, regions) -> None:
        for r in regions:
            text = (r.source_text or "").strip()
            if not text:
                continue
            text = self._fix_ocr_text(manga.uncensor_swears(text))
            if not manga.source_has_letters(text):
                continue
            key = block_id(text)
            with self._manual_lock:
                self.seen.setdefault(key, text)
            if self.translations is not None:
                r.translated_text = self.translations.get(key, "")


def _write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _document(blocks: dict, lang: str) -> dict:
    return {
        "instructions": INSTRUCTIONS.format(lang=LANGS.get(lang, lang)),
        "lang": lang,
        "blocks": [{"id": k, "text": v, "translation": ""} for k, v in blocks.items()],
    }


def _salvage(raw: str) -> dict:
    """Pull id/translation pairs out of broken or cut-off JSON."""
    found = {}
    pattern = r'"(t_[0-9a-f]{10})"(?:(?!"t_[0-9a-f]{10}").)*?"translation"\s*:\s*"(.*?)"\s*,?\s*\}'
    for key, value in re.findall(pattern, raw, re.S):
        value = re.sub(r'(?<!\\)"', r'\\"', value)     # escape stray quotes
        try:
            found[key] = json.loads(f'"{value}"', strict=False)
        except ValueError:
            pass
    return found


def load_translations(path: str) -> dict:
    """Accepts the exported structure or a flat {id: translation}; tolerates chat fences."""
    with open(path, encoding="utf-8-sig") as f:
        raw = f.read()
    try:
        data = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    except ValueError:
        data = _salvage(raw)          # chat apps often return slightly broken JSON
        if not data:
            raise ValueError(f"{path}: JSON padha nahi gaya, AI se file dobara banwao")
        print(f"[!] JSON me galti thi, {len(data)} translations bacha li")
    if isinstance(data.get("blocks"), list):
        pairs = ((b.get("id"), b.get("translation")) for b in data["blocks"] if isinstance(b, dict))
    else:
        pairs = data.items()
    return {k: v.strip() for k, v in pairs
            if isinstance(k, str) and k.startswith("t_") and isinstance(v, str) and v.strip()}


def export_texts(input_path, json_path, lang="fa", **engine) -> int:
    """Pass 1: detect + OCR, write the JSON. Returns the number of blocks."""
    engine.setdefault("clean_method", "opencv")   # this pass's images are thrown away
    engine.setdefault("font_path", DEFAULT_FONT)
    translator = ManualTranslator(lang=lang, **engine)
    with tempfile.TemporaryDirectory() as tmp:
        translator.run(input_path, os.path.join(tmp, "discard.zip"), resume=False)
    if not translator.seen:
        raise RuntimeError("Koi text nahi mila (ya input load nahi hua)")
    _write_json(json_path, _document(translator.seen, lang))
    return len(translator.seen)


def render(input_path, output_path, json_paths, lang="fa", **engine):
    """Pass 2: clean + render with the user's translations. Returns (total, missing)."""
    translations = {}
    for path in json_paths:
        translations.update(load_translations(path))
    if not translations:
        raise ValueError("JSON me ek bhi translation nahi hai")
    engine.setdefault("font_path", DEFAULT_FONT)
    translator = ManualTranslator(translations=translations, lang=lang, **engine)
    translator.run(input_path, output_path, resume=False)
    missing = {k: v for k, v in translator.seen.items() if k not in translations}
    missing_path = os.path.splitext(output_path)[0] + ".missing.json"
    if missing:
        _write_json(missing_path, _document(missing, lang))
    elif os.path.exists(missing_path):
        os.remove(missing_path)
    return len(translator.seen), len(missing)
