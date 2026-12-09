import csv
import io
import json
import logging

import httpx

from app.config import settings

logger = logging.getLogger(__name__)


def _is_configured() -> bool:
    return bool(
        settings.listmonk_url
        and settings.listmonk_api_user
        and settings.listmonk_api_token
        and settings.listmonk_list_id
    )


def _auth() -> tuple[str, str]:
    return (settings.listmonk_api_user or "", settings.listmonk_api_token or "")


async def sync_subscriber(email: str) -> bool:
    """
    Dodaje jeden adres e-mail do listy listmonk skonfigurowanej w LISTMONK_LIST_ID,
    używając endpointu importu CSV (bulk import) — token API ma tu przyznane
    uprawnienie 'subscribers:import' (celowo węższe niż 'subscribers:manage',
    które daje też edycję/usuwanie istniejących subskrybentów).

    Jeśli listmonk nie jest skonfigurowany (brak zmiennych środowiskowych),
    funkcja jest no-op i zwraca False — nie przerywa procesu zapisu ankiety.
    """
    return await sync_subscribers([email]) == 1


async def sync_subscribers(emails: list[str]) -> int:
    """Importuje listę adresów e-mail do listy listmonk (overwrite=True, żeby
    powtórny import tego samego adresu nic nie psuł). Zwraca liczbę wierszy
    wysłanych do importu (nie jest to gwarancja finalnego sukcesu — status
    importu jest asynchroniczny w listmonk, ale błędy 4xx/5xx są wychwytywane
    od razu przy POST)."""
    if not _is_configured() or not emails:
        return 0

    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerow(["email"])
    for email in emails:
        writer.writerow([email])
    csv_bytes = csv_buf.getvalue().encode("utf-8")

    params = {
        "mode": "subscribe",
        "subscription_status": "confirmed",
        "delim": ",",
        "lists": [settings.listmonk_list_id],
        "overwrite": True,
    }

    try:
        async with httpx.AsyncClient(timeout=20.0, auth=_auth()) as client:
            response = await client.post(
                f"{settings.listmonk_url}/api/import/subscribers",
                data={"params": json.dumps(params)},
                files={"file": ("import.csv", csv_bytes, "text/csv")},
            )

        if response.status_code == 200:
            logger.info("Listmonk: wysłano %d adres(y) do importu", len(emails))
            return len(emails)

        logger.warning(
            "Listmonk: błąd importu %s: %s",
            response.status_code, response.text[:300],
        )
        return 0

    except Exception as exc:
        logger.warning("Listmonk: błąd synchronizacji (%s)", exc)
        return 0
