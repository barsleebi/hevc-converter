#!/usr/bin/env python3
"""Generate a static HTML dashboard from the HEVC conversion SQLite database."""

from __future__ import annotations

import html as html_mod
import os
import sqlite3
from datetime import datetime
from typing import Any

DB_PATH  = os.environ.get("CONVERTER_DB_PATH",       "/data/conversion.db")
HTML_PATH = os.environ.get("CONVERTER_DASHBOARD_HTML", "/data/dashboard.html")

STATUS_IN_PROGRESS          = "in_progress"
STATUS_RETRY_WAIT           = "retry_wait"
STATUS_COMPLETED            = "completed"
STATUS_FAILED               = "failed"
STATUS_PENDING              = "pending"
STATUS_SKIPPED_ALREADY_HEVC = "skipped_already_hevc"
STATUS_SKIPPED_UNSUPPORTED  = "skipped_unsupported_audio"

# Human-readable labels and colours for every status value
STATUS_LABEL = {
    STATUS_IN_PROGRESS:          "In Progress",
    STATUS_RETRY_WAIT:           "Retry",
    STATUS_COMPLETED:            "Completed",
    STATUS_FAILED:               "Failed",
    STATUS_PENDING:              "Pending",
    STATUS_SKIPPED_ALREADY_HEVC: "Skipped",
    STATUS_SKIPPED_UNSUPPORTED:  "Skipped",
}
STATUS_COLOR = {
    STATUS_IN_PROGRESS:          "#47a6ff",
    STATUS_RETRY_WAIT:           "#ffb347",
    STATUS_COMPLETED:            "#52c26d",
    STATUS_FAILED:               "#ff6b6b",
    STATUS_PENDING:              "#9aa4bf",
    STATUS_SKIPPED_ALREADY_HEVC: "#b8a0ff",
    STATUS_SKIPPED_UNSUPPORTED:  "#b8a0ff",
}
SKIP_DETAIL = {
    STATUS_SKIPPED_ALREADY_HEVC: "Already HEVC — no conversion needed",
    STATUS_SKIPPED_UNSUPPORTED:  "Unsupported audio codec — use 5.1 or 7.1 audio preset",
}

# ── CSS ───────────────────────────────────────────────────────────────────────

CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
     background:#12151c;color:#eef2ff;padding:28px 32px;font-size:14px}
h1{font-size:1.45rem;margin-bottom:4px}
.subtitle{color:#6b7594;font-size:12px;margin-bottom:22px}

/* ── stat cards ── */
.stats-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));
            gap:11px;margin-bottom:24px}
