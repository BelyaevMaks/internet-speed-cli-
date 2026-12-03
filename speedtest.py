"""Консольный скрипт для последовательного замера скорости скачивания по URL."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import http.client
import math
import sys
import time
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_REQUESTS = 10
DEFAULT_TIMEOUT = 30.0
CHUNK_SIZE = 64 * 1024
USER_AGENT = "internet-speed-cli/1.0"


@dataclass(frozen=True)
class RequestResult:
    """Результат одного завершённого HTTP-запроса."""

    index: int
    status_code: int
    bytes_downloaded: int
    elapsed_seconds: float


@dataclass(frozen=True)
class BenchmarkSummary:
    """Итоговая статистика по серии последовательных запросов."""

    url: str
    requests_count: int
    total_bytes: int
    total_seconds: float
    avg_seconds: float
    bytes_per_second: float
    mbps: float
    mb_per_second: float
    results: list[RequestResult]


class RequestExecutionError(Exception):
    """Ошибка при выполнении конкретного запроса с номером попытки."""

    def __init__(self, request_index: int, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.request_index = request_index
        self.cause = cause


def validate_url(url: str) -> str:
    """Проверяет, что передан корректный HTTP/HTTPS URL, и возвращает очищенную строку."""
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("URL не может быть пустым.")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("URL не должен содержать пробелы или управляющие символы.")
    try:
        cleaned.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(
            "URL должен содержать только ASCII-символы (используйте Punycode/percent-encoding)."
        ) from exc

    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("URL должен начинаться с http:// или https://.")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("В URL отсутствует корректное имя хоста.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("В URL указан некорректный порт.") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Порт в URL должен быть в диапазоне 1..65535.")
    return cleaned


def fetch_once(url: str, index: int, timeout: float) -> RequestResult:
    """Выполняет один HTTP GET-запрос и полностью вычитывает тело ответа."""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "Accept-Encoding": "identity",
        },
        method="GET",
    )

    started_at = time.perf_counter()
    total_bytes = 0
    with urllib.request.urlopen(request, timeout=timeout) as response:
        content_length_raw = response.headers.get("Content-Length")
        expected_bytes: int | None = None
        if content_length_raw is not None:
            try:
                expected_bytes = int(content_length_raw.strip())
            except ValueError:
                expected_bytes = None

        while chunk := response.read(CHUNK_SIZE):
            total_bytes += len(chunk)

        if expected_bytes is not None and expected_bytes >= 0 and total_bytes < expected_bytes:
            raise http.client.IncompleteRead(b"", expected_bytes - total_bytes)

        status_code = int(response.status)
    elapsed_seconds = time.perf_counter() - started_at

    return RequestResult(
        index=index,
        status_code=status_code,
        bytes_downloaded=total_bytes,
        elapsed_seconds=elapsed_seconds,
    )


def calculate_summary(url: str, results: list[RequestResult]) -> BenchmarkSummary:
    """Рассчитывает общее и среднее время, объём данных и скорость скачивания."""
    if not results:
        raise ValueError("Список результатов не может быть пустым.")

    total_bytes = sum(item.bytes_downloaded for item in results)
    total_seconds = sum(item.elapsed_seconds for item in results)
    avg_seconds = total_seconds / len(results)
    bytes_per_second = (total_bytes / total_seconds) if total_seconds > 0 else 0.0
    mbps = (bytes_per_second * 8) / 1_000_000
    mb_per_second = bytes_per_second / 1_000_000

    return BenchmarkSummary(
        url=url,
        requests_count=len(results),
        total_bytes=total_bytes,
        total_seconds=total_seconds,
        avg_seconds=avg_seconds,
        bytes_per_second=bytes_per_second,
        mbps=mbps,
        mb_per_second=mb_per_second,
        results=list(results),
    )


def run_benchmark(
    url: str,
    requests_count: int = DEFAULT_REQUESTS,
    timeout: float = DEFAULT_TIMEOUT,
    on_request_done: Callable[[RequestResult], None] | None = None,
) -> BenchmarkSummary:
    """Выполняет серию последовательных запросов к URL и возвращает сводку."""
    if requests_count < 1:
        raise ValueError("Количество запросов должно быть не меньше 1.")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Таймаут должен быть положительным конечным числом.")

    valid_url = validate_url(url)
    results: list[RequestResult] = []

    for index in range(1, requests_count + 1):
        try:
            result = fetch_once(valid_url, index=index, timeout=timeout)
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            TimeoutError,
            http.client.HTTPException,
            OSError,
        ) as exc:
            raise RequestExecutionError(index, exc) from exc

        results.append(result)
        if on_request_done is not None:
            on_request_done(result)

    return calculate_summary(valid_url, results)


def format_bytes(num_bytes: int) -> str:
    """Форматирует объём данных в десятичных единицах СИ (KB, MB, GB)."""
    if num_bytes < 1_000:
        return f"{num_bytes} байт"
    if num_bytes < 1_000_000:
        return f"{num_bytes / 1_000:.2f} KB"
    if num_bytes < 1_000_000_000:
        return f"{num_bytes / 1_000_000:.2f} MB"
    return f"{num_bytes / 1_000_000_000:.2f} GB"


def format_int_spaced(value: int) -> str:
    """Форматирует целое число с пробелами в качестве разделителя тысяч."""
    return f"{value:,}".replace(",", " ")


def positive_int(raw: str) -> int:
    """Парсит положительное целое число для аргументов CLI."""
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"ожидалось целое число, получено: {raw!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("значение должно быть >= 1")
    return value


def positive_float(raw: str) -> float:
    """Парсит положительное конечное число с плавающей точкой для аргументов CLI."""
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"ожидалось число, получено: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("значение должно быть > 0 и конечным")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Разбирает аргументы командной строки."""
    parser = argparse.ArgumentParser(
        description="Последовательный замер скорости скачивания по заданному URL."
    )
    parser.add_argument(
        "url",
        help="HTTP/HTTPS URL ресурса для скачивания (например, тяжёлая картинка).",
    )
    parser.add_argument(
        "-n",
        "--requests",
        type=positive_int,
        default=DEFAULT_REQUESTS,
        help=f"Количество последовательных запросов (по умолчанию: {DEFAULT_REQUESTS}).",
    )
    parser.add_argument(
        "-t",
        "--timeout",
        type=positive_float,
        default=DEFAULT_TIMEOUT,
        help=f"Таймаут сетевого ожидания (сокетный) в секундах (по умолчанию: {DEFAULT_TIMEOUT:g}).",
    )
    return parser.parse_args(argv)


