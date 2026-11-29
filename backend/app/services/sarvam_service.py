import logging

import httpx
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.db.models import CallLog, Match, Student
from app.services.vapi_service import clean_phone_e164, finalize_call_log

logger = logging.getLogger(__name__)


def _sarvam_headers() -> dict[str, str]:
    if not settings.SARVAM_API_KEY:
        raise ValueError("SARVAM_API_KEY is not configured.")
    return {
        "X-API-Key": settings.SARVAM_API_KEY,
        "Content-Type": "application/json",
    }


def get_sarvam_preflight_status() -> dict:
    """Inspect Sarvam Voice Agents configuration and deployment readiness."""
    issues: list[str] = []
    missing = []
    if not settings.SARVAM_API_KEY:
        missing.append("SARVAM_API_KEY")
    if not settings.SARVAM_ORG_ID:
        missing.append("SARVAM_ORG_ID")
    if not settings.SARVAM_WORKSPACE_ID:
        missing.append("SARVAM_WORKSPACE_ID")
    if not settings.sarvam_app_id:
        missing.append("APP_ID")
    if not settings.sarvam_connection_id:
        missing.append("CONNECTION_ID")
    if not settings.sarvam_agent_phone_number:
        missing.append("AGENT_PHONE_NUMBER")

    if missing:
        issues.append(f"Missing Sarvam configuration in .env: {', '.join(missing)}")

    deployments_count = 0
    if settings.SARVAM_API_KEY and settings.SARVAM_ORG_ID and settings.SARVAM_WORKSPACE_ID:
        try:
            url = (
                f"{settings.SARVAM_BASE_URL}/app-authoring/v1/orgs/{settings.SARVAM_ORG_ID}"
                f"/workspaces/{settings.SARVAM_WORKSPACE_ID}/deployments"
            )
            resp = httpx.get(url, headers=_sarvam_headers(), timeout=10)
            if resp.status_code == 200:
                deployments_count = int(resp.json().get("total", 0))
            else:
                issues.append(f"Sarvam API check returned HTTP {resp.status_code}: {resp.text[:200]}")
        except Exception as exc:
            issues.append(f"Could not reach Sarvam Voice Agents API: {exc}")

    return {
        "provider": "sarvam",
        "app_id": settings.sarvam_app_id,
        "app_version": settings.sarvam_app_version,
        "connection_id": settings.sarvam_connection_id,
        "phone_number": settings.sarvam_agent_phone_number,
        "language": settings.SARVAM_DEFAULT_LANGUAGE,
        "deployments_count": deployments_count,
        "public_base_url": settings.PUBLIC_BASE_URL,
        "vapi_web_ready": bool(settings.VAPI_PUBLIC_KEY and settings.VAPI_ASSISTANT_ID),
        "issues": issues,
    }


def build_sarvam_outbound_payload(
    db: Session,
    match: Match,
    call_log_id: int,
) -> dict:
    """
    Build the exact OutboundRequest payload documented at:
    https://docs.sarvam.ai/voice-agents/api/instant-outbound/create
    """
    if not all(
        [
            settings.SARVAM_ORG_ID,
            settings.SARVAM_WORKSPACE_ID,
            settings.sarvam_app_id,
            settings.sarvam_connection_id,
            settings.sarvam_agent_phone_number,
        ]
    ):
        raise ValueError(
            "Incomplete Sarvam configuration. Ensure SARVAM_API_KEY, SARVAM_ORG_ID, "
            "SARVAM_WORKSPACE_ID, APP_ID, APP_VERSION, CONNECTION_ID, and AGENT_PHONE_NUMBER are set."
        )

    other_matches = (
        db.query(Match)
        .options(joinedload(Match.company))
        .filter(Match.student_id == match.student_id, Match.id != match.id)
        .order_by(Match.fit_score.desc())
        .limit(5)
        .all()
    )
    other_summary = "; ".join(
        f"{m.company.company_name} ({m.company.role}, {m.fit_score}% fit, CTC {m.company.ctc or 'N/A'})"
        for m in other_matches
    )

    student_name = match.student.user.name
    company_name = match.company.company_name
    role = match.company.role
    ctc = match.company.ctc or "See placement portal"
    deadline = str(match.company.deadline) if match.company.deadline else "See placement portal"
    reg_url = match.company.registration_url or "Available on PlaceCall AI portal"
    parsed = match.resume.parsed_skills if match.resume else {}
    skills_list = (
        parsed.get("skills", [])
        if isinstance(parsed, dict)
        else (parsed if isinstance(parsed, list) else [])
    )
    projects_list = parsed.get("projects", []) if isinstance(parsed, dict) else []
    pitch = match.match_pitch or (
        f"Your profile and technical skills align well with {company_name}'s {role} opening."
    )

    initial_bot_message = (
        f"Hello {student_name}, this is PlaceCall AI calling from your Campus Placement Cell. "
        f"We analyzed your resume against {company_name}'s {role} drive and found a {match.fit_score} percent match, "
        f"so you can register for this company. {pitch} "
        "Would you like to hear the job description details or should I send the registration link to your email?"
    )

    payload: dict = {
        "app_config": {
            "app_id": settings.sarvam_app_id,
            "app_version": int(settings.sarvam_app_version),
            "app_type": "agent",
            "connection_config": {
                "connection_id": settings.sarvam_connection_id,
                "agent_phone_number": clean_phone_e164(settings.sarvam_agent_phone_number),
            },
            "agent_variables": {
                "student_name": student_name,
                "student_email": match.student.user.email,
                "student_branch": match.student.branch or "N/A",
                "student_cgpa": str(float(match.student.cgpa)),
                "student_skills": ", ".join(str(s) for s in skills_list[:20]),
                "student_projects": " | ".join(str(p) for p in projects_list[:5]),
                "company_name": company_name,
                "role": role,
                "ctc": ctc,
                "deadline": deadline,
                "fit_score": str(match.fit_score),
                "match_pitch": pitch,
                "missing_skills": ", ".join(match.missing_skills or []),
                "registration_url": reg_url,
                "jd_text": match.company.jd_text[:2500],
                "other_matched_companies": other_summary or "None",
            },
            "app_overrides": {
                "initial_bot_message": initial_bot_message,
                "initial_language_name": settings.SARVAM_DEFAULT_LANGUAGE,
            },
        },
        "user_config": {
            "user_phone_number": clean_phone_e164(match.student.phone),
        },
    }

    if settings.PUBLIC_BASE_URL.startswith("https://"):
        payload["webhook_config"] = {
            "url": f"{settings.PUBLIC_BASE_URL}{settings.API_V1_PREFIX}/sarvam/webhook",
            "metadata": {
                "match_id": match.id,
                "call_log_id": call_log_id,
            },
        }

    return payload


