from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import unicodedata
import wave
from datetime import datetime
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from google import genai
from google.genai import types

from .camera import CameraManager
from .config import (
    AVAILABLE_LANGUAGES,
    AVAILABLE_SPEAKING_PACES,
    DEFAULT_LANGUAGE_MODE,
    DEFAULT_SPEAKING_PACE,
    Settings,
)
from .google_workspace import GoogleWorkspaceService
from .news import GoogleNewsService
from .roomba import RoombaController
from .samsung_tv import SamsungTVController
from .weather import WeatherService

logger = logging.getLogger(__name__)

ALLOWED_LANGUAGES = ["en-US", "he-IL", "ru-RU"]
RETRANSCRIBE_MODEL = "gemini-3.5-flash-lite"
MAX_TURN_AUDIO_BYTES = 24000 * 2 * 90  # up to 90s of 24kHz 16-bit mono PCM (~4.3 MB)


def _tv_function_declarations() -> list[types.FunctionDeclaration]:
    return [
        types.FunctionDeclaration(
            name="tv_status",
            description="Check whether the user's Samsung Smart TV is currently on or in standby.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="tv_power",
            description="Turn the user's Samsung Smart TV on or off (standby).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "action": types.Schema(
                        type=types.Type.STRING,
                        enum=["on", "off"],
                        description="Whether to turn the TV 'on' or 'off'.",
                    )
                },
                required=["action"],
            ),
        ),
        types.FunctionDeclaration(
            name="tv_volume",
            description="Adjust the Samsung Smart TV volume up/down or toggle mute.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "action": types.Schema(
                        type=types.Type.STRING,
                        enum=["up", "down", "mute"],
                        description="Volume action: 'up', 'down', or 'mute'.",
                    ),
                    "steps": types.Schema(
                        type=types.Type.INTEGER,
                        description="Number of volume steps (1 to 15, default 3). Ignored for mute.",
                    ),
                },
                required=["action"],
            ),
        ),
        types.FunctionDeclaration(
            name="tv_control",
            description=(
                "Send playback, navigation, channel, or input source commands to the Samsung Smart TV "
                "(play, pause, stop, rewind, fast_forward, home, back, enter, up, down, left, right, "
                "channel_up, channel_down, source, hdmi1, hdmi2, hdmi3, hdmi4, ambient, menu, guide)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "action": types.Schema(
                        type=types.Type.STRING,
                        description="Remote control action name.",
                    )
                },
                required=["action"],
            ),
        ),
        types.FunctionDeclaration(
            name="tv_open_app",
            description=(
                "Launch an app on the Samsung Smart TV by name (e.g., YouTube, Netflix, Spotify, "
                "Prime Video, Disney+, Apple TV, Plex, Browser). Wakes the TV automatically if off."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "app_name": types.Schema(
                        type=types.Type.STRING,
                        description="Name of the app to open on the TV.",
                    )
                },
                required=["app_name"],
            ),
        ),
        types.FunctionDeclaration(
            name="tv_open_url",
            description="Open a web page URL in the Samsung Smart TV's built-in Internet browser.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "url": types.Schema(
                        type=types.Type.STRING,
                        description="Full URL to open on the TV browser.",
                    )
                },
                required=["url"],
            ),
        ),
    ]


def _roomba_function_declarations() -> list[types.FunctionDeclaration]:
    return [
        types.FunctionDeclaration(
            name="roomba_status",
            description=(
                "Check the iRobot Roomba robot vacuum's live status: battery percentage, current state "
                "(charging on dock, cleaning, paused, returning to dock, stuck), whether the dustbin is "
                "full or missing, any error codes, and suction/passes settings."
            ),
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="roomba_command",
            description=(
                "Send a control command to the iRobot Roomba robot vacuum: 'start' to begin cleaning, "
                "'pause' to pause, 'resume' to continue a paused cycle, 'stop' to stop, 'dock' to return "
                "to the charging Home Base, or 'find' to play a locating chime/beep."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "action": types.Schema(
                        type=types.Type.STRING,
                        enum=["start", "pause", "resume", "stop", "dock", "find"],
                        description="Command to send to the Roomba.",
                    )
                },
                required=["action"],
            ),
        ),
        types.FunctionDeclaration(
            name="roomba_settings",
            description=(
                "Adjust the iRobot Roomba's cleaning settings: suction power ('auto' for Carpet Boost, "
                "'high' for max performance, 'eco' for quiet/low), cleaning passes ('auto', 'one', 'two'), "
                "or pause when dustbin is full ('bin_pause')."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "suction": types.Schema(
                        type=types.Type.STRING,
                        enum=["auto", "high", "eco"],
                        description="Suction mode: 'auto', 'high', or 'eco'.",
                    ),
                    "passes": types.Schema(
                        type=types.Type.STRING,
                        enum=["auto", "one", "two"],
                        description="Cleaning passes: 'auto', 'one', or 'two'.",
                    ),
                    "bin_pause": types.Schema(
                        type=types.Type.BOOLEAN,
                        description="Whether to pause cleaning when the dustbin becomes full.",
                    ),
                },
            ),
        ),
    ]


