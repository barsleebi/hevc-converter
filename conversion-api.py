#!/usr/bin/env python3
"""HTTP API for conversion stats and validated quality settings."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from copy import deepcopy
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

DEFAULT_DB_PATH = os.environ.get("CONVERTER_DB_PATH", "/data/conversion.db")
DEFAULT_SETTINGS_PATH = os.environ.get(
    "CONVERTER_SETTINGS_PATH",
    "/data/conversion-settings.json",
)
DEFAULT_HOST = os.environ.get("CONVERTER_API_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("CONVERTER_API_PORT", "8787"))
MAX_LIMIT = 200
MAX_BODY_BYTES = 1_048_576  # 1 MB

_DASHBOARD_HTML = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HEVC Converter</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Segoe UI',system-ui,sans-serif;background:#0d1117;color:#e6edf3;padding:20px 24px;min-height:100vh}
.hdr{display:flex;align-items:center;justify-content:space-between;margin-bottom:24px;padding-bottom:16px;border-bottom:1px solid #21262d}
.hdr h1{font-size:1.2rem;font-weight:700;display:flex;align-items:center;gap:10px}
.dot{width:9px;height:9px;border-radius:50%;background:#3fb950;display:inline-block;flex-shrink:0;animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
.ts{font-size:.72rem;color:#8b949e}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:12px;margin-bottom:28px}
.card{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:16px 14px}
.cv{font-size:1.6rem;font-weight:700;color:#fff;line-height:1.1;margin-bottom:4px}
.cl{font-size:.68rem;color:#8b949e;text-transform:uppercase;letter-spacing:.08em}
.green .cv{color:#3fb950}.blue .cv{color:#58a6ff}.orange .cv{color:#d29922}.red .cv{color:#f85149}
.sec{margin-bottom:20px;border:1px solid #21262d;border-radius:8px;overflow:hidden}
.sec-hdr{display:flex;align-items:center;justify-content:space-between;padding:10px 14px;background:#161b22;cursor:pointer;user-select:none}
.sec-hdr:hover{background:#1c2128}
.sec-title{font-size:.72rem;font-weight:600;color:#8b949e;text-transform:uppercase;letter-spacing:.1em;display:flex;align-items:center;gap:8px}
.sec-arrow{color:#8b949e;font-size:.7rem;transition:transform .15s}
.sec-body{display:none}
.sec-body.open{display:block}
.cnt{display:inline-block;padding:1px 7px;border-radius:999px;font-size:.68rem;background:#21262d;color:#8b949e}
.filter-bar{display:flex;align-items:center;gap:8px;padding:8px 12px;background:#0d1117;border-bottom:1px solid #21262d}
.filter-inp{background:#21262d;border:1px solid #30363d;color:#e6edf3;font-size:.8rem;padding:5px 10px;border-radius:6px;outline:none;flex:1;max-width:320px}
.filter-inp:focus{border-color:#388bfd}
.filter-cnt{font-size:.72rem;color:#8b949e;min-width:80px}
.filter-clear{font-size:.72rem;color:#58a6ff;cursor:pointer;background:none;border:none;padding:2px 4px}
.twrap{overflow-x:auto}
table{width:100%;border-collapse:collapse}
th{background:#21262d;color:#8b949e;font-size:.68rem;text-transform:uppercase;letter-spacing:.06em;padding:9px 12px;text-align:left;white-space:nowrap;cursor:pointer;user-select:none}
th::after{content:' ⇅';opacity:.35;font-size:.65rem}
th.asc{color:#58a6ff}th.asc::after{content:' ▲';opacity:1}
th.desc{color:#58a6ff}th.desc::after{content:' ▼';opacity:1}
td{padding:9px 12px;border-top:1px solid #21262d;font-size:.82rem;vertical-align:middle}
tr:hover>td{background:#1c2128}
tr.hidden{display:none}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:.67rem;font-weight:600;line-height:1.5}
.bc{background:#0d1f0d;color:#3fb950;border:1px solid #238636}
.bf{background:#1f0d0d;color:#f85149;border:1px solid #da3633}
.bs{background:#161b22;color:#8b949e;border:1px solid #30363d}
.br{background:#1f1a0d;color:#d29922;border:1px solid #9e6a03}
.bi{background:#0d1721;color:#58a6ff;border:1px solid #1f6feb}
.bgpu{background:#0d1f1f;color:#3ddbd9;border:1px solid #1a7f7e}
.bcpu{background:#1a1429;color:#c084fc;border:1px solid #7c3aed}
.sp{color:#3fb950;font-weight:600}.sn{color:#f85149}
.mu{color:#8b949e;font-size:.75rem}
.jcard{background:#0d1117;border-bottom:1px solid #21262d;padding:14px 16px}
.jcard:last-child{border-bottom:none}
.jname{font-weight:600;font-size:.88rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:#e6edf3}
.jmeta{font-size:.75rem;color:#8b949e;margin:6px 0 10px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.pwrap{display:flex;align-items:center;gap:10px}
.pbar{flex:1;height:5px;background:#21262d;border-radius:999px;overflow:hidden}
.pfill{height:100%;background:linear-gradient(90deg,#1f6feb,#3fb950);border-radius:999px;transition:width .5s ease}
.ppct{font-size:.8rem;font-weight:700;color:#58a6ff;min-width:40px;text-align:right}
.empty{padding:28px;text-align:center;color:#8b949e;font-size:.82rem}
</style>
</head>
<body>
<div class="hdr">
  <h1><span class="dot" id="dot"></span>&nbsp;HEVC Converter</h1>
  <span class="ts" id="ts">Connecting...</span>
</div>
<div class="cards" id="cards"></div>

<div class="sec">
  <div class="sec-hdr" onclick="toggleSec('sec-active')">
    <div class="sec-title">&#9654; Active Conversion <span class="cnt" id="cnt-active">0</span></div>
    <span class="sec-arrow" id="arr-active">&#9654;</span>
  </div>
  <div class="sec-body open" id="sec-active">
    <div id="active-inner"><div class="empty">No active conversions</div></div>
  </div>
</div>

<div class="sec">
  <div class="sec-hdr" onclick="toggleSec('sec-pending')">
    <div class="sec-title">&#8987; Pending Queue <span class="cnt" id="cnt-pending">0</span></div>
    <span class="sec-arrow" id="arr-pending">&#9654;</span>
  </div>
  <div class="sec-body open" id="sec-pending">
    <div class="filter-bar">
      <input class="filter-inp" id="fi-pending" placeholder="Filter files…" oninput="applyFilter('pending-tbl','fi-pending','fc-pending')">
      <span class="filter-cnt" id="fc-pending"></span>
      <button class="filter-clear" onclick="clearFilter('pending-tbl','fi-pending','fc-pending')">&#10005; Clear</button>
    </div>
    <div class="twrap"><table id="pending-tbl">
      <thead><tr>
        <th onclick="sortTbl('pending-tbl',0)">File</th>
        <th onclick="sortTbl('pending-tbl',1)">Directory</th>
        <th onclick="sortTbl('pending-tbl',2)">Status</th>
        <th onclick="sortTbl('pending-tbl',3)" data-num>Retries</th>
        <th onclick="sortTbl('pending-tbl',4)">Last Error</th>
        <th onclick="sortTbl('pending-tbl',5)">Updated</th>
      </tr></thead>
      <tbody id="pending-tbody"><tr><td colspan="6" class="empty">Queue is empty</td></tr></tbody>
    </table></div>
  </div>
</div>

<div class="sec">
  <div class="sec-hdr" onclick="toggleSec('sec-history')">
    <div class="sec-title">&#10003; History <span class="cnt" id="cnt-history">0</span></div>
    <span class="sec-arrow" id="arr-history">&#9654;</span>
  </div>
  <div class="sec-body open" id="sec-history">
    <div class="filter-bar">
      <input class="filter-inp" id="fi-history" placeholder="Filter files…" oninput="applyFilter('history-tbl','fi-history','fc-history')">
      <span class="filter-cnt" id="fc-history"></span>
      <button class="filter-clear" onclick="clearFilter('history-tbl','fi-history','fc-history')">&#10005; Clear</button>
    </div>
    <div class="twrap"><table id="history-tbl">
      <thead><tr>
        <th onclick="sortTbl('history-tbl',0)">File</th>
        <th onclick="sortTbl('history-tbl',1)">Status</th>
        <th onclick="sortTbl('history-tbl',2)" data-num>Original</th>
        <th onclick="sortTbl('history-tbl',3)" data-num>HEVC</th>
        <th onclick="sortTbl('history-tbl',4)" data-num>Savings %</th>
        <th onclick="sortTbl('history-tbl',5)">Details</th>
        <th onclick="sortTbl('history-tbl',6)">Policy</th>
        <th onclick="sortTbl('history-tbl',7)">When</th>
      </tr></thead>
      <tbody id="history-tbody"><tr><td colspan="8" class="empty">No history yet</td></tr></tbody>
    </table></div>
  </div>
</div>

<script>
var _esc=function(s){var d=document.createElement('div');d.textContent=s;return d.innerHTML};
function fs(b){if(!b)return'-';b=+b;if(b<1024)return b+'\\u00a0B';if(b<1048576)return(b/1024).toFixed(1)+'\\u00a0KB';if(b<1073741824)return(b/1048576).toFixed(1)+'\\u00a0MB';return(b/1073741824).toFixed(2)+'\\u00a0GB'}
function fe(s){if(s==null||s==='')return'-';var t=Math.max(0,+s),h=Math.floor(t/3600),m=Math.floor(t%3600/60),sc=t%60;return h?h+':'+p2(m)+':'+p2(sc):p2(m)+':'+p2(sc)}
function p2(n){return String(n).padStart(2,'0')}
function fd(s){if(!s)return'-';return new Date(s.endsWith('Z')?s:s+'Z').toLocaleString()}
function bn(s){return s?s.replace(/.*[\\\\/]/,''):'-'}
function dn(s){if(!s)return'-';var p=s.replace(/[^\\\\/]+$/,'');return p.replace(/[\\\\/]$/,'')||s}
function badge(st){
  if(st==='completed')return'<span class="badge bc">done</span>';
  if(st==='failed')return'<span class="badge bf">failed</span>';
  if(st==='retry_wait')return'<span class="badge br">retry</span>';
  if(st==='in_progress')return'<span class="badge bi">active</span>';
  if(st==='pending')return'<span class="badge bs">pending</span>';
  if(st.startsWith('skipped'))return'<span class="badge bs">'+_esc(st.replace('skipped_','').replace(/_/g,' '))+'</span>';
  return'<span class="badge bs">'+_esc(st)+'</span>';
}
function encBadge(enc){
  if(!enc)return'';
  if(enc==='cpu')return'<span class="badge bcpu">CPU</span>';
  if(['vaapi','nvenc','qsv','amf','videotoolbox'].indexOf(enc)>=0)return'<span class="badge bgpu">GPU\\u00a0'+_esc(enc.toUpperCase())+'</span>';
  return'<span class="badge bs">'+_esc(enc)+'</span>';
}
function card(v,l,c){return'<div class="card '+(c||'')+'"><div class="cv">'+v+'</div><div class="cl">'+_esc(l)+'</div></div>'}
var _secOpen={};
function toggleSec(id){
  var b=document.getElementById(id);
  var key=id.replace('sec-','');
  var open=b.classList.toggle('open');
  _secOpen[key]=open;
  var arr=document.getElementById('arr-'+key);
  if(arr)arr.style.transform=open?'rotate(90deg)':'';
}
var _sortState={};
function sortTbl(tblId,col){
  var tbl=document.getElementById(tblId);
  var ths=tbl.querySelectorAll('thead th');
  var cur=_sortState[tblId]||{col:-1,dir:0};
  var dir=(cur.col===col)?(cur.dir%2)+1:1;
  _sortState[tblId]={col:col,dir:dir};
  ths.forEach(function(th,i){th.classList.remove('asc','desc');if(i===col)th.classList.add(dir===1?'asc':'desc')});
  var tbody=tbl.querySelector('tbody');
  var rows=Array.from(tbody.querySelectorAll('tr:not(.empty-row)'));
  var isNum=ths[col]&&ths[col].hasAttribute('data-num');
  rows.sort(function(a,b){
    var ac=a.cells[col],bc=b.cells[col];
    var av=ac?(ac.getAttribute('data-val')||ac.textContent.trim()):'';
    var bv=bc?(bc.getAttribute('data-val')||bc.textContent.trim()):'';
    var r=isNum?(parseFloat(av)||0)-(parseFloat(bv)||0):av.localeCompare(bv,undefined,{numeric:true,sensitivity:'base'});
    return dir===2?-r:r;
  });
  rows.forEach(function(r){tbody.appendChild(r)});
}
function applyFilter(tblId,inputId,cntId){
  var q=(document.getElementById(inputId).value||'').toLowerCase();
  var rows=document.getElementById(tblId).querySelectorAll('tbody tr:not(.empty-row)');
  var n=0;
  rows.forEach(function(r){var m=!q||r.textContent.toLowerCase().indexOf(q)>=0;r.classList.toggle('hidden',!m);if(m)n++});
  var c=document.getElementById(cntId);
  if(c)c.textContent=q?(n+' match'+(n===1?'':'es')):'';
}
function clearFilter(tblId,inputId,cntId){document.getElementById(inputId).value='';applyFilter(tblId,inputId,cntId)}
async function refresh(){
  try{
    var rs=await Promise.all([fetch('/api/stats?limit=200'),fetch('/api/jobs?limit=2000')]);
    if(!rs[0].ok||!rs[1].ok)throw new Error('API error');
    var s=(await rs[0].json()).summary||{},jobs=(await rs[1].json()).jobs||[];
    var active=jobs.filter(function(j){return j.status==='in_progress'});
    var pend=jobs.filter(function(j){return j.status==='pending'||j.status==='retry_wait'});
    var hist=jobs.filter(function(j){return j.status!=='in_progress'&&j.status!=='pending'&&j.status!=='retry_wait'});
    upCards(s,pend.length);upActive(active);upPending(pend);upHist(hist);
    document.getElementById('dot').style.background='#3fb950';
    document.getElementById('ts').textContent='Updated '+new Date().toLocaleTimeString();
  }catch(e){
    document.getElementById('dot').style.background='#f85149';
    document.getElementById('ts').textContent='Error \\u2014 retrying...';
  }
}
function upCards(s,pc){
  var orig=+(s.orig_bytes||0),conv=+(s.conv_bytes||0),saved=orig-conv;
  var eff=orig>0?((saved/orig)*100).toFixed(1)+'%':'\\u2014';
  document.getElementById('cards').innerHTML=
    card(fs(saved),'Space Saved','green')+card(eff,'Efficiency','green')+
    card(s.total||0,'Total Files','')+card(s.completed||0,'Completed','green')+
    card(s.in_progress||0,'Active','blue')+card(pc,'Pending','orange')+
    card(s.retry_wait||0,'Retry','orange')+card(s.failed||0,'Failed','red');
}
function upActive(a){
  document.getElementById('cnt-active').textContent=a.length;
  var el=document.getElementById('active-inner');
  if(!a.length){el.innerHTML='<div class="empty">No active conversions</div>';return}
  el.innerHTML=a.map(function(j){
    var pct=Math.min(99.9,Math.max(0,+(j.conversion_percent||0)));
    var parts=[];
    if(j.fps)parts.push((+j.fps).toFixed(1)+' fps');
    if(j.current_bitrate)parts.push(_esc(j.current_bitrate));
    if(j.eta_seconds!=null)parts.push('ETA '+fe(j.eta_seconds));
    if(j.selected_video_policy)parts.push(_esc(j.selected_video_policy));
    return'<div class="jcard">'+
      '<div style="display:flex;align-items:center;gap:8px;margin-bottom:4px">'+
        '<div class="jname" style="flex:1;min-width:0">'+_esc(bn(j.source_path))+'</div>'+
        encBadge(j.encoder_name||'')+
      '</div>'+
      '<div class="jmeta">'+parts.join(' \\u2022 ')+'</div>'+
      '<div class="pwrap">'+
        '<div class="pbar"><div class="pfill" style="width:'+pct.toFixed(1)+'%"></div></div>'+
        '<div class="ppct">'+pct.toFixed(1)+'%</div>'+
      '</div></div>';
  }).join('');
}
function upPending(p){
  document.getElementById('cnt-pending').textContent=p.length;
  var tb=document.getElementById('pending-tbody');
  if(!p.length){tb.innerHTML='<tr class="empty-row"><td colspan="6" class="empty">Queue is empty</td></tr>';return}
  tb.innerHTML=p.map(function(j){
    return'<tr>'+
      '<td>'+_esc(bn(j.source_path))+'</td>'+
      '<td class="mu">'+_esc(dn(j.source_path))+'</td>'+
      '<td>'+badge(j.status)+'</td>'+
      '<td data-val="'+(j.retry_count||0)+'">'+(j.retry_count||0)+'</td>'+
      '<td class="mu" style="max-width:260px;word-break:break-word">'+(j.status_detail?_esc(j.status_detail):'-')+'</td>'+
      '<td class="mu">'+fd(j.updated_at)+'</td>'+
      '</tr>';
  }).join('');
  var fi=document.getElementById('fi-pending');if(fi&&fi.value)applyFilter('pending-tbl','fi-pending','fc-pending');
}
function upHist(h){
  document.getElementById('cnt-history').textContent=h.length;
  var tb=document.getElementById('history-tbody');
  if(!h.length){tb.innerHTML='<tr class="empty-row"><td colspan="8" class="empty">No history yet</td></tr>';return}
  tb.innerHTML=h.map(function(j){
    var orig=j.file_size_original||0,conv=j.file_size_converted||0;
    var savPct='-',savCls='',savVal=0;
    if(orig&&conv){savVal=(orig-conv)/orig*100;savPct=savVal.toFixed(1)+'%';savCls=savVal>0?'sp':'sn'}
    var det=j.status_detail||'';
    var detStyle='';
    if(det){if(j.status.startsWith('skipped'))detStyle=' style="color:#c084fc"';else if(j.status==='failed')detStyle=' style="color:#f85149"'}
    return'<tr>'+
      '<td>'+_esc(bn(j.source_path))+'</td>'+
      '<td>'+badge(j.status)+'</td>'+
      '<td data-val="'+orig+'">'+fs(orig)+'</td>'+
      '<td data-val="'+conv+'">'+fs(conv)+'</td>'+
      '<td data-val="'+savVal+'" class="'+savCls+'">'+savPct+'</td>'+
      '<td class="mu" style="max-width:220px;word-break:break-word"'+detStyle+'>'+(det?_esc(det):'-')+'</td>'+
      '<td class="mu">'+(j.selected_video_policy?_esc(j.selected_video_policy):'-')+'</td>'+
      '<td class="mu">'+fd(j.end_time)+'</td>'+
      '</tr>';
  }).join('');
  var fi=document.getElementById('fi-history');if(fi&&fi.value)applyFilter('history-tbl','fi-history','fc-history');
}
// init: open all sections
['active','pending','history'].forEach(function(k){
  var arr=document.getElementById('arr-'+k);if(arr)arr.style.transform='rotate(90deg)';
});
refresh();setInterval(refresh,3000);
</script>
</body>
</html>
"""

