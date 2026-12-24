"""Adaptadores multi-proveedor para el puerto VisionAnalyzer (Ports & Adapters).

Soporta:
- `mock`: determinista sin red (desarrollo local sin API key y CI).
- `gemini`: Google Gemini API (`inlineData` + `responseSchema`).
- `anthropic`: Claude (Sonnet/Haiku/Opus) vía `tool_use` con `tool_choice` forzado.
- `openai_compatible`: OpenAI, Ollama local, OpenRouter o Groq vía `/chat/completions`.

Todos usan `httpx.AsyncClient` (sin dependencias de SDKs por proveedor) y pasan la salida
por `parse_vision_items` para garantizar contratos estrictos.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.core.config import Settings
from app.shared.ports import VisionAnalysisOutput, VisionAnalyzer, VisionDetectedItem

DEFAULT_MODELS: dict[str, str] = {
    "mock": "mock-pantry-v1",
    "gemini": "gemini-3.5-flash-lite",
    "anthropic": "claude-sonnet-4-6",
    "openai_compatible": "gpt-4.1-mini",
}

DEFAULT_BASE_URLS: dict[str, str] = {
    "gemini": "https://generativelanguage.googleapis.com",
    "anthropic": "https://api.anthropic.com",
    "openai_compatible": "https://api.openai.com/v1",
}

VISION_ITEMS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "category_guess": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit_code": {"type": "string"},
                    "barcode": {"type": "string"},
                    "expiration_date": {"type": "string"},
                    "estimated_shelf_life_days": {"type": "integer"},
                    "confidence": {"type": "number"},
                },
                "required": ["name", "quantity", "unit_code", "estimated_shelf_life_days"],
            },
        },
    },
    "required": ["items"],
}


class VisionAdapterError(RuntimeError):
    """Fallo de transporte, HTTP o respuesta ilegible del proveedor de visión."""


def build_vision_prompt(
    *,
    allowed_categories: Sequence[str],
    allowed_units: Sequence[str],
) -> str:
    """Construye el prompt común agnóstico de proveedor con categorías y unidades reales."""
    categories_text = ", ".join(allowed_categories) if allowed_categories else "General"
    units_text = ", ".join(allowed_units) if allowed_units else "pza, g, kg, ml, l"
    return (
        "Analiza la imagen de alimentos o despensa y extrae cada producto comestible visible "
        "(o cada línea de alimento si es un ticket). Devuelve únicamente un objeto JSON con la "
        "clave 'items' (lista de hasta 20 productos). Para cada producto incluye:\n"
        "- name: nombre corto y claro en español (2-120 caracteres).\n"
        f"- category_guess: elige la más cercana entre [{categories_text}].\n"
        "- quantity: número decimal positivo (p. ej. 1, 0.5, 2).\n"
        f"- unit_code: una de [{units_text}].\n"
        "- barcode: código de barras exacto si es legible, o cadena vacía.\n"
        "- expiration_date: fecha AAAA-MM-DD si la caducidad es legible, o cadena vacía.\n"
        "- estimated_shelf_life_days: entero entre 1 y 3650 con la vida útil típica.\n"
        "- confidence: número entre 0 y 1."
    )


def _clean_decimal(raw: Any) -> Decimal:
    try:
        value = Decimal(str(raw).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return Decimal("1")
    if value <= Decimal("0") or value > Decimal("9999999"):
        return Decimal("1")
    return value.quantize(Decimal("0.001")).normalize()


def _clean_date(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def _clean_barcode(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64:
        return None
    if not all(ch.isalnum() or ch == "-" for ch in cleaned):
        return None
    return cleaned


def parse_vision_items(
    raw_items: Any,
    *,
    allowed_units: Sequence[str],
) -> tuple[VisionDetectedItem, ...]:
    """Valida y normaliza de forma defensiva los elementos devueltos por cualquier LLM."""
    if not isinstance(raw_items, list):
        return ()

    valid_units = {u.lower() for u in allowed_units} or {"pza", "g", "kg", "ml", "l"}
    fallback_unit = "pza" if "pza" in valid_units else next(iter(valid_units))
    parsed: list[VisionDetectedItem] = []

    for entry in raw_items[:20]:
        if not isinstance(entry, Mapping):
            continue
        raw_name = str(entry.get("name", "")).strip()
        if len(raw_name) < 2:
            continue
        name = raw_name[:120]

        raw_cat = entry.get("category_guess")
        category_guess = (
            str(raw_cat).strip()[:80] if isinstance(raw_cat, str) and raw_cat.strip() else None
        )

        unit = str(entry.get("unit_code", "")).strip().lower()
        if unit not in valid_units:
            unit = fallback_unit

        try:
            shelf_days = int(entry.get("estimated_shelf_life_days", 7))
        except (TypeError, ValueError):
            shelf_days = 7
        shelf_days = max(1, min(3650, shelf_days))

        try:
            confidence = float(entry.get("confidence", 0.75))
        except (TypeError, ValueError):
            confidence = 0.75
        confidence = max(0.0, min(1.0, round(confidence, 2)))

        parsed.append(
            VisionDetectedItem(
                name=name,
                category_guess=category_guess,
                quantity=_clean_decimal(entry.get("quantity", 1)),
                unit_code=unit,
                barcode=_clean_barcode(entry.get("barcode")),
                expiration_date=_clean_date(entry.get("expiration_date")),
                estimated_shelf_life_days=shelf_days,
                confidence=confidence,
            )
        )

    return tuple(parsed)


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        cleaned = "\n".join(line for line in lines if not line.strip().startswith("```")).strip()
    try:
        loaded = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise VisionAdapterError("El proveedor de visión no devolvió JSON válido.") from exc
    if not isinstance(loaded, dict):
        raise VisionAdapterError("La respuesta JSON del proveedor no es un objeto.")
    return loaded


class MockVisionAnalyzer:
    """Adaptador determinista para desarrollo local sin API key y pruebas automatizadas."""

    def __init__(self, *, model: str = DEFAULT_MODELS["mock"]) -> None:
        self.model = model

    async def analyze_pantry_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        allowed_categories: Sequence[str],
        allowed_units: Sequence[str],
    ) -> VisionAnalysisOutput:
        _ = (image_bytes, mime_type, allowed_categories)
        today = date.today()
        demo_items = [
            {
                "name": "Leche entera",
                "category_guess": "Lácteos",
                "quantity": 1,
                "unit_code": "l",
                "barcode": "",
                "expiration_date": (today + timedelta(days=7)).isoformat(),
                "estimated_shelf_life_days": 7,
                "confidence": 0.94,
            },
            {
                "name": "Manzana roja",
                "category_guess": "Frutas y Verduras",
                "quantity": 4,
                "unit_code": "pza",
                "barcode": "",
                "expiration_date": (today + timedelta(days=10)).isoformat(),
                "estimated_shelf_life_days": 10,
                "confidence": 0.89,
            },
        ]
        return VisionAnalysisOutput(
            provider="mock",
            model=self.model,
            items=parse_vision_items(demo_items, allowed_units=allowed_units),
        )


class GeminiVisionAnalyzer:
    """Adaptador para Google Gemini (Structured Outputs vía responseSchema)."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_MODELS["gemini"],
        base_url: str = DEFAULT_BASE_URLS["gemini"],
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    async def analyze_pantry_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        allowed_categories: Sequence[str],
        allowed_units: Sequence[str],
    ) -> VisionAnalysisOutput:
        prompt = build_vision_prompt(
            allowed_categories=allowed_categories,
            allowed_units=allowed_units,
        )
        encoded = base64.b64encode(image_bytes).decode("ascii")
        url = f"{self.base_url}/v1beta/models/{self.model}:generateContent"
        body = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {"inlineData": {"mimeType": mime_type, "data": encoded}},
                    ]
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": VISION_ITEMS_SCHEMA,
                "temperature": 0.1,
            },
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                transport=self._transport,
            ) as client:
                response = await client.post(
                    url,
                    headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                    json=body,
                )
        except httpx.HTTPError as exc:
            raise VisionAdapterError(f"Error de red con Gemini: {exc}") from exc

        if response.status_code >= 400:
            raise VisionAdapterError(f"Gemini respondió HTTP {response.status_code}.")

        data = response.json()
        try:
            text = data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, TypeError) as exc:
            raise VisionAdapterError("Respuesta inesperada de Gemini.") from exc

        payload = _extract_json_object(str(text))
        return VisionAnalysisOutput(
            provider="gemini",
            model=self.model,
            items=parse_vision_items(payload.get("items"), allowed_units=allowed_units),
        )


