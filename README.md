# Word Pool Generator

Ferramenta CLI em Python 3.10+ para gerar pools de palavras temáticas estruturadas para jogos **Word Circle**. Suporta temas predefinidos e temas de nicho livres com resolução automática via Wikidata e sugestão de seeds por IA (OpenRouter).

## Instalação

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Configuração de chaves API (opcional)

As chaves só são necessárias para a funcionalidade de sugestão de seeds via IA (`--suggest-seeds`). A geração de pools **não requer** chaves.

```bash
cp .env.example .env
# Editar .env e preencher OPENROUTER_API_KEY e/ou GEMINI_API_KEY
```

Obtém uma chave gratuita em [openrouter.ai](https://openrouter.ai) (tier gratuito suficiente).

## Uso rápido

```bash
# Temas predefinidos
python thematic_word_pool_generator.py --theme ANIMAIS --direct 100 --associated 20 --output output/animais.json

# Tema livre com selecção interactiva de QID Wikidata
python thematic_word_pool_generator.py --theme "Instrumentos musicais" --direct 30 --associated 10

# QID Wikidata directo (sem resolução automática)
python thematic_word_pool_generator.py --qid Q39546 --direct 20 --associated 8

# Sugestão de seeds via IA para um tema de nicho (não gera pool)
python thematic_word_pool_generator.py \
  --theme "Ferramentas de carpinteiro" \
  --suggest-seeds \
  --ai-key sk-or-...

# Forçar regeneração (ignorar cache)
python thematic_word_pool_generator.py --theme ANIMAIS --direct 100 --associated 20 --no-cache

# Com relações semânticas por palavra
python thematic_word_pool_generator.py --theme FLORES --direct 30 --associated 8 --relations

# Interactivo (sem argumentos)
python thematic_word_pool_generator.py
```

## Argumentos

| Argumento | Descrição | Padrão |
|---|---|---|
| `--theme` | Tema (predefinido ou texto livre) | prompt interactivo |
| `--qid` | QID Wikidata directo (ex: `Q39546`) — salta resolução | — |
| `--direct` | Nº palavras directas (máx 5000) | prompt interactivo |
| `--associated` | Nº palavras associadas (máx 2000) | prompt interactivo |
| `--output` | Ficheiro JSON de saída | `pool_palavras.json` |
| `--print` | Imprimir JSON no terminal | false |
| `--relations` | Relações semânticas por palavra via Zipf (mais lento) | false |
| `--no-cache` | Ignorar cache e forçar nova geração (cache em `~/.cache/word_pools/`, TTL 7 dias) | false |
| `--suggest-seeds` | Sugerir seeds via IA sem gerar pool | false |
| `--save-seeds` | Com `--suggest-seeds`: valida com Zipf e grava aprovadas no `themes.json` | false |
| `--ai-key` | Chave API OpenRouter (ou `OPENROUTER_API_KEY` env var) | — |

## Temas predefinidos

| Tema | QID | Exemplos directos |
|---|---|---|
| ANIMAIS | Q729 | LEÃO, GATO, COBRA, CARANGUEJO, CAPIVARA |
| FRUTAS | Q3314483 | MAÇÃ, BANANA, MANGA, MARACUJÁ, FRAMBOESA |
| DESPORTOS | Q349 | FUTEBOL, NATAÇÃO, BOXE, ESGRIMA, SQUASH |
| CORES | Q1075 | VERDE, AZUL, VERMELHO, ÍNDIGO, MAGENTA |
| PROFISSOES | Q28640 | MÉDICO, JUIZ, PILOTO, PSICÓLOGO, VETERINÁRIO |
| PAISES | Q6256 | BRASIL, PORTUGAL, JAPÃO, ANGOLA, QUÉNIA |
| CARROS | Q1420 | SEDAN, JEEP, CARRINHA, COUPÉ |
| PLANTAS | Q756 | ROSA, CARVALHO, GIRASSOL, ORQUÍDEA |
| INSTRUMENTOS | Q34379 | PIANO, GUITARRA, VIOLINO, SAXOFONE, FLAUTA |
| FLORES | Q5061 | ROSA, TULIPA, GIRASSOL, ORQUÍDEA, JASMIM |
| COMIDAS | Q2095 | PÃO, FRANGO, QUEIJO, CHOCOLATE, SOPA |
| MOVEIS | Q14745 | MESA, CADEIRA, SOFÁ, CAMA, ARMÁRIO |

Para temas fora desta lista, a ferramenta apresenta candidatos Wikidata para selecção interactiva.

## Resolução de temas livres

Quando o tema não está no mapa predefinido, o script busca os top-5 candidatos Wikidata e pede ao utilizador para escolher:

```
Tema 'Instrumentos musicais' não está no mapa. Candidatos Wikidata:
  [1] Q34379 — instrumento musical — objeto utilizado para produzir música
  [2] Q105989 — instrumento de sopro — ...
  [3] Q33999 — instrumento de corda — ...
  [Q] Introduzir QID manualmente
Escolhe [1-5 ou Q]:
```

Em modo não-interactivo (ex: `--suggest-seeds`), selecciona automaticamente o primeiro candidato.
Se tiveres `OPENROUTER_API_KEY` ou `GEMINI_API_KEY` no `.env`, aparece também a opção `[I] Usar IA para escolher automaticamente`.

## Sugestão de seeds via IA (`--suggest-seeds`)

Para temas de nicho sem seeds curadas, o modo `--suggest-seeds` usa OpenRouter (tier gratuito) para gerar candidatos a validar manualmente antes de adicionar ao código:

```bash
python thematic_word_pool_generator.py \
  --theme "Cidades portuguesas" \
  --suggest-seeds \
  --ai-key sk-or-...
```

**Output:**
```
[IA] A gerar seeds para 'Cidades portuguesas' (QID: Q5653)...

============================================================
SEEDS DIRECTAS sugeridas — REQUEREM VALIDAÇÃO
============================================================
LISBOA, PORTO, BRAGA, COIMBRA, FARO, AVEIRO, ÉVORA, GUIMARÃES, ...

============================================================
CÓDIGO Python pronto a colar em THEME_SEED_WORDS:
============================================================
    "Q5653": [  # Cidades portuguesas
        "LISBOA",
        "PORTO",
        ...
    ],
```

Com `--save-seeds`, as seeds aprovadas pelo filtro Zipf são gravadas **automaticamente** no `themes.json` sem intervenção manual:

```bash
python thematic_word_pool_generator.py \
  --theme "Primavera" \
  --suggest-seeds \
  --save-seeds
```

Sem `--save-seeds`, o output lista as seeds para revisão manual antes de adicionar ao `themes.json`.

A chave API pode ser passada via `--ai-key` ou variável de ambiente `OPENROUTER_API_KEY`. Modelo principal: `meta-llama/llama-3.3-70b-instruct:free`. Se o OpenRouter falhar, usa automaticamente `GEMINI_API_KEY` (Google AI Studio) como fallback.

## Pipeline interna

```
Tema (texto)
    │
    ▼
Resolução QID ─── mapa local → candidatos Wikidata → selecção interactiva
    │
    ▼
fetch_direct_words
    ├── [0] Seeds curadas (THEME_SEED_WORDS) — alta qualidade garantida
    ├── [1] Páginas "Lista de…" Wikipedia PT (prop=links, alta pureza)
    ├── [2] Categorias Wikipedia PT curadas (depth=2, em paralelo)
    ├── [3] Datamuse EN→PT via MyMemory (só temas sem seeds)
    └── [4] wbsearchentities Wikidata paginado (fallback final)
    │
    ▼
fetch_associated_words
    ├── [0a] THEME_EXCLUSION_WORDS (termos contextuais — grupos, sons, comportamentos)
    ├── [0b] Seeds associadas curadas (THEME_SEED_ASSOC_WORDS)
    ├── [1]  Datamuse associadas EN→PT
    └── [2]  Extracto + categorias do artigo Wikipedia PT
    │
    ▼
Filtragem
    ├── Zipf mínimo 1.5 (wordfreq pt/pt-BR) — rejeita palavras demasiado raras
    ├── Anglicismos: Zipf EN − Zipf PT > 1.5 → rejeitado
    ├── BLOCK_EXACT: termos taxonómicos, geográficos, genéricos
    ├── BLOCK_SUFFIXES: sufixos de nomenclatura científica (-IDAE, -ACEAE…)
    ├── Compostos (multi-token), comprimento < 3 chars
    └── THEME_EXCLUSION_WORDS: rejeitados das directas
    │
    ▼
enrich_word → frequência, dificuldade, variant_alert, tags (assign_tags)
    │         └── [--relations] relações semânticas via proximidade Zipf
    ▼
Cache persistente (~/.cache/word_pools/, TTL 7 dias)
    │
    ▼
JSON estruturado
```

## Schema JSON de saída

```json
{
  "theme": "ANIMAIS",
  "metadata": {
    "language": "pt",
    "total_words": 120,
    "direct_count": 100,
    "associated_count": 20,
    "wikidata_class": "wd:Q729",
    "generated_at": "2026-05-04T16:00:00Z",
    "source": "wikidata+wikipedia+wordfreq",
    "warnings": []
  },
  "word_pool": [
    {
      "word": "LEAO",
      "display": "LEÃO",
      "length": 4,
      "frequency": { "pt_pt": 4.68, "pt_br": 4.68 },
      "difficulty": "medium",
      "variant_alert": null,
      "tags": ["felino", "mamifero"],
      "semantic_relations": [],
      "type": "direct"
    }
  ]
}
```

### Campos por entrada

| Campo | Tipo | Descrição |
|---|---|---|
| `word` | string | Sem acentos, maiúsculas — para lógica de jogo |
| `display` | string | Com acentos — para exibição |
| `length` | int | Comprimento de `word` |
| `frequency.pt_pt` | float\|null | Zipf PT-PT via wordfreq |
| `frequency.pt_br` | float\|null | Zipf PT-BR via wordfreq |
| `difficulty` | string | `easy` / `medium` / `hard` (ver tabela abaixo) |
| `variant_alert` | string\|null | `"pt-pt preferred"`, `"pt-br preferred"`, etc. |
| `tags` | array | Subcategorias semânticas (ex: `felino`, `olimpico`, `primaria`) — ver `tag_rules` em `themes.json` |
| `semantic_relations` | array | Palavras do pool com Zipf próximo (requer `--relations`) |
| `type` | string | `"direct"` ou `"associated"` |

### Escala de dificuldade

| Dificuldade | Zipf máximo (pt ou pt-BR) | Exemplos |
|---|---|---|
| `easy` | ≥ 5.0 | CÃO, GATO, AZUL |
| `medium` | ≥ 3.5 | CAPIVARA, MAGENTA, ESGRIMA |
| `hard` | ≥ 1.5 | ORNITORRINCO, DUGONGO, CAMURÇA |
| *(rejeitado)* | < 1.5 | termos científicos ultra-raros |

## Dependências

```
SPARQLWrapper>=2.0.0    # fallback SPARQL Wikidata
requests>=2.31.0         # HTTP (todas as APIs)
wordfreq>=3.0.2          # frequência Zipf pt / pt-BR
```

APIs externas gratuitas:

| API | URL | Uso |
|---|---|---|
| Wikidata REST | `wikidata.org/w/api.php` | Resolução QID, wbsearchentities |
| Wikipedia PT | `pt.wikipedia.org/w/api.php` | Listas, categorias, extractos |
| Datamuse | `api.datamuse.com/words` | Semântica EN (temas sem seeds) |
| MyMemory | `api.mymemory.translated.net` | Tradução EN→PT (5000 chars/dia) |
| OpenRouter | `openrouter.ai/api/v1` | Sugestão seeds IA (requer chave) |

## Exemplos de output

```
# ANIMAIS --direct 10 --associated 5
D: LEÃO, GATO, CAVALO, CÃO, COELHO, COBRA, LOBO, TUBARÃO, BORBOLETA, ABELHA
A: MATILHA, REBANHO, CARDUME, LATIDO, HIBERNAÇÃO

# FRUTAS --direct 10 --associated 5
D: LARANJA, BANANA, MANGA, MAÇÃ, UVA, MORANGO, CEREJA, PÊSSEGO, KIWI, ABACATE
A: COLHEITA, POMAR, VITAMINA, AÇÚCAR, CASCA

# DESPORTOS --direct 10 --associated 5
D: FUTEBOL, VOLEIBOL, NATAÇÃO, BOXE, ATLETISMO, GINÁSTICA, GOLFE, SURF, RUGBY, JUDO
A: ATLETA, CAMPEONATO, MEDALHA, ÁRBITRO, ESTÁDIO

# CORES --direct 10 --associated 5
D: VERDE, BRANCO, AZUL, PRETO, VERMELHO, ROSA, AMARELO, LARANJA, ROXO, TURQUESA
A: PIGMENTO, TONALIDADE, MATIZ, ESPECTRO, TINTA

# PROFISSOES --direct 10 --associated 5
D: POLÍCIA, PROFESSOR, MÉDICO, JUIZ, ADVOGADO, ENGENHEIRO, PSICÓLOGO, DENTISTA, PILOTO, ATOR
A: SALÁRIO, CARREIRA, FORMAÇÃO, DIPLOMA, EMPREGO
```

## Ficheiro themes.json

Todos os dados curados (seeds, exclusion words, categorias, tag rules) residem em `themes.json` ao lado do script. Para adicionar ou modificar temas, editar apenas esse ficheiro — sem tocar no código Python. Secções disponíveis:

| Secção | Descrição |
|---|---|
| `class_map` | Alias de texto → QID Wikidata (ex: `"ANIMAIS": "Q729"`) |
| `seed_words` | Seeds directas curadas por QID |
| `seed_assoc_words` | Seeds associadas curadas por QID |
| `exclusion_words` | Palavras contextuais rejeitadas das directas por QID |
| `category_map` | Categorias Wikipedia PT curadas por QID |
| `list_pages` | Páginas "Lista de…" Wikipedia PT por QID |
| `datamuse_map` | Queries Datamuse EN para directas (temas sem seeds) |
| `datamuse_assoc_map` | Queries Datamuse EN para associadas |
| `tag_rules` | Subcategorias semânticas: QID → {tag → [palavras]} |

## Testes

```bash
# Só unitários (rápido, ~0.5s, sem rede)
pytest test_word_pool.py -m "not network" -v

# Todos (inclui integração com Wikidata/Wikipedia, ~3 min)
pytest test_word_pool.py -v
```

Cobertura actual: **72 testes unitários + 15 de integração** (12 temas × geração completa).

## Notas

- Palavras com Zipf < 1.5 são rejeitadas (demasiado raras para um jogo)
- Anglicismos não integrados em PT são filtrados via comparação Zipf EN vs PT
- `exclusion_words` (em `themes.json`) — palavras contextuais são bloqueadas das directas e injectadas automaticamente nas associadas
- `variant_alert` assinala palavras com uso assimétrico entre PT-PT e PT-BR
- `--relations` usa proximidade Zipf local (~2s extra, sem chamadas API)
- `--no-cache` força regeneração; por omissão, pools são reutilizadas durante 7 dias
- Limites: 5000 palavras directas, 2000 associadas