def _news_function_declarations() -> list[types.FunctionDeclaration]:
    return [
        types.FunctionDeclaration(
            name="news_briefing",
            description=(
                "Fetch a live Google News briefing covering the user's followed topics "
                "(Israel, World, Technology/AI, Science, Business/Finance, Astronomy, etc.). "
                "Use when the user asks for the news, a daily briefing, or what's happening in the world."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "language": types.Schema(
                        type=types.Type.STRING,
                        enum=["en", "he", "ru"],
                        description="Preferred news language edition: 'en' (English), 'he' (Hebrew/Israel), or 'ru' (Russian). Default 'en'.",
                    ),
                    "per_topic": types.Schema(
                        type=types.Type.INTEGER,
                        description="Number of headlines per topic (1 to 4, default 2).",
                    ),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="news_headlines",
            description=(
                "Fetch live Google News headlines for a specific category and edition. "
                "Use when the user asks about a specific section like Israel news, World news, "
                "Technology, Science, Business/Finance, Health, Sports, or Entertainment."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "category": types.Schema(
                        type=types.Type.STRING,
                        enum=[
                            "top",
                            "world",
                            "israel",
                            "technology",
                            "science",
                            "business",
                            "health",
                            "sports",
                            "entertainment",
                        ],
                        description="News section/category.",
                    ),
                    "edition": types.Schema(
                        type=types.Type.STRING,
                        enum=["il_en", "il_he", "world", "ru"],
                        description="Google News edition: 'il_en' (Israel English), 'il_he' (Israel Hebrew), 'world' (US/Global English), or 'ru' (Russian).",
                    ),
                    "limit": types.Schema(
                        type=types.Type.INTEGER,
                        description="Number of stories to return (1 to 10, default 6).",
                    ),
                },
                required=["category"],
            ),
        ),
        types.FunctionDeclaration(
            name="news_search",
            description=(
                "Search live Google News for any specific topic, event, person, company, or follow-up story "
                "(e.g., 'astronomy', 'James Webb telescope', 'AI models', 'NVIDIA', 'בחירות'). "
                "Use this both for specific topic requests and when the user wants more details about a story."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "query": types.Schema(
                        type=types.Type.STRING,
                        description="Search keywords or topic phrase.",
                    ),
                    "language": types.Schema(
                        type=types.Type.STRING,
                        enum=["en", "he", "ru", "il_en"],
                        description="News language/edition ('en', 'he', 'ru', or 'il_en'). Default 'en'.",
                    ),
                    "days": types.Schema(
                        type=types.Type.INTEGER,
                        description="Recency window in days (1 to 30, default 7).",
                    ),
                    "limit": types.Schema(
                        type=types.Type.INTEGER,
                        description="Number of stories to return (1 to 10, default 6).",
                    ),
                },
                required=["query"],
            ),
        ),
    ]


def _weather_function_declarations() -> list[types.FunctionDeclaration]:
    return [
        types.FunctionDeclaration(
            name="weather_lookup",
            description=(
                "Fetch live current weather, local time, sunrise/sunset, and a multi-day forecast (up to 7 days) "
                "for ANY city or location worldwide (or the user's home city if location is omitted). "
                "Use whenever the user asks about weather, temperature, rain, snow, wind, humidity, or forecast "
                "for any city in the world or for multi-day forecasts at home."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "location": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "City or place name (e.g., 'Tokyo', 'New York', 'Paris', 'London', 'Eilat', 'Moscow'). "
                            "Use the standard English city name when possible; omit for the user's home city."
                        ),
                    ),
                    "country": types.Schema(
                        type=types.Type.STRING,
                        description="Optional country, state, or region to disambiguate cities (e.g., 'UK', 'Canada', 'USA', 'Israel').",
                    ),
                    "days": types.Schema(
                        type=types.Type.INTEGER,
                        description="Number of forecast days including today (1 to 7, default 5).",
                    ),
                },
            ),
        ),
    ]


def _google_function_declarations() -> list[types.FunctionDeclaration]:
    return [
        types.FunctionDeclaration(
            name="calendar_list_events",
            description=(
                "List or search upcoming or past events from the user's Google Calendar. "
                "Use whenever the user asks about their schedule, meetings, appointments, agenda, "
                "or availability for today, tomorrow, this week, or a specific date range."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "start_date": types.Schema(
                        type=types.Type.STRING,
                        description="Start date in YYYY-MM-DD format (defaults to today in the user's local timezone).",
                    ),
                    "end_date": types.Schema(
                        type=types.Type.STRING,
                        description="Optional inclusive end date in YYYY-MM-DD format.",
                    ),
                    "days": types.Schema(
                        type=types.Type.INTEGER,
                        description="Number of days to fetch starting from start_date if end_date is omitted (1 to 30, default 1).",
                    ),
                    "query": types.Schema(
                        type=types.Type.STRING,
                        description="Optional search keyword to filter matching event titles/descriptions.",
                    ),
                    "limit": types.Schema(
                        type=types.Type.INTEGER,
                        description="Maximum number of events to return (1 to 25, default 15).",
                    ),
                    "include_secondary": types.Schema(
                        type=types.Type.BOOLEAN,
                        description="Whether to include visible secondary calendars (default true).",
                    ),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="calendar_create_event",
            description=(
                "Create a new event on the user's primary Google Calendar. "
                "For timed events use ISO 8601 datetime like '2026-12-03T15:00:00' (defaults to 60 minutes if end is omitted). "
                "For all-day events use YYYY-MM-DD dates (end date is inclusive)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "title": types.Schema(
                        type=types.Type.STRING,
                        description="Short title/summary of the event.",
                    ),
                    "start": types.Schema(
                        type=types.Type.STRING,
                        description="Start date ('YYYY-MM-DD' for all-day) or ISO datetime ('YYYY-MM-DDTHH:MM:SS').",
                    ),
                    "end": types.Schema(
                        type=types.Type.STRING,
                        description="Optional end date (inclusive 'YYYY-MM-DD' for all-day) or ISO datetime.",
                    ),
                    "all_day": types.Schema(
                        type=types.Type.BOOLEAN,
                        description="Set true for an all-day event (auto-detected if start is YYYY-MM-DD).",
                    ),
                    "location": types.Schema(
                        type=types.Type.STRING,
                        description="Optional physical address or meeting location/link.",
                    ),
                    "description": types.Schema(
                        type=types.Type.STRING,
                        description="Optional notes or agenda for the event.",
                    ),
                    "attendees": types.Schema(
                        type=types.Type.ARRAY,
                        items=types.Schema(type=types.Type.STRING),
                        description="Optional list of attendee email addresses.",
                    ),
                },
                required=["title", "start"],
            ),
        ),
        types.FunctionDeclaration(
            name="calendar_update_event",
            description=(
                "Update/reschedule an existing Google Calendar event (title, start/end time, location, or description). "
                "Always look up the event first with calendar_list_events to obtain its event_id (and calendar_id if non-primary)."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "event_id": types.Schema(
                        type=types.Type.STRING,
                        description="The Google Calendar event_id returned by calendar_list_events.",
                    ),
                    "calendar_id": types.Schema(
                        type=types.Type.STRING,
                        description="Optional calendar_id if the event belongs to a secondary calendar.",
                    ),
                    "title": types.Schema(
                        type=types.Type.STRING,
                        description="Updated event title.",
                    ),
                    "start": types.Schema(
                        type=types.Type.STRING,
                        description="Updated start date (YYYY-MM-DD) or ISO datetime (YYYY-MM-DDTHH:MM:SS).",
                    ),
                    "end": types.Schema(
                        type=types.Type.STRING,
                        description="Updated end date (inclusive YYYY-MM-DD) or ISO datetime.",
                    ),
                    "all_day": types.Schema(
                        type=types.Type.BOOLEAN,
                        description="Optional flag to convert between timed and all-day.",
                    ),
                    "location": types.Schema(
                        type=types.Type.STRING,
                        description="Updated location.",
                    ),
                    "description": types.Schema(
                        type=types.Type.STRING,
                        description="Updated description/notes.",
                    ),
                },
                required=["event_id"],
            ),
        ),
        types.FunctionDeclaration(
            name="gmail_list_messages",
            description=(
                "List or search emails in the user's Gmail inbox/account, and check unread inbox count. "
                "Supports Gmail search queries such as 'from:alice', 'subject:invoice', 'is:unread', 'newer_than:2d'."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "query": types.Schema(
                        type=types.Type.STRING,
                        description="Gmail search query (defaults to 'in:inbox' when empty).",
                    ),
                    "unread_only": types.Schema(
                        type=types.Type.BOOLEAN,
                        description="If true, filter to unread messages only.",
                    ),
                    "limit": types.Schema(
                        type=types.Type.INTEGER,
                        description="Number of messages to return (1 to 15, default 6).",
                    ),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="gmail_read_message",
            description=(
                "Read the full body, sender, recipients, date, and attachment filenames of a specific Gmail message. "
                "Use message_id returned by gmail_list_messages."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "message_id": types.Schema(
                        type=types.Type.STRING,
                        description="The Gmail message_id to read.",
                    ),
                },
                required=["message_id"],
            ),
        ),
        types.FunctionDeclaration(
            name="gmail_create_draft",
            description=(
                "Save an email draft in the user's Gmail Drafts folder WITHOUT sending it. "
                "Use when the user asks to compose or draft a reply or new email. Always tell the user it was saved as a draft and not sent."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "to": types.Schema(
                        type=types.Type.STRING,
                        description="Recipient email address(es).",
                    ),
                    "subject": types.Schema(
                        type=types.Type.STRING,
                        description="Email subject line.",
                    ),
                    "body": types.Schema(
                        type=types.Type.STRING,
                        description="Plain-text body of the email draft.",
                    ),
                    "cc": types.Schema(
                        type=types.Type.STRING,
                        description="Optional CC email address(es).",
                    ),
                    "reply_to_message_id": types.Schema(
                        type=types.Type.STRING,
                        description="Optional Gmail message_id being replied to (threads the draft properly).",
                    ),
                },
                required=["to", "subject", "body"],
            ),
        ),
    ]


