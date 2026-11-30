#!/usr/bin/env python3
"""Week 6 · Day 1 — Локальная LLM: Ollama + qwen2.5:3b, проверка через HTTP API.

Скрипт доказывает, что модель работает локально и отвечает на запросы:

  [1] health-check сервера  — GET /api/version, GET /api/tags;
  [2] три запроса возрастающей сложности через нативный POST /api/chat:
        простой факт → многошаговая задача → код + объяснение + пример;
  [3] тот же простой запрос через OpenAI-совместимый POST /v1/chat/completions
      (показывает, что к Ollama подходит любой OpenAI-клиент);
  [4] сводная таблица метрик: токены промпта/генерации, время, скорость ток/с.

CLI-часть задания (диалог через `ollama run`) проверена вручную — см. README.

Запуск:
    venv\\Scripts\\python.exe local_llm_check.py            # Windows
    venv/bin/python local_llm_check.py                      # Linux/macOS
    python local_llm_check.py --model llama3.2:3b           # другая модель
"""

from __future__ import annotations

import argparse
import sys
import textwrap
import time

import requests

# --- Консоль Windows: кириллица без «кракозябр» -------------------------------
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

LINE = "=" * 78


def banner(title: str) -> None:
    print(f"\n{LINE}\n{title}\n{LINE}")


# --- Три запроса возрастающей сложности ---------------------------------------

QUERIES: list[dict] = [
    {
        "label": "простой  ·  факт одним словом",
        "prompt": "Назови самую большую планету Солнечной системы. Ответь одним словом.",
        # факты — низкая температура, чтобы не «фантазировала»
        "temperature": 0.1,
        "num_predict": 60,
        "expect": ["юпитер"],  # мягкая проверка ответа
    },
    {
        "label": "средний   ·  многошаговая задача",
        "prompt": (
            "Поезд A вышел из станции в 10:00, его скорость 60 км/ч. "
            "Поезд B вышел с той же станции в 12:00, его скорость 90 км/ч, "
            "и он едет вслед за поездом A в том же направлении. "
            "Посчитай по действиям: скорость сближения поездов (км/ч); "
            "расстояние между поездами в 12:00 (км); время от 12:00 "
            "до момента, когда B догонит A (ч); момент встречи (в часах); "
            "расстояние от станции в момент встречи (км)."
        ),
        # эталон: 30 км/ч; 120 км; 4 ч; 16:00; 360 км
        "temperature": 0.2,
        "num_predict": 700,
        "expect": ["360", "16"],
    },
    {
        "label": "сложный   ·  код + объяснение + пример",
        "prompt": (
            "Ты — помощник разработчика. Сделай ровно три вещи:\n"
            "1) напиши на Python функцию is_palindrome(s), которая возвращает "
            "True, если строка читается одинаково в обе стороны, игнорируя "
            "регистр и все символы, кроме букв и цифр;\n"
            "2) объясни в одном-двух предложениях, как она работает;\n"
            "3) приведи ровно один пример вызова с ожидаемым результатом."
        ),
        "temperature": 0.3,
        "num_predict": 500,
        "expect": ["def", "is_palindrome"],
    },
]


# --- HTTP-обёртки над Ollama ---------------------------------------------------

def check_server(base_url: str, model: str) -> None:
    """[1] Сервер жив, версия получена, модель установлена."""
    try:
        version = requests.get(f"{base_url}/api/version", timeout=5).json()["version"]
        models = requests.get(f"{base_url}/api/tags", timeout=5).json().get("models", [])
    except requests.RequestException as exc:
        print(f"  [ОШИБКА] Сервер Ollama недоступен по адресу {base_url}: {exc}")
        print("           Установи Ollama и запусти сервис (приложение или `ollama serve`).")
        sys.exit(1)

    print(f"  [OK] Сервер Ollama жив: {base_url} (версия {version})")
    if not models:
        print(f"  [ОШИБКА] Моделей нет. Выполни: ollama pull {model}")
        sys.exit(1)
    for m in models:
        size_gb = m.get("size", 0) / 1e9
        print(f"    модель: {m['name']:<16} {size_gb:5.1f} ГБ")
    if not any(m["name"] == model for m in models):
        print(f"  [ОШИБКА] Модель {model} не установлена. Выполни: ollama pull {model}")
        sys.exit(1)


