"""Pruebas de integración del endpoint POST /api/v1/pantry/vision/analyze."""

import base64
from collections.abc import Iterator
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.core.config import get_settings
from tests.integration.test_pantry_and_fefo import get_auth_token_for_user

VALID_B64 = base64.b64encode(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01").decode(
    "ascii"
)


@pytest.fixture(autouse=True)
def _force_mock_vision(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Aísla las pruebas de integración aunque `.env` local tenga un proveedor IA real."""
    monkeypatch.setenv("VISION_BACKEND", "mock")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_vision_analyze_requires_auth_and_matches_catalog(api_client: AsyncClient) -> None:
    """Sin token -> 401; autenticado -> 200 con candidatos y matching de categoría/producto."""
    anon = await api_client.post(
        "/api/v1/pantry/vision/analyze",
        json={"image_base64": VALID_B64, "mime_type": "image/jpeg"},
    )
    assert anon.status_code == 401

    token = await get_auth_token_for_user(
        api_client, f"vision_{uuid4().hex[:6]}@example.com", "Vision QA"
    )
    headers = {"Authorization": f"Bearer {token}"}

    # Sembramos "Leche entera" para comprobar el matching automático por nombre.
    categories = (await api_client.get("/api/v1/categories")).json()
    dairy = next((c for c in categories if "lácteo" in c["name"].lower()), categories[0])
    prod_res = await api_client.post(
        "/api/v1/products",
        json={
            "category_id": dairy["id"],
            "name": "Leche entera",
            "base_unit_code": "l",
            "estimated_shelf_life_days": 7,
        },
        headers=headers,
    )
    assert prod_res.status_code == 201
    product_id = prod_res.json()["id"]

    res = await api_client.post(
        "/api/v1/pantry/vision/analyze",
        json={"image_base64": f"data:image/jpeg;base64,{VALID_B64}", "mime_type": "image/jpeg"},
        headers=headers,
    )
    assert res.status_code == 200
    body = res.json()
    assert body["provider"] == "mock"
    assert len(body["items"]) >= 2

    milk = next(item for item in body["items"] if item["name"].lower() == "leche entera")
    assert milk["matched_product_id"] == product_id
    assert milk["matched_category_id"] == dairy["id"]


@pytest.mark.asyncio
async def test_vision_analyze_rejects_invalid_base64_and_mime(api_client: AsyncClient) -> None:
    """Base64 corrupto -> 400 problem+json; MIME no permitido -> 422 problem+json."""
    token = await get_auth_token_for_user(
        api_client, f"vision_bad_{uuid4().hex[:6]}@example.com", "Vision Bad"
    )
    headers = {"Authorization": f"Bearer {token}"}

    bad_b64 = await api_client.post(
        "/api/v1/pantry/vision/analyze",
        json={"image_base64": "!!!not-valid-base64!!!", "mime_type": "image/jpeg"},
        headers=headers,
    )
    assert bad_b64.status_code == 400
    assert bad_b64.headers["content-type"].startswith("application/problem+json")
    assert bad_b64.json()["type"] == "https://despensa.api/errors/invalid-vision-image"

    bad_mime = await api_client.post(
        "/api/v1/pantry/vision/analyze",
        json={"image_base64": VALID_B64, "mime_type": "image/svg+xml"},
        headers=headers,
    )
    assert bad_mime.status_code == 422
    assert bad_mime.headers["content-type"].startswith("application/problem+json")
