import json
import logging
import re
import shutil
from pathlib import Path
from typing import Optional

from dictation.config import VOCAB_EXAMPLE_PATH, VOCAB_PATH, _log

CompiledVocab = tuple[Optional[re.Pattern], dict[str, str], list[tuple[re.Pattern, str]]]

_MULTI_WORD_COMMANDS = [
    (re.compile(r'\bpunto\s+e\s+a\s+capo\b', re.IGNORECASE), '.\n'),
    (re.compile(r'\bpunto\s+e\s+virgola\b', re.IGNORECASE), ';'),
    (re.compile(r'\bdue\s+punti\b', re.IGNORECASE), ':'),
    (re.compile(r'\bpunto\s+interrogativo\b', re.IGNORECASE), '?'),
    (re.compile(r'\bpunto\s+esclamativo\b', re.IGNORECASE), '!'),
    (re.compile(r'\bnuova\s+riga\b', re.IGNORECASE), '\n'),
    (re.compile(r'\ba\s+capo\b', re.IGNORECASE), '\n'),
    (re.compile(r'\baperte\s+virgolette\b', re.IGNORECASE), '"'),
    (re.compile(r'\bchiuse\s+virgolette\b', re.IGNORECASE), '"'),
    (re.compile(r'\bvirgolette\b', re.IGNORECASE), '"'),
    (re.compile(r'\btrattino\b', re.IGNORECASE), '-'),
]

_PUNTO_IDIOMS = [
    (re.compile(r'\b(a\s+questo)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(in\s+questo)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(in\s+quel)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(a\s+tal)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(fino\s+a\s+(?:questo|tal))\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(dal|da\s+un|d\'un)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(il|un|del|al|nel|sul)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(questo|quel|nessun|alcun|ogni|ciascun|mio|tuo|suo|nostro|vostro|primo|secondo|terzo|quarto|quinto|ultimo|penultimo|prossimo|singolo|bel|buon)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\b(due|tre|quattro|cinque|sei|sette|otto|nove|dieci|\d+)\s+punti\b', re.IGNORECASE), r'\1 __PUNTI_NOUN__'),
    (re.compile(r'\b(fare\s+il|facciamo\s+il|fatto\s+il)\s+punto\b', re.IGNORECASE), r'\1 __PUNTO_NOUN__'),
    (re.compile(r'\bpunto\s+(di\s+vista|di\s+partenza|di\s+arrivo|di\s+svolta|di\s+riferimento|di\s+forza|debole|focale|critico|cruciale|chiave|fermo|vendita|centrale|cardine|d\'incontro|d\'appoggio|luce|percentuale|percentuali)\b', re.IGNORECASE), r'__PUNTO_NOUN__ \1'),
]

_VIRGOLA_MOBILE_RE = re.compile(r'\bvirgola\s+mobile\b', re.IGNORECASE)
_SENZA_VIRGOLA_RE = re.compile(r'\b(senza\s+(?:cambiare|toccare)\s+una)\s+virgola\b', re.IGNORECASE)
_NEMMENO_VIRGOLA_RE = re.compile(r'\b(nemmeno\s+una)\s+virgola\b', re.IGNORECASE)
_PUNTO_RE = re.compile(r'\bpunto\b', re.IGNORECASE)
_VIRGOLA_RE = re.compile(r'\bvirgola\b', re.IGNORECASE)

_ELISION_FIXES = [
    (re.compile(r'\bc\s+è\b', re.IGNORECASE), "c'è"),
    (re.compile(r'\bc\s+era\b', re.IGNORECASE), "c'era"),
    (re.compile(r'\bc\s+erano\b', re.IGNORECASE), "c'erano"),
    (re.compile(r'\bd\s+accordo\b', re.IGNORECASE), "d'accordo"),
    (re.compile(r'\bun\s+altra\b', re.IGNORECASE), "un'altra"),
    (re.compile(r'\bqual\s*[\'’]\s*è\b', re.IGNORECASE), "qual è"),
]

