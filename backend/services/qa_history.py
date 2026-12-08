"""Question-directed retrieval from persisted camera observations."""

import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any


_TOPICS = {
    "shooting": ("shooting", "shootings", "gunshot", "gunshots", "gunfire", "firearm", "ban sung", "no sung"),
    "robbery_motorbike": ("motorbike", "motorcycle", "vehicle", "cuop xe", "xe may"),
    "robbery_backpack": ("backpack", "balo", "ba lo"),
    "theft": ("theft", "steal", "robbery", "snatch", "cuop", "trom"),
    "violence fighting": ("violence", "fight", "fighting", "bao luc", "danh nhau"),
    "fire_smoke": ("fire", "smoke", "chay", "khoi"),
    "glasses eyeglasses sunglasses": ("glasses", "eyeglasses", "kinh mat", "deo kinh"),
}
_STOP_WORDS = set(
    "about across all an and any are at by did do does from had has have how in is it "
    "me of on or show tell that the their them there these they this to was were what "
    "when where which who with camera video event events footage happened happen incident "
    "incidents abnormal unusual detected detection appear appeared seen time date recent latest "
    "wear wearing wore carry carrying carried accessory accessories someone anyone person "
    "nay kia do nao co da cac cua nhung trong mot nguoi thay tung tat ca cho toi "
    "biet xay ra luc may gio ngay thoi gian o dau gi ai va tren qua su kien".split()
)


def _fold(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value.casefold().replace("đ", "d"))
    return "".join(char for char in normalized if not unicodedata.combining(char))


def _question_terms(question: str) -> tuple[str, ...]:
    folded = _fold(question)
    words = re.findall(r"\b[^\W_]+\b", folded)
    topics = [
        topic
        for topic, aliases in _TOPICS.items()
        if any(re.search(r"\b" + re.escape(alias) + r"\b", folded) for alias in aliases)
    ]
    return tuple(dict.fromkeys(topics + [
        word for word in words if len(word) >= 2 and word not in _STOP_WORDS and not word.isnumeric()
    ]))[:32]


def _question_dates(question: str, offset_minutes: int) -> list[str]:
    dates = []
    for value in re.findall(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})\b", question):
        try:
            parsed = datetime.strptime(value, "%d/%m/%Y" if "/" in value else "%Y-%m-%d")
        except ValueError:
            continue
        dates.append(parsed.date().isoformat())
    if not dates:
        local_now = datetime.now(timezone(timedelta(minutes=offset_minutes)))
        folded = _fold(question)
        if re.search(r"\b(?:yesterday|hom qua)\b", folded):
            dates.append((local_now.date() - timedelta(days=1)).isoformat())
        if re.search(r"\b(?:today|hom nay)\b", folded):
            dates.append(local_now.date().isoformat())
    return dates


def _relevance(terms: tuple[str, ...], *values: str | None) -> int:
    searchable = _fold(" ".join(str(value or "") for value in values)).replace("_", " ")
    words = set(re.findall(r"\b[^\W_]+\b", searchable))
    return sum(
        4 if " " in term else 1
        for term in terms if set(term.split()) <= words
    )


def register_question_relevance(connection: sqlite3.Connection, question: str) -> None:
    terms = _question_terms(question)
    connection.create_function(
        "qa_history_relevance", -1, lambda *values: _relevance(terms, *values), deterministic=True,
    )


def source_metadata(connection: sqlite3.Connection, source_id: str | None) -> dict:
    if not source_id:
        return {}
    if source_id.startswith("live_session_"):
        row = connection.execute(
            """SELECT s.started_at AS session_started_at, c.id AS camera_id,
                      c.name AS camera_name, c.location AS camera_location
               FROM surveillance_sessions s JOIN cameras c ON c.id = s.camera_id
               WHERE s.id = ?""",
            (source_id.removeprefix("live_session_"),),
        ).fetchone()
    else:
        row = connection.execute(
            "SELECT filename, created_at AS uploaded_at FROM qa_uploaded_videos WHERE video_id = ?",
            (source_id,),
        ).fetchone()
    return dict(row) if row else {}


def event_time(metadata: dict, seconds: float | None) -> str | None:
    source_time = metadata.get("uploaded_at") or metadata.get("session_started_at")
    if not source_time:
        return None
    try:
        timestamp = datetime.fromisoformat(source_time)
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        if metadata.get("session_started_at") and seconds is not None:
            timestamp += timedelta(seconds=seconds)
        return timestamp.isoformat(timespec="seconds")
    except (ValueError, OverflowError):
        return None


