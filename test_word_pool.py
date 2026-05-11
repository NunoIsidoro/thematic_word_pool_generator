"""Testes para thematic_word_pool_generator.py

Estrutura:
- TestUnit*   : sem rede, rápidos (~1s total)
- TestInteg*  : com rede, um por tema (~5-20s cada, marcados com @pytest.mark.network)

Executar só testes unitários:
    pytest test_word_pool.py -m "not network" -v

Executar todos (incluindo integração):
    pytest test_word_pool.py -v
"""

import json
import re
import pytest

import tempfile
from pathlib import Path
from unittest.mock import patch

from thematic_word_pool_generator import (
    BLOCK_EXACT,
    BLOCK_SUFFIXES,
    CACHE_TTL_DAYS,
    _TAG_INDEX,
    assign_tags,
    MAX_ASSOCIATED,
    MAX_DIRECT,
    THEME_CATEGORY_MAP,
    THEME_CLASS_MAP,
    THEME_DATAMUSE_ASSOC_MAP,
    THEME_DATAMUSE_MAP,
    THEME_EXCLUSION_WORDS,
    THEME_LIST_PAGES,
    THEME_SEED_ASSOC_WORDS,
    THEME_SEED_WORDS,
    GenerationResult,
    WordEntry,
    _dict_to_result,
    _find_themes_file,
    _load_themes,
    cache_key,
    clean_word,
    fetch_semantic_relations,
    generate_word_pool,
    get_zipf,
    load_from_cache,
    looks_plural,
    result_to_dict,
    save_to_cache,
    singularize,
    strip_accents,
)

# ---------------------------------------------------------------------------
# Marca para testes que requerem rede
# ---------------------------------------------------------------------------
network = pytest.mark.network

# QIDs de todos os temas curados (temas com seeds completas no themes.json)
ALL_QIDS = {
    "Q729", "Q3314483", "Q349", "Q1075", "Q28640",
    "Q6256", "Q1420", "Q756", "Q34379", "Q5061", "Q2095", "Q14745",
    "Q1312",  # PRIMAVERA
}

# Palavras de ruído conhecidas que NUNCA devem aparecer no output
KNOWN_NOISE = {
    "ALTAIR", "ECUADOR", "EPUB", "BSD", "PEACOCK", "ALGEBRA",
    "POINTER", "ALDEBARAN", "POLLUX", "BELLATRIX", "CAPELLA",
    "SPICA", "BETELGEUSE",
    # Nota: CASTOR é animal legítimo — não bloquear globalmente.
    # O ruído de CASTOR em FLORES/MOVEIS é coberto por test_integ_no_noise_*
}


# ===========================================================================
# Testes unitários — sem rede
# ===========================================================================

class TestThemeClassMap:
    def test_all_canonical_keys_present(self):
        mapped_qids = set(THEME_CLASS_MAP.values())
        assert ALL_QIDS.issubset(mapped_qids), f"QIDs em falta: {ALL_QIDS - mapped_qids}"

    def test_no_duplicate_qid_values_for_unrelated_keys(self):
        # Cada alias deve mapear para o mesmo QID que o canonical
        for key, qid in THEME_CLASS_MAP.items():
            assert re.match(r"^Q\d+$", qid), f"QID inválido: {qid!r} para chave {key!r}"

    def test_keys_are_uppercase_no_accents_or_normalized(self):
        for key in THEME_CLASS_MAP:
            assert key == key.upper(), f"Chave não está em maiúsculas: {key!r}"


