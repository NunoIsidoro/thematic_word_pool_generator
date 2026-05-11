#!/usr/bin/env python3
"""Gerador profissional de word pools temáticas para jogos Word Circle.

Pipeline:
  1. Resolve tema → QID Wikidata (dicionário local ou API search).
  2. Obtém palavras diretas via Wikipedia PT (categorias "Lista de …") +
     SPARQL mínimo como fallback.
  3. Obtém palavras associadas via extracto e categorias do artigo Wikipedia PT.
  4. Enriquece cada entrada com frequência Zipf (wordfreq pt / pt-BR),
     dificuldade, tags semânticas e relações semânticas.
  5. Emite JSON estruturado com metadados completos.
"""

import argparse
import json
import os
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv()
except ImportError:
    pass  # python-dotenv não instalado — usar variáveis de ambiente do sistema

import requests
from SPARQLWrapper import JSON as SPARQL_JSON, SPARQLWrapper
from SPARQLWrapper import SPARQLExceptions

try:
    from wordfreq import zipf_frequency as _zipf_frequency
    def get_zipf(word: str, lang: str) -> Optional[float]:
        """Retorna Zipf se > 0, None caso contrário (palavra não reconhecida)."""
        v = _zipf_frequency(word.lower(), lang)
        return round(v, 2) if v > 0 else None

    def is_english_word(word: str) -> bool:
        """Devolve True se a palavra é mais inglesa do que portuguesa.

        Heurística: Zipf EN - Zipf PT > 1.5 (muito mais comum em EN que PT).
        """
        en_zipf = _zipf_frequency(word.lower(), "en")
        pt_zipf = _zipf_frequency(word.lower(), "pt")
        if en_zipf <= 0:
            return False
        if pt_zipf <= 0:
            return en_zipf > 3.0
        return (en_zipf - pt_zipf) > 1.5
except ImportError:
    def get_zipf(word: str, lang: str) -> Optional[float]:  # type: ignore[misc]
        return None

    def is_english_word(word: str) -> bool:  # type: ignore[misc]
        return False

WIKIDATA_ENDPOINT = "https://query.wikidata.org/sparql"
USER_AGENT = "thematic-word-pool-generator/1.0 (educational NLP tool)"
MAX_DIRECT = 5000
MAX_ASSOCIATED = 2000
QUERY_TIMEOUT_SECONDS = 30
REQUEST_SLEEP_SECONDS = 0.35

OPENROUTER_ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODELS = [
    "google/gemma-4-31b-it:free",
    "openai/gpt-oss-120b:free",
    "meta-llama/llama-3.3-70b-instruct:free",
    "google/gemma-4-26b-a4b-it:free",
    "nousresearch/hermes-3-llama-3.1-405b:free",
    "openai/gpt-oss-20b:free",
    "meta-llama/llama-3.2-3b-instruct:free",
]
OPENROUTER_MODEL = OPENROUTER_MODELS[0]  # compatibilidade
GEMINI_MODELS = [
    ("gemini-2.0-flash",      "v1beta"),
    ("gemini-2.0-flash-lite", "v1beta"),
    ("gemini-1.5-flash",      "v1beta"),
]
GEMINI_ENDPOINT_BASE = "https://generativelanguage.googleapis.com/{version}/models/{model}:generateContent"
GEMINI_ENDPOINT = GEMINI_ENDPOINT_BASE.format(model=GEMINI_MODELS[0][0], version=GEMINI_MODELS[0][1])  # compatibilidade


def _openrouter_chat(messages: List[Dict[str, str]], api_key: str, retries: int = 2) -> Optional[str]:
    """Tenta cada modelo OpenRouter gratuito; usa Retry-After do header; sem esperas longas."""
    for model in OPENROUTER_MODELS:
        for attempt in range(retries):
            try:
                resp = requests.post(
                    OPENROUTER_ENDPOINT,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://github.com/word-circle-game",
                        "X-Title": "Word Pool Generator",
                    },
                    json={
                        "model": model,
                        "messages": messages,
                        "max_tokens": 600,
                        "temperature": 0.2,
                    },
                    timeout=30,
                )
                if resp.status_code == 429:
                    retry_after = int(resp.headers.get("Retry-After", 0))
                    wait = retry_after or (3 * (attempt + 1))
                    print(f"[OpenRouter/{model.split('/')[1]}] Rate limit. Aguardar {wait}s...", file=sys.stderr)
                    time.sleep(wait)
                    continue
                if resp.status_code in (402, 404, 400):
                    print(f"[OpenRouter/{model.split('/')[1]}] Indisponível ({resp.status_code}) — próximo modelo...", file=sys.stderr)
                    break  # modelo inválido ou pago — tentar o seguinte
                resp.raise_for_status()
                return resp.json()["choices"][0]["message"]["content"].strip()
            except (requests.RequestException, KeyError, IndexError) as exc:
                print(f"[OpenRouter/{model.split('/')[1]}] Erro: {exc}", file=sys.stderr)
                break  # erro neste modelo — tentar o seguinte
    return None


def _gemini_chat(messages: List[Dict[str, str]], api_key: str) -> Optional[str]:
    """Tenta cada modelo Gemini disponível (quota separada por modelo)."""
    parts = [{"text": m["content"]} for m in messages if m.get("role") == "user"]
    if not parts:
        return None
    for model, version in GEMINI_MODELS:
        try:
            resp = requests.post(
                f"{GEMINI_ENDPOINT_BASE.format(model=model, version=version)}?key={api_key}",
                headers={"Content-Type": "application/json"},
                json={"contents": [{"parts": parts}]},
                timeout=30,
            )
            if resp.status_code == 429:
                print(f"[Gemini/{model}] Quota esgotada, a tentar modelo alternativo...", file=sys.stderr)
                continue
            resp.raise_for_status()
            return resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        except (requests.RequestException, KeyError, IndexError) as exc:
            print(f"[Gemini/{model}] Erro: {exc}", file=sys.stderr)
    return None


def _ai_chat(messages: List[Dict[str, str]], openrouter_key: Optional[str]) -> Optional[str]:
    """Tenta OpenRouter; se falhar, usa Gemini (GEMINI_API_KEY do ambiente)."""
    if openrouter_key:
        result = _openrouter_chat(messages, openrouter_key)
        if result:
            return result
        print("[IA] OpenRouter indisponível — a tentar Gemini...", file=sys.stderr)

    gemini_key = os.environ.get("GEMINI_API_KEY")
    if gemini_key:
        return _gemini_chat(messages, gemini_key)

    print("[IA] Nenhum provider disponível (OpenRouter falhou, GEMINI_API_KEY não definida).", file=sys.stderr)
    return None


def suggest_qid_via_ai(
    theme: str,
    candidates: List[Dict[str, str]],
    api_key: str,
) -> Optional[str]:
    """Usa OpenRouter para escolher o QID mais adequado da lista de candidatos Wikidata.

    Devolve o QID escolhido ou None se a IA não conseguiu decidir.
    """
    if not candidates:
        return None
    lines = "\n".join(
        f"  {i+1}. {c['qid']} — {c['label']}: {c['description']}"
        for i, c in enumerate(candidates)
    )
    prompt = (
        f"Estou a criar uma word pool temática para o tema '{theme}'. "
        f"Qual destes itens Wikidata é o mais adequado como classe/categoria do tema?\n\n"
        f"{lines}\n\n"
        f"Se nenhum for adequado, responde com o QID Wikidata correcto para '{theme}' "
        f"(ex: Q476028 para clubes de futebol). "
        f"Responde APENAS com o número (1-{len(candidates)}) ou o QID (ex: Q476028)."
    )
    raw = _ai_chat([{"role": "user", "content": prompt}], api_key)
    if not raw:
        return None
    raw = raw.strip()
    # Tentar extrair QID (pode ser da lista ou alternativo sugerido pela IA)
    m = re.search(r"Q\d{2,}", raw)
    if m:
        return m.group(0)
    # Tentar número da lista
    m = re.search(r"^\s*(\d+)", raw)
    if m:
        idx = int(m.group(1)) - 1
        if 0 <= idx < len(candidates):
            return candidates[idx]["qid"]
    return None


