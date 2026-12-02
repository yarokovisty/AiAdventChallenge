package com.example.llmdemo.ui.main

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.example.llmdemo.data.AskResult
import com.example.llmdemo.data.DataRepository
import com.example.llmdemo.data.Message
import com.example.llmdemo.data.OllamaStatus
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import java.net.ConnectException
import java.net.UnknownHostException

data class ChatUiState(
    val messages: List<Message> = emptyList(),
    val inputText: String = "",
    val isLoading: Boolean = false,
    /** null — проверяем соединение; далее Online/Offline. */
    val status: OllamaStatus? = null,
)

class MainScreenViewModel(private val repository: DataRepository) : ViewModel() {
    private val _uiState = MutableStateFlow(ChatUiState())
    val uiState: StateFlow<ChatUiState> = _uiState.asStateFlow()

    init {
        refreshStatus()
    }

    fun refreshStatus() {
        viewModelScope.launch {
            _uiState.update { it.copy(status = null) }
            _uiState.update { it.copy(status = repository.checkStatus()) }
        }
    }

    fun onInputChanged(text: String) {
        _uiState.update { it.copy(inputText = text) }
    }

    fun sendMessage() {
        val text = _uiState.value.inputText.trim()
        if (text.isEmpty() || _uiState.value.isLoading) return

        val updatedMessages = _uiState.value.messages + Message(text, isFromUser = true)
        _uiState.update { it.copy(messages = updatedMessages, inputText = "", isLoading = true) }

        viewModelScope.launch {
            val response = try {
                val result: AskResult = repository.ask(updatedMessages)
                Message(
                    content = result.content.ifBlank { "(пустой ответ)" },
                    isFromUser = false,
                    metrics = result.metrics,
                )
            } catch (e: Exception) {
                Message("Ошибка: ${friendlyError(e)}", isFromUser = false)
            }
            _uiState.update { state ->
                state.copy(
                    messages = state.messages + response,
                    isLoading = false,
                )
            }
        }
    }

    /** Сетевые падения переводим в человеческую подсказку, остальное показываем как есть. */
    private fun friendlyError(e: Exception): String {
        // OkHttp может заворачивать причину в несколько слоёв — ищем корневую
        val root = generateSequence<Throwable>(e) { it.cause }.take(5).last()
        val isConnectionIssue = root is ConnectException ||
            root is UnknownHostException ||
            (root.message ?: "").contains("failed to connect", ignoreCase = true)
        return if (isConnectionIssue) {
            "нет соединения с Ollama на $OLLAMA_HOST — проверь, что сервис запущен"
        } else {
            root.message ?: e.toString()
        }
    }
}

private const val OLLAMA_HOST = "10.0.2.2:11434"