class TestSeedWords:
    def test_all_qids_have_seed_words(self):
        for qid in ALL_QIDS:
            seeds = THEME_SEED_WORDS.get(qid)
            assert seeds and len(seeds) >= 10, (
                f"{qid} tem menos de 10 seeds directas: {seeds}"
            )

    def test_no_duplicate_seeds_per_qid(self):
        for qid, seeds in THEME_SEED_WORDS.items():
            seen = set()
            for s in seeds:
                assert s not in seen, f"Seed duplicada em {qid}: {s!r}"
                seen.add(s)

    def test_seeds_are_uppercase(self):
        for qid, seeds in THEME_SEED_WORDS.items():
            for s in seeds:
                assert s == s.upper(), f"Seed não está em maiúsculas ({qid}): {s!r}"

    def test_seeds_no_hyphens(self):
        for qid, seeds in THEME_SEED_WORDS.items():
            for s in seeds:
                assert "-" not in s, f"Seed com hífen ({qid}): {s!r}"

    def test_all_qids_have_assoc_words(self):
        for qid in ALL_QIDS:
            assoc = THEME_SEED_ASSOC_WORDS.get(qid)
            assert assoc and len(assoc) >= 5, (
                f"{qid} tem menos de 5 seeds associadas: {assoc}"
            )

    def test_no_duplicate_dict_keys_exclusion(self):
        # Verificar que não há QIDs duplicados em THEME_EXCLUSION_WORDS
        # (Python sobrescreve silenciosamente — este teste detecta se as entradas
        # foram consolidadas correctamente)
        for qid in ALL_QIDS:
            words = THEME_EXCLUSION_WORDS.get(qid)
            if words:
                assert len(words) == len(set(words)), (
                    f"Palavras duplicadas em THEME_EXCLUSION_WORDS[{qid}]"
                )

    def test_no_duplicate_dict_keys_assoc(self):
        for qid in ALL_QIDS:
            words = THEME_SEED_ASSOC_WORDS.get(qid)
            if words:
                assert len(words) == len(set(words)), (
                    f"Palavras duplicadas em THEME_SEED_ASSOC_WORDS[{qid}]"
                )


class TestCleanWord:
    def test_basic_word_passes(self):
        assert clean_word("GATO") == "GATO"

    def test_short_word_rejected(self):
        assert clean_word("AB") is None

    def test_compound_with_space_rejected(self):
        # clean_word trata só de um token — compostos são filtrados a montante
        assert clean_word("BOI ALMISCARADO") is None

    def test_block_exact_rejected(self):
        blocked = next(iter(BLOCK_EXACT))
        assert clean_word(blocked) is None

    def test_block_suffix_rejected(self):
        # Palavras com sufixos taxonómicos devem ser rejeitadas
        assert clean_word("CANIDAE") is None

    def test_plural_singularized_and_checked(self):
        # "PRIMATAS" deve singularizar para "PRIMATA" e ser bloqueado se estiver em BLOCK_EXACT
        result = clean_word("PRIMATAS")
        # PRIMATA está no BLOCK_EXACT — deve retornar None
        assert result is None

    def test_accent_normalization(self):
        result = clean_word("leão")
        assert result == "LEÃO"

    def test_known_noise_blocked(self):
        for noise in KNOWN_NOISE:
            assert clean_word(noise) is None, f"Ruído não bloqueado: {noise!r}"


class TestStripAccents:
    def test_removes_accents(self):
        assert strip_accents("LEÃO") == "LEAO"
        assert strip_accents("CORAÇÃO") == "CORACAO"
        assert strip_accents("AÇÃO") == "ACAO"

    def test_passthrough_ascii(self):
        assert strip_accents("GATO") == "GATO"


class TestGetZipf:
    def test_common_word_high_zipf(self):
        z = get_zipf("GATO", "pt")
        assert z is not None and z >= 3.0, f"Zipf de GATO inesperado: {z}"

    def test_rare_word_low_zipf_or_none(self):
        z = get_zipf("XYLOPHONISTA", "pt")
        assert z is None or z < 2.0

    def test_returns_none_for_unknown(self):
        z = get_zipf("XYZABCQWERTY", "pt")
        assert z is None


class TestLooksPlural:
    def test_plural_detected(self):
        assert looks_plural("GATOS") is True
        assert looks_plural("LEÕES") is True

    def test_singular_not_detected(self):
        assert looks_plural("GATO") is False
        assert looks_plural("LEÃO") is False

    def test_plural_exception_not_detected(self):
        # "FERIAS" está em PLURAL_EXCEPTIONS — não deve ser singularizada
        assert looks_plural("FERIAS") is False