def suggest_seeds_via_ai(
    theme: str,
    api_key: str,
    n_direct: int = 40,
) -> Tuple[List[str], List[str]]:
    """Usa OpenRouter para sugerir seeds directas e associadas para um tema livre.

    Devolve (direct_seeds, assoc_seeds) — NÃO CURADAS, requerem validação humana.
    """
    prompt_direct = (
        f"Lista as {n_direct} instâncias mais conhecidas de '{theme}' em português europeu. "
        f"Apenas substantivos simples (1 palavra, sem hífens), sem repetições, "
        f"sem numeração, sem explicações — apenas as palavras separadas por vírgulas."
    )
    prompt_assoc = (
        f"Lista 20 palavras associadas ao tema '{theme}' em português: "
        f"características, acções, contextos, materiais ou ferramentas relacionadas. "
        f"Apenas substantivos/adjectivos simples (1 palavra), sem repetições, "
        f"sem numeração — apenas palavras separadas por vírgulas."
    )

    raw_direct = _ai_chat([{"role": "user", "content": prompt_direct}], api_key)
    raw_assoc = _ai_chat([{"role": "user", "content": prompt_assoc}], api_key)

    def _parse_ai(raw: Optional[str]) -> List[str]:
        if not raw:
            return []
        words: List[str] = []
        for tok in re.split(r"[,;\n]+", raw):
            tok = tok.strip().strip(".-–0123456789 \"'")
            tok = re.sub(r"\s+", " ", tok).strip()
            if not tok or len(tok) > 20:
                continue
            upper = tok.upper()
            if upper and len(upper) >= 3:
                words.append(upper)
        return list(dict.fromkeys(words))

    return _parse_ai(raw_direct), _parse_ai(raw_assoc)


def _wikidata_search(query: str, limit: int) -> List[Dict[str, str]]:
    """Chamada directa a wbsearchentities para um string de pesquisa."""
    try:
        resp = requests.get(
            "https://www.wikidata.org/w/api.php",
            params={
                "action": "wbsearchentities",
                "search": query,
                "language": "pt",
                "type": "item",
                "limit": limit,
                "format": "json",
            },
            headers={"User-Agent": USER_AGENT},
            timeout=15,
        )
        resp.raise_for_status()
        return [
            {
                "qid": h["id"],
                "label": h.get("label", h["id"]),
                "description": h.get("description", ""),
            }
            for h in resp.json().get("search", [])
        ]
    except requests.RequestException:
        return []


def resolve_wikidata_candidates(theme: str, limit: int = 5) -> List[Dict[str, str]]:
    """Devolve os top-N candidatos Wikidata para um texto de tema livre.

    Se a frase composta não devolve resultados, tenta as palavras-chave individualmente
    e agrega resultados únicos.
    Cada candidato: {qid, label, description}.
    """
    results = _wikidata_search(theme, limit)
    if results:
        return results

    # Frase composta sem resultados — tentar termos individuais (palavras longas > 4 chars)
    tokens = [t for t in theme.split() if len(t) > 4]
    seen_qids: Set[str] = set()
    for token in tokens:
        for hit in _wikidata_search(token, limit):
            if hit["qid"] not in seen_qids:
                seen_qids.add(hit["qid"])
                results.append(hit)
        if len(results) >= limit:
            break
    return results[:limit]


# ---------------------------------------------------------------------------
# Dados curados: carregados de themes.json (ao lado do script ou no cwd).
# Editar themes.json para adicionar/remover temas sem tocar no código Python.
# ---------------------------------------------------------------------------

