from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Sequence

from sqlalchemy import func
from sqlalchemy.sql import Select

from app.clinic_settings import PAGINATION_TABLE
from app.database import db


@dataclass(slots=True)
class PaginationResult:
    """Uniwersalny kontener metadanych paginacji dla tabel w aplikacji."""

    items: list[Any]
    page: int
    per_page: int
    total_items: int
    total_pages: int

    @property
    def has_prev(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.total_pages

    @property
    def prev_page(self) -> int:
        return max(1, self.page - 1)

    @property
    def next_page(self) -> int:
        return min(self.total_pages, self.page + 1)


def paginate_select(
    base_stmt: Select,
    page: int = 1,
    per_page: int | None = None,
    loader_options: Sequence[Any] = (),
    unique_results: bool = False,
) -> PaginationResult:
    """
    Wykonuje skalowalną paginację po stronie bazy danych (COUNT + LIMIT/OFFSET).

    :param base_stmt: Zapytanie SQLAlchemy Select z nałożonymi filtrami WHERE i ORDER BY
                      (bez LIMIT/OFFSET i bez opcji joinedload/selectinload).
    :param page: Żądany numer strony (1-indeksowany).
    :param per_page: Liczba rekordów na stronę (domyślnie z PAGINATION_TABLE['default_per_page']).
    :param loader_options: Opcje ładowania relacji (joinedload / selectinload) doklejane
                           wyłącznie do zapytania pobierającego aktualną stronę.
    :param unique_results: Czy wywołać .unique() na wynikach (np. przy złączeniach 1:N).
    """
    resolved_per_page = max(
        1,
        int(per_page if per_page is not None else PAGINATION_TABLE["default_per_page"]),
    )

    # 1. Zliczenie wszystkich pasujących rekordów w bazie bez ładowania obiektów i relacji
    count_subquery = base_stmt.order_by(None).subquery()
    total_items = int(
        db.session.scalar(db.select(func.count()).select_from(count_subquery)) or 0
    )

    # 2. Wyliczenie liczby stron oraz przycięcie bieżącej strony do istniejącego zakresu
    total_pages = max(1, math.ceil(total_items / resolved_per_page))
    safe_page = max(1, min(int(page or 1), total_pages))

    if total_items == 0:
        return PaginationResult(
            items=[],
            page=1,
            per_page=resolved_per_page,
            total_items=0,
            total_pages=1,
        )

    # 3. Pobranie wyłącznie rekordów z bieżącej strony (LIMIT + OFFSET)
    offset = (safe_page - 1) * resolved_per_page
    page_stmt = base_stmt.offset(offset).limit(resolved_per_page)
    if loader_options:
        page_stmt = page_stmt.options(*loader_options)

    result = db.session.scalars(page_stmt)
    if unique_results:
        result = result.unique()
    items = list(result.all())

    return PaginationResult(
        items=items,
        page=safe_page,
        per_page=resolved_per_page,
        total_items=total_items,
        total_pages=total_pages,
    )