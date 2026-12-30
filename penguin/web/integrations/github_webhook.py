"""Authenticate GitHub events and acknowledge only durable admission."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

from penguin.web.services.github_authority import (
    authorize_destination,
    command_for,
    is_bot,
)
from penguin.web.services.github_delivery import (
    AdmissionFull,
    Delivery,
    DeliveryQueue,
    digest,
)
from penguin.web.services.web_admission import AdmissionUnavailable

__all__ = ["github_webhook", "parse_delivery", "router", "verify_github_signature"]

router = APIRouter(prefix="/api/v1/integrations/github", tags=["integrations"])

_MAX_BYTES = 2 * 1024 * 1024


def verify_github_signature(
    payload_body: bytes, signature_header: str, secret: str
) -> bool:
    """Verify the exact raw request body before parsing or admitting it."""
    if not secret or not re.fullmatch(r"sha256=[0-9a-f]{64}", signature_header):
        return False
    expected = hmac.new(secret.encode(), payload_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header[7:])


def _id(value: Any) -> int:
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("Invalid GitHub ID")
    return value


def _user(user: dict[str, Any]) -> tuple[int, str] | None:
    login = user.get("login")
    kind = user.get("type")
    if not isinstance(login, str) or not isinstance(kind, str):
        raise ValueError("Invalid sender")
    if is_bot(login, kind):
        return None
    if kind.lower() != "user" or not re.fullmatch("[a-zA-Z0-9_-]{1,100}", login):
        raise ValueError("Unsupported sender")
    return _id(user.get("id")), login.lower()


def parse_delivery(event: str, payload: dict[str, Any]) -> Delivery | None:
    """Select explicit human commands and opted-in reviews for the configured repo."""
    repo = payload.get("repository") or {}
    name = str(repo.get("full_name") or "").lower()
    configured = os.getenv("GITHUB_REPOSITORY", "").strip().lower()
    if configured and name != configured:
        raise PermissionError("Unexpected repository")
    action = payload.get("action")
    manual = event == "issue_comment" and action == "created"
    automatic = (
        event == "pull_request"
        and action in {"opened", "synchronize", "reopened", "ready_for_review"}
        and os.getenv("PENGUIN_GITHUB_AUTO_REVIEW") == "true"
    )
    if not (manual or automatic):
        return None
    if not configured or not re.fullmatch(r"[a-z0-9-]+/[a-z0-9_.-]+", name):
        raise PermissionError("A repository is required")
    sender = _user(payload["sender"])
    if sender is None:
        return None
    comment_id = 0
    head = body_hash = ""
    if manual:
        comment = payload["comment"]
        user = _user(comment["user"])
        if user is None:
            return None
        if sender != user:
            raise PermissionError("Actor mismatch")
        body = comment["body"]
        command = command_for(body)
        if not command:
            return None
        issue = payload["issue"]
        if command == "review" and "pull_request" not in issue:
            return None
        number = _id(issue["number"])
        comment_id = _id(comment["id"])
        body_hash = digest(body)
    else:
        pr = payload["pull_request"]
        if pr.get("draft"):
            return None
        number = _id(pr["number"])
        head = pr["head"]["sha"]
        if not re.fullmatch("[0-9a-f]{40}", head):
            raise ValueError("Invalid review revision")
        command = "review"
    installation = payload.get("installation")
    job = Delivery(
        name,
        _id(repo["id"]),
        _id(installation["id"]) if installation else 0,
        number,
        *sender,
        command,
        comment_id,
        body_hash,
        head,
    )
    authorize_destination(job)
    return job


async def _authenticated_payload(request: Request) -> dict[str, Any]:
    secret = os.getenv("GITHUB_WEBHOOK_SECRET")
    if not secret:
        raise HTTPException(status_code=500, detail="Webhook secret not configured")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > _MAX_BYTES:
            raise HTTPException(status_code=413, detail="Webhook payload too large")
        data.extend(chunk)
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not verify_github_signature(bytes(data), signature, secret):
        raise HTTPException(status_code=401, detail="Invalid signature")
    try:
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc


def _reserve(
    queue: DeliveryQueue | None, identifier: str, job: Delivery | None
) -> bool:
    if queue is not None:
        return queue.admit(identifier, job)
    transient = DeliveryQueue()
    try:
        return transient.admit(identifier, job)
    finally:
        transient.close()


async def _admit(request: Request, event: str, payload: dict[str, Any]) -> bool:
    identifier = request.headers.get("X-GitHub-Delivery", "").strip()
    if not identifier:
        raise HTTPException(status_code=400, detail="Missing delivery id")
    if getattr(request.app.state, "core", None) is None:
        raise HTTPException(status_code=500, detail="Core not initialized")
    try:
        job = parse_delivery(event, payload)
        worker = getattr(request.app.state, "github_worker", None)
        task = getattr(request.app.state, "github_task", None)
        if job and (worker is None or worker.stopping or task is None or task.done()):
            raise HTTPException(status_code=503, detail="GitHub worker unavailable")
        queue = worker.queue if worker else None
        if not await asyncio.to_thread(_reserve, queue, identifier, job):
            raise HTTPException(status_code=409, detail="Duplicate delivery")
    except PermissionError as exc:
        raise HTTPException(
            status_code=403, detail="Unauthorized repository or actor"
        ) from exc
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook event") from exc
    except (sqlite3.Error, OSError, AdmissionFull, AdmissionUnavailable) as exc:
        raise HTTPException(
            status_code=503, detail="Delivery store unavailable"
        ) from exc
    if job:
        worker.wake.set()
    return job is not None


@router.post("/webhook")
async def github_webhook(request: Request, response: Response) -> dict[str, str]:
    """Accept signed events. A queued command still needs collaborator authorization."""
    payload = await _authenticated_payload(request)
    event = request.headers.get("X-GitHub-Event", "unknown")
    if await _admit(request, event, payload):
        response.status_code = 202
        return {"status": "queued", "event": event}
    return {"status": "ok", "event": event}
