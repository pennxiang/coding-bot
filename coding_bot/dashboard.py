"""Zero-dependency local HTTP Web dashboard for coding-bot."""

from __future__ import annotations

import json
import logging
import re
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from coding_bot.board import BoardService, snapshot_to_dict

logger = logging.getLogger("coding_bot.dashboard")

_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")

_DASHBOARD_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>coding-bot 任务看板</title>
<style>
  :root {
    --bg: #0f172a; --panel: #1e293b; --panel-2: #162033; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8; --accent: #38bdf8;
    --ok: #22c55e; --warn: #f59e0b; --err: #ef4444; --purple: #a855f7;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: var(--bg); color: var(--text); line-height: 1.5; }
  a { color: var(--accent); text-decoration: none; }
  a:hover { text-decoration: underline; }
  header { position: sticky; top: 0; z-index: 10; background: rgba(15,23,42,.92); backdrop-filter: blur(8px);
           border-bottom: 1px solid var(--border); padding: 14px 20px; display: flex; flex-wrap: wrap;
           align-items: center; justify-content: space-between; gap: 12px; }
  .brand { font-size: 18px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
  .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  input, select, button { background: var(--panel); color: var(--text); border: 1px solid var(--border);
                          border-radius: 8px; padding: 6px 10px; font-size: 13px; }
  button { cursor: pointer; }
  button:hover { border-color: var(--accent); }
  button.primary { background: #0284c7; border-color: #0284c7; color: #fff; }
  main { max-width: 1280px; margin: 0 auto; padding: 18px 20px 60px; }
  .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin-bottom: 16px; }
  .kpi { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 12px 14px; }
  .kpi .label { font-size: 12px; color: var(--muted); }
  .kpi .val { font-size: 24px; font-weight: 700; margin-top: 2px; }
  .tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
  .tab { padding: 6px 12px; border-radius: 999px; background: var(--panel); border: 1px solid var(--border);
         font-size: 13px; cursor: pointer; color: var(--muted); }
  .tab.active { background: #0369a1; border-color: #38bdf8; color: #fff; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(380px, 1fr)); gap: 14px; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px;
          display: flex; flex-direction: column; gap: 10px; }
  .card.bucket-active { border-left: 4px solid var(--accent); }
  .card.bucket-blocked { border-left: 4px solid var(--warn); }
  .card.bucket-failed { border-left: 4px solid var(--err); }
  .card.bucket-done { border-left: 4px solid var(--ok); }
  .card-top { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
  .repo-ref { font-size: 12px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
  .title { font-weight: 600; font-size: 15px; word-break: break-word; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
  .b-open { background: rgba(56,189,248,.16); color: #7dd3fc; }
  .b-merged { background: rgba(168,85,247,.2); color: #d8b4fe; }
  .b-closed { background: rgba(34,197,94,.16); color: #86efac; }
  .b-failed { background: rgba(239,68,68,.2); color: #fca5a5; }
  .b-pending { background: rgba(245,158,11,.2); color: #fcd34d; }
  .b-mode { background: #0f172a; color: var(--muted); border: 1px solid var(--border); }
  .blockers { background: rgba(245,158,11,.1); border: 1px solid rgba(245,158,11,.35); border-radius: 8px;
              padding: 8px 10px; font-size: 12.5px; color: #fde68a; }
  .card.bucket-failed .blockers { background: rgba(239,68,68,.12); border-color: rgba(239,68,68,.4); color: #fecaca; }
  .card.bucket-active .blockers { background: rgba(56,189,248,.12); border-color: rgba(56,189,248,.4); color: #bae6fd; }
  .checks { display: flex; flex-wrap: wrap; gap: 6px; }
  .chk { font-size: 11px; padding: 2px 7px; border-radius: 6px; border: 1px solid var(--border); background: var(--panel-2); }
  .chk-success { border-color: rgba(34,197,94,.45); color: #86efac; }
  .chk-failure, .chk-error { border-color: rgba(239,68,68,.55); color: #fca5a5; }
  .chk-pending { border-color: rgba(245,158,11,.5); color: #fcd34d; }
  .linked { background: var(--panel-2); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; font-size: 12px; }
  .meta { display: flex; flex-wrap: wrap; gap: 10px; font-size: 12px; color: var(--muted); }
  .actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: auto; padding-top: 4px; }
  .actions button { font-size: 11.5px; padding: 4px 8px; }
  .empty { text-align: center; color: var(--muted); padding: 48px 16px; border: 1px dashed var(--border); border-radius: 12px; }
  .modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,.65); display: none; align-items: center;
              justify-content: center; z-index: 50; padding: 20px; }
  .modal-bg.open { display: flex; }
  .modal { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; width: min(960px, 100%);
           max-height: 85vh; display: flex; flex-direction: column; }
  .modal-hdr { padding: 12px 16px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
  .modal pre { margin: 0; padding: 14px 16px; overflow: auto; font-size: 12px; background: #090e1a;
               color: #cbd5e1; white-space: pre-wrap; word-break: break-word; }
</style>
</head>
<body>
<header>
  <div class="brand">🤖 <span id="botName">coding-bot</span> 任务看板 <span id="updatedAt" style="font-size:12px;font-weight:400;color:var(--muted)"></span></div>
  <div class="controls">
    <input id="search" type="search" placeholder="搜索仓库 / #编号 / 标题 / 卡点..." />
    <select id="days">
      <option value="3">近 3 天</option>
      <option value="7">近 7 天</option>
      <option value="14" selected>近 14 天</option>
      <option value="30">近 30 天</option>
      <option value="0">全部历史</option>
    </select>
    <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:4px">
      <input id="autoRefresh" type="checkbox" checked /> 自动刷新(30s)
    </label>
    <button class="primary" onclick="loadBoard(true)">刷新远端状态</button>
  </div>
</header>
<main>
  <section class="kpis" id="kpis"></section>
  <section class="tabs" id="tabs"></section>
  <section class="grid" id="grid"></section>
</main>
<div class="modal-bg" id="logModal" onclick="if(event.target===this)closeLog()">
  <div class="modal">
    <div class="modal-hdr">
      <strong id="logTitle">Job Log</strong>
      <button onclick="closeLog()">关闭</button>
    </div>
    <pre id="logContent">Loading...</pre>
  </div>
</div>
<script>
let currentData = null;
let currentBucket = 'all';

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function stateBadge(state, isPr) {
  const kind = isPr ? 'PR' : 'Issue';
  const cls = state === 'merged' ? 'b-merged' : (state === 'closed' ? 'b-closed' : (state === 'open' ? 'b-open' : 'b-pending'));
  return `<span class="badge ${cls}">${kind}: ${esc(state)}</span>`;
}

function renderChecks(remote) {
  if (!remote || !remote.checks || !remote.checks.length) return '';
  return '<div class="checks">' + remote.checks.map(c => {
    const icon = c.state === 'success' ? '✓' : (c.state === 'pending' ? '⏳' : '✕');
    const cls = `chk chk-${esc(c.state)}`;
    const text = `${icon} ${esc(c.context)}`;
    return c.target_url ? `<a class="${cls}" href="${esc(c.target_url)}" target="_blank">${text}</a>` : `<span class="${cls}">${text}</span>`;
  }).join('') + '</div>';
}

function renderReviews(remote) {
  if (!remote || !remote.reviews || !remote.reviews.length) return '';
  return '<div class="checks">' + remote.reviews.map(r => {
    const ok = r.state === 'APPROVED';
    const cls = ok ? 'chk chk-success' : 'chk chk-failure';
    return `<span class="${cls}">${ok ? '👍' : '🛠️'} ${esc(r.reviewer)} (${esc(r.state)})</span>`;
  }).join('') + '</div>';
}

function render() {
  if (!currentData) return;
  document.getElementById('botName').textContent = currentData.bot_name || 'coding-bot';
  document.getElementById('updatedAt').textContent = '更新于 ' + new Date(currentData.generated_at).toLocaleTimeString();

  const c = currentData.counts;
  const d = currentData.daily_usage || {jobs:0, total_tokens:0};
  document.getElementById('kpis').innerHTML = `
    <div class="kpi"><div class="label">🔥 进行中 / 排队</div><div class="val" style="color:var(--accent)">${c.active}</div></div>
    <div class="kpi"><div class="label">🟡 待合入 / 有卡点</div><div class="val" style="color:var(--warn)">${c.blocked}</div></div>
    <div class="kpi"><div class="label">❌ 执行失败</div><div class="val" style="color:var(--err)">${c.failed}</div></div>
    <div class="kpi"><div class="label">✅ 已合入 / 已关闭</div><div class="val" style="color:var(--ok)">${c.done}</div></div>
    <div class="kpi"><div class="label">📊 今日任务 / Tokens</div><div class="val" style="font-size:18px">${d.jobs} / ${(d.total_tokens||0).toLocaleString()}</div></div>
  `;

  const tabDefs = [
    ['all', `全部 (${currentData.items.length})`],
    ['active', `🔥 进行中 (${c.active})`],
    ['blocked', `🟡 待合入/卡点 (${c.blocked})`],
    ['failed', `❌ 失败 (${c.failed})`],
    ['done', `✅ 已完结 (${c.done})`],
  ];
  document.getElementById('tabs').innerHTML = tabDefs.map(([k, lbl]) =>
    `<button class="tab ${currentBucket===k?'active':''}" onclick="currentBucket='${k}';render()">${lbl}</button>`
  ).join('');

  const q = (document.getElementById('search').value || '').trim().toLowerCase();
  const filtered = currentData.items.filter(it => {
    if (currentBucket !== 'all' && it.bucket !== currentBucket) return false;
    if (!q) return true;
    const hay = [it.repo_slug, '#' + it.issue_number, it.title, it.latest_job_id, it.latest_mode, ...(it.blockers||[])].join(' ').toLowerCase();
    return hay.includes(q);
  });

  const grid = document.getElementById('grid');
  if (!filtered.length) {
    grid.innerHTML = '<div class="empty" style="grid-column:1/-1">没有匹配的任务记录</div>';
    return;
  }

  grid.innerHTML = filtered.map(it => {
    const titleHtml = it.html_url
      ? `<a class="title" href="${esc(it.html_url)}" target="_blank">${esc(it.title)}</a>`
      : `<div class="title">${esc(it.title)}</div>`;
    const blockersHtml = it.blockers && it.blockers.length
      ? `<div class="blockers">${it.blockers.map(b => `<div>• ${esc(b)}</div>`).join('')}</div>`
      : '';
    const linkedHtml = it.linked_prs && it.linked_prs.length
      ? '<div class="linked"><strong>关联 PR：</strong>' + it.linked_prs.map(lp => {
          const st = lp.remote ? lp.remote.state : 'unknown';
          const shortRepo = lp.repo_slug.split('/').pop();
          const link = `<a href="${esc(lp.url)}" target="_blank">${esc(shortRepo)}#${lp.number}</a>`;
          return `<div style="margin-top:4px">${link} ${stateBadge(st, true)} ${renderChecks(lp.remote)} ${renderReviews(lp.remote)}</div>`;
        }).join('') + '</div>'
      : '';
    const resumeBtn = it.latest_session_id
      ? `<button onclick="copyText('resume ${esc(it.latest_job_id)}')">复制 resume 指令</button>`
      : '';
    return `
      <article class="card bucket-${esc(it.bucket)}">
        <div class="card-top">
          <div class="repo-ref">
            <strong>${esc(it.repo_short)} #${it.issue_number}</strong>
            ${stateBadge(it.remote_state, it.is_pr)}
            <span class="badge b-mode">${esc(it.latest_mode)} · ${esc(it.latest_status)}</span>
          </div>
        </div>
        ${titleHtml}
        ${blockersHtml}
        ${renderChecks(it.remote)}
        ${renderReviews(it.remote)}
        ${linkedHtml}
        <div class="meta">
          <span>Job: <code>${esc(it.latest_job_id)}</code></span>
          <span>运行 ${it.run_count} 次</span>
          <span>Tokens: ${(it.total_tokens||0).toLocaleString()}</span>
          ${it.branch ? `<span>Branch: <code>${esc(it.branch)}</code></span>` : ''}
        </div>
        <div class="actions">
          <button onclick="openLog('${esc(it.latest_job_id)}')">查看日志</button>
          ${resumeBtn}
        </div>
      </article>
    `;
  }).join('');
}

async function loadBoard(force=false) {
  const days = document.getElementById('days').value;
  try {
    const resp = await fetch(`/api/board?days=${encodeURIComponent(days)}&refresh=${force?1:0}`);
    currentData = await resp.json();
    render();
  } catch (e) {
    document.getElementById('grid').innerHTML = `<div class="empty">加载失败：${esc(e)}</div>`;
  }
}

async function openLog(jobId) {
  document.getElementById('logTitle').textContent = `日志：${jobId}`;
  document.getElementById('logContent').textContent = '加载中...';
  document.getElementById('logModal').classList.add('open');
  try {
    const resp = await fetch(`/api/logs/${encodeURIComponent(jobId)}?lines=250`);
    const text = await resp.text();
    document.getElementById('logContent').textContent = text || '（空日志）';
  } catch (e) {
    document.getElementById('logContent').textContent = '读取失败：' + e;
  }
}

function closeLog() { document.getElementById('logModal').classList.remove('open'); }
function copyText(txt) {
  if (navigator.clipboard) navigator.clipboard.writeText(txt);
}

document.getElementById('search').addEventListener('input', render);
document.getElementById('days').addEventListener('change', () => loadBoard(false));
loadBoard(false);
setInterval(() => {
  if (document.getElementById('autoRefresh').checked) loadBoard(false);
}, 30000);
</script>
</body>
</html>
"""


def _read_log_tail(logs_dir: Path, job_id: str, max_lines: int = 250) -> tuple[int, str]:
    if not _SAFE_JOB_ID_RE.match(job_id):
        return HTTPStatus.BAD_REQUEST, "Invalid job_id"
    log_path = (logs_dir / f"{job_id}.log").resolve()
    try:
        log_path.relative_to(logs_dir.resolve())
    except ValueError:
        return HTTPStatus.FORBIDDEN, "Forbidden"
    if not log_path.is_file():
        return HTTPStatus.NOT_FOUND, f"Log not found for {job_id}"
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return HTTPStatus.INTERNAL_SERVER_ERROR, str(exc)
    return HTTPStatus.OK, "\n".join(lines[-max(1, min(max_lines, 1000)) :])


class DashboardServer:
    """Embedded or standalone zero-dependency HTTP server for the coding-bot Web board."""

    def __init__(
        self,
        *,
        board_service: BoardService,
        logs_dir: Path,
        host: str = "127.0.0.1",
        port: int = 8765,
    ) -> None:
        self.board_service = board_service
        self.logs_dir = Path(logs_dir).expanduser()
        self.host = host
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        port = self._httpd.server_port if self._httpd is not None else self.port
        return f"http://{self.host}:{port}"

    def dispatch_request(self, raw_path: str) -> tuple[int, bytes, str]:
        """Route a GET request path and return (http_status, body_bytes, content_type)."""
        parsed = urllib.parse.urlparse(raw_path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            return HTTPStatus.OK, _DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8"

        if path == "/api/board":
            try:
                days = int((query.get("days") or ["14"])[0])
            except ValueError:
                days = 14
            force = (query.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            snap = self.board_service.get_snapshot(days=max(0, days), force_refresh=force)
            payload = json.dumps(snapshot_to_dict(snap), ensure_ascii=False).encode("utf-8")
            return HTTPStatus.OK, payload, "application/json; charset=utf-8"

        if path.startswith("/api/logs/"):
            job_id = urllib.parse.unquote(path.removeprefix("/api/logs/"))
            try:
                max_lines = int((query.get("lines") or ["250"])[0])
            except ValueError:
                max_lines = 250
            code, text = _read_log_tail(self.logs_dir, job_id, max_lines=max_lines)
            return code, text.encode("utf-8"), "text/plain; charset=utf-8"

        return HTTPStatus.NOT_FOUND, b"Not Found", "text/plain; charset=utf-8"

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("dashboard %s - " + format, self.address_string(), *args)

            def _send(self, code: int, body: bytes, content_type: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                code, body, content_type = server.dispatch_request(self.path)
                self._send(code, body, content_type)

        return _Handler

    def start_background(self) -> str:
        """Bind and serve in a background daemon thread, returning the bound URL."""
        if self._httpd is not None:
            return self.url
        self._httpd = ThreadingHTTPServer((self.host, self.port), self._make_handler())
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="coding-bot-dashboard",
            daemon=True,
        )
        self._thread.start()
        logger.info("Web dashboard listening on %s", self.url)
        return self.url

    def serve_forever(self) -> None:
        """Bind and block serving until interrupted."""
        self._httpd = ThreadingHTTPServer((self.host, self.port), self._make_handler())
        self._httpd.daemon_threads = True
        logger.info("Web dashboard listening on %s", self.url)
        try:
            self._httpd.serve_forever()
        finally:
            self.stop()

    def stop(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except OSError:
                pass
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