def build_smart_home_tools(
    tv: SamsungTVController | None,
    roomba: RoombaController | None,
    news: GoogleNewsService | None = None,
    weather: WeatherService | None = None,
    google: GoogleWorkspaceService | None = None,
) -> list[types.Tool]:
    declarations: list[types.FunctionDeclaration] = []
    if tv and tv.configured:
        declarations.extend(_tv_function_declarations())
    if roomba and roomba.configured:
        declarations.extend(_roomba_function_declarations())
    if news is not None:
        declarations.extend(_news_function_declarations())
    if weather is not None:
        declarations.extend(_weather_function_declarations())
    if google and google.configured:
        declarations.extend(_google_function_declarations())
    if not declarations:
        return []
    return [types.Tool(function_declarations=declarations)]


def _execute_tv_tool(tv: SamsungTVController, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    if name == "tv_status":
        res = tv.get_status()
        state = res.get("power_state", "unknown")
        return res, f"TV status: {state}"
    if name == "tv_power":
        act = str(args.get("action", "")).lower()
        res = tv.power(act)
        return res, f"TV power: {act}"
    if name == "tv_volume":
        act = str(args.get("action", "")).lower()
        steps = int(args.get("steps", 3) or 3)
        res = tv.volume(act, steps=steps)
        label = "TV mute" if act == "mute" else f"TV volume {act} (×{steps})"
        return res, label
    if name == "tv_control":
        act = str(args.get("action", ""))
        res = tv.control(act)
        return res, f"TV: {act}"
    if name == "tv_open_app":
        app_name = str(args.get("app_name", ""))
        res = tv.open_app(app_name)
        return res, f"TV app: {res.get('app', app_name)}"
    if name == "tv_open_url":
        url = str(args.get("url", ""))
        res = tv.open_url(url)
        return res, f"TV browser: {url}"
    return {"ok": False, "error": f"Unknown tool: {name}"}, f"Unknown tool: {name}"

def _execute_roomba_tool(
    roomba: RoombaController,
    name: str,
    args: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    if name == "roomba_status":
        res = roomba.get_status()
        state = res.get("state", "unknown")
        bat = res.get("battery_pct")
        suffix = f" ({bat}%)" if bat is not None else ""
        return res, f"Roomba: {state}{suffix}"
    if name == "roomba_command":
        act = str(args.get("action", "")).lower()
        res = roomba.command(act)
        return res, f"Roomba: {act}"
    if name == "roomba_settings":
        suction = args.get("suction")
        passes = args.get("passes")
        bin_pause = args.get("bin_pause")
        res = roomba.set_settings(
            suction=str(suction) if suction is not None else None,
            passes=str(passes) if passes is not None else None,
            bin_pause=bool(bin_pause) if bin_pause is not None else None,
        )
        return res, "Roomba settings updated"
    return {"ok": False, "error": f"Unknown tool: {name}"}, f"Unknown tool: {name}"


def _execute_news_tool(
    news: GoogleNewsService,
    settings: Settings,
    name: str,
    args: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    if name == "news_briefing":
        lang = str(args.get("language", "en") or "en").lower()
        per_topic = int(args.get("per_topic", 2) or 2)
        res = news.get_briefing(settings.news_topics_list(), language=lang, per_topic=per_topic)
        return res, f"News briefing ({lang.upper()})"
    if name == "news_headlines":
        cat = str(args.get("category", "top") or "top")
        ed = str(args.get("edition", "world") or "world")
        limit = int(args.get("limit", 6) or 6)
        res = news.get_headlines(category=cat, edition=ed, limit=limit)
        return res, f"News: {cat} ({ed})"
    if name == "news_search":
        q = str(args.get("query", "") or "")
        lang = str(args.get("language", "en") or "en")
        days = int(args.get("days", 7) or 7)
        limit = int(args.get("limit", 6) or 6)
        res = news.search_news(query=q, language=lang, days=days, limit=limit)
        return res, f"News search: {q}"
    return {"ok": False, "error": f"Unknown tool: {name}"}, f"Unknown tool: {name}"


async def _execute_weather_tool(
    weather: WeatherService,
    settings: Settings,
    name: str,
    args: dict[str, Any],
) -> tuple[dict[str, Any], str, str]:
    if name == "weather_lookup":
        loc = str(args.get("location", "") or "").strip()
        country = str(args.get("country", "") or "").strip() or None
        days = int(args.get("days", 5) or 5)
        if not loc:
            try:
                w = await weather.get_weather(
                    settings.weather_lat,
                    settings.weather_lon,
                    settings.weather_city,
                    forecast_days=days,
                )
                cur = w["current"]
                astro = w.get("astronomy") or {}
                res = {
                    "ok": True,
                    "location": settings.weather_city,
                    "local_time": w.get("local_time", ""),
                    "timezone": w.get("timezone", ""),
                    "current": {
                        "temp_c": cur["temp"],
                        "feels_like_c": cur["feels_like"],
                        "description": cur["description"],
                        "humidity_pct": cur["humidity"],
                        "wind_kmh": cur["wind_kmh"],
                        "is_day": cur["is_day"],
                        "today_high_c": cur["temp_max"],
                        "today_low_c": cur["temp_min"],
                    },
                    "forecast": [
                        {
                            "day": d["day"],
                            "date": d["date"],
                            "description": d["description"],
                            "temp_max_c": d["temp_max"],
                            "temp_min_c": d["temp_min"],
                            "precip_prob_pct": d["precip_prob"],
                        }
                        for d in w.get("daily_all", [])
                    ],
                    "sun": {
                        "sunrise": astro.get("sunrise"),
                        "sunset": astro.get("sunset"),
                        "daylight": astro.get("daylight"),
                    },
                }
                return res, f"Weather: {settings.weather_city}", "🌤️"
            except Exception as exc:
                return {"ok": False, "error": f"Weather unavailable: {exc}"}, f"Weather: {settings.weather_city}", "🌤️"
        res = await weather.get_weather_by_location(loc, country=country, days=days)
        label_loc = res.get("location") or loc
        return res, f"Weather: {label_loc}", "🌤️"
    return {"ok": False, "error": f"Unknown tool: {name}"}, f"Unknown tool: {name}", "🌤️"


async def _execute_google_tool(
    google: GoogleWorkspaceService,
    name: str,
    args: dict[str, Any],
) -> tuple[dict[str, Any], str, str]:
    if name == "calendar_list_events":
        start_date = args.get("start_date")
        end_date = args.get("end_date")
        days = args.get("days")
        query = args.get("query")
        limit = int(args.get("limit", 15) or 15)
        include_secondary = args.get("include_secondary", True)
        res = await google.list_events(
            start_date=str(start_date) if start_date else None,
            end_date=str(end_date) if end_date else None,
            days=int(days) if days is not None else None,
            query=str(query) if query else None,
            limit=limit,
            include_secondary=bool(include_secondary),
        )
        label = f"Calendar: {query}" if query else "Calendar events"
        return res, label, "📅"
    if name == "calendar_create_event":
        title = str(args.get("title", "") or "")
        start = str(args.get("start", "") or "")
        end = args.get("end")
        all_day = args.get("all_day")
        location = args.get("location")
        description = args.get("description")
        attendees = args.get("attendees")
        res = await google.create_event(
            title=title,
            start=start,
            end=str(end) if end else None,
            all_day=bool(all_day) if all_day is not None else None,
            location=str(location) if location else None,
            description=str(description) if description else None,
            attendees=list(attendees) if isinstance(attendees, list) else None,
        )
        return res, f"Calendar add: {title or 'event'}", "📅"
    if name == "calendar_update_event":
        event_id = str(args.get("event_id", "") or "")
        calendar_id = args.get("calendar_id")
        title = args.get("title")
        start = args.get("start")
        end = args.get("end")
        all_day = args.get("all_day")
        location = args.get("location")
        description = args.get("description")
        res = await google.update_event(
            event_id=event_id,
            calendar_id=str(calendar_id) if calendar_id else None,
            title=str(title) if title is not None else None,
            start=str(start) if start is not None else None,
            end=str(end) if end is not None else None,
            all_day=bool(all_day) if all_day is not None else None,
            location=str(location) if location is not None else None,
            description=str(description) if description is not None else None,
        )
        return res, "Calendar updated", "📅"
    if name == "gmail_list_messages":
        query = str(args.get("query", "") or "")
        unread_only = bool(args.get("unread_only", False))
        limit = int(args.get("limit", 6) or 6)
        res = await google.list_messages(query=query, unread_only=unread_only, limit=limit)
        label = "Gmail: unread" if unread_only and not query else (f"Gmail: {query}" if query else "Gmail inbox")
        return res, label, "📧"
    if name == "gmail_read_message":
        message_id = str(args.get("message_id", "") or "")
        res = await google.read_message(message_id)
        subj = res.get("subject") or "email"
        return res, f"Gmail read: {subj[:36]}", "📧"
    if name == "gmail_create_draft":
        to = str(args.get("to", "") or "")
        subject = str(args.get("subject", "") or "")
        body = str(args.get("body", "") or "")
        cc = args.get("cc")
        reply_to = args.get("reply_to_message_id")
        res = await google.create_draft(
            to=to,
            subject=subject,
            body=body,
            cc=str(cc) if cc else None,
            reply_to_message_id=str(reply_to) if reply_to else None,
        )
        return res, f"Gmail draft: {to}", "📧"
    icon = "📅" if name.startswith("calendar_") else "📧"
    return {"ok": False, "error": f"Unknown tool: {name}"}, f"Unknown tool: {name}", icon


def _execute_smart_home_tool(
    tv: SamsungTVController | None,
    roomba: RoombaController | None,
    news: GoogleNewsService | None,
    settings: Settings,
    name: str,
    args: dict[str, Any],
) -> tuple[dict[str, Any], str, str]:
    if name.startswith("tv_") and tv:
        res, label = _execute_tv_tool(tv, name, args)
        return res, label, "📺"
    if name.startswith("roomba_") and roomba:
        res, label = _execute_roomba_tool(roomba, name, args)
        return res, label, "🤖"
    if name.startswith("news_") and news:
        res, label = _execute_news_tool(news, settings, name, args)
        return res, label, "📰"
    return {"ok": False, "error": f"Unknown or unavailable tool: {name}"}, f"Unknown tool: {name}", "⚙️"


# Allowed characters: ASCII (English), Hebrew (U+0590-U+05FF), Russian Cyrillic (А-Я, а-я, Ё, ё),
# general punctuation/bidi marks (U+2000-U+206F), currency (₪/€/₽, U+20A0-U+20CF), and safe symbols (°£§©«®±²³·»¼-¾×÷№™).
_DISALLOWED_SCRIPT_RE = re.compile(
    r"[^\x00-\x7F\u00A0\u00A3\u00A7\u00A9\u00AB\u00AE\u00B0-\u00B3\u00B7\u00BB-\u00BE\u00D7\u00F7"
    r"\u0401\u0410-\u044F\u0451\u0590-\u05FF\u2000-\u206F\u20A0-\u20CF\u2116\u2122\s]"
)
_FOREIGN_PUNCT = {"¡", "¿"}


def _has_disallowed_letter(text: str) -> bool:
    for ch in _DISALLOWED_SCRIPT_RE.findall(text):
        if ch in _FOREIGN_PUNCT or unicodedata.category(ch).startswith(("L", "M")):
            return True
    return False


def _filter_transcript(text: str, *, strict_chunk: bool = False) -> str | None:
    """Keep only English, Hebrew, and Russian transcript content."""
    if not text:
        return None
    if not _DISALLOWED_SCRIPT_RE.search(text):
        return text

    if strict_chunk and _has_disallowed_letter(text):
        return None

    parts = re.split(r"(\s+)", text)
    kept: list[str] = []
    for part in parts:
        if not part:
            continue
        if part.isspace():
            kept.append(part)
            continue
        if _has_disallowed_letter(part):
            continue
        cleaned = _DISALLOWED_SCRIPT_RE.sub("", part)
        if cleaned:
            kept.append(cleaned)

    result = "".join(kept)
    if not result.strip():
        return None
    # Collapse runs of spaces created by dropped tokens while preserving original edge spaces
    lead = " " if text[0].isspace() else ""
    trail = " " if text[-1].isspace() else ""
    core = re.sub(r"[ \t]{2,}", " ", result.strip())
    return f"{lead}{core}{trail}" if core else None


def _is_allowed_transcript(text: str) -> bool:
    return _filter_transcript(text, strict_chunk=True) is not None


def _detect_dominant_lang(text: str) -> tuple[str | None, dict[str, int]]:
    counts = {"en": 0, "he": 0, "ru": 0}
    for ch in text:
        code = ord(ch)
        if (65 <= code <= 90) or (97 <= code <= 122):
            counts["en"] += 1
        elif 0x05D0 <= code <= 0x05EA:
            counts["he"] += 1
        elif (0x0410 <= code <= 0x044F) or code in (0x0401, 0x0451):
            counts["ru"] += 1
    total = counts["en"] + counts["he"] + counts["ru"]
    if total < 3:
        return None, counts
    dominant = max(counts, key=lambda k: counts[k])
    return (dominant if counts[dominant] >= 3 else None), counts


def _needs_retranscription(expected_lang: str | None, out_text: str, lang_mode: str) -> bool:
    """Return True when the streamed output transcript likely mismatches the spoken language."""
    if not out_text or not out_text.strip():
        return True
    dom, counts = _detect_dominant_lang(out_text)
    total = counts["en"] + counts["he"] + counts["ru"]
    if total < 3:
        return False

    # Locked language mode: re-transcribe if ASR drifted to another script
    if lang_mode != "auto":
        return dom is not None and dom != lang_mode

    # Auto mode: re-transcribe if assistant transcript script mismatches the user's spoken language
    if expected_lang and dom and dom != expected_lang:
        return True

    # Auto mode: catch Hebrew <-> Russian script mixing or heavy non-English bleed inside English
    if counts["he"] >= 4 and counts["ru"] >= 4 and min(counts["he"], counts["ru"]) / total >= 0.15:
        return True
    if dom == "en" and max(counts["he"], counts["ru"]) >= 4 and max(counts["he"], counts["ru"]) / total >= 0.2:
        return True
    return False


def _pcm_to_wav(pcm_bytes: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


async def build_system_instruction(
    settings: Settings,
    weather_service: WeatherService,
    tv: SamsungTVController | None = None,
    roomba: RoombaController | None = None,
    news: GoogleNewsService | None = None,
    google: GoogleWorkspaceService | None = None,
    language_mode: str = DEFAULT_LANGUAGE_MODE,
) -> str:
    now = datetime.now()
    pace_meta = AVAILABLE_SPEAKING_PACES.get(
        settings.speaking_pace,
        AVAILABLE_SPEAKING_PACES[DEFAULT_SPEAKING_PACE],
    )
    lang_mode = language_mode if language_mode in AVAILABLE_LANGUAGES else DEFAULT_LANGUAGE_MODE
    if lang_mode == "auto":
        lang_rule = (
            "STRICT LANGUAGE POLICY: You and the user ONLY communicate in English, Hebrew (עברית), or Russian (Русский). "
            "NEVER speak, reply, quote, or write transcriptions in any other language (never Arabic, Ukrainian, Spanish, "
            "French, German, Chinese, etc.). "
            "Never interpret unclear audio, pauses, or background noise as any language other than English, Hebrew, or Russian. "
            "If a tool result, proper name, or news headline contains another language, translate it naturally into the active "
            "language (English, Hebrew, or Russian). "
            "Always reply naturally in whichever of those three languages (English, Hebrew, or Russian) the user spoke, "
            "switching seamlessly if the user switches between them."
        )
    else:
        lang_name = AVAILABLE_LANGUAGES[lang_mode]["name"]
        lang_rule = (
            f"LOCKED LANGUAGE MODE: You MUST speak and respond EXCLUSIVELY in {lang_name}. "
            f"Every single word you say must be in {lang_name}. NEVER switch to or speak in any other language. "
            f"If a tool result, news headline, or proper name is in another language, translate it naturally into {lang_name}."
        )

    context_lines = [
        settings.system_prompt,
        pace_meta["instruction"],
        lang_rule,
        f"Current local date and time: {now.strftime('%A, %d %B %Y, %H:%M')} (ISO date: {now.strftime('%Y-%m-%d')}).",
        f"Location: {settings.weather_city}.",
    ]
    if tv and tv.configured:
        context_lines.append(
            "Smart Home TV Control: You are connected to the user's Samsung Smart TV (Samsung QN90BA 55). "
            "Whenever the user asks (in English, Hebrew, or Russian) to turn the TV on/off, change volume, mute, "
            "pause/play, navigate, change channels/HDMI, open YouTube/Netflix/Spotify/apps, or open a URL on the TV, "
            "immediately invoke the appropriate tv_* tool and give a short natural confirmation in the user's language."
        )
    if roomba and roomba.configured:
        context_lines.append(
            "Smart Home Roomba Vacuum Control: You are connected to the user's iRobot Roomba 976 robot vacuum. "
            "Whenever the user asks (in English, Hebrew — e.g. רומבה / שואב אבק, or Russian — e.g. румба / пылесос) "
            "to check the Roomba's status, battery, or dustbin, start cleaning, pause, resume, stop, send it back to "
            "the charging dock/base, locate/beep it, or change suction/passes settings, immediately invoke the "
            "appropriate roomba_* tool and give a short natural confirmation in the user's language."
        )
    if news is not None:
        context_lines.append(
            f"Google News & World Events: You have live access to Google News via news_briefing, news_headlines, "
            f"and news_search. The user's followed news topics are: {settings.news_topics}. "
            "Whenever the user asks what is happening in the world, in Israel, or in any topic (in English, Hebrew, "
            "or Russian), always call the appropriate news_* tool first instead of guessing. "
            "For Israel news in Hebrew use edition 'il_he'; for Israel news in English use 'il_en'; for World, Tech/AI, "
            "Science, Business/Finance, or Astronomy use 'world' (or 'en'). "
            "Summarize conversationally (3–4 highlights first, without reading raw URLs) and invite the user to ask "
            "about any story — use news_search to pull deeper coverage whenever they want to discuss a story further."
        )
    context_lines.append(
        "Worldwide Weather: You have live global weather access via weather_lookup (powered by Open-Meteo). "
        "Whenever the user asks about current weather, local time, or a multi-day forecast (up to 7 days) for ANY city "
        "or country worldwide — or asks for a multi-day forecast at home — always call weather_lookup first instead of "
        "guessing, passing the standard English city name (e.g. 'Tokyo', 'London', 'Paris', 'New York') and optional "
        "country if ambiguous, then answer naturally in the user's language (English, Hebrew, or Russian)."
    )
    if google and google.configured:
        context_lines.append(
            "Google Calendar & Gmail: You are connected to the user's Google Calendar and Gmail.\n"
            "- Calendar: Check or search schedule/events with calendar_list_events, create new events with "
            "calendar_create_event, and edit/reschedule existing events with calendar_update_event (always look up "
            "the event_id first via calendar_list_events). Deleting calendar events is NOT supported — if asked to "
            "delete an event, explain politely that deletion is disabled for safety.\n"
            "- Gmail: Check or search emails with gmail_list_messages, read full emails with gmail_read_message, "
            "and compose replies or new email drafts with gmail_create_draft. Sending emails directly is NOT enabled — "
            "always tell the user clearly that the message was saved as a draft in Gmail and was NOT sent.\n"
            "- Spoken summary: Summarize events and emails concisely in the user's active language (English, Hebrew, "
            "or Russian) without reading raw URLs, raw email headers, or long email signatures aloud."
        )
    try:
        w = await asyncio.wait_for(
            weather_service.get_weather(
                settings.weather_lat,
                settings.weather_lon,
                settings.weather_city,
                allow_stale=True,
            ),
            timeout=1.5,
        )
        cur = w["current"]
        context_lines.append(
            f"Current weather in {settings.weather_city}: {cur['temp']}°C (feels like {cur['feels_like']}°C), "
            f"{cur['description']}, humidity {cur['humidity']}%, wind {cur['wind_kmh']} km/h, "
            f"today's range {cur['temp_min']}°C to {cur['temp_max']}°C."
        )
        astro = w.get("astronomy")
        if astro:
            context_lines.append(
                f"Sun today: sunrise {astro['sunrise']}, sunset {astro['sunset']} (daylight {astro['daylight']}). "
                f"Moon today: {astro['moon_phase_name']} ({astro['moon_illumination']}% illuminated), "
                f"moonrise {astro['moonrise']}, moonset {astro['moonset']}."
            )
    except Exception:
        pass
    return "\n".join(context_lines)


async def handle_live_websocket(
    ws: WebSocket,
    settings: Settings,
    camera: CameraManager,
    weather_service: WeatherService,
    tv: SamsungTVController | None = None,
    roomba: RoombaController | None = None,
    news: GoogleNewsService | None = None,
    google: GoogleWorkspaceService | None = None,
) -> None:
    await ws.accept()

    ws_send_lock = asyncio.Lock()

    async def send_json(payload: dict[str, Any]) -> None:
        try:
            async with ws_send_lock:
                await ws.send_text(json.dumps(payload))
        except Exception:
            pass

    async def send_bytes(data: bytes) -> None:
        async with ws_send_lock:
            await ws.send_bytes(data)

    if not settings.gemini_api_key:
        await send_json({
            "type": "status",
            "state": "error",
            "message": "GEMINI_API_KEY is not configured. Tap Settings (gear icon) to add your Google AI Studio API key.",
        })
        await ws.close()
        return

    # Wait for initial start message from browser
    video_enabled = False
    initial_prompt: str | None = None
    lang_mode = settings.language_mode if settings.language_mode in AVAILABLE_LANGUAGES else DEFAULT_LANGUAGE_MODE
    try:
        raw_start = await asyncio.wait_for(ws.receive_text(), timeout=15.0)
        start_msg = json.loads(raw_start)
        if start_msg.get("type") == "start":
            video_enabled = bool(start_msg.get("video", False))
            initial_prompt = start_msg.get("prompt")
            req_lang = str(start_msg.get("language") or "").strip().lower()
            if req_lang in AVAILABLE_LANGUAGES:
                lang_mode = req_lang
    except Exception as exc:
        logger.warning("Failed waiting for start frame: %s", exc)
        await ws.close()
        return

    persona_name = settings.persona_meta()["short_name"]
    lang_meta = AVAILABLE_LANGUAGES[lang_mode]
    connect_suffix = f" ({lang_meta['short']})" if lang_mode != "auto" else ""
    await send_json({
        "type": "status",
        "state": "connecting",
        "message": f"Connecting to {persona_name}{connect_suffix}...",
    })

    camera_acquired = False
    if video_enabled:
        camera.acquire()
        camera_acquired = True

    stop_event = asyncio.Event()
    video_flag = {"enabled": video_enabled}
    retranscribe_tasks: set[asyncio.Task[Any]] = set()

    try:
        system_instruction = await build_system_instruction(
            settings, weather_service, tv, roomba, news, google, language_mode=lang_mode
        )

        client = genai.Client(
            api_key=settings.gemini_api_key,
            http_options={"api_version": "v1beta"},
        )

        voice_cfg = types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                voice_name=settings.gemini_voice
            )
        )
        if lang_mode != "auto" and lang_meta["bcp47"]:
            bcp47 = lang_meta["bcp47"]
            speech_cfg = types.SpeechConfig(voice_config=voice_cfg, language_code=bcp47)
            tx_langs = [bcp47]
        else:
            speech_cfg = types.SpeechConfig(voice_config=voice_cfg)
            tx_langs = ALLOWED_LANGUAGES

        config_kwargs: dict[str, Any] = dict(
            response_modalities=["AUDIO"],
            speech_config=speech_cfg,
            input_audio_transcription=types.AudioTranscriptionConfig(
                language_codes=tx_langs,
            ),
            output_audio_transcription=types.AudioTranscriptionConfig(
                language_codes=tx_langs,
            ),
            system_instruction=types.Content(
                parts=[types.Part(text=system_instruction)]
            ),
        )
        tools = build_smart_home_tools(tv, roomba, news, weather_service, google)
        if tools:
            config_kwargs["tools"] = tools

        config = types.LiveConnectConfig(**config_kwargs)

        async def _retranscribe_turn(
            turn_id: int,
            pcm_bytes: bytes,
            sample_rate: int,
            orig_text: str,
            target_lang: str | None,
        ) -> None:
            try:
                wav_bytes = await asyncio.to_thread(_pcm_to_wav, pcm_bytes, sample_rate)
                if lang_mode != "auto":
                    target_name = AVAILABLE_LANGUAGES[lang_mode]["name"]
                    prompt = (
                        f"Transcribe the spoken audio verbatim in {target_name}. "
                        f"Output ONLY the exact spoken words in {target_name}, with no translation, "
                        "no timestamps, no explanations, and no markdown."
                    )
                else:
                    hint = (
                        f" (likely {AVAILABLE_LANGUAGES[target_lang]['name']})"
                        if target_lang in AVAILABLE_LANGUAGES
                        else ""
                    )
                    prompt = (
                        f"Transcribe the spoken audio verbatim in the exact language spoken{hint}. "
                        "The spoken language is strictly one of: English, Hebrew, or Russian. "
                        "Do NOT translate into another language. Output ONLY the exact spoken words in the "
                        "spoken language's native script (Latin for English, Hebrew script for Hebrew, "
                        "Cyrillic for Russian), with no timestamps, no explanations, and no markdown."
                    )
                resp = await asyncio.wait_for(
                    client.aio.models.generate_content(
                        model=RETRANSCRIBE_MODEL,
                        contents=[
                            types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                            prompt,
                        ],
                        config=types.GenerateContentConfig(temperature=0.0),
                    ),
                    timeout=10.0,
                )
                raw = (resp.text or "").strip()
                cleaned = _filter_transcript(raw, strict_chunk=False)
                if cleaned and cleaned.strip() != orig_text.strip() and not stop_event.is_set():
                    logger.info(
                        "Synced mismatched turn %d transcript (%s): %r -> %r",
                        turn_id,
                        lang_mode,
                        orig_text[:60],
                        cleaned[:60],
                    )
                    await send_json({
                        "type": "transcript_replace",
                        "turn_id": turn_id,
                        "role": "assistant",
                        "text": cleaned.strip(),
                    })
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("Turn %d re-transcription skipped: %s", turn_id, exc)

        last_user_lang: str | None = lang_mode if lang_mode != "auto" else None
        user_turn_chunks: list[str] = []

        async with client.aio.live.connect(model=settings.gemini_model, config=config) as session:
            await send_json({"type": "status", "state": "connected", "message": "Listening..."})

            if initial_prompt:
                if lang_mode == "auto":
                    det, _ = _detect_dominant_lang(initial_prompt)
                    if det:
                        last_user_lang = det
                await send_json({"type": "transcript", "role": "user", "text": initial_prompt, "final": True})
                await session.send_realtime_input(text=initial_prompt)

            async def client_to_gemini() -> None:
                nonlocal camera_acquired, last_user_lang
                try:
                    while not stop_event.is_set():
                        msg = await ws.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if "bytes" in msg and msg["bytes"]:
                            await session.send_realtime_input(
                                audio=types.Blob(
                                    data=msg["bytes"],
                                    mime_type="audio/pcm;rate=16000",
                                )
                            )
                        elif "text" in msg and msg["text"]:
                            data = json.loads(msg["text"])
                            mtype = data.get("type")
                            if mtype == "stop":
                                break
                            elif mtype == "video_toggle":
                                want = bool(data.get("enabled", False))
                                video_flag["enabled"] = want
                                if want and not camera_acquired:
                                    camera.acquire()
                                    camera_acquired = True
                                elif not want and camera_acquired:
                                    camera.release()
                                    camera_acquired = False
                            elif mtype == "text" and data.get("text"):
                                txt = str(data["text"]).strip()
                                if txt:
                                    if lang_mode == "auto":
                                        det, _ = _detect_dominant_lang(txt)
                                        if det:
                                            last_user_lang = det
                                    await send_json({"type": "transcript", "role": "user", "text": txt, "final": True})
                                    await session.send_realtime_input(text=txt)
                except WebSocketDisconnect:
                    pass
                except Exception as exc:
                    logger.warning("client_to_gemini ended: %s", exc)
                finally:
                    stop_event.set()

            async def camera_to_gemini() -> None:
                try:
                    while not stop_event.is_set():
                        if video_flag["enabled"]:
                            jpeg = await asyncio.to_thread(camera.get_latest_jpeg, 0.5)
                            if jpeg and not stop_event.is_set():
                                await session.send_realtime_input(
                                    video=types.Blob(data=jpeg, mime_type="image/jpeg")
                                )
                        await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.warning("camera_to_gemini ended: %s", exc)

            async def gemini_to_client() -> None:
                nonlocal last_user_lang
                sent_rate: int | None = None
                active_turn_id = 0
                in_assistant_turn = False
                turn_audio = bytearray()
                turn_out_chunks: list[str] = []

                def ensure_turn_id() -> int:
                    nonlocal active_turn_id, in_assistant_turn
                    if not in_assistant_turn:
                        active_turn_id += 1
                        in_assistant_turn = True
                        user_turn_chunks.clear()
                    return active_turn_id

                try:
                    while not stop_event.is_set():
                        async for response in session.receive():
                            if stop_event.is_set():
                                break

                            # Handle Gemini Live function calls (Samsung TV, Roomba, News, Weather)
                            if response.tool_call and response.tool_call.function_calls:
                                fn_responses: list[types.FunctionResponse] = []
                                for fc in response.tool_call.function_calls:
                                    fn_name = fc.name or ""
                                    fn_args = dict(fc.args or {})
                                    logger.info("Gemini tool_call: %s(%s)", fn_name, fn_args)
                                    if fn_name.startswith("weather_"):
                                        result, label, icon = await _execute_weather_tool(
                                            weather_service, settings, fn_name, fn_args
                                        )
                                    elif fn_name.startswith(("calendar_", "gmail_")) and google:
                                        result, label, icon = await _execute_google_tool(
                                            google, fn_name, fn_args
                                        )
                                    else:
                                        result, label, icon = await asyncio.to_thread(
                                            _execute_smart_home_tool, tv, roomba, news, settings, fn_name, fn_args
                                        )
                                    ok = bool(result.get("ok"))
                                    await send_json({
                                        "type": "tool",
                                        "ok": ok,
                                        "text": f"{icon} {label}" + ("" if ok else f" ({result.get('error', 'failed')})"),
                                    })
                                    fn_responses.append(
                                        types.FunctionResponse(
                                            id=fc.id,
                                            name=fn_name,
                                            response=result,
                                        )
                                    )
                                if fn_responses and not stop_event.is_set():
                                    await session.send_tool_response(function_responses=fn_responses)

                            sc = response.server_content
                            if sc is None:
                                continue

                            if sc.interrupted:
                                in_assistant_turn = False
                                turn_audio.clear()
                                turn_out_chunks.clear()
                                await send_json({"type": "interrupted"})

                            if sc.input_transcription and sc.input_transcription.text:
                                filtered_in = _filter_transcript(sc.input_transcription.text, strict_chunk=True)
                                if filtered_in:
                                    if lang_mode == "auto":
                                        user_turn_chunks.append(filtered_in)
                                        det, _ = _detect_dominant_lang("".join(user_turn_chunks))
                                        if det:
                                            last_user_lang = det
                                    await send_json({
                                        "type": "transcript",
                                        "role": "user",
                                        "text": filtered_in,
                                        "final": False,
                                    })
                                else:
                                    logger.debug("Filtered non-EN/HE/RU input transcript: %r", sc.input_transcription.text)

                            if sc.output_transcription and sc.output_transcription.text:
                                filtered_out = _filter_transcript(sc.output_transcription.text, strict_chunk=False)
                                if filtered_out:
                                    tid = ensure_turn_id()
                                    turn_out_chunks.append(filtered_out)
                                    await send_json({
                                        "type": "transcript",
                                        "role": "assistant",
                                        "turn_id": tid,
                                        "text": filtered_out,
                                        "final": False,
                                    })
                                else:
                                    logger.debug("Filtered non-EN/HE/RU output transcript: %r", sc.output_transcription.text)

                            if sc.model_turn and sc.model_turn.parts:
                                for part in sc.model_turn.parts:
                                    if part.inline_data and part.inline_data.data:
                                        mime = part.inline_data.mime_type or "audio/pcm;rate=24000"
                                        rate = 24000
                                        if "rate=" in mime:
                                            try:
                                                rate = int(mime.split("rate=", 1)[1].split(";", 1)[0].strip())
                                            except ValueError:
                                                rate = 24000
                                        if sent_rate != rate:
                                            sent_rate = rate
                                            logger.info("Gemini audio format: %s (len=%d)", mime, len(part.inline_data.data))
                                            await send_json({"type": "audio_format", "rate": rate, "mime": mime})
                                        ensure_turn_id()
                                        if len(turn_audio) < MAX_TURN_AUDIO_BYTES:
                                            remain = MAX_TURN_AUDIO_BYTES - len(turn_audio)
                                            turn_audio.extend(part.inline_data.data[:remain])
                                        await send_bytes(part.inline_data.data)
                                    elif part.text and not getattr(part, "thought", False):
                                        filtered_txt = _filter_transcript(part.text, strict_chunk=False)
                                        if filtered_txt:
                                            tid = ensure_turn_id()
                                            turn_out_chunks.append(filtered_txt)
                                            await send_json({
                                                "type": "transcript",
                                                "role": "assistant",
                                                "turn_id": tid,
                                                "text": filtered_txt,
                                                "final": False,
                                            })
                                        else:
                                            logger.debug("Filtered non-EN/HE/RU assistant text: %r", part.text)

                            if sc.turn_complete:
                                if in_assistant_turn:
                                    tid = active_turn_id
                                    pcm_snap = bytes(turn_audio)
                                    out_snap = "".join(turn_out_chunks)
                                    rate_snap = sent_rate or 24000
                                    expected = lang_mode if lang_mode != "auto" else last_user_lang
                                    in_assistant_turn = False
                                    turn_audio.clear()
                                    turn_out_chunks.clear()

                                    if (
                                        len(pcm_snap) >= rate_snap  # >= 0.5s of 16-bit mono PCM
                                        and _needs_retranscription(expected, out_snap, lang_mode)
                                    ):
                                        rt_task = asyncio.create_task(
                                            _retranscribe_turn(tid, pcm_snap, rate_snap, out_snap, expected)
                                        )
                                        retranscribe_tasks.add(rt_task)
                                        rt_task.add_done_callback(retranscribe_tasks.discard)

                                await send_json({"type": "turn_complete"})
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    if not stop_event.is_set():
                        logger.exception("gemini_to_client error: %s", exc)
                        await send_json({"type": "status", "state": "error", "message": str(exc)})
                finally:
                    stop_event.set()

            tasks = [
                asyncio.create_task(client_to_gemini()),
                asyncio.create_task(camera_to_gemini()),
                asyncio.create_task(gemini_to_client()),
            ]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            stop_event.set()
            for t in pending:
                t.cancel()
            for t in list(retranscribe_tasks):
                t.cancel()
            await asyncio.gather(*pending, *list(retranscribe_tasks), return_exceptions=True)

    except Exception as exc:
        logger.exception("Gemini Live session error: %s", exc)
        await send_json({"type": "status", "state": "error", "message": f"Connection error: {exc}"})
    finally:
        if camera_acquired:
            camera.release()
        await send_json({"type": "status", "state": "closed", "message": "Session ended"})
        try:
            await ws.close()
        except Exception:
            pass
