#!/usr/bin/env python3
r"""Week 6 · Day 4 — Настройка параметров локальной LLM, промпт под задачу, квантование.

Задание: настроить параметры локальной LLM, изменить prompt под свою задачу,
попробовать квантование и сравнить качество, скорость и потребление ресурсов
до/после.

База — week-6/day-3 (RAG по базе знаний курса): тот же индекс week-5/day-1,
те же 12 контрольных вопросов и те же авточеки. Общий код — поиск, чеки,
загрузка вопросов — импортируется из day-3 без дублирования.

ДО (базлайн — конфигурация day-3):
    qwen2.5:3b (Q4_K_M) · temperature 0.2, остальные sampling-параметры — дефолты
    движка (в Modelfile модели параметров нет — проверено /api/show) ·
    system-промпт week-5/day-2 · num_ctx 4096

Лестница «ПОСЛЕ» — каждый шаг измеряется отдельно (12 вопросов × 3 прогона):
    [4] параметры   : greedy (temp 0.0) / strict (temp 0.1 + top_p 0.8 + top_k 20
                      + repeat_penalty 1.05) / loose (temp 0.5, top_p 0.95 —
                      негативный контроль) → автовыбор по прозрачной формуле
    [5] промпт      : P1 «механические правила» / P2 «правила + копируемые
                      источники + few-shot» → выбор; лечение слабостей day-3:
                      честный отказ 0/2, цитаты 7/10, галлюцинация QX2
    [6] num_ctx     : 4096 → 2048 (максимум промпта 994 + потолок 400 < 2048,
                      усечение проверяется по prompt_eval_count) — экономия KV-кэша
    [7] квантование : qwen2.5:3b-instruct-q4_0 / q8_0 против Q4_K_M

Оси сравнения:
    КАЧЕСТВО — факты (из 16), вопросы со всеми фактами (из 10), цитирование
               (из 10), честный отказ вне базы (из 2) — авточеки day-3
    СКОРОСТЬ — медианы wall-времени и ток/с (нативное eval_duration Ollama)
    РЕСУРСЫ — размер модели на диске (/api/tags), память/VRAM и сплит CPU/GPU
               (/api/ps), холодный старт (load_duration), nvidia-smi до/после

Запуск:
    ..\..\week-5\day-1\venv\Scripts\python.exe llm_tune_quant.py                  # полный прогон
    ..\..\week-5\day-1\venv\Scripts\python.exe llm_tune_quant.py --runs 1         # быстрее, без метрик стабильности
    ..\..\week-5\day-1\venv\Scripts\python.exe llm_tune_quant.py --question "…"   # демо: ДО и ПОСЛЕ на одном вопросе
    ..\..\week-5\day-1\venv\Scripts\python.exe llm_tune_quant.py --no-quant       # без стадии квантования
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

# --- Общий код дня 3: поиск, чеки, вопросы, утилиты (без дублирования). ------- #
BASE_DIR = Path(__file__).resolve().parent
ROOT = BASE_DIR.parent.parent
sys.path.insert(0, str(BASE_DIR.parent / "day-3"))

import rag_local_vs_cloud as d3  # noqa: E402

from rag_local_vs_cloud import (  # noqa: E402
    DEFAULT_INDEX,
    QUESTIONS_PATH,
    EXTRA_QUESTIONS_PATH,
    KEEP_ALIVE,
    MAX_TOKENS,
    NUM_CTX,
    SYSTEM_RAG,
    LINE,
    SUB,
    LlmFatalError,
    LlmRetryableError,
    build_context,
    check_facts,
    check_ollama,
    cites_source,
    fmt_med,
    heading_of,
    indent,
    is_refusal,
    load_index,
    load_questions,
    retrieve,
    short,
)

RESULTS_DIR = BASE_DIR / "results"

BASE_MODEL = "qwen2.5:3b"                                # Q4_K_M — как в day-1/day-3
QUANT_MODELS = [                                         # теги квантов в реестре Ollama
    ("q4_0", "qwen2.5:3b-instruct-q4_0"),
    ("q8_0", "qwen2.5:3b-instruct-q8_0"),
]
TOP_K = 4                                                # как в day-3
RUNS_DEFAULT = 3                                         # повтор — методология для 3B (урок day-3)
REQUEST_TIMEOUT = 300
NUM_CTX_TIGHT = 2048                                     # ресурсная настройка: max промпта 994 + 400 < 2048

CFG: dict = {}  # ollama_url

# --------------------------------------------------------------------------- #
# Промпты «под свою задачу» (задача — RAG-ответы по базе знаний курса, day-3).
# P0 — дословно week-5/day-2 (базлайн). P1 и P2 лечат конкретные провалы day-3:
# честный отказ (0/2), формат цитаты (7/10), подмешивание общих знаний (QX1).
# --------------------------------------------------------------------------- #

# P1: механические правила — «вежливой просьбой» дисциплину 3B не купить (вывод
# day-3), поэтому каждое правило сформулировано как исполняемая инструкция.
P1_RULES = (
    "Ты — ассистент базы знаний курса. Отвечай строго по правилам:\n"
    "1. Отвечай по-русски, коротко: 2–4 предложения.\n"
    "2. Используй ТОЛЬКО факты из приведённого контекста. Числа, названия и "
    "термины копируй из контекста дословно; знания из своей памяти и догадки "
    "запрещены.\n"
    "3. Если ответа в контексте нет — напиши ровно одну фразу «В базе знаний нет "
    "информации по этому вопросу.» и больше ничего.\n"
    "4. В конце ответа укажи источник в формате [имя_файла › раздел]: имя файла "
    "возьми из круглых скобок у чанка в контексте, раздел — из первой строки "
    "чанка."
)

# P2: те же правила + цитата становится КОПИРУЕМОЙ строкой (контекст для P2
# помечает каждый чанк готовой строкой-источником в квадратных скобках) +
# два мини-примера: ответ по контексту (stdio — тема вне контрольных вопросов)
# и честный отказ (тема вне корпуса и вне контрольных вопросов).
P2_RULES = (
    "Ты — ассистент базы знаний курса. Отвечай строго по правилам:\n"
    "1. Отвечай по-русски, коротко: 2–4 предложения.\n"
    "2. Используй ТОЛЬКО факты из приведённого контекста. Числа, названия и "
    "термины копируй из контекста дословно; знания из своей памяти и догадки "
    "запрещены.\n"
    "3. Если ответа в контексте нет — напиши ровно одну фразу «В базе знаний нет "
    "информации по этому вопросу.» и больше ничего.\n"
    "4. В конце ответа укажи источник: скопируй целиком одну строку в квадратных "
    "скобках, стоящую в начале использованного чанка.\n\n"
    "Пример 1 — ответ есть в контексте:\n"
    "Вопрос: «Как stdio-транспорт запускает MCP-сервер и как они обмениваются "
    "сообщениями?»\n"
    "Ответ: «Stdio-транспорт запускает сервер как локальный подпроцесс: клиент "
    "пишет JSON-сообщения в stdin сервера и читает ответы из stdout. "
    "[04-mcp.md › Архитектура: клиент, сервер, транспорт › Транспорт stdio]»\n\n"
    "Пример 2 — ответа в контексте нет:\n"
    "Вопрос: «Сколько стоит премиум-подписка на курс?»\n"
    "Ответ: «В базе знаний нет информации по этому вопросу.»"
)

# Свип sampling-параметров (оси «качество»): детерминированность для фактов.
# У модели нет параметров в Modelfиле, поэтому явные значения — это настройка
# относительно дефолтов движка, а не относительно Modelfile.
SWEEP: list[tuple[str, str, dict, float]] = [
    (
        "sweep-greedy",
        "greedy: temperature 0.0 (жадный выбор токена)",
        {"temperature": 0.0, "num_ctx": NUM_CTX},
        0.0,
    ),
    (
        "sweep-strict",
        "strict: temperature 0.1 · top_p 0.8 · top_k 20 · repeat_penalty 1.05",
        {
            "temperature": 0.1,
            "top_p": 0.8,
            "top_k": 20,
            "repeat_penalty": 1.05,
            "num_ctx": NUM_CTX,
        },
        0.1,
    ),
    (
        "sweep-loose",
        "loose: temperature 0.5 · top_p 0.95 (негативный контроль)",
        {"temperature": 0.5, "top_p": 0.95, "num_ctx": NUM_CTX},
        0.5,
    ),
]

def build_context_citable(hits: list[tuple[dict, float]]) -> str:
    """Контекст для P2: каждый чанк ПОМЕЧЕН готовой строкой-источником —
    модель копирует её в конец ответа, а не сочинит «[1 › раздел]».

    Формат строки совпадает с примером в P2_RULES (тот же разделитель « › »),
    чтобы правило 4 и пример указывали на один и тот же шаблон."""
    parts = []
    for c, _ in hits:
        parts.append(f"[{c['doc']} › {heading_of(c)}]\n{c['text']}")
    return "\n\n".join(parts)


PROMPTS: list[tuple[str, str, str, object]] = [
    ("p1", "P1: механические правила", P1_RULES, build_context),
    ("p2", "P2: правила + копируемые источники + few-shot", P2_RULES, build_context_citable),
]


# --------------------------------------------------------------------------- #
# Вызов Ollama с ПРОИЗВОЛЬНЫМИ options (в day-3 options фиксированы CFG).
# --------------------------------------------------------------------------- #


def ollama_call(model: str, messages: list[dict], options: dict) -> dict:
    """POST /api/chat с явными options (temperature/top_p/top_k/repeat_penalty/
    num_ctx/num_predict). Метрики скорости — нативные поля ответа Ollama."""
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "keep_alive": KEEP_ALIVE,
        "options": {"num_predict": MAX_TOKENS, **options},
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
            eval_toks = data.get("eval_count")
            eval_sec = (data.get("eval_duration") or 0) / 1e9
            tps = eval_toks / eval_sec if eval_toks and eval_sec > 0 else None
            return {
                "answer": answer,
                "wall": wall,
                "prompt_toks": data.get("prompt_eval_count"),
                "eval_toks": eval_toks,
                "tps": tps,
                "load_sec": (data.get("load_duration") or 0) / 1e9,
                "retries": retries,
                "error": None,
            }
        except (requests.RequestException, LlmRetryableError) as exc:
            if attempt == 2:
                return {
                    "answer": "", "wall": None, "prompt_toks": None, "eval_toks": None,
                    "tps": None, "load_sec": None, "retries": retries,
                    "error": str(exc)[:200],
                }
            retries += 1
            print(f"      [сбой вызова {model}, повтор через 2 с: {exc}]")
            time.sleep(2)
    raise LlmFatalError("unreachable")


def build_messages(system: str, question: str, context: str) -> list[dict]:
    """Формат user-сообщения дословно из day-3 (отличается только system)."""
    return [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": f"Контекст из базы знаний:\n\n{context}\n\nВопрос: {question}",
        },
    ]


# --------------------------------------------------------------------------- #
# Ресурсы: /api/ps (VRAM и сплит CPU/GPU), /api/tags (диск), nvidia-smi, unload.
# --------------------------------------------------------------------------- #


def ps_models() -> list[dict]:
    try:
        return requests.get(f"{CFG['ollama_url']}/api/ps", timeout=5).json().get("models", [])
    except (requests.RequestException, ValueError):
        return []


def disk_size_gb(model: str) -> float | None:
    try:
        models = requests.get(f"{CFG['ollama_url']}/api/tags", timeout=5).json().get("models", [])
    except (requests.RequestException, ValueError):
        return None
    for m in models:
        if m.get("name") == model or m.get("model") == model:
            return m["size"] / 1e9
    return None


def gpu_mem_mb() -> tuple[int, int] | None:
    """nvidia-smi: (used, total) в МБ по первому GPU; None — если утилиты нет."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
        used, total = out.splitlines()[0].split(",")
        return int(used), int(total)
    except Exception:
        return None


