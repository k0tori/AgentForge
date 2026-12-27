"""Accept one git repository archive and store it under .agentforge/intake."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from src.codebase_archive import MAX_GZIP, CodebaseRejectedError, import_archive

router = APIRouter(prefix="/codebases", tags=["codebases"])


@router.post("", status_code=201)
async def create_codebase(request: Request) -> dict[str, str]:
    """Store a repository copy. The caller's working tree is not this directory."""
    declared = request.headers.get("content-length")
    try:
        length = int(declared) if declared is not None else None
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid content length") from None
    if length is None or length < 1 or length > MAX_GZIP:
        raise HTTPException(status_code=413, detail="codebase archive is too large")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > length:
            raise HTTPException(status_code=413, detail="codebase archive is too large")
        payload.extend(chunk)
    if len(payload) != length:
        raise HTTPException(status_code=413, detail="codebase archive is too large")
    try:
        path = import_archive(bytes(payload))
    except CodebaseRejectedError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"codebase_path": path}