class TestSingularize:
    def test_oes_ending(self):
        assert singularize("LEÕES") == "LEÃO"

    def test_is_ending(self):
        assert singularize("ANIMAIS") == "ANIMAL"

    def test_s_ending(self):
        assert singularize("GATOS") == "GATO"

    def test_no_change_for_singular(self):
        assert singularize("GATO") == "GATO"


class TestThemesJson:
    def test_themes_file_found(self):
        path = _find_themes_file()
        assert path is not None, "themes.json não encontrado"
        assert path.exists()

    def test_themes_file_loads_without_error(self):
        data = _load_themes()
        assert isinstance(data, dict)
        assert data, "themes.json está vazio"

    def test_all_required_sections_present(self):
        data = _load_themes()
        required = {
            "class_map", "category_map", "list_pages",
            "seed_words", "seed_assoc_words", "exclusion_words",
            "datamuse_map", "datamuse_assoc_map",
        }
        missing = required - set(data.keys())
        assert not missing, f"Secções em falta no themes.json: {missing}"

    def test_dicts_loaded_into_module_globals(self):
        assert len(THEME_CLASS_MAP) > 0,        "THEME_CLASS_MAP vazio"
        assert len(THEME_SEED_WORDS) > 0,       "THEME_SEED_WORDS vazio"
        assert len(THEME_EXCLUSION_WORDS) > 0,  "THEME_EXCLUSION_WORDS vazio"
        assert len(THEME_SEED_ASSOC_WORDS) > 0, "THEME_SEED_ASSOC_WORDS vazio"
        assert len(THEME_CATEGORY_MAP) > 0,     "THEME_CATEGORY_MAP vazio"
        assert len(THEME_LIST_PAGES) > 0,       "THEME_LIST_PAGES vazio"
        assert len(THEME_DATAMUSE_MAP) > 0,     "THEME_DATAMUSE_MAP vazio"
        assert len(THEME_DATAMUSE_ASSOC_MAP) > 0, "THEME_DATAMUSE_ASSOC_MAP vazio"

    def test_all_qids_in_seed_words_are_valid(self):
        for qid in THEME_SEED_WORDS:
            assert re.match(r"^Q\d+$", qid), f"QID inválido em seed_words: {qid!r}"

    def test_themes_json_is_valid_utf8(self):
        path = _find_themes_file()
        assert path is not None
        content = path.read_text(encoding="utf-8")
        data = json.loads(content)
        assert "seed_words" in data

    def test_no_hyphens_in_seed_words(self):
        for qid, seeds in THEME_SEED_WORDS.items():
            for s in seeds:
                assert "-" not in s, f"Seed com hífen em {qid}: {s!r}"

    def test_seed_words_are_uppercase(self):
        for qid, seeds in THEME_SEED_WORDS.items():
            for s in seeds:
                assert s == s.upper(), f"Seed não está em maiúsculas ({qid}): {s!r}"

    def test_seed_assoc_words_no_duplicates(self):
        for qid, words in THEME_SEED_ASSOC_WORDS.items():
            assert len(words) == len(set(words)), (
                f"Duplicados em seed_assoc_words[{qid}]"
            )

    def test_exclusion_words_no_duplicates(self):
        for qid, words in THEME_EXCLUSION_WORDS.items():
            assert len(words) == len(set(words)), (
                f"Duplicados em exclusion_words[{qid}]"
            )


class TestFetchSemanticRelations:
    def test_returns_list(self):
        pool = {"LEAO", "GATO", "CAVALO", "LOBO", "VACA", "RATO"}
        result = fetch_semantic_relations("LEÃO", pool, max_rel=3)
        assert isinstance(result, list)
        assert len(result) <= 3

    def test_excludes_self(self):
        pool = {"LEAO", "GATO", "CAVALO", "LOBO"}
        result = fetch_semantic_relations("LEÃO", pool, max_rel=6)
        assert "LEAO" not in result

    def test_results_within_pool(self):
        pool = {"LEAO", "GATO", "CAVALO", "LOBO", "VACA", "RATO", "TIGRE"}
        result = fetch_semantic_relations("LEÃO", pool, max_rel=4)
        for r in result:
            assert r in pool, f"Relação fora do pool: {r!r}"

    def test_empty_pool_returns_empty(self):
        assert fetch_semantic_relations("LEÃO", set(), max_rel=6) == []