ALLOWED_QUALITY_PROFILES = {"balanced", "quality", "throughput"}
ALLOWED_HDR_MODES = {"preserve", "disable"}
VIDEO_PRESET_DEFAULTS: dict[str, dict[str, Any]] = {
    "originalHEVC": {
        "preset_name": "originalHEVC",
        "scaling_mode": "original",
        "target_height": None,
        "quality_profile": "balanced",
        "hevc_quality": 25,
        "hdr_mode": "preserve",
    },
    "downscale1080p": {
        "preset_name": "downscale1080p",
        "scaling_mode": "downscale",
        "target_height": 1080,
        "quality_profile": "balanced",
        "hevc_quality": 28,
        "hdr_mode": "preserve",
    },
    "upscale4k": {
        "preset_name": "upscale4k",
        "scaling_mode": "upscale",
        "target_height": 2160,
        "quality_profile": "balanced",
        "hevc_quality": 23,
        "hdr_mode": "preserve",
    },
}
VIDEO_POLICY_EDITABLE_FIELDS = {"quality_profile", "hevc_quality", "hdr_mode"}

AUDIO_PRESET_DEFAULTS: dict[str, dict[str, Any]] = {
    "passthrough": {
        "preset_name": "passthrough",
        "mode": "passthrough",
        "preferred_codec": "copy",
        "keep_original_if_compatible": True,
    },
    "5.1": {
        "preset_name": "5.1",
        "mode": "normalize_5_1",
        "preferred_codec": "aac",
        "keep_original_if_compatible": False,
    },
    "7.1": {
        "preset_name": "7.1",
        "mode": "normalize_7_1",
        "preferred_codec": "aac",
        "keep_original_if_compatible": False,
    },
}
AUDIO_POLICY_EDITABLE_FIELDS = {"keep_original_if_compatible"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_settings() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": utc_now(),
        "active_defaults": {
            "video_preset": "originalHEVC",
            "audio_preset": "passthrough",
        },
        "video_policies": deepcopy(VIDEO_PRESET_DEFAULTS),
        "audio_policies": deepcopy(AUDIO_PRESET_DEFAULTS),
        "audio_normalization": {
            "codec": "aac",
            "fallback_bitrate_stereo_kbps": 128,
            "fallback_bitrate_multichannel_kbps": 256,
        },
        "source_directories": [],
    }