_MULTI_WORD_COMMANDS_EN = [
    (re.compile(r'\bnew\s+line\b', re.IGNORECASE), '\n'),
    (re.compile(r'\bnew\s+paragraph\b', re.IGNORECASE), '.\n'),
    (re.compile(r'\bsemicolon\b', re.IGNORECASE), ';'),
    (re.compile(r'\bquestion\s+mark\b', re.IGNORECASE), '?'),
    (re.compile(r'\bexclamation\s+mark\b|\bexclamation\s+point\b', re.IGNORECASE), '!'),
    (re.compile(r'\bopen\s+quotes\b|\bopen\s+quote\b', re.IGNORECASE), '"'),
    (re.compile(r'\bclose\s+quotes\b|\bclose\s+quote\b', re.IGNORECASE), '"'),
]

_SINGLE_WORD_COMMANDS_EN = [
    (re.compile(r'\bperiod\b', re.IGNORECASE), '.'),
    (re.compile(r'\bcomma\b', re.IGNORECASE), ','),
    (re.compile(r'\bcolon\b', re.IGNORECASE), ':'),
    (re.compile(r'\bhyphen\b', re.IGNORECASE), '-'),
]

_DEDUP_BEFORE_STRONG_RE = re.compile(r'[,;:]+\s*([.?!])')
_DEDUP_DOTS_RE = re.compile(r'\.{2,}')
_DEDUP_COMMAS_RE = re.compile(r',{2,}')
# Collassa solo balbettii/ripetizioni accidentali di parole funzionali lasciando intatti rafforzativi intenzionali (es. "molto molto")
_DEDUP_STUTTER_RE = re.compile(
    r'\b(a|e|o|i|è|ma|che|di|da|in|per|con|su|la|le|lo|il|gli|un|una|se|non|si|ti|mi|ci|vi|ho|ha|the|and|to|of|is|it|that|for|but)(?:\s+\1)+\b',
    re.IGNORECASE,
)
_PROTECTED_URL_EMAIL_RE = re.compile(
    r'https?://\S+|'
    r'\b[\w.+-]+@[\w-]+\.[\w.-]+\b'
)
_PROTECTED_DOTTED_RE = re.compile(
    r'(?<!\w)\.[a-z0-9_]+\b|'
    r'\b[A-Za-z0-9_]+(?:\.[a-z0-9_]+)+\b'
)
_SPACE_BEFORE_PUNCT_RE = re.compile(r'\s+([.,;:?!])')
_SPACE_AFTER_PUNCT_RE = re.compile(r'([,;?!])([A-Za-zÀ-ÿ])|:(?!//)([A-Za-zÀ-ÿ])|\.([A-ZÀ-Ý])')
_NEWLINE_TRAILING_SPACE_RE = re.compile(r'[ \t]+\n')
_NEWLINE_INDENT_RE = re.compile(r'\n[ \t]+')
_CAP_AFTER_STRONG_RE = re.compile(r'([.?!]\s+)([a-zà-ÿ])')
_CAP_AFTER_NEWLINE_RE = re.compile(r'(\n\s*)([a-zà-ÿ])')
_WORD_BOUNDARY_KEY_RE = re.compile(r'^\w.*\w$|^\w$')
_MULTI_SPACE_RE = re.compile(r'\s{2,}')
_HALLUCINATION_ARTIFACT_RE = re.compile(
    r'(?:^|\s)(?:'
    r'sottotitoli\s+(?:creati|generati|a\s+cura|e\s+revisione\s+a\s+cura|di|fatti)\b[^\n]*?(?:\.(?=\s|$)|[!?]|$)|'
    r'subtitles\s+(?:by|created\s+by|provided\s+by)\b[^\n]*?(?:\.(?=\s|$)|[!?]|$)|'
    r'\S*amara\.org\S*|'
    r'grazie\s+(?:per\s+aver\s+guardato|per\s+la\s+visione|a\s+tutti(?:\s+per\s+l\'ascolto)?)\s*[.!?]?|'
    r'iscriviti\s+al\s+canale\s*[.!?]?|'
    r'thank\s+you\s+for\s+watching\s*[.!?]?|'
    r'thanks\s+for\s+watching\s*[.!?]?|'
    r'please\s+subscribe\s*[.!?]?|'
    r'trascrizione\s+in\s+italiano\s+con\s+punteggiatura\s+corretta[^\n]*?(?:\.(?=\s|$)|$)|'
    r'transcription\s+in\s+english\s+with\s+accurate\s+punctuation[^\n]*?(?:\.(?=\s|$)|$)'
    r')',
    re.IGNORECASE,
)


