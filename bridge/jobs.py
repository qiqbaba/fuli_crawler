# -*- coding: utf-8 -*-
"""后台任务管理与 SSE 日志流。

每个任务在独立子进程中运行 bridge.worker，父进程逐行读取合并后的
stdout/stderr 写入内存环形缓冲；前端通过 SSE 增量消费日志。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from config import PROJECT_ROOT

from .metrics import extract_metrics
from .registry import TOOLS, normalize_params

MAX_CONCURRENT = 2
MAX_LOG_LINES = 4000
MAX_JOBS = 100
# 单个 SSE 连接的最长存活时间。R2 全量下载等任务可能持续数小时，
# 过低会在任务仍在运行时切断日志流，导致控制台看起来“卡住”。
SSE_TIMEOUT_SECONDS = 6 * 3600
TERMINAL_STATUSES = {"succeeded", "failed", "cancelled"}

# 只有可能改动本地 resources / PDF 文件的任务才需要丢弃扫描缓存。
# 否则一次通道压测或云端只读统计都会让下一次画廊筛选重新遍历 20 万级 PDF。
_LOCAL_MUTATING_TOOLS = {
    "pdf-dedup", "fix-paths", "redownload-small", "rebuild-pdfs",
    "orphan-pdfs", "associate-pdfs", "clean-missing", "clean-noise",
    "replace-domain", "upgrade-db", "fetch-sizes", "fetch-empty-links",
    "record-duplicates", "fanhao", "supabase-sync", "r2-download",
}


@dataclass
class Job:
    id: str
    tool_id: str
    title: str
    params: Dict[str, Any]
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    status: str = "pending"
    exit_code: Optional[int] = None
    error: str = ""
    logs: deque = field(default_factory=lambda: deque(maxlen=MAX_LOG_LINES))
    seq: int = 0
    proc: Optional[subprocess.Popen] = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    metrics: Optional[List[Dict[str, Any]]] = None

    def append(self, line: str) -> None:
        with self.lock:
            self.logs.append(line)
            self.seq += 1

    def snapshot(self, cursor: int = 0) -> Tuple[List[str], int]:
        """返回序号大于 cursor 的新日志，以及当前最新序号。"""
        with self.lock:
            all_logs = list(self.logs)
            seq = self.seq
        oldest_seq = seq - len(all_logs)
        start = max(0, cursor - oldest_seq)
        return all_logs[start:], seq

    def to_dict(self, include_logs: bool = False) -> Dict[str, Any]:
        with self.lock:
            data: Dict[str, Any] = {
                "id": self.id,
                "tool_id": self.tool_id,
                "title": self.title,
                "params": self.params,
                "status": self.status,
                "exit_code": self.exit_code,
                "error": self.error,
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "seq": self.seq,
                "log_count": len(self.logs),
            }
            if include_logs:
                data["logs"] = list(self.logs)
            logs_snapshot = list(self.logs)
            status = self.status
            # 任务结束后一次性抽取指标，避免前端反复解析日志。
            # 必须在锁内完成惰性赋值，否则 SSE/list_jobs 并发调用会重复抽取。
            if status in TERMINAL_STATUSES:
                if self.metrics is None:
                    self.metrics = extract_metrics(logs_snapshot)
                data["metrics"] = self.metrics
        return data


_JOBS: Dict[str, Job] = {}
_GLOBAL_LOCK = threading.Lock()


def get_job(job_id: str) -> Optional[Job]:
    with _GLOBAL_LOCK:
        return _JOBS.get(job_id)


def list_jobs() -> List[Dict[str, Any]]:
    with _GLOBAL_LOCK:
        snapshot = list(_JOBS.values())
    return [job.to_dict() for job in sorted(snapshot, key=lambda j: j.created_at, reverse=True)]


def create_job(tool_id: str, raw_params: Dict[str, Any]) -> Job:
    tool = TOOLS.get(tool_id)
    if tool is None:
        raise KeyError(f"未注册的工具: {tool_id}")
    raw = raw_params or {}
    params = normalize_params(tool, raw)

    with _GLOBAL_LOCK:
        active = sum(1 for job in _JOBS.values() if job.status not in TERMINAL_STATUSES)
        if active >= MAX_CONCURRENT:
            raise RuntimeError(f"同时运行的任务已达上限 {MAX_CONCURRENT}，请等待现有任务结束")
        if len(_JOBS) >= MAX_JOBS:
            need_evict = len(_JOBS) - MAX_JOBS + 1
            finished = sorted(
                (j for j in _JOBS.values() if j.status in TERMINAL_STATUSES),
                key=lambda j: j.created_at,
            )
            # 优先淘汰最旧的终态任务；若终态不足（如大量任务卡在 cancelling），
            # 继续按创建时间淘汰最旧任务，确保 _JOBS 不会无限增长。
            evict_list = finished[:need_evict]
            if len(evict_list) < need_evict:
                evict_ids = {j.id for j in evict_list}
                remaining = sorted(
                    (j for j in _JOBS.values() if j.id not in evict_ids),
                    key=lambda j: j.created_at,
                )
                evict_list.extend(remaining[: need_evict - len(evict_list)])
            for old in evict_list:
                _JOBS.pop(old.id, None)
        job = Job(
            id=uuid.uuid4().hex[:12], tool_id=tool_id, title=tool.title,
            params=params,
        )
        _JOBS[job.id] = job

    try:
        threading.Thread(target=_execute, args=(job,), daemon=True).start()
    except Exception:
        with _GLOBAL_LOCK:
            _JOBS.pop(job.id, None)
        raise
    return job


def _terminate_process_tree(proc: subprocess.Popen) -> None:
    """结束子进程及其全部后代进程。

    Windows 下 proc.terminate() 只结束 bridge.worker 本身，Playwright 的
    node driver / Chromium 会变成孤儿继续运行，并可能持有 stdout 管道，
    导致 _execute 的读取循环永远等不到 EOF，任务卡在 cancelling 状态。
    """
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,  # N8：taskkill 失败由下方 except 兜底，显式声明
            )
            return
        except Exception:
            pass
    try:
        proc.terminate()
    except OSError:
        pass


def _execute(job: Job) -> None:
    payload = job.params
    command = [
        sys.executable, "-m", "bridge.worker", job.tool_id,
        json.dumps(payload, ensure_ascii=False),
    ]
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"

    # stdout/stderr 重定向到临时文件，父进程轮询增量读取。原实现用管道并
    # for line in proc.stdout 等 EOF：worker 主进程退出后，Playwright/Chromium
    # 等后代仍持有写端，读取循环永久阻塞，任务永不进入终态（M24）。
    log_fd, log_path = tempfile.mkstemp(prefix="bridge-job-", suffix=".log")
    proc: Optional[subprocess.Popen] = None
    try:
        with os.fdopen(log_fd, "w", encoding="utf-8", errors="replace") as log_file:
            proc = subprocess.Popen(
                command,
                cwd=PROJECT_ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=env,
            )
    except Exception as exc:
        try:
            os.close(log_fd)
        except OSError:
            pass
        try:
            os.unlink(log_path)
        except OSError:
            pass
        with job.lock:
            job.status = "failed"
            job.error = str(exc)
            job.finished_at = time.time()
        job.append(f"[任务失败] 无法启动子进程: {exc}")
        return

    with job.lock:
        job.proc = proc
        cancelled_before_start = job.status == "cancelling"
        if not cancelled_before_start:
            job.status = "running"
        job.started_at = time.time()

    if cancelled_before_start:
        _terminate_process_tree(proc)

    code = -1
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as reader:
            while True:
                line = reader.readline()
                if line:
                    job.append(line.rstrip("\r\n"))
                    continue
                if proc.poll() is not None:
                    # 进程已退出：把临时文件里的尾部日志读尽后结束轮询
                    for tail in reader:
                        job.append(tail.rstrip("\r\n"))
                    code = proc.returncode if proc.returncode is not None else -1
                    break
                time.sleep(0.2)
    except Exception as exc:
        with job.lock:
            job.error = str(exc)
        job.append(f"[任务异常] {exc}")
        if proc.poll() is None:
            try:
                _terminate_process_tree(proc)
                proc.wait(timeout=5)
            except Exception:
                pass
        code = proc.poll() if proc.poll() is not None else -1
    finally:
        try:
            os.unlink(log_path)
        except OSError:
            pass
        with job.lock:
            # 进程已成功退出（code==0）时即便用户点了取消也不应标记为 cancelled；
            # 这通常只是任务刚结束、_execute 尚未写终态时的收尾竞态。
            cancelled = job.status == "cancelling" and code != 0
        label = "已取消" if cancelled else ("完成" if code == 0 else "失败")
        # 先追加结束日志，再写入终态：SSE 观察到终态时会立即断开，
        # 反过来写会让最后一行完成摘要偶发丢失。
        job.append(f"[任务结束] {label}，退出码 {code}")
        with job.lock:
            job.status = "cancelled" if cancelled else ("succeeded" if code == 0 else "failed")
            job.exit_code = code
            job.finished_at = time.time()
            job.proc = None
        # 仅本地维护类任务可能增删了 PDF / 数据库记录，丢弃文件扫描缓存
        if job.tool_id in _LOCAL_MUTATING_TOOLS:
            try:
                from . import db

                db.invalidate_scans()
            except Exception:
                pass


def cancel_job(job_id: str) -> Optional[Job]:
    job = get_job(job_id)
    if job is None:
        return None
    with job.lock:
        if job.status in TERMINAL_STATUSES:
            return job
        # 只有终态才早退：进程 poll() 非 None 但 _execute 尚未写完终态时，
        # 取消请求不能被静默丢弃，否则任务会停在中间态（M24）。
        job.status = "cancelling"
        proc = job.proc
    if proc is not None and proc.poll() is None:
        _terminate_process_tree(proc)
    return job


def _format(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def stream_events(job_id: str):
    """SSE 增量日志流：log 事件推送新行，status 事件推送任务状态。"""
    cursor = 0
    last_status = ""
    tick = 0
    deadline = time.monotonic() + SSE_TIMEOUT_SECONDS

    while time.monotonic() < deadline:
        job = get_job(job_id)
        if job is None:
            yield _format("done", {"reason": "job_not_found"})
            return

        lines, cursor = job.snapshot(cursor)
        for line in lines:
            yield "data: " + json.dumps({"type": "log", "line": line}, ensure_ascii=False) + "\n\n"

        state = job.to_dict()
        status = state["status"]
        if status != last_status:
            yield _format("status", state)
            last_status = status

        if status in TERMINAL_STATUSES and not lines:
            yield _format("done", state)
            return

        tick += 1
        if tick % 20 == 0:
            yield ": keepalive\n\n"
        await asyncio.sleep(0.25)

    yield _format("done", {"reason": "timeout"})
