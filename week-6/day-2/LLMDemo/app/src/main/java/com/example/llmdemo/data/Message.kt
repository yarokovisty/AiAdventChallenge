package com.example.llmdemo.data

/** Метрики одного ответа локальной модели — те же поля, что в week-6/day-1. */
data class ResponseMetrics(
    val latencyMs: Long,
    val promptTokens: Int?,
    val completionTokens: Int?,
    /** ток/с — приближённо: completion_tokens / wall-время (у OpenAI-совместимого
     *  endpoint Ollama нет поля eval_duration, как у нативного /api/chat). */
    val tokensPerSecond: Double?,
)

data class Message(
    val content: String,
    val isFromUser: Boolean,
    val metrics: ResponseMetrics? = null,
)