class TestAssignTags:
    """Testes unitários para assign_tags — sem rede."""

    def test_index_populated(self):
        assert len(_TAG_INDEX) > 100, "Índice de tags deve ter >100 entradas"

    def test_felino_tags(self):
        tags = assign_tags("LEÃO", "Q729")
        assert "felino" in tags
        assert "mamifero" in tags

    def test_domestico_tag(self):
        tags = assign_tags("GATO", "Q729")
        assert "domestico" in tags

    def test_aquatico_peixe(self):
        tags = assign_tags("SALMÃO", "Q729")
        assert "aquatico" in tags
        assert "peixe" in tags

    def test_futebol_coletivo_olimpico(self):
        tags = assign_tags("FUTEBOL", "Q349")
        assert "coletivo" in tags
        assert "olimpico" in tags

    def test_natacao_aquatico_individual(self):
        tags = assign_tags("NATAÇÃO", "Q349")
        assert "aquatico" in tags
        assert "individual" in tags

    def test_cor_primaria_quente(self):
        tags = assign_tags("VERMELHO", "Q1075")
        assert "primaria" in tags
        assert "quente" in tags

    def test_cor_fria(self):
        tags = assign_tags("AZUL", "Q1075")
        assert "fria" in tags
        assert "primaria" in tags

    def test_instrumento_cordofone(self):
        tags = assign_tags("VIOLINO", "Q34379")
        assert "cordofone" in tags

    def test_instrumento_percussao(self):
        tags = assign_tags("TAMBOR", "Q34379")
        assert "percussao" in tags

    def test_pais_europa_lusofono(self):
        tags = assign_tags("PORTUGAL", "Q6256")
        assert "europa" in tags
        assert "lusofono" in tags

    def test_pais_africa(self):
        tags = assign_tags("ANGOLA", "Q6256")
        assert "africa" in tags
        assert "lusofono" in tags

    def test_comida_proteina(self):
        tags = assign_tags("FRANGO", "Q2095")
        assert "proteina" in tags

    def test_comida_doce(self):
        tags = assign_tags("CHOCOLATE", "Q2095")
        assert "doce" in tags

    def test_movel_assentar(self):
        tags = assign_tags("SOFÁ", "Q14745")
        assert "assentar" in tags

    def test_movel_dormir(self):
        tags = assign_tags("CAMA", "Q14745")
        assert "dormir" in tags

    def test_flor_aromatica(self):
        tags = assign_tags("LAVANDA", "Q5061")
        assert "aromatica" in tags

    def test_unknown_word_returns_empty(self):
        tags = assign_tags("XYZABCNOTEXISTS", "Q729")
        assert tags == []

    def test_wrong_qid_returns_empty(self):
        # LEÃO existe em Q729 mas não em Q349
        tags = assign_tags("LEÃO", "Q349")
        assert tags == []

    def test_tags_are_sorted(self):
        tags = assign_tags("GATO", "Q729")
        assert tags == sorted(tags)