def chat_native(base_url: str, model: str, q: dict) -> dict:
    """[2] Нативный API: POST /api/chat, stream=False, с метриками из ответа."""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": q["prompt"]}],
        "stream": False,
        "options": {"temperature": q["temperature"], "num_predict": q["num_predict"]},
    }
    t0 = time.perf_counter()
    data = requests.post(f"{base_url}/api/chat", json=payload, timeout=600).json()
    wall = time.perf_counter() - t0

    answer = (data.get("message") or {}).get("content", "").strip()
    prompt_toks = data.get("prompt_eval_count")
    eval_toks = data.get("eval_count")
    eval_sec = (data.get("eval_duration") or 0) / 1e9
    tps = eval_toks / eval_sec if eval_toks and eval_sec > 0 else None
    load_sec = (data.get("load_duration") or 0) / 1e9

    print_answer(q["label"], "POST /api/chat", answer, q["expect"])
    if load_sec > 0.1:
        print(f"          (первый запрос: {load_sec:.1f} с заняла загрузка модели в память)")
    print_metrics(wall, prompt_toks, eval_toks, tps)
    return {
        "label": q["label"], "endpoint": "/api/chat", "wall": wall,
        "prompt_toks": prompt_toks, "eval_toks": eval_toks, "tps": tps,
    }


def chat_openai(base_url: str, model: str, q: dict) -> dict:
    """[3] OpenAI-совместимый API: POST /v1/chat/completions."""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": q["prompt"]}],
        "temperature": q["temperature"],
        "max_tokens": q["num_predict"],
    }
    t0 = time.perf_counter()
    data = requests.post(
        f"{base_url}/v1/chat/completions", json=payload, timeout=600
    ).json()
    wall = time.perf_counter() - t0

    answer = data["choices"][0]["message"]["content"].strip()
    usage = data.get("usage") or {}
    prompt_toks = usage.get("prompt_tokens")
    eval_toks = usage.get("completion_tokens")
    # у OpenAI-совместимого ответа нет eval_duration — скорость оцениваем по стену
    tps = eval_toks / wall if eval_toks else None

    print_answer(q["label"], "POST /v1/chat/completions", answer, q["expect"])
    print_metrics(wall, prompt_toks, eval_toks, tps, approx=True)
    return {
        "label": "простой (OpenAI-совместимый)", "endpoint": "/v1/chat/completions",
        "wall": wall, "prompt_toks": prompt_toks, "eval_toks": eval_toks, "tps": tps,
    }


# --- Печать ---------------------------------------------------------------------

def print_answer(label: str, endpoint: str, answer: str, expect: list[str]) -> None:
    print(f"\n  {label}")
    print(f"  {endpoint}")
    wrapped = textwrap.fill(answer, width=72, initial_indent="    │ ", subsequent_indent="    │ ")
    print(wrapped)
    if expect:
        low = answer.lower()
        found = [e for e in expect if e.lower() in low]
        status = "[OK] ключевые фрагменты в ответе" if len(found) == len(expect) else "[!] проверь ответ вручную"
        print(f"        {status}: {', '.join(expect)}")


def print_metrics(wall: float, prompt_toks: int | None, eval_toks: int | None,
                  tps: float | None, approx: bool = False) -> None:
    parts = [
        f"время: {wall:5.1f} с",
        f"токены промпта: {prompt_toks if prompt_toks is not None else '—'}",
        f"сгенерировано: {eval_toks if eval_toks is not None else '—'}",
    ]
    if tps is not None:
        mark = "~" if approx else ""
        parts.append(f"скорость: {tps:5.1f}{mark} ток/с")
    print("        " + "  ·  ".join(parts))


def print_summary(rows: list[dict]) -> None:
    banner("[4] Сводка по всем запросам")
    header = f"    {'запрос':<38} {'endpoint':<24} {'время':>6} {'генер.':>7} {'скорость':>10}"
    print(header)
    print("    " + "-" * (len(header) - 4))
    for r in rows:
        tps = f"{r['tps']:5.1f} т/с" if r["tps"] else "      —"
        print(f"    {r['label']:<38} {r['endpoint']:<24} {r['wall']:>4.1f} с "
              f"{(r['eval_toks'] if r['eval_toks'] is not None else '—'):>7} {tps:>10}")


# --- main ------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Проверка локальной LLM через HTTP API Ollama")
    parser.add_argument("--base-url", default="http://localhost:11434", help="адрес сервера Ollama")
    parser.add_argument("--model", default="qwen2.5:3b", help="имя модели в Ollama")
    args = parser.parse_args()

    print("Week 6 · Day 1 — Локальная LLM: установка и проверка (Ollama, HTTP API)")

    banner("[1] Health-check сервера Ollama")
    check_server(args.base_url, args.model)

    banner("[2] Три запроса разной сложности — нативный API /api/chat")
    rows = [chat_native(args.base_url, args.model, q) for q in QUERIES]

    banner("[3] Тот же простой запрос через OpenAI-совместимый /v1/chat/completions")
    rows.append(chat_openai(args.base_url, args.model, QUERIES[0]))

    print_summary(rows)

    print("\nГотово: модель работает локально и отвечает через CLI и HTTP API "
          "(CLI-диалог — см. README дня).")


if __name__ == "__main__":
    main()