def collect_camera_history(
    connection: sqlite3.Connection,
    question: str,
    camera_id: int | None,
    live_source_id: str | None = None,
    *,
    timezone_offset_minutes: int = 0,
) -> dict[str, Any]:
    dates = _question_dates(question, timezone_offset_minutes)
    register_question_relevance(connection, question)

    def scope(time: str) -> tuple[str, list]:
        conditions = ["(? IS NULL OR c.id = ?)", "(? IS NULL OR ('live_session_' || s.id) = ?)"]
        params = [camera_id, camera_id, live_source_id, live_source_id]
        if dates:
            conditions.append(f"date({time}, ?) BETWEEN ? AND ?")
            params.extend((f"{timezone_offset_minutes:+d} minutes", min(dates), max(dates)))
        return " AND ".join(conditions), params

    def query(
        select: str, source: str, selections: str, time: str, limit: int,
        *, partition: str | None = None,
    ) -> list[dict]:
        where, params = scope(time)
        # All identifiers and expressions are supplied by the queries below.
        sql = f"""SELECT {select}, c.id AS camera_id, c.name AS camera_name,
                         c.location AS camera_location, s.started_at AS session_started_at,
                         'live_session_' || s.id AS session_or_video_id, {time} AS occurrence,
                         qa_history_relevance({selections}, c.name, c.location) AS relevance
                  FROM {source}
                  JOIN cameras c ON c.id = s.camera_id
                  WHERE {where}"""
        if partition:
            sql = f"""WITH candidates AS ({sql}), ranked AS (
                          SELECT *, ROW_NUMBER() OVER (
                              PARTITION BY {partition} ORDER BY relevance DESC, occurrence DESC
                          ) AS position FROM candidates
                      )
                      SELECT * FROM ranked WHERE position = 1"""
        rows = connection.execute(
            f"{sql} ORDER BY relevance DESC, occurrence DESC LIMIT ?",
            (*params, limit + 1),
        ).fetchall()
        return [{key: row[key] for key in row.keys() if key not in ("position", "occurrence")} for row in rows]

    frame_source = """video_frames vf
        JOIN surveillance_sessions s ON vf.session_or_video_id = 'live_session_' || s.id
          AND vf.camera_id = s.camera_id"""
    frame_time = "julianday(s.started_at) + vf.timestamp_seconds / 86400.0"
    event_timestamp = "julianday(s.started_at) + se.start_timestamp / 86400.0"
    event_source = """security_events se JOIN surveillance_sessions s
        ON se.session_or_video_id = 'live_session_' || s.id AND se.camera_id = s.camera_id"""
    results = {
        "entities": (query(
            """de.id AS entity_id, vf.id AS frame_id, vf.timestamp_seconds, vf.frame_path,
               de.track_id, de.member_id, de.label, de.entity_type,
               COALESCE(de.observed_accessories_json, de.accessories_json) AS accessories_json,
               de.observed_accessories_json IS NOT NULL AS accessories_observed_at_frame,
               de.clothing_top_color, de.clothing_bottom_color, de.movement_direction,
               de.action_label, de.bbox_json, de.confidence, p.name AS member_name""",
            frame_source + """ JOIN detected_entities de ON de.frame_id = vf.id
                LEFT JOIN people p ON p.id = de.member_id""",
            """p.name, de.label, COALESCE(de.observed_accessories_json, de.accessories_json),
               de.clothing_top_color, de.clothing_bottom_color, de.action_label""",
            frame_time, 100,
            partition="session_or_video_id, entity_type, member_id, track_id, CASE WHEN track_id IS NULL THEN entity_id END",
        ), 100),
        "threats": (query(
            """dt.id AS threat_id, vf.id AS frame_id, dt.threat_type, dt.confidence,
               dt.snapshot_path, dt.description_en, dt.bbox_json, vf.timestamp_seconds""",
            frame_source + " JOIN danger_threats dt ON dt.frame_id = vf.id",
            "dt.threat_type, dt.description_en", frame_time, 30,
        ), 30),
        "security_events": (query(
            """se.id, se.event_type, se.start_timestamp, se.end_timestamp, se.confidence,
               se.primary_frame_id, se.snapshot_path, se.actor_track_ids_json,
               se.object_labels_json, se.bbox_json, se.metadata_json, se.status""",
            event_source,
            "se.event_type, se.object_labels_json", event_timestamp, 60,
        ), 60),
        "alerts": (query(
            "a.id, a.alert_type, a.message, a.confidence, a.created_at, p.name AS member_name",
            """alerts a JOIN surveillance_sessions s ON a.session_id = s.id
               LEFT JOIN people p ON p.id = a.member_id""",
            "a.alert_type, a.message, p.name", "julianday(a.created_at)", 40,
        ), 40),
        "detection_logs": (query(
            "d.id, d.member_id, d.track_id, d.status, d.confidence, d.detected_at, p.name AS member_name",
            """detection_logs d JOIN surveillance_sessions s ON d.session_id = s.id
               LEFT JOIN people p ON p.id = d.member_id""",
            "d.status, p.name", "julianday(d.detected_at)", 60,
        ), 60),
    }
    context: dict[str, Any] = {
        "camera_history": True,
        "retrieval_limits_reached": [key for key, (rows, limit) in results.items() if len(rows) > limit],
    }
    if re.search(r"\b(?:how many|count|total|bao nhieu|tong so)\b", _fold(question)):
        where, params = scope(event_timestamp)
        totals = connection.execute(
            f"""SELECT c.name AS camera_name, c.location AS camera_location,
                       se.event_type, COUNT(*) AS total
                FROM {event_source} JOIN cameras c ON c.id = s.camera_id
                WHERE {where}
                GROUP BY c.id, se.event_type
                ORDER BY qa_history_relevance(se.event_type, c.name, c.location) DESC, total DESC
                LIMIT 201""",
            params,
        ).fetchall()
        context["security_event_totals"] = [dict(row) for row in totals[:200]]
        if len(totals) > 200:
            context["retrieval_limits_reached"].append("security_event_totals")
    for key, (rows, limit) in results.items():
        context[key] = rows[:limit]
        for row in context[key]:
            seconds = row.get("start_timestamp", row.get("timestamp_seconds"))
            recorded_at = row.get("detected_at") or row.get("created_at")
            row["occurred_at"] = event_time({"uploaded_at": recorded_at}, None) if recorded_at else event_time(row, seconds)
            if row.get("end_timestamp") is not None:
                row["ended_at"] = event_time(row, row["end_timestamp"])
    return context