def load_vocabulary(
    vocab_path: Path = VOCAB_PATH,
    example_path: Path = VOCAB_EXAMPLE_PATH,
) -> tuple[dict[str, str], list[str]]:
    """Carica il vocabolario da vocabulary.json, copiando vocabulary.example.json al primo avvio."""
    if not vocab_path.exists() and example_path.exists():
        try:
            shutil.copyfile(example_path, vocab_path)
        except Exception:
            pass

    target = vocab_path if vocab_path.exists() else example_path
    if not target.exists():
        return {}, []
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}, []
        raw_dict = data.get("dictionary", {})
        raw_kw = data.get("initial_prompt_keywords", [])
        vocab_dict = (
            {str(k): str(v) for k, v in raw_dict.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(raw_dict, dict)
            else {}
        )
        keywords = [str(k) for k in raw_kw if isinstance(k, str)] if isinstance(raw_kw, list) else []
        return vocab_dict, keywords
    except Exception as e:
        _log(f"[!] Errore nel caricamento del vocabolario: {e}", logging.WARNING)
        return {}, []


def _strip_hallucinations(text: str) -> str:
    """Rimuove artefatti tipici dei sottotitoli YouTube emessi da Whisper su pause o fruscii."""
    if not text:
        return ""
    cleaned = _HALLUCINATION_ARTIFACT_RE.sub(" ", text).strip()
    return _MULTI_SPACE_RE.sub(' ', cleaned).strip()


def _compile_vocab_matcher(custom_vocab: dict[str, str]) -> CompiledVocab:
    """Compila il vocabolario in una singola regex ad alternanza ordinata per lunghezza."""
    if not custom_vocab:
        return None, {}, []

    # L'ordine decrescente garantisce priorità alle locuzioni composte nell'alternanza regex
    sorted_vocab = sorted(custom_vocab.items(), key=lambda item: len(item[0]), reverse=True)
    lookup: dict[str, str] = {}
    boundary_keys: list[str] = []
    fallback_patterns: list[tuple[re.Pattern, str]] = []

    for wrong, right in sorted_vocab:
        low = wrong.lower()
        if low in lookup:
            continue
        lookup[low] = right
        if _WORD_BOUNDARY_KEY_RE.match(wrong):
            boundary_keys.append(re.escape(wrong))
        else:
            fallback_patterns.append((re.compile(r'\b' + re.escape(wrong) + r'\b', re.IGNORECASE), right))

    combined = (
        re.compile(r'\b(?:' + '|'.join(boundary_keys) + r')\b', re.IGNORECASE)
        if boundary_keys
        else None
    )
    return combined, lookup, fallback_patterns


def format_punctuation_and_vocabulary(
    text: str,
    custom_vocab: dict[str, str],
    compiled_vocab: Optional[CompiledVocab] = None,
    language: str = "it",
) -> str:
    """Normalizza vocabolario tecnico, comandi vocali italiani o inglesi, spaziatura e capitalizzazione."""
    if not text:
        return ""

    text = text.strip()

    # Protegge URL ed email prima del vocabolario per evitare alterazioni di maiuscole nei domini
    protected_tokens: list[str] = []

    def _stash_tech(match: re.Match) -> str:
        idx = len(protected_tokens)
        protected_tokens.append(match.group(0))
        return f"__TECH_TOKEN_{idx}__"

    text = _PROTECTED_URL_EMAIL_RE.sub(_stash_tech, text)

    # Sostituzioni vocabolario tecnico in un solo passaggio per evitare thrashing della cache regex
    combined_re, lookup, fallback_patterns = (
        compiled_vocab if compiled_vocab is not None else _compile_vocab_matcher(custom_vocab)
    )
    if combined_re is not None:
        text = combined_re.sub(lambda m: lookup[m.group(0).lower()], text)
    for pattern, right in fallback_patterns:
        text = pattern.sub(right, text)

    # Comandi vocali in lingua inglese se la modalità è attiva
    if language == "en":
        for pattern, rep in _MULTI_WORD_COMMANDS_EN:
            text = pattern.sub(rep, text)
        for pattern, rep in _SINGLE_WORD_COMMANDS_EN:
            text = pattern.sub(rep, text)

    for pattern, rep in _MULTI_WORD_COMMANDS:
        text = pattern.sub(rep, text)

    # Token temporanei proteggono le locuzioni naturali prima di convertire "punto" e "virgola"
    for pattern, rep in _PUNTO_IDIOMS:
        text = pattern.sub(rep, text)

    text = _VIRGOLA_MOBILE_RE.sub('__VIRGOLA_MOBILE__', text)
    text = _SENZA_VIRGOLA_RE.sub(r'\1 __VIRGOLA_NOUN__', text)
    text = _NEMMENO_VIRGOLA_RE.sub(r'\1 __VIRGOLA_NOUN__', text)

    text = _PUNTO_RE.sub('.', text)
    text = _VIRGOLA_RE.sub(',', text)

    text = text.replace('__PUNTO_NOUN__', 'punto')
    text = text.replace('__PUNTI_NOUN__', 'punti')
    text = text.replace('__VIRGOLA_NOUN__', 'virgola')
    text = text.replace('__VIRGOLA_MOBILE__', 'virgola mobile')

    if language == "it":
        for pattern, rep in _ELISION_FIXES:
            text = pattern.sub(rep, text)

    text = _DEDUP_BEFORE_STRONG_RE.sub(r'\1', text)
    text = _DEDUP_DOTS_RE.sub('.', text)
    text = _DEDUP_COMMAS_RE.sub(',', text)
    text = _DEDUP_STUTTER_RE.sub(r'\1', text)

    # Protegge dotfile (.gitignore) e identificatori puntati (data.table, file.py) dalla spaziatura
    text = _PROTECTED_DOTTED_RE.sub(_stash_tech, text)

    text = _SPACE_BEFORE_PUNCT_RE.sub(r'\1', text)
    text = _SPACE_AFTER_PUNCT_RE.sub(
        lambda m: f"{m.group(1)} {m.group(2)}"
        if m.group(1) is not None
        else (f": {m.group(3)}" if m.group(3) is not None else f". {m.group(4)}"),
        text,
    )
    text = _NEWLINE_TRAILING_SPACE_RE.sub('\n', text)
    text = _NEWLINE_INDENT_RE.sub('\n', text)

    if len(text) > 0 and text[0].isalpha():
        text = text[0].upper() + text[1:]
    text = _CAP_AFTER_STRONG_RE.sub(lambda m: m.group(1) + m.group(2).upper(), text)
    text = _CAP_AFTER_NEWLINE_RE.sub(lambda m: m.group(1) + m.group(2).upper(), text)

    for idx, token in enumerate(protected_tokens):
        text = text.replace(f"__TECH_TOKEN_{idx}__", token)

    words = text.split()
    if len(words) >= 4 and text[-1] not in ('.', '?', '!', ':', ';', ',', '\n', ')', ']', '}', '"', "'", '`', '>'):
        text = text + '.'

    return text
