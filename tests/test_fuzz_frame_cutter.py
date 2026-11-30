"""Deterministic hostile-input checks for URL security and pure parsers."""

from __future__ import annotations

import ipaddress
import math
import random
import unittest

from frame_engine import (
    FrameCutterError,
    format_duration,
    format_frame_rate,
    parse_position,
    sanitize_user_error,
    validate_portion,
    validate_portions,
)
from video_import import _https_url, _is_public_ip, _literal_ip, parse_video_link

try:
    from hypothesis import given, settings, strategies as st

    HAS_HYPOTHESIS = True
except ImportError:
    HAS_HYPOTHESIS = False


class TestDeterministicFuzzing(unittest.TestCase):
    def test_private_and_reserved_addresses_are_never_public(self) -> None:
        addresses = (
            "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
            "0.0.0.0", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1",  # noqa: S104
            "::ffff:169.254.169.254",
        )
        networks = (
            "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
            "169.254.0.0/16", "0.0.0.0/8", "::1/128", "fe80::/10", "fc00::/7",
            "::ffff:0:0/96", "192.0.2.0/24", "198.51.100.0/24",
        )
        for address in addresses:
            self.assertFalse(_is_public_ip(ipaddress.ip_address(address)))
        for host in ("127.1", "0x7f.0.0.1", "2130706433"):
            literal = _literal_ip(host)
            self.assertIsNotNone(literal)
            self.assertFalse(_is_public_ip(literal))
        for network_text in networks:
            network = ipaddress.ip_network(network_text)
            for offset in range(20):
                address = network.network_address + offset
                self.assertFalse(_is_public_ip(address), str(address))

    def test_hostile_urls_are_rejected_without_unexpected_exceptions(self) -> None:
        hostile = [
            "http://example.test/video", "file://example.test/video", "ftp://example.test/video",
            "javascript:alert(1)", "data:text/plain,CANARY_TEST_", "https://user:pass@example.test/video",
            "https://user@example.test/video", "https://example.test:0/video",
            "https://example.test:99999/video", "https://example.test:invalid/video",
            "https://example.test\x00/video", "https://example.test/video\r\nX-CANARY_TEST_: y",
            "https://example.test\x7f/video",
        ]
        rng = random.Random(20261129)  # noqa: S311 - deterministic hostile test data only.
        schemes = ("http://", "file://", "ftp://", "javascript:", "data:")
        for index in range(240):
            scheme = schemes[index % len(schemes)]
            suffix = "".join(rng.choice("abcXYZ0123\x00\r\n") for _ in range(index % 13 + 1))
            hostile.append(f"{scheme}example.test/{suffix}")
            hostile.append(f"https://user:CANARY_TEST_{index}@example.test/{suffix}")
        self.assertGreaterEqual(len(hostile), 200)
        for value in hostile:
            for parser in (_https_url, parse_video_link):
                with self.subTest(value=value[:80], parser=parser.__name__):
                    with self.assertRaises((FrameCutterError, ValueError)):
                        parser(value)
        for private_url in (
            "https://127.0.0.1/video", "https://[::1]/video", "https://127.1/video",
            "https://0x7f.0.0.1/video", "https://2130706433/video",
        ):
            with self.assertRaises(FrameCutterError):
                parse_video_link(private_url)

    def test_random_positions_and_hostile_parser_inputs(self) -> None:
        rng = random.Random(20261129)  # noqa: S311 - deterministic hostile test data only.
        hostile_positions = [
            "-1", "-00:01", "NaN", "inf", "Infinity", "１２:３４", "00:60", "01:60:00",
            "9" * 10_000, "00:00:" + "9" * 10_000, "💥", "\x00", "",
        ]
        alphabet = "0123456789:.,+-NaInf CANARY_TEST_💥\x00\r\n"
        for _ in range(300):
            hostile_positions.append("".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 90))))
        self.assertGreaterEqual(len(hostile_positions), 250)
        for value in hostile_positions:
            try:
                result = parse_position(value)
            except (FrameCutterError, ValueError):
                continue
            self.assertTrue(math.isfinite(result))
            self.assertGreaterEqual(result, 0)

        hostile_messages = [
            r"C:\Users\CANARY_TEST_private\video.mp4", "https://example.test/CANARY_TEST_",
            "ligne\r\nseconde", "NaN inf -1", "\x00\x1f", "💥" * 1000,
        ]
        for _ in range(300):
            hostile_messages.append("".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 160))))
        for message in hostile_messages:
            self.assertIsInstance(sanitize_user_error(message), str)
        for value in (-1.0, 0.0, math.nan, math.inf, -math.inf, 1e12, 1e20, 59.5):
            self.assertIsInstance(format_duration(value), str)
        for rate in ("", "NaN", "inf", "-1/2", "0/0", "1/0", "CANARY_TEST_", "9" * 1000):
            formatted = format_frame_rate(rate)
            self.assertTrue(formatted is None or isinstance(formatted, str))

    def test_portion_validation_preserves_bounds_and_rejects_overlap(self) -> None:
        # noqa: S311 is intentionally not needed: exercise a fixed matrix of numeric boundaries.
        for start, end in ((0.0, 1.0), (1.0, 2.0), (9.5, 10.0)):
            self.assertEqual(validate_portion(10.0, start, end), (start, end))
        for duration, start, end in (
            (0.0, 0.0, 1.0), (10.0, -1.0, 1.0), (10.0, 2.0, 2.0),
            (10.0, 1.0, 11.0), (math.inf, 0.0, 1.0),
        ):
            with self.assertRaises(FrameCutterError):
                validate_portion(duration, start, end)
        with self.assertRaises(FrameCutterError):
            validate_portions(10.0, ((0.0, 4.0), (3.0, 5.0)))
        self.assertEqual(validate_portions(10.0, ((5.0, 7.0), (1.0, 2.0))), ((1.0, 2.0), (5.0, 7.0)))


if HAS_HYPOTHESIS:
    class TestHypothesisFuzzing(unittest.TestCase):
        @settings(max_examples=120, deadline=None, derandomize=True)
        @given(st.text())
        def test_https_url_accepts_only_https_without_credentials_or_controls(self, value: str) -> None:
            try:
                parsed = _https_url(value)
            except (FrameCutterError, ValueError):
                return
            self.assertEqual(parsed.scheme, "https")
            self.assertIsNone(parsed.username)
            self.assertIsNone(parsed.password)
            self.assertFalse(any(char.isspace() or ord(char) < 32 for char in value))

        @settings(max_examples=120, deadline=None, derandomize=True)
        @given(st.text())
        def test_parse_position_is_finite_and_nonnegative_or_rejected(self, value: str) -> None:
            try:
                parsed = parse_position(value)
            except (FrameCutterError, ValueError):
                return
            self.assertTrue(math.isfinite(parsed))
            self.assertGreaterEqual(parsed, 0)

        @settings(max_examples=120, deadline=None, derandomize=True)
        @given(st.text())
        def test_format_frame_rate_never_returns_a_non_string(self, value: str) -> None:
            formatted = format_frame_rate(value)
            self.assertTrue(formatted is None or isinstance(formatted, str))

        @settings(max_examples=120, deadline=None, derandomize=True)
        @given(st.text())
        def test_sanitize_user_error_always_returns_text(self, value: str) -> None:
            self.assertIsInstance(sanitize_user_error(value), str)
