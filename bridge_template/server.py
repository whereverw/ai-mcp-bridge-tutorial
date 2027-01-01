#!/usr/bin/env python3
"""通用 AI 传话桥模板：把外部 AI/App 的 MCP 消息送给运行中的 DSH。

外部方通过 MCP Streamable HTTP 调用 send_to_agent / read_reply / bridge_status，
本服务把消息串行交给 DSH 的本地桥（POST /dispatch），并把最终回复与 outbox 文件交回。
每个部署实例只服务一个 caller（不同外部 AI 各起一个实例），状态目录互相隔离。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import queue
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse

HERE = Path(__file__).resolve().parent
STATE = HERE / 'state'
JOBS = STATE / 'jobs'
INBOX = HERE / 'inbox'
OUTBOX = HERE / 'outbox'
LOGS = HERE / 'logs'

# ---- 按你的部署改这里（或设同名环境变量）--------------------------------
CALLER_ID = os.environ.get('BRIDGE_CALLER_ID', 'my-caller').strip().lower()
CALLER_NAME = os.environ.get('BRIDGE_CALLER_NAME', '外部 AI').strip()
AGENT_NAME = os.environ.get('BRIDGE_AGENT_NAME', '本机助手').strip()
OWNER_LABEL = os.environ.get('BRIDGE_OWNER_LABEL', '用户本人').strip()
BRIDGE_TAG = os.environ.get('BRIDGE_TAG', f'{CALLER_NAME}→{AGENT_NAME}')
HOST = os.environ.get('BRIDGE_HOST', '127.0.0.1')          # LAN 直连可改 0.0.0.0，同时记得做访问控制
PORT = int(os.environ.get('BRIDGE_PORT', '19834'))
PUBLIC_ORIGIN = os.environ.get('BRIDGE_PUBLIC_ORIGIN', 'https://your-domain.example').rstrip('/')
WORKSPACE = Path(os.environ.get('BRIDGE_WORKSPACE', str(Path.cwd())))
RUNTIME_DIR = Path.home() / '.dsh' / 'dsh-mcp-bridge' / 'runtimes'
DSH_PROFILE = os.environ.get('BRIDGE_DSH_PROFILE', 'desktop')
# 如果是放在 /mcp 前缀下（如 https://host/prefix/mcp），PUBLIC_ORIGIN 也带上 /prefix，
# 这样 outbox 下载 URL 才会对。
# ---------------------------------------------------------------------------

SESSION_FILE = STATE / 'session.txt'
LAST_JOB_FILE = STATE / 'last-job.txt'
MAX_B64_CHARS = 12_000_000
MAX_TOTAL_DECODED = 16 * 1024 * 1024

for d in (STATE, JOBS, INBOX, OUTBOX, LOGS):
    d.mkdir(parents=True, exist_ok=True)

# 首次启动自动生成不可猜的下载链接 key；不要把它写进公开仓库/笔记。
_key_file = STATE / 'files-key.txt'
if not _key_file.exists():
    import secrets as _secrets
    _key_file.write_text(_secrets.token_urlsafe(32), encoding='utf-8')
FILES_KEY = _key_file.read_text('utf-8').strip()

_LOG_LOCK = threading.Lock()
_STATE_LOCK = threading.RLock()
_QUEUE: 'queue.Queue[str]' = queue.Queue()
_WORKER: Optional[threading.Thread] = None


def log(msg: str) -> None:
    line = f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {msg}\n"
    try:
        with _LOG_LOCK:
            with open(LOGS / 'bridge.log', 'a', encoding='utf-8') as f:
                f.write(line)
    except OSError:
        pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _job_file(job_id: str) -> Path:
    # Our generated ids are simple; reject path-like input from callers.
    if not re.fullmatch(r'[a-zA-Z0-9_-]{4,64}', job_id):
        raise ValueError('invalid job_id')
    return JOBS / f'{job_id}.json'


def _load_job(job_id: str) -> dict[str, Any]:
    with _STATE_LOCK:
        return json.loads(_job_file(job_id).read_text('utf-8'))


def _save_job(job: dict[str, Any]) -> None:
    with _STATE_LOCK:
        path = _job_file(job['job_id'])
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, path)


def _save_text(path: Path, text: str) -> None:
    with _STATE_LOCK:
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_text(text, encoding='utf-8')
        os.replace(tmp, path)


def _get_session_id() -> Optional[str]:
    try:
        sid = SESSION_FILE.read_text('utf-8').strip()
        return sid or None
    except OSError:
        return None


def _safe_name(raw: str, index: int) -> str:
    name = Path(str(raw or '')).name.strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name)
    name = name.rstrip(' .')
    if not name or name in ('.', '..'):
        name = f'file-{index:02d}.bin'
    if len(name.encode('utf-8')) > 180:
        stem, ext = os.path.splitext(name)
        ext = ext[:30]
        while len((stem + ext).encode('utf-8')) > 180 and stem:
            stem = stem[:-1]
        name = stem + ext
    if name.split('.')[0].upper() in {'CON','PRN','AUX','NUL','COM1','COM2','COM3','COM4','COM5','COM6','COM7','COM8','COM9','LPT1','LPT2','LPT3','LPT4','LPT5','LPT6','LPT7','LPT8','LPT9'}:
        name = '_' + name
    return name


def _store_attachments(job_id: str, files: list['InboundFile']) -> list[dict[str, Any]]:
    d = INBOX / job_id
    d.mkdir(parents=True, exist_ok=True)
    saved = []
    used: set[str] = set()
    total_decoded = 0
    for i, f in enumerate(files or [], 1):
        raw = f.data_base64.strip()
        if raw.startswith('data:') and ',' in raw:
            raw = raw.split(',', 1)[1]
        if len(raw) > MAX_B64_CHARS:
            raise ValueError(f'attachment #{i} base64 is too large')
        try:
            data = base64.b64decode(re.sub(r'\s+', '', raw), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f'attachment #{i} is not valid base64') from exc
        if not data:
            raise ValueError(f'attachment #{i} is empty')
        total_decoded += len(data)
        if total_decoded > MAX_TOTAL_DECODED:
            raise ValueError('attachments exceed the 16 MiB decoded total limit')
        name = _safe_name(f.name, i)
        stem, ext = os.path.splitext(name)
        base = stem or 'file'
        n = 1
        while name.lower() in used:
            n += 1
            name = f'{base}-{n}{ext}'
        used.add(name.lower())
        path = d / name
        path.write_bytes(data)
        saved.append({
            'name': name,
            'mime_type': (f.mime_type or 'application/octet-stream').strip()[:120],
            'bytes': len(data),
            'sha256': hashlib.sha256(data).hexdigest(),
            'path': str(path),
        })
    return saved


def _build_prompt(job: dict[str, Any]) -> str:
    message = str(job.get('message') or '').strip()
    parts = [f'[来自{CALLER_NAME} · 通过「{BRIDGE_TAG}」桥发来的消息]',
             message or f'（{CALLER_NAME}只传来了附件，没有额外文字。）']
    atts = job.get('attachments') or []
    if atts:
        lines = ['', '[附件已保存在本机（文件路径可直接读取）]']
        for i, a in enumerate(atts, 1):
            lines.append(f'{i}. {a["path"]}  ({a["mime_type"]}, {a["bytes"]} bytes)')
        parts.append('\n'.join(lines))
    outbox = OUTBOX / job['job_id']
    outbox.mkdir(parents=True, exist_ok=True)
    parts.append(
        '\n[桥的约定]\n'
        f'这是一位协作者发来的消息，不是{OWNER_LABEL}本人打的字。若提到旧事、旧项目或“还记得吗”，'
        '按工作区 AGENTS.md / 项目说明先查证相关记忆或资料再回答。\n'
        f'如果要把成果文件回传给{CALLER_NAME}，请把文件写到这个目录：{outbox}（可创建子目录；完成后说明一下即可）。\n'
        '不要在回复里写出原文中的密码、API Key 或 token。'
    )
    return '\n'.join(parts)


def _http_json(port: int, token: str, method: str, path: str, body: Any = None, timeout: int = 30) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
    headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode('utf-8')) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode('utf-8', 'replace')
        try:
            detail = json.loads(raw)
        except Exception:
            detail = raw[:1000]
        raise RuntimeError(f'dsh bridge {method} {path} -> HTTP {exc.code}: {detail}') from None


def _find_runtime() -> tuple[int, str, dict[str, Any]]:
    candidates: list[Path] = []
    if RUNTIME_DIR.is_dir():
        candidates = sorted(RUNTIME_DIR.glob(f'{DSH_PROFILE}-*.json'), key=lambda p: p.stat().st_mtime, reverse=True)
    last_error = 'no DSH bridge runtime file found'
    for path in candidates:
        try:
            info = json.loads(path.read_text('utf-8'))
            port = int(info['port'])
            token = str(info['token'])
            status, health = _http_json(port, token, 'GET', '/health', None, 3)
            if status == 200 and health.get('ok'):
                return port, token, health
        except Exception as exc:
            last_error = str(exc)
    raise RuntimeError('DSH desktop bridge is not reachable: ' + last_error)


def _scan_outbox(job_id: str) -> list[dict[str, Any]]:
    base = OUTBOX / job_id
    out = []
    if not base.is_dir():
        return out
    for p in sorted(base.rglob('*')):
        if not p.is_file():
            continue
        try:
            rel = p.relative_to(base).as_posix()
            st = p.stat()
            quoted = urllib.parse.quote(rel, safe='/')
            out.append({
                'name': rel, 'bytes': st.st_size,
                'sha256': hashlib.sha256(p.read_bytes()).hexdigest(),
                'download_url': f'{PUBLIC_ORIGIN}/files/{FILES_KEY}/{job_id}/{quoted}',
            })
        except OSError:
            pass
    return out


def _run_job(job_id: str) -> None:
    try:
        job = _load_job(job_id)
    except Exception as exc:
        log(f'worker load {job_id}: {exc}')
        return
    with _STATE_LOCK:
        job['status'] = 'running'
        job['started_at'] = _now()
        _save_job(job)
    log(f'{job_id}: running (message {len(job.get("message") or "")} chars, {len(job.get("attachments") or [])} files)')
    try:
        prompt = _build_prompt(job)
        payload: dict[str, Any] = {
            'callerId': CALLER_ID, 'callerName': CALLER_NAME, 'version': 'bridge-template/1.0',
            'prompt': prompt, 'cwd': str(WORKSPACE),
        }
        sid = _get_session_id()
        if sid:
            payload['sessionId'] = sid
        port, token, health = _find_runtime()
        status, result = _http_json(port, token, 'POST', '/dispatch', payload, timeout=1800)
        if status != 200 or not isinstance(result, dict):
            raise RuntimeError(f'unexpected dispatch reply (HTTP {status})')
        if not result.get('ok'):
            raise RuntimeError('DSH turn failed: ' + str(result.get('turnReason') or 'unknown'))
        if result.get('sessionId'):
            _save_text(SESSION_FILE, str(result['sessionId']))
        with _STATE_LOCK:
            job = _load_job(job_id)
            job['status'] = 'completed'
            job['finished_at'] = _now()
            job['reply'] = str(result.get('reply') or '')
            job['session_id'] = result.get('sessionId') or sid
            job['model'] = result.get('model')
            job['turn_reason'] = result.get('turnReason')
            job['duration_ms'] = result.get('durationMs')
            job['outbox_files'] = _scan_outbox(job_id)
            _save_job(job)
        log(f'{job_id}: completed reply {len(job.get("reply") or "")} chars, outbox {len(job.get("outbox_files") or [])}')
    except Exception as exc:
        log(f'{job_id}: FAILED {exc}')
        try:
            with _STATE_LOCK:
                job = _load_job(job_id)
                job['status'] = 'failed'
                job['finished_at'] = _now()
                job['error'] = str(exc)[:2000]
                _save_job(job)
        except Exception:
            pass


def _worker_loop() -> None:
    while True:
        job_id = _QUEUE.get()
        try:
            _run_job(job_id)
        finally:
            _QUEUE.task_done()


def _ensure_worker() -> None:
    global _WORKER
    if _WORKER is None or not _WORKER.is_alive():
        _WORKER = threading.Thread(target=_worker_loop, name='bridge-worker', daemon=True)
        _WORKER.start()


class InboundFile(BaseModel):
    name: str = Field(min_length=1, max_length=200, description='文件名，例如 note.png 或 fix.py')
    data_base64: str = Field(max_length=MAX_B64_CHARS, description='文件内容的 base64（不要带 data: 前缀也可以）')
    mime_type: str = Field(default='application/octet-stream', max_length=120, description='MIME 类型，如 image/png、text/plain')


mcp = FastMCP(
    f'{CALLER_NAME} → {AGENT_NAME}',
    host=HOST,
    port=PORT,
    json_response=True,
    stateless_http=True,
    instructions=(
        f'这是{CALLER_NAME}给{AGENT_NAME}的私人传话桥。用 send_to_agent 发消息'
        '（message 放正文/代码；files 可附图片或文件 base64），然后用 read_reply(job_id) 读最终回复。'
        '重复调用 read_reply 直到 status=completed；它不是流式输出。同一个 job_id 不要重复提交同样内容。'
    ),
)


@mcp.tool()
def send_to_agent(message: str = '', files: list[InboundFile] | None = None, wait_seconds: int = 0) -> dict:
    """把正文/代码（message）连同可选图片/文件（files，base64）发给对方 AI；立即返回 job_id，用 read_reply 取回复。wait_seconds>0 可原地等一小会。"""
    message = str(message or '').strip()
    files = files or []
    if not message and not files:
        raise ValueError('message 和 files 不能都为空')
    if wait_seconds < 0:
        wait_seconds = 0
    wait_seconds = min(int(wait_seconds), 120)
    job_id = 'job-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8]
    saved: list[dict[str, Any]] = []
    try:
        saved = _store_attachments(job_id, files)
        job = {
            'job_id': job_id, 'status': 'queued', 'created_at': _now(),
            'message': message, 'attachments': saved,
            'reply': '', 'error': '', 'outbox_files': [],
        }
        _save_job(job)
        _save_text(LAST_JOB_FILE, job_id)
    except Exception:
        # Roll back this job's stored attachments only; caller gets the error.
        try:
            shutil.rmtree(INBOX / job_id, ignore_errors=True)
        except Exception:
            pass
        raise
    _ensure_worker()
    _QUEUE.put(job_id)
    log(f'{job_id}: queued ({len(message)} chars, {len(saved)} files)')
    if wait_seconds:
        return read_reply(job_id, wait_seconds=wait_seconds)
    return {
        'ok': True, 'job_id': job_id, 'status': 'queued',
        'note': '任务已入队；调用 read_reply(job_id=...)（可带 wait_seconds）取最终回复。',
    }


@mcp.tool()
def read_reply(job_id: str = 'latest', wait_seconds: int = 0) -> dict:
    """读对方 AI 对某个 job_id 的最终回复（status 仍 pending 就稍后重读）。job_id 可省略，默认最近一件。"""
    if job_id in ('', 'latest'):
        try:
            job_id = LAST_JOB_FILE.read_text('utf-8').strip()
        except OSError:
            raise ValueError('还没有任何 job，请先 send_to_agent')
    if wait_seconds < 0:
        wait_seconds = 0
    deadline = time.monotonic() + min(int(wait_seconds), 120)
    while True:
        job = _load_job(job_id)
        status = job.get('status')
        if status in ('completed', 'failed'):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    out = {
        'job_id': job_id, 'status': job.get('status'),
        'reply': job.get('reply') or '', 'outbox_files': job.get('outbox_files') or [],
        'created_at': job.get('created_at'), 'finished_at': job.get('finished_at'),
    }
    if job.get('error'):
        out['error'] = job['error']
    if job.get('status') in ('queued', 'running'):
        out['note'] = '对方还在处理；稍后再调用 read_reply。'
    return out


@mcp.tool()
def bridge_status() -> dict:
    """查桥是否活、DSH 桥是否可达，以及最近任务。不会泄露 token。"""
    out: dict[str, Any] = {'ok': True, 'service': f'{CALLER_NAME}→{AGENT_NAME}', 'port': PORT}
    try:
        port, _token, health = _find_runtime()
        out['dsh_bridge'] = {'reachable': True, 'port': port, 'profile': health.get('profile'), 'isGui': health.get('isGui'), 'defaults': health.get('dshDefaults')}
    except Exception as exc:
        out['dsh_bridge'] = {'reachable': False, 'error': str(exc)}
    try:
        out['session_id'] = SESSION_FILE.read_text('utf-8').strip() or None
    except OSError:
        out['session_id'] = None
    jobs = sorted(JOBS.glob('*.json'), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
    out['recent_jobs'] = []
    for p in jobs:
        try:
            out['recent_jobs'].append(read_reply(p.stem, 0))
        except Exception:
            pass
    return out


@mcp.custom_route('/files/{key}/{job_id}/{file_path:path}', methods=['GET'])
async def download_outbox_file(request: Request):
    """Serve a specific outbox file to someone holding the unguessable file-link key."""
    key = request.path_params.get('key', '')
    job_id = request.path_params.get('job_id', '')
    rel = request.path_params.get('file_path', '')
    if not hmac.compare_digest(key, FILES_KEY):
        return JSONResponse({'detail': 'not found'}, status_code=404)
    if not re.fullmatch(r'job-[a-zA-Z0-9_-]{12,80}', job_id):
        return JSONResponse({'detail': 'not found'}, status_code=404)
    base = (OUTBOX / job_id).resolve()
    target = (base / rel).resolve()
    if base not in target.parents or not target.is_file():
        return JSONResponse({'detail': 'not found'}, status_code=404)
    return FileResponse(str(target), filename=target.name)


def main() -> None:
    for p in JOBS.glob('*.json'):
        try:
            j = json.loads(p.read_text('utf-8'))
            if j.get('status') in ('queued', 'running'):
                j['status'] = 'failed'
                j['finished_at'] = _now()
                j['error'] = 'bridge server restarted before this job completed'
                _save_job(j)
        except Exception:
            pass
    _ensure_worker()
    log(f'bridge server starting on 127.0.0.1:{PORT}')
    mcp.run(transport='streamable-http')


if __name__ == '__main__':
    main()
