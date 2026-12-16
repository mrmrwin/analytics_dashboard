"""Модели предметной области."""

from dataclasses import dataclass, field, asdict
from typing import Optional


@dataclass
class ResolvedPoint:
    """Разрешённая точка маршрута: город + регион (ATI.SU)."""
    query: str
    city_id: Optional[int] = None
    city_name: Optional[str] = None
    region_id: Optional[int] = None
    region_name: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    is_regional_center: bool = False
    ambiguous: bool = False
    candidates: list = field(default_factory=list)  # [(city_id, name, address, region_name)]

    @property
    def ok(self) -> bool:
        return self.city_id is not None or self.region_id is not None

    def label(self) -> str:
        if self.city_name and self.region_name:
            return f"{self.city_name}, {self.region_name}"
        return self.city_name or self.region_name or self.query


@dataclass
class Shipment:
    """Одна фактическая отгрузка из выгрузки 1С."""
    date: str                      # ISO YYYY-MM-DD
    from_text: str                 # как в файле
    to_text: str
    from_city_id: Optional[int] = None
    to_city_id: Optional[int] = None
    from_region_id: Optional[int] = None
    to_region_id: Optional[int] = None
    from_region_name: Optional[str] = None   # регион из файла 1С («Пермский край»)
    to_region_name: Optional[str] = None
    from_lat: Optional[float] = None
    from_lon: Optional[float] = None
    to_lat: Optional[float] = None
    to_lon: Optional[float] = None
    amount_rub: float = 0.0        # сумма заказа, руб
    distance_km: Optional[float] = None
    distance_estimated: bool = False
    order_type: str = ""
    vat_included: bool = True
    order_number: Optional[str] = None       # «Заказ на ТС.Номер» (УЛТИ…) — для дедупа
    vat_rate_row: Optional[float] = None     # ставка НДС строки (0.22 / 0.05 / 0.0)

    def rub_per_km(self, vat_rate: float) -> Optional[float]:
        """Ставка руб/км с приведением к базе 'с НДС'. None если нет расстояния/суммы."""
        if not self.distance_km or self.distance_km <= 0 or self.amount_rub <= 0:
            return None
        amount = self.amount_rub
        if not self.vat_included:
            amount *= (1.0 + vat_rate)
        return amount / self.distance_km


@dataclass
class RateSource:
    """Один источник ставки для направления."""
    key: str                       # 1c_3m | 1c_cur | ati_region | ati_city | ati_loads
    label: str
    rub_per_km: Optional[float]    # уже с НДС
    weight: float = 0.0
    sample: Optional[str] = None   # человекочитаемо: "24 отправки", "132 груза"
    note: str = ""
    available: bool = True


@dataclass
class Recommendation:
    action: str                    # "без изменений" | "повысить" | "понизить" | "установить"
    value_rub_per_km: Optional[float]
    current_rub_per_km: Optional[float]
    delta_pct: Optional[float] = None
    confidence: str = "low"        # high | medium | low
    reasons: list = field(default_factory=list)


@dataclass
class DirectionAnalytics:
    """Полный результат по направлению."""
    from_query: str
    to_query: str
    from_point: Optional[ResolvedPoint] = None
    to_point: Optional[ResolvedPoint] = None
    car_type: str = "tent"
    tonnage_t: int = 20
    vat_rate: float = 0.22
    sources: dict = field(default_factory=dict)   # key -> RateSource
    distance_km: Optional[float] = None
    distance_source: str = ""
    recommendation: Optional[Recommendation] = None
    warnings: list = field(default_factory=list)
    report_route: Optional[dict] = None           # matched route from the weekly report
    arm_route: Optional[dict] = None              # matched route from АРМ (1С workspace)
    set_rate: Optional[float] = None              # effective set rate (input value or benchmark from report)
    market_index: Optional[dict] = None           # общий индекс ATI.SU (real-time, бесплатно)
    calibration: Optional[dict] = None            # применённая калибровка по решениям аналитика
    city_note: Optional[str] = None               # откуда взяты города для «город-город»
    exchange: Optional[dict] = None               # активные грузы биржи loads.ati.su

    def to_dict(self) -> dict:
        d = asdict(self)
        return d