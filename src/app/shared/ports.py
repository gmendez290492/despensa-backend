"""Puertos (interfaces Protocol) para desacoplar adaptadores externos."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Protocol

from app.shared.events import EventEnvelope


class EventPublisher(Protocol):
    """Puerto para publicar eventos hacia un broker (RabbitMQ local o SNS en AWS)."""

    async def publish(self, event: EventEnvelope) -> None:
        """Publica un evento al broker."""
        ...


class EmailSender(Protocol):
    """Puerto para envío de correos (Mailpit local o Amazon SES en AWS)."""

    async def send_email(
        self,
        *,
        to: str,
        subject: str,
        html_body: str,
        text_body: str,
    ) -> None:
        """Envía un correo electrónico."""
        ...


@dataclass(frozen=True, slots=True)
class VisionDetectedItem:
    """Producto detectado en una fotografía por un adaptador de visión por IA."""

    name: str
    category_guess: str | None
    quantity: Decimal
    unit_code: str
    barcode: str | None
    expiration_date: date | None
    estimated_shelf_life_days: int
    confidence: float


@dataclass(frozen=True, slots=True)
class VisionAnalysisOutput:
    """Resultado normalizado devuelto por cualquier proveedor de VisionAnalyzer."""

    provider: str
    model: str
    items: tuple[VisionDetectedItem, ...]


class VisionAnalyzer(Protocol):
    """Puerto agnóstico de proveedor para analizar fotos de alimentos (Gemini, Claude, OpenAI…)."""

    async def analyze_pantry_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        allowed_categories: Sequence[str],
        allowed_units: Sequence[str],
    ) -> VisionAnalysisOutput:
        """Extrae productos candidatos de una imagen sin persistirla."""
        ...
