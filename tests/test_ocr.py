"""Tests for the OCR tool — layout-preserving screenshot-to-text."""

from __future__ import annotations

import struct

import pytest
import respx

from pikvm_mcp.client import PiKVMClient
from pikvm_mcp.config import TargetConfig
from pikvm_mcp.tools.ocr import (
    OcrSymbol,
    estimate_metrics,
    ocr_screenshot,
    reconstruct_grid,
)

BASE = "https://pikvm-test.ts.net:443"


@pytest.fixture
def cfg() -> TargetConfig:
    return TargetConfig(
        name="test-kvm",
        host="pikvm-test.ts.net",
        port=443,
        https=True,
        username="admin",
        password="secret",  # type: ignore[arg-type]
        verify_ssl=False,
    )


def _make_jpeg(width: int = 1920, height: int = 1080) -> bytes:
    """Build a minimal valid JPEG with SOF0 containing the given dimensions."""
    out = bytearray(b"\xff\xd8")
    out += b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00" + b"\x00" * 6
    out += b"\xff\xc0" + struct.pack(">H", 11) + b"\x08" + struct.pack(">HH", height, width)
    out += b"\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    out += b"\xff\xd9"
    return bytes(out)


def _fake_engine(symbols: list[OcrSymbol]):
    def _engine(jpeg_data: bytes) -> list[OcrSymbol]:
        assert jpeg_data  # received the screenshot bytes
        return symbols

    return _engine


class TestReconstructGrid:
    def test_single_line(self) -> None:
        # 800px wide, 20px char width -> 40 cols; 300px tall, 30px line -> 10 rows
        symbols = [
            OcrSymbol(left=0, top=0, width=20, height=30, text="hello"),
            OcrSymbol(left=120, top=0, width=20, height=30, text="world"),
        ]
        grid = reconstruct_grid(symbols, width=800, height=300, char_w=20.0, line_h=30.0)
        assert len(grid) == 10
        assert all(len(row) == 40 for row in grid)
        line = "".join(grid[0]).rstrip()
        assert line == "hello" + " " * (120 // 20 - 5) + "world"

    def test_multiple_lines(self) -> None:
        symbols = [
            OcrSymbol(left=0, top=0, width=20, height=30, text="root"),
            OcrSymbol(left=0, top=30, width=20, height=30, text="login"),
        ]
        grid = reconstruct_grid(symbols, width=400, height=60, char_w=20.0, line_h=30.0)
        assert "".join(grid[0]).rstrip() == "root"
        assert "".join(grid[1]).rstrip() == "login"

    def test_no_resolution_returns_empty(self) -> None:
        symbols = [OcrSymbol(left=0, top=0, width=20, height=30, text="x")]
        assert reconstruct_grid(symbols, width=0, height=0, char_w=20.0, line_h=30.0) == []


class TestEstimateMetrics:
    def test_median_metrics(self) -> None:
        symbols = [OcrSymbol(left=0, top=0, width=20, height=30, text="a")] * 3
        symbols.append(OcrSymbol(left=0, top=0, width=22, height=32, text="b"))
        char_w, line_h = estimate_metrics(symbols)
        assert char_w == 20.0
        assert line_h == 30.0

    def test_empty(self) -> None:
        assert estimate_metrics([]) == (1.0, 1.0)


class TestOcrScreenshot:
    async def test_reconstructs_layout(self, cfg: TargetConfig) -> None:
        client = PiKVMClient(cfg)
        engine = _fake_engine(
            [
                OcrSymbol(left=0, top=0, width=20, height=30, text="h"),
                OcrSymbol(left=20, top=0, width=20, height=30, text="i"),
                OcrSymbol(left=0, top=30, width=20, height=30, text="w"),
                OcrSymbol(left=20, top=30, width=20, height=30, text="!"),
            ]
        )
        with respx.mock:
            respx.get(f"{BASE}/api/streamer/snapshot").respond(
                content=_make_jpeg(400, 60),
                headers={"content-type": "image/jpeg"},
            )
            result = await ocr_screenshot(client, engine=engine)
        assert result["lines"] == 2
        assert result["text"] == "hi\nw!"
        assert result["source_resolution"] == {"width": 400, "height": 60}
        assert result["symbols_detected"] == 4
        assert result["grid_width"] == 400 // 20
        assert result["grid_height"] == 2
        await client.close()

    async def test_empty_when_no_symbols(self, cfg: TargetConfig) -> None:
        client = PiKVMClient(cfg)
        engine = _fake_engine([])
        with respx.mock:
            respx.get(f"{BASE}/api/streamer/snapshot").respond(
                content=_make_jpeg(1920, 1080),
                headers={"content-type": "image/jpeg"},
            )
            result = await ocr_screenshot(client, engine=engine)
        assert result["text"] == ""
        assert result["grid_width"] == 0
        assert result["grid_height"] == 0
        assert result["symbols_detected"] == 0
        await client.close()