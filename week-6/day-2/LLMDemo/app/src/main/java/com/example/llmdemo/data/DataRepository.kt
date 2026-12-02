package com.example.llmdemo.data

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import android.util.Log
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/** Статус локального сервера Ollama для статус-бара UI. */
sealed interface OllamaStatus {
    data class Online(
        val version: String,
        val model: String,
        val sizeGb: Double,
    ) : OllamaStatus

    data class Offline(val reason: String) : OllamaStatus
}

data class AskResult(
    val content: String,
    val metrics: ResponseMetrics,
)

interface DataRepository {
    /** health-check: сервер жив + нужная модель скачана (нативные GET /api/version, /api/tags). */
    suspend fun checkStatus(): OllamaStatus

    /** чат с историей через OpenAI-совместимый POST /v1/chat/completions. */
    suspend fun ask(messages: List<Message>): AskResult
}

/**
 * Локальная LLM вместо облака: Ollama на хост-машине, модель qwen2.5:3b.
 *
 * Единственные отличия от версии недели 1 (облако Z.ai):
 *  - base_url: https://api.z.ai/... -> http://10.0.2.2:11434/v1
 *    (10.0.2.2 — алиас хост-машины из Android-эмулятора; Ollama слушает 127.0.0.1:11434);
 *  - model: glm-5.3 -> qwen2.5:3b;
 *  - нет заголовка Authorization: локальный сервер не требует ключа.
 * Формат запросов/ответов тот же (OpenAI-совместимый), поэтому история чата
 * и разбор ответа не изменились.
 */
class DefaultDataRepository : DataRepository {
    companion object {
        private const val BASE_URL = "http://10.0.2.2:11434"
        private const val MODEL = "qwen2.5:3b"
    }

    private val client = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)   // локальный сервер рядом: падения видны сразу
        .readTimeout(120, TimeUnit.SECONDS)    // длинные ответы на ~100 ток/с укладываются с запасом
        .writeTimeout(30, TimeUnit.SECONDS)
        .build()

    override suspend fun checkStatus(): OllamaStatus = withContext(Dispatchers.IO) {
        try {
            val version = getJson("$BASE_URL/api/version").optString("version")
            val models = getJson("$BASE_URL/api/tags").optJSONArray("models") ?: JSONArray()
            val model = (0 until models.length())
                .asSequence()
                .map { models.getJSONObject(it) }
                .firstOrNull { it.optString("name") == MODEL }
            if (model == null) {
                OllamaStatus.Offline("модель $MODEL не скачана (ollama pull $MODEL)")
            } else {
                OllamaStatus.Online(
                    version = version,
                    model = MODEL,
                    sizeGb = model.optLong("size", 0) / 1e9,
                )
            }
        } catch (e: Exception) {
            OllamaStatus.Offline("нет соединения с Ollama — запусти сервис (ollama serve)")
        }
    }

    override suspend fun ask(messages: List<Message>): AskResult = withContext(Dispatchers.IO) {
        val messagesArray = JSONArray()
        messages.forEach { msg ->
            messagesArray.put(JSONObject().apply {
                put("role", if (msg.isFromUser) "user" else "assistant")
                put("content", msg.content)
            })
        }

        val body = JSONObject().apply {
            put("model", MODEL)
            put("messages", messagesArray)
            put("stream", false)
            // 3B-модель на дефолтной temperature (0.8) уверенно галлюцинирует
            // («Юпитероиды» вместо «Юпитер») — для маленькой локальной модели
            // снижаем до 0.3, как в week-6/day-1 подбирали temperature по типу запроса
            put("temperature", 0.3)
        }.toString().toRequestBody("application/json".toMediaType())

        val request = Request.Builder()
            .url("$BASE_URL/v1/chat/completions")
            .post(body)
            .build()

        val t0 = System.nanoTime()
        val responseBody = client.newCall(request).execute().use { response ->
            val text = response.body?.string() ?: ""
            if (!response.isSuccessful) {
                throw Exception("Ollama вернул HTTP ${response.code}: ${text.take(200)}")
            }
            text
        }
        val latencyMs = (System.nanoTime() - t0) / 1_000_000

        val json = JSONObject(responseBody)
        // Ollama присылает ошибки и строкой {"error":"..."}, и объектом {"error":{"message":...}}
        if (json.has("error")) {
            val err = json.opt("error")
            val text = when (err) {
                is String -> err
                is JSONObject -> err.optString("message")
                else -> "неизвестная ошибка"
            }
            throw Exception("Ollama: $text")
        }

        val content = json.getJSONArray("choices")
            .getJSONObject(0)
            .getJSONObject("message")
            .optString("content")
            .trim()

        val usage = json.optJSONObject("usage")
        val promptTokens = usage?.optInt("prompt_tokens", -1)?.takeIf { it >= 0 }
        val completionTokens = usage?.optInt("completion_tokens", -1)?.takeIf { it >= 0 }
        val tps = completionTokens?.takeIf { latencyMs > 0 }?.let { it / (latencyMs / 1000.0) }

        AskResult(
            content = content,
            metrics = ResponseMetrics(
                latencyMs = latencyMs,
                promptTokens = promptTokens,
                completionTokens = completionTokens,
                tokensPerSecond = tps,
            ),
        ).also { result ->
            // полные ответы и метрики — в logcat (тег OllamaChat), удобно при отладке
            Log.d(
                "OllamaChat",
                "answer in ${result.metrics.latencyMs} ms: " +
                    "prompt=${result.metrics.promptTokens} completion=${result.metrics.completionTokens} " +
                    "tps=${result.metrics.tokensPerSecond}\n${result.content}",
            )
        }
    }

    private fun getJson(url: String): JSONObject {
        client.newCall(Request.Builder().url(url).build()).execute().use { response ->
            if (!response.isSuccessful) throw Exception("HTTP ${response.code}")
            return JSONObject(response.body?.string() ?: "{}")
        }
    }
}
