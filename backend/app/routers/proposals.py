"""AI output = draft in ai_analyses. Nothing reaches clinical collections without therapist approval."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from ..auth import Principal, current_principal, require_write
from ..deps import audit, child_scope, get_repo, in_scope, owned_or_404
from ..repo.base import NotFound, now_iso
from ..services.ai_tools import PlanDraft, SessionDraft, TextDraft
from ..services.analysis import ActivityPlan, BehaviorAnalysis, IntegratedAnalysis
from ..services.stt.jobs import RecordingSummary
from .plans import create_plan_version

router = APIRouter(prefix="/proposals", tags=["proposals"])


class EditIn(BaseModel):
    payload: dict


def _get(repo, p, pid):
    try:
        pr = repo.get("ai_analyses", p.org_id, pid)
    except NotFound:
        raise HTTPException(404)
    return owned_or_404(repo, p, pr)


LINKS = ("session_id", "job_id")  # set (and checked against the child) when the draft was made; not editable


class _Loose(BaseModel):
    model_config = ConfigDict(extra="allow")


class IntegratedPayload(IntegratedAnalysis, _Loose):
    pass


class BehaviorPayload(BehaviorAnalysis, _Loose):
    pass


class ActivityPayload(ActivityPlan, _Loose):
    requested_time_minutes: int | None = Field(default=None, ge=1, le=180)


class RecordingPayload(_Loose):
    sections: RecordingSummary
    kind: str | None = None
    date: str | None = None
    start: str | None = None
    end: str | None = None
    minutes: int | None = None
    counselor: str | None = None
    job_id: str | None = None
    transcript_edited: bool | None = None
    duration_seconds: float | None = None
    chunks_failed: int | None = None
    llm_model: str | None = None


class ConsultationPayload(_Loose):
    date: str | None = None
    start: str | None = None
    end: str | None = None
    minutes: int | None = None
    counselor: str | None = None
    participants: str | list | None = None
    topics: str | list | None = None
    summary: str | None = None
    session_summary: str | None = None
    parent_concerns: str | None = None
    guidance_given: str | None = None
    home_activities: str | None = None
    follow_up: str | None = None
    transcript: str | None = None
    duration_seconds: float | None = None


PAYLOAD_MODELS = {
    "treatment_plan": PlanDraft,
    "session_note": SessionDraft,
    "parent_guidance": TextDraft,
    "integrated_analysis": IntegratedPayload,
    "behavior_analysis": BehaviorPayload,
    "activity_plan": ActivityPayload,
    "recording_summary": RecordingPayload,
    "consultation_recording": ConsultationPayload,
}


def validate_payload(kind: str, payload: dict) -> dict:
    model = PAYLOAD_MODELS.get(kind)
    if model is None:
        raise HTTPException(422, "unknown proposal kind")
    try:
        parsed = model.model_validate(payload)
    except ValidationError as error:
        raise HTTPException(422, "초안 형식이 올바르지 않습니다") from error
    data = parsed.model_dump(mode="json")
    # Keep server-owned link fields even when the schema does not list them as required edits.
    for key in LINKS:
        if key in payload:
            data[key] = payload[key]
    return data


@router.get("")
def list_pending(child_id: str | None = None, p: Principal = Depends(current_principal), repo=Depends(get_repo)):
    rows = in_scope(repo.list("ai_analyses", p.org_id, status="draft"), child_scope(repo, p))
    return [r for r in rows if not child_id or r.get("child_id") == child_id]


@router.put("/{pid}")
def edit(pid: str, body: EditIn, p: Principal = Depends(require_write), repo=Depends(get_repo)):
    pr = _get(repo, p, pid)
    if pr["status"] != "draft":
        raise HTTPException(409)
    payload = {k: v for k, v in body.payload.items() if k not in LINKS} | {k: pr["payload"][k] for k in LINKS if k in pr["payload"]}
    payload = validate_payload(pr["kind"], payload)
    return repo.update("ai_analyses", p.org_id, pid, {"payload": payload, "edited_by": p.uid})


@router.post("/{pid}/reject")
def reject(pid: str, p: Principal = Depends(require_write), repo=Depends(get_repo)):
    pr = _get(repo, p, pid)
    if pr["status"] != "draft":
        raise HTTPException(409)
    audit(repo, p, "reject", "ai_analyses", pid, pr.get("child_id"))
    if pr["kind"] == "recording_summary":
        _settle_recording(repo, p, pr["payload"].get("job_id"), "rejected")
    return repo.update("ai_analyses", p.org_id, pid, {"status": "rejected"})


def _settle_recording(repo, p: Principal, job_id: str | None, status: str, **extra):
    """A recording job is finished once its draft is approved or rejected, so it no longer shows as 검토 대기."""
    if not job_id:
        return
    try:
        repo.update("stt_jobs", p.org_id, job_id, {"status": status, "settled_at": now_iso(), **extra})
    except NotFound:
        pass


@router.post("/{pid}/approve")
def approve(pid: str, p: Principal = Depends(require_write), repo=Depends(get_repo)):
    pr = _get(repo, p, pid)
    if pr["status"] != "draft":
        raise HTTPException(409, f"proposal is {pr['status']}")
    kind, d, child = pr["kind"], pr["payload"], pr["child_id"]
    if kind == "treatment_plan":  # lands as a *draft* plan version; plan approval is a separate explicit step
        result = create_plan_version(repo, p, child, d["goals"], d.get("rationale"), "ai_approved_draft", via_ai=True)
        target = ("treatment_plans", result["id"])
    elif kind == "session_note":
        result = repo.create("session_notes", p.org_id, {"session_id": d["session_id"], "child_id": child, "text": d["text"],
                                                         "source": "ai_edited_by_therapist", "status": "approved"})
        target = ("session_notes", result["id"])
    elif kind == "parent_guidance":
        result = repo.create("generated_documents", p.org_id, {"child_id": child, "doc_type": "parent_guidance",
                                                               "text": d["text"], "status": "approved"})
        target = ("generated_documents", result["id"])
    elif kind in ("integrated_analysis", "behavior_analysis"):
        result = repo.create("clinical_analyses", p.org_id, {"child_id": child, "kind": kind,
                                                              "payload": d, "status": "approved",
                                                              "approved_by": p.uid})
        target = ("clinical_analyses", result["id"])
    elif kind == "consultation_recording":  # therapist-reviewed draft from a consultation recording
        keys = ("date", "start", "end", "minutes", "counselor", "participants", "topics", "summary", "session_summary",
                "parent_concerns", "guidance_given", "home_activities", "follow_up", "transcript", "duration_seconds")
        result = repo.create("parent_consultations", p.org_id, {**{k: d.get(k) for k in keys}, "child_id": child,
                                                                "source": "recording_ai_approved", "created_by": p.uid})
        target = ("parent_consultations", result["id"])
    elif kind == "recording_summary":  # 8-section draft from a long recording, as edited by the therapist
        try:
            t = repo.get("stt_transcripts", p.org_id, d["job_id"])
            transcript = t.get("edited_text") or t.get("text")
        except NotFound:
            transcript = None
        result = repo.create("recording_records", p.org_id, {
            "child_id": child, "job_id": d.get("job_id"), "kind": d.get("kind", "session"), "date": d.get("date"),
            "start": d.get("start"), "end": d.get("end"), "minutes": d.get("minutes"), "counselor": d.get("counselor"),
            "sections": d.get("sections", {}), "transcript": transcript, "duration_seconds": d.get("duration_seconds"),
            "source": "recording_ai_approved", "created_by": p.uid})
        target = ("recording_records", result["id"])
        _settle_recording(repo, p, d.get("job_id"), "approved", record_id=result["id"])
    elif kind == "activity_plan":
        result = repo.create("therapy_activities", p.org_id, {"child_id": child, "payload": d,
                                                              "status": "approved", "approved_by": p.uid})
        target = ("therapy_activities", result["id"])
    else:
        raise HTTPException(422, "unknown proposal kind")
    audit(repo, p, "approve", target[0], target[1], child, via_ai=True)
    repo.update("ai_analyses", p.org_id, pid, {"status": "approved", "approved_by": p.uid, "result": target[1]})
    return {"applied_to": target[0], "id": target[1]}