.stat-card{background:#1f2430;padding:13px 15px;border-radius:8px;
           border-left:3px solid #d9961d}
.stat-val{font-size:20px;font-weight:700;margin-top:6px;color:#fff}
.stat-lbl{color:#6b7594;font-size:11px;text-transform:uppercase;letter-spacing:.07em}

/* ── collapseable section ── */
details.section{background:#1f2430;border-radius:8px;margin-bottom:12px;overflow:hidden}
details.section[open]>summary{border-bottom:1px solid #252c3a}
summary.sec-hdr{display:flex;align-items:center;gap:10px;padding:12px 16px;
                cursor:pointer;user-select:none;list-style:none;
                font-weight:600;font-size:.92rem}
summary.sec-hdr::-webkit-details-marker{display:none}
summary.sec-hdr::before{content:"▶";font-size:10px;color:#6b7594;
                         transition:transform .15s;flex-shrink:0}
details.section[open]>summary.sec-hdr::before{transform:rotate(90deg)}
.sec-badge{font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;
           background:#252c3a;min-width:24px;text-align:center}
.sec-body{padding:12px 16px}

/* ── filter bar ── */
.filter-bar{display:flex;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap}
.filter-bar label{font-size:11px;color:#6b7594;text-transform:uppercase;
                  letter-spacing:.06em;white-space:nowrap}
.filter-wrap{position:relative;display:flex;align-items:center}
.filter-input{background:#12151c;border:1px solid #31384a;color:#eef2ff;
              border-radius:5px;padding:5px 28px 5px 9px;font-size:13px;
              width:240px;outline:none;transition:border-color .15s}
.filter-input:focus{border-color:#47a6ff}
.filter-clear{position:absolute;right:7px;background:none;border:none;
              color:#6b7594;cursor:pointer;font-size:14px;line-height:1;
              padding:0;display:none}
.filter-clear:hover{color:#eef2ff}
.filter-count{font-size:11px;color:#6b7594;white-space:nowrap}

/* ── table ── */
.tbl-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13px;min-width:600px}
th,td{padding:8px 11px;text-align:left;border-bottom:1px solid #252c3a;
      vertical-align:top;white-space:nowrap}
td.wrap{white-space:normal;word-break:break-all}
th{background:#252c3a;color:#9aa4bf;font-size:11px;text-transform:uppercase;
   letter-spacing:.05em;cursor:pointer;user-select:none;position:relative}
th:hover{color:#eef2ff;background:#2f3750}

/* Excel-style sort indicators — neutral ⇅ always visible, active ▲/▼ in blue */
th::after{content:" ⇅";color:#3a4561;font-size:10px}
th.col-asc::after{content:" ▲";color:#47a6ff}
th.col-desc::after{content:" ▼";color:#47a6ff}
th.col-asc,th.col-desc{color:#eef2ff;background:#2a3560}

tr:last-child td{border-bottom:none}
tr:hover td{background:#1a2030}

/* ── progress bar ── */
.pb-wrap{min-width:110px}
.pb-track{width:110px;height:6px;background:#252c3a;border-radius:999px;
          overflow:hidden;margin-bottom:3px}
.pb-fill{height:100%;background:linear-gradient(90deg,#47a6ff,#52c26d)}
.pb-pct{color:#9aa4bf;font-size:11px}

/* ── misc ── */
.mono{font-family:monospace;font-size:12px}
.muted{color:#6b7594;font-size:12px}
.nowrap{white-space:nowrap}
.empty-msg{color:#6b7594;font-style:italic;padding:10px 2px;font-size:13px}
"""

# ── JavaScript ────────────────────────────────────────────────────────────────

JS = r"""
/* ── filter ── */
function onFilter(inp) {
    var q = inp.value.toLowerCase().trim();
    var wrap = inp.closest('.sec-body');
    var tbody = wrap.querySelector('tbody');
    var clearBtn = wrap.querySelector('.filter-clear');
    clearBtn.style.display = q ? 'block' : 'none';
    var n = 0;
    if (tbody) {
        Array.from(tbody.rows).forEach(function(r) {
            var show = !q || r.textContent.toLowerCase().indexOf(q) !== -1;
            r.style.display = show ? '' : 'none';
            if (show) n++;
        });
    }
    var countEl = wrap.querySelector('.filter-count');
    if (countEl) {
        countEl.textContent = q
            ? (n + ' match' + (n !== 1 ? 'es' : ''))
            : (tbody ? tbody.rows.length + ' rows' : '');
    }
}
function clearFilter(btn) {
    var inp = btn.parentElement.querySelector('.filter-input');
    inp.value = '';
    onFilter(inp);
    inp.focus();
}

/* ── sort ── */
function sortCol(th) {
    var tbody = th.closest('table').querySelector('tbody');
    var idx   = th.cellIndex;
    var asc   = th.dataset.dir !== 'asc';
    Array.from(th.parentElement.children).forEach(function(h) {
        h.dataset.dir = '';
        h.classList.remove('col-asc', 'col-desc');
    });
    th.dataset.dir = asc ? 'asc' : 'desc';
    th.classList.add(asc ? 'col-asc' : 'col-desc');
    var rows = Array.from(tbody.rows);
    rows.sort(function(a, b) {
        var ac = a.cells[idx], bc = b.cells[idx];
        var av = ac ? (ac.dataset.val !== undefined ? ac.dataset.val : ac.textContent.trim()) : '';
        var bv = bc ? (bc.dataset.val !== undefined ? bc.dataset.val : bc.textContent.trim()) : '';
        /* numeric if both parse */
        var na = parseFloat(av), nb = parseFloat(bv);
        if (av !== '' && bv !== '' && !isNaN(na) && !isNaN(nb)) {
            return asc ? na - nb : nb - na;
        }
        /* fallback: locale string compare */
        var cmp = av.localeCompare(bv, undefined, {numeric: true, sensitivity: 'base'});
        return asc ? cmp : -cmp;
    });
    rows.forEach(function(r) { tbody.appendChild(r); });
    /* refresh filter-count */
    var countEl = th.closest('.sec-body').querySelector('.filter-count');
    if (countEl && countEl.textContent.indexOf('match') === -1) {
        countEl.textContent = rows.length + ' rows';
    }
}

/* initialise row counts on load */
document.addEventListener('DOMContentLoaded', function() {
    document.querySelectorAll('.sec-body').forEach(function(body) {
        var tbody = body.querySelector('tbody');
        var countEl = body.querySelector('.filter-count');
        if (tbody && countEl) {
            countEl.textContent = tbody.rows.length + ' rows';
        }
    });
});
"""

# ── Helpers ───────────────────────────────────────────────────────────────────

def fmt_size(v: Any) -> tuple[str, str]:
    """Return (display_string, sort_value_str) for a byte count."""
    if v is None or v == "" or v == 0:
        return "—", "-1"
    n = float(v)
    raw = str(int(n))
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.1f} {u}", raw
        n /= 1024
    return f"{n:.1f} TB", raw


def fmt_eta(v: Any) -> tuple[str, str]:
    """Return (display_string, sort_value_str) for an ETA in seconds."""
    if v in (None, ""):
        return "—", str(2**31)
    s = max(int(v), 0)
    m, sec = divmod(s, 60)
    h, m = divmod(m, 60)
    display = f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"
    return display, str(s)


def progress_bar(pct: Any) -> str:
    p = max(0.0, min(float(pct or 0), 100.0))
    return (
        f'<div class="pb-wrap">'
        f'<div class="pb-track"><div class="pb-fill" style="width:{p:.1f}%"></div></div>'
        f'<span class="pb-pct">{p:.1f}%</span>'
        f'</div>'
    )


def status_chip(status: str) -> str:
    label = STATUS_LABEL.get(status, status)
    color = STATUS_COLOR.get(status, "#9aa4bf")
    return f'<span style="color:{color};font-weight:600">{html_mod.escape(label)}</span>'


def _th(label: str) -> str:
    return f'<th onclick="sortCol(this)">{html_mod.escape(label)}</th>'


def _filter_bar(placeholder: str = "Filter by name, path, status…") -> str:
    return (
        '<div class="filter-bar">'
        f'<label>Filter</label>'
        '<div class="filter-wrap">'
        f'<input class="filter-input" type="text" placeholder="{html_mod.escape(placeholder)}"'
        ' oninput="onFilter(this)">'
        '<button class="filter-clear" onclick="clearFilter(this)" title="Clear">✕</button>'
        '</div>'
        '<span class="filter-count"></span>'
        '</div>'
    )


def _section(title: str, accent: str, count: int, open_: bool, body_html: str) -> str:
    open_attr = " open" if open_ else ""
    badge = (
        f'<span class="sec-badge" style="background:{accent};color:#12151c">'
        f'{count}</span>'
    )
    if not body_html:
        inner = '<p class="empty-msg">No records in this section</p>'
    else:
        inner = body_html
    return (
        f'<details class="section"{open_attr}>\n'
        f'<summary class="sec-hdr">{html_mod.escape(title)}&nbsp;{badge}</summary>\n'
        f'<div class="sec-body">{inner}</div>\n'
        '</details>\n'
    )


# ── Section renderers ─────────────────────────────────────────────────────────

def render_active(rows: list[sqlite3.Row]) -> str:
    """Active conversions (in_progress)."""
    if not rows:
        return ""
    heads = "".join(_th(c) for c in [
        "File", "Progress", "ETA", "Bitrate", "Policy", "Encoder / Preset", "Started",
    ])
    trows = []
    for r in rows:
        fname   = html_mod.escape(os.path.basename(r["source_path"]))
        path    = html_mod.escape(r["source_path"])
        pct     = r["conversion_percent"] or 0
        eta_disp, eta_val = fmt_eta(r["eta_seconds"])
        bitrate = html_mod.escape(r["current_bitrate"] or "—")
        vpol    = html_mod.escape(r["selected_video_policy"] or "—")
        apol    = html_mod.escape(r["selected_audio_policy"] or "—")
        started = html_mod.escape(str(r["start_time"] or "—"))
        detail  = html_mod.escape(r["status_detail"] or "")
        trows.append(
            f'<tr>'
            f'<td class="wrap">'
            f'  <div class="mono">{fname}</div>'
            f'  <div class="muted">{path}</div>'
            f'  <div class="muted">{detail}</div>'
            f'</td>'
            f'<td data-val="{pct:.2f}">{progress_bar(pct)}</td>'
            f'<td data-val="{eta_val}" class="nowrap" style="color:#47a6ff">{eta_disp}</td>'
            f'<td class="mono nowrap">{bitrate}</td>'
            f'<td class="muted nowrap">{vpol}</td>'
            f'<td class="muted nowrap">{apol}</td>'
            f'<td data-val="{html_mod.escape(str(r["start_time"] or ""))}" class="muted nowrap">{started}</td>'
            f'</tr>'
        )
    return _filter_bar("Filter by filename, path…") + \
           f'<div class="tbl-wrap"><table><thead><tr>{heads}</tr></thead>' \
           f'<tbody>{"".join(trows)}</tbody></table></div>'


def render_pending_queue(rows: list[sqlite3.Row]) -> str:
    """Pending + retry_wait — files waiting to be processed."""
    if not rows:
        return ""
    heads = "".join(_th(c) for c in [
        "File", "Directory", "Status", "Retries", "Last Error", "Queued At",
    ])
    trows = []
    for r in rows:
        fname  = html_mod.escape(os.path.basename(r["source_path"]))
        dirp   = html_mod.escape(os.path.dirname(r["source_path"]))
        rc     = r["retry_count"] or 0
        mr     = r["max_retries"] or 3
        err    = html_mod.escape(r["status_detail"] or "—") if rc > 0 else "—"
        added  = html_mod.escape(str(r["created_at"] or "—"))
        trows.append(
            f'<tr>'
            f'<td class="mono wrap">{fname}</td>'
            f'<td class="muted wrap">{dirp}</td>'
            f'<td class="nowrap">{status_chip(r["status"])}</td>'
            f'<td data-val="{rc}" class="nowrap muted">'
            f'{"—" if rc == 0 else f"{rc}&thinsp;/&thinsp;{mr}"}</td>'
            f'<td class="muted wrap">{err}</td>'
            f'<td data-val="{html_mod.escape(str(r["created_at"] or ""))}" '
            f'class="muted nowrap">{added}</td>'
            f'</tr>'
        )
    return _filter_bar("Filter by filename, path, status…") + \
           f'<div class="tbl-wrap"><table><thead><tr>{heads}</tr></thead>' \
           f'<tbody>{"".join(trows)}</tbody></table></div>'


def render_history(rows: list[sqlite3.Row]) -> str:
    """Completed + failed + skipped — all final-state records."""
    if not rows:
        return ""
    heads = "".join(_th(c) for c in [
        "File", "Status", "Original", "HEVC", "Savings", "Details", "Policy", "When",
    ])
    trows = []
    for r in rows:
        fname   = html_mod.escape(os.path.basename(r["source_path"]))
        path    = html_mod.escape(r["source_path"])
        status  = r["status"]

        orig_disp, orig_val = fmt_size(r["file_size_original"])
        conv_disp, conv_val = fmt_size(r["file_size_converted"])

        if r["file_size_original"] and r["file_size_converted"]:
            sav_f = (1 - r["file_size_converted"] / r["file_size_original"]) * 100
            sav_disp = f"{sav_f:.1f}%"
            sav_val  = f"{sav_f:.2f}"
            sav_color = "#52c26d" if sav_f > 0 else "#ff6b6b"
        else:
            sav_disp, sav_val, sav_color = "—", "-999", "#6b7594"

        # "Details" column: skip reason, error, or blank for clean completions
        if status in SKIP_DETAIL:
            detail = f'<span style="color:#b8a0ff">{html_mod.escape(SKIP_DETAIL[status])}</span>'
        elif status == STATUS_FAILED:
            detail = f'<span style="color:#ff6b6b">{html_mod.escape(r["status_detail"] or "—")}</span>'
        else:
            detail = ""

        vpol  = html_mod.escape(r["selected_video_policy"] or "—")
        apol  = html_mod.escape(r["selected_audio_policy"] or "—")
        when  = html_mod.escape(str(r["end_time"] or r["start_time"] or "—"))
        when_val = html_mod.escape(str(r["end_time"] or r["start_time"] or ""))

        trows.append(
            f'<tr>'
            f'<td class="wrap">'
            f'  <div class="mono">{fname}</div>'
            f'  <div class="muted">{path}</div>'
            f'</td>'
            f'<td class="nowrap">{status_chip(status)}</td>'
            f'<td data-val="{orig_val}" class="muted nowrap">{orig_disp}</td>'
            f'<td data-val="{conv_val}" class="muted nowrap">{conv_disp}</td>'
            f'<td data-val="{sav_val}" class="nowrap" style="color:{sav_color}">{sav_disp}</td>'
            f'<td class="wrap">{detail}</td>'
            f'<td class="muted nowrap">{vpol} / {apol}</td>'
            f'<td data-val="{when_val}" class="muted nowrap">{when}</td>'
            f'</tr>'
        )
    return _filter_bar("Filter by filename, status, path…") + \
           f'<div class="tbl-wrap"><table><thead><tr>{heads}</tr></thead>' \
           f'<tbody>{"".join(trows)}</tbody></table></div>'


# ── DB query ──────────────────────────────────────────────────────────────────

def get_data() -> tuple[sqlite3.Row, list[sqlite3.Row]] | None:
    if not os.path.exists(DB_PATH):
        return None
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        summary = conn.execute(
            """
            SELECT
                COUNT(*)                                                       AS total,
                SUM(CASE WHEN status='completed'    THEN 1 ELSE 0 END)        AS completed,
                SUM(CASE WHEN status='in_progress'  THEN 1 ELSE 0 END)        AS in_progress,
                SUM(CASE WHEN status='retry_wait'   THEN 1 ELSE 0 END)        AS retry_wait,
                SUM(CASE WHEN status='pending'      THEN 1 ELSE 0 END)        AS pending,
                SUM(CASE WHEN status LIKE 'skipped%' THEN 1 ELSE 0 END)       AS skipped,
                SUM(CASE WHEN status='failed'       THEN 1 ELSE 0 END)        AS failed,
                SUM(file_size_original)                                        AS orig_bytes,
                SUM(file_size_converted)                                       AS conv_bytes,
                AVG(CASE WHEN status='in_progress' THEN conversion_percent END) AS avg_progress
            FROM conversions
            """
        ).fetchone()
        records = conn.execute(
            """
            SELECT
                source_path, dest_path, status,
                file_size_original, file_size_converted,
                end_time, start_time, conversion_percent,
                eta_seconds, current_bitrate, status_detail,
                selected_video_policy, selected_audio_policy,
                retry_count, max_retries, created_at,
                COALESCE(last_progress_update, end_time, start_time, created_at) AS sort_time
            FROM conversions
            ORDER BY sort_time DESC
            """
        ).fetchall()
    return summary, records


# ── HTML generation ───────────────────────────────────────────────────────────

def generate_html() -> None:
    dir_part = os.path.dirname(HTML_PATH)
    if dir_part:
        os.makedirs(dir_part, exist_ok=True)

    data = get_data()
    if not data:
        with open(HTML_PATH, "w", encoding="utf-8") as fh:
            fh.write("<html><body><h1>No data yet</h1></body></html>")
        return

    summary, all_records = data

    # ── split records into the three sections ──────────────────────────
    active:  list = []
    pending: list = []
    history: list = []

    for r in all_records:
        s = r["status"]
        if s == STATUS_IN_PROGRESS:
            active.append(r)
        elif s in (STATUS_PENDING, STATUS_RETRY_WAIT):
            pending.append(r)
        else:
            history.append(r)

    # ── stats ──────────────────────────────────────────────────────────
    orig  = summary["orig_bytes"]  or 0
    conv  = summary["conv_bytes"]  or 0
    saved = orig - conv
    eff   = (saved / orig * 100) if orig > 0 else 0.0
    avg_p = summary["avg_progress"] or 0.0
    now   = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    stat_cards = [
        ("Space Saved",     fmt_size(saved)[0],                  "#52c26d"),
        ("Efficiency",      f"{eff:.1f}%",                       "#d9961d"),
        ("Completed",       str(summary["completed"]  or 0),     "#52c26d"),
        ("Active",          str(summary["in_progress"] or 0),    "#47a6ff"),
        ("Active Progress", f"{avg_p:.1f}%",                     "#47a6ff"),
        ("Pending",         str(summary["pending"]    or 0),     "#9aa4bf"),
        ("Retry Queue",     str(summary["retry_wait"] or 0),     "#ffb347"),
        ("Failed",          str(summary["failed"]     or 0),     "#ff6b6b"),
        ("Skipped",         str(summary["skipped"]    or 0),     "#b8a0ff"),
    ]
    cards_html = "\n".join(
        f'<div class="stat-card">'
        f'<div class="stat-lbl">{lbl}</div>'
        f'<div class="stat-val" style="color:{clr}">{val}</div>'
        f'</div>'
        for lbl, val, clr in stat_cards
    )

    sections_html = (
        _section(
            "Active Conversion", "#47a6ff",
            len(active), open_=True,
            body_html=render_active(active),
        )
        + _section(
            "Pending Queue", "#ffb347",
            len(pending), open_=True,
            body_html=render_pending_queue(pending),
        )
        + _section(
            "History", "#52c26d",
            len(history), open_=False,
            body_html=render_history(history),
        )
    )

    html = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        "<title>Plex HEVC Conversion Dashboard</title>\n"
        '<meta http-equiv="refresh" content="15">\n'
        f"<style>{CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        "<h1>Plex HEVC Transcode Dashboard</h1>\n"
        f'<p class="subtitle">Last updated: {now}'
        " &nbsp;·&nbsp; auto-refreshes every 15&thinsp;s</p>\n"
        f'<div class="stats-grid">{cards_html}</div>\n'
        + sections_html
        + f"<script>{JS}</script>\n"
        "</body>\n"
        "</html>\n"
    )

    with open(HTML_PATH, "w", encoding="utf-8") as fh:
        fh.write(html)


if __name__ == "__main__":
    generate_html()