def unload_all() -> None:
    """Выгрузить все резидентные модели (POST /api/generate с keep_alive: 0 —
    способ для Ollama 0.40.x; DELETE /api/generate здесь даёт 405), чтобы
    измерения idle-VRAM и загрузки каждой модели были детерминированы."""
    resident = ps_models()
    for m in resident:
        try:
            requests.post(
                f"{CFG['ollama_url']}/api/generate",
                json={"model": m["model"], "keep_alive": 0},
                timeout=30,
            )
        except requests.RequestException:
            pass
    time.sleep(2)
    if ps_models():
        print("    [!] не удалось выгрузить резидентные модели — измерения VRAM могут быть смещены")


def gpu_split(size: float | None, vram: float | None) -> str | None:
    """Сплит CPU/GPU из полей /api/ps (поля processor в 0.40.x нет): доля
    size_vram от size — это часть модели, resident в VRAM."""
    if not size or vram is None:
        return None
    if vram >= size * 0.999:
        return "100% GPU"
    if vram > 0:
        gpu = 100 * vram / size
        return f"{gpu:.0f}% GPU / {100 - gpu:.0f}% CPU"
    return "100% CPU"


def measure_resources(model: str, options: dict, label: str) -> dict:
    """Ресурсный портрет конфигурации: выгрузить всё → idle GPU → загрузить модель
    (холодный старт = load_duration) → /api/ps (память, VRAM, сплит CPU/GPU)."""
    unload_all()
    idle = gpu_mem_mb()
    res = ollama_call(model, [{"role": "user", "content": "Привет! Ответь одним словом."}], options)
    entry = next(
        (m for m in ps_models() if m.get("model") == model or m.get("name") == model), None
    )
    loaded = gpu_mem_mb()
    size = entry["size"] if entry else None
    vram = entry.get("size_vram") if entry else None
    info = {
        "model": model,
        "label": label,
        "num_ctx": options.get("num_ctx", NUM_CTX),
        "ctx_allocated": entry.get("context_length") if entry else None,
        "disk_gb": disk_size_gb(model),
        "mem_gb": (size / 1e9) if size else None,
        "vram_gb": (vram / 1e9) if vram is not None else None,
        "processor": gpu_split(size, vram),
        "cold_start_s": res.get("load_sec") or None,
        "gpu_idle_mb": idle[0] if idle else None,
        "gpu_total_mb": idle[1] if idle else None,
        "gpu_loaded_mb": loaded[0] if loaded else None,
    }
    gpu_note = ""
    if idle and loaded:
        gpu_note = f" · nvidia-smi: {idle[0] / 1024:.1f} → {loaded[0] / 1024:.1f} ГБ из {idle[1] / 1024:.1f}"
    print(
        f"    {label}: диск {info['disk_gb']:.1f} ГБ · память модели "
        f"{(info['mem_gb'] or 0):.1f} ГБ (в VRAM {(info['vram_gb'] or 0):.1f}) · "
        f"{info['processor'] or '—'} · ctx выделен {info['ctx_allocated']} · холодный старт "
        f"{(info['cold_start_s'] or 0):.1f} с{gpu_note}"
    )
    return info


