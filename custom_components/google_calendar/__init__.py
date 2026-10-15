from __future__ import annotations

import logging
from datetime import datetime, time
from typing import Any

import voluptuous as vol
from googleapiclient.errors import HttpError

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .api import get_calendar_service, is_auth_error, load_credentials
from .const import (
    CONF_CALENDAR_ID,
    CONF_TOKEN_FILE,
    DOMAIN,
    GOOGLE_API_NUM_RETRIES,
    SCOPES,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]
SERVICE_DELETE_EVENTS = "delete_events"

DELETE_EVENTS_SCHEMA = vol.Schema(
    {
        vol.Required("start_date"): cv.string,
        vol.Required("end_date"): cv.string,
        vol.Required("summary_contains"): cv.string,
        vol.Optional("calendar_id"): cv.string,
        vol.Optional("dry_run", default=False): cv.boolean,
        vol.Optional("delete_recurring_series", default=False): cv.boolean,
    }
)


def _parse_local_datetime(value: str, is_end: bool = False) -> str:
    value = value.strip()

    if len(value) == 10:
        date_obj = datetime.strptime(value, "%Y-%m-%d").date()
        dt_obj = datetime.combine(
            date_obj,
            time(23, 59, 59) if is_end else time(0, 0, 0),
        )
    else:
        dt_obj = dt_util.parse_datetime(value)
        if dt_obj is None:
            raise ValueError(f"Некорректная дата/время: {value}")

    if dt_obj.tzinfo is None:
        dt_obj = dt_obj.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)

    return dt_obj.isoformat()


def _delete_events_sync(
    hass: HomeAssistant,
    token_file: str,
    calendar_id: str,
    start_date: str,
    end_date: str,
    summary_contains: str,
    dry_run: bool,
    delete_recurring_series: bool = False,
) -> dict[str, Any]:
    try:
        service = get_calendar_service(hass, token_file)
    except Exception as err:
        raise RuntimeError(
            "Этап создания клиента Google Calendar завершился ошибкой: "
            f"{type(err).__name__}: {err}"
        ) from err

    time_min = _parse_local_datetime(start_date, is_end=False)
    time_max = _parse_local_datetime(end_date, is_end=True)
    search_terms = [item.strip() for item in summary_contains.split(",") if item.strip()]

    if not search_terms:
        raise ValueError("Поле summary_contains пустое.")

    matched = []
    deleted = []
    seen_event_ids: set[str] = set()
    page_token = None

    try:
        while True:
            try:
                events_result = (
                    service.events()
                    .list(
                        calendarId=calendar_id,
                        timeMin=time_min,
                        timeMax=time_max,
                        singleEvents=True,
                        orderBy="startTime",
                        maxResults=2500,
                        pageToken=page_token,
                        fields="nextPageToken,items(id,summary,start,recurringEventId)",
                    )
                    .execute(num_retries=GOOGLE_API_NUM_RETRIES)
                )
            except Exception as err:
                raise RuntimeError(
                    "Этап получения списка событий Google Calendar завершился "
                    f"ошибкой: {type(err).__name__}: {err}"
                ) from err

            events = events_result.get("items", [])
            for event in events:
                summary = event.get("summary", "")
                event_id = event.get("id")
                start = event.get("start", {})

                if not event_id:
                    continue

                if any(term in summary for term in search_terms):
                    if delete_recurring_series:
                        event_id = event.get("recurringEventId") or event_id
                    if event_id in seen_event_ids:
                        continue
                    seen_event_ids.add(event_id)
                    matched.append({"id": event_id, "summary": summary, "start": start})

            page_token = events_result.get("nextPageToken")
            if not page_token:
                break

        # Сначала дочитываем все страницы: удаление серии отменяет сразу все
        # её повторения и не должно менять результаты ещё не завершённого поиска.
        if not dry_run:
            for item in matched:
                event_id = item["id"]
                summary = item["summary"]
                try:
                    (
                        service.events()
                        .delete(calendarId=calendar_id, eventId=event_id)
                        .execute(num_retries=GOOGLE_API_NUM_RETRIES)
                    )
                except HttpError as err:
                    status = getattr(err.resp, "status", None)
                    # Повтор удаления после потерянного ответа идемпотентен.
                    if status not in (404, 410):
                        raise RuntimeError(
                            "Этап удаления события Google Calendar "
                            f"'{summary}' ({event_id}) завершился ошибкой: "
                            f"HttpError {status}: {err}"
                        ) from err
                except Exception as err:
                    raise RuntimeError(
                        "Этап удаления события Google Calendar "
                        f"'{summary}' ({event_id}) завершился ошибкой: "
                        f"{type(err).__name__}: {err}"
                    ) from err
                deleted.append(item)
    finally:
        close = getattr(service, "close", None)
        if callable(close):
            close()

    return {
        "calendar_id": calendar_id,
        "start_date": start_date,
        "end_date": end_date,
        "summary_contains": search_terms,
        "dry_run": dry_run,
        "delete_recurring_series": delete_recurring_series,
        "matched_count": len(matched),
        "deleted_count": len(deleted),
        "matched": matched,
        "deleted": deleted,
    }