def _find_themes_file() -> Optional[Path]:
    """Procura themes.json ao lado do script e no cwd."""
    candidates = [
        Path(__file__).parent / "themes.json",
        Path.cwd() / "themes.json",
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def _load_themes() -> Dict[str, Any]:
    """Carrega themes.json e devolve o dict completo.

    Se o ficheiro não for encontrado, devolve um dict vazio e emite aviso.
    """
    path = _find_themes_file()
    if path is None:
        print(
            "[AVISO] themes.json não encontrado — temas curados indisponíveis.",
            file=sys.stderr,
        )
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


_THEMES_DATA: Dict[str, Any] = _load_themes()

THEME_CLASS_MAP:         Dict[str, str]        = _THEMES_DATA.get("class_map", {})
THEME_CATEGORY_MAP:      Dict[str, List[str]]  = _THEMES_DATA.get("category_map", {})
THEME_LIST_PAGES:        Dict[str, List[str]]  = _THEMES_DATA.get("list_pages", {})
THEME_EXCLUSION_WORDS:   Dict[str, List[str]]  = _THEMES_DATA.get("exclusion_words", {})
THEME_SEED_WORDS:        Dict[str, List[str]]  = _THEMES_DATA.get("seed_words", {})
THEME_SEED_ASSOC_WORDS:  Dict[str, List[str]]  = _THEMES_DATA.get("seed_assoc_words", {})
THEME_DATAMUSE_MAP:      Dict[str, List[str]]  = _THEMES_DATA.get("datamuse_map", {})
THEME_DATAMUSE_ASSOC_MAP: Dict[str, List[str]] = _THEMES_DATA.get("datamuse_assoc_map", {})
# tag_rules: QID -> {tag -> [palavras]}, carregado do themes.json
_TAG_RULES_RAW: Dict[str, Dict[str, List[str]]] = _THEMES_DATA.get("tag_rules", {})

# Índice invertido pré-computado: (qid, display_upper) -> sorted list of tags
# Permite lookup O(1) em assign_tags sem iterar todas as regras.
_TAG_INDEX: Dict[Tuple[str, str], List[str]] = {}
for _qid, _rules in _TAG_RULES_RAW.items():
    _word_to_tags: Dict[str, List[str]] = {}
    for _tag, _words in _rules.items():
        for _w in _words:
            _word_to_tags.setdefault(_w.upper(), []).append(_tag)
    for _w, _tags in _word_to_tags.items():
        _TAG_INDEX[(_qid, _w)] = sorted(_tags)


PLURAL_EXCEPTIONS = {
    "OCULOS",
    "CALCAS",
    "FERIAS",
    "NUPCIAS",
    "COSTAS",
    "ARREDORES",
}

SCIENTIFIC_PATTERN = re.compile(
    r"^[A-Z][a-z]+ [a-z]+$|^[A-Z]{2,}[a-z]+[A-Z]|[AEIOUY]{4,}",
    re.UNICODE,
)

BLOCK_SUFFIXES = (
    "IDAE", "INAE", "ACEAE", "ALES", "IFORMES", "OIDEA", "OMORPHA",
    "ZOA", "PHYTA", "MYCOTA", "MORPHA", "PTERA",
)

BLOCK_EXACT = {
    # Termos taxonómicos (nomenclatura científica)
    "BILATERIA", "EUMETAZOA", "EUMETAZOARIO", "METAZOA", "OPISTHOKONTA",
    "APOIKOZOA", "EUKARYOTA", "CHOANOZOA", "TAXON", "TAXON BIOLOGICO",
    "REINO", "FILO", "CLASSE", "ORDEM", "FAMILIA", "GENERO", "ESPECIE",
    "EUCARIOTO", "ORGANISMO", "CLADE", "CLADO", "ANIMALIA",
    "ANURA", "CANIDAE", "FELIDAE", "CANINI", "CANIDEO", "PRIMATA",
    "MAMMALIA", "REPTILIA", "AMPHIBIA", "AVES", "INSECTA",
    "CAPRA", "CAIMAN", "MELAO", "GNU",
    # Apelidos/nomes próprios comuns em artigos de animais
    "SOUSA", "MILLER", "GRAY", "OWEN", "FISCHER", "BRANDT", "GREGORY",
    "HERMANN", "VEGA", "BALI", "JAVA", "MIRA", "TOM",
    # Termos geográficos que aparecem em artigos de animais
    "ATLANTICO", "PACIFICO", "ANTARTICO", "MEDITERRANEO",
    "AFRICA", "AMERICA", "EUROPA", "ASIA", "OCEANIA",
    "CARIBE", "TAIWAN", "MADAGASCAR", "FILIPINA", "SARDENHA",
    # Termos genéricos não-instâncias
    "ANIMAL", "PLANTA", "FRUTA", "COR", "PAIS", "DESPORTO",
    "MAMIFERO", "REPTIL", "ANFIBIO", "INVERTEBRADO", "VERTEBRADO",
    "PYTHON",  # linguagem de programação / cobra genérica
    # Ruído do wbsearchentities (artigos Wikipedia não relacionados)
    "ALTAIR", "ECUADOR", "EPUB", "BSD", "PEACOCK", "ALGEBRA",
    "POINTER", "ALDEBARAN", "POLLUX", "BELLATRIX",
    "CAPELLA", "AIN", "SPICA", "BETELGEUSE",
}

STOPWORDS_PT = {
    "A",
    "O",
    "AS",
    "OS",
    "UM",
    "UMA",
    "UNS",
    "UMAS",
    "DE",
    "DA",
    "DO",
    "DAS",
    "DOS",
    "E",
    "OU",
    "EM",
    "NO",
    "NA",
    "NOS",
    "NAS",
    "POR",
    "PARA",
    "COM",
    "SEM",
    "SOBRE",
    "ENTRE",
    "QUE",
    "SE",
}

ASSOCIATION_PROPERTY_HINTS = {
    "HABITAT",
    "LOCALIZACAO",
    "LOCALIZADO",
    "PARTE",
    "USO",
    "UTILIZADO",
    "MATERIAL",
    "COR",
    "FORMA",
    "TAMANHO",
    "PESO",
    "ALTURA",
    "COMPRIMENTO",
    "ALIMENTO",
    "DIETA",
    "OCUPACAO",
    "CAMPO",
    "INDUSTRIA",
    "FABRICANTE",
    "PAIS",
    "REGIAO",
    "DESPORTO",
    "EQUIPAMENTO",
    "INSTRUMENTO",
    "COMPONENTE",
}


@dataclass
class WordEntry:
    word: str
    display: str
    length: int
    frequency: Dict[str, Optional[float]]
    difficulty: str
    variant_alert: Optional[str]
    tags: List[str]
    semantic_relations: List[str]
    is_direct: bool


@dataclass
class GenerationResult:
    theme: str
    wikidata_class: str
    word_pool: List[WordEntry]
    warnings: List[str]


class WikidataClient:
    def __init__(self, endpoint: str = WIKIDATA_ENDPOINT) -> None:
        self.sparql = SPARQLWrapper(endpoint, agent=USER_AGENT)
        self.sparql.setReturnFormat(SPARQL_JSON)
        self.sparql.setTimeout(QUERY_TIMEOUT_SECONDS)

    def query(self, sparql_query: str) -> List[dict]:
        self.sparql.setQuery(sparql_query)
        try:
            result = self.sparql.query().convert()
            time.sleep(REQUEST_SLEEP_SECONDS)
            return result.get("results", {}).get("bindings", [])
        except (SPARQLExceptions.EndPointNotFound, SPARQLExceptions.QueryBadFormed, requests.RequestException, TimeoutError, Exception) as exc:
            raise RuntimeError(f"Falha na consulta Wikidata: {exc}") from exc


def normalize_key(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^A-Za-z0-9 ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip().upper()


def clean_word(text: str) -> Optional[str]:
    text = re.sub(r"\([^)]*\)", " ", text)
    text = re.sub(r"\[[^]]*]", " ", text)
    text = text.replace("_", " ").replace("-", " ")
    text = re.sub(r"[^A-Za-zÀ-ÖØ-öø-ÿ0-9 ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip().upper()
    if not text or len(text) < 3:
        return None
    if len(text) > 15:
        return None
    if text in STOPWORDS_PT:
        return None
    text_norm = strip_accents(text)  # versão sem acentos para comparações
    if text_norm in BLOCK_EXACT:
        return None
    if re.search(r"\d", text):
        return None
    if len(text.split()) > 1:
        return None
    if any(text_norm.endswith(suf) for suf in BLOCK_SUFFIXES):
        return None
    if looks_plural(text):
        singular = singularize(text)
        if singular:
            text = singular
            # Re-verificar BLOCK_EXACT após singularização (ex: "Primatas"→"PRIMATA")
            if strip_accents(text) in BLOCK_EXACT:
                return None
    return text


def looks_plural(text: str) -> bool:
    if text in PLURAL_EXCEPTIONS:
        return False
    last = text.split()[-1]
    return len(last) > 3 and last.endswith("S")


def singularize(text: str) -> Optional[str]:
    if text in PLURAL_EXCEPTIONS:
        return text
    words = text.split()
    last = words[-1]
    if last.endswith("ÕES") and len(last) > 4:
        last = last[:-3] + "ÃO"
    elif last.endswith("AES") and len(last) > 4:
        last = last[:-3] + "ÃO"
    elif last.endswith("IS") and len(last) > 4:
        last = last[:-2] + "L"
    elif last.endswith("NS") and len(last) > 4:
        last = last[:-2] + "M"
    elif last.endswith("ES") and len(last) > 4:
        last = last[:-2]
    elif last.endswith("S") and len(last) > 3:
        last = last[:-1]
    else:
        return text
    words[-1] = last
    candidate = " ".join(words)
    return candidate if len(candidate) >= 2 else None


def unique_cleaned(values: Iterable[str], limit: int, blocked: Optional[Set[str]] = None) -> List[str]:
    blocked = blocked or set()
    seen: Set[str] = set()
    output: List[str] = []
    for value in values:
        cleaned = clean_word(value)
        if not cleaned or cleaned in seen or cleaned in blocked:
            continue
        seen.add(cleaned)
        output.append(cleaned)
        if len(output) >= limit:
            break
    return output


def unique_cleaned_single_token(values: Iterable[str], limit: int, blocked: Optional[Set[str]] = None) -> List[str]:
    """Igual a unique_cleaned mas rejeita palavras compostas (mais de um token)."""
    blocked = blocked or set()
    seen: Set[str] = set()
    output: List[str] = []
    for value in values:
        cleaned = clean_word(value)
        if not cleaned or cleaned in seen or cleaned in blocked:
            continue
        if len(cleaned.split()) > 1:
            continue
        seen.add(cleaned)
        output.append(cleaned)
        if len(output) >= limit:
            break
    return output


_forced_qid: Optional[str] = None      # definido por --qid no CLI
_forced_ai_key: Optional[str] = None  # definido por --ai-key no CLI


def resolve_class_qid(
    theme: str,
    client: WikidataClient,
    interactive: bool = True,
) -> Tuple[str, List[str]]:
    """Resolve um tema para QID Wikidata.

    Ordem de resolução:
    1. --qid directo (_forced_qid).
    2. Dicionário local THEME_CLASS_MAP.
    3. Selecção interactiva (top-5 candidatos Wikidata).
    4. Auto-selecção silenciosa (non-interactive, ex: --suggest-seeds).
    """
    warnings: List[str] = []

    # 1. QID forçado via --qid
    if _forced_qid:
        return _forced_qid, warnings

    # 2. Dicionário local
    key = normalize_key(theme)
    if key in THEME_CLASS_MAP:
        return THEME_CLASS_MAP[key], warnings

    # 3. Buscar candidatos Wikidata
    candidates = resolve_wikidata_candidates(theme, limit=5)
    if not candidates:
        raise ValueError(f"Não foi possível encontrar candidatos Wikidata para '{theme}'.")

    if interactive and sys.stdin.isatty():
        print(f"\nTema '{theme}' não está no mapa. Candidatos Wikidata encontrados:")
        for i, c in enumerate(candidates, 1):
            desc = f" — {c['description']}" if c["description"] else ""
            print(f"  [{i}] {c['qid']} — {c['label']}{desc}")
        ai_key_avail = bool(os.environ.get("OPENROUTER_API_KEY") or os.environ.get("GEMINI_API_KEY") or _forced_ai_key)
        if ai_key_avail:
            print(f"  [I] Usar IA para escolher automaticamente")
        print(f"  [Q] Introduzir QID manualmente")
        prompt = f"Escolhe [1-{len(candidates)}{', I' if ai_key_avail else ''} ou Q]: "
        while True:
            choice = input(prompt).strip().upper()
            if choice == "I" and ai_key_avail:
                print("[IA] A escolher o QID mais adequado...")
                ai_key = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("GEMINI_API_KEY") or _forced_ai_key
                chosen_qid = suggest_qid_via_ai(theme, candidates, ai_key)
                if chosen_qid:
                    label = next((c["label"] for c in candidates if c["qid"] == chosen_qid), chosen_qid)
                    print(f"  → IA escolheu: {chosen_qid} — {label}")
                    confirm = input("Confirmar? [S/n] ").strip().lower()
                    if confirm in ("", "s", "sim", "y", "yes"):
                        warnings.append(f"Tema '{theme}' resolvido por IA para {chosen_qid} ({label}).")
                        return chosen_qid, warnings
                    continue
                else:
                    print("  IA não conseguiu decidir. Escolhe manualmente.")
                continue
            if choice == "Q":
                qid = input("QID (ex: Q39546): ").strip().upper()
                if re.match(r"^Q\d+$", qid):
                    warnings.append(f"QID introduzido manualmente: {qid}.")
                    return qid, warnings
                print("QID inválido. Exemplo: Q39546")
                continue
            try:
                idx = int(choice) - 1
                if 0 <= idx < len(candidates):
                    chosen = candidates[idx]
                    warnings.append(
                        f"Tema '{theme}' resolvido para {chosen['qid']} ({chosen['label']})."
                    )
                    return chosen["qid"], warnings
            except ValueError:
                pass
            print(f"Escolha inválida. Introduz 1-{len(candidates)}{', I' if ai_key_avail else ''} ou Q.")
    else:
        # Modo não-interactivo: tentar IA se disponível, caso contrário primeiro candidato
        ai_key = os.environ.get("OPENROUTER_API_KEY") or _forced_ai_key
        chosen_qid: Optional[str] = None
        if ai_key and len(candidates) > 1:
            chosen_qid = suggest_qid_via_ai(theme, candidates, ai_key)
            if chosen_qid:
                label = next((c["label"] for c in candidates if c["qid"] == chosen_qid), chosen_qid)
                warnings.append(
                    f"Tema '{theme}' resolvido por IA para {chosen_qid} ({label})."
                )
        if not chosen_qid:
            chosen = candidates[0]
            chosen_qid = chosen["qid"]
            warnings.append(
                f"Tema '{theme}' resolvido automaticamente para "
                f"{chosen_qid} ({chosen['label']})."
            )
        return chosen_qid, warnings

    raise ValueError(f"Não foi possível mapear o tema '{theme}' para uma classe Wikidata.")


# ---------------------------------------------------------------------------
# Datamuse + MyMemory: fonte de palavras em inglês com tradução para PT
# ---------------------------------------------------------------------------

_translation_cache: Dict[str, str] = {}


def _translate_mymemory(word_en: str) -> Optional[str]:
    """Traduz uma palavra do inglês para PT via MyMemory API (gratuita, sem chave).

    Resultados são cacheados para evitar chamadas repetidas.
    """
    key = word_en.lower().strip()
    if key in _translation_cache:
        return _translation_cache[key]
    try:
        r = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": key, "langpair": "en|pt"},
            timeout=8,
        )
        r.raise_for_status()
        data = r.json()
        result = data.get("responseData", {}).get("translatedText", "")
        if result and not result.upper().startswith("MYMEMORY") and len(result) > 1:
            _translation_cache[key] = result
            return result
    except requests.RequestException:
        pass
    return None


def _datamuse_words(query: str, max_results: int = 50) -> List[str]:
    """Busca palavras via Datamuse API (ml= meaning like).

    Devolve apenas palavras simples (sem espaços) ordenadas por relevância.
    """
    try:
        r = requests.get(
            "https://api.datamuse.com/words",
            params={"ml": query, "max": max_results},
            timeout=10,
        )
        r.raise_for_status()
        return [
            w["word"] for w in r.json()
            if isinstance(w.get("word"), str) and " " not in w["word"] and w["word"].isalpha()
        ]
    except requests.RequestException:
        return []


def fetch_from_datamuse(class_qid: str, count: int, for_associated: bool = False) -> List[str]:
    """Obtém palavras via Datamuse EN → tradução PT → validação wordfreq.

    Usa THEME_DATAMUSE_MAP ou THEME_DATAMUSE_ASSOC_MAP conforme o modo.
    Traduz cada palavra EN para PT e valida com wordfreq antes de aceitar.
    """
    query_map = THEME_DATAMUSE_ASSOC_MAP if for_associated else THEME_DATAMUSE_MAP
    queries = query_map.get(class_qid, [])
    if not queries:
        return []

    en_words: List[str] = []
    for q in queries:
        new = _datamuse_words(q, max_results=min(count * 4, 80))
        en_words.extend(new)
        if len(en_words) >= count * 3:
            break

    # Deduplica mantendo ordem
    seen_en: Set[str] = set()
    unique_en: List[str] = []
    for w in en_words:
        if w not in seen_en:
            seen_en.add(w)
            unique_en.append(w)

    # Traduzir e validar
    pt_words: List[str] = []
    for word_en in unique_en:
        if len(pt_words) >= count * 2:
            break
        translated = _translate_mymemory(word_en)
        if not translated:
            continue

        # Limpar e validar a tradução
        cleaned = clean_word(translated)
        if not cleaned or len(cleaned.split()) > 1:
            continue
        # Rejeitar nomes próprios (começam com maiúscula na forma original)
        if translated.strip() and translated.strip()[0].isupper() and translated.strip()[0].upper() != translated.strip()[0].lower():
            # Aceitar se a versão EN original também é minúscula (não é nome próprio)
            if word_en[0].islower() and cleaned == translated.strip().upper():
                pass  # provavel tradução correcta em maiúsculas
        # Rejeitar palavras inglesas não traduzidas
        if is_english_word(cleaned):
            continue
        # Rejeitar se tradução == palavra inglesa original (não traduziu)
        if cleaned.upper() == word_en.upper():
            continue
        # Verificar se wordfreq conhece a palavra em PT com Zipf razoável
        z_pt = get_zipf(cleaned, "pt")
        if not z_pt or z_pt < 2.0:
            continue
        # Verificar coerência: a palavra EN deve ter Zipf razoável em EN
        z_en = get_zipf(word_en, "en")
        if z_en and z_en < 2.0:
            continue  # palavra EN muito rara = provavel ruído

        pt_words.append(cleaned)
        time.sleep(0.10)  # respeitar rate limit MyMemory

    return pt_words


def fetch_direct_words(class_qid: str, count: int, client: WikidataClient) -> List[str]:
    """Obtém instâncias do tema via múltiplas fontes.

    Ordem:
    0. Seeds curadas PT (qualidade garantida).
    1. Links de páginas "Lista de…" Wikipedia PT (alta pureza).
    2. Categorias Wikipedia PT curadas (volume extra).
    3. Datamuse EN→PT (só para temas sem seeds).
    4. wbsearchentities Wikidata paginado (fallback sem timeout).
    """
    exclusion_set: Set[str] = {
        strip_accents(w) for w in THEME_EXCLUSION_WORDS.get(class_qid, [])
    }
    labels: List[str] = []

    # 0. Palavras semente curadas — qualidade garantida, sempre primeiro
    seed_words = THEME_SEED_WORDS.get(class_qid, [])
    labels.extend(seed_words)

    # 1. Links de páginas "Lista de…" — alta pureza, em paralelo
    list_pages = THEME_LIST_PAGES.get(class_qid, [])
    if list_pages:
        per_page = max(300, count * 4 // max(len(list_pages), 1))
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {pool.submit(_wiki_links_from_page, pg, per_page): pg
                       for pg in list_pages}
            for fut in as_completed(futures):
                labels.extend(fut.result())

    # 2. Categorias Wikipedia PT curadas — volume complementar
    curated_cats = THEME_CATEGORY_MAP.get(class_qid, [])
    if curated_cats and len(labels) < count * 3:
        per_cat = max(100, (count * 3) // max(len(curated_cats), 1))
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {pool.submit(_wiki_pages_from_category, cat, per_cat): cat
                       for cat in curated_cats}
            for fut in as_completed(futures):
                labels.extend(fut.result())

    # 3. Datamuse → tradução: só para temas sem seeds (fallback)
    has_seeds = bool(THEME_SEED_WORDS.get(class_qid))
    if not has_seeds and len(labels) < count:
        dm_need = min(count - len(labels), 30)
        datamuse_words = fetch_from_datamuse(class_qid, dm_need, for_associated=False)
        labels.extend(datamuse_words)

    # Filtrar exclusions antes de unique_cleaned
    result = unique_cleaned_single_token(
        [l for l in labels if strip_accents(l).upper() not in exclusion_set],
        count,
    )
    if len(result) >= count:
        return result

    # Para temas com seeds curadas: não chamar wbsearchentities se já temos
    # pelo menos metade do count pedido — evita ruído de marcas/artigos não relacionados.
    has_seeds = bool(THEME_SEED_WORDS.get(class_qid))
    if has_seeds and len(result) >= count // 2:
        return result

    # 4. Fallback: wbsearchentities paginado (sem P279*, sem timeout)
    wikidata_search_url = "https://www.wikidata.org/w/api.php"
    wb_offset = 0
    wb_limit = min((count - len(result)) * 5, 500)
    blocked = set(result)
    while len(result) < count and wb_offset < 2000:
        try:
            resp = requests.get(
                wikidata_search_url,
                params={
                    "action": "wbsearchentities",
                    "search": "*",
                    "type": "item",
                    "language": "pt",
                    "limit": 50,
                    "continue": wb_offset,
                    "format": "json",
                    "haswbstatement": f"P31={class_qid}",
                },
                headers={"User-Agent": USER_AGENT},
                timeout=15,
            )
            resp.raise_for_status()
            hits = resp.json().get("search", [])
            if not hits:
                break
            labels2 = [h.get("label", h.get("match", {}).get("text", "")) for h in hits]
            result.extend(unique_cleaned_single_token(labels2, count - len(result), blocked=blocked))
            blocked.update(result)
            wb_offset += 50
        except requests.RequestException:
            break

    return result


def _get_pt_title(class_qid: str) -> Optional[str]:
    """Resolve QID → título do artigo Wikipedia PT via EntityData REST."""
    url = f"https://www.wikidata.org/wiki/Special:EntityData/{class_qid}.json"
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=12)
        resp.raise_for_status()
        entity = resp.json().get("entities", {}).get(class_qid, {})
        return entity.get("sitelinks", {}).get("ptwiki", {}).get("title") or None
    except requests.RequestException:
        return None


def _category_variants(pt_title: str) -> List[str]:
    """Gera variantes de nome de categoria Wikipedia PT a partir do título do artigo.

    Exemplos:
      "Animalia"  → ["Animais", "Animalia"]
      "Animal"    → ["Animais", "Animal"]
      "Automóvel" → ["Automóveis", "Automóvel"]
      "Vegetal"   → ["Vegetais", "Vegetal"]
    """
    t = pt_title.strip()
    variants: List[str] = []

    lower = t.lower()

    # Terminologia latina: remover sufixo latino e pluralizar em PT
    # "Animalia" → base "Anim" + "ais" = "Animais"
    # Regra: se termina em "alia", "elia", "olia" etc. → strip "lia" + "is" ou "s"
    if lower.endswith("alia") and len(t) > 5:
        base = t[:-4]  # "Anim"
        variants.append(base + "ais")  # "Animais"
    elif lower.endswith("ia") and len(t) > 4:
        base = t[:-2]  # "Fungh" → etc.
        variants.append(base + "os")
        variants.append(base + "as")

    # Plural português regular
    if t.endswith("l"):
        variants.append(t[:-1] + "is")   # Vegetal → Vegetais, Animal → Animais
    elif t.endswith("ão"):
        variants.append(t[:-3] + "ões")  # Profissão → Profissões
    elif t.endswith("m"):
        variants.append(t[:-1] + "ns")   # Nuvem → Nuvens
    elif not t.endswith("s"):
        variants.append(t + "s")          # Carro → Carros

    # Título original
    variants.append(t)

    # Deduplica mantendo ordem
    seen: Set[str] = set()
    out: List[str] = []
    for v in variants:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


# Palavras de meta-categorias que NÃO contêm artigos de instâncias reais
_META_CAT_WORDS = {
    "por", "uso", "habitat", "caracteristica", "adaptacao",
    "cultura", "famosos", "servico", "albinismo", "olhos",
    "falantes", "historia", "classificacao", "nomenclatura",
    "extinto", "extinta", "extintos", "listas", "lista",
}


def _is_meta_category(cat_title: str) -> bool:
    """Detecta se uma subcategoria é meta (não contém artigos de instâncias reais)."""
    lower = cat_title.lower()
    return any(w in lower.split() for w in _META_CAT_WORDS)


def _wiki_links_from_page(page_title: str, limit: int = 500) -> List[str]:
    """Extrai links internos de uma página Wikipedia PT (ex: 'Lista de mamíferos').

    Usa prop=links paginado. Filtra namespaces especiais (Categoria:, Wikipedia:, etc.).
    Páginas de lista têm altíssima pureza — os links são quase sempre instâncias do tema.
    """
    api_url = "https://pt.wikipedia.org/w/api.php"
    # Namespaces a excluir: Categoria(14), Wikipedia(4), Ficheiro(6), Predefinição(10), Ajuda(12), Portal(100), Anexo(104 não, esse é válido)
    SKIP_PREFIXES = (
        "Categoria:", "Wikipedia:", "Ficheiro:", "Predefinição:",
        "Ajuda:", "Portal:", "Discussão:", "Utilizador:",
        "MediaWiki:", "Livro:", "Especial:",
    )
    results: List[str] = []
    plcontinue: Optional[str] = None

    while len(results) < limit:
        params: Dict[str, Any] = {
            "action": "query",
            "titles": page_title,
            "prop": "links",
            "pllimit": 500,
            "plnamespace": 0,   # só artigos (namespace 0)
            "format": "json",
        }
        if plcontinue:
            params["plcontinue"] = plcontinue
        try:
            r = requests.get(api_url, params=params, headers={"User-Agent": USER_AGENT}, timeout=12)
            r.raise_for_status()
            data = r.json()
        except requests.RequestException:
            break

        pages = data.get("query", {}).get("pages", {})
        for page in pages.values():
            if page.get("missing") is not None:
                return []   # página não existe
            for link in page.get("links", []):
                title = link.get("title", "")
                if not any(title.startswith(p) for p in SKIP_PREFIXES):
                    results.append(title)

        cont = data.get("continue", {})
        plcontinue = cont.get("plcontinue")
        if not plcontinue:
            break

    return results[:limit]


def _wiki_pages_from_category(category_name: str, limit: int) -> List[str]:
    """Recolhe páginas de uma categoria Wikipedia PT e das suas subcategorias.

    Desce 2 níveis de subcategorias, filtrando meta-categorias.
    """
    api_url = "https://pt.wikipedia.org/w/api.php"
    pages: List[str] = []
    visited_cats: Set[str] = set()

    def _members(cat: str, typ: str, lim: int) -> List[dict]:
        params: Dict[str, Any] = {
            "action": "query",
            "list": "categorymembers",
            "cmtitle": f"Categoria:{cat}",
            "cmlimit": min(lim, 500),
            "cmtype": typ,
            "format": "json",
        }
        try:
            r = requests.get(api_url, params=params, headers={"User-Agent": USER_AGENT}, timeout=12)
            r.raise_for_status()
            return r.json().get("query", {}).get("categorymembers", [])
        except requests.RequestException:
            return []

    def _collect(cat: str, depth: int) -> None:
        if depth > 2 or len(pages) >= limit or cat in visited_cats:
            return
        visited_cats.add(cat)
        # Páginas directas desta categoria
        for p in _members(cat, "page", min(limit, 500)):
            pages.append(p["title"])
        if len(pages) >= limit:
            return
        # Subcategorias até depth 2
        if depth < 2:
            subcats = _members(cat, "subcat", 30)
            for sub in subcats:
                sub_name = sub["title"].replace("Categoria:", "")
                if not _is_meta_category(sub_name):
                    _collect(sub_name, depth + 1)
                if len(pages) >= limit:
                    break

    _collect(category_name, 0)
    return pages


def _wiki_search_in_category(pt_title: str, limit: int) -> List[str]:
    """Pesquisa de artigos Wikipedia PT dentro de uma categoria (fallback textual)."""
    api_url = "https://pt.wikipedia.org/w/api.php"
    members: List[str] = []
    params: Dict[str, Any] = {
        "action": "query",
        "list": "search",
        "srsearch": f"incategory:{pt_title.replace(' ', '_')}",
        "srlimit": min(limit, 500),
        "srnamespace": 0,
        "format": "json",
    }
    try:
        resp = requests.get(api_url, params=params, headers={"User-Agent": USER_AGENT}, timeout=12)
        resp.raise_for_status()
        for page in resp.json().get("query", {}).get("search", []):
            members.append(page["title"])
    except requests.RequestException:
        pass
    return members


def fetch_associated_words(class_qid: str, direct_words: Sequence[str], count: int) -> List[str]:
    """Obtém palavras associadas via exclusions + seeds curadas + Datamuse + Wikipedia PT."""
    direct_set = set(direct_words)
    candidates: List[str] = []

    # 0a. Palavras de exclusão das directas — são contexto/características perfeitas
    exclusion_words = THEME_EXCLUSION_WORDS.get(class_qid, [])
    candidates.extend(exclusion_words)

    # 0b. Seeds curadas de palavras associadas
    seed_assoc = THEME_SEED_ASSOC_WORDS.get(class_qid, [])
    candidates.extend(seed_assoc)

    # 1. Datamuse: complemento com palavras associadas traduzidas (só se precisar)
    if len(candidates) < count:
        datamuse_assoc = fetch_from_datamuse(class_qid, count - len(candidates), for_associated=True)
        candidates.extend(datamuse_assoc)

    pt_title = _get_pt_title(class_qid)

    if pt_title:
        api_url = "https://pt.wikipedia.org/w/api.php"

        # 1. Extracto introdutório do artigo (primeiras 10 frases)
        params_extract: Dict[str, Any] = {
            "action": "query",
            "titles": pt_title,
            "prop": "extracts",
            "exintro": True,
            "explaintext": True,
            "exsentences": 10,
            "format": "json",
        }
        try:
            r = requests.get(api_url, params=params_extract, headers={"User-Agent": USER_AGENT}, timeout=12)
            r.raise_for_status()
            for page in r.json().get("query", {}).get("pages", {}).values():
                for token in re.split(r"[\s,;:.!?()\[\]\'\"/]+", page.get("extract", "")):
                    if len(token) > 3:
                        candidates.append(token)
        except requests.RequestException:
            pass

        # 2. Categorias do artigo
        params_cats: Dict[str, Any] = {
            "action": "query",
            "titles": pt_title,
            "prop": "categories",
            "cllimit": 50,
            "format": "json",
        }
        try:
            r2 = requests.get(api_url, params=params_cats, headers={"User-Agent": USER_AGENT}, timeout=12)
            r2.raise_for_status()
            for page in r2.json().get("query", {}).get("pages", {}).values():
                for cat in page.get("categories", []):
                    title = cat.get("title", "").replace("Categoria:", "")
                    for token in re.split(r"[\s,;:.!?()\[\]\'\"/]+", title):
                        if len(token) > 3:
                            candidates.append(token)
        except requests.RequestException:
            pass

    # 3. Claims REST como fallback
    if len(candidates) < count:
        candidates.extend(_fetch_claims_via_rest(class_qid))

    return unique_cleaned(candidates, count, blocked=direct_set)


def _fetch_claims_via_rest(qid: str) -> List[str]:
    """Usa a API REST da Wikidata para extrair etiquetas de valores de propriedades."""
    url = f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json"
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException:
        return []

    entity = data.get("entities", {}).get(qid, {})
    labels_pt: List[str] = []

    # Extrair etiquetas PT dos valores das propriedades
    for _prop, claims in entity.get("claims", {}).items():
        for claim in claims:
            mainsnak = claim.get("mainsnak", {})
            if mainsnak.get("snaktype") != "value":
                continue
            dv = mainsnak.get("datavalue", {})
            if dv.get("type") == "string":
                labels_pt.append(dv["value"])
            elif dv.get("type") == "wikibase-entityid":
                inner_id = dv.get("value", {}).get("id", "")
                if inner_id:
                    label = _get_label_pt(inner_id)
                    if label:
                        labels_pt.append(label)
    return labels_pt


def _get_label_pt(qid: str) -> Optional[str]:
    """Obtém a etiqueta PT de uma entidade Wikidata via API REST."""
    url = f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json"
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        entity = data.get("entities", {}).get(qid, {})
        return entity.get("labels", {}).get("pt", {}).get("value")
    except requests.RequestException:
        return None


def strip_accents(text: str) -> str:
    """Remove acentos, mantendo letras base (para campo 'word' no jogo)."""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c)).upper()


def difficulty_from_zipf(zipf_pt: Optional[float], zipf_br: Optional[float]) -> str:
    """Calcula dificuldade com base no maior Zipf entre as duas variantes."""
    values = [v for v in (zipf_pt, zipf_br) if v is not None]
    if not values:
        return "expert"
    best = max(values)
    if best >= 5.0:
        return "easy"
    if best >= 3.5:
        return "medium"
    if best >= 1.5:
        return "hard"
    return "expert"


def variant_alert_for(zipf_pt: Optional[float], zipf_br: Optional[float]) -> Optional[str]:
    """Emite aviso se a palavra for muito mais comum numa variante do que na outra."""
    if zipf_pt is None and zipf_br is None:
        return None
    if zipf_pt is None:
        return "pt-br only" if (zipf_br or 0) >= 3.0 else None
    if zipf_br is None:
        return "pt-pt only" if (zipf_pt or 0) >= 3.0 else None
    diff = abs(zipf_pt - zipf_br)
    if diff >= 1.5:
        return "pt-br preferred" if zipf_br > zipf_pt else "pt-pt preferred"
    return None


def fetch_semantic_relations(word_display: str, pool_words: Set[str], max_rel: int = 6) -> List[str]:
    """Encontra relações semânticas dentro do pool usando Zipf como proxy de similaridade.

    Para cada palavra do pool, calcula a diferença de frequência Zipf. Palavras com
    frequência próxima tendem a pertencer ao mesmo registo semântico. Devolve as
    `max_rel` palavras do pool com Zipf mais próximo da palavra dada (excluindo ela própria).

    Não depende de APIs externas — funciona sempre, sem rate limits.
    """
    word_norm = strip_accents(word_display.upper())
    zipf_word = get_zipf(word_display, "pt") or get_zipf(word_display, "pt-BR") or 0.0

    # Ordenar pool por proximidade Zipf à palavra dada
    scored: List[Tuple[float, str]] = []
    for pw in pool_words:
        if pw == word_norm:
            continue
        z = get_zipf(pw, "pt") or get_zipf(pw, "pt-BR") or 0.0
        scored.append((abs(z - zipf_word), pw))

    scored.sort(key=lambda x: x[0])
    return [pw for _, pw in scored[:max_rel]]



def assign_tags(display: str, theme_qid: str) -> List[str]:
    """Devolve lista de tags para a palavra dada o QID do tema, via _TAG_INDEX."""
    key = (theme_qid, display.upper())
    return list(_TAG_INDEX.get(key, []))


def enrich_word(
    raw: str,
    is_direct: bool,
    pool_words: Set[str],
    theme_qid: str = "",
    fetch_relations: bool = False,
) -> Optional[WordEntry]:
    """Constrói um WordEntry com todos os metadados para uma palavra."""
    display = raw  # versão com acentos, tal como veio da fonte
    word = strip_accents(raw)  # sem acentos para lógica de jogo
    length = len(word)
    if length < 3:
        return None

    zipf_pt = get_zipf(display, "pt")
    zipf_br = get_zipf(display, "pt-BR")
    difficulty = difficulty_from_zipf(zipf_pt, zipf_br)
    # Rejeitar palavras completamente desconhecidas ou demasiado raras
    if difficulty == "expert":
        return None
    # Rejeitar anglicismos não-integrados em português
    if is_english_word(display):
        return None

    alert = variant_alert_for(zipf_pt, zipf_br)
    tags = assign_tags(display, theme_qid)
    relations: List[str] = []
    if fetch_relations:
        relations = fetch_semantic_relations(display, pool_words)

    return WordEntry(
        word=word,
        display=display,
        length=length,
        frequency={"pt_pt": zipf_pt, "pt_br": zipf_br},
        difficulty=difficulty,
        variant_alert=alert,
        tags=tags,
        semantic_relations=relations,
        is_direct=is_direct,
    )


def generate_word_pool(
    theme: str,
    direct_count: int,
    associated_count: int,
    fetch_relations: bool = False,
) -> GenerationResult:
    warnings: List[str] = []
    direct_count = min(max(direct_count, 0), MAX_DIRECT)
    associated_count = min(max(associated_count, 0), MAX_ASSOCIATED)

    client = WikidataClient()
    class_qid, resolve_warnings = resolve_class_qid(theme, client)
    warnings.extend(resolve_warnings)

    # --- Obter listas brutas ---
    # Usar multiplicador maior apenas se não há seeds (para compensar filtragem Zipf)
    has_seeds = class_qid in THEME_SEED_WORDS
    raw_multiplier = 2 if has_seeds else 5
    raw_direct = fetch_direct_words(class_qid, direct_count * raw_multiplier, client) if direct_count else []
    raw_assoc = fetch_associated_words(class_qid, raw_direct, associated_count * raw_multiplier) if associated_count else []

    # Ordenar diretas por Zipf decrescente (palavras mais comuns primeiro)
    def _zipf_sort_key(w: str) -> float:
        v = get_zipf(w, "pt")
        return v if v is not None else 0.0
    raw_direct = sorted(raw_direct, key=_zipf_sort_key, reverse=True)

    # Pool completo de strings para cruzamento semântico
    all_words_upper: Set[str] = {strip_accents(w) for w in raw_direct + raw_assoc}

    # --- Enriquecer palavras diretas ---
    word_pool: List[WordEntry] = []
    seen_words: Set[str] = set()
    for raw in raw_direct:
        if len(word_pool) >= direct_count:
            break
        entry = enrich_word(raw, is_direct=True, pool_words=all_words_upper, theme_qid=class_qid, fetch_relations=fetch_relations)
        if entry and entry.word not in seen_words:
            seen_words.add(entry.word)
            word_pool.append(entry)

    actual_direct = len(word_pool)
    if actual_direct < direct_count:
        warnings.append(f"Só foram encontradas {actual_direct} palavras diretas (de {direct_count} pedidas).")

    # --- Enriquecer palavras associadas ---
    assoc_added = 0
    for raw in raw_assoc:
        if assoc_added >= associated_count:
            break
        entry = enrich_word(raw, is_direct=False, pool_words=all_words_upper, theme_qid=class_qid, fetch_relations=False)
        if entry and entry.word not in seen_words:
            seen_words.add(entry.word)
            word_pool.append(entry)
            assoc_added += 1

    if assoc_added < associated_count:
        warnings.append(f"Só foram encontradas {assoc_added} palavras associadas (de {associated_count} pedidas).")

    return GenerationResult(theme=theme, wikidata_class=class_qid, word_pool=word_pool, warnings=warnings)


def result_to_dict(result: GenerationResult) -> Dict[str, Any]:
    """Serializa GenerationResult para dicionário com o novo schema JSON."""
    direct_entries = [e for e in result.word_pool if e.is_direct]
    assoc_entries = [e for e in result.word_pool if not e.is_direct]
    return {
        "theme": result.theme.upper(),
        "metadata": {
            "language": "pt",
            "total_words": len(result.word_pool),
            "direct_count": len(direct_entries),
            "associated_count": len(assoc_entries),
            "wikidata_class": f"wd:{result.wikidata_class}",
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "wikidata+wikipedia+wordfreq",
            "warnings": result.warnings,
        },
        "word_pool": [
            {
                "word": e.word,
                "display": e.display,
                "length": e.length,
                "frequency": e.frequency,
                "difficulty": e.difficulty,
                "variant_alert": e.variant_alert,
                "tags": e.tags,
                "semantic_relations": e.semantic_relations,
                "type": "direct" if e.is_direct else "associated",
            }
            for e in result.word_pool
        ],
    }


def write_json(result: GenerationResult, output_path: Optional[str]) -> str:
    text = json.dumps(result_to_dict(result), ensure_ascii=False, indent=2)
    if output_path:
        Path(output_path).write_text(text + "\n", encoding="utf-8")
    return text


# ---------------------------------------------------------------------------
# Cache persistente de pools geradas
# ---------------------------------------------------------------------------

CACHE_DIR = Path.home() / ".cache" / "word_pools"
CACHE_TTL_DAYS = 7


def cache_key(theme: str, direct: int, assoc: int, relations: bool) -> str:
    """Devolve o nome do ficheiro de cache para os parâmetros dados."""
    rel = "rel" if relations else "norel"
    safe = re.sub(r"[^\w]", "_", strip_accents(theme.upper()))
    return f"{safe}_{direct}d_{assoc}a_{rel}.json"


def load_from_cache(
    theme: str, direct: int, assoc: int, relations: bool
) -> Optional[GenerationResult]:
    """Devolve GenerationResult da cache se existir e não tiver expirado; caso contrário None."""
    path = CACHE_DIR / cache_key(theme, direct, assoc, relations)
    if not path.exists():
        return None
    age_days = (datetime.now(timezone.utc).timestamp() - path.stat().st_mtime) / 86400
    if age_days > CACHE_TTL_DAYS:
        path.unlink(missing_ok=True)
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return _dict_to_result(data)
    except Exception:
        return None


def save_to_cache(
    result: GenerationResult, direct: int, assoc: int, relations: bool
) -> None:
    """Grava GenerationResult em cache para uso futuro."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / cache_key(result.theme, direct, assoc, relations)
    path.write_text(
        json.dumps(result_to_dict(result), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _dict_to_result(data: Dict[str, Any]) -> GenerationResult:
    """Reconstrói um GenerationResult a partir do dict JSON (schema result_to_dict)."""
    meta = data.get("metadata", {})
    theme = meta.get("theme", data.get("theme", ""))
    wikidata_class = meta.get("wikidata_class", "").removeprefix("wd:")
    warnings: List[str] = meta.get("warnings", [])
    pool: List[WordEntry] = []
    for e in data.get("word_pool", []):
        freq = e.get("frequency", {})
        pool.append(
            WordEntry(
                word=e["word"],
                display=e["display"],
                length=e["length"],
                frequency={"pt_pt": freq.get("pt_pt"), "pt_br": freq.get("pt_br")},
                difficulty=e["difficulty"],
                variant_alert=e.get("variant_alert"),
                tags=e.get("tags", []),
                semantic_relations=e.get("semantic_relations", []),
                is_direct=e.get("type", "associated") == "direct",
            )
        )
    return GenerationResult(
        theme=theme,
        wikidata_class=wikidata_class,
        word_pool=pool,
        warnings=warnings,
    )


def ask_int(prompt: str, maximum: int) -> int:
    while True:
        raw = input(prompt).strip()
        try:
            value = int(raw)
        except ValueError:
            print("Introduza um número inteiro válido.")
            continue
        if value < 0:
            print("O número não pode ser negativo.")
            continue
        if value > maximum:
            print(f"Valor acima do limite; será usado {maximum}.")
            return maximum
        return value


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Gera word pools temáticas para jogos Word Circle.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exemplos:\n"
            "  %(prog)s --theme ANIMAIS --direct 100 --associated 20\n"
            "  %(prog)s --theme 'Ferramentas de carpinteiro' --suggest-seeds --ai-key sk-or-...\n"
            "  %(prog)s --qid Q39546 --direct 30 --associated 10\n"
        ),
    )
    parser.add_argument("--theme", help="Tema (ex: ANIMAIS, PROFISSOES, CARROS, ou texto livre).")
    parser.add_argument("--qid", help="QID Wikidata directo (ex: Q39546). Salta resolução automática.")
    parser.add_argument("--direct", type=int, help=f"Nº de palavras diretas (máx {MAX_DIRECT}).")
    parser.add_argument("--associated", type=int, help=f"Nº de palavras associadas (máx {MAX_ASSOCIATED}).")
    parser.add_argument("--output", default="pool_palavras.json", help="Ficheiro JSON de saída.")
    parser.add_argument("--relations", action="store_true", help="Buscar relações semânticas por palavra (mais lento).")
    parser.add_argument("--print", action="store_true", dest="print_output", help="Imprime o JSON no terminal.")
    parser.add_argument(
        "--no-cache",
        action="store_true",
        dest="no_cache",
        help=f"Ignora cache e força nova geração (cache em ~/.cache/word_pools/, TTL {CACHE_TTL_DAYS}d).",
    )
    parser.add_argument(
        "--suggest-seeds",
        action="store_true",
        dest="suggest_seeds",
        help="Sugere seeds via IA sem gerar pool. Requer --ai-key ou OPENROUTER_API_KEY.",
    )
    parser.add_argument(
        "--save-seeds",
        action="store_true",
        dest="save_seeds",
        help="Com --suggest-seeds: valida seeds com Zipf e grava as aprovadas no themes.json.",
    )
    parser.add_argument(
        "--ai-key",
        dest="ai_key",
        default=os.environ.get("OPENROUTER_API_KEY"),
        help="Chave API OpenRouter (ou define OPENROUTER_API_KEY env var).",
    )
    return parser.parse_args(argv)


def _validate_seeds_zipf(words: List[str]) -> Tuple[List[str], List[str]]:
    """Separa seeds em aprovadas (Zipf >= 1.5 em PT ou PT-BR) e rejeitadas."""
    approved, rejected = [], []
    for w in words:
        display = w.capitalize()
        zpt = get_zipf(display, "pt") or get_zipf(w, "pt") or 0.0
        zbr = get_zipf(display, "pt-BR") or get_zipf(w, "pt-BR") or 0.0
        if max(zpt, zbr) >= 1.5 and not is_english_word(display):
            approved.append(w)
        else:
            rejected.append(w)
    return approved, rejected


def _save_seeds_to_themes(qid: str, theme_name: str, direct: List[str], assoc: List[str]) -> None:
    """Grava seeds aprovadas no themes.json, sem sobrescrever as existentes."""
    themes_path = _find_themes_file()
    if not themes_path:
        print("Erro: themes.json não encontrado — não foi possível gravar seeds.", file=sys.stderr)
        return
    with open(themes_path, encoding="utf-8") as f:
        data = json.load(f)

    existing_direct = data.get("seed_words", {}).get(qid, [])
    merged_direct = list(dict.fromkeys(existing_direct + direct))
    data.setdefault("seed_words", {})[qid] = merged_direct

    existing_assoc = data.get("seed_assoc_words", {}).get(qid, [])
    merged_assoc = list(dict.fromkeys(existing_assoc + assoc))
    data.setdefault("seed_assoc_words", {})[qid] = merged_assoc

    data.setdefault("_theme_names", {})[qid] = theme_name.upper()

    with open(themes_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(
        f"[themes.json] Seeds gravadas para {qid} ({theme_name.upper()}): "
        f"{len(merged_direct)} directas, {len(merged_assoc)} associadas."
    )
    # Recarregar dicts globais para que esta sessão já use as seeds novas
    global THEME_SEED_WORDS, THEME_SEED_ASSOC_WORDS
    THEME_SEED_WORDS[qid] = merged_direct
    THEME_SEED_ASSOC_WORDS[qid] = merged_assoc


def _run_suggest_seeds(theme: str, qid: str, api_key: str, save: bool = False) -> int:
    """Modo --suggest-seeds: gera seeds via IA, valida com Zipf e grava opcionalmente."""
    print(f"\n[IA] A gerar seeds para '{theme}' (QID: {qid})...")
    direct_seeds, assoc_seeds = suggest_seeds_via_ai(theme, api_key, n_direct=40)

    if not direct_seeds and not assoc_seeds:
        print("Erro: nenhum provider de IA devolveu resultados. Verifica as chaves API.", file=sys.stderr)
        return 1

    direct_ok, direct_rej = _validate_seeds_zipf(direct_seeds)
    assoc_ok,  assoc_rej  = _validate_seeds_zipf(assoc_seeds)

    sep = "=" * 60
    print(f"\n{sep}")
    print(f"SEEDS DIRECTAS — {len(direct_ok)} aprovadas, {len(direct_rej)} rejeitadas (Zipf < 1.5)")
    print(sep)
    print("  ✓ " + ", ".join(direct_ok))
    if direct_rej:
        print("  ✗ " + ", ".join(direct_rej))

    print(f"\n{sep}")
    print(f"SEEDS ASSOCIADAS — {len(assoc_ok)} aprovadas, {len(assoc_rej)} rejeitadas")
    print(sep)
    print("  ✓ " + ", ".join(assoc_ok))
    if assoc_rej:
        print("  ✗ " + ", ".join(assoc_rej))

    if save:
        _save_seeds_to_themes(qid, theme, direct_ok, assoc_ok)
    else:
        print(f"\nDica: adiciona --save-seeds para gravar automaticamente no themes.json.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    global _forced_qid, _forced_ai_key
    args = parse_args(argv)

    if args.ai_key:
        _forced_ai_key = args.ai_key

    # --qid directo salta resolução automática
    if args.qid:
        _forced_qid = args.qid.strip().upper()
        if not re.match(r"^Q\d+$", _forced_qid):
            print(f"Erro: QID inválido '{_forced_qid}'. Exemplo: Q39546", file=sys.stderr)
            return 2

    theme = args.theme or (args.qid if args.qid else None) or input("Tema: ").strip()
    if not theme:
        print("Erro: tema vazio.", file=sys.stderr)
        return 2

    # --- Modo --suggest-seeds: apenas sugere, não gera pool ---
    if args.suggest_seeds:
        api_key = args.ai_key
        if not api_key:
            print(
                "Erro: --suggest-seeds requer --ai-key ou variável OPENROUTER_API_KEY.",
                file=sys.stderr,
            )
            return 2
        # Resolver QID de forma não-interactiva para --suggest-seeds
        client = WikidataClient()
        try:
            qid, _ = resolve_class_qid(theme, client, interactive=False)
        except ValueError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1
        return _run_suggest_seeds(theme, qid, api_key, save=args.save_seeds)

    # --- Modo normal ---
    direct_count = args.direct if args.direct is not None else ask_int("Número de palavras diretas: ", MAX_DIRECT)
    associated_count = args.associated if args.associated is not None else ask_int("Número de palavras associadas: ", MAX_ASSOCIATED)

    # --- Sugestão de seeds automática para temas sem curadoria ---
    # Determinar o QID que será usado sem correr resolução dupla.
    if _forced_qid:
        resolved_qid = _forced_qid
    else:
        client_for_qid = WikidataClient()
        try:
            resolved_qid, _ = resolve_class_qid(theme, client_for_qid, interactive=True)
            _forced_qid = resolved_qid  # reutilizar em generate_word_pool
        except ValueError as exc:
            print(f"Erro ao resolver QID: {exc}", file=sys.stderr)
            return 1

    seeds_just_saved = False
    has_seeds = bool(THEME_SEED_WORDS.get(resolved_qid))
    if not has_seeds and args.ai_key:
        print(f"\nO tema '{theme}' não tem seeds curadas.")
        answer = input("Gerar seeds via IA e gravar no themes.json? [S/n] ").strip().lower()
        if answer in ("", "s", "sim", "y", "yes"):
            print("[IA] A gerar seeds...")
            direct_seeds, assoc_seeds = suggest_seeds_via_ai(theme, args.ai_key, n_direct=40)
            direct_ok, direct_rej = _validate_seeds_zipf(direct_seeds)
            assoc_ok,  assoc_rej  = _validate_seeds_zipf(assoc_seeds)
            print(f"  ✓ {len(direct_ok)} directas aprovadas" +
                  (f", ✗ {len(direct_rej)} rejeitadas" if direct_rej else ""))
            print(f"  ✓ {len(assoc_ok)} associadas aprovadas" +
                  (f", ✗ {len(assoc_rej)} rejeitadas" if assoc_rej else ""))
            if direct_ok or assoc_ok:
                _save_seeds_to_themes(resolved_qid, theme, direct_ok, assoc_ok)
                seeds_just_saved = True
            print()

    use_cache = not args.no_cache and not seeds_just_saved
    result = None
    from_cache = False
    if use_cache:
        result = load_from_cache(theme, direct_count, associated_count, args.relations)
        if result is not None:
            from_cache = True
            print(f"[cache] Pool carregada de ~/.cache/word_pools/{cache_key(theme, direct_count, associated_count, args.relations)}")

    if result is None:
        try:
            result = generate_word_pool(theme, direct_count, associated_count, fetch_relations=args.relations)
        except Exception as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 1
        if use_cache:
            save_to_cache(result, direct_count, associated_count, args.relations)

    json_text = write_json(result, args.output)
    if args.print_output:
        print(json_text)

    direct_entries = [e for e in result.word_pool if e.is_direct]
    assoc_entries = [e for e in result.word_pool if not e.is_direct]
    print(f"Classe Wikidata: wd:{result.wikidata_class}")
    print(f"Palavras diretas: {len(direct_entries)}")
    print(f"Palavras associadas: {len(assoc_entries)}")
    print(f"JSON gravado em: {args.output}")
    for warning in result.warnings:
        print(f"AVISO: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
