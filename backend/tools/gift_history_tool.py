"""SAFE read-only tool `get_gift_history` for querying MAS gift shelf, counts, and traditions."""
from __future__ import annotations

from typing import Any, Optional


async def get_gift_history(
    gift_store: Optional[Any],
    *,
    query: Optional[str] = None,
    limit: int = 10,
) -> str:
    """Returns formatted summary of gifts given to Monika in MAS."""
    if gift_store is None:
        return "История подарков пока недоступна."
    summary = await gift_store.get_shelf_summary(query=query, limit=max(1, min(30, int(limit))))
    items = summary.get("items") or []
    if not items:
        if query:
            return f"По запросу «{query}» подарков в истории пока не найдено."
        return "В истории подарков MAS пока нет записей."

    lines = [
        f"Всего принято подарков: {summary.get('total_gifts_accepted', 0)} (уникальных: {summary.get('unique_items', 0)})."
    ]
    top = summary.get("top_traditions") or []
    if top:
        lines.append("Любимые традиции (ТОП): " + ", ".join(top))

    for row in items:
        last_dt = str(row.get("last_given_at") or "")[:10]
        lines.append(
            f"- {row.get('display_name')} [`{row.get('gift_key')}`]: "
            f"{row.get('total_count')} раз (последний раз: {last_dt or 'неизвестно'})"
        )

    stock = summary.get("consumables_stock") or {}
    if stock:
        stock_bits = []
        for k, v in stock.items():
            if isinstance(v, dict):
                if v.get("maxed"):
                    stock_bits.append(f"{k}: полный запас")
                elif v.get("enabled") and not v.get("has_serving"):
                    stock_bits.append(f"{k}: закончилось")
                elif v.get("has_serving"):
                    stock_bits.append(f"{k}: есть")
        if stock_bits:
            lines.append("Запасы на столе: " + ", ".join(stock_bits))

    return "\n".join(lines)
