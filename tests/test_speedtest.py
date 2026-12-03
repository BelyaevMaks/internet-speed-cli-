"""Модульные и интеграционные тесты для speedtest.py."""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import threading
import time
import unittest

import speedtest


class TestPureFunctions(unittest.TestCase):
    """Тесты валидации URL, расчёта метрик и форматирования."""

    def test_validate_url_accepts_valid_http_and_https(self) -> None:
        self.assertEqual(
            speedtest.validate_url("  https://example.com:8443/file.png?size=10  "),
            "https://example.com:8443/file.png?size=10",
        )
        self.assertEqual(
            speedtest.validate_url("http://127.0.0.1:8000/test"),
            "http://127.0.0.1:8000/test",
        )

    def test_validate_url_rejects_invalid_urls(self) -> None:
        invalid_urls = [
            "",
            "   ",
            "example.com/file.jpg",
            "ftp://example.com/file.jpg",
            "https:///missing-host",
            "http://:8080/no-host",
            "http://example.com:abc/test",
            "http://example.com:99999/test",
            "https://example.com/with space",
            "https://пример.рф/test",
        ]
        for raw_url in invalid_urls:
            with self.subTest(raw_url=raw_url):
                with self.assertRaises(ValueError):
                    speedtest.validate_url(raw_url)

    def test_cli_numeric_validators(self) -> None:
        self.assertEqual(speedtest.positive_int("10"), 10)
        self.assertAlmostEqual(speedtest.positive_float("0.5"), 0.5)

        for bad_int in ("0", "-3", "abc"):
            with self.assertRaises(argparse.ArgumentTypeError):
                speedtest.positive_int(bad_int)

        for bad_float in ("0", "-1.5", "nan", "inf", "-inf", "abc"):
            with self.assertRaises(argparse.ArgumentTypeError):
                speedtest.positive_float(bad_float)

    def test_calculate_summary_uses_total_bytes_over_total_seconds(self) -> None:
        results = [
            speedtest.RequestResult(
                index=1,
                status_code=200,
                bytes_downloaded=1_000_000,
                elapsed_seconds=1.0,
            ),
            speedtest.RequestResult(
                index=2,
                status_code=200,
                bytes_downloaded=3_000_000,
                elapsed_seconds=3.0,
            ),
        ]
        summary = speedtest.calculate_summary("https://example.com/img.png", results)

        self.assertEqual(summary.requests_count, 2)
        self.assertEqual(summary.total_bytes, 4_000_000)
        self.assertAlmostEqual(summary.total_seconds, 4.0)
        self.assertAlmostEqual(summary.avg_seconds, 2.0)
        self.assertAlmostEqual(summary.bytes_per_second, 1_000_000.0)
        self.assertAlmostEqual(summary.mbps, 8.0)
        self.assertAlmostEqual(summary.mb_per_second, 1.0)

    def test_calculate_summary_weighted_average_differs_from_mean_speed(self) -> None:
        # 1-й запрос: 100 KB за 1.0 с (0.1 MB/s), 2-й: 900 KB за 1.0 с (0.9 MB/s)
        # Итого: 1 000 000 байт за 2.0 с -> 0.5 MB/s (4.0 Mbps).
        results = [
            speedtest.RequestResult(1, 200, 100_000, 1.0),
            speedtest.RequestResult(2, 200, 900_000, 1.0),
        ]
        summary = speedtest.calculate_summary("https://example.com/a", results)
        self.assertAlmostEqual(summary.mb_per_second, 0.5)
        self.assertAlmostEqual(summary.mbps, 4.0)

    def test_calculate_summary_empty_raises_and_zero_time_is_safe(self) -> None:
        with self.assertRaises(ValueError):
            speedtest.calculate_summary("https://example.com", [])

        zero_time = [speedtest.RequestResult(1, 200, 1000, 0.0)]
        summary = speedtest.calculate_summary("https://example.com", zero_time)
        self.assertEqual(summary.bytes_per_second, 0.0)
        self.assertEqual(summary.mbps, 0.0)
        self.assertEqual(summary.mb_per_second, 0.0)

    def test_format_bytes_si_thresholds(self) -> None:
        self.assertEqual(speedtest.format_bytes(512), "512 байт")
        self.assertEqual(speedtest.format_bytes(1_500), "1.50 KB")
        self.assertEqual(speedtest.format_bytes(2_500_000), "2.50 MB")
        self.assertEqual(speedtest.format_bytes(3_000_000_000), "3.00 GB")


class _MockServerMixin:
    """Хелпер для запуска временного ThreadingHTTPServer на случайном порту."""

    def start_server(
        self, handler_cls: type[BaseHTTPRequestHandler]
    ) -> tuple[ThreadingHTTPServer, str]:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop_server() -> None:
            server.shutdown()
            thread.join(timeout=2.0)
            server.server_close()

        self.addCleanup(stop_server)
        host, port = server.server_address
        return server, f"http://{host}:{port}"