def _format_request_error(request_index: int, cause: BaseException) -> str:
    """Формирует понятное сообщение об ошибке выполнения запроса."""
    prefix = f"Ошибка на запросе {request_index}: "
    if isinstance(cause, urllib.error.HTTPError):
        return f"{prefix}сервер вернул HTTP {cause.code} ({cause.reason})."
    if isinstance(cause, TimeoutError):
        return f"{prefix}превышен таймаут ожидания ответа."
    if isinstance(cause, urllib.error.URLError):
        if isinstance(cause.reason, TimeoutError):
            return f"{prefix}превышен таймаут ожидания ответа."
        return f"{prefix}сетевая ошибка ({cause.reason})."
    return f"{prefix}ошибка чтения ответа ({cause})."


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI."""
    args = parse_args(argv)

    try:
        valid_url = validate_url(args.url)
    except ValueError as exc:
        print(f"Ошибка аргументов: {exc}", file=sys.stderr)
        return 2

    print(f"Замер скорости скачивания: {valid_url}")
    print(f"Последовательных запросов: {args.requests} | Таймаут: {args.timeout:g} с")
    print("-" * 60)

    def print_progress(result: RequestResult) -> None:
        print(
            f"  Запрос {result.index:2d}/{args.requests}: "
            f"HTTP {result.status_code} | "
            f"{format_bytes(result.bytes_downloaded)} | "
            f"{result.elapsed_seconds:.3f} с",
            flush=True,
        )

    try:
        summary = run_benchmark(
            url=valid_url,
            requests_count=args.requests,
            timeout=args.timeout,
            on_request_done=print_progress,
        )
    except RequestExecutionError as exc:
        print(_format_request_error(exc.request_index, exc.cause), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nЗамер прерван пользователем.", file=sys.stderr)
        return 130

    print("-" * 60)
    print(f"Выполнено запросов:    {summary.requests_count}")
    print(
        f"Общий объём данных:    {format_bytes(summary.total_bytes)} "
        f"({format_int_spaced(summary.total_bytes)} байт)"
    )
    print(f"Общее время:           {summary.total_seconds:.3f} с")
    print(f"Среднее время запроса: {summary.avg_seconds:.3f} с")
    print(
        f"Скорость скачивания:   {summary.mbps:.2f} Mbps "
        f"({summary.mb_per_second:.2f} MB/s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