def schema_payload() -> dict[str, Any]:
    return {
        "version": 1,
        "video_presets": list(VIDEO_PRESET_DEFAULTS.keys()),
        "audio_presets": list(AUDIO_PRESET_DEFAULTS.keys()),
        "video_policy_editable_fields": {
            "quality_profile": sorted(ALLOWED_QUALITY_PROFILES),
            "hevc_quality": {"min": 1, "max": 51, "note": "Quality scale (CQP/CRF/CQ depending on encoder); lower = higher quality / larger file"},
            "hdr_mode": sorted(ALLOWED_HDR_MODES),
        },
        "audio_policy_editable_fields": {
            "keep_original_if_compatible": "boolean",
        },
        "audio_normalization_editable_fields": {
            "fallback_bitrate_stereo_kbps": {"min": 32, "max": 320},
            "fallback_bitrate_multichannel_kbps": {"min": 64, "max": 640},
        },
    }


def parse_limit(query: dict[str, list[str]], default: int = 50) -> int:
    raw_limit = query.get("limit", [str(default)])[0]
    try:
        return max(1, min(int(raw_limit), MAX_LIMIT))
    except ValueError:
        return default


class SettingsStore:
    def __init__(self, settings_path: str):
        self.settings_path = Path(settings_path)
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> dict[str, Any]:
        if not self.settings_path.exists():
            settings = default_settings()
            self.save(settings)
            return settings

        raw_text = self.settings_path.read_text(encoding="utf-8")
        loaded = json.loads(raw_text)
        return self._normalize(loaded)

    def save(self, settings: dict[str, Any]) -> dict[str, Any]:
        normalized = self._normalize(settings)
        normalized["updated_at"] = utc_now()
        temp_path = self.settings_path.with_suffix(f"{self.settings_path.suffix}.tmp")
        temp_path.write_text(json.dumps(normalized, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temp_path, self.settings_path)
        return normalized

    def update_defaults(self, payload: dict[str, Any]) -> dict[str, Any]:
        settings = self.load()
        defaults = dict(settings["active_defaults"])
        defaults.update(payload)
        self._validate_defaults(defaults)
        settings["active_defaults"] = defaults
        return self.save(settings)

    def update_video_policy(self, preset_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        settings = self.load()
        policies = dict(settings["video_policies"])
        policies[preset_name] = self._validate_video_policy(preset_name, payload, existing=policies.get(preset_name))
        settings["video_policies"] = policies
        return self.save(settings)

    def update_audio_policy(self, preset_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        settings = self.load()
        policies = dict(settings["audio_policies"])
        policies[preset_name] = self._validate_audio_policy(preset_name, payload, existing=policies.get(preset_name))
        settings["audio_policies"] = policies
        return self.save(settings)

    def update_audio_normalization(self, payload: dict[str, Any]) -> dict[str, Any]:
        settings = self.load()
        audio_normalization = dict(settings["audio_normalization"])
        audio_normalization.update(payload)
        settings["audio_normalization"] = self._validate_audio_normalization(audio_normalization)
        return self.save(settings)

    def update_sources(self, entries: Any) -> dict[str, Any]:
        settings = self.load()
        settings["source_directories"] = self._validate_source_directories(entries)
        return self.save(settings)

    def _normalize(self, loaded: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(loaded, dict):
            raise ValueError("Settings payload must be a JSON object")

        allowed_top_level = {
            "version",
            "updated_at",
            "active_defaults",
            "video_policies",
            "audio_policies",
            "audio_normalization",
            "source_directories",
        }
        unknown_keys = set(loaded) - allowed_top_level
        if unknown_keys:
            raise ValueError(f"Unknown top-level settings keys: {sorted(unknown_keys)}")

        normalized = default_settings()
        normalized["version"] = int(loaded.get("version", normalized["version"]))
        normalized["updated_at"] = str(loaded.get("updated_at", normalized["updated_at"]))
        normalized["active_defaults"] = self._validate_defaults(
            dict(normalized["active_defaults"]) | dict(loaded.get("active_defaults", {}))
        )

        video_payload = loaded.get("video_policies", {})
        if not isinstance(video_payload, dict):
            raise ValueError("video_policies must be an object")
        normalized["video_policies"] = {
            preset_name: self._validate_video_policy(preset_name, video_payload.get(preset_name, {}))
            for preset_name in VIDEO_PRESET_DEFAULTS
        }

        audio_payload = loaded.get("audio_policies", {})
        if not isinstance(audio_payload, dict):
            raise ValueError("audio_policies must be an object")
        normalized["audio_policies"] = {
            preset_name: self._validate_audio_policy(preset_name, audio_payload.get(preset_name, {}))
            for preset_name in AUDIO_PRESET_DEFAULTS
        }

        normalized["audio_normalization"] = self._validate_audio_normalization(
            dict(normalized["audio_normalization"]) | dict(loaded.get("audio_normalization", {}))
        )
        normalized["source_directories"] = self._validate_source_directories(
            loaded.get("source_directories", [])
        )
        return normalized

    @staticmethod
    def _validate_source_directories(entries: Any) -> list[dict[str, str]]:
        if not isinstance(entries, list):
            raise ValueError("source_directories must be an array")
        validated: list[dict[str, str]] = []
        for i, entry in enumerate(entries):
            if not isinstance(entry, dict):
                raise ValueError(f"source_directories[{i}] must be an object")
            source = str(entry.get("source", "")).strip()
            if not source:
                raise ValueError(f"source_directories[{i}].source is required and must be non-empty")
            item: dict[str, str] = {"source": source}
            target = str(entry.get("target", "")).strip()
            if target:
                item["target"] = target
            archive = str(entry.get("archive", "")).strip()
            if archive:
                item["archive"] = archive
            validated.append(item)
        return validated

    def _validate_defaults(self, defaults: dict[str, Any]) -> dict[str, str]:
        allowed_keys = {"video_preset", "audio_preset"}
        unknown_keys = set(defaults) - allowed_keys
        if unknown_keys:
            raise ValueError(f"Unknown active_defaults keys: {sorted(unknown_keys)}")

        video_preset = str(defaults.get("video_preset", "originalHEVC"))
        audio_preset = str(defaults.get("audio_preset", "passthrough"))
        if video_preset not in VIDEO_PRESET_DEFAULTS:
            raise ValueError(f"Unsupported video preset: {video_preset}")
        if audio_preset not in AUDIO_PRESET_DEFAULTS:
            raise ValueError(f"Unsupported audio preset: {audio_preset}")
        return {"video_preset": video_preset, "audio_preset": audio_preset}

    def _validate_video_policy(
        self,
        preset_name: str,
        payload: dict[str, Any],
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if preset_name not in VIDEO_PRESET_DEFAULTS:
            raise ValueError(f"Unsupported video preset: {preset_name}")
        if not isinstance(payload, dict):
            raise ValueError("Video policy payload must be an object")

        unknown_keys = set(payload) - VIDEO_POLICY_EDITABLE_FIELDS - {"preset_name", "scaling_mode", "target_height"}
        if unknown_keys:
            raise ValueError(f"Unknown video policy keys for {preset_name}: {sorted(unknown_keys)}")

        policy = deepcopy(VIDEO_PRESET_DEFAULTS[preset_name])
        if existing:
            policy.update({key: value for key, value in existing.items() if key in VIDEO_POLICY_EDITABLE_FIELDS})
        policy.update({key: value for key, value in payload.items() if key in VIDEO_POLICY_EDITABLE_FIELDS})

        quality_profile = str(policy["quality_profile"])
        if quality_profile not in ALLOWED_QUALITY_PROFILES:
            raise ValueError(f"Unsupported quality_profile: {quality_profile}")
        hdr_mode = str(policy["hdr_mode"])
        if hdr_mode not in ALLOWED_HDR_MODES:
            raise ValueError(f"Unsupported hdr_mode: {hdr_mode}")
        hevc_quality = int(policy["hevc_quality"])
        if not 1 <= hevc_quality <= 51:
            raise ValueError("hevc_quality must be between 1 and 51 (lower = higher quality / larger file)")

        policy["quality_profile"] = quality_profile
        policy["hdr_mode"] = hdr_mode
        policy["hevc_quality"] = hevc_quality
        return policy

    def _validate_audio_policy(
        self,
        preset_name: str,
        payload: dict[str, Any],
        existing: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if preset_name not in AUDIO_PRESET_DEFAULTS:
            raise ValueError(f"Unsupported audio preset: {preset_name}")
        if not isinstance(payload, dict):
            raise ValueError("Audio policy payload must be an object")

        unknown_keys = set(payload) - AUDIO_POLICY_EDITABLE_FIELDS - {"preset_name", "mode", "preferred_codec"}
        if unknown_keys:
            raise ValueError(f"Unknown audio policy keys for {preset_name}: {sorted(unknown_keys)}")

        policy = deepcopy(AUDIO_PRESET_DEFAULTS[preset_name])
        if existing:
            policy.update({key: value for key, value in existing.items() if key in AUDIO_POLICY_EDITABLE_FIELDS})
        policy.update({key: value for key, value in payload.items() if key in AUDIO_POLICY_EDITABLE_FIELDS})
        policy["keep_original_if_compatible"] = bool(policy["keep_original_if_compatible"])
        return policy

    def _validate_audio_normalization(self, payload: dict[str, Any]) -> dict[str, Any]:
        allowed_keys = {
            "codec",
            "fallback_bitrate_stereo_kbps",
            "fallback_bitrate_multichannel_kbps",
        }
        unknown_keys = set(payload) - allowed_keys
        if unknown_keys:
            raise ValueError(f"Unknown audio_normalization keys: {sorted(unknown_keys)}")

        codec = str(payload.get("codec", "aac"))
        if codec != "aac":
            raise ValueError("audio_normalization.codec must be 'aac'")
        stereo = int(payload.get("fallback_bitrate_stereo_kbps", 128))
        multichannel = int(payload.get("fallback_bitrate_multichannel_kbps", 256))
        if not 32 <= stereo <= 320:
            raise ValueError("fallback_bitrate_stereo_kbps must be between 32 and 320")
        if not 64 <= multichannel <= 640:
            raise ValueError("fallback_bitrate_multichannel_kbps must be between 64 and 640")
        return {
            "codec": codec,
            "fallback_bitrate_stereo_kbps": stereo,
            "fallback_bitrate_multichannel_kbps": multichannel,
        }


class ConversionAPI:
    _EXTRA_COLUMNS = {"encoder_name": "TEXT DEFAULT ''"}

    def __init__(self, db_path: str, settings_path: str):
        self.db_path = db_path
        self.settings_store = SettingsStore(settings_path)
        self._ensure_db_columns()

    def _ensure_db_columns(self) -> None:
        if not os.path.exists(self.db_path):
            return
        with sqlite3.connect(self.db_path) as conn:
            existing = {row[1] for row in conn.execute("PRAGMA table_info(conversions)").fetchall()}
            for col, typedef in self._EXTRA_COLUMNS.items():
                if col not in existing:
                    conn.execute(f"ALTER TABLE conversions ADD COLUMN {col} {typedef}")
            conn.commit()

    def get_health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "timestamp": utc_now(),
            "db_path": self.db_path,
            "settings_path": str(self.settings_store.settings_path),
        }

    def get_settings(self) -> dict[str, Any]:
        return self.settings_store.load()

    def get_defaults(self) -> dict[str, Any]:
        return {"active_defaults": self.get_settings()["active_defaults"]}

    def get_video_policy(self, preset_name: str) -> dict[str, Any]:
        settings = self.get_settings()
        if preset_name not in settings["video_policies"]:
            raise ValueError(f"Unsupported video preset: {preset_name}")
        return {"video_policy": settings["video_policies"][preset_name]}

    def get_audio_policy(self, preset_name: str) -> dict[str, Any]:
        settings = self.get_settings()
        if preset_name not in settings["audio_policies"]:
            raise ValueError(f"Unsupported audio preset: {preset_name}")
        return {"audio_policy": settings["audio_policies"][preset_name]}

    def get_audio_normalization(self) -> dict[str, Any]:
        return {"audio_normalization": self.get_settings()["audio_normalization"]}

    def get_sources(self) -> dict[str, Any]:
        return {"source_directories": self.get_settings()["source_directories"]}

    def update_sources(self, payload: Any) -> dict[str, Any]:
        entries = payload if isinstance(payload, list) else payload.get("source_directories", payload)
        return {"source_directories": self.settings_store.update_sources(entries)["source_directories"]}

    def get_stats(self, limit: int) -> dict[str, Any]:
        summary = {
            "total": 0,
            "completed": 0,
            "in_progress": 0,
            "pending": 0,
            "retry_wait": 0,
            "skipped": 0,
            "failed": 0,
            "orig_bytes": 0,
            "conv_bytes": 0,
            "avg_progress": 0,
        }
        recent: list[dict[str, Any]] = []
        if not os.path.exists(self.db_path):
            return {"summary": summary, "recent": recent}

        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            summary_row = conn.execute(
                """
                SELECT
                    COUNT(*) as total,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as completed,
                    SUM(CASE WHEN status = 'in_progress' THEN 1 ELSE 0 END) as in_progress,
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) as pending,
                    SUM(CASE WHEN status = 'retry_wait' THEN 1 ELSE 0 END) as retry_wait,
                    SUM(CASE WHEN status LIKE 'skipped%' THEN 1 ELSE 0 END) as skipped,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed,
                    SUM(file_size_original) as orig_bytes,
                    SUM(file_size_converted) as conv_bytes,
                    AVG(CASE WHEN status = 'in_progress' THEN conversion_percent END) as avg_progress
                FROM conversions
                """
            ).fetchone()
            if summary_row:
                summary = self._row_to_dict(summary_row)

            recent_rows = conn.execute(
                """
                SELECT
                    id,
                    source_path,
                    dest_path,
                    status,
                    file_size_original,
                    file_size_converted,
                    start_time,
                    end_time,
                    conversion_percent,
                    eta_seconds,
                    fps,
                    current_bitrate,
                    status_detail,
                    selected_video_policy,
                    selected_audio_policy,
                    updated_at,
                    last_progress_update
                FROM conversions
                ORDER BY COALESCE(last_progress_update, end_time, start_time, created_at) DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            recent = [self._row_to_dict(row) for row in recent_rows]
        return {"summary": summary, "recent": recent}

    def get_jobs(self, limit: int, status: str | None = None) -> dict[str, Any]:
        recent: list[dict[str, Any]] = []
        if not os.path.exists(self.db_path):
            return {"jobs": recent}
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            if status:
                rows = conn.execute(
                    """
                    SELECT
                        id, source_path, dest_path, status,
                        file_size_original, file_size_converted,
                        start_time, end_time, conversion_percent,
                        eta_seconds, fps, current_bitrate,
                        status_detail, selected_video_policy,
                        selected_audio_policy, encoder_name, updated_at,
                        last_progress_update
                    FROM conversions
                    WHERE status = ?
                    ORDER BY COALESCE(last_progress_update, end_time, start_time, created_at) DESC
                    LIMIT ?
                    """,
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT
                        id, source_path, dest_path, status,
                        file_size_original, file_size_converted,
                        start_time, end_time, conversion_percent,
                        eta_seconds, fps, current_bitrate,
                        status_detail, selected_video_policy,
                        selected_audio_policy, encoder_name, updated_at,
                        last_progress_update
                    FROM conversions
                    ORDER BY COALESCE(last_progress_update, end_time, start_time, created_at) DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            recent = [self._row_to_dict(row) for row in rows]
        return {"jobs": recent}

    def update_defaults(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.settings_store.update_defaults(payload)

    def update_video_policy(self, preset_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.settings_store.update_video_policy(preset_name, payload)

    def update_audio_policy(self, preset_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.settings_store.update_audio_policy(preset_name, payload)

    def update_audio_normalization(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.settings_store.update_audio_normalization(payload)

    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for key in row.keys():
            value = row[key]
            if isinstance(value, datetime):
                payload[key] = value.isoformat()
            else:
                payload[key] = value
        return payload


class RequestHandler(BaseHTTPRequestHandler):
    server_version = "ConversionAPI/1.0"

    @property
    def api(self) -> ConversionAPI:
        return self.server.api  # type: ignore[attr-defined]

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_common_headers(content_type="application/json")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path in ("/", "/dashboard"):
                self._send_html(HTTPStatus.OK, _DASHBOARD_HTML)
                return
            if parsed.path == "/api":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "service": "conversion-api",
                        "dashboard": "/dashboard",
                        "endpoints": [
                            "/api/health",
                            "/api/stats",
                            "/api/jobs",
                            "/api/jobs?status=<status>",
                            "/api/settings",
                            "/api/settings/schema",
                            "/api/settings/defaults",
                            "/api/settings/video/<preset>",
                            "/api/settings/audio/<preset>",
                            "/api/settings/audio-normalization",
                            "/api/sources",
                        ],
                    },
                )
                return
            if parsed.path == "/api/health":
                self._send_json(HTTPStatus.OK, self.api.get_health())
                return
            if parsed.path == "/api/stats":
                self._send_json(HTTPStatus.OK, self.api.get_stats(parse_limit(query)))
                return
            if parsed.path == "/api/jobs":
                status_filter = query.get("status", [None])[0]
                self._send_json(HTTPStatus.OK, self.api.get_jobs(parse_limit(query), status=status_filter))
                return
            if parsed.path == "/api/settings":
                self._send_json(HTTPStatus.OK, self.api.get_settings())
                return
            if parsed.path == "/api/settings/schema":
                self._send_json(HTTPStatus.OK, schema_payload())
                return
            if parsed.path == "/api/settings/defaults":
                self._send_json(HTTPStatus.OK, self.api.get_defaults())
                return
            if parsed.path == "/api/settings/audio-normalization":
                self._send_json(HTTPStatus.OK, self.api.get_audio_normalization())
                return
            if parsed.path.startswith("/api/settings/video/"):
                preset_name = parsed.path.rsplit("/", 1)[-1]
                self._send_json(HTTPStatus.OK, self.api.get_video_policy(preset_name))
                return
            if parsed.path.startswith("/api/settings/audio/"):
                preset_name = parsed.path.rsplit("/", 1)[-1]
                self._send_json(HTTPStatus.OK, self.api.get_audio_policy(preset_name))
                return
            if parsed.path == "/api/sources":
                self._send_json(HTTPStatus.OK, self.api.get_sources())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception:  # pragma: no cover - defensive
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error"})

    def do_PUT(self) -> None:
        self._handle_mutation()

    def do_PATCH(self) -> None:
        self._handle_mutation()

    def log_message(self, format: str, *args: object) -> None:
        print(f"[api] {self.address_string()} {format % args}")

    def _handle_mutation(self) -> None:
        parsed = urlparse(self.path)
        try:
            # /api/sources accepts either a list or {"source_directories": [...]}
            if parsed.path == "/api/sources":
                body = self._read_raw_json()
                entries = body if isinstance(body, list) else body.get("source_directories", body)
                self._send_json(HTTPStatus.OK, self.api.update_sources(entries))
                return

            payload = self._read_json_body()
            if parsed.path == "/api/settings/defaults":
                self._send_json(HTTPStatus.OK, self.api.update_defaults(payload))
                return
            if parsed.path == "/api/settings/audio-normalization":
                self._send_json(HTTPStatus.OK, self.api.update_audio_normalization(payload))
                return
            if parsed.path.startswith("/api/settings/video/"):
                preset_name = parsed.path.rsplit("/", 1)[-1]
                self._send_json(HTTPStatus.OK, self.api.update_video_policy(preset_name, payload))
                return
            if parsed.path.startswith("/api/settings/audio/"):
                preset_name = parsed.path.rsplit("/", 1)[-1]
                self._send_json(HTTPStatus.OK, self.api.update_audio_policy(preset_name, payload))
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except json.JSONDecodeError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON: {exc.msg}"})
        except Exception:  # pragma: no cover - defensive
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal server error"})

    def _read_raw_json(self) -> Any:
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length > MAX_BODY_BYTES:
            raise ValueError(f"Request body too large (max {MAX_BODY_BYTES} bytes)")
        raw_body = self.rfile.read(content_length) if content_length > 0 else b"[]"
        return json.loads(raw_body.decode("utf-8"))

    def _read_json_body(self) -> dict[str, Any]:
        payload = self._read_raw_json()
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object")
        return payload

    def _send_html(self, status: HTTPStatus, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self._send_common_headers(content_type="application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_common_headers(self, content_type: str) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, PUT, PATCH, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Serve the conversion stats and settings API")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Bind host for the HTTP server")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port for the HTTP server")
    parser.add_argument("--db-path", default=DEFAULT_DB_PATH, help="Path to the SQLite database")
    parser.add_argument(
        "--settings-path",
        default=DEFAULT_SETTINGS_PATH,
        help="Path to the managed settings JSON file",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_arguments()
    api = ConversionAPI(db_path=args.db_path, settings_path=args.settings_path)
    api.get_settings()

    server = ThreadingHTTPServer((args.host, args.port), RequestHandler)
    server.api = api  # type: ignore[attr-defined]
    print(f"Conversion API listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())