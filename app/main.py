"""FastAPI application: thin-archive conversion and artifact download.

Run locally:
    .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
Then open http://127.0.0.1:8000/docs (Swagger) or http://127.0.0.1:8000/.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.requests import Request

from . import __version__, config
from .converter import convert_library
from .errors import ArtifactNotFound, ConversionError
from .state import (
    artifact_path_for,
    load_state,
    previous_artifact_info,
    read_metrics,
    members_path_for,
)

# Conversions are serialized: the disk peak budget is per conversion and the
# station workload is low; serializing also keeps metrics unambiguous.
_convert_lock = threading.Lock()

app = FastAPI(
    title="GST 薄归档转制服务",
    version=__version__,
    description=(
        "按库名读取只读构建卷中的 GNU 薄归档 (`!<thin>\\n`) 与 CI 有序成员路径/"
        "SHA-256 清单，仅处理 ELF .o，流式转制为保留原字节、原顺序（含不同目录同名成员）"
        "的 GNU 普通归档。\n\n"
        "错误原因码：`ARCHIVE_MAGIC_INVALID`（魔数错）、`ARCHIVE_TRUNCATED`（归档截断）、"
        "`MANIFEST_MISMATCH`（成员清单不符）、`OBJECT_MISSING`（对象缺失）、"
        "`DIGEST_MISMATCH`（正文摘要不符）等。转换失败不会覆盖上一次发布的成品，"
        "仍可通过下载接口获取。"
    ),
)


@app.exception_handler(ConversionError)
async def conversion_error_handler(_request: Request, exc: ConversionError) -> JSONResponse:
    prev = None
    # Library name is not always known on the exception object; routes add it
    # themselves via the helper below when they have it.
    return JSONResponse(
        status_code=exc.status,
        content={"ok": False, "error": exc.to_dict(), "previous_artifact": prev},
    )


@app.exception_handler(RequestValidationError)
async def validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "ok": False,
            "error": {
                "code": "REQUEST_VALIDATION_ERROR",
                "message": "请求参数校验失败。",
                "details": {"errors": exc.errors()},
            },
        },
    )


def _error_response(name: str, exc: ConversionError) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "error": exc.to_dict()}
    prev = previous_artifact_info(config.ARTIFACTS_DIR, name)
    if prev:
        body["previous_artifact"] = prev
    return JSONResponse(status_code=exc.status, content=body)


@app.get("/api/health", tags=["meta"], summary="健康检查与运行配置")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "gst-thin2regular",
        "version": __version__,
        "build_volume": str(config.BUILD_VOLUME),
        "build_volume_exists": config.BUILD_VOLUME.is_dir(),
        "artifacts_dir": str(config.ARTIFACTS_DIR),
        "peak_new_file_limit_bytes": config.PEAK_NEW_FILE_LIMIT,
        "peak_new_file_limit_mib": config.PEAK_NEW_FILE_LIMIT / (1024 * 1024),
    }


@app.get("/api/libraries", tags=["libraries"], summary="列出构建卷中可用的库及发布状态")
def list_libraries() -> dict[str, Any]:
    root = config.BUILD_VOLUME / config.LIBRARIES_DIRNAME
    libs: list[dict[str, Any]] = []
    if root.is_dir():
        for lib_dir in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_")):
            name = lib_dir.name
            state = load_state(config.ARTIFACTS_DIR, name)
            last_success = state.get("last_success") or {}
            last_failure = state.get("last_failure") or {}
            thin = None
            for glob_dir in ("archive", "thin", "."):
                d = lib_dir / glob_dir
                if d.is_dir():
                    archives = sorted(d.glob("*.a"))
                    if archives:
                        thin = str(archives[0].relative_to(config.BUILD_VOLUME))
                        break
            manifest = None
            for cand in (lib_dir / "ci" / "manifest.json", lib_dir / "manifest.json"):
                if cand.is_file():
                    manifest = str(cand.relative_to(config.BUILD_VOLUME))
                    break
            artifact = artifact_path_for(config.ARTIFACTS_DIR, name)
            libs.append(
                {
                    "name": name,
                    "lib_dir": str(lib_dir),
                    "thin_archive": thin,
                    "manifest": manifest,
                    "published_artifact": artifact.name if artifact.is_file() else None,
                    "last_success_at": last_success.get("published_at"),
                    "last_success_member_count": last_success.get("member_count"),
                    "last_success_artifact_size": last_success.get("archive_size"),
                    "last_failure_code": last_failure.get("code"),
                    "last_failure_at": last_failure.get("at"),
                    "convert_url": f"/api/libraries/{name}/convert",
                    "download_url": f"/api/libraries/{name}/artifact",
                }
            )
    return {"ok": True, "build_volume": str(config.BUILD_VOLUME), "libraries": libs, "count": len(libs)}


@app.get("/api/libraries/{name}", tags=["libraries"], summary="查看单个库的状态与最近转制记录")
def get_library(name: str) -> dict[str, Any]:
    state = load_state(config.ARTIFACTS_DIR, name)
    lib_dir = config.BUILD_VOLUME / config.LIBRARIES_DIRNAME / name
    artifact = artifact_path_for(config.ARTIFACTS_DIR, name)
    if not lib_dir.is_dir() and not state:
        raise ArtifactNotFound(name) if not artifact.is_file() else ConversionError(
            "LIBRARY_NOT_FOUND", f"构建卷中不存在库 {name!r}，且没有历史成品。", status=404
        )
    return {
        "ok": True,
        "name": name,
        "lib_dir": str(lib_dir),
        "lib_dir_exists": lib_dir.is_dir(),
        "published_artifact": artifact.name if artifact.is_file() else None,
        "previous_artifact": previous_artifact_info(config.ARTIFACTS_DIR, name),
        "state": state,
    }


@app.post(
    "/api/libraries/{name}/convert",
    tags=["conversion"],
    summary="按库名执行薄归档 -> 普通归档转制",
    responses={
        200: {"description": "转制成功，返回成员清单、读取字节数与磁盘峰值指标"},
        404: {"description": "库不存在"},
        422: {"description": "魔数/截断/清单/对象/摘要等校验失败（保留上一次成品）"},
        500: {"description": "内部错误"},
    },
)
def convert_library_route(name: str):
    from .converter import validate_name

    try:
        validate_name(name)
    except ConversionError as exc:
        return _error_response(name, exc)

    with _convert_lock:
        try:
            report = convert_library(
                lib_dir=config.BUILD_VOLUME / config.LIBRARIES_DIRNAME / name,
                artifacts_root=config.ARTIFACTS_DIR,
                name=name,
            )
        except ConversionError as exc:
            return _error_response(name, exc)
    return report


@app.get(
    "/api/libraries/{name}/artifact",
    tags=["download"],
    summary="下载上一次成功发布的普通 .a 成品（转制失败时仍可用）",
)
def download_artifact(name: str) -> FileResponse:
    path = artifact_path_for(config.ARTIFACTS_DIR, name)
    if not path.is_file():
        raise ArtifactNotFound(name)
    return FileResponse(
        str(path),
        media_type="application/x-gnu-archive",
        filename=f"{name}.a",
        headers={"X-Artifact-SHA256": (load_state(config.ARTIFACTS_DIR, name).get("last_success") or {}).get(
            "archive_sha256", ""
        )},
    )


@app.get("/download/{name}", tags=["download"], summary="下载成品的简短别名")
def download_alias(name: str) -> FileResponse:
    return download_artifact(name)


@app.get("/api/libraries/{name}/members", tags=["download"], summary="下载成员溯源清单（原顺序、原路径、SHA-256、符号）")
def download_members(name: str):
    path = members_path_for(config.ARTIFACTS_DIR, name)
    if not path.is_file():
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": {"code": "MEMBERS_NOT_FOUND",
                                            "message": f"库 {name!r} 还没有成功转制的成员清单。"}},
        )
    return FileResponse(str(path), media_type="application/json", filename=f"{name}.members.json")


@app.get("/api/metrics", tags=["meta"], summary="每次转制的对象正文字节读取量与磁盘峰值记录")
def metrics(limit: int = 100) -> dict[str, Any]:
    records = read_metrics(config.ARTIFACTS_DIR, limit=min(max(limit, 1), 1000))
    total_read = sum(int(r.get("object_bytes_read") or 0) for r in records)
    total_peak = max((int(r.get("peak_new_file_bytes") or 0) for r in records), default=0)
    successes = sum(1 for r in records if r.get("ok"))
    failures = sum(1 for r in records if not r.get("ok"))
    return {
        "ok": True,
        "limit_bytes": config.PEAK_NEW_FILE_LIMIT,
        "records_returned": len(records),
        "aggregate_object_bytes_read_in_window": total_read,
        "max_peak_new_file_bytes_in_window": total_peak,
        "successes_in_window": successes,
        "failures_in_window": failures,
        "records": records,
    }


_INDEX_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>GST 薄归档转制站</title>
<style>
 body{font-family:-apple-system,"Segoe UI",Roboto,"Noto Sans CJK SC",sans-serif;margin:0;background:#f5f6f8;color:#1f2933}
 header{background:#0f2740;color:#fff;padding:18px 28px}
 header h1{margin:0;font-size:20px} header p{margin:6px 0 0;font-size:13px;color:#b8c7d9}
 main{max-width:1080px;margin:24px auto;padding:0 20px}
 .card{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:18px 20px;margin-bottom:18px;box-shadow:0 1px 2px rgba(16,42,67,.05)}
 table{width:100%;border-collapse:collapse;font-size:13px} th,td{text-align:left;padding:8px 10px;border-bottom:1px solid #eef2f6;vertical-align:top}
 th{color:#52606d;font-weight:600;background:#fafbfc}
 button{background:#1d6fb8;color:#fff;border:0;border-radius:6px;padding:7px 14px;font-size:13px;cursor:pointer;margin-right:6px}
 button.sec{background:#e4eaf1;color:#243b53} button:disabled{opacity:.5;cursor:wait}
 a.btn{display:inline-block;background:#2f855a;color:#fff;text-decoration:none;border-radius:6px;padding:7px 14px;font-size:13px;margin-right:6px}
 code{background:#eef2f6;padding:1px 5px;border-radius:4px;font-size:12px}
 pre{background:#0b1f33;color:#d7e3f0;padding:14px;border-radius:8px;overflow:auto;font-size:12px;max-height:420px}
 .ok{color:#2f855a;font-weight:600}.bad{color:#c53030;font-weight:600}.muted{color:#7b8794;font-size:12px}
 .grid{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
</style></head><body>
<header><h1>GST 离线联调 · 薄归档转制服务</h1>
<p>按库名读取只读构建卷中的 GNU 薄归档 + CI 有序成员/SHA-256 清单，产出保留原字节与顺序的普通 .a。交互式 API 文档：<a href="/docs" style="color:#9ecbff">/docs</a> ｜ 指标：<a href="/api/metrics" style="color:#9ecbff">/api/metrics</a></p></header>
<main>
 <div class="card grid">
   <strong>库列表</strong>
   <button class="sec" onclick="loadLibs()">刷新</button>
   <span class="muted" id="health"></span>
 </div>
 <div class="card"><table><thead><tr>
   <th>库名</th><th>薄归档</th><th>上次成功</th><th>上次失败</th><th>操作</th>
 </tr></thead><tbody id="libs"><tr><td colspan="5" class="muted">加载中…</td></tr></tbody></table></div>
 <div class="card"><strong>转制结果 / 错误</strong><pre id="out">尚未执行。</pre></div>
</main>
<script>
function fmtBytes(n){if(n==null)return '-';return (n/1048576).toFixed(3)+' MiB ('+n+' B)';}
async function health(){try{const r=await fetch('/api/health');const j=await r.json();
 document.getElementById('health').textContent='build_volume='+j.build_volume+' exists='+j.build_volume_exists+'；预算峰值 ≤ '+j.peak_new_file_limit_mib+' MiB';}catch(e){}}
async function loadLibs(){
 const r=await fetch('/api/libraries');const j=await r.json();const tb=document.getElementById('libs');tb.innerHTML='';
 for(const l of j.libraries){
  const tr=document.createElement('tr');
  tr.innerHTML=`<td><code>${l.name}</code></td>
   <td class="muted">${l.thin_archive?'✓ '+l.thin_archive:'—'}<br>${l.manifest?'✓ '+l.manifest:'—'}</td>
   <td>${l.last_success_at?('<span class="ok">✓</span> '+l.last_success_at+'<br>'+l.last_success_member_count+' members, '+fmtBytes(l.last_success_artifact_size)):'<span class="muted">无</span>'}</td>
   <td>${l.last_failure_code?('<span class="bad">'+l.last_failure_code+'</span><br><span class="muted">'+(l.last_failure_at||'')+'</span>'):'<span class="muted">-</span>'}</td>
   <td>
     <button onclick="convert('${l.name}',this)">转制</button>
     <a class="btn" href="/api/libraries/${l.name}/artifact">下载 .a</a>
     <a class="btn" style="background:#4a5568" href="/api/libraries/${l.name}/members">成员清单</a>
   </td>`;
  tb.appendChild(tr);
 }
}
async function convert(name,btn){
 document.getElementById('out').textContent='正在转制 '+name+' …（128 MiB 样包可能需要数秒）';
 if(btn){btn.disabled=true;}
 const t0=performance.now();
 try{
  const r=await fetch('/api/libraries/'+encodeURIComponent(name)+'/convert',{method:'POST'});
  const j=await r.json();
  if(r.ok && j.ok){
   const rm=j.read_metrics, dm=j.disk_metrics;
   document.getElementById('out').textContent=
    '✅ '+name+' 转制成功（'+((performance.now()-t0)/1000).toFixed(2)+'s 端到端）\n'+
    '成品: '+j.archive.filename+'  size='+fmtBytes(j.archive.size)+'  sha256='+j.archive.sha256+'\n'+
    '成员数: '+j.member_count+'\n'+
    '对象正文字节读取(含重读/ELF索引): '+rm.object_bytes_read+' B = '+fmtBytes(rm.object_bytes_read)+'；逻辑合计 '+fmtBytes(rm.object_bytes_logical)+'；read() 次数 '+rm.object_read_calls+'\n'+
    '转制新增文件峰值: '+dm.peak_new_file_bytes+' B = '+fmtBytes(dm.peak_new_file_bytes)+'（预算 '+fmtBytes(j.budget.limit_bytes)+'，'+(j.budget.within_limit?'未超限':'超限!')+'）\n'+
    '下载: '+j.archive.download_url+'\n\n'+JSON.stringify(j,null,2);
  } else {
   const e=j.error||{};
   document.getElementById('out').textContent='❌ 转制失败 ['+e.code+'] '+e.message+'\n'+
    (j.previous_artifact?('上一次成品仍可下载: '+j.previous_artifact.download_url+' ('+fmtBytes(j.previous_artifact.size)+')\\n'):'（该库尚无历史成品）')+
    '\\n'+JSON.stringify(j,null,2);
  }
 }catch(e){document.getElementById('out').textContent='请求异常: '+e;}
 if(btn){btn.disabled=false;}
 loadLibs();
}
health();loadLibs();
</script></body></html>"""


@app.get("/", include_in_schema=False, response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(_INDEX_HTML)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
