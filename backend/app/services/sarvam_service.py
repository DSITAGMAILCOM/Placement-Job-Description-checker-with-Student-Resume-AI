from datetime import datetime, timedelta, timezone
import logging

import httpx
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.db.models import CallLog, Match, Student
from app.services.vapi_service import clean_phone_e164, finalize_call_log

logger = logging.getLogger(__name__)


def _sarvam_headers() -> dict[str, str]:
    api_key = settings.sarvam_voice_api_key
    if not api_key:
        raise ValueError("SAMVAAD_API_KEY (or SARVAM_API_KEY) is not configured.")
    return {
        "X-API-Key": api_key,
        "Content-Type": "application/json",
    }


def get_sarvam_preflight_status() -> dict:
    """Inspect Sarvam Voice Agents configuration and deployment readiness."""
    issues: list[str] = []
    missing = []
    if not settings.sarvam_voice_api_key:
        missing.append("SAMVAAD_API_KEY")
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
    if settings.sarvam_voice_api_key and settings.SARVAM_ORG_ID and settings.SARVAM_WORKSPACE_ID:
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

    missing_skills = [str(s).strip() for s in (match.missing_skills or []) if str(s).strip()]
    if missing_skills:
        skill_guidance = (
            f"Before appearing for the {role} assessment and interview, we strongly advise you to brush up on "
            f"{', '.join(missing_skills)} to strengthen your candidacy for this role."
        )
        skill_gaps_text = (
            f"Recommended skills to brush up on for the {role} role: {', '.join(missing_skills)}. "
            "Please advise the student professionally to review these competencies before the drive."
        )
    else:
        skill_guidance = (
            f"To maximize your readiness for the {role} interview process, we recommend brushing up on the core "
            "technical concepts and problem-solving skills outlined in the job description."
        )
        skill_gaps_text = (
            f"No major skill gaps identified; professionally advise the student to brush up on the core {role} "
            "technical fundamentals and project depth ahead of the interview."
        )

    deadline_phrase = (
        f"a registration deadline of {deadline}"
        if match.company.deadline
        else "applications open on the placement portal"
    )
    initial_bot_message = (
        f"Good day {student_name}. This is PlaceCall AI calling on behalf of your Campus Placement Cell. "
        f"We reviewed your resume against {company_name}'s {role} opportunity, offering {ctc} with {deadline_phrase}, "
        f"and recorded a {match.fit_score} percent alignment with your profile, making you eligible to apply. "
        f"{pitch} {skill_guidance} "
        "Would you like me to walk you through the role details or send the registration link to your email?"
    )

    if str(settings.sarvam_app_id or "").startswith("Conversatio-"):
        skills_str = ", ".join(str(s) for s in (skills_list or [])) or "See resume"
        projects_str = "; ".join(str(p) for p in (projects_list or [])[:4]) or "See resume"
        jd_excerpt = (match.company.jd_text or "").strip().replace("\n", " ")[:1800]
        agent_variables = {
            "user_name": student_name,
            "student_id": str(match.student_id),
            "company_name": company_name,
            "job_role": role,
            "match_percentage": f"{match.fit_score}%",
            "package_details": (
                f"CTC: {ctc}. Deadline: {deadline}. Registration Link: {reg_url}."
                + (f" Other matches: {other_summary}." if other_summary else "")
            ),
            "resume_summary": (
                f"Branch: {match.student.branch or 'N/A'}, CGPA: {float(match.student.cgpa)}. "
                f"Skills: {skills_str}. Key projects: {projects_str}. "
                f"Why you match: {pitch} {skill_guidance}"
            ),
            "job_description_summary": (
                f"Tone: Strictly formal, courteous, and professional Campus Placement Coordinator. "
                f"{skill_gaps_text} Role overview: {jd_excerpt}"
            ),
            "call_summary": "",
            "disposition": "",
        }
    else:
        agent_variables = {
            "user_name": student_name,
            "student_name": student_name,
            "student_id": str(match.student_id),
            "company_name": company_name,
            "job_role": role,
            "drive_deadline": deadline,
            "match_summary": (
                f"Tone: Strictly formal, courteous, and professional Campus Placement Coordinator. "
                f"Fit Score: {match.fit_score}%. CTC: {ctc}. {pitch} {skill_guidance} Registration link: {reg_url}"
            ),
            "skill_gaps": skill_gaps_text,
        }

    payload: dict = {
        "app_config": {
            "app_id": settings.sarvam_app_id,
            "app_version": int(settings.sarvam_app_version),
            "app_type": "agent",
            "connection_config": {
                "connection_id": settings.sarvam_connection_id,
                "agent_phone_number": clean_phone_e164(settings.sarvam_agent_phone_number),
            },
            "agent_variables": agent_variables,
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
    if resp.status_code == 422 and "not found in agent variables" in resp.text:
        # Retry cleanly without optional agent_variables if an agent schema differs
        retry_payload = dict(payload)
        retry_app_cfg = dict(payload["app_config"])
        retry_app_cfg.pop("agent_variables", None)
        retry_payload["app_config"] = retry_app_cfg
        resp = httpx.post(url, headers=_sarvam_headers(), json=retry_payload, timeout=20)

    if resp.status_code >= 400:
        try:
            err_json = resp.json()
            err_obj = err_json.get("error") if isinstance(err_json.get("error"), dict) else {}
            details = err_obj.get("data", {}).get("details") if isinstance(err_obj.get("data"), dict) else None
            base_msg = err_json.get("detail") or err_json.get("message") or err_obj.get("message")
            if base_msg and details:
                err_msg = f"{base_msg} — {details}"
            else:
                err_msg = details or base_msg or str(err_json)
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


def sync_pending_sarvam_calls(db: Session) -> int:
    """
    Poll Sarvam Analytics Attempts & Transcripts API for any INITIATED call logs
    so transcripts and outcomes populate even when local ngrok webhooks are offline.
    """
    pending = (
        db.query(CallLog)
        .filter(
            CallLog.call_status.in_(["INITIATED", "RINGING", "IN_PROGRESS"]),
            CallLog.twilio_call_sid.is_not(None),
        )
        .all()
    )
    if not pending or not (
        settings.sarvam_voice_api_key
        and settings.SARVAM_ORG_ID
        and settings.SARVAM_WORKSPACE_ID
        and settings.sarvam_app_id
    ):
        return 0

    now = datetime.now(timezone.utc)
    attempts_url = (
        f"{settings.SARVAM_BASE_URL}/analytics/v1/{settings.SARVAM_ORG_ID}"
        f"/{settings.SARVAM_WORKSPACE_ID}/{settings.sarvam_app_id}/attempts"
    )
    try:
        resp = httpx.get(
            attempts_url,
            headers=_sarvam_headers(),
            params={
                "start_datetime": (now - timedelta(hours=24)).isoformat(),
                "end_datetime": (now + timedelta(minutes=5)).isoformat(),
                "limit": 50,
            },
            timeout=10,
        )
        if resp.status_code != 200:
            return 0
        items = resp.json().get("items") or []
    except Exception as exc:
        logger.warning("Sarvam attempts sync failed: %s", exc)
        return 0

    by_attempt = {str(item.get("attempt_id")): item for item in items if item.get("attempt_id")}
    synced_count = 0

    for log in pending:
        item = by_attempt.get(str(log.twilio_call_sid))
        if not item:
            continue

        raw_status = str(item.get("connectivity_status") or "").lower()
        status_map = {
            "connected": "COMPLETED",
            "no_answer": "NO_ANSWER",
            "busy": "NO_ANSWER",
            "failed": "FAILED",
        }
        mapped_status = status_map.get(raw_status)
        if not mapped_status:
            continue

        lines: list[str] = []
        interaction_id = item.get("interaction_id")
        if interaction_id:
            try:
                t_url = (
                    f"{settings.SARVAM_BASE_URL}/analytics/v1/{settings.SARVAM_ORG_ID}"
                    f"/{settings.SARVAM_WORKSPACE_ID}/{settings.sarvam_app_id}/transcripts/{interaction_id}"
                )
                t_resp = httpx.get(t_url, headers=_sarvam_headers(), timeout=10)
                if t_resp.status_code == 200:
                    for msg in t_resp.json().get("messages") or []:
                        role_label = "AI" if msg.get("role") == "assistant" else "Student"
                        content = str(msg.get("content") or "").strip()
                        if content:
                            lines.append(f"{role_label}: {content}")
            except Exception as exc:
                logger.warning("Failed to fetch Sarvam transcript %s: %s", interaction_id, exc)

        failure_reason = item.get("failure_reason")
        if failure_reason and failure_reason != "NO_FAILURE_REASON":
            lines.append(f"System Note: {failure_reason}")

        duration_raw = item.get("duration_in_seconds")
        duration_sec = int(round(float(duration_raw))) if duration_raw is not None else None

        finalize_call_log(
            db=db,
            call_log=log,
            transcript="\n".join(lines),
            call_status=mapped_status,
            duration_sec=duration_sec,
        )
        synced_count += 1

    return synced_count