def collect_surveillance_upload_history(connection: sqlite3.Connection, question: str) -> dict:
    register_question_relevance(connection, question)
    incidents = connection.execute(
        """SELECT h.filename, h.uploaded_at, json_extract(e.value, '$.event_type') AS event_type,
                  json_extract(e.value, '$.timestamp_seconds') AS start_timestamp,
                  json_extract(e.value, '$.end_timestamp_seconds') AS end_timestamp,
                  json_extract(e.value, '$.description') AS description_en,
                  json_extract(e.value, '$.evidence_source') AS evidence_source,
                  'needs_review' AS verification_status,
                  qa_history_relevance(h.filename, json_extract(e.value, '$.event_type'),
                      json_extract(e.value, '$.description')) AS relevance
           FROM surveillance_upload_history h JOIN json_each(h.incidents_json) e
           ORDER BY relevance DESC, h.uploaded_at DESC, start_timestamp
           LIMIT 61"""
    ).fetchall()
    coverage = connection.execute(
        """SELECT filename, uploaded_at, action_model_status, gemini_review_status
           FROM surveillance_upload_history
           ORDER BY qa_history_relevance(filename) DESC, uploaded_at DESC LIMIT 40"""
    ).fetchall()
    rows = [dict(row) for row in incidents[:60]]
    for row in rows:
        row["occurred_at"] = event_time({"uploaded_at": row["uploaded_at"]}, None)
    return {
        "surveillance_upload_history": True,
        "security_events": rows,
        "upload_review_coverage": [dict(row) for row in coverage],
        "retrieval_limits_reached": ["security_events"] if len(incidents) > 60 else [],
    }


