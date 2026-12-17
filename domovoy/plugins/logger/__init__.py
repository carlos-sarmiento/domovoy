import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, ParamSpec

from domovoy.core.app_infra import AppPlugin, AppWrapper
from domovoy.core.context import inside_log_callback
from domovoy.core.utils import get_callback_name


class LogLevels(Enum):
    # TRACE is a valid Domovoy log level; omitting it meant listen_log
    # could never subscribe to messages below DEBUG.
    CRITICAL = 50
    ERROR = 40
    WARNING = 30
    INFO = 20
    DEBUG = 10
    TRACE = 5
    NOTSET = 0


P = ParamSpec("P")


@dataclass
class LoggerCallbackRegistration:
    id: str
    callback: Callable[[str], Awaitable[None]]
    minimum_log_level: LogLevels


class LoggerPlugin(AppPlugin):
    _wrapper: AppWrapper
    __log_callbacks: dict[str, LoggerCallbackRegistration]
    __running_callbacks: set[asyncio.Task[None]]

    def __init__(
        self,
        name: str,
        wrapper: AppWrapper,
    ) -> None:
        super().__init__(name, wrapper)
        self.__log_callbacks = {}
        self.__running_callbacks = set()

    def listen_log(
        self,
        minimum_log_level: LogLevels,
        callback: Callable[P, None | Awaitable[None]],
        *callback_args: P.args,
        **callback_kwargs: P.kwargs,
    ) -> str:
        instrumented_callback = self._wrapper.instrument_app_callback(callback)

        @self._wrapper.handle_exception_and_logging(callback)
        async def log_callback(callback_id: str) -> None:
            inside_log_callback.set(True)
            try:
                # Use get_callback_name so plain functions
                # (non-methods) don't raise AttributeError on ``__self__``.
                self._wrapper.logger.trace(
                    "Calling Log Callback: {callback_name}",
                    callback_name=get_callback_name(callback),
                )

                await instrumented_callback(
                    callback_id,
                    *callback_args,
                    **callback_kwargs,
                )

            finally:
                inside_log_callback.set(False)

        callback_id = f"logs-{uuid.uuid4().hex}"

        self.__log_callbacks[callback_id] = LoggerCallbackRegistration(
            id=callback_id,
            callback=log_callback,
            minimum_log_level=minimum_log_level,
        )

        return callback_id

    def cancel_callback(self, callback_id: str) -> None:
        if callback_id in self.__log_callbacks:
            self.__log_callbacks.pop(callback_id)

    def set_level(self, level: LogLevels) -> None:
        self._wrapper.logger.setLevel(level.value)

    def __run_callbacks(self, log_level: LogLevels) -> None:
        if inside_log_callback.get() is True:
            return

        for callback_registration in self.__log_callbacks.values():
            if log_level.value < callback_registration.minimum_log_level.value:
                continue

            task = asyncio.create_task(
                callback_registration.callback(callback_registration.id),  # type: ignore
            )
            self.__running_callbacks.add(task)
            # Use discard to avoid KeyError if the task is somehow
            # already absent from the set when the done-callback fires.
            task.add_done_callback(self.__running_callbacks.discard)

    def trace(
        self,
        msg: object,
        *args: object,
        exc_info: Any = None,  # noqa: ANN401
        stack_info: bool = False,
        stacklevel: int = 1,
        extra: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        self._wrapper.logger.trace(
            msg,
            *args,
            exc_info=exc_info,
            stack_info=stack_info,
            stacklevel=stacklevel,
            extra=extra,
            **kwargs,
        )
        # Dispatch to registered listen_log callbacks.
        self.__run_callbacks(LogLevels.TRACE)

    def debug(
        self,
        msg: object,
        *args: object,
        exc_info: Any = None,  # noqa: ANN401
        stack_info: bool = False,
        stacklevel: int = 1,
        extra: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        self._wrapper.logger.debug(
            msg,
            *args,
            exc_info=exc_info,
            stack_info=stack_info,
            stacklevel=stacklevel,
            extra=extra,
            **kwargs,
        )
        self.__run_callbacks(LogLevels.DEBUG)

    def info(
        self,
        msg: object,
        *args: object,
        exc_info: Any = None,  # noqa: ANN401
        stack_info: bool = False,
        stacklevel: int = 1,
        extra: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        self._wrapper.logger.info(
            msg,
            *args,
            exc_info=exc_info,
            stack_info=stack_info,
            stacklevel=stacklevel,
            extra=extra,
            **kwargs,
        )
        self.__run_callbacks(LogLevels.INFO)

    def warning(
        self,
        msg: object,
        *args: object,
        exc_info: Any = None,  # noqa: ANN401
        stack_info: bool = False,
        stacklevel: int = 1,
        extra: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        self._wrapper.logger.warning(
            msg,
            *args,
            exc_info=exc_info,
            stack_info=stack_info,
            stacklevel=stacklevel,
            extra=extra,
            **kwargs,
        )
        self.__run_callbacks(LogLevels.WARNING)

    def error(
        self,
        msg: object,
        *args: object,
        exc_info: Any = None,  # noqa: ANN401
        stack_info: bool = False,
        stacklevel: int = 1,
        extra: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        self._wrapper.logger.error(
            msg,
            *args,
            exc_info=exc_info,
            stack_info=stack_info,
            stacklevel=stacklevel,
            extra=extra,
            **kwargs,
        )
        self.__run_callbacks(LogLevels.ERROR)

    def exception(
        self,
        msg: object,
        *args: object,
        exc_info: Any = None,  # noqa: ANN401
        stack_info: bool = False,
        stacklevel: int = 1,
        extra: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        self._wrapper.logger.exception(
            msg,
            *args,
            exc_info=exc_info,
            stack_info=stack_info,
            stacklevel=stacklevel,
            extra=extra,
            **kwargs,
        )
        # exception() is at ERROR severity.
        self.__run_callbacks(LogLevels.ERROR)

    def critical(
        self,
        msg: object,
        *args: object,
        exc_info: Any = None,  # noqa: ANN401
        stack_info: bool = False,
        stacklevel: int = 1,
        extra: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        self._wrapper.logger.critical(
            msg,
            *args,
            exc_info=exc_info,
            stack_info=stack_info,
            stacklevel=stacklevel,
            extra=extra,
            **kwargs,
        )
        self.__run_callbacks(LogLevels.CRITICAL)

    def log(
        self,
        level: int,
        msg: object,
        *args: object,
        exc_info: Any = None,  # noqa: ANN401
        stack_info: bool = False,
        stacklevel: int = 1,
        extra: Mapping[str, object] | None = None,
        **kwargs: object,
    ) -> None:
        self._wrapper.logger.log(
            level,
            msg,
            *args,
            exc_info=exc_info,
            stack_info=stack_info,
            stacklevel=stacklevel,
            extra=extra,
            **kwargs,
        )
        # Dispatch to listen_log callbacks using the closest LogLevels value
        # that is <= the requested numeric level.
        effective_level = LogLevels.NOTSET
        for lvl in LogLevels:
            if lvl.value <= level and lvl.value > effective_level.value:
                effective_level = lvl
        self.__run_callbacks(effective_level)
