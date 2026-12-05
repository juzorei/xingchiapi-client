"""Общие безопасные сигналы управления браузерным runtime."""

from __future__ import annotations

from xingchi_http import ApiError


class BrowserControlError(ApiError):
    """Базовая ошибка управления browser runtime."""

    DEFAULT_CODE = "BROWSER_CONTROL_ERROR"
    DEFAULT_MESSAGE = "Не удалось выполнить операцию управления браузером."

    def __init__(
        self,
        message: str | None = None,
        *,
        status: int | None = None,
        code: int | str | None = None,
        uncertain: bool = False,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(
            message if message is not None else self.DEFAULT_MESSAGE,
            status=status,
            code=code if code is not None else self.DEFAULT_CODE,
            uncertain=uncertain,
            retry_after=retry_after,
        )


class BrowserInteractionRequired(BrowserControlError):
    """Браузеру требуется интерактивное подтверждение."""

    DEFAULT_CODE = "BROWSER_INTERACTION_REQUIRED"
    DEFAULT_MESSAGE = "Требуется интерактивное подтверждение в браузере."


class BrowserUnavailable(BrowserControlError):
    """Браузерный движок или контекст недоступен."""

    DEFAULT_CODE = "BROWSER_UNAVAILABLE"
    DEFAULT_MESSAGE = "Браузерный движок временно недоступен."


class BrowserStopped(BrowserControlError):
    """Остановка задания до отправки браузерного изменения."""

    DEFAULT_CODE = "JOB_STOPPED"
    DEFAULT_MESSAGE = "Задача остановлена до отправки операции."