class TestBenchmarkIntegration(unittest.TestCase, _MockServerMixin):
    """Интеграционные тесты с реальным локальным HTTP-сервером."""

    def test_sequential_ten_requests_and_full_body_read(self) -> None:
        payload = b"A" * 150_000  # Больше одного CHUNK_SIZE (64 KiB)
        lock = threading.Lock()
        state = {
            "active": 0,
            "max_concurrent": 0,
            "count": 0,
            "headers": [],
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                with lock:
                    state["active"] += 1
                    state["max_concurrent"] = max(
                        state["max_concurrent"], state["active"]
                    )
                    state["count"] += 1
                    state["headers"].append(
                        {
                            "cache_control": self.headers.get("Cache-Control"),
                            "accept_encoding": self.headers.get("Accept-Encoding"),
                            "user_agent": self.headers.get("User-Agent"),
                        }
                    )
                try:
                    time.sleep(0.005)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                finally:
                    with lock:
                        state["active"] -= 1

            def log_message(self, format: str, *args: object) -> None:
                return

        _, base_url = self.start_server(Handler)
        summary = speedtest.run_benchmark(f"{base_url}/image.bin")

        self.assertEqual(state["count"], 10)
        self.assertEqual(state["max_concurrent"], 1)
        self.assertEqual(summary.requests_count, 10)
        self.assertEqual(summary.total_bytes, 10 * len(payload))
        self.assertGreater(summary.avg_seconds, 0.0)
        self.assertGreater(summary.mbps, 0.0)
        self.assertEqual(len(summary.results), 10)
        for hdr in state["headers"]:
            self.assertEqual(hdr["cache_control"], "no-cache")
            self.assertEqual(hdr["accept_encoding"], "identity")
            self.assertEqual(hdr["user_agent"], speedtest.USER_AGENT)

    def test_reads_stream_without_content_length(self) -> None:
        chunks = [b"X" * 40_000, b"Y" * 55_000, b"Z" * 12_345]
        expected_size = sum(len(c) for c in chunks)

        class StreamHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(chunk)
                    self.wfile.flush()

            def log_message(self, format: str, *args: object) -> None:
                return

        _, base_url = self.start_server(StreamHandler)
        summary = speedtest.run_benchmark(f"{base_url}/stream", requests_count=3)

        self.assertEqual(summary.requests_count, 3)
        self.assertEqual(summary.total_bytes, 3 * expected_size)

    def test_cli_main_prints_expected_metrics(self) -> None:
        payload = b"B" * 80_000

        class OkHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        _, base_url = self.start_server(OkHandler)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = speedtest.main([f"{base_url}/heavy.png"])

        out = stdout.getvalue()
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("Выполнено запросов:    10", out)
        self.assertIn("Общий объём данных:", out)
        self.assertIn("800 000 байт", out)
        self.assertIn("Среднее время запроса:", out)
        self.assertIn("Скорость скачивания:", out)
        self.assertIn("Mbps", out)
        self.assertIn("MB/s", out)

    def test_cli_handles_http_error_timeout_and_invalid_url(self) -> None:
        class ErrorHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/fail":
                    self.send_response(500)
                    self.end_headers()
                    return
                if self.path == "/slow":
                    time.sleep(0.3)
                    try:
                        self.send_response(200)
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"ok")
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        return
                if self.path == "/slow-body":
                    try:
                        self.send_response(200)
                        self.send_header("Content-Length", "100")
                        self.end_headers()
                        self.wfile.write(b"part")
                        self.wfile.flush()
                        time.sleep(0.3)
                        self.wfile.write(b"x" * 96)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        return
                if self.path == "/truncated":
                    self.send_response(200)
                    self.send_header("Content-Length", "1000")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"x" * 100)
                    self.wfile.flush()
                    self.close_connection = True
                    return

            def log_message(self, format: str, *args: object) -> None:
                return

        _, base_url = self.start_server(ErrorHandler)

        # HTTP 500
        err_http = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err_http):
            code_http = speedtest.main([f"{base_url}/fail"])
        self.assertEqual(code_http, 1)
        self.assertIn("запросе 1", err_http.getvalue())
        self.assertIn("HTTP 500", err_http.getvalue())

        # Timeout on headers
        err_timeout = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err_timeout):
            code_timeout = speedtest.main([f"{base_url}/slow", "--timeout", "0.08"])
        self.assertEqual(code_timeout, 1)
        self.assertIn("таймаут", err_timeout.getvalue().lower())

        # Timeout while reading body chunks
        err_body_timeout = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err_body_timeout):
            code_body_timeout = speedtest.main(
                [f"{base_url}/slow-body", "--timeout", "0.08"]
            )
        self.assertEqual(code_body_timeout, 1)
        self.assertIn("таймаут", err_body_timeout.getvalue().lower())

        # Truncated response (actual bytes < Content-Length)
        err_truncated = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(err_truncated):
            code_truncated = speedtest.main([f"{base_url}/truncated", "-n", "1"])
        self.assertEqual(code_truncated, 1)
        self.assertIn("ошибка чтения ответа", err_truncated.getvalue().lower())

        # Invalid URLs (exit code 2)
        for bad_url in ("not-a-url", "https://пример.рф/test", "http://example.com:abc/x"):
            err_url = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err_url):
                code_url = speedtest.main([bad_url])
            self.assertEqual(code_url, 2)
            self.assertIn("Ошибка аргументов", err_url.getvalue())


if __name__ == "__main__":
    unittest.main()