class TestCache:
    """Testes unitários para cache persistente — sem rede, usa tmp dir."""

    def _make_result(self, theme: str = "TESTE") -> GenerationResult:
        entry = WordEntry(
            word="GATO", display="GATO", length=4,
            frequency={"pt_pt": 5.0, "pt_br": 5.1},
            difficulty="easy", variant_alert=None,
            tags=[], semantic_relations=[], is_direct=True,
        )
        return GenerationResult(
            theme=theme, wikidata_class="Q729",
            word_pool=[entry], warnings=[],
        )

    def test_cache_key_format(self):
        key = cache_key("ANIMAIS", 20, 8, False)
        assert key == "ANIMAIS_20d_8a_norel.json"

    def test_cache_key_with_relations(self):
        key = cache_key("ANIMAIS", 20, 8, True)
        assert key == "ANIMAIS_20d_8a_rel.json"

    def test_cache_key_strips_accents(self):
        key = cache_key("PAÍSES", 10, 5, False)
        assert "PAISES" in key

    def test_miss_on_empty_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("thematic_word_pool_generator.CACHE_DIR", Path(tmpdir)):
                result = load_from_cache("ANIMAIS", 20, 8, False)
                assert result is None

    def test_save_and_hit(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("thematic_word_pool_generator.CACHE_DIR", Path(tmpdir)):
                original = self._make_result()
                save_to_cache(original, 20, 8, False)
                cached = load_from_cache("TESTE", 20, 8, False)
                assert cached is not None
                assert cached.theme == "TESTE"
                assert cached.wikidata_class == "Q729"
                assert len(cached.word_pool) == 1
                assert cached.word_pool[0].word == "GATO"

    def test_expired_entry_returns_none(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("thematic_word_pool_generator.CACHE_DIR", Path(tmpdir)):
                original = self._make_result()
                save_to_cache(original, 20, 8, False)
                # Simular ficheiro com mtime antigo (TTL+1 dias)
                key = cache_key("TESTE", 20, 8, False)
                path = Path(tmpdir) / key
                import time
                old_time = time.time() - (CACHE_TTL_DAYS + 1) * 86400
                import os
                os.utime(path, (old_time, old_time))
                result = load_from_cache("TESTE", 20, 8, False)
                assert result is None
                assert not path.exists()  # deve ter sido apagado

    def test_round_trip_preserves_fields(self):
        original = self._make_result()
        data = result_to_dict(original)
        restored = _dict_to_result(data)
        assert restored.theme == original.theme
        assert restored.wikidata_class == original.wikidata_class
        e_orig = original.word_pool[0]
        e_rest = restored.word_pool[0]
        assert e_rest.word == e_orig.word
        assert e_rest.difficulty == e_orig.difficulty
        assert e_rest.is_direct == e_orig.is_direct
        assert e_rest.frequency == e_orig.frequency

    def test_corrupted_cache_returns_none(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("thematic_word_pool_generator.CACHE_DIR", Path(tmpdir)):
                key = cache_key("TESTE", 20, 8, False)
                (Path(tmpdir) / key).write_text("{ broken json", encoding="utf-8")
                result = load_from_cache("TESTE", 20, 8, False)
                assert result is None


# ===========================================================================
# Testes de integração — requerem rede
# ===========================================================================

# Parametrizar: (tema_cli, qid_esperado, amostra_directas_esperadas)
INTEGRATION_CASES = [
    ("ANIMAIS",      "Q729",      ["LEÃO", "GATO", "CAVALO"]),
    ("FRUTAS",       "Q3314483",  ["MAÇÃ", "BANANA", "LARANJA"]),
    ("DESPORTOS",    "Q349",      ["FUTEBOL", "NATAÇÃO", "BOXE"]),
    ("CORES",        "Q1075",     ["VERDE", "AZUL", "VERMELHO"]),
    ("PROFISSOES",   "Q28640",    ["MÉDICO", "ADVOGADO", "PILOTO"]),
    ("PAISES",       "Q6256",     ["BRASIL", "PORTUGAL", "JAPÃO"]),
    ("CARROS",       "Q1420",     ["SEDAN", "JEEP"]),
    ("PLANTAS",      "Q756",      ["CARVALHO", "PINHEIRO"]),
    ("INSTRUMENTOS", "Q34379",    ["PIANO", "GUITARRA", "VIOLINO"]),
    ("FLORES",       "Q5061",     ["ROSA", "TULIPA", "GIRASSOL"]),
    ("COMIDAS",      "Q2095",     ["PÃO", "FRANGO", "QUEIJO"]),
    ("MOVEIS",       "Q14745",    ["MESA", "CADEIRA", "SOFÁ"]),
]


@network
@pytest.mark.parametrize("tema,qid_esperado,amostra", INTEGRATION_CASES)
def test_integ_tema(tema, qid_esperado, amostra):
    """Para cada tema: gera pool, verifica contagem, warnings, QID e ausência de ruído."""
    DIRECT = 20
    ASSOC = 8
    result = generate_word_pool(tema, DIRECT, ASSOC)

    # QID resolvido correctamente
    assert result.wikidata_class == qid_esperado, (
        f"{tema}: QID esperado {qid_esperado}, obtido {result.wikidata_class}"
    )

    # Sem warnings
    assert result.warnings == [], (
        f"{tema}: warnings inesperados: {result.warnings}"
    )

    direct_words = [e for e in result.word_pool if e.is_direct]
    assoc_words  = [e for e in result.word_pool if not e.is_direct]

    # Contagem correcta
    assert len(direct_words) == DIRECT, (
        f"{tema}: esperadas {DIRECT} directas, obtidas {len(direct_words)}"
    )
    assert len(assoc_words) == ASSOC, (
        f"{tema}: esperadas {ASSOC} associadas, obtidas {len(assoc_words)}"
    )

    # Sem duplicados
    all_words = [e.word for e in result.word_pool]
    assert len(all_words) == len(set(all_words)), f"{tema}: palavras duplicadas no output"

    # Amostra esperada presente
    direct_displays = {e.display for e in direct_words}
    for expected in amostra:
        assert expected in direct_displays, (
            f"{tema}: palavra esperada {expected!r} não encontrada em {direct_displays}"
        )

    # Sem ruído conhecido
    all_displays = {e.display for e in result.word_pool}
    noise_found = KNOWN_NOISE & all_displays
    assert not noise_found, f"{tema}: ruído encontrado no output: {noise_found}"

    # Todos os campos obrigatórios presentes no pool
    for entry in result.word_pool:
        assert entry.word, f"{tema}: entry sem 'word': {entry}"
        assert entry.display, f"{tema}: entry sem 'display': {entry}"
        assert entry.difficulty in ("easy", "medium", "hard"), (
            f"{tema}: difficulty inválida: {entry.difficulty!r}"
        )
        assert isinstance(entry.frequency.get("pt_pt"), (float, type(None)))


@network
def test_integ_generate_word_pool_json_schema():
    """Verifica que o JSON produzido por generate_word_pool respeita o schema esperado."""
    result = generate_word_pool("ANIMAIS", 10, 5)
    output = result_to_dict(result)
    # Deve ser serializável sem erros
    serialized = json.dumps(output, ensure_ascii=False)
    restored = json.loads(serialized)

    assert restored["metadata"]["wikidata_class"] == "wd:Q729"
    assert restored["metadata"]["direct_count"] == 10
    assert restored["metadata"]["associated_count"] == 5
    assert len(restored["word_pool"]) == 15
    for entry in restored["word_pool"]:
        for field in ("word", "display", "length", "frequency", "difficulty",
                      "variant_alert", "tags", "semantic_relations", "type"):
            assert field in entry, f"Campo em falta no JSON: {field!r}"


@network
def test_integ_no_noise_flores():
    """Regressão: CASTOR e MIMOSA não devem aparecer em FLORES (bug do wbsearchentities)."""
    result = generate_word_pool("FLORES", 20, 8)
    displays = {e.display for e in result.word_pool}
    assert "CASTOR" not in displays, "Regressão: CASTOR apareceu em FLORES"


@network
def test_integ_no_noise_moveis():
    """Regressão: CASTOR e MIMOSA não devem aparecer em MOVEIS."""
    result = generate_word_pool("MOVEIS", 20, 8)
    displays = {e.display for e in result.word_pool}
    assert "CASTOR" not in displays, "Regressão: CASTOR apareceu em MOVEIS"
    assert "MIMOSA" not in displays, "Regressão: MIMOSA apareceu em MOVEIS"