def _token_requires_reauth_sync(
    hass: HomeAssistant,
    token_file: str,
) -> bool:
    """Request reauth only for permanent credential failures, not outages."""
    try:
        load_credentials(hass, token_file, SCOPES)
    except Exception as err:
        if is_auth_error(err):
            return True
        _LOGGER.warning("Временная ошибка проверки Google OAuth token: %s", err)
    return False


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Google Calendar custom integration from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault("entries", {})
    hass.data[DOMAIN]["entries"][entry.entry_id] = entry

    token_file = entry.data[CONF_TOKEN_FILE]
    needs_reauth = await hass.async_add_executor_job(
        _token_requires_reauth_sync,
        hass,
        token_file,
    )
    if needs_reauth:
        entry.async_start_reauth(hass)

    async def handle_delete_events(call: ServiceCall) -> dict[str, Any] | None:
        calendar_id = call.data.get(
            "calendar_id",
            entry.data.get(CONF_CALENDAR_ID, "primary"),
        )
        start_date = call.data["start_date"]
        end_date = call.data["end_date"]
        summary_contains = call.data["summary_contains"]
        dry_run = call.data["dry_run"]
        delete_recurring_series = call.data["delete_recurring_series"]

        try:
            result = await hass.async_add_executor_job(
                _delete_events_sync,
                hass,
                token_file,
                calendar_id,
                start_date,
                end_date,
                summary_contains,
                dry_run,
                delete_recurring_series,
            )

            _LOGGER.info("Google Calendar cleanup result: %s", result)

            # Home Assistant покажет этот ответ прямо в
            # Инструментарий разработчика -> Действия.
            # Для вызовов без запроса ответа (например из автоматизации)
            # ничего дополнительно не создаём.
            if call.return_response:
                return result
            return None

        except Exception as err:
            error_message = str(err)
            if is_auth_error(err):
                entry.async_start_reauth(hass)
                error_message += (
                    "\nТребуется повторная авторизация пользовательской "
                    "интеграции Google Calendar: Настройки → Устройства "
                    "и службы → Google Calendar."
                )
            _LOGGER.exception("Ошибка удаления событий Google Calendar")
            await hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": "Ошибка Google Calendar Cleanup",
                    "message": (
                        f"Календарь: {calendar_id}\n"
                        f"Фильтр: {summary_contains}\n"
                        f"Период: {start_date} — {end_date}\n"
                        f"Ошибка: {error_message}"
                    ),
                    "notification_id": "gcal_cleanup_delete_error",
                },
                blocking=False,
            )
            # Не позволяем автоматизации перейти к созданию нового события,
            # если предварительная очистка окончательно не удалась.
            raise HomeAssistantError(
                f"Google Calendar Cleanup failed: {error_message}"
            ) from err

    if not hass.services.has_service(DOMAIN, SERVICE_DELETE_EVENTS):
        hass.services.async_register(
            DOMAIN,
            SERVICE_DELETE_EVENTS,
            handle_delete_events,
            schema=DELETE_EVENTS_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload Google Calendar custom integration."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False

    hass.data[DOMAIN]["entries"].pop(entry.entry_id, None)

    if not hass.data[DOMAIN]["entries"]:
        hass.services.async_remove(DOMAIN, SERVICE_DELETE_EVENTS)

    return True