def camera_history_fallback(question: str, context: dict, language: str) -> dict:
    english = language == "en"
    folded = _fold(question)
    terms = _question_terms(question)
    wants_sightings = bool(re.search(
        r"\b(?:who|where|appear\w*|seen|sighting\w*|wear\w*|glasses|accessor\w*|"
        r"xuat hien|kinh|phu kien)\b", folded,
    )) and not context.get("surveillance_upload_history")
    wants_accessories = bool(re.search(
        r"\b(?:wear\w*|glasses|accessor\w*|kinh|phu kien)\b", folded,
    ))
    keys = ("entities", "detection_logs") if wants_sightings else ("security_events", "alerts", "threats")
    rows = []
    for key in keys:
        for row in context.get(key, []):
            if wants_sightings and key == "entities" and row.get("entity_type") != "person":
                continue
            if wants_accessories and not row.get("accessories_json"):
                continue
            if row.get("occurred_at"):
                rows.append((key, row))

    ranked = [
        (row.get("relevance", _relevance(terms, row.get("event_type"), row.get("threat_type"),
                                        row.get("alert_type"), row.get("description_en"),
                                        row.get("message"), row.get("member_name"))), key, row)
        for key, row in rows
    ]
    best = max((score for score, _, _ in ranked), default=0)
    if best:
        rows = [(key, row) for score, key, row in ranked if score == best or (not wants_sightings and score > 0)]
    elif terms:
        rows = []
    # Frame-level threats can repeat the same incident many times.
    if not wants_sightings and any(key == "security_events" for key, _ in rows):
        event_groups = {
            (row.get("session_or_video_id"), row["event_type"])
            for key, row in rows if key == "security_events"
        }
        rows = [
            (key, row) for key, row in rows
            if key == "security_events" or
            (row.get("session_or_video_id"), row.get("alert_type") or row.get("threat_type")) not in event_groups
        ]
    summary = []
    evidence = []
    seen = set()
    for key, row in rows:
        if wants_sightings:
            label = row.get("member_name") or ("Unidentified person" if english else "Người chưa rõ danh tính")
        else:
            label = row.get("event_type") or row.get("alert_type") or row["threat_type"]
        place = " · ".join(filter(None, (row.get("camera_name"), row.get("camera_location"), row.get("filename"))))
        accessory_time_unknown = wants_accessories and not row.get("accessories_observed_at_frame")
        occurrence = (
            ("Accessory time unavailable" if english else "Chưa rõ thời điểm ghi nhận phụ kiện")
            if accessory_time_unknown else row["occurred_at"]
        )
        end = row.get("ended_at")
        if end and end != occurrence:
            occurrence += f" → {end}"
        track = row.get("track_id")
        identity = (row.get("session_or_video_id"), row.get("member_id") or track)
        if wants_accessories:
            try:
                accessories = [
                    item["label"] for item in json.loads(row["accessories_json"])
                    if isinstance(item, dict) and isinstance(item.get("label"), str)
                ]
            except (ValueError, TypeError):
                accessories = []
            if not accessories:
                continue
        record = (identity, label, place) if wants_sightings else (label, place, occurrence)
        if record in seen:
            continue
        seen.add(record)
        line = " · ".join(filter(None, (label.replace("_", " "), place, occurrence)))
        if row.get("verification_status") == "needs_review":
            line = ("Needs review · " if english else "Cần xem lại · ") + line
        if context.get("surveillance_upload_history"):
            line += f" · {row['start_timestamp']:.1f}s"
            if row.get("description_en"):
                line += f" · {row['description_en']}"
        if wants_accessories:
            line += " · " + ", ".join(dict.fromkeys(accessories))
        summary.append(f"- {line}")
        frame_id = row.get("frame_id") or row.get("primary_frame_id")
        if frame_id and not accessory_time_unknown and len(evidence) < 3:
            start = row.get("start_timestamp", row.get("timestamp_seconds", 0))
            evidence.append({
                "frame_id": frame_id, "start_timestamp": start,
                "end_timestamp": row.get("end_timestamp", start),
                "snapshot_path": row.get("frame_path") or row.get("snapshot_path") or "",
                "explanation": line, "confidence": row.get("confidence"),
                "event_type": row.get("event_type") or row.get("threat_type"),
            })
        if len(summary) == 10:
            break
    if summary:
        heading = "Matching observations from the available records" if english else "Các ghi nhận phù hợp trong dữ liệu hiện có"
        response = heading + "\n\n" + "\n".join(summary)
    else:
        response = ("I couldn't find a matching observation in the available records."
                    if english else "Tôi chưa tìm thấy ghi nhận phù hợp trong dữ liệu hiện có.")
        if context.get("surveillance_upload_history") and any(
            row["gemini_review_status"] != "completed" and row["action_model_status"] != "available"
            for row in context["upload_review_coverage"]
        ):
            response += (
                " Some saved uploads have no completed action review."
                if english else " Một số video đã lưu chưa được phân tích hành động đầy đủ."
            )
    return {
        "response_vi": response, "translated_query_en": question,
        "question_type": "identity" if wants_sightings else "temporal", "evidences": evidence,
    }