# --------------------------------------------------------------------------- #
# Прогон конфигурации: 12 вопросов × runs, авточеки day-3, записи records.
# --------------------------------------------------------------------------- #


def eval_config(
    stage_key: str,
    label: str,
    model: str,
    system: str,
    options: dict,
    runs: int,
    cases: list[dict],
    index: dict,
    embedder,
    context_builder=build_context,
) -> list[dict]:
    print(f"\n{SUB}\n  Конфигурация: {label}\n{SUB}")
    records: list[dict] = []
    for case in cases:
        q = case["question"]
        is_extra = bool(case.get("expect_refusal"))
        src = case.get("source")
        print(f"\n  {case['id']}: «{short(q, 90)}»")

        # Поиск — как в day-3: один и тот же локальный e5-поиск на вопрос.
        hits = retrieve(index["chunks"], embedder.embed_query(q), TOP_K)
        context = context_builder(hits)
        messages = build_messages(system, q, context)

        run_infos: list[dict] = []
        for run_no in range(1, runs + 1):
            res = ollama_call(model, messages, options)
            rec = {
                "model": stage_key,
                "question_id": case["id"],
                "run": run_no,
                **{k: res.get(k) for k in
                   ("answer", "wall", "prompt_toks", "eval_toks", "tps", "retries", "error")},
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

        if is_extra:
            marks = " · ".join(
                ("отказ" if r["refusal"] else "ответ") if not r["error"] else "ошибка"
                for r in run_infos
            )
            ok_refusals = sum(1 for r in run_infos if r["refusal"])
            print(f"      отказы {ok_refusals}/{runs} ({marks})")
        else:
            fact_marks = " · ".join(
                f"{r['facts_ok']}/{r['facts_total']}" if not r["error"] else "ошибка"
                for r in run_infos
            )
            cites_ok = sum(1 for r in run_infos if r["cites"])
            print(f"      факты {fact_marks} · источник {cites_ok}/{runs}")
        ok_walls = [r["wall"] for r in run_infos if r["wall"] is not None]
        if ok_walls:
            print(f"      время: {fmt_med(ok_walls, '{:.1f}')} с (медиана)"
                  + (f" · {short(run_infos[0]['answer'], 150)}" if run_infos[0]["answer"] else ""))
    return records


# --------------------------------------------------------------------------- #
# Агрегация и выбор конфигураций.
# --------------------------------------------------------------------------- #


def stage_stats(records: list[dict], stage_key: str, runs: int) -> dict:
    """Агрегация через _model_stats из day-3 (записи помечены ключом стадии)."""
    return d3._model_stats(records, stage_key, runs, 0, 0)


def config_score(stats: dict) -> int:
    """Прозрачная формула выбора: факты + 3×отказы + цитаты.

    Отказ весит 3: галлюцинация на вне-корпусном вопросе опаснее неполного
    ответа (вывод day-3 про QX2). Максимум = 16×runs + 3×2×runs + 10×runs."""
    return sum(stats["facts_run_med"]) + 3 * sum(stats["refusal_med"]) + sum(stats["cites_med"])


def print_stage_summary(label: str, stats: dict, runs: int, n_facts: int, n_main: int, n_extra: int) -> None:
    print(
        f"      {label}: факты {fmt_med(stats['facts_run_med'], '{:.0f}')}/{n_facts}"
        f" ({min(stats['facts_run_med']):.0f}…{max(stats['facts_run_med']):.0f} между прогонами)"
        f" · все-вопросы {fmt_med(stats['all_facts_med'], '{:.0f}')}/{n_main}"
        f" · цитаты {fmt_med(stats['cites_med'], '{:.0f}')}/{n_main}"
        f" · отказы {fmt_med(stats['refusal_med'], '{:.0f}')}/{n_extra}"
        f" · время {fmt_med(stats['walls'], '{:.1f}')} с"
        f" · {fmt_med(stats['tps'], '{:.0f}')} ток/с"
        f" · ошибок {stats['errors']}"
    )


def pick_best(stages: dict, keys: list[str]) -> str:
    """Выбор конфигурации: score ↓, затем temperature ↑ (детерминированность),
    затем скорость ↓. Печатает таблицу кандидатов и решение."""
    def sort_key(key: str):
        s = stages[key]
        return (-config_score(s["stats"]), s.get("temperature", 1.0),
                -(statistics.median(s["stats"]["tps"]) if s["stats"]["tps"] else 0))

    ranked = sorted(keys, key=sort_key)
    for key in keys:
        s = stages[key]
        print(f"      {key:<14}: скор {config_score(s['stats']):>3}  ({s['label']})")
    winner = ranked[0]
    print(f"      → выбрано: {winner} — {stages[winner]['label']}")
    return winner


# --------------------------------------------------------------------------- #
# Сводка ДО/ПОСЛЕ.
# --------------------------------------------------------------------------- #


def _fmt_v(x, pattern: str, suffix: str = "") -> str:
    return "—" if x is None else pattern.format(x) + suffix


def print_summary(order: list[tuple[str, dict]], resources: dict, runs: int, n_facts: int, n_main: int, n_extra: int) -> None:
    print("\n" + LINE)
    print("[8] Сводка ДО / ПОСЛЕ — качество · скорость · ресурсы")
    print(LINE)
    if runs > 1:
        print(f"\n    качество: медиана прогона из {runs} прогонов · "
              f"{n_main + n_extra} вопросов ({n_main} корпусных + {n_extra} вне-корпусных)")

    print("\n  КАЧЕСТВО")
    print(f"    {'конфигурация':<44}{'факты':>8}{'все-в':>8}{'цитаты':>8}{'отказы':>8}")
    for label, stage in order:
        s = stage["stats"]
        print(
            f"    {label:<44}"
            f"{fmt_med(s['facts_run_med'], '{:.0f}'):>6}/{n_facts:<2}"
            f"{fmt_med(s['all_facts_med'], '{:.0f}'):>6}/{n_main:<2}"
            f"{fmt_med(s['cites_med'], '{:.0f}'):>6}/{n_main:<2}"
            f"{fmt_med(s['refusal_med'], '{:.0f}'):>6}/{n_extra:<2}"
        )
    spreads = " · ".join(
        f"{lbl.split('·')[0].strip()}: {min(st['stats']['facts_run_med']):.0f}…{max(st['stats']['facts_run_med']):.0f}"
        for lbl, st in order
    )
    print(f"    разброс факт-скора между прогонами — {spreads}")

    print("\n  СКОРОСТЬ (медианы успешных вызовов)")
    print(f"    {'конфигурация':<44}{'время':>8}{'ток/с':>8}{'ток.выход':>10}")
    for label, stage in order:
        s = stage["stats"]
        print(
            f"    {label:<44}"
            f"{fmt_med(s['walls'], '{:.1f}'):>7} с"
            f"{fmt_med(s['tps'], '{:.0f}'):>8}"
            f"{fmt_med(s['eval_toks'], '{:.0f}'):>10}"
        )

    print("\n  РЕСУРСЫ (память и VRAM — /api/ps, диск — /api/tags, холодный старт — load_duration)")
    print(f"    {'конфигурация':<44}{'диск':>8}{'память':>9}{'VRAM':>8}{'CPU/GPU':>18}{'старт':>8}")
    for label, stage in order:
        r = resources.get(stage["res_key"])
        if r is None:
            print(f"    {label:<44}{'—':>8}{'—':>9}{'—':>8}{'—':>18}{'—':>8}")
            continue
        print(
            f"    {label:<44}"
            f"{_fmt_v(r['disk_gb'], '{:.1f}', ' ГБ'):>8}"
            f"{_fmt_v(r['mem_gb'], '{:.1f}', ' ГБ'):>9}"
            f"{_fmt_v(r['vram_gb'], '{:.1f}', ' ГБ'):>8}"
            f"{(r['processor'] or '—'):>18}"
            f"{_fmt_v(r['cold_start_s'], '{:.1f}', ' с'):>8}"
        )
    if any(r.get("gpu_idle_mb") for r in resources.values()):
        first = next(r for r in resources.values() if r.get("gpu_idle_mb"))
        print(
            f"    nvidia-smi: GPU {first['gpu_idle_mb'] / 1024:.1f} ГБ занято до загрузки "
            f"(десктоп Windows) · всего {first['gpu_total_mb'] / 1024:.1f} ГБ"
        )


# --------------------------------------------------------------------------- #
# Демо-режим --question: ДО и ПОСЛЕ на одном вопросе.
# --------------------------------------------------------------------------- #


def load_winner_defaults() -> dict:
    """Конфигурация ПОСЛЕ из свежего results/*.json полного прогона (поле winner);
    если прогонов не было — фиксированные значения по умолчанию."""
    default = {
        "params": {"temperature": 0.1, "top_p": 0.8, "top_k": 20, "repeat_penalty": 1.05},
        "prompt_key": "p2",
        "system": P2_RULES,
        "context_builder": "citable",
        "num_ctx": NUM_CTX_TIGHT,
    }
    if not RESULTS_DIR.exists():
        return default
    files = sorted(RESULTS_DIR.glob("tune_*.json"))
    if not files:
        return default
    try:
        data = json.loads(files[-1].read_text(encoding="utf-8"))
        winner = data.get("winner")
        if not winner:
            return default
        return {
            "params": winner.get("params", default["params"]),
            "prompt_key": winner.get("prompt_key", "p2"),
            "system": winner.get("system", default["system"]),
            "context_builder": winner.get("context_builder", "citable"),
            "num_ctx": winner.get("num_ctx", NUM_CTX_TIGHT),
        }
    except (ValueError, OSError):
        return default


def demo_single_question(question: str, index: dict, embedder) -> None:
    print("\n" + LINE)
    print(f"[демо] Вопрос: «{question}»")
    print(LINE)

    t0 = time.perf_counter()
    hits = retrieve(index["chunks"], embedder.embed_query(question), TOP_K)
    print(f"\n  Поиск (локально, как в day-3): топ-{TOP_K} за {(time.perf_counter() - t0) * 1000:.0f} мс")
    for rank, (c, s) in enumerate(hits, start=1):
        print(f"   {rank}. [{s:.3f}] {c['doc']} · {heading_of(c)}")

    winner = load_winner_defaults()
    ctx_after = build_context_citable if winner["context_builder"] == "citable" else build_context
    params_str = " · ".join(f"{k}={v}" for k, v in winner["params"].items())

    print("\n  ── ДО (Q4_K_M · temp 0.2 · промпт week-5/day-2 · ctx 4096) " + "─" * 10)
    res = ollama_call(
        BASE_MODEL,
        build_messages(SYSTEM_RAG, question, build_context(hits)),
        {"temperature": 0.2, "num_ctx": NUM_CTX},
    )
    print(indent(res["answer"], "    │ "))
    _print_call_metrics(res)

    print(f"\n  ── ПОСЛЕ ({winner['prompt_key']} · {params_str} · ctx {winner['num_ctx']}) " + "─" * 10)
    res = ollama_call(
        BASE_MODEL,
        build_messages(winner["system"], question, ctx_after(hits)),
        {**winner["params"], "num_ctx": winner["num_ctx"]},
    )
    print(indent(res["answer"], "    │ "))
    _print_call_metrics(res)


def _print_call_metrics(res: dict) -> None:
    if res["error"]:
        print(f"    [ОШИБКА] {res['error']}")
        return
    tps = "—" if res["tps"] is None else f"{res['tps']:.0f} ток/с"
    print(
        f"    время: {res['wall']:.1f} с · токены: {res['prompt_toks']} вход / "
        f"{res['eval_toks']} выход · скорость: {tps}"
    )


# --------------------------------------------------------------------------- #
# Сохранение артефактов.
# --------------------------------------------------------------------------- #


def save_results(stages: dict, resources: dict, winner: dict, runs: int, args) -> Path:
    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = RESULTS_DIR / f"tune_{stamp}.json"
    payload = {
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": {
            "runs": runs, "top_k": TOP_K, "max_tokens": MAX_TOKENS,
            "questions": str(QUESTIONS_PATH), "index": str(DEFAULT_INDEX),
            "no_quant": args.no_quant, "limit": args.limit,
        },
        "winner": winner,
        "stages": {
            key: {
                "label": st["label"], "model": st["model"], "options": st["options"],
                "system": st["system"], "stats": {
                    k: v for k, v in st["stats"].items() if k != "facts_run_med"
                },
            }
            for key, st in stages.items() if st.get("stats")
        },
        "resources": resources,
        "records": [rec for st in stages.values() for rec in st.get("records", [])],
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Week 6 Day 4 — параметры, промпт и квантование локальной LLM: ДО/ПОСЛЕ"
    )
    parser.add_argument("--question", help="демо-режим: один вопрос, конфигурации ДО и ПОСЛЕ")
    parser.add_argument("--index", default=str(DEFAULT_INDEX), help="путь к индексу week-5/day-1")
    parser.add_argument("--runs", type=int, default=RUNS_DEFAULT, help="прогонов на конфигурацию (по умолчанию 3)")
    parser.add_argument("--limit", type=int, default=0, help="взять первые N вопросов (для быстрых тестов)")
    parser.add_argument("--no-quant", action="store_true", help="пропустить стадию квантования")
    parser.add_argument("--ollama-url", default="http://localhost:11434", help="адрес сервера Ollama")
    args = parser.parse_args()

    CFG.update(ollama_url=args.ollama_url)
    runs = max(1, args.runs)

    print("Week 6 · Day 4 — Настройка параметров, промпт под задачу и квантование локальной LLM")

    print("\n" + LINE)
    print("[1] Окружение")
    print(LINE)
    index = load_index(Path(args.index))
    print(f"    индекс: {args.index} · чанков: {len(index['chunks'])}")
    cases = load_questions(Path(QUESTIONS_PATH), EXTRA_QUESTIONS_PATH)
    if args.limit:
        cases = cases[: args.limit]
    n_main = sum(1 for c in cases if not c.get("expect_refusal"))
    n_extra = len(cases) - n_main
    n_facts_total = sum(len(c.get("expected_facts") or []) for c in cases if not c.get("expect_refusal"))
    print(f"    вопросов: {len(cases)} ({n_main} корпусных + {n_extra} вне-корпусных) × {runs} прогон(а) на конфигурацию")
    print(f"    формулы: скор выбора = факты + 3×отказы + цитаты · потолок генерации {MAX_TOKENS} токенов")

    check_ollama(args.ollama_url, BASE_MODEL)
    quant_available = []
    for key, name in QUANT_MODELS:
        if args.no_quant:
            break
        size = disk_size_gb(name)
        if size is None:
            print(f"    [!] {name} не установлен — стадия квантования {key} будет пропущена "
                  f"(докачать: ollama pull {name})")
        else:
            quant_available.append((key, name))
            print(f"    [OK] {name} установлен ({size:.1f} ГБ)")

    embedder = d3.QueryEmbedder(index["embedding"]["model"])

    if args.question:
        demo_single_question(args.question, index, embedder)
        print("\nГотово.")
        return

    stages: dict[str, dict] = {}
    resources: dict[str, dict] = {}
    all_records: list[dict] = []

    def register(key: str, label: str, model: str, system: str, options: dict,
                 records: list[dict], temperature: float = 1.0, res_key: str | None = None) -> None:
        stages[key] = {
            "label": label, "model": model, "options": options, "system": system,
            "temperature": temperature, "res_key": res_key or key,
            "records": records, "stats": stage_stats(records, key, runs),
        }
        all_records.extend(records)

    # ------------------------------------------------------------------ #
    print("\n" + LINE)
    print("[2] Ресурсы ДО: Q4_K_M · temp 0.2 · ctx 4096 (конфигурация day-3)")
    print(LINE)
    base_opts = {"temperature": 0.2, "num_ctx": NUM_CTX}
    resources["base"] = measure_resources(BASE_MODEL, base_opts, "ДО (Q4_K_M · ctx 4096)")

    # ------------------------------------------------------------------ #
    print("\n" + LINE)
    print(f"[3] ДО: базлайн day-3 — Q4_K_M · temp 0.2 · промпт week-5/day-2 · ctx {NUM_CTX}")
    print(LINE)
    recs = eval_config("base", "ДО: temp 0.2, P0, ctx 4096", BASE_MODEL, SYSTEM_RAG,
                       base_opts, runs, cases, index, embedder)
    register("base", "ДО: temp 0.2 · P0 · ctx 4096", BASE_MODEL, SYSTEM_RAG, base_opts,
             recs, temperature=0.2, res_key="base")
    print_stage_summary("ДО", stages["base"]["stats"], runs, n_facts_total, n_main, n_extra)

    # ------------------------------------------------------------------ #
    print("\n" + LINE)
    print("[4] Настройка параметров: свип sampling-конфигураций (промпт P0, Q4_K_M)")
    print(LINE)
    for key, label, opts, temp in SWEEP:
        recs = eval_config(key, label, BASE_MODEL, SYSTEM_RAG, opts, runs, cases, index, embedder)
        register(key, label, BASE_MODEL, SYSTEM_RAG, opts, recs, temperature=temp, res_key="base")
        print_stage_summary(label, stages[key]["stats"], runs, n_facts_total, n_main, n_extra)

    print(f"\n  Выбор параметров (скор = факты + 3×отказы + цитаты, максимум {(n_facts_total + 3 * 2 + n_main) * runs}):")
    params_winner = pick_best(stages, ["base"] + [k for k, _, _, _ in SWEEP])
    params_opts = stages[params_winner]["options"]
    params_temp = stages[params_winner]["temperature"]

    # ------------------------------------------------------------------ #
    print("\n" + LINE)
    print(f"[5] Промпт под задачу (параметры-победитель: {params_winner})")
    print(LINE)
    print("    Слабые места day-3, которые лечим: честный отказ 0/2, цитаты 7/10,")
    print("    подмешивание общих знаний (QX1). P0 = параметры-победитель без смены промпта.")
    prompt_keys = ["p1", "p2"]
    for key, label, system, builder in PROMPTS:
        recs = eval_config(key, label, BASE_MODEL, system, params_opts, runs, cases,
                           index, embedder, context_builder=builder)
        register(key, label, BASE_MODEL, system, params_opts, recs,
                 temperature=params_temp, res_key="base")
        print_stage_summary(label, stages[key]["stats"], runs, n_facts_total, n_main, n_extra)

    print("\n  Выбор промпта (P0 = стадия-победитель параметров):")
    prompt_winner = pick_best(stages, [params_winner] + prompt_keys)
    prompt_system = stages[prompt_winner]["system"]
    prompt_builder = next(
        (b for k, _, _, b in PROMPTS if k == prompt_winner), build_context
    )
    prompt_key = prompt_winner if prompt_winner in ("p1", "p2") else "P0"

    # ------------------------------------------------------------------ #
    print("\n" + LINE)
    print("[6] Ресурсный параметр: num_ctx 4096 → 2048 (KV-кэш, критично для VRAM)")
    print(LINE)
    tight_opts = {**params_opts, "num_ctx": NUM_CTX_TIGHT}
    max_prompt = max(
        (r["prompt_toks"] for st in stages.values() for r in st["records"]
         if r.get("prompt_toks") is not None),
        default=0,
    )
    print(f"    максимум входных токенов в прогонах: {max_prompt} + потолок {MAX_TOKENS} = "
          f"{max_prompt + MAX_TOKENS} (при ctx {NUM_CTX_TIGHT})")
    if max_prompt + MAX_TOKENS <= NUM_CTX_TIGHT:
        probe_recs = eval_config("ctx-probe", f"проверка: {params_opts} · ctx {NUM_CTX_TIGHT}", BASE_MODEL,
                                 prompt_system, tight_opts, 1, cases, index, embedder,
                                 context_builder=prompt_builder)
        probe_max = max((r["prompt_toks"] for r in probe_recs if r.get("prompt_toks") is not None), default=0)
        ref_max = max(
            (r["prompt_toks"] for r in stages[prompt_winner]["records"]
             if r.get("prompt_toks") is not None),
            default=0,
        )
        if probe_recs and all(not r["error"] for r in probe_recs) and probe_max >= ref_max - 5:
            final_ctx = NUM_CTX_TIGHT
            print(f"    [OK] усечения нет (вход {probe_max} против {ref_max} при ctx 4096) — "
                  f"итоговый num_ctx = {final_ctx}")
        else:
            final_ctx = NUM_CTX
            print(f"    [!] при ctx {NUM_CTX_TIGHT} ответы деградировали/усеклись — итоговый num_ctx = {final_ctx}")
    else:
        final_ctx = NUM_CTX
        print(f"    [!] промпт не влезает в ctx {NUM_CTX_TIGHT} — итоговый num_ctx = {final_ctx}")

    resources["final"] = measure_resources(
        BASE_MODEL, {**params_opts, "num_ctx": final_ctx},
        f"ПОСЛЕ (Q4_K_M · ctx {final_ctx})",
    )

    # ------------------------------------------------------------------ #
    final_opts = {**params_opts, "num_ctx": final_ctx}
    if quant_available:
        print("\n" + LINE)
        print("[7] Квантование: q4_0 и q8_0 против Q4_K_M (лучшая конфигурация параметров и промпта)")
        print(LINE)
    params_short = params_winner.replace("sweep-", "").replace("base", "temp 0.2")
    for key, name in quant_available:
        resources[key] = measure_resources(name, final_opts, f"{key} ({name} · ctx {final_ctx})")
        label = f"{key}: {name} · {params_short} · {prompt_key} · ctx {final_ctx}"
        recs = eval_config(key, label, name, prompt_system, final_opts, runs, cases,
                           index, embedder, context_builder=prompt_builder)
        register(key, label, name, prompt_system, final_opts, recs,
                 temperature=params_temp, res_key=key)
        print_stage_summary(label, stages[key]["stats"], runs, n_facts_total, n_main, n_extra)

    # ------------------------------------------------------------------ #
    order: list[tuple[str, dict]] = [
        ("ДО · temp 0.2 · P0 · ctx 4096", stages["base"]),
        (f"+ параметры · {params_winner.replace('sweep-', '')}", stages[params_winner]),
        (f"+ промпт · {prompt_key}", stages[prompt_winner]),
        (f"ПОСЛЕ итог · Q4_K_M · ctx {final_ctx}",
         {**stages[prompt_winner], "res_key": "final"}),
    ]
    for key, _ in quant_available:
        order.append((f"квантование {key} · ctx {final_ctx}", stages[key]))
    print_summary(order, resources, runs, n_facts_total, n_main, n_extra)
    print(
        f"\n    «ПОСЛЕ итог» — та же конфигурация, что «+ промпт», при num_ctx {final_ctx} "
        f"(усечение проверено пробным прогоном); num_ctx меняет память, но не качество."
    )

    # ------------------------------------------------------------------ #
    winner_payload = {
        "params_key": params_winner,
        "params": {k: v for k, v in params_opts.items() if k != "num_ctx"},
        "prompt_key": prompt_key,
        "system": prompt_system,
        "context_builder": "citable" if prompt_key == "p2" else "plain",
        "num_ctx": final_ctx,
        "model": BASE_MODEL,
    }
    out = save_results(stages, resources, winner_payload, runs, args)
    print(f"\n  Результаты сохранены: {out}")
    print("\nГотово.")


if __name__ == "__main__":
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    main()