class AnthropicVisionAnalyzer:
    """Adaptador para Anthropic Claude (Sonnet/Haiku/Opus) con tool_choice forzado."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_MODELS["anthropic"],
        base_url: str = DEFAULT_BASE_URLS["anthropic"],
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    async def analyze_pantry_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        allowed_categories: Sequence[str],
        allowed_units: Sequence[str],
    ) -> VisionAnalysisOutput:
        prompt = build_vision_prompt(
            allowed_categories=allowed_categories,
            allowed_units=allowed_units,
        )
        encoded = base64.b64encode(image_bytes).decode("ascii")
        url = f"{self.base_url}/v1/messages"
        body = {
            "model": self.model,
            "max_tokens": 1024,
            "temperature": 0.1,
            "tools": [
                {
                    "name": "report_pantry_items",
                    "description": "Reporta los productos de despensa detectados en la imagen.",
                    "input_schema": VISION_ITEMS_SCHEMA,
                }
            ],
            "tool_choice": {"type": "tool", "name": "report_pantry_items"},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": mime_type,
                                "data": encoded,
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                transport=self._transport,
            ) as client:
                response = await client.post(
                    url,
                    headers={
                        "x-api-key": self.api_key,
                        "anthropic-version": "2023-06-01",
                        "Content-Type": "application/json",
                    },
                    json=body,
                )
        except httpx.HTTPError as exc:
            raise VisionAdapterError(f"Error de red con Anthropic: {exc}") from exc

        if response.status_code >= 400:
            raise VisionAdapterError(f"Anthropic respondió HTTP {response.status_code}.")

        data = response.json()
        blocks = data.get("content", [])
        tool_input: dict[str, Any] | None = None
        for block in blocks:
            if isinstance(block, Mapping) and block.get("type") == "tool_use":
                raw_input = block.get("input")
                if isinstance(raw_input, Mapping):
                    tool_input = dict(raw_input)
                    break
        if tool_input is None:
            raise VisionAdapterError("Anthropic no devolvió el bloque estructurado esperado.")

        return VisionAnalysisOutput(
            provider="anthropic",
            model=self.model,
            items=parse_vision_items(tool_input.get("items"), allowed_units=allowed_units),
        )


class OpenAICompatibleVisionAnalyzer:
    """Adaptador compatible con OpenAI, Ollama local, OpenRouter y Groq."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_MODELS["openai_compatible"],
        base_url: str = DEFAULT_BASE_URLS["openai_compatible"],
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    async def analyze_pantry_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        allowed_categories: Sequence[str],
        allowed_units: Sequence[str],
    ) -> VisionAnalysisOutput:
        prompt = build_vision_prompt(
            allowed_categories=allowed_categories,
            allowed_units=allowed_units,
        )
        encoded = base64.b64encode(image_bytes).decode("ascii")
        url = f"{self.base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = {
            "model": self.model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{mime_type};base64,{encoded}"},
                        },
                    ],
                }
            ],
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds,
                transport=self._transport,
            ) as client:
                response = await client.post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise VisionAdapterError(
                f"Error de red con proveedor OpenAI-compatible: {exc}"
            ) from exc

        if response.status_code >= 400:
            raise VisionAdapterError(
                f"Proveedor OpenAI-compatible respondió HTTP {response.status_code}."
            )

        data = response.json()
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise VisionAdapterError(
                "Respuesta inesperada del proveedor OpenAI-compatible."
            ) from exc

        payload = _extract_json_object(str(content))
        return VisionAnalysisOutput(
            provider="openai_compatible",
            model=self.model,
            items=parse_vision_items(payload.get("items"), allowed_units=allowed_units),
        )


def build_vision_analyzer(settings: Settings) -> VisionAnalyzer:
    """Factoría del puerto VisionAnalyzer según VISION_BACKEND."""
    backend = settings.vision_backend
    model = settings.vision_model.strip() or DEFAULT_MODELS[backend]
    if backend == "mock":
        return MockVisionAnalyzer(model=model)
    if backend == "gemini":
        return GeminiVisionAnalyzer(
            api_key=settings.vision_api_key,
            model=model,
            base_url=settings.vision_base_url.strip() or DEFAULT_BASE_URLS["gemini"],
            timeout_seconds=settings.vision_timeout_seconds,
        )
    if backend == "anthropic":
        return AnthropicVisionAnalyzer(
            api_key=settings.vision_api_key,
            model=model,
            base_url=settings.vision_base_url.strip() or DEFAULT_BASE_URLS["anthropic"],
            timeout_seconds=settings.vision_timeout_seconds,
        )
    return OpenAICompatibleVisionAnalyzer(
        api_key=settings.vision_api_key,
        model=model,
        base_url=settings.vision_base_url.strip() or DEFAULT_BASE_URLS["openai_compatible"],
        timeout_seconds=settings.vision_timeout_seconds,
    )
