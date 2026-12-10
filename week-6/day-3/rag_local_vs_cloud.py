#!/usr/bin/env python3
r"""Week 6 · Day 3 — Локальная LLM в RAG: локальный поиск и сравнение генераторов.

Задание: подключить локальную LLM к RAG, выполнять поиск локально и сравнить
ответы с облачной моделью по качеству, скорости и стабильности.

Что берётся из прошлых дней (ничего не дублируется):
  • индекс structured (42 чанка) и локальный эмбеддер e5 — из week-5/day-1
    (поиск и тогда был локальным: у Z.ai нет embeddings API);
  • 10 контрольных вопросов с фактами и эталонами — из week-5/day-2
    (те же вопросы, на которых glm-4.6 дал 16/16 фактов с RAG);
  • локальная модель Ollama qwen2.5:3b — из week-6/day-1;
  • облачная glm-4.6 @ Z.ai (coding endpoint, thinking disabled) — из week-5.

Схема сравнения (честная: генераторы получают ОДИН И ТОТ ЖЕ поиск и промпт):

  вопрос ─► e5 query-эмбеддинг ─► косинусный поиск по локальному индексу ─┐
                (HF_HUB_OFFLINE=1: эмбеддер только из локального кэша —     │ 1 раз
                 доказательство, что поиск в сеть не ходит)                 │ на вопрос
                                                                           │
                                            найденные топ-K чанки ─────────┘
                                                    │
                          ОДИНАКОВЫЙ промпт «system + контекст + вопрос»
                                                    │
                       ┌────────────────────────────┴──────────────────────────┐
                       ▼ локальный генератор                ▼ облачный генератор
              Ollama /api/chat, qwen2.5:3b                   glm-4.6 @ Z.ai
              (нативные метрики: токены,                       (usage + wall-время)
               eval_duration → точные ток/с)
                       │                                        │
                       └────────────────┬───────────────────────┘
                                        ▼
              R прогонов одних и тех же вопросов × авточеки week-5/day-2
              (факты, цитирование, честный отказ) + метрики трёх осей:
              КАЧЕСТВО · СКОРОСТЬ · СТАБИЛЬНОСТЬ

Стабильность меряется повторами (по умолчанию 3): разброс факт-скора между
прогонами, идентичность ответов (нормализованный текст), ошибки и ретраи.

Запуск:
    ..\..\week-5\day-1\venv\Scripts\python.exe rag_local_vs_cloud.py            # 12 вопросов × 2 модели × 3 прогона
    ..\..\week-5\day-1\venv\Scripts\python.exe rag_local_vs_cloud.py --runs 1   # один прогон (без метрик стабильности)
    ..\..\week-5\day-1\venv\Scripts\python.exe rag_local_vs_cloud.py --question "…"
    ..\..\week-5\day-1\venv\Scripts\python.exe rag_local_vs_cloud.py --skip-cloud  # только локальная модель
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import requests
from dotenv import load_dotenv

# --- Поиск локален: эмбеддер берётся ТОЛЬКО из локального кэша HuggingFace. ----
# Если бы модель не была скачана заранее (week-5/day-1), загрузка здесь упала бы
# — это и есть доказательство офлайн-поиска (см. блок [2] в выводе).
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

BASE_DIR = Path(__file__).resolve().parent
ROOT = BASE_DIR.parent.parent
DEFAULT_INDEX = ROOT / "week-5" / "day-1" / "index" / "structured.json"
QUESTIONS_PATH = ROOT / "week-5" / "day-2" / "eval_questions.json"
EXTRA_QUESTIONS_PATH = BASE_DIR / "eval_extra.json"
RESULTS_DIR = BASE_DIR / "results"

OLLAMA_BASE_URL_DEFAULT = "http://localhost:11434"
ZAI_CHAT_URL_DEFAULT = "https://api.z.ai/api/coding/paas/v4/chat/completions"
ZAI_MODEL_DEFAULT = "glm-4.6"
LOCAL_MODEL_DEFAULT = "qwen2.5:3b"

TEMPERATURE_DEFAULT = 0.2    # одинаковая для обоих генераторов — честное сравнение
MAX_TOKENS = 400             # потолок генерации: num_predict (Ollama) = max_tokens (Z.ai)
NUM_CTX = 4096               # окно контекста локальной модели (как в week-6/day-1)
KEEP_ALIVE = "10m"           # держать модель в VRAM весь прогон (без холодных перезагрузок)
TOP_K_DEFAULT = 4
RUNS_DEFAULT = 3
REQUEST_TIMEOUT = 180

LINE = "=" * 78
SUB = "-" * 78

# System-промпт дословно из week-5/day-2 (режим «с RAG»): оба генератора
# получают одинаковые инструкции, отличается только движок генерации.
SYSTEM_RAG = (
    "Ты — ассистент с доступом к базе знаний курса. Отвечай по-русски, кратко "
    "(2–6 предложений). Пользуйся ТОЛЬКО приведённым контекстом: если ответа в "
    "нём нет — честно скажи об этом. В конце ответа обязательно укажи источник "
    "в формате [имя_файла › раздел]."
)

# Маркеры честного отказа для вне-корпусных вопросов (eval_extra.json).
REFUSAL_MARKERS = [
    "не знаю", "нет в базе", "не содержится", "нет информации", "не найдено",
    "нет релевантн", "нет упоминани", "не нашёл", "не нашел", "вне базы",
    "нет данных", "не могу ответить", "не располагаю", "нет в предоставленном",
    "нет в контексте", "не удалось найти", "отсутствует в", "нет сведений",
]

# Конфиг прогона (заполняется в main; вызовы генераторов читают его).
CFG: dict = {}


# --------------------------------------------------------------------------- #
# Ошибки LLM-вызова: retry только на сетевых/серверных сбоях (как в week-5).
# --------------------------------------------------------------------------- #


class LlmRetryableError(RuntimeError):
    """Сетевой сбой или 429/5xx — имеет смысл повторить."""


class LlmFatalError(RuntimeError):
    """Ошибка без смысла повторять (нет ключа, 401, кривой запрос)."""


# --------------------------------------------------------------------------- #
# Индекс и локальный поиск (из week-5/day-1 и day-2, без изменений)
# --------------------------------------------------------------------------- #


def load_index(path: Path) -> dict:
    if not path.exists():
        sys.exit(
            f"[ОШИБКА] Индекс не найден: {path}\n"
            f"Сначала соберите его: cd week-5/day-1 && python build_index.py"
        )
    return json.loads(path.read_text(encoding="utf-8"))


class QueryEmbedder:
    """Эмбеддер запросов — та же модель, что индексировала чанки (имя — в
    метаданных индекса). E5 требует префикс «query: » для поисковых запросов."""

    def __init__(self, model_name: str):
        from sentence_transformers import SentenceTransformer

        print(f"    Загрузка эмбеддера {model_name} (HF_HUB_OFFLINE=1 — только локальный кэш)...")
        self.model = SentenceTransformer(model_name)

    def embed_query(self, text: str) -> list[float]:
        vec = self.model.encode(
            [f"query: {text}"], normalize_embeddings=True, show_progress_bar=False
        )
        return vec[0].astype(float).tolist()


def retrieve(chunks: list[dict], query_vec: list[float], k: int) -> list[tuple[dict, float]]:
    """Топ-K чанков по косинусной близости (векторы нормированы)."""
    matrix = np.array([c["vector"] for c in chunks])
    sims = matrix @ np.array(query_vec)
    order = np.argsort(-sims)[:k]
    return [(chunks[i], float(sims[i])) for i in order]


def heading_of(chunk: dict) -> str:
    path = chunk.get("heading_path") or []
    return " › ".join(path[1:]) if len(path) > 1 else (" › ".join(path) if path else "—")


def build_context(hits: list[tuple[dict, float]]) -> str:
    """Найденные чанки → нумерованный контекст для промпта."""
    parts = []
    for i, (c, _) in enumerate(hits, start=1):
        parts.append(f"[{i}] ({c['doc']})\n{c['text']}")
    return "\n\n".join(parts)


# --------------------------------------------------------------------------- #
# Генераторы: локальный (Ollama, нативный API) и облачный (Z.ai, OpenAI-совм.)
# --------------------------------------------------------------------------- #


def build_messages(question: str, context: str | None) -> list[dict]:
    messages: list[dict] = [{"role": "system", "content": SYSTEM_RAG}]
    if context:
        messages.append(
            {
                "role": "user",
                "content": f"Контекст из базы знаний:\n\n{context}\n\nВопрос: {question}",
            }
        )
    else:
        messages.append({"role": "user", "content": question})
    return messages


def ollama_chat(question: str, context: str | None) -> dict:
    """Локальный генератор: POST /api/chat (нативный API Ollama).

    Метрики скорости — из самого ответа: prompt_eval_count / eval_count /
    eval_duration → точные ток/с чистой генерации на GPU."""
    payload = {
        "model": CFG["local_model"],
        "messages": build_messages(question, context),
        "stream": False,
        "keep_alive": KEEP_ALIVE,
        "options": {
            "temperature": CFG["temperature"],
            "num_predict": MAX_TOKENS,
            "num_ctx": NUM_CTX,
        },
    }
    retries = 0
    for attempt in (1, 2):
        try:
            t0 = time.perf_counter()
            resp = requests.post(
                f"{CFG['ollama_url']}/api/chat", json=payload, timeout=REQUEST_TIMEOUT
            )
            wall = time.perf_counter() - t0
            if resp.status_code != 200:
                raise LlmRetryableError(f"HTTP {resp.status_code}: {resp.text[:120]}")
            data = resp.json()
            answer = (data.get("message") or {}).get("content", "").strip()
            if not answer:
                raise LlmRetryableError(f"пустой ответ: {json.dumps(data)[:120]}")
            prompt_toks = data.get("prompt_eval_count")
            eval_toks = data.get("eval_count")
            eval_sec = (data.get("eval_duration") or 0) / 1e9
            tps = eval_toks / eval_sec if eval_toks and eval_sec > 0 else None
            return {
                "answer": answer,
                "wall": wall,
                "prompt_toks": prompt_toks,
                "eval_toks": eval_toks,
                "tps": tps,
                "tps_approx": False,
                "load_sec": (data.get("load_duration") or 0) / 1e9,
                "retries": retries,
                "error": None,
            }
        except (requests.RequestException, LlmRetryableError) as exc:
            if attempt == 2:
                return {
                    "answer": "", "wall": None, "prompt_toks": None, "eval_toks": None,
                    "tps": None, "tps_approx": False, "load_sec": None,
                    "retries": retries, "error": str(exc)[:200],
                }
            retries += 1
            print(f"      [сбой локального вызова, повтор через 2 с: {exc}]")
            time.sleep(2)
    raise LlmFatalError("unreachable")


def zai_chat(question: str, context: str | None) -> dict:
    """Облачный генератор: glm-4.6 @ Z.ai (OpenAI-совместимый, thinking off).

    Метрики — usage + wall-время (включает сеть и очередь; честно помечаем ~)."""
    api_key = os.getenv("ZAI_API_KEY")
    if not api_key or api_key == "your_api_key_here":
        raise LlmFatalError(
            "ZAI_API_KEY не задан: скопируйте .env.example в .env и впишите ключ."
        )
    body = {
        "model": os.getenv("ZAI_MODEL", ZAI_MODEL_DEFAULT),
        "messages": build_messages(question, context),
        "temperature": CFG["temperature"],
        "max_tokens": MAX_TOKENS,
        "thinking": {"type": "disabled"},  # как в week-5: короткие фактические ответы
    }
    retries = 0
    for attempt in (1, 2):
        try:
            t0 = time.perf_counter()
            resp = requests.post(
                os.getenv("ZAI_CHAT_URL", ZAI_CHAT_URL_DEFAULT),
                headers={"Authorization": f"Bearer {api_key}"},
                json=body,
                timeout=REQUEST_TIMEOUT,
            )
            wall = time.perf_counter() - t0
            if resp.status_code == 429 or resp.status_code >= 500:
                raise LlmRetryableError(f"HTTP {resp.status_code}: {resp.text[:120]}")
            if resp.status_code != 200:
                raise LlmFatalError(f"HTTP {resp.status_code}: {resp.text[:120]}")
            data = resp.json()
            content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
            answer = (content or "").strip()
            if not answer:
                raise LlmRetryableError(f"пустой content: {json.dumps(data)[:120]}")
            usage = data.get("usage") or {}
            eval_toks = usage.get("completion_tokens")
            tps = eval_toks / wall if eval_toks else None
            return {
                "answer": answer,
                "wall": wall,
                "prompt_toks": usage.get("prompt_tokens"),
                "eval_toks": eval_toks,
                "tps": tps,
                "tps_approx": True,   # скорость по wall-времени, не по чистой генерации
                "load_sec": None,
                "retries": retries,
                "error": None,
            }
        except LlmFatalError:
            raise
        except (requests.RequestException, LlmRetryableError) as exc:
            if attempt == 2:
                return {
                    "answer": "", "wall": None, "prompt_toks": None, "eval_toks": None,
                    "tps": None, "tps_approx": True, "load_sec": None,
                    "retries": retries, "error": str(exc)[:200],
                }
            retries += 1
            print(f"      [сбой облачного вызова, повтор через 2 с: {exc}]")
            time.sleep(2)
    raise LlmFatalError("unreachable")


# --------------------------------------------------------------------------- #
# Авто-оценка ответов (чеки week-5/day-2 + честный отказ)
# --------------------------------------------------------------------------- #


def check_facts(answer: str, expected_facts: list[dict]) -> list[dict]:
    """Каждый факт задан списком допустимых формулировок; проверяем вхождение
    (регистронезависимо) хотя бы одной в ответ."""
    low = answer.lower()
    return [
        {
            "fact": f["fact"],
            "ok": any(v.lower() in low for v in f["any_of"]),
        }
        for f in expected_facts
    ]


def cites_source(answer: str, doc: str) -> bool:
    """Цитирование: ответ называет ожидаемый документ (с .md или без)."""
    low = answer.lower()
    stem = doc[:-3] if doc.endswith(".md") else doc
    return doc.lower() in low or stem.lower() in low


def is_refusal(answer: str) -> bool:
    """Честный отказ на вне-корпусный вопрос: маркеры отказа в ответе."""
    low = answer.lower()
    return any(m in low for m in REFUSAL_MARKERS)


def norm_text(s: str) -> str:
    """Нормализация для проверки идентичности ответов между прогонами."""
    return " ".join(s.lower().split())


# --------------------------------------------------------------------------- #
# Загрузка вопросов
# --------------------------------------------------------------------------- #


def load_questions(main_path: Path, extra_path: Path) -> list[dict]:
    cases = json.loads(main_path.read_text(encoding="utf-8"))["questions"]
    for c in cases:
        c["expect_refusal"] = False
    if extra_path.exists():
        cases.extend(json.loads(extra_path.read_text(encoding="utf-8"))["questions"])
    return cases


# --------------------------------------------------------------------------- #
# Утилиты печати
# --------------------------------------------------------------------------- #


def indent(text: str, pad: str) -> str:
    return "\n".join(pad + line for line in text.splitlines())


def short(text: str, limit: int = 200) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def fmt_med(values: list[float], pattern: str = "{:.1f}") -> str:
    if not values:
        return "—"
    return pattern.format(statistics.median(values))


# --------------------------------------------------------------------------- #
# Health-check генераторов
# --------------------------------------------------------------------------- #


def check_ollama(base_url: str, model: str) -> None:
    try:
        version = requests.get(f"{base_url}/api/version", timeout=5).json()["version"]
        models = requests.get(f"{base_url}/api/tags", timeout=5).json().get("models", [])
    except requests.RequestException as exc:
        sys.exit(
            f"[ОШИБКА] Ollama недоступен по адресу {base_url}: {exc}\n"
            f"Запусти сервис: ollama serve (или приложение Ollama)."
        )
    names = [m["name"] for m in models]
    if model not in names:
        sys.exit(
            f"[ОШИБКА] Модель {model} не установлена (в реестре: {', '.join(names) or 'пусто'}).\n"
            f"Выполни: ollama pull {model}"
        )
    size = next(m["size"] for m in models if m["name"] == model) / 1e9
    print(f"    [OK] Ollama {version} · модель {model} установлена ({size:.1f} ГБ)")


def warmup_generators(skip_cloud: bool) -> None:
    """Прогрев: первый вызов каждой модели — холодный старт (загрузка весов в
    VRAM у локальной, TLS/очередь у облачной). В статистику НЕ входит."""
    print("\n" + "=" * 78)
    print("[3] Прогрев генераторов (в статистику не входит)")
    print("=" * 78)
    t0 = time.perf_counter()
    res = ollama_chat("Привет! Ответь одним словом.", context=None)
    if res["error"]:
        sys.exit(f"[ОШИБКА] Прогрев локальной модели не удался: {res['error']}")
    total = time.perf_counter() - t0
    load_note = f", из них {res['load_sec']:.1f} с — загрузка весов в VRAM (холодный старт)" if res.get("load_sec") and res["load_sec"] > 0.5 else ""
    print(f"    локальная : первый вызов {total:.1f} с{load_note}")
    if not skip_cloud:
        res = zai_chat("Привет! Ответь одним словом.", context=None)
        if res["error"]:
            print(f"    [!] облачная модель не отвечает: {res['error']}")
        else:
            print(f"    облачная  : первый вызов {res['wall']:.1f} с (TLS + очередь)")


# --------------------------------------------------------------------------- #
# Один вопрос: поиск + оба генератора (демо-режим --question)
# --------------------------------------------------------------------------- #


def demo_single_question(question: str, index: dict, embedder, k: int, skip_cloud: bool) -> None:
    print("\n" + "=" * 78)
    print(f"[4] Вопрос: «{question}»")
    print("=" * 78)

    t0 = time.perf_counter()
    hits = retrieve(index["chunks"], embedder.embed_query(question), k)
    t_search = (time.perf_counter() - t0) * 1000
    print(f"\n  Поиск (локально): топ-{k} за {t_search:.0f} мс")
    for rank, (c, s) in enumerate(hits, start=1):
        print(f"   {rank}. [{s:.3f}] {c['doc']} · {heading_of(c)}")
        print(f"      {short(c['text'], 130)}...")

    context = build_context(hits)

    print("\n  ── Ответ ЛОКАЛЬНОЙ модели (Ollama /api/chat, qwen2.5:3b) " + "─" * 12)
    res = ollama_chat(question, context)
    print(indent(res["answer"], "    │ "))
    _print_call_metrics(res)

    if not skip_cloud:
        print("\n  ── Ответ ОБЛАЧНОЙ модели (glm-4.6 @ Z.ai) " + "─" * 28)
        res = zai_chat(question, context)
        if res["error"]:
            print(f"    [ОШИБКА] {res['error']}")
        else:
            print(indent(res["answer"], "    │ "))
            _print_call_metrics(res)


def _print_call_metrics(res: dict) -> None:
    if res["error"]:
        print(f"    [ОШИБКА] {res['error']}")
        return
    tps = "—" if res["tps"] is None else f"{res['tps']:.0f}{'~' if res['tps_approx'] else ''} ток/с"
    print(
        f"    время: {res['wall']:.1f} с · токены: {res['prompt_toks']} вход / "
        f"{res['eval_toks']} выход · скорость: {tps}"
    )


# --------------------------------------------------------------------------- #
# Основной прогон: вопросы × генераторы × повторы → три оси сравнения
# --------------------------------------------------------------------------- #


def run_evaluation(index: dict, embedder, args) -> None:
    cases = load_questions(Path(args.questions), EXTRA_QUESTIONS_PATH)
    runs = args.runs
    k = args.k
    skip_cloud = args.skip_cloud

    n_facts_total = sum(len(c.get("expected_facts") or []) for c in cases if not c.get("expect_refusal"))
    n_main = sum(1 for c in cases if not c.get("expect_refusal"))
    n_extra = len(cases) - n_main

    print("\n" + "=" * 78)
    print(f"[4] Прогон: {len(cases)} вопросов ({n_main} корпусных + {n_extra} вне-корпусных) × "
          f"{'обе модели' if not skip_cloud else 'только локальная'} × {runs} прогон(а)")
    print("=" * 78)

    emb_ms: list[float] = []     # время эмбеддинга запроса (мс)
    search_ms: list[float] = []  # время косинусного поиска (мс)
    records: list[dict] = []     # все вызовы обоих генераторов

    for idx, case in enumerate(cases, start=1):
        q = case["question"]
        is_extra = bool(case.get("expect_refusal"))
        src = case.get("source")

        print(f"\n  {case['id']}: «{short(q, 100)}»")
        if is_extra:
            print("      вне корпуса: правильный ответ — честный отказ, поиск вернёт мусор")
        else:
            print(f"      эталон: {src['doc']} › {' / '.join(src['sections'])}")

        # Поиск — один раз на вопрос, общий для обоих генераторов.
        t0 = time.perf_counter()
        qvec = embedder.embed_query(q)
        t1 = time.perf_counter()
        hits = retrieve(index["chunks"], qvec, k)
        t2 = time.perf_counter()
        emb_ms.append((t1 - t0) * 1000)
        search_ms.append((t2 - t1) * 1000)

        if not is_extra:
            docs = [c["doc"] for c, _ in hits]
            top1_path = hits[0][0].get("heading_path") or []
            hit1 = docs[0] == src["doc"]
            section = bool(set(src["sections"]) & set(top1_path))
            flags = " [документ OK]" if hit1 else " [МИМО документа]"
            flags += " [секция OK]" if section else ""
            print(f"      поиск:  top-1 {hits[0][0]['doc']} · {short(heading_of(hits[0][0]), 40)} "
                  f"({hits[0][1]:.3f}){flags}")
        else:
            print(f"      поиск:  top-1 {hits[0][0]['doc']} · {short(heading_of(hits[0][0]), 40)} "
                  f"({hits[0][1]:.3f}) — нерелевантный мусор, как и ожидалось")

        context = build_context(hits)

        for model_key, call in (
            ("local", ollama_chat),
            ("cloud", zai_chat if not skip_cloud else None),
        ):
            if call is None:
                continue
            run_infos: list[dict] = []
            for run_no in range(1, runs + 1):
                res = call(q, context)
                rec = {
                    "model": model_key,
                    "question_id": case["id"],
                    "run": run_no,
                    **{k2: res.get(k2) for k2 in
                       ("answer", "wall", "prompt_toks", "eval_toks", "tps",
                        "tps_approx", "retries", "error")},
                }
                if is_extra:
                    rec["refusal"] = is_refusal(res["answer"]) if not res["error"] else False
                else:
                    facts = check_facts(res["answer"], case["expected_facts"])
                    rec["facts_ok"] = sum(f["ok"] for f in facts)
                    rec["facts_total"] = len(facts)
                    rec["facts_detail"] = facts
                    rec["cites"] = cites_source(res["answer"], src["doc"])
                records.append(rec)
                run_infos.append(rec)

            # Строка вопроса × модель: прогоны, чеки, скорость.
            if is_extra:
                marks = " · ".join(
                    ("отказ" if r["refusal"] else "ответ") if not r["error"] else "ошибка"
                    for r in run_infos
                )
                ok_refusals = sum(1 for r in run_infos if r["refusal"])
                print(f"      {'локальная' if model_key == 'local' else 'облачная '} : "
                      f"отказы {ok_refusals}/{runs} ({marks})")
            else:
                fact_marks = " · ".join(
                    f"{r['facts_ok']}/{r['facts_total']}" if not r["error"] else "ошибка"
                    for r in run_infos
                )
                cites_ok = sum(1 for r in run_infos if r["cites"])
                print(f"      {'локальная' if model_key == 'local' else 'облачная '} : "
                      f"факты {fact_marks} · источник {cites_ok}/{runs}")
            ok_walls = [r["wall"] for r in run_infos if r["wall"] is not None]
            if ok_walls:
                print(f"          время: {fmt_med(ok_walls, '{:.1f}')} с (медиана)"
                      + (f" · {short(run_infos[0]['answer'], 150)}" if run_infos[0]["answer"] else ""))

    # ------------------------------------------------------------------ #
    print("\n" + "=" * 78)
    print("[5] Сводка: локальная qwen2.5:3b vs облачная glm-4.6")
    print("=" * 78)

    print(
        f"\n    поиск (общий, локальный): эмбеддинг запроса {fmt_med(emb_ms, '{:.0f}')} мс (медиана) · "
        f"косинусный поиск по {len(index['chunks'])} чанкам {fmt_med(search_ms, '{:.1f}')} мс · "
        f"офлайн (HF_HUB_OFFLINE=1)\n"
    )

    stats = {}
    for model_key in (["local", "cloud"] if not skip_cloud else ["local"]):
        stats[model_key] = _model_stats(records, model_key, runs, n_main, n_extra)

    labels = {"local": "локальная qwen2.5:3b", "cloud": "облачная glm-4.6"}
    if not skip_cloud:
        print("  КАЧЕСТВО")
        rows = [
            ("фактов подтверждено (медиана прогона)", lambda s: f"{fmt_med(s['facts_run_med'])} / {n_facts_total}"),
            ("  разброс между прогонами (мин…макс)", lambda s: f"{s['facts_run_min']}…{s['facts_run_max']}"),
            ("вопросов со всеми фактами (медиана)", lambda s: f"{fmt_med(s['all_facts_med'])} / {n_main}"),
            ("источник-документ назван (медиана)", lambda s: f"{fmt_med(s['cites_med'])} / {n_main}"),
            ("честный отказ вне базы (медиана)", lambda s: f"{fmt_med(s['refusal_med'])} / {n_extra}"),
        ]
        _print_two_col(rows, labels, stats)
        print("\n  СКОРОСТЬ (успешные вызовы)")
        rows = [
            ("медианное время ответа", lambda s: fmt_med(s["walls"], "{:.1f}") + " с"),
            ("медиана сгенерированных токенов", lambda s: fmt_med(s["eval_toks"], "{:.0f}")),
            ("скорость генерации (медиана)", lambda s: _fmt_tps(s)),
            ("поток входных токенов (медиана)", lambda s: fmt_med(s["prompt_toks"], "{:.0f}")),
        ]
        _print_two_col(rows, labels, stats)
        print("\n  СТАБИЛЬНОСТЬ" + (f" ({runs} прогона одних и тех же вопросов)" if runs > 1 else " — прогоны=1, метрики не считаются"))
        if runs > 1:
            rows = [
                ("вопросов без разброса факт-скора", lambda s: f"{s['facts_stable']} / {n_main}"),
                ("вопросов с идентичными ответами", lambda s: f"{s['identical_answers']} / {len(set(r['question_id'] for r in records if r['model'] == 'local'))}"),
                ("уникальных формулировок (из всех ответов)", lambda s: f"{s['unique_texts']} / {s['n_answers']}"),
                ("ошибок вызова / ретраев", lambda s: f"{s['errors']} / {s['retries']}"),
            ]
            _print_two_col(rows, labels, stats)
    else:
        s = stats["local"]
        print(f"    фактов подтверждено (медиана):  {fmt_med(s['facts_run_med'])} / {n_facts_total}")
        print(f"    вопросов со всеми фактами:      {fmt_med(s['all_facts_med'])} / {n_main}")
        print(f"    честный отказ вне базы:         {fmt_med(s['refusal_med'])} / {n_extra}")
        print(f"    медианное время ответа:         {fmt_med(s['walls'], '{:.1f}')} с")

    _save_results(index, cases, records, stats, emb_ms, search_ms, args, runs, n_facts_total)


def _fmt_tps(s: dict) -> str:
    if not s["tps"]:
        return "—"
    mark = "~" if s["tps_approx"] else ""
    return f"{fmt_med(s['tps'], '{:.0f}')}{mark} ток/с"


def _print_two_col(rows: list[tuple], labels: dict, stats: dict) -> None:
    print(f"    {'метрика':<42}{'локальная':<16}{'облачная'}")
    for label, getter in rows:
        print(f"    {label:<42}{getter(stats['local']):<16}{getter(stats['cloud'])}")


def _model_stats(records: list[dict], model_key: str, runs: int, n_main: int, n_extra: int) -> dict:
    """Агрегация по одной модели: качество (по прогонам), скорость, стабильность."""
    recs = [r for r in records if r["model"] == model_key]
    # Корпусные вопросы — Q01…Q10, вне-корпусные — QX1, QX2.
    main = [r for r in recs if not r["question_id"].startswith("QX")]
    extra = [r for r in recs if r["question_id"].startswith("QX")]

    # --- качество: тоталы по каждому прогону
    facts_run: list[int] = []
    all_facts_run: list[int] = []
    cites_run: list[int] = []
    refusal_run: list[int] = []
    for run_no in range(1, runs + 1):
        run_main = [r for r in main if r["run"] == run_no]
        run_extra = [r for r in extra if r["run"] == run_no]
        facts_run.append(sum(r.get("facts_ok", 0) for r in run_main))
        all_facts_run.append(sum(1 for r in run_main if r.get("facts_total") and r["facts_ok"] == r["facts_total"]))
        cites_run.append(sum(1 for r in run_main if r.get("cites")))
        refusal_run.append(sum(1 for r in run_extra if r.get("refusal")))

    # --- скорость: успешные вызовы
    ok = [r for r in recs if r.get("wall") is not None]
    walls = [r["wall"] for r in ok]
    tps = [r["tps"] for r in ok if r["tps"] is not None]
    tps_approx = bool(ok and ok[0].get("tps_approx"))
    eval_toks = [r["eval_toks"] for r in ok if r["eval_toks"] is not None]
    prompt_toks = [r["prompt_toks"] for r in ok if r["prompt_toks"] is not None]

    # --- стабильность
    facts_stable = 0
    by_q: dict[str, list[dict]] = {}
    for r in recs:
        by_q.setdefault(r["question_id"], []).append(r)
    identical_answers = 0
    unique_texts = 0
    n_answers = 0
    for qid, qrecs in by_q.items():
        answers = [norm_text(r["answer"]) for r in qrecs if r["answer"]]
        n_answers += len(answers)
        unique_texts += len(set(answers))
        if len(set(answers)) == 1:
            identical_answers += 1
        if not qid.startswith("QX"):
            oks = [r.get("facts_ok") for r in qrecs if "facts_ok" in r]
            if oks and min(oks) == max(oks):
                facts_stable += 1

    return {
        "facts_run_med": facts_run, "facts_run_min": min(facts_run) if facts_run else 0,
        "facts_run_max": max(facts_run) if facts_run else 0,
        "all_facts_med": all_facts_run, "cites_med": cites_run, "refusal_med": refusal_run,
        "facts_stable": facts_stable, "identical_answers": identical_answers,
        "unique_texts": unique_texts, "n_answers": n_answers,
        "walls": walls, "tps": tps, "tps_approx": tps_approx,
        "eval_toks": eval_toks, "prompt_toks": prompt_toks,
        "errors": sum(1 for r in recs if r.get("error")),
        "retries": sum(r.get("retries", 0) for r in recs),
    }


def _save_results(index, cases, records, stats, emb_ms, search_ms, args, runs, n_facts_total) -> None:
    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = RESULTS_DIR / f"eval_{stamp}.json"
    out.write_text(
        json.dumps(
            {
                "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "index": {"strategy": index["strategy"], "embedding": index["embedding"],
                          "path": str(DEFAULT_INDEX)},
                "generators": {
                    "local": {"model": CFG["local_model"], "url": f"{CFG['ollama_url']}/api/chat"},
                    "cloud": {"model": os.getenv("ZAI_MODEL", ZAI_MODEL_DEFAULT),
                              "url": os.getenv("ZAI_CHAT_URL", ZAI_CHAT_URL_DEFAULT)},
                },
                "config": {"top_k": args.k, "runs": runs, "temperature": CFG["temperature"],
                           "max_tokens": MAX_TOKENS, "num_ctx": NUM_CTX,
                           "skip_cloud": args.skip_cloud},
                "retrieval_ms": {"embedding_median": statistics.median(emb_ms) if emb_ms else None,
                                 "cosine_median": statistics.median(search_ms) if search_ms else None},
                "questions": [c["id"] for c in cases],
                "summary": {mk: {k: v for k, v in s.items() if k != "facts_run_med"}
                            for mk, s in stats.items()},
                "records": records,
            },
            ensure_ascii=False,
            indent=1,
        ),
        encoding="utf-8",
    )
    print(f"\n  Результаты сохранены: {out}")


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Week 6 Day 3 — локальная LLM в RAG: сравнение с облачной моделью"
    )
    parser.add_argument("--question", help="один вопрос: чанки + оба ответа с метриками")
    parser.add_argument("--index", default=str(DEFAULT_INDEX), help="путь к индексу week-5/day-1")
    parser.add_argument("--questions", default=str(QUESTIONS_PATH), help="путь к контрольным вопросам week-5/day-2")
    parser.add_argument("--k", type=int, default=TOP_K_DEFAULT, help="размер топ-K (по умолчанию 4)")
    parser.add_argument("--runs", type=int, default=RUNS_DEFAULT, help="прогонов на модель (по умолчанию 3)")
    parser.add_argument("--temperature", type=float, default=TEMPERATURE_DEFAULT,
                        help="temperature для ОБОИХ генераторов (по умолчанию 0.2)")
    parser.add_argument("--ollama-url", default=OLLAMA_BASE_URL_DEFAULT, help="адрес сервера Ollama")
    parser.add_argument("--local-model", default=LOCAL_MODEL_DEFAULT, help="модель Ollama")
    parser.add_argument("--skip-cloud", action="store_true", help="только локальная модель")
    args = parser.parse_args()

    # .env из папки дня; если нет — ключ из week-5/day-2 (в git не попадает).
    for env_path in (BASE_DIR / ".env", ROOT / "week-5" / "day-2" / ".env"):
        if env_path.exists():
            load_dotenv(env_path)
            if os.getenv("ZAI_API_KEY"):
                break

    CFG.update(
        ollama_url=args.ollama_url,
        local_model=args.local_model,
        temperature=args.temperature,
    )

    print("Week 6 · Day 3 — Локальная LLM в RAG: локальный поиск + сравнение генераторов")

    print("\n" + "=" * 78)
    print("[1] Окружение")
    print("=" * 78)
    index = load_index(Path(args.index))
    print(f"    индекс: {args.index}")
    print(f"    чанков: {len(index['chunks'])} · стратегия «{index['strategy']}» · "
          f"документов: {len(index['documents'])}")
    print(f"    общие условия: топ-K={args.k} · temperature={args.temperature} (у обеих) · "
          f"потолок {MAX_TOKENS} токенов · промпт week-5/day-2")

    check_ollama(args.ollama_url, args.local_model)
    cloud_model = os.getenv("ZAI_MODEL", ZAI_MODEL_DEFAULT)
    cloud_url = os.getenv("ZAI_CHAT_URL", ZAI_CHAT_URL_DEFAULT)
    if args.skip_cloud:
        print("    облачный генератор: пропущен (--skip-cloud)")
    elif not os.getenv("ZAI_API_KEY") or os.getenv("ZAI_API_KEY") == "your_api_key_here":
        print("    [!] ZAI_API_KEY не задан — облачная модель пропущена "
              "(скопируй .env.example в .env для полного сравнения)")
        args.skip_cloud = True
    else:
        print(f"    [OK] облачный генератор: {cloud_model} @ {cloud_url}")

    print("\n" + "=" * 78)
    print("[2] Локальный поиск (e5 + индекс, без сети)")
    print("=" * 78)
    embedder = QueryEmbedder(index["embedding"]["model"])
    print(f"    эмбеддер загружен из локального кэша: {index['embedding']['model']} · "
          f"{index['embedding']['dim']} измерений")
    print("    поиск по индексу выполняется numpy-косинусом на этом же ПК — сеть не используется")

    if args.question:
        demo_single_question(args.question, index, embedder, args.k, args.skip_cloud)
        print("\nГотово.")
        return

    warmup_generators(args.skip_cloud)
    run_evaluation(index, embedder, args)
    print("\nГотово.")


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    main()
