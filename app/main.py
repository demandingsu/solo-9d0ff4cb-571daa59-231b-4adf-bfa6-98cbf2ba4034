"""FastAPI application: substitution-sheet verification API."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

from . import service
from .schemas import (
    ConfirmationIn,
    SubmissionCreate,
    SubmissionOut,
    SubmissionSummary,
)
from .solver import InfeasibleError
from .store import DEFAULT_DB_PATH, Store


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or DEFAULT_DB_PATH

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = Store(path)
        app.state.store = store
        try:
            yield
        finally:
            store.close()

    app = FastAPI(
        title="青训换人表核对 API",
        description=(
            "录入换人表与进球，核对某名球员是否踢够指定秒数。\n\n"
            "* 同一秒事件按提交顺序处理，时间以整秒计。\n"
            "* 每笔换人可填两对候选；求解器枚举所有可行记录。\n"
            "* 结论一致时直接判定；否则给出最少需核实片段，"
            "可用 `POST /submissions/{id}/confirmations` 补记后重算。\n"
            "* 无可行记录时拒绝提交，原有记录与结果保持不变。\n"
            "* 最多 12 名球员、16 次换人、8 笔双候选换人。"
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    def get_store(request: Request) -> Store:
        return request.app.state.store

    def to_submission_out(row: dict[str, Any]) -> SubmissionOut:
        return SubmissionOut(
            id=row["id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            revision=row["revision"],
            status=row["status"],
            total_seconds=row["total_seconds"],
            roster=row["roster"],
            starters=row["starters"],
            target_player=row["target_player"],
            required_seconds=row["required_seconds"],
            events=service.records_to_out(row["events"]),
            result=row["result"],
        )

    @app.exception_handler(InfeasibleError)
    async def infeasible_handler(_: Request, exc: InfeasibleError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "code": "infeasible",
                    "message": "没有可行的换人记录，已拒绝本次提交。",
                    "reasons": exc.reasons,
                }
            },
        )

    @app.get("/health", tags=["运维"], summary="健康检查")
    def health(store: Store = Depends(get_store)) -> dict[str, str]:
        store.list_submissions()
        return {"status": "ok"}

    @app.post(
        "/submissions",
        response_model=SubmissionOut,
        status_code=status.HTTP_201_CREATED,
        tags=["核对"],
        summary="提交换人表并核对",
    )
    def create_submission(
        payload: SubmissionCreate, store: Store = Depends(get_store)
    ) -> SubmissionOut:
        result_status, result, records = service.result_from_create(payload)
        submission_id = store.insert_submission(
            roster=payload.roster,
            starters=payload.starters,
            total_seconds=payload.total_seconds,
            target_player=payload.target_player,
            required_seconds=payload.required_seconds,
            events=records,
            status=result_status,
            result=result,
        )
        row = store.get_submission(submission_id)
        assert row is not None
        return to_submission_out(row)

    @app.get(
        "/submissions",
        response_model=list[SubmissionSummary],
        tags=["核对"],
        summary="列出提交记录",
    )
    def list_submissions(store: Store = Depends(get_store)) -> list[SubmissionSummary]:
        return [SubmissionSummary(**item) for item in store.list_submissions()]

    @app.get(
        "/submissions/{submission_id}",
        response_model=SubmissionOut,
        tags=["核对"],
        summary="查看提交记录与核对结果",
    )
    def get_submission(
        submission_id: str, store: Store = Depends(get_store)
    ) -> SubmissionOut:
        row = store.get_submission(submission_id)
        if row is None:
            raise HTTPException(status_code=404, detail="提交记录不存在")
        return to_submission_out(row)

    @app.post(
        "/submissions/{submission_id}/confirmations",
        response_model=SubmissionOut,
        tags=["核对"],
        summary="补记某笔换人的确定选项并重算",
    )
    def add_confirmation(
        submission_id: str,
        payload: ConfirmationIn,
        store: Store = Depends(get_store),
    ) -> SubmissionOut:
        def solve(row: dict[str, Any], records: list[dict[str, Any]]):
            analysis, result = service.solve_records(
                roster=row["roster"],
                starters=row["starters"],
                total_seconds=row["total_seconds"],
                target_player=row["target_player"],
                required_seconds=row["required_seconds"],
                records=records,
            )
            return analysis.status, result

        # Validation, solving and persistence happen under the store lock, so
        # an impossible confirmation leaves the stored row untouched and two
        # concurrent confirmations cannot overwrite each other.
        outcome, value = store.prepare_confirmation(
            submission_id, payload.event_index, payload.option, solve
        )
        if outcome != "updated":
            code, message = value
            raise HTTPException(status_code=code, detail=message)
        return to_submission_out(value)

    return app


app = create_app()
