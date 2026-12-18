from typing import Any

from fastapi import APIRouter, Depends

from app.deps import require_admin

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/ping")
async def admin_ping(
    admin_user: dict[str, Any] = Depends(require_admin),
) -> dict[str, str]:
    """Minimal RBAC-protected endpoint confirming admin access."""
    return {
        "status": "ok",
        "admin_id": admin_user["id"],
        "role": admin_user["role"],
    }
