"""夜班批次交班 API：逐站交班与可恢复的批次回执。

路由前缀 /api/handover，全部写操作在单库即时事务内完成，崩溃后凭批次号/续约号恢复。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app import handover as domain

router = APIRouter(prefix="/api/handover", tags=["夜班交班"])


class StationInput(BaseModel):
    station_code: str = Field(min_length=1, max_length=60, description="站点编号，如甲站")
    station_name: str = Field(default="", max_length=120)
    checked: bool = Field(default=True, description="夜班长是否勾选办理")
    has_inflight: bool = Field(default=True, description="该站是否有在途工作")
    old_token: str | None = Field(default=None, description="旧班持有租约令牌")
    lease_until: float | None = Field(default=None, description="当前租约到期时刻(epoch)")


class BatchCreateRequest(BaseModel):
    batch_no: str | None = Field(default=None, description="客户端批次号，缺省由服务端生成")
    outgoing_shift: str = Field(min_length=1, max_length=100, description="交班旧班")
    incoming_shift: str = Field(min_length=1, max_length=100, description="接班新班")
    stations: list[StationInput] = Field(min_length=1)


class RenewRequest(BaseModel):
    renew_no: str | None = Field(default=None, description="续约请求号，缺省服务端生成，重放时回传")
    batch_no: str = Field(min_length=1)
    station_code: str = Field(min_length=1)
    holder: str = Field(min_length=1, description="发起续约的旧班标识")
    old_token: str = Field(min_length=1, description="旧班原租约令牌")
    duration_seconds: int = Field(default=1800, ge=1, le=86400)


class HandoverStationRequest(BaseModel):
    incoming_worker: str = Field(min_length=1, max_length=100, description="接班新班签收人")


class RenewConfirmRequest(BaseModel):
    renew_no: str = Field(min_length=1)
    holder: str = Field(min_length=1)
    old_token: str = Field(min_length=1)


class ResendRequest(BaseModel):
    incoming_worker: str = Field(min_length=1, max_length=100)


def _raise(err: domain.HandoverError) -> None:
    raise HTTPException(status_code=err.status_code, detail=err.detail)


@router.post("/batches")
def create_batch(req: BatchCreateRequest) -> dict[str, Any]:
    """建立交班批次：逐站登记，批次号幂等。"""
    try:
        return domain.create_batch(
            req.batch_no,
            req.outgoing_shift,
            req.incoming_shift,
            [s.model_dump() for s in req.stations],
        )
    except domain.HandoverError as err:
        _raise(err)


@router.get("/batches/{batch_no}")
def get_batch(batch_no: str) -> dict[str, Any]:
    """恢复批次回执：服务重启后凭原批次号取回全部站点办理状态。"""
    try:
        return domain.get_batch(batch_no)
    except domain.HandoverError as err:
        _raise(err)


@router.post("/renewals")
def record_renewal(req: RenewRequest) -> dict[str, Any]:
    """旧班续约：先落库再返回续约号；交班已签收则只登记为被取代，不延长。"""
    try:
        return domain.record_renewal(
            req.renew_no,
            req.batch_no,
            req.station_code,
            req.holder,
            req.old_token,
            req.duration_seconds,
        )
    except domain.HandoverError as err:
        _raise(err)


@router.post("/renewals/confirm")
def confirm_renewal(req: RenewConfirmRequest) -> dict[str, Any]:
    """按原续约号核对：只读返回生效状态与剩余时长，不再次延长、不覆盖新班。"""
    try:
        return domain.confirm_renewal(req.renew_no, req.holder, req.old_token)
    except domain.HandoverError as err:
        _raise(err)


@router.post("/batches/{batch_no}/stations/{station_code}/handover")
def handover_station(batch_no: str, station_code: str, req: HandoverStationRequest) -> dict[str, Any]:
    """逐站交班：新班签收一个站点，签收号逐站发放且重放保持。"""
    try:
        return domain.handover_station(batch_no, station_code, req.incoming_worker)
    except domain.HandoverError as err:
        _raise(err)


@router.post("/batches/{batch_no}/resend")
def resend_batch(batch_no: str, req: ResendRequest) -> dict[str, Any]:
    """整批重送：只补未办站点，乙站签收号保持，丙站领取资格不变。"""
    try:
        return domain.resend_batch(batch_no, req.incoming_worker)
    except domain.HandoverError as err:
        _raise(err)


@router.get("/events")
def list_events(batch_no: str | None = None) -> list[dict[str, Any]]:
    """审计事件流：旧签名、原时刻、迟到回执均可查且不可改。"""
    try:
        return domain.list_events(batch_no)
    except domain.HandoverError as err:
        _raise(err)
