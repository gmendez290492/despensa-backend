"""Pruebas unitarias para el puerto VisionAnalyzer y sus adaptadores multi-proveedor."""

import json
from datetime import date
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.shared.adapters.vision import (
    AnthropicVisionAnalyzer,
    GeminiVisionAnalyzer,
    MockVisionAnalyzer,
    OpenAICompatibleVisionAnalyzer,
    VisionAdapterError,
    build_vision_analyzer,
    parse_vision_items,
)

TINY_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF"
CATEGORIES = ("Lácteos", "Frutas y Verduras")
UNITS = ("pza", "g", "kg", "ml", "l")


def test_parse_vision_items_normalizes_and_clamps_defensively() -> None:
    raw = [
        {
            "name": "  Yogurt natural  ",
            "category_guess": "Lácteos",
            "quantity": "1,500",
            "unit_code": "L",
            "barcode": "7501000-123",
            "expiration_date": "2027-01-15",
            "estimated_shelf_life_days": 14,
            "confidence": 1.4,
        },
        {
            "name": "Pan",
            "quantity": -5,
            "unit_code": "lb",  # unidad inválida -> fallback pza
            "barcode": "bad barcode!",
            "expiration_date": "not-a-date",
            "estimated_shelf_life_days": 0,
            "confidence": -0.2,
        },
        {"name": "x"},  # demasiado corto -> se omite
    ]
    items = parse_vision_items(raw, allowed_units=UNITS)
    assert len(items) == 2

    assert items[0].name == "Yogurt natural"
    assert items[0].quantity == Decimal("1.5")
    assert items[0].unit_code == "l"
    assert items[0].barcode == "7501000-123"
    assert items[0].expiration_date == date(2027, 1, 15)
    assert items[0].confidence == 1.0

    assert items[1].name == "Pan"
    assert items[1].quantity == Decimal("1")
    assert items[1].unit_code == "pza"
    assert items[1].barcode is None
    assert items[1].expiration_date is None
    assert items[1].estimated_shelf_life_days == 1
    assert items[1].confidence == 0.0


@pytest.mark.asyncio
async def test_mock_vision_analyzer_returns_demo_items() -> None:
    analyzer = MockVisionAnalyzer()
    result = await analyzer.analyze_pantry_image(
        image_bytes=TINY_JPEG,
        mime_type="image/jpeg",
        allowed_categories=CATEGORIES,
        allowed_units=UNITS,
    )
    assert result.provider == "mock"
    assert len(result.items) >= 2
    assert all(item.unit_code in UNITS for item in result.items)


@pytest.mark.asyncio
async def test_gemini_vision_analyzer_sends_inline_data_and_parses_json() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["api_key"] = request.headers.get("x-goog-api-key")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "items": [
                                                {
                                                    "name": "Aguacate Hass",
                                                    "category_guess": "Frutas y Verduras",
                                                    "quantity": 3,
                                                    "unit_code": "pza",
                                                    "estimated_shelf_life_days": 5,
                                                    "confidence": 0.91,
                                                }
                                            ]
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    analyzer = GeminiVisionAnalyzer(
        api_key="test-gemini-key",
        model="gemini-2.5-flash",
        transport=httpx.MockTransport(handler),
    )
    result = await analyzer.analyze_pantry_image(
        image_bytes=TINY_JPEG,
        mime_type="image/jpeg",
        allowed_categories=CATEGORIES,
        allowed_units=UNITS,
    )
    assert result.provider == "gemini"
    assert result.model == "gemini-2.5-flash"
    assert captured["api_key"] == "test-gemini-key"
    assert "gemini-2.5-flash:generateContent" in str(captured["url"])
    assert len(result.items) == 1
    assert result.items[0].name == "Aguacate Hass"


@pytest.mark.asyncio
async def test_anthropic_vision_analyzer_uses_tool_choice_for_claude() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["api_key"] = request.headers.get("x-api-key")
        captured["version"] = request.headers.get("anthropic-version")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "content": [
                    {
                        "type": "tool_use",
                        "name": "report_pantry_items",
                        "input": {
                            "items": [
                                {
                                    "name": "Queso panela",
                                    "category_guess": "Lácteos",
                                    "quantity": 0.5,
                                    "unit_code": "kg",
                                    "estimated_shelf_life_days": 10,
                                    "confidence": 0.95,
                                }
                            ]
                        },
                    }
                ]
            },
        )

    analyzer = AnthropicVisionAnalyzer(
        api_key="test-claude-key",
        model="claude-sonnet-4-6",
        transport=httpx.MockTransport(handler),
    )
    result = await analyzer.analyze_pantry_image(
        image_bytes=TINY_JPEG,
        mime_type="image/jpeg",
        allowed_categories=CATEGORIES,
        allowed_units=UNITS,
    )
    assert result.provider == "anthropic"
    assert result.model == "claude-sonnet-4-6"
    assert captured["api_key"] == "test-claude-key"
    assert captured["version"] == "2023-06-01"
    assert result.items[0].name == "Queso panela"
    assert result.items[0].quantity == Decimal("0.5")


@pytest.mark.asyncio
async def test_openai_compatible_analyzer_works_with_custom_base_url_and_errors() -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://ollama.local:11434/v1/chat/completions"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "items": [
                                        {
                                            "name": "Huevo blanco",
                                            "quantity": 12,
                                            "unit_code": "pza",
                                            "estimated_shelf_life_days": 21,
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )

    analyzer = OpenAICompatibleVisionAnalyzer(
        api_key="",
        model="qwen2.5vl",
        base_url="http://ollama.local:11434/v1",
        transport=httpx.MockTransport(ok_handler),
    )
    result = await analyzer.analyze_pantry_image(
        image_bytes=TINY_JPEG,
        mime_type="image/jpeg",
        allowed_categories=CATEGORIES,
        allowed_units=UNITS,
    )
    assert result.provider == "openai_compatible"
    assert result.items[0].name == "Huevo blanco"

    failing = OpenAICompatibleVisionAnalyzer(
        api_key="k",
        transport=httpx.MockTransport(lambda _req: httpx.Response(503)),
    )
    with pytest.raises(VisionAdapterError):
        await failing.analyze_pantry_image(
            image_bytes=TINY_JPEG,
            mime_type="image/jpeg",
            allowed_categories=CATEGORIES,
            allowed_units=UNITS,
        )


def test_settings_and_factory_validate_vision_backends() -> None:
    with pytest.raises(ValidationError):
        Settings(vision_backend="gemini", vision_api_key="")
    with pytest.raises(ValidationError):
        Settings(vision_backend="anthropic", vision_api_key="")
    with pytest.raises(ValidationError):
        Settings(vision_backend="openai_compatible", vision_api_key="", vision_base_url="")

    assert isinstance(build_vision_analyzer(Settings(vision_backend="mock")), MockVisionAnalyzer)
    assert isinstance(
        build_vision_analyzer(Settings(vision_backend="gemini", vision_api_key="k")),
        GeminiVisionAnalyzer,
    )
    assert isinstance(
        build_vision_analyzer(Settings(vision_backend="anthropic", vision_api_key="k")),
        AnthropicVisionAnalyzer,
    )
    assert isinstance(
        build_vision_analyzer(
            Settings(
                vision_backend="openai_compatible", vision_base_url="http://localhost:11434/v1"
            )
        ),
        OpenAICompatibleVisionAnalyzer,
    )
