from __future__ import annotations

import base64
import concurrent.futures
import datetime
import itertools
import logging
import queue
import warnings

import meteorjson as json
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

_logging_infra_logger = logging.getLogger("logging_infra")


def default(obj: object) -> str:
    return str(obj)


class JsonHtttpHandler(logging.Handler):
    is_shutdown = False

    @classmethod
    def shutdown(cls) -> None:
        cls.is_shutdown = True

    def __init__(self, url: str, username: str, password: str) -> None:
        self.url = url
        self.token = base64.b64encode(bytes(username + ":" + password, "utf-8")).decode("utf-8")

        # Warn when credentials would transit in cleartext over plain HTTP.
        if url.startswith("http://"):
            warnings.warn(
                f"OpenObserve URL uses plain HTTP ({url!r}): Basic-auth credentials "
                "will be sent in cleartext. Use HTTPS to protect credentials.",
                stacklevel=2,
            )

        # sets up a session with the server
        self.MAX_POOLSIZE = 100
        self.session = session = requests.Session()
        session.headers.update({"Content-Type": "application/json", "Authorization": f"Basic {self.token}"})

        # Expanded status_forcelist to cover common transient errors.
        # 401/400/413 are not retried (permanent configuration errors surfaced by raise_for_status).
        retry_policy = Retry(
            total=3,
            backoff_factor=0.5,
            status_forcelist=[429, 500, 502, 503, 504],
        )
        self.session.mount(
            "https://",
            HTTPAdapter(
                max_retries=retry_policy,
                pool_connections=self.MAX_POOLSIZE,
                pool_maxsize=self.MAX_POOLSIZE,
            ),
        )

        self.session.mount(
            "http://",
            HTTPAdapter(
                max_retries=retry_policy,
                pool_connections=self.MAX_POOLSIZE,
                pool_maxsize=self.MAX_POOLSIZE,
            ),
        )
        super().__init__()
        self.queue: queue.Queue[dict] = queue.Queue()
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=2)

        self.executor.submit(self._start_worker)

    def emit(self, record: logging.LogRecord) -> None:
        if JsonHtttpHandler.is_shutdown:
            return

        # Format the record using our own formatter so that asctime,
        # message, and exc_text are always populated, regardless of what other
        # handlers have or have not done previously.
        self.format(record)

        raw = record.__dict__

        args = raw.get("_additionalArgs", {})

        data = {
            "logger_name": record.name,
            "args": args,
            "level": record.levelname,
            "time": raw.get("asctime", raw.get("created", None)),
            "message": raw.get("message", raw.get("msg", "")),
        }

        if "app_name" in args:
            data["app_name"] = args["app_name"]

        if record.exc_info:
            tp, obj, _trace = record.exc_info
            data["exception"] = {
                "message": str(obj),
                "type": tp.__name__ if tp else None,
                # exc_text is now populated by self.format() above
                "trace": record.exc_text,
            }

        self.queue.put(data)

    last_exception: datetime.datetime | None = None
    exception_count: int = 0

    def get_item(self) -> dict | None:
        try:
            return self.queue.get(block=True, timeout=1)
        except queue.Empty:
            if JsonHtttpHandler.is_shutdown:
                raise queue.ShutDown from None

            return None

    def _start_worker(self) -> None:
        """Entry point for the background shipping thread.

        Wrap actual_submit in a restart loop so that any exception that
        escapes (RetryError, meteorjson TypeError, Timeout, TooManyRedirects, …)
        kills only the current iteration rather than the worker thread.  The
        thread restarts immediately unless shutdown has been requested.
        queue.ShutDown is re-raised so the loop exits cleanly on shutdown.
        """
        while not JsonHtttpHandler.is_shutdown:
            try:
                self.actual_submit()
                return  # exited cleanly (actual_submit only returns normally on ShutDown)
            except queue.ShutDown:
                return
            except Exception:
                _logging_infra_logger.critical("OpenObserve shipping worker crashed; restarting", exc_info=True)

    def actual_submit(self) -> None:
        while True:
            iterator = iter(self.get_item, None)
            for chunk in iter(lambda iterator=iterator: list(itertools.islice(iterator, 100)), []):
                try:
                    data = json.dumps(chunk, default=default)
                except Exception:
                    # meteorjson can raise TypeError for non-str dict keys.
                    # Log and skip the chunk rather than killing the worker.
                    _logging_infra_logger.exception(
                        "Failed to serialise log chunk for OpenObserve (chunk dropped)",
                    )
                    continue

                try:
                    # Add a timeout and check the response status.
                    # raise_for_status() turns 4xx/5xx into HTTPError so the
                    # surrounding RequestException handler can log and continue
                    # instead of silently discarding the chunk.
                    response = self.session.post(self.url, data=data, timeout=30)
                    response.raise_for_status()
                except requests.exceptions.RequestException as e:
                    now = datetime.datetime.now(datetime.UTC)
                    if self.last_exception is None or now - self.last_exception >= datetime.timedelta(minutes=1):
                        _logging_infra_logger.critical(
                            "Failed to submit logs to: %s (%s). "
                            "There have been %d additional failures since the last message",
                            self.url,
                            str(e),
                            self.exception_count,
                        )
                        self.last_exception = now
                        self.exception_count = 0
                    else:
                        self.exception_count += 1
