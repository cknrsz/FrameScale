"""可选本地 HTTP API 与 SSE 服务（基于 FastAPI，默认绑定 127.0.0.1）。"""
from __future__ import annotations

import asyncio
import json
import queue
import threading
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from framescale import analyzer
from framescale import config
from framescale import schemas
from framescale import updater
from framescale.common import CancelledError, EnvironmentError, MediaError, PausedError
from framescale.service import ConflictError, FrameScaleService, NotFoundError


def _map_error(exc: Exception) -> HTTPException:
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (CancelledError, PausedError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, EnvironmentError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, updater.UpdateError):
        if exc.code == "active_tasks":
            return HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc), "detail": exc.detail})
        if exc.code == "dir_not_writable":
            return HTTPException(status_code=403, detail={"code": exc.code, "message": str(exc), "detail": exc.detail})
        return HTTPException(status_code=400, detail={"code": exc.code, "message": str(exc), "detail": exc.detail})
    if isinstance(exc, (MediaError, ValueError)):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


def create_app(service: FrameScaleService | None = None) -> FastAPI:
    svc = service or FrameScaleService(config_path=config.REPO_ROOT / config.DEFAULT_CONFIG_FILENAME)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        svc.shutdown(mode="pause", timeout=3.0)

    app = FastAPI(
        title="FrameScale Backend API",
        version="2.0.0",
        description="双方案本地视频超分与帧判重复查 API（支持 two_stage 与 direct_3stage，仅绑定 127.0.0.1）",
        lifespan=lifespan,
    )
    app.state.service = svc

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1",
            "http://localhost",
        ],
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/system/check", response_model=schemas.SystemCheckResponse)
    def system_check(smoke: bool = Query(default=False, description="是否执行 Video2X 2 帧最小超分冒烟测试")):
        try:
            return svc.system_check(run_smoke_test=smoke)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/system/after-complete/cancel")
    def cancel_after_complete():
        try:
            return svc.cancel_after_complete("user_cancelled")
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/system/after-complete/execute")
    def execute_after_complete(body: schemas.AfterCompleteActionRequest):
        try:
            return svc.execute_after_complete_action(body.action, token=body.token)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/system/update/status")
    def get_update_status():
        return svc.get_update_status()

    @app.post("/api/system/update/check")
    def check_update(body: schemas.UpdateCheckRequest | None = None):
        req = body or schemas.UpdateCheckRequest()
        try:
            return svc.check_for_update(mode=req.mode, manifest_url=req.manifest_url)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/system/update/start")
    def start_update(body: schemas.UpdateStartRequest | None = None):
        req = body or schemas.UpdateStartRequest()
        try:
            ui_texts: dict[str, str] | None = None
            icon_path = None
            try:
                from framescale import desktop as _desktop_mod
                lang = _desktop_mod.resolve_desktop_language(svc.cfg)
                ui_texts = _desktop_mod.build_update_transition_texts(lang)
                icon_path = _desktop_mod.resolve_app_icon_path()
            except Exception:
                pass
            return svc.start_update(
                manifest_url=req.manifest_url,
                ui_texts=ui_texts,
                icon_path=icon_path,
            )
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/system/update/cancel")
    def cancel_update():
        try:
            return svc.cancel_update()
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/system/update/apply")
    def apply_update():
        try:
            return svc.apply_prepared_update()
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/logs", response_model=schemas.ActivityLogsResponse)
    def get_logs(
        level: str | None = Query(default=None, description="可选级别筛选：info / warn / error / warn_error"),
        video_id: str | None = Query(default=None, description="可选视频 ID 筛选"),
        limit: int = Query(default=200, ge=1, le=1000, description="返回最新记录条数"),
    ):
        return svc.get_logs(level=level, video_id=video_id, limit=limit)

    @app.delete("/api/logs", response_model=schemas.ClearLogsResponse)
    def clear_logs():
        return svc.clear_logs()

    @app.get("/api/config", response_model=schemas.GlobalConfigModel)
    def get_config():
        return svc.get_config()

    @app.patch("/api/config", response_model=schemas.GlobalConfigModel)
    def update_config(body: schemas.GlobalConfigPatch):
        try:
            patch = body.model_dump(exclude_none=True)
            if "device" in body.model_fields_set and body.device is None:
                patch["device"] = None
            if "temp_dir" in body.model_fields_set and body.temp_dir is None:
                patch["temp_dir"] = None
            if "skipped_update_version" in body.model_fields_set and body.skipped_update_version is None:
                patch["skipped_update_version"] = None
            return svc.update_config(patch)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/videos", response_model=list[schemas.VideoItemResponse])
    def list_videos():
        return svc.list_videos()

    @app.post("/api/videos/probe", response_model=schemas.ProbeVideosResponse)
    def probe_videos(body: schemas.ProbeVideosRequest):
        try:
            return svc.probe_videos(body.paths)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos", response_model=schemas.AddVideosResponse)
    def add_videos(body: schemas.AddVideosRequest):
        try:
            ov = body.overrides.model_dump(exclude_none=True) if body.overrides is not None else None
            per_ov = (
                {k: v.model_dump(exclude_none=True) for k, v in body.per_path_overrides.items()}
                if body.per_path_overrides is not None
                else None
            )
            return svc.add_videos(
                body.paths,
                recursive=body.recursive,
                overrides=ov,
                per_path_overrides=per_ov,
            )
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/videos/{video_id}", response_model=schemas.VideoItemResponse)
    def get_video(video_id: str):
        try:
            return svc.get_video(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.delete("/api/videos/{video_id}")
    def delete_video(video_id: str):
        try:
            svc.remove_video(video_id)
            return {"deleted": True, "video_id": video_id}
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.patch("/api/videos/{video_id}/config", response_model=schemas.VideoItemResponse)
    def update_video_config(video_id: str, body: schemas.VideoConfigPatch):
        try:
            return svc.update_video_config(video_id, body.model_dump(exclude_none=True))
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/videos/{video_id}/thumbnail")
    def get_thumbnail(video_id: str):
        try:
            path = svc.get_thumbnail_path(video_id)
            return FileResponse(path, media_type="image/jpeg")
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/videos/{video_id}/frame")
    async def get_frame(
        request: Request,
        video_id: str,
        index: int = Query(..., ge=0, description="精确帧号"),
        format: str = Query(default="jpeg", pattern="^(jpeg|jpg|png|webp)$"),
        max_width: int | None = Query(default=None, ge=64, le=4096, description="可选预览最大宽度"),
        quality: int = Query(default=85, ge=30, le=98, description="JPEG/WebP 压缩质量"),
    ):
        if await request.is_disconnected():
            return Response(status_code=499)

        disconnected = threading.Event()
        task = asyncio.create_task(
            asyncio.to_thread(
                svc.get_frame_image,
                video_id,
                index,
                fmt=format,
                max_width=max_width,
                quality=quality,
                preempt=True,
                disconnect_check=disconnected.is_set,
            )
        )
        try:
            while not task.done():
                done, _pending = await asyncio.wait({task}, timeout=0.04)
                if done:
                    break
                if await request.is_disconnected():
                    disconnected.set()
                    break
            if disconnected.is_set() and not task.done():
                task.add_done_callback(
                    lambda t: None if t.cancelled() else t.exception()
                )
                return Response(status_code=499)
            payload = await task
            mime = "image/jpeg" if format in {"jpg", "jpeg"} else f"image/{format}"
            return Response(
                content=payload,
                media_type=mime,
                headers={"Cache-Control": "private, max-age=3600"},
            )
        except analyzer.RequestSupersededError:
            return Response(status_code=499)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/preview/release")
    def release_preview_decoder(video_id: str):
        try:
            return svc.release_preview_decoder(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/frames/prefetch", response_model=schemas.FramePrefetchResponse)
    def prefetch_frames(video_id: str, body: schemas.FramePrefetchRequest):
        try:
            return svc.prefetch_frame_images(
                video_id,
                body.indices,
                fmt=body.format,
                max_width=body.max_width,
                quality=body.quality,
            )
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/analyze")
    def analyze_video(
        video_id: str,
        background: bool = Query(default=False, description="是否后台异步分析"),
    ):
        try:
            return svc.analyze(video_id, background=background)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/recalculate/preview", response_model=schemas.RecalculatePreviewResponse)
    def recalculate_video_preview(video_id: str, body: schemas.RecalculateRequest):
        try:
            return svc.recalculate_preview(video_id, body.model_dump(exclude_none=True))
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/recalculate", response_model=schemas.AnalysisResponse)
    def recalculate_video(video_id: str, body: schemas.RecalculateRequest):
        try:
            return svc.recalculate(video_id, body.model_dump(exclude_none=True))
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/videos/{video_id}/analysis", response_model=schemas.AnalysisResponse)
    def get_analysis(video_id: str):
        try:
            return svc.get_analysis(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/analysis/overrides", response_model=schemas.AnalysisResponse)
    def apply_analysis_overrides(video_id: str, body: schemas.AnalysisOverridesRequest):
        try:
            ops = [op.model_dump() for op in body.operations]
            return svc.apply_analysis_overrides(
                video_id,
                operations=ops,
                reset=body.reset,
                replace_all=body.replace_all,
            )
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/videos/{video_id}/frames/{index}/metrics", response_model=schemas.FrameMetricsResponse)
    def get_frame_metrics(video_id: str, index: int):
        try:
            return svc.get_frame_metrics(video_id, index)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/confirm", response_model=schemas.ConfirmResponse)
    def confirm_video(video_id: str):
        try:
            return svc.confirm_video(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/unconfirm", response_model=schemas.VideoItemResponse)
    def unconfirm_video(video_id: str):
        try:
            return svc.unconfirm_video(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/videos/{video_id}/plan")
    def get_plan(video_id: str):
        try:
            return svc.get_plan(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/start", response_model=schemas.StartResponse)
    def start_video(video_id: str):
        try:
            return svc.start_video(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/queue/start", response_model=schemas.StartResponse)
    def start_queue():
        try:
            return svc.start_queue()
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/queue/analyze", response_model=schemas.StartResponse)
    def start_analyze_queue():
        try:
            return svc.start_analyze_queue()
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/queue/pause")
    def pause_queue():
        try:
            return svc.pause_queue()
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/queue/cancel")
    def cancel_queue(
        discard_checkpoint: bool = Query(default=True, description="兼容参数（取消始终清理未完成任务的断点与临时文件并移出队列）"),
    ):
        try:
            return svc.cancel_queue(discard_checkpoint=True)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/queue/clear-completed")
    def clear_completed():
        try:
            return svc.clear_completed()
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/queue/reorder", response_model=schemas.QueueReorderResponse)
    def reorder_queue(body: schemas.QueueReorderRequest):
        try:
            return svc.reorder_queue(body.video_ids)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/pause", response_model=schemas.StatusResponse)
    def pause_video(video_id: str):
        try:
            return svc.pause_video(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/resume", response_model=schemas.StartResponse)
    def resume_video(video_id: str):
        try:
            return svc.resume_video(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.post("/api/videos/{video_id}/cancel", response_model=schemas.StatusResponse)
    def cancel_video(
        video_id: str,
        discard_checkpoint: bool = Query(default=True, description="兼容参数（取消始终清理断点与临时文件并移出队列）"),
    ):
        try:
            return svc.cancel_video(video_id, discard_checkpoint=True)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/videos/{video_id}/status", response_model=schemas.StatusResponse)
    def get_status(video_id: str):
        try:
            return svc.get_status(video_id)
        except Exception as exc:
            raise _map_error(exc) from exc

    @app.get("/api/events")
    async def stream_events(request: Request):
        sub_q = svc.subscribe()

        async def _generator() -> AsyncIterator[str]:
            try:
                yield "event: connected\ndata: {\"ok\": true}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        item = await asyncio.to_thread(sub_q.get, True, 1.0)
                        data = json.dumps(item["data"], ensure_ascii=False)
                        yield f"event: {item['event']}\ndata: {data}\n\n"
                    except queue.Empty:
                        yield ": keepalive\n\n"
            finally:
                svc.unsubscribe(sub_q)

        return StreamingResponse(_generator(), media_type="text/event-stream")

    frontend_dir = config.FRONTEND_DIR
    if frontend_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(frontend_dir)), name="frontend-static")

        @app.get("/", include_in_schema=False)
        def serve_index():
            return FileResponse(frontend_dir / "index.html", media_type="text/html")

    return app


def main() -> None:
    import uvicorn

    cfg = config.load_app_config()
    uvicorn.run(create_app(), host="127.0.0.1", port=cfg.port, log_level="info")


if __name__ == "__main__":
    main()