def trigger_outbound_sarvam_call(db: Session, match: Match, call_log: CallLog) -> str:
    """Trigger an instant outbound call via Sarvam Voice Agents API and return attempt_id."""
    url = (
        f"{settings.SARVAM_BASE_URL}/outbounds/v1/orgs/{settings.SARVAM_ORG_ID}"
        f"/workspaces/{settings.SARVAM_WORKSPACE_ID}/outbounds"
    )
    payload = build_sarvam_outbound_payload(db=db, match=match, call_log_id=call_log.id)

    resp = httpx.post(url, headers=_sarvam_headers(), json=payload, timeout=20)
    if resp.status_code >= 400:
        try:
            err_json = resp.json()
            err_msg = err_json.get("detail") or err_json.get("message") or str(err_json)
        except Exception:
            err_msg = resp.text
        raise ValueError(f"Sarvam outbound error ({resp.status_code}): {err_msg}")

    data = resp.json()
    attempt_id = data.get("attempt_id")
    if not attempt_id:
        raise ValueError(f"Unexpected Sarvam response: {data}")
    return str(attempt_id)


def handle_sarvam_webhook_event(db: Session, payload: dict) -> dict:
    """
    Handle post-call webhook payload from Sarvam Instant Outbound:
    https://docs.sarvam.ai/voice-agents/api/instant-outbound/webhook-payload
    """
    attempt_id = payload.get("attempt_id")
    webhook_cfg = payload.get("webhook_config") or {}
    metadata = webhook_cfg.get("metadata") or {}
    call_log_id = metadata.get("call_log_id")

    call_log = None
    if call_log_id:
        call_log = db.query(CallLog).filter(CallLog.id == int(call_log_id)).first()
    if not call_log and attempt_id:
        call_log = db.query(CallLog).filter(CallLog.twilio_call_sid == str(attempt_id)).first()
    if not call_log:
        logger.warning("Sarvam webhook received for unknown attempt_id=%s", attempt_id)
        return {"status": "ignored"}

    raw_status = str(payload.get("status") or "").lower()
    status_map = {
        "connected": "COMPLETED",
        "no_answer": "NO_ANSWER",
        "busy": "NO_ANSWER",
        "failed": "FAILED",
    }
    mapped_status = status_map.get(raw_status, "COMPLETED")

    turns = payload.get("interaction_transcript") or []
    lines = []
    for turn in turns:
        role_label = "AI" if turn.get("role") == "agent" else "Student"
        text = str(turn.get("en_text") or "").strip()
        if text:
            lines.append(f"{role_label}: {text}")

    failure_reason = payload.get("failure_reason")
    if failure_reason:
        lines.append(f"System Note: {failure_reason}")

    transcript = "\n".join(lines)
    duration_raw = payload.get("duration")
    duration_sec = int(round(float(duration_raw))) if duration_raw is not None else None

    updated = finalize_call_log(
        db=db,
        call_log=call_log,
        transcript=transcript,
        call_status=mapped_status,
        duration_sec=duration_sec,
    )
    return {
        "status": "ok",
        "attempt_id": attempt_id,
        "call_status": updated.call_status,
        "student_outcome": updated.student_outcome,
        "link_sent": updated.link_sent,
    }
