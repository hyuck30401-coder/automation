import io
import json
import hashlib
import html as html_module
import math
import os
import pickle
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    import numpy as np
except ImportError:
    np = None

from cdf_compare_tool import (
    APP_TITLE,
    CdfCompareApp,
    extract_item_records,
    filter_records_to_last_sample,
    fmt,
    read_table,
)
from stats_core import (
    _UNSET, EPS_REL, FLAG_ALPHA, FLAG_LIMIT, FLAG_MODE, diff_ratio, flag_result, mean_of,
    robust_pre_scale, std_of, threshold_for, zscore,
)


HOST = "127.0.0.1"
PORT = 8765
PORT_END = 8799
DATA_ROOT = os.environ.get("CDFTOOL_DATA_ROOT") or r"D:\000_업무폴더\1000. 업무자동화\Reliability Test Data"
APP_REVISION = "Rev.1.00"
# R-042: 리비전은 "릴리즈 번호"다 — 릴리즈할 때만 올린다. 변경마다 올렸더니 마지막
# 릴리즈(v0.0.30) 이후 배포한 적도 없는 Rev.0.031~0.038 이 생겼다.
# 같은 리비전 안에서 빌드를 구분하는 것은 아래 BUILD_ID 가 맡는다 — R-033 진단이
# 오래 걸린 이유가 "화면만 보고는 어느 빌드인지 알 수 없다" 였다.


def source_fingerprint():
    """지금 돌고 있는 소스 파일 내용의 짧은 해시 (R-055).

    git 해시만 보여주던 때는 커밋하지 않은 수정이 화면에 전혀 드러나지 않았다.
    파일을 고쳐도 화면의 빌드 표시가 그대로라, 예전 프로세스가 아직 떠 있는 것인지
    반영이 안 된 것인지 구분할 수 없었다. 내용 해시는 한 글자만 바뀌어도 달라진다.
    """
    try:
        target = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
        with open(target, "rb") as fh:
            return hashlib.sha1(fh.read()).hexdigest()[:6]
    except Exception:
        return ""


def build_id():
    """개발 실행이면 "git 짧은해시+소스해시", exe(PyInstaller)면 빌드 시각.

    사내 오프라인 환경이라 git 이 없을 수 있고 exe 에는 .git 자체가 없다.
    실패하면 소스/실행 파일의 수정 시각으로 떨어진다 — 어떤 경우에도 예외를 내지 않는다.
    소스 해시를 함께 보이는 이유는 source_fingerprint() 주석 참조 (R-055).
    """
    fingerprint = source_fingerprint()
    if not getattr(sys, "frozen", False):
        try:
            import subprocess
            out = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=os.path.dirname(os.path.abspath(__file__)),
                capture_output=True, text=True, timeout=2,
            )
            text = (out.stdout or "").strip()
            if out.returncode == 0 and text:
                return f"{text}+{fingerprint}" if fingerprint else text
        except Exception:
            pass
    try:
        target = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
        stamp = datetime.fromtimestamp(os.path.getmtime(target)).strftime("%m-%d %H:%M")
        return f"{stamp}+{fingerprint}" if fingerprint else stamp
    except Exception:
        return fingerprint


BUILD_ID = build_id()
# R-026/R-029 실용적 유의성 게이트 — **표시 전용이며 판정에 관여하지 않는다.**
# 판정(Grubbs, §11)은 "통계적으로 튀는가"만 본다. 그래서 능력이 과한 항목(Cp 가 큰 항목)
# 에서는 스펙폭의 1% 도 안 움직인 샘플이 z-score 만 커져 SELECT 가 된다. 이 상수는 그런
# 건들을 화면에서만 접기 위한 임계다 — result 필드도 골든 스냅샷도 바뀌지 않는다(§5-1).
#
# 판정을 만든 축의 "스펙 대비 크기" 가 tau 미만이면 접는다 (R-029):
#     Mea 축(값이 집단에서 튐) → |값 - 표본평균| / 스펙폭
#     Delta 축(변화가 튐)      → |Post - Pre|   / 스펙폭
# Mea 축을 풀어쓰면 |값-평균|/스펙폭 = z·sigma/(UL-LL) = z/(6·Cp) 이므로,
# "크기 > tau" 는 곧 "z > tau·6·Cp" 다 — 즉 이 한 값이 Cp 에 정비례하는 가중 임계를
# 그대로 구현한다. 능력이 과한 항목일수록 자동으로 더 큰 z 를 요구한다.
# R-026 은 Delta 축에만 1% 를 적용한 특수 케이스였고 R-029 가 두 축으로 일반화했다.
try:
    SPEC_GATE_TAU = float(os.environ.get("CDFTOOL_SPEC_GATE_TAU", "0.05"))
except (TypeError, ValueError):
    SPEC_GATE_TAU = 0.05

# ── 분포 형상 기반 Tail 판정 (R-043) ─────────────────────────────────────────
# 기존 Tail 은 "Excessive 도 Slight 도 아닌 나머지"(유닛 단위 fall-through)였다.
# 그래서 한쪽 축만 Grubbs 임계를 넘은 건(AND 조건에서 탈락)이 전부 Tail = Marginal 로
# 접혔다 — 집단에서 값도 이동량도 1위인 유닛이 벤치 검토에서 빠지는 일이 실제로 있었다.
#
# 새 방식은 유닛이 아니라 **그 항목의 분포 형상**을 본다:
#   Core 가 스펙 안에 있고(P95_core < UL), 스펙 근처에 Pass 가 있고,
#   마지막 Pass 와 첫 이탈 사이 Gap 이 작으면 -> Tail (정상 산포 끝이 넘어간 것)
#   Core 자체가 밀렸으면 -> Shift,  떨어져 있으면 -> Separated
#
# 파라미터 근거 (docs/known_data/TAIL_PARAM_SWEEP.md):
#   Gap_Limit = 0.5 x sigma_core 는 실데이터에서 "그 항목 꼬리의 자연 간격"(맨 끝 두 Pass
#   값 사이 간격, 중앙 0.25 sigma_core)의 약 2배다. 정규 분포 이론값(1/(n·phi(z_n)))도
#   n=60~230 구간에서 0.4 sigma 안팎이라 이 값이 적정하다.
#   W 는 1.0 이상에서 결과가 포화한다. 0.5 로 두면 N_min 을 1->2 로만 올려도 Tail 이
#   반토막 나지만 1.0 이상이면 둔감해진다 — 그래서 안정성 때문에 1.0 을 쓴다.
#
# Rev.0.033 부터 기본값이 shape 다 (Eden 님 확정 2026-10-19 — 실데이터로 이상 없음을
# 확인). 판정이 바뀌는 변경이라(CLAUDE.md §5-1) 리비전을 나눠 내보낸다:
#   Rev.0.032 = legacy,  Rev.0.033 = shape. 둘 다 Release 에 올린다.
# 되돌리려면 CDFTOOL_TAIL_MODE=legacy.
def _env_float(name, default):
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


TAIL_SHAPE_MODE = (os.environ.get("CDFTOOL_TAIL_MODE", "shape") or "shape").strip().lower()
TAIL_W_K = _env_float("CDFTOOL_TAIL_W_K", 1.0)        # Near-Spec Zone 폭 = W_K x sigma_core
TAIL_GAP_K = _env_float("CDFTOOL_TAIL_GAP_K", 0.5)    # Gap_Limit = MAX(GAP_K x sigma_core, RES_K x 분해능)
TAIL_RES_K = _env_float("CDFTOOL_TAIL_RES_K", 3.0)
TAIL_N_MIN = int(_env_float("CDFTOOL_TAIL_N_MIN", 1))
# R-061: 형상 판정은 "정상 산포" 를 전제한다. 양자화된 항목(측정 분해능 몇 칸 안에
# 전 유닛이 몰려 있는 것 — IDDQ 처럼 78 유닛에 고유값이 3 개뿐인 경우)은 꼬리라는
# 개념 자체가 성립하지 않으므로 형상 판정에서 뺀다.
#   실측 근거: 전 조건 511 (조건x항목) 중 sigma_core/분해능 이
#   0 (40건) · 1.48 (17건) · 2.97 (11건) 에 몰려 있다가 3.71 에서 1 건으로 끊긴다.
#   MAD 가 분해능의 정수배라 값이 1.4826 x k 로만 나오기 때문이다. 임계 3 은 그
#   빈 구간에 걸치고, 4 로 올려도 1 건만 늘어 둔감하다.
TAIL_QUANT_K = _env_float("CDFTOOL_TAIL_QUANT_K", 3.0)
TAIL_MAD_TO_SIGMA = 1.4826
TAIL_Z95 = 1.6448536269514722
CURRENT_APP = None
# 모드별 항목 캐시: {"pass": {항목명: payload}, "fail": {...}}. 같은 항목이라도 pass 는
# 양품 표본, fail 은 불량 표본을 보므로 모집단이 다르다 — 이름만으로 캐시를 공유하면
# 다른 모드의 결과가 그대로 나간다 (R-017).
CURRENT_ITEMS = {}
CURRENT_PAYLOADS = {}
CURRENT_CACHE_KEYS = {}
CURRENT_ANALYSIS_STATUS = {}
CURRENT_ANALYSIS_RUN_ID = ""
APP_LOCK = threading.Lock()
JOBS = {}
JOB_LOCK = threading.Lock()


HTML = r"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Pre/Post CDF Sigma Compare Tool</title>
  <style>
    :root {
      --bg: #f7f9fc;
      --panel: #ffffff;
      --line: #dce4ee;
      --head: #17427f;
      --head-dark: #0f2f5c;
      --head2: #f8fafc;
      --nav: #06244c;
      --nav2: #041b3b;
      --accent: #02a2b8;
      --text: #071f49;
      --muted: #5b6b81;
      --danger: #d93025;
      --select: #fff0f0;
      --blue: #1f77b4;
      --red: #d62728;
      --green: #2ca02c;
      --purple: #9467bd;
      --acc:#2b5fb8; --acc-d:#17427f; --acc-s:#eaf1fb; --acc-b:#c9dcf4;
      --ink:#1c2534; --ink2:#5b6b81; --ink3:#93a1b3;
      --line:#e5ebf2; --line2:#f0f4f8; --bg:#eff3f8;
      --neg:#c2413a; --pos:#1c7a4b; --warn:#a06a08;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Segoe UI", Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      font-size: 14px;
      min-height: 100vh;
      overflow-y: auto;
    }
    h1 { margin: 0; font-size: 26px; font-weight: 500; letter-spacing: 0; }
    h2, h3 { letter-spacing: 0; }
    main {
      min-height: 100vh;
      padding: 0;
    }
    .layout, .meta-grid, .files, .toolbar, .grid, .panel {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 6px;
    }
    .app-shell {
      display: block;
      min-height: 100vh;
      background: var(--bg);
    }
    .top {
      flex: 0 0 auto;
      display: flex;
      align-items: center;
      height: 58px;
      padding: 0 20px;
      gap: 14px;
      background: var(--panel);
      border-bottom: 1px solid var(--line);
    }
    .ttl { display: flex; flex-direction: column; gap: 1px; flex: 0 0 auto; }
    .ttl b { font-size: 15.5px; font-weight: 800; letter-spacing: -.015em; line-height: 1.15; color: var(--text); }
    .ttl small { font-size: 10.5px; color: var(--muted); letter-spacing: .01em; }
    .vr { width: 1px; height: 24px; background: var(--line); flex: 0 0 auto; }
    .cond {
      display: flex;
      align-items: center;
      gap: 10px;
      height: 36px;
      padding: 0 13px;
      border: 0;
      border-radius: 9px;
      background: transparent;
      white-space: nowrap;
      transition: background .12s;
    }
    .cond:hover { background: var(--bg); }
    .cond .n {
      width: 18px;
      height: 18px;
      border-radius: 5px;
      background: rgba(2,162,184,.14);
      color: var(--head-dark);
      font-size: 10.5px;
      font-weight: 800;
      display: grid;
      place-items: center;
      flex: 0 0 auto;
    }
    .cond .t { font-size: 12.5px; font-weight: 700; color: var(--text); }
    .cond .m {
      font-size: 11.5px;
      color: var(--muted);
      max-width: 380px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .cond .c { display: inline-block; flex: 0 0 auto; font-size: 9px; color: var(--muted); transition: transform .15s ease; }
    #rdaView.condition-collapsed .cond .c { transform: rotate(-90deg); }
    .rt { margin-left: auto; display: flex; align-items: center; gap: 12px; flex: 0 0 auto; }
    .pathtxt {
      font-size: 11.5px;
      color: var(--muted);
      max-width: 320px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .lnk {
      height: 30px;
      padding: 0 12px;
      border: 0;
      border-radius: 8px;
      background: transparent;
      font-size: 11.5px;
      font-weight: 700;
      color: var(--muted);
    }
    .lnk:hover { background: var(--bg); color: var(--text); }
    .lnk:disabled { opacity: .45; cursor: default; }
    .lnk:disabled:hover { background: transparent; }
    .side {
      border-right: 0;
      padding: 0 22px;
      background: linear-gradient(180deg, var(--nav) 0%, var(--nav2) 100%);
      color: #fff;
      display: flex;
      flex-direction: column;
      min-height: 100vh;
    }
    .side-title {
      background: transparent;
      padding: 28px 0 24px;
      color: #fff;
      font-size: 22px;
      line-height: 1.1;
      margin: 0 0 14px;
      border-bottom: 1px solid rgba(255,255,255,.18);
      display: flex;
      align-items: center;
      gap: 14px;
    }
    .side-link {
      width: 100%;
      display: flex;
      align-items: center;
      gap: 10px;
      text-align: left;
      border: 0;
      background: transparent;
      border-radius: 7px;
      padding: 11px 10px;
      margin: 2px 0;
      font-size: 15px;
      font-weight: 600;
      color: rgba(255,255,255,.92);
    }
    .side-link:hover, .side-link.active {
      /* WCAG AA(4.5:1) 미달(사이드바 배경 대비 실측 3.96~4.06) 이라 명도만 낮췄다. 색상 계열은 유지. */
      background: linear-gradient(90deg, rgba(6,145,167,.85), rgba(6,145,167,.35));
      color: #fff;
    }
    .side-exit {
      margin-top: auto;
      border-top: 1px solid rgba(255,255,255,.22);
      padding: 18px 0 26px;
    }
    .exit-button {
      color: #ff6d78;
    }
    .exit-button:hover {
      background: rgba(255,109,120,.12);
      color: #ff9aa2;
    }
    .content {
      padding: 0; min-width: 0; overflow: hidden; height: 100vh;
      display: flex; flex-direction: column;
    }
    .view { display: none; }
    .view.active { display: block; flex: 1 1 auto; min-height: 0; overflow: auto; }
    #rdaView.active {
      display: flex;
      flex-direction: column;
      min-height: 0;
      overflow: hidden;
    }
    #rdaView > .view-header,
    #rdaView > .rda-card {
      flex: 0 0 auto;
    }
    .view-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 22px;
    }
    .view-header .status { color: var(--muted); }
    .view-title { margin: 0; font-size: 32px; font-weight: 800; color: var(--text); }
    .view-subtitle { margin-top: 8px; color: var(--text); font-size: 17px; }
    .path-tools {
      display: flex;
      align-items: center;
      justify-content: flex-end;
      gap: 8px;
      min-width: 0;
    }
    .path-tools .status {
      max-width: 520px;
      min-width: 420px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      border: 1px solid #cfd9e6;
      background: #fff;
      border-radius: 5px;
      padding: 10px 14px;
    }
    .dashboard-band {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      border-bottom: 1px solid var(--line);
      background: #f2f3f5;
    }
    .dashboard-band div {
      min-height: 40px;
      padding: 8px 12px;
      border-right: 1px solid var(--line);
      font-size: 13px;
    }
    .dashboard-band span {
      display: block;
      color: var(--muted);
      font-size: 11px;
      margin-bottom: 2px;
    }
    .rda-card {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 20px;
      margin-bottom: 12px;
      box-shadow: 0 8px 24px rgba(7,31,73,.05);
    }
    .rda-form {
      display: grid;
      /* 조건 7개(Device·Ver·Lot·Purpose·Reliability Items·Read-out·FT Temp.)를
         한 줄에 놓는다. 화면이 좁아지면 아래 미디어쿼리가 2열로 접는다. */
      grid-template-columns: repeat(7, minmax(0, 1fr));
      gap: 18px 20px;
    }
    .field { min-width: 0; }
    .field label {
      display: block;
      color: var(--muted);
      font-size: 12px;
      margin-bottom: 4px;
    }
    .field input, .field select {
      width: 100%;
      min-width: 0;
      border: 1px solid #c8d3dc;
      border-radius: 5px;
      padding: 10px 12px;
      outline: 0;
      background: #fff;
      font: inherit;
    }
    .field select { min-width: 0; }
    .section-title { padding: 6px 2px; font-weight: 500; margin: 6px 0; }
    .files { padding: 10px; display: grid; grid-template-columns: 1fr; gap: 8px 10px; align-items: center; }
    input[type=file], input[type=text] { width: 100%; }
    .toolbar { padding: 14px 20px; display: flex; align-items: center; gap: 28px; margin-bottom: 12px; flex: 0 0 auto; }
    .condition-toggle {
      width: 100%;
      border: 0;
      background: transparent;
      cursor: pointer;
      font: inherit;
      text-align: left;
    }
    .condition-toggle:hover .title-text { color: #0b5ca8; }
    .condition-summary-line {
      flex: 0 1 auto;
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      font-size: 13px;
      font-weight: 600;
      color: var(--muted);
      display: none;
    }
    .condition-toggle-caret {
      flex: 0 0 auto;
      font-size: 14px;
      color: var(--muted);
      transition: transform .15s ease;
    }
    .rda-card.condition-card { margin-bottom: 0; border-bottom-left-radius: 0; border-bottom-right-radius: 0; }
    .toolbar.condition-attached { border-top: 0; border-top-left-radius: 0; border-top-right-radius: 0; box-shadow: none; margin-bottom: 12px; }
    #rdaView.condition-collapsed .condition-toggle-caret { transform: rotate(-90deg); }
    #rdaView.condition-collapsed .condition-card .condition-body,
    #rdaView.condition-collapsed > .toolbar.condition-attached {
      display: none;
    }
    #rdaView.condition-collapsed .condition-card .condition-title {
      border-bottom: 0;
      margin-bottom: 0;
    }
    #rdaView.condition-collapsed .condition-card {
      border-bottom-left-radius: 8px;
      border-bottom-right-radius: 8px;
    }
    #rdaView.condition-collapsed .condition-summary-line {
      display: block;
    }
    .analysis-results-section {
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      padding: 14px;
      box-shadow: 0 8px 24px rgba(7,31,73,.05);
      flex: 1 1 auto;
      min-height: 0;
      display: flex;
      flex-direction: column;
    }
    body:not(.results-window).parent-results-hidden .analysis-results-section {
      display: none !important;
    }
    /* 분석 실행 전에는 결과 영역 '바깥 상자'까지 접는다.
       안쪽 그리드(#passResultsGrid)만 숨기면, 이 상자가 flex:1 1 auto 로 남은
       화면 높이를 전부 차지해서 커다란 흰 여백이 생긴다. */
    body:not(.results-window) .analysis-results-section:has(#passResultsGrid.results-hidden) {
      display: none !important;
    }
    body:not(.results-window).parent-results-visible .analysis-results-section {
      display: flex !important;
      height: var(--parent-results-section-height, auto);
      max-height: var(--parent-results-section-max-height, none);
      overflow: var(--parent-results-section-overflow, hidden);
    }
    body:not(.results-window).parent-results-fixed-height .analysis-results-section {
      flex: 0 0 var(--parent-results-section-height);
    }
    body:not(.results-window).parent-results-visible .analysis-results-scroll {
      height: var(--parent-results-scroll-height, auto);
      overflow: var(--parent-results-scroll-overflow, auto);
    }
    body:not(.results-window).parent-results-visible #passResultsGrid:not(.results-hidden) {
      height: var(--parent-results-grid-height, auto);
      min-height: var(--parent-results-grid-min-height, 0);
      overflow: var(--parent-results-grid-overflow, visible);
    }
    .analysis-results-scroll {
      flex: 1 1 auto;
      min-height: 0;
      overflow: auto;
      padding-right: 4px;
      display: flex;
      flex-direction: column;
    }
    .summary-strip {
      display: flex;
      flex-wrap: nowrap;
      align-items: stretch;
      gap: 10px 16px;
      margin: 0 0 10px;
      height: 62px;
      box-sizing: border-box;
    }
    .summary-strip:empty {
      display: none;
      margin: 0;
    }
    .summary-card {
      display: flex;
      flex-direction: column;
      align-items: flex-start;
      justify-content: center;
      gap: 2px;
      min-width: 92px;
      padding: 8px 14px;
      border: 1px solid #d8e4f1;
      border-radius: 8px;
      background: #fff;
      height: 100%;
      flex: 0 0 auto;
      box-sizing: border-box;
    }
    .summary-card-value {
      font-size: 20px;
      font-weight: 800;
      color: #1a3b63;
    }
    .summary-card-flag .summary-card-value { color: #c0392b; }
    .summary-card-ok .summary-card-value { color: #1a7f4a; }
    .summary-card-warn { border-color: #f0c36d; background: #fff9ec; }
    .summary-card-warn .summary-card-value { color: #a86a00; }
    .summary-card-label {
      font-size: 12px;
      font-weight: 600;
      color: var(--muted);
    }
    .fail-count-badge {
      margin-left: 6px;
      padding: 1px 7px;
      border-radius: 999px;
      background: #c0392b;
      color: #fff;
      font-size: 11px;
      font-weight: 800;
    }
    .tab-count-badge {
      margin-left: 6px;
      padding: 1px 7px;
      border-radius: 999px;
      background: #0a7890;
      color: #fff;
      font-size: 11px;
      font-weight: 800;
    }
    #overSampleTableWrap { display: none; }
    .analysis-filter-bar {
      display: none;
      grid-template-columns: minmax(0, 1fr) auto;
      align-items: start;
      gap: 8px 18px;
      padding: 10px 12px;
      margin: 0 0 10px;
      border: 1px solid #d8e4f1;
      border-radius: 8px;
      background: #fff;
    }
    .analysis-filter-bar.active {
      display: grid;
    }
    .table-filter-area {
      display: flex;
      flex-direction: column;
      gap: 8px;
      min-width: 0;
    }
    .filter-row {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px 18px;
      width: 100%;
      min-width: 0;
    }
    .filter-group {
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      min-width: 0;
    }
    .filter-group strong {
      color: #17345f;
      font-size: 13px;
      margin-right: 2px;
    }
    .filter-chip {
      min-height: 30px;
      padding: 5px 10px;
      border-color: #c6d8ea;
      color: #0b356f;
      background: #fff;
      font-size: 13px;
    }
    .filter-chip.active {
      color: #fff;
      border-color: #047c80;
      /* WCAG AA 미달(밝은 쪽 정지점 대비 2.48:1) 이라 명도만 낮춤, 색상 계열 유지 */
      background: linear-gradient(180deg, #0c8281, #006661);
    }
    .readout-toggle {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      min-height: 30px;
      padding: 4px 8px;
      border: 1px solid #c6d8ea;
      border-radius: 6px;
      color: #17345f;
      background: #fff;
      font-size: 13px;
      font-weight: 700;
    }
    .readout-toggle input,
    .filter-check input {
      width: 16px;
      height: 16px;
      accent-color: #126bcb;
    }
    .filter-check {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      min-height: 30px;
      padding: 4px 8px;
      border: 1px solid #c6d8ea;
      border-radius: 6px;
      color: #17345f;
      background: #fff;
      font-size: 13px;
      font-weight: 700;
    }
    .temp-filter-group .filter-check {
      min-height: 26px;
      padding: 3px 7px;
      gap: 4px;
      font-size: 12px;
    }
    .temp-filter-group .filter-chip {
      min-width: 64px;
      min-height: 28px;
      padding: 4px 9px;
      font-size: 12px;
    }
    .graph-filter-bar {
      display: none;
      align-items: flex-start;
      flex-wrap: wrap;
      justify-self: end;
      align-self: start;
      gap: 8px 14px;
      padding: 8px 10px;
      border: 1px solid #d8e4f1;
      border-radius: 8px;
      background: #fff;
      box-shadow: 0 8px 22px rgba(31,74,118,.06);
    }
    .graph-filter-bar.active {
      display: flex;
    }
    .graph-readout-stack {
      display: flex;
      flex-direction: column;
      align-items: flex-start;
      gap: 8px;
      min-width: 0;
    }
    .graph-filter-group {
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      min-width: 0;
    }
    .graph-filter-group strong {
      color: #17345f;
      font-size: 13px;
      margin-right: 2px;
    }
    button {
      border: 1px solid #9fb1bf;
      background: #fff;
      border-radius: 5px;
      padding: 7px 14px;
      cursor: pointer;
      font-weight: 600;
    }
    button.primary { background: linear-gradient(180deg, #058b99, #056f7e); color: white; border-color: #056f7e; }
    button.secondary { background: #eef6fa; color: #0b6070; border-color: #bdd3df; }
    button:disabled { opacity: .55; cursor: default; }
    .status { color: var(--muted); }
    .manager-section { margin-bottom: 30px; }
    .manager-section h2 {
      margin: 0;
      padding: 10px 14px;
      font-size: 15px;
      background: var(--head2);
    }
    .status-table { width: 100%; min-width: 980px; border-collapse: collapse; }
    .status-table th { background: var(--head); color: #fff; position: static; }
    .status-table td { height: 48px; background: #fff; }
    .status-table tr:nth-child(even) td { background: #f6f8fa; }
    .grid {
      padding: 0;
      display: grid;
      grid-template-columns: minmax(0, 1.05fr) minmax(0, 1.15fr);
      grid-template-rows: minmax(0, 1fr);
      grid-template-areas: "resulttab graphtab";
      gap: 14px;
      align-items: stretch;
      border: 0;
      background: transparent;
      flex: 1 1 auto;
      min-height: 560px;
    }
    .result-table-column {
      display: flex;
      flex-direction: column;
      grid-area: resulttab;
      min-width: 0;
      min-height: 0;
      gap: 12px;
    }
    .result-graph-column {
      display: flex;
      flex-direction: column;
      grid-area: graphtab;
      min-width: 0;
      min-height: 0;
      gap: 12px;
    }
    /* 분석 실행 전에는 결과 영역을 통째로 감춘다.
       !important 가 필요한 이유: 아래쪽(2106줄 부근)에 `.grid{display:grid}` 가
       또 선언되어 있는데 특이도가 같아서 나중 규칙이 이긴다. 그 탓에 여기서
       display:none 을 줘도 무시되어 빈 패널이 그대로 보였다. */
    .results-hidden { display: none !important; }
    .panel {
      min-width: 0;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      min-height: 150px;
      border-radius: 8px;
      box-shadow: 0 8px 24px rgba(7,31,73,.05);
    }
    /* 좌측은 탭 패널(요약/Fail/이상 샘플) : 상세 를 4:1 비율로 나눈다. over-panel 은
       메인 화면에서는 항상 숨김(§updatePanelMode, popup 전용으로 남겨둠)이라
       flex 계산에서 제외된다.
       목록표는 174행, 상세표는 선택 항목 1건(내용 실측 32px)뿐이라 목록 쪽에 크게
       배분한다. (이전 값 1:2 는 정확히 반대여서 목록 스크롤 창이 41px 까지 눌렸다) */
    .summary-panel { flex: 4 1 0; min-height: 220px; }
    .over-panel { flex: 4 1 0; min-height: 220px; }
    .detail-panel { flex: 1 1 0; min-height: 90px; }
    .chart-tools.graph-item-toolbar { flex: 0 0 auto; }
    .chart-panel,
    .diff-cdf-panel,
    .ppf-panel,
    .scatter-panel {
      display: none;
      flex: 1 1 0;
      min-height: 180px;
    }
    .chart-panel.active-graph,
    .diff-cdf-panel.active-graph,
    .ppf-panel.active-graph,
    .scatter-panel.active-graph,
    .wafer-panel.active-graph {
      display: flex;
    }
    /* R-070: Wafer Map 도 탭 하나 — 다른 그래프 패널과 같은 규칙으로 숨긴다. */
    .wafer-panel {
      display: none;
      flex: 1 1 0;
      min-height: 160px;
    }
    .panel h2 {
      margin: 0;
      padding: 14px 18px;
      font-size: 15px;
      background: var(--head2);
      border-bottom: 1px solid var(--line);
      color: var(--text);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }
    .table-wrap { overflow: auto; flex: 1; min-height: 0; }
    table { border-collapse: collapse; width: max-content; min-width: 100%; }
    th, td {
      border: 1px solid #dbe2e8;
      padding: 6px 8px;
      text-align: center;
      white-space: nowrap;
    }
    th {
      background: var(--head);
      color: #fff;
      position: sticky;
      top: 0;
      z-index: 1;
      cursor: pointer;
      user-select: none;
    }
    td.item, td.over-item { text-align: left; }
    tr.select-row { background: var(--select); }
    tr.active { background: #e3f4fb; box-shadow: inset 3px 0 0 #0a7890; }
    td.over-item.active { background: #e3f4fb; box-shadow: inset 3px 0 0 #0a7890; font-weight: 700; }
    td.over-sample.active { background: #e3f4fb; font-weight: 700; }
    td.sigma-fail {
      background: #ffd9d9;
      color: #9b1c1c;
      font-weight: 700;
    }
    td.sigma-action {
      cursor: pointer;
      text-decoration: underline;
      text-underline-offset: 2px;
    }
    td.sample-excluded {
      color: #9aa7b2;
      text-decoration: line-through;
      cursor: default;
    }
    td.active-cell {
      box-shadow: inset 0 0 0 2px #111;
    }
    td.over-item { cursor: pointer; color: #064f78; font-weight: 600; }
    td.over-sample { cursor: pointer; text-decoration: underline; text-underline-offset: 2px; }
    .chart-tools { display: flex; align-items: center; gap: 8px; padding: 8px 10px; border-bottom: 1px solid var(--line); }
    .graph-item-toolbar { display: none; }
    .graph-tabs {
      margin-left: 0;
      display: inline-flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .graph-tabs button {
      min-width: 96px;
      min-height: 32px;
      padding: 5px 12px;
      color: #0b356f;
      background: #fff;
      border-color: #c8d8ea;
    }
    .graph-tabs button.active {
      color: #fff;
      background: linear-gradient(180deg, #1d75df 0%, #0d56bf 100%);
      border-color: #0d56bf;
    }
    select { min-width: 240px; padding: 5px; }
    canvas { width: 100%; height: 100%; display: block; background: #fff; }
    .chart-box, .scatter-box, .wafer-box { flex: 1 1 0; min-height: 0; }
    .item-tabs {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: flex-end;
      min-height: 40px;
    }
    .item-tab {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      min-height: 38px;
      padding: 6px 14px;
      border: 1px solid #c9d9eb;
      border-radius: 999px 999px 0 0;
      border-bottom: 3px solid transparent;
      background: #f2f6fb;
      color: #33445c;
      font-size: 13px;
      font-weight: 700;
      box-sizing: border-box;
    }
    .item-tab.active {
      background: #fff;
      color: #0b5ca8;
      border-bottom-color: #1266c8;
      box-shadow: 0 -2px 8px rgba(18,102,200,.10);
    }
    .item-tab-empty {
      opacity: .45;
      cursor: default;
    }
    .item-tab-badge {
      padding: 1px 7px;
      border-radius: 999px;
      background: rgba(18,102,200,.12);
      color: #0b5ca8;
      font-size: 11px;
      font-weight: 800;
      min-width: 56px;
      text-align: center;
      font-variant-numeric: tabular-nums;
      box-sizing: border-box;
    }
    .item-tab.active .item-tab-badge {
      background: rgba(18,102,200,.18);
    }
    .brand-mark {
      width: 42px;
      height: 42px;
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      align-items: end;
      gap: 3px;
    }
    .brand-mark span { display: block; background: #f7fbff; border-radius: 1px; }
    .brand-mark span:nth-child(1) { height: 20px; }
    .brand-mark span:nth-child(2) { height: 34px; background: #20c4d8; }
    .brand-mark span:nth-child(3) { height: 27px; background: #5ec6f2; }
    .brand-mark span:nth-child(4) { height: 40px; background: #fff; }
    .brand-text strong { display: block; font-size: 21px; }
    .brand-text small { display: block; margin-top: 7px; color: rgba(255,255,255,.86); font-size: 14px; }
    .tree { display: flex; flex-direction: column; gap: 12px; padding-top: 4px; }
    .tree-group { color: #fff; }
    .tree-parent {
      display: flex;
      align-items: center;
      gap: 10px;
      width: 100%;
      padding: 11px 0;
      color: rgba(255,255,255,.95);
      font-weight: 700;
    }
    .tree-children {
      margin-left: 25px;
      padding: 0 0 0 16px;
      border-left: 1px solid rgba(255,255,255,.45);
    }
    .tree-child {
      position: relative;
      display: flex;
      align-items: center;
      gap: 8px;
      min-height: 30px;
      color: rgba(255,255,255,.9);
    }
    .tree-child::before {
      content: "";
      position: absolute;
      left: -16px;
      width: 12px;
      border-top: 1px solid rgba(255,255,255,.45);
    }
    .tree-link {
      flex: 1;
      color: inherit;
      border: 0;
      background: transparent;
      text-align: left;
      padding: 7px 8px;
      border-radius: 6px;
      font-weight: 500;
    }
    .tree-link:hover, .tree-link.active { background: rgba(7,158,181,.28); color: #fff; }
    .tree-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #06c9e8;
      flex: 0 0 auto;
    }
    .tree-icon {
      width: 24px;
      height: 24px;
      border: 2px solid currentColor;
      border-radius: 3px;
      display: inline-block;
      position: relative;
      flex: 0 0 auto;
    }
    .tree-icon::before {
      content: "";
      position: absolute;
      left: 2px;
      top: -6px;
      width: 12px;
      height: 7px;
      border: 2px solid currentColor;
      border-bottom: 0;
      border-radius: 3px 3px 0 0;
      background: var(--nav);
    }
    .tree-link[disabled],
    .side-link[disabled] {
      opacity: .5;
      cursor: default;
      pointer-events: none;
    }
    .badge-wip {
      flex: 0 0 auto;
      padding: 2px 8px;
      border-radius: 999px;
      background: rgba(255,255,255,.16);
      color: rgba(255,255,255,.85);
      font-size: 11px;
      font-weight: 700;
      white-space: nowrap;
    }
    .side-exit-row {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .side-exit-row .side-link { width: auto; flex: 1; }
    .nav-symbol {
      width: 22px;
      height: 22px;
      display: inline-block;
      position: relative;
      flex: 0 0 auto;
    }
    .home-symbol::before {
      content: "";
      position: absolute;
      inset: 7px 4px 2px;
      border: 2px solid currentColor;
      border-top: 0;
      border-radius: 2px;
    }
    .home-symbol::after {
      content: "";
      position: absolute;
      left: 4px;
      top: 3px;
      width: 13px;
      height: 13px;
      border-left: 2px solid currentColor;
      border-top: 2px solid currentColor;
      transform: rotate(45deg);
    }
    .gear-symbol::before {
      content: "";
      position: absolute;
      inset: 3px;
      border: 2px solid currentColor;
      border-radius: 50%;
      box-shadow: 0 -6px 0 -3px currentColor, 0 6px 0 -3px currentColor, 6px 0 0 -3px currentColor, -6px 0 0 -3px currentColor;
    }
    .power-symbol::before {
      content: "";
      position: absolute;
      inset: 4px;
      border: 2px solid currentColor;
      border-top-color: transparent;
      border-radius: 50%;
    }
    .power-symbol::after {
      content: "";
      position: absolute;
      left: 10px;
      top: 2px;
      height: 10px;
      border-left: 2px solid currentColor;
    }
    .top-icons { display: flex; align-items: center; gap: 14px; color: var(--text); font-weight: 800; }
    .top-icon {
      width: 24px;
      height: 24px;
      border: 2px solid var(--text);
      border-radius: 50%;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      font-size: 13px;
      line-height: 1;
    }
    .condition-title {
      display: flex;
      align-items: center;
      gap: 11px;
      font-size: 20px;
      font-weight: 800;
      color: var(--text);
      padding-bottom: 16px;
      margin-bottom: 18px;
      border-bottom: 1px solid var(--line);
    }
    .condition-title .title-text {
      flex: 1 1 auto;
    }
    .icon-window-btn {
      width: 34px;
      height: 34px;
      min-height: 34px;
      padding: 0;
      border: 1px solid #9fc5d8;
      border-radius: 6px;
      background: #fff;
      color: #0b5ca8;
      box-shadow: 0 5px 14px rgba(21,83,150,.08);
      position: relative;
      z-index: 2;
    }
    .icon-window-btn::before {
      content: "";
      position: absolute;
      left: 9px;
      top: 9px;
      width: 13px;
      height: 13px;
      border: 2px solid currentColor;
      border-radius: 2px;
    }
    .icon-window-btn::after {
      content: "";
      position: absolute;
      right: 8px;
      top: 8px;
      width: 9px;
      height: 9px;
      border-top: 2px solid currentColor;
      border-right: 2px solid currentColor;
    }
    .icon-window-btn:hover {
      background: #eaf6fb;
    }
    .icon-window-btn:disabled {
      opacity: .45;
      cursor: default;
      background: #f4f8fb;
    }
    .filter-icon {
      width: 18px;
      height: 18px;
      border: 2px solid #0077ff;
      border-top: 0;
      transform: perspective(12px) rotateX(-24deg);
      clip-path: polygon(0 0, 100% 0, 62% 48%, 62% 100%, 38% 100%, 38% 48%);
    }
    .toolbar-mode {
      display: inline-flex;
      border: 1px solid #0a7890;
      border-radius: 5px;
      overflow: hidden;
      height: 42px;
    }
    .toolbar-mode button {
      display: inline-flex;
      align-items: center;
      padding: 0 30px;
      font-weight: 700;
      color: var(--text);
      background: #fff;
      border: 0;
      border-radius: 0;
      height: 100%;
    }
    .toolbar-mode button.active {
      /* WCAG AA 미달(밝은 쪽 정지점 대비 4.02:1) 이라 명도만 낮춤, 색상 계열 유지 */
      background: linear-gradient(180deg, #07828e, #056976);
      color: #fff;
    }
    .result-tab-groups {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .status-pill {
      display: inline-flex;
      align-items: center;
      padding: 9px 16px;
      border-radius: 13px;
      background: #dff5e8;
      color: #178044;
      font-weight: 800;
    }
    .panel-label { display: inline-flex; align-items: center; gap: 10px; min-width: 0; flex: 1 1 auto; }
    .flag-alpha-label { font-weight: 400; font-size: 12px; color: var(--muted); }
    .column-toggle-wrap { position: relative; flex: 0 0 auto; }
    .detail-col-wrap { margin-left: auto; }
    .column-toggle-btn {
      background: #eef6fa;
      color: #0b6070;
      border: 1px solid #bdd3df;
      border-radius: 13px;
      padding: 5px 12px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }
    .column-toggle-btn:hover { background: #e0eef4; }
    .column-toggle-menu {
      display: none;
      position: fixed;
      z-index: 200;
      background: #fff;
      border: 1px solid var(--line);
      border-radius: 8px;
      box-shadow: 0 8px 24px rgba(20, 40, 70, 0.15);
      padding: 8px;
      min-width: 160px;
      max-height: min(420px, 60vh);
      overflow-y: auto;
    }
    .column-toggle-menu.open { display: block; }
    .column-menu-head {
      position: sticky;
      top: -8px;
      margin: -8px -8px 4px;
      padding: 8px 8px 6px;
      background: #fff;
      border-bottom: 1px solid var(--line);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      z-index: 1;
    }
    .column-menu-head .column-toggle-item { padding: 0; font-weight: 700; }
    .column-menu-reset {
      background: none;
      border: 1px solid #bdd3df;
      border-radius: 12px;
      padding: 3px 9px;
      font-size: 11px;
      font-weight: 700;
      color: #0b6070;
      cursor: pointer;
      white-space: nowrap;
    }
    .column-menu-reset:hover { background: #eef6fa; }
    .column-menu-body { display: flex; flex-direction: column; }
    .column-toggle-item {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 5px 6px;
      font-size: 13px;
      font-weight: 400;
      color: var(--text);
      cursor: pointer;
      white-space: nowrap;
    }
    .column-toggle-item:hover { background: #f4f8fb; border-radius: 4px; }
    #cdfPanelTitle,
    #diffCdfPanelTitle,
    #scatterPanelTitle {
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .panel-icon {
      width: 20px;
      height: 20px;
      position: relative;
      display: inline-block;
      color: var(--text);
      flex: 0 0 auto;
    }
    .latest-date {
      margin-left: auto;
      white-space: nowrap;
      font-weight: 700;
    }
    .icon-summary::before {
      content: "";
      position: absolute;
      left: 2px;
      top: 4px;
      width: 3px;
      height: 3px;
      background: currentColor;
      box-shadow: 0 6px 0 currentColor, 0 12px 0 currentColor, 6px 0 0 currentColor, 6px 6px 0 currentColor, 6px 12px 0 currentColor, 12px 0 0 currentColor, 12px 6px 0 currentColor, 12px 12px 0 currentColor;
    }
    .icon-detail::before {
      content: "";
      position: absolute;
      inset: 2px 4px;
      border: 2px solid currentColor;
      border-radius: 2px;
    }
    .icon-detail::after {
      content: "";
      position: absolute;
      left: 8px;
      top: 7px;
      width: 8px;
      border-top: 2px solid currentColor;
      box-shadow: 0 5px 0 currentColor;
    }
    .icon-sample::before {
      content: "";
      position: absolute;
      left: 4px;
      top: 2px;
      width: 12px;
      height: 16px;
      border: 2px solid currentColor;
      border-top: 0;
      clip-path: polygon(35% 0, 65% 0, 65% 35%, 100% 100%, 0 100%, 35% 35%);
    }
    .icon-cdf::before {
      content: "";
      position: absolute;
      left: 2px;
      bottom: 3px;
      width: 16px;
      height: 13px;
      border-left: 2px solid currentColor;
      border-bottom: 2px solid currentColor;
    }
    .icon-cdf::after {
      content: "";
      position: absolute;
      left: 4px;
      top: 5px;
      width: 13px;
      height: 9px;
      border-top: 2px solid currentColor;
      border-radius: 50%;
      transform: rotate(-18deg);
    }
    .icon-scatter::before {
      content: "";
      position: absolute;
      width: 4px;
      height: 4px;
      border-radius: 50%;
      background: currentColor;
      left: 4px;
      top: 12px;
      box-shadow: 5px -6px 0 currentColor, 10px -2px 0 currentColor, 13px -10px 0 currentColor;
    }
    .panel-actions { display: inline-flex; gap: 14px; color: var(--text); font-size: 20px; letter-spacing: 2px; }
    .copy-chart-btn {
      border: 1px solid #9fc5d8;
      background: #fff;
      color: var(--head);
      border-radius: 6px;
      padding: 5px 10px;
      font-size: 12px;
      font-weight: 700;
      cursor: pointer;
    }
    .copy-chart-btn:hover { background: #eaf6fb; }
    body {
      background:
        radial-gradient(circle at 86% 5%, rgba(17, 134, 206, .10), transparent 24%),
        linear-gradient(180deg, #f8fbff 0%, #f3f7fc 100%);
      color: #10305f;
    }
    .app-shell {
      background: transparent;
    }
    .side {
      padding: 0 18px;
      background: linear-gradient(180deg, #004fae 0%, #092f8f 48%, #302c91 100%);
      box-shadow: inset -1px 0 0 rgba(255,255,255,.08), 12px 0 34px rgba(28,70,136,.10);
    }
    .side-title {
      padding: 28px 0 26px;
      margin-bottom: 24px;
      border-bottom: 1px solid rgba(255,255,255,.20);
    }
    .brand-text strong { font-size: 21px; font-weight: 800; }
    .brand-text small { margin-top: 5px; font-size: 13px; color: rgba(255,255,255,.88); }
    .tree { gap: 18px; }
    .tree-parent {
      min-height: 36px;
      padding: 6px 0;
      font-weight: 800;
      color: rgba(255,255,255,.96);
    }
    .tree-children {
      margin-left: 14px;
      padding-left: 18px;
      border-left: 1px solid rgba(114, 204, 255, .45);
    }
    .tree-child {
      min-height: 32px;
      gap: 9px;
    }
    .tree-dot {
      width: 7px;
      height: 7px;
      background: #34d6ff;
      box-shadow: 0 0 12px rgba(52,216,255,.70);
    }
    .side-link,
    .tree-link {
      color: rgba(255,255,255,.94);
      border-radius: 18px;
      font-weight: 700;
    }
    .side-link:hover,
    .side-link.active,
    .tree-link:hover,
    .tree-link.active {
      /* WCAG AA 미달(밝은 쪽 정지점 대비 2.3:1, 실제 렌더링에서 이 규칙이 우선 적용됨) 이라 명도만 낮춤, 색상 계열 유지 */
      background: linear-gradient(90deg, #0e80a1, #104d9b);
      box-shadow: inset 4px 0 0 rgba(60,235,255,.85), 0 8px 20px rgba(1,87,187,.35);
      color: #fff;
    }
    .side-exit {
      border-top: 1px solid rgba(255,255,255,.18);
      padding-bottom: 28px;
    }
    .content {
      padding: 0;
      background:
        radial-gradient(circle at 96% 0%, rgba(25,124,212,.10), transparent 28%),
        #f8fbff;
    }
    .view-header {
      margin-bottom: 26px;
    }
    .view-title {
      color: #063b7c;
      font-size: 30px;
      line-height: 1.1;
      font-weight: 900;
    }
    .view-subtitle {
      margin-top: 12px;
      color: #122d58;
      font-size: 14px;
      font-weight: 500;
    }
    .path-tools {
      gap: 12px;
    }
    .path-tools strong {
      display: inline-flex;
      align-items: center;
      gap: 9px;
      min-height: 28px;
      color: #082a58;
      font-weight: 900;
    }
    .path-tools strong::before {
      content: "";
      width: 17px;
      height: 13px;
      border: 2px solid #0e5aa8;
      border-radius: 2px;
      transform: translateY(1px);
      box-shadow: 4px -5px 0 -3px #0e5aa8;
    }
    .path-tools {
      padding: 8px 10px 8px 14px;
      border: 1px solid #d8e4f1;
      border-radius: 8px;
      background: #fff;
      box-shadow: 0 8px 24px rgba(28,70,136,.08);
    }
    .path-tools .status {
      min-width: 360px;
      max-width: 520px;
      border: 0;
      padding: 8px 4px;
      color: #17345f;
      background: transparent;
      font-size: 12px;
    }
    .top-icons {
      margin-left: 10px;
      gap: 10px;
    }
    .top-icon {
      width: 32px;
      height: 32px;
      border: 1px solid #c8d8ea;
      background: #fff;
      color: #102f61;
      box-shadow: 0 6px 18px rgba(28,70,136,.10);
    }
    .rda-card,
    .toolbar,
    .analysis-results-section {
      border: 1px solid #d8e4f1;
      border-radius: 10px;
      background: rgba(255,255,255,.96);
      box-shadow: 0 10px 30px rgba(28,70,136,.08);
    }
    .rda-card {
      padding: 0;
      overflow: hidden;
    }
    .rda-card .condition-title,
    .analysis-results-section > .condition-title {
      margin: 0;
      padding: 20px 26px;
      color: #073d81;
      font-size: 20px;
      background:
        linear-gradient(104deg, rgba(229,247,255,.98) 0%, rgba(255,255,255,.98) 28%, rgba(255,255,255,.96) 100%);
      border-bottom: 1px solid #dce8f4;
      position: relative;
      overflow: hidden;
    }
    .rda-card .condition-title::after,
    .analysis-results-section > .condition-title::after {
      content: "";
      position: absolute;
      right: 16px;
      top: 12px;
      width: 72px;
      height: 52px;
      opacity: .30;
      background-image: radial-gradient(#2cc6eb 1px, transparent 1px);
      background-size: 10px 10px;
      pointer-events: none;
    }
    .filter-icon {
      width: 22px;
      height: 22px;
      border-color: #0fa4d1;
    }
    .rda-form {
      padding: 22px 34px 26px;
      gap: 18px 34px;
    }
    .field label {
      color: #68758a;
      font-size: 12px;
      font-weight: 700;
    }
    .field input,
    .field select,
    select {
      border: 1px solid #ccd9ea;
      border-radius: 6px;
      min-height: 40px;
      color: #0d2448;
      background: linear-gradient(180deg, #fff, #fbfdff);
      box-shadow: inset 0 1px 0 rgba(255,255,255,.80);
    }
    .toolbar {
      min-height: 76px;
      padding: 16px 20px;
      gap: 20px;
      overflow: hidden;
    }
    button {
      border-radius: 6px;
      min-height: 36px;
      box-shadow: 0 5px 14px rgba(21,83,150,.08);
    }
    button.primary {
      background: linear-gradient(180deg, #1d75df 0%, #0d56bf 100%);
      border-color: #0d56bf;
    }
    button.secondary {
      background: #fff;
      color: #1e4e87;
      border-color: #c9d9eb;
    }
    .toolbar-mode {
      height: 38px;
      border: 1px solid #c8d8ea;
      border-radius: 6px;
      box-shadow: 0 5px 14px rgba(21,83,150,.08);
    }
    .toolbar-mode button {
      padding: 0 24px;
      color: #0b356f;
      background: #fff;
    }
    .toolbar-mode button.active {
      /* WCAG AA 미달(밝은 쪽 정지점 대비 2.48:1) 이라 명도만 낮춤, 색상 계열 유지 */
      background: linear-gradient(180deg, #0c8281, #006661);
      box-shadow: inset 0 1px 0 rgba(255,255,255,.35);
    }
    .status-pill {
      border-radius: 9px;
      padding: 8px 18px;
      background: #d8f5df;
      color: #14783a;
    }
    .latest-date {
      color: #5a6680;
    }
    .analysis-results-section {
      padding: 0;
      overflow: hidden;
    }
    .analysis-results-scroll {
      padding: 14px;
      background: #fbfdff;
    }
    .grid {
      gap: 16px;
    }
    .panel {
      border: 1px solid #d7e3f1;
      border-radius: 9px;
      background: #fff;
      box-shadow: 0 8px 22px rgba(28,70,136,.07);
    }
    .panel h2 {
      min-height: 36px;
      padding: 7px 18px;
      background: linear-gradient(180deg, #ffffff, #f6f9fd);
      color: #0b438c;
      border-bottom: 1px solid #dce8f4;
      font-size: 15px;
      font-weight: 900;
    }
    .panel-icon {
      color: #0968bd;
    }
    th {
      /* WCAG AA 미달(밝은 쪽 정지점 대비 2.87:1) 이라 명도만 낮춤, 색상 계열 유지 */
      background: linear-gradient(180deg, #0c837f, #056a68);
      border-color: #49bdb8;
      color: #fff;
      font-weight: 800;
    }
    td {
      border-color: #dbe5f1;
      color: #14294a;
      background: #fff;
    }
    tr:nth-child(even) td {
      background: #fbfdff;
    }
    .chart-tools {
      padding: 10px 14px;
      background: #fff;
      border-bottom: 1px solid #edf2f8;
    }
    .copy-chart-btn {
      border-color: #91bff1;
      color: #1266c8;
      border-radius: 5px;
      background: #fff;
      flex: 0 0 auto;
    }
    .panel-actions {
      color: #0d4f99;
      font-size: 16px;
    }
    body {
      zoom: 1;
      width: auto;
      max-width: 100%;
      min-height: 100vh;
      overflow-x: hidden;
      font-size: 14px;
    }
    main,
    .app-shell,
    .side {
      min-height: 100vh;
    }
    main,
    .app-shell,
    .content,
    #rdaView {
      max-width: 100%;
      overflow-x: hidden;
    }
    .content {
      height: 100vh;
      padding: 0;
    }
    .view-title {
      font-size: 28px;
    }
    .view-subtitle {
      margin-top: 8px;
      font-size: 13px;
    }
    .brand-text strong {
      font-size: 22px;
    }
    .brand-text small,
    .side-link,
    .tree-link,
    .tree-parent {
      font-size: 14px;
      line-height: 1.18;
    }
    .path-tools .status,
    .field label,
    .latest-date,
    .status,
    .copy-chart-btn {
      font-size: 13px;
    }
    .field input,
    .field select,
    select,
    button,
    .toolbar-mode button {
      font-size: 13px;
    }
    .condition-title,
    .rda-card .condition-title,
    .analysis-results-section > .condition-title {
      font-size: 20px;
    }
    .panel h2 {
      font-size: 15px;
    }
    th,
    td {
      font-size: 13px;
      padding: 6px 8px;
    }
    .toolbar {
      font-size: 13px;
      min-width: 0;
      flex-wrap: nowrap;
      gap: 12px;
      min-height: 60px;
      padding: 12px 18px;
    }
    .toolbar > label {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      white-space: nowrap;
      line-height: 1.15;
    }
    .raw-export-btn {
      margin-left: auto;
      flex: 0 0 auto;
      white-space: nowrap;
      min-width: 132px;
    }
    .toolbar #summary {
      flex: 1 1 210px;
      min-width: 150px;
      line-height: 1.35;
    }
    .toolbar-mode {
      height: 36px;
      flex: 0 0 auto;
    }
    .toolbar-mode button {
      width: 166px;
      min-height: 0;
      padding: 0 12px;
      justify-content: center;
      text-align: center;
      line-height: 1.12;
      white-space: normal;
    }
    #resultTabBar, #resultViewBar {
      flex-wrap: nowrap;
    }
    #resultTabBar button, #resultViewBar button {
      width: auto;
      flex: 1 1 0;
      min-width: 0;
      padding: 0 8px;
    }
    button {
      min-height: 34px;
      padding: 6px 12px;
      line-height: 1.15;
      white-space: normal;
    }
    #analyzeBtn {
      width: 84px;
      min-height: 44px;
      padding: 6px 10px;
    }
    #stopAnalyzeBtn {
      width: 64px;
    }
    #initializeBtn {
      width: 126px;
      min-height: 44px;
    }
    .status-pill {
      font-size: 13px;
      padding: 7px 14px;
      white-space: nowrap;
    }
    .status-pill.st-ok   { background: #e6f5ec; color: #14683f; }
    .status-pill.st-warn { background: #fff4e0; color: #8a5a00; }
    .status-pill.st-err  { background: #fbecee; color: #8c1020; }
    .analyze-error {
      display: none;
      flex: 0 0 auto;
      margin: 10px 0 0;
      padding: 10px 14px;
      border: 1px solid #f0c8ce;
      border-left: 4px solid #b00020;
      border-radius: 6px;
      background: #fbecee;
      color: #8c1020;
      font-size: 13px;
      font-weight: 600;
      white-space: pre-wrap;
    }
    .analyze-error.open { display: block; }
    .field.invalid select,
    .field.invalid input { border-color: #b00020; background: #fff6f7; }
    .latest-date {
      flex: 0 0 auto;
      margin-left: 0;
    }
    .field input,
    .field select {
      min-height: 36px;
      padding: 8px 12px;
    }
    .rda-card .condition-title,
    .analysis-results-section > .condition-title {
      padding: 18px 24px;
    }
    .rda-form {
      padding: 20px 30px 24px;
      gap: 16px 28px;
    }
    .side {
      padding: 0 18px;
    }
    .side-title {
      padding: 26px 0 22px;
    }
    .tree-link {
      padding: 5px 8px;
    }
    @media (max-width: 1100px) {
      main { padding: 14px; }
      .app-shell { grid-template-columns: 1fr; }
      .side { min-height: auto; border-right: 0; border-bottom: 2px solid var(--head-dark); display: block; overflow-x: auto; padding: 0 14px 14px; }
      .side-title { min-width: 190px; margin-bottom: 0; font-size: 22px; }
      .tree { min-width: 720px; flex-direction: row; align-items: flex-start; }
      .side-link, .tree-link { white-space: nowrap; }
      .content { padding: 14px; }
      .view-header { align-items: flex-start; flex-direction: column; }
      .path-tools { width: 100%; justify-content: flex-start; }
      .path-tools .status { min-width: 0; max-width: 100%; flex: 1; }
      .dashboard-band { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .rda-form { grid-template-columns: repeat(2, minmax(150px, 1fr)); }
      .files { grid-template-columns: 90px 1fr; }
      .grid {
        grid-template-columns: 1fr;
        grid-template-rows: 380px 380px 340px 420px 420px;
        grid-template-areas:
          "summary"
          "detail"
          "over"
          "chart"
          "scatter";
      }
    }

    /* ── W4-2~4 : 표/그래프 컨트롤 카드 통합 레이아웃 (source-order로 위 정의를 override) ── */
    :root{
      --acc:#2b5fb8; --acc-d:#17427f; --acc-s:#eaf1fb; --acc-b:#c9dcf4;
      --ink:#1c2534; --ink2:#5b6b81; --ink3:#93a1b3;
      --line:#e5ebf2; --line2:#f0f4f8; --bg:#eff3f8;
      --neg:#c2413a; --pos:#1c7a4b; --warn:#a06a08;
    }

    /* ── 2열 : 표 5 : 그래프 3 ── */
    .grid{
      display:grid;
      grid-template-columns:minmax(0,4fr) minmax(0,3fr);
      grid-template-rows:minmax(0,1fr);
      grid-template-areas:"resulttab graphtab";
      gap:14px; flex:1 1 auto; min-height:560px;
      padding:0; border:0; background:transparent; align-items:stretch;
    }
    .result-table-column,.result-graph-column{
      display:flex; flex-direction:column; gap:12px; min-width:0; min-height:0;
    }
    .summary-panel{ flex:1 1 0; min-height:0; }
    .over-panel   { flex:1 1 0; min-height:0; }
    .detail-panel { flex:1 1 0; min-height:0; }

    #analysisFilterBar, #graphFilterBar{ display:contents; }

    .ctl{ flex:0 0 auto; height:auto; min-height:134px; display:flex; flex-direction:column;
      background:#fff; border:1px solid var(--line); border-radius:11px; overflow:hidden; }
    /* 134px 는 KPI(52) + 시험항목 탭(40) + 하단 필터(40) 가 모두 있을 때의 높이다.
       단일 시험 항목을 고르면 필터 바가 비는데, 고정 높이 탓에 그만큼 빈 칸이 남았다.
       비어 있을 때만 내용 높이에 맞춘다. */
    .ctl:has(> .analysis-filter-bar:empty){ height:auto; }
    .crow{ display:flex; align-items:center; gap:14px; padding:0 14px; min-width:0; }
    .crow+.crow{ border-top:1px solid var(--line2); }
    .crow.tabs{ border-top:1px solid var(--line2); }
    .crow.foot{ border-top:1px solid var(--line2); }
    .crow.kpi{ height:52px } .crow.foot{ height:40px }
    /* 시험 항목이 많으면 한 줄에 다 안 들어가 오른쪽이 잘렸다. 여러 줄로 접는다. */
    .crow.tabs{ height:auto; min-height:40px; padding:4px 0 4px 8px; align-items:flex-start }
    .crow.tabs .tabwrap{ height:auto }
    .crow.tabs .tabwrap::after{ display:none }
    /* 아래쪽 `.item-tabs,.graph-tabs` 규칙이 nowrap 을 걸기 때문에
       특이도를 한 단계 높여서(.crow.tabs 하위) 확실히 이긴다. */
    .crow.tabs .item-tabs{ flex-wrap:wrap; overflow:visible; height:auto; row-gap:2px }
    .crow.tabs .item-tab{ height:32px }
    .crow.tabs .item-tab-badge{ min-width:0 }
    .tail2{ margin-left:auto; display:flex; align-items:center; gap:12px; flex:0 0 auto; padding-left:12px }
    .lbl{ font-size:11px; font-weight:700; color:var(--ink3); letter-spacing:.03em; flex:0 0 auto }
    .gsum{ gap:0 }
    /* R-054: 드롭박스와 Item 검색을 줄 맨 왼쪽에 둔다. 항목 이름(b#graphItemName)은
       드롭박스에 같은 이름이 그대로 보이므로 뺐다 (Eden 님 확정). */
    .gpick{ display:flex; align-items:center; gap:8px; flex:0 0 auto; min-width:0 }
    .gsearch{ position:relative; display:flex; align-items:center; flex:0 0 auto }
    .gsearch input{ height:28px; width:150px; padding:0 24px 0 10px; border:1px solid var(--line);
      border-radius:8px; background:#fff; font-size:12px; color:var(--ink); min-width:0 }
    .gsearch input:focus{ outline:none; border-color:var(--acc) }
    .gsearch-clear{ position:absolute; right:5px; width:16px; height:16px; padding:0; border:0;
      border-radius:50%; background:none; color:var(--ink3); font-size:14px; line-height:1;
      cursor:pointer; display:none }
    .gsearch.on .gsearch-clear{ display:block }
    .gsearch-count{ font-size:11px; color:var(--ink3); font-variant-numeric:tabular-nums;
      white-space:nowrap; flex:0 0 auto }
    .gsearch-count.none{ color:var(--neg) }
    .gname{ display:flex; flex-direction:column; gap:2px; min-width:0; flex:1 1 auto }
    .gname b{ font-size:14px; font-weight:800; letter-spacing:-.01em; line-height:1.2 }
    .gname span{ font-size:11px; color:var(--ink3) }

    .summary-strip{ display:flex; align-items:center; gap:0; height:100%; margin:0; flex:1 1 auto; min-width:0 }
    /* 카드 폭을 140px 로 균등하게. 예전에는 글자 길이대로 폭이 정해져서
       구분선 간격이 들쭉날쭉했다(102/138/77/105px). */
    .summary-card{ display:flex; align-items:baseline; gap:6px; padding:0 0 0 16px; margin:0;
      border:0; border-right:1px solid var(--line2); border-radius:0; background:none;
      min-width:130px; flex:0 0 auto; }
    .summary-card:first-of-type{ padding-left:0 }
    /* R-053: 유형별 카드가 붙어 장수가 늘었다. 넘치면 가로로 민다
       (스크롤바는 숨긴다 — 세로 높이가 62px 고정이라 튀어 보인다).
       R-059: 카드 폭은 두 탭 모두 같은 고정값 하나로 간다. 글자 길이대로 폭이
       정해지면 구분선 간격이 들쭉날쭉하고, Fail 탭과 Abnormal Pass 탭의
       칸 크기도 달라 보인다. */
    .summary-strip{ overflow-x:auto; scrollbar-width:none }
    .summary-strip::-webkit-scrollbar{ display:none }
    .summary-card-label{ white-space:nowrap }
    .summary-card:last-of-type{ border-right:0 }
    .summary-card-value{ font-size:20px; font-weight:800; letter-spacing:-.02em;
      font-variant-numeric:tabular-nums; line-height:1 }
    .summary-card-label{ font-size:11px; font-weight:600; color:var(--ink2) }
    .summary-card-flag .summary-card-value{ color:var(--neg) }
    .summary-card-ok   .summary-card-value{ color:var(--pos) }
    .summary-card-warn{ background:none; border-color:var(--line2) }
    .summary-card-warn .summary-card-value{ color:var(--warn) }

    .tabwrap{ position:relative; flex:1 1 auto; min-width:0; display:flex; height:100% }
    .tabwrap::after{ content:""; position:absolute; right:0; top:0; bottom:0; width:24px;
      pointer-events:none; background:linear-gradient(to right,rgba(255,255,255,0),#fff) }
    .item-tabs,.graph-tabs{ display:flex; align-items:stretch; gap:0; height:100%;
      flex-wrap:nowrap; overflow-x:auto; overflow-y:hidden;
      scrollbar-width:none; min-width:0; flex:1 1 auto; border:0; margin:0 }
    .item-tabs::-webkit-scrollbar,.graph-tabs::-webkit-scrollbar{ display:none }
    .item-tab,.graph-tabs button{ display:inline-flex; align-items:center; gap:6px; padding:0 12px;
      flex:0 0 auto; position:relative; height:100%; min-height:0; min-width:0;
      border:0; border-radius:0; background:none; box-shadow:none;
      font-size:12.5px; font-weight:700; color:var(--ink2); white-space:nowrap }
    /* R-058: 밑줄만으로는 어느 탭이 켜져 있는지 눈에 잘 안 들어와 음영을 더한다.
       색은 표에서 선택된 행에 쓰는 것과 같다. */
    .item-tab.active,.graph-tabs button.active{ color:var(--acc-d); background:var(--acc-s);
      border-radius:6px 6px 0 0 }
    .item-tab.active::after,.graph-tabs button.active::after{ content:""; position:absolute;
      left:10px; right:10px; bottom:0; height:2.5px; background:var(--acc); border-radius:2px 2px 0 0 }
    .item-tab-badge{ font-size:10.5px; font-weight:700; color:var(--ink3);
      font-variant-numeric:tabular-nums; min-width:46px; text-align:right;
      padding:0; border-radius:0; background:none }
    .item-tab.active .item-tab-badge{ color:var(--acc); background:none }
    .item-tab-empty{ color:var(--ink3); opacity:.55 }

    .pill{ display:inline-flex; align-items:center; height:26px; padding:2px;
      border-radius:8px; background:var(--bg); flex:0 0 auto }
    .pill button{ height:22px; padding:0 12px; border:0; border-radius:6px; background:none;
      font-size:11.5px; font-weight:700; color:var(--ink2); white-space:nowrap }
    .pill button.active{ background:#fff; color:var(--acc-d); box-shadow:0 1px 2px rgba(20,40,70,.10) }
    .filter-chip{ height:22px; min-height:0; padding:0 12px; border:0; border-radius:6px;
      background:none; font-size:11.5px; font-weight:700; color:var(--ink2) }
    .filter-chip.active{ background:#fff; color:var(--acc-d);
      box-shadow:0 1px 2px rgba(20,40,70,.10); border:0 }
    /* FT TEMP. 은 알약 배경 대신 탭과 같은 밑줄로 표시한다 */
    .temp-filter-group .filter-chip{ height:40px; border-radius:0; padding:0 12px;
      position:relative; font-size:12.5px; min-width:0 }
    .temp-filter-group .filter-chip.active{ background:none; box-shadow:none; color:var(--acc-d) }
    .temp-filter-group .filter-chip.active::after{ content:""; position:absolute;
      left:10px; right:10px; bottom:0; height:2.5px; background:var(--acc);
      border-radius:2px 2px 0 0 }
    .readout-toggle,.filter-check{ height:26px; min-height:0; padding:0 4px; border:0; background:none;
      font-size:11.5px; font-weight:700; color:var(--ink2) }
    .readout-toggle input,.filter-check input{ accent-color:var(--acc) }

    .panel{ background:#fff; border:1px solid var(--line); border-radius:11px; box-shadow:none;
      display:flex; flex-direction:column; min-height:0; overflow:hidden }
    .ptabs{ flex:0 0 auto; display:flex; height:40px; background:#fafcfe;
      border-bottom:1px solid var(--line) }
    .pt{ display:inline-flex; align-items:center; gap:7px; padding:0 18px; border:0; background:none;
      font-size:12.5px; font-weight:700; color:var(--ink2); white-space:nowrap }
    .pt+.pt{ border-left:1px solid var(--line2) }
    .pt.active{ background:#fff; color:var(--acc-d); box-shadow:inset 0 2.5px 0 var(--acc) }
    .pt .c{ font-size:10.5px; font-weight:800; color:var(--ink3); font-variant-numeric:tabular-nums }
    .pt.active .c{ color:var(--acc) }
    .pt .tab-count-badge,.pt .fail-count-badge{ font-size:10.5px; font-weight:800; color:var(--ink3);
      font-variant-numeric:tabular-nums; margin-left:4px; padding:0; background:none; border-radius:0 }
    .pt.active .tab-count-badge,.pt.active .fail-count-badge{ color:var(--acc) }
    .ptool{ flex:0 0 auto; display:flex; align-items:center; gap:10px; height:38px; padding:0 12px;
      border-bottom:1px solid var(--line2) }
    .ptool .r{ margin-left:auto; display:flex; align-items:center; gap:8px }
    .chead{ flex:0 0 auto; display:flex; align-items:center; gap:10px; height:40px; padding:0 14px;
      border-bottom:1px solid var(--line2); background:none }
    .chead h2,.chead h3{ margin:0; font-size:12.5px; font-weight:800; color:var(--ink); white-space:nowrap }
    .chead .s{ font-size:11px; color:var(--ink3) }
    /* R-056: 다이 맵 설정 줄 — 패널 헤더의 "설정" 을 누르면 펼쳐진다. */
    .wafer-setup-btn{ margin-left:auto; height:24px; padding:0 10px; font-size:11px }
    .wafer-setup{ flex:0 0 auto; display:flex; flex-wrap:wrap; gap:8px 14px; align-items:flex-end;
      padding:10px 14px; border-bottom:1px solid var(--line2); background:#fbfdff }
    /* display:flex 가 UA 의 [hidden]{display:none} 을 이겨서 설정 줄이 항상 보였다. */
    .wafer-setup[hidden]{ display:none }
    .wafer-field{ display:flex; flex-direction:column; gap:3px; font-size:10.5px;
      font-weight:600; color:var(--ink2) }
    .wafer-field-wide{ flex:1 1 260px; min-width:220px }
    .wafer-field input,.wafer-field select{ height:26px; padding:0 8px; font-size:11.5px;
      border:1px solid var(--line); border-radius:6px; background:#fff; color:var(--ink);
      min-width:0; width:150px }
    .wafer-field input:focus,.wafer-field select:focus{ outline:none; border-color:var(--acc) }
    .wafer-file{ display:flex; gap:6px; align-items:center }
    .wafer-file input{ flex:1 1 auto; width:auto; color:var(--ink2) }
    .wafer-file .gbtn{ height:26px; padding:0 10px; font-size:11px; flex:0 0 auto }
    .wafer-setup-note{ flex:1 1 100%; font-size:10.5px; color:var(--ink3); line-height:1.5 }
    .wafer-setup-note.bad{ color:var(--neg) }
    /* R-027: 이상 카드에 샘플 수를 작게 병기한다 (항목 수가 주, 샘플 수가 보조). */
    .summary-card-sub{ font-size:11px; font-weight:600; color:var(--ink3) }
    /* R-026: 기준 탭은 화면 전체의 필터 스위치다. 노트는 이동량 기준에서 몇 건이 빠졌는지. */
    #detailBasisBar, #failBasisBar{ flex:0 0 auto }
    /* R-033: .pill 의 display:inline-flex 가 브라우저 기본 [hidden]{display:none} 을 이겨서
       두 바가 동시에 보였다(우선순위가 같으면 작성자 스타일이 이긴다). ID+속성 선택자로
       확실히 눌러준다 — 안 그러면 현재 탭과 무관한 바가 떠서 눌러도 안 먹는 것처럼 보인다. */
    #detailBasisBar[hidden], #failBasisBar[hidden]{ display:none !important }
    /* R-035: 기준 바가 .chead(선택 항목 상세) 를 떠나 결과 패널 툴바로 올라갔다.
       .chead .s 후손 선택자를 더는 못 타므로 글자 크기를 여기서 직접 준다.
       툴바 폭이 모자라면 노트만 줄어들게 한다 — 버튼은 절대 줄지 않는다. */
    #shiftGateNote{ font-size:11px; color:var(--ink3); white-space:nowrap;
      flex:0 1 auto; min-width:0; overflow:hidden; text-overflow:ellipsis }
    #shiftGateNote.is-on{ color:var(--acc-d) }
    /* R-073: Post Only 안내 — 비어 있으면 자리를 차지하지 않는다. */
    #postOnlyNote{ font-size:11px; color:#8a5a00; white-space:nowrap; display:none }
    #postOnlyNote.is-on{ display:inline-flex; align-items:center; gap:4px }
    .gbtn{ height:28px; padding:0 12px; border-radius:8px; border:1px solid var(--line);
      background:#fff; font-size:11.5px; font-weight:700; color:var(--ink2) }
    .gbtn:hover{ border-color:var(--acc-b); color:var(--acc-d); background:var(--acc-s) }

    .table-wrap{ flex:1 1 auto; min-height:0; overflow:auto;
      background:linear-gradient(to left,rgba(28,37,52,.05),rgba(28,37,52,0) 20px) right center/20px 100% no-repeat;
      background-attachment:local,scroll }
    table{ border-collapse:separate; border-spacing:0; width:max-content; min-width:100%; font-size:11.5px }
    th{ position:sticky; top:0; z-index:2; background:#fafcfe; color:var(--ink2);
      font-weight:700; font-size:10.5px; letter-spacing:.02em; padding:8px 10px;
      text-align:center; white-space:nowrap; border:0; border-bottom:1px solid var(--line);
      box-shadow:0 1px 0 var(--line); cursor:pointer; user-select:none }
    td{ padding:6.5px 10px; text-align:center; white-space:nowrap; border:0;
      border-bottom:1px solid var(--line2); font-variant-numeric:tabular-nums; color:var(--ink) }
    td.item,td.over-item{ text-align:left; font-weight:600 }
    tbody tr:nth-child(even) td{ background:none }
    tbody tr:hover td{ background:#fafcfe }
    tr.active td,td.over-item.active,td.over-sample.active{ background:var(--acc-s); box-shadow:none }
    #overSampleTable td.over-sample{ cursor:pointer; text-decoration:underline; text-underline-offset:2px }
    tr.active td:first-child{ box-shadow:inset 2.5px 0 0 var(--acc) }
    td.sigma-fail{ background:none; color:var(--neg); font-weight:800 }

    /* 그래프 5종(Wafer Map 포함)은 탭으로 하나만 표시 — R-070 */
    .chart-panel,.diff-cdf-panel,.ppf-panel,.scatter-panel,.wafer-panel{
      display:none; flex:1 1 0; min-height:0 }
    .chart-panel.active-graph,.diff-cdf-panel.active-graph,
    .ppf-panel.active-graph,.scatter-panel.active-graph,
    .wafer-panel.active-graph{ display:flex }

    #detailPanelMeta.is-loading{ color:var(--acc); opacity:.85 }

    /* 그래프에서 뺀 샘플이 있다는 표시. 체크해놓고 잊으면 "왜 점이 안 보이지"가 된다. */
    .graph-exclude-note{ display:none; margin-left:10px; font-size:11.5px; color:#B26A00;
      background:#FFF4E0; border:1px solid #F0C987; border-radius:10px; padding:1px 8px }
    .graph-exclude-note.on{ display:inline-flex; align-items:center; gap:6px }
    .graph-exclude-note button{ border:0; background:none; color:#8A5200; font-size:11.5px;
      text-decoration:underline; cursor:pointer; padding:0 }

    /* ── 선택 항목 상세 표: 열 폭 고정 ─────────────────────────
       예전에는 본창에만 table-layout 지정이 없어서 브라우저가 내용 길이에 맞춰
       매번 열 폭을 다시 계산했다. 그래서 상단 표에서 항목을 바꿀 때마다 상세 표의
       열이 좌우로 흔들렸다(실측 최대 11px, 실제 데이터에서는 더 큼).
       새 창에는 이미 같은 규칙이 있었는데 본창에는 빠져 있었다.
       detailColumns() 는 pass·fail 모드 모두 항상 13열을 반환한다.
       ★ 열을 추가하면 아래 nth-child 폭도 함께 고쳐야 한다(합이 100%). */
    .detail-panel .table-wrap{ overflow-x:hidden }
    #detailTable{ width:100%; min-width:0; table-layout:fixed }
    #detailTable th, #detailTable td{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
    #detailTable th{ line-height:1.15; white-space:normal; word-break:keep-all }
    /* 열 폭은 R-023 부터 표시 중인 열에 맞춰 JS(detailColumnWidths)가 계산한다.
       열을 켜고 끌 수 있게 되면서 nth-child 고정 규칙으로는 감당이 안 된다. */

    /* ── 샘플 기준 표: 열 폭 고정 ──────────────────────────────
       이 표는 열 개수가 데이터에 따라 달라진다(한 샘플이 가진 최대 항목 수).
       기본 `table{ min-width:100% }` 때문에 열이 적은 Fail 탭에서는 남는 폭을
       열들이 나눠 가져, 같은 표인데도 Abnormal Pass 탭보다 훨씬 넓어 보였다.
       폭을 고정해 열 개수와 무관하게 두 탭이 같은 모양이 되게 한다.
       잘린 이름은 renderOverSampleTable() 이 title 로 전체를 보여준다. */
    #overSampleTable{ table-layout:fixed; width:max-content; min-width:0 }
    #overSampleTable th, #overSampleTable td{
      width:220px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
    #overSampleTable th:first-child, #overSampleTable td:first-child{ width:88px }
    /* R-031: 항목 수 열. 숫자라 좁게 두고 오른쪽 정렬한다. */
    #overSampleTable th:nth-child(2), #overSampleTable td:nth-child(2){ width:84px }
    #overSampleTable td.over-count{ text-align:right; padding-right:14px; color:var(--ink2) }

    /* ══════════════════════════════════════════════════════════════════
       R-060 리디자인 — 디자인 토큰 / 3분할 골격 / 조건 패널
       source-order 로 위 정의를 덮는다 (기존 규칙은 manager·fs·report·
       Pre/Post 새 창·결과 새 창이 아직 쓰고 있어 지우지 않는다).
       ══════════════════════════════════════════════════════════════════ */
    :root{
      --r-bg:#F2F3F0; --r-card:#FFFFFF; --r-soft:#F7F8F6; --r-seg:#F0F1EE;
      --r-ink:#14161B; --r-ink2:#3D434D; --r-ink3:#5E6571; --r-ink4:#8A909A;
      --r-line:#E3E5E1; --r-line-in:#D3D6D1; --r-line-row:#EEF0EC;
      --r-acc:#2747D4; --r-acc-d:#1A33A3; --r-acc-s:#EDF0FD;
      --r-warn-s:#FFF4E4; --r-warn-t:#8A4305; --r-warn-l:#F3D3A6;
      --r-ok-s:#F2FAF5; --r-ok-b:#DDF2E5; --r-ok-t:#1C6B43;
      --r-neg:#7F93B2; --r-pos:#D2612C;
      --r-sans:"IBM Plex Sans KR","Pretendant","Pretendard","맑은 고딕","Malgun Gothic",system-ui,sans-serif;
      --r-mono:"IBM Plex Mono","D2Coding",Consolas,"Courier New",monospace;
      /* 기존 변수도 새 값으로 맞춰 둔다 — 200곳 넘게 참조 중이라 이름을 갈지 않는다 */
      --bg:var(--r-bg); --panel:var(--r-card); --line:var(--r-line); --line2:var(--r-line-row);
      --ink:var(--r-ink); --ink2:var(--r-ink3); --ink3:var(--r-ink4);
      --acc:var(--r-acc); --acc-d:var(--r-acc-d); --acc-s:var(--r-acc-s); --acc-b:#C6D0F5;
      --muted:var(--r-ink3); --text:var(--r-ink);
      --neg:#C0392B; --pos:var(--r-ok-t); --warn:var(--r-warn-t);
    }
    body{ font-family:var(--r-sans); background:var(--r-bg); color:var(--r-ink); font-size:13px; }
    main{ padding:0; max-width:none; }
    .app-shell{ display:block; min-height:100vh; background:var(--r-bg); }
    .content{ display:flex; flex-direction:column; min-height:100vh; padding:0; gap:0; }

    /* ── 상단 헤더 ─────────────────────────────────────────── */
    .appbar{ flex:0 0 auto; display:flex; align-items:center; gap:12px; height:56px;
      padding:0 16px; background:#14161B; color:#fff; border:0; }
    .ab-logo{ width:34px; height:34px; flex:0 0 auto; border-radius:8px; background:var(--r-acc);
      display:inline-flex; align-items:center; justify-content:center }
    .ab-logo svg{ width:20px; height:20px }
    .ab-id{ display:flex; flex-direction:column; gap:1px; margin-right:4px }
    .ab-id b{ font-size:15px; font-weight:700; letter-spacing:-.01em; color:#fff }
    .ab-id small{ font-size:11px; font-family:var(--r-mono); color:#9AA1AC }
    .ab-crumb{ font-size:13px; color:#C9CDD4; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
      min-width:0; flex:0 1 auto }
    .ab-crumb b{ color:#fff; font-weight:600 }
    .ab-state{ flex:0 0 auto; display:inline-flex; align-items:center; gap:6px; height:24px;
      padding:0 10px; border-radius:999px; background:#1E3A2C; color:#8FE0B2;
      font-size:11.5px; font-weight:600 }
    .ab-state::before{ content:""; width:6px; height:6px; border-radius:50%; background:#49C97F }
    /* R-074: 분석 중 문구가 바뀌어도 영역이 흔들리지 않게 폭을 고정한다.
       tabular-nums 는 1% -> 2% 처럼 자릿수가 바뀔 때 글자가 밀리지 않게 한다. */
    .ab-state{ min-width:206px; justify-content:flex-start }
    .ab-state-text{ font-variant-numeric:tabular-nums; white-space:nowrap;
      overflow:hidden; text-overflow:ellipsis; flex:1 1 auto }
    .ab-bar{ flex:0 0 auto; width:54px; height:4px; border-radius:2px; overflow:hidden;
      background:rgba(255,255,255,.18); display:none }
    .ab-bar.on{ display:block }
    .ab-bar>i{ display:block; height:100%; width:0; background:#E0A33A; transition:width .12s linear }
    .ab-state.st-warn{ background:#3A3020; color:#E8C98A } .ab-state.st-warn::before{ background:#E0A33A }
    .ab-state.st-err{ background:#3A2322; color:#F0A6A1 } .ab-state.st-err::before{ background:#D9534F }
    /* R-081: 조건 패널의 초록 상자를 없애면서 마지막 분석 시각만 상태바 옆으로 옮겼다. */
    .ab-last{ flex:0 0 auto; display:inline-flex; align-items:center; gap:6px; white-space:nowrap;
      font-size:11.5px; font-weight:600; color:#9AA1AC }
    .ab-last b{ font-family:var(--r-mono); font-weight:600; color:#C9CDD4;
      font-variant-numeric:tabular-nums }
    .ab-actions{ margin-left:auto; display:flex; align-items:center; gap:8px; flex:0 0 auto }
    .ab-btn{ display:inline-flex; align-items:center; gap:7px; height:36px; padding:0 14px;
      border-radius:8px; border:1px solid #3A3D45; background:transparent; color:#E8EAED;
      font-family:inherit; font-size:12.5px; font-weight:600; cursor:pointer }
    .ab-btn svg{ width:16px; height:16px; flex:0 0 auto }
    .ab-btn:hover:not(:disabled){ background:#22252C }
    .ab-btn.light{ background:#F2F3F0; color:#14161B; border-color:#F2F3F0 }
    .ab-btn.light:hover:not(:disabled){ background:#fff }
    .ab-btn:disabled{ opacity:.45; cursor:default }

    /* ── 3분할 ────────────────────────────────────────────── */
    .workspace{ flex:1 1 auto; display:grid; grid-template-columns:272px minmax(0,1fr);
      align-items:stretch; min-height:0 }
    /* 접으면 48px 레일만 남긴다 — 0 으로 줄이면 펴는 버튼까지 사라진다. */
    .workspace.folded{ grid-template-columns:48px minmax(0,1fr) }
    .workspace.folded .sp-body{ display:none }
    .workspace.folded .sp-head{ flex-direction:column; height:auto; gap:10px; padding:12px 0 }
    .workspace.folded .sp-fold{ margin:0 auto }
    .workspace.folded .sp-fold svg{ transform:scaleX(-1) }
    .sidepanel{ background:#fff; border-right:1px solid var(--r-line); display:flex;
      flex-direction:column; min-height:0; overflow:auto }
    .resultarea{ display:none; min-width:0; padding:16px; gap:16px; flex-direction:column; background:var(--r-bg) }
    .resultarea.active{ display:flex }
    .view{ display:none } .view.active{ display:block }
    #rdaView.view.active{ display:flex }

    /* ── 왼쪽 조건 패널 ────────────────────────────────────── */
    /* R-081: 제목 줄을 없애고 접기 버튼만 남겼다 — 줄 높이도 56 -> 44px 로 줄인다. */
    .sp-head{ flex:0 0 auto; display:flex; align-items:center; gap:9px; height:44px; padding:0 16px }
    .sp-fold{ margin-left:auto; width:30px; height:30px; display:inline-flex; align-items:center;
      justify-content:center; border:1px solid var(--r-line); border-radius:8px; background:#fff;
      color:var(--r-ink3); cursor:pointer; padding:0 }
    .sp-fold svg{ width:17px; height:17px }
    .sp-fold:hover{ background:var(--r-soft) }
    .sp-body{ flex:1 1 auto; display:flex; flex-direction:column; gap:12px; padding:4px 16px 16px; min-height:0 }
    .sp-label{ font-size:11px; font-weight:700; letter-spacing:.08em; color:var(--r-ink3);
      display:flex; align-items:center; gap:6px }
    .sp-label svg{ width:14px; height:14px }
    .sp-div{ height:1px; background:var(--r-line); margin:2px 0 }
    .sp-grid{ display:grid; grid-template-columns:1fr 1fr; gap:10px }
    .sp-grid .field{ display:flex; flex-direction:column; gap:5px; min-width:0 }
    .sp-grid .field.wide{ grid-column:1 / -1 }
    .sp-grid label{ font-size:12px; font-weight:600; color:var(--r-ink2) }
    .sp-grid input,.sp-grid select{ height:36px; width:100%; min-width:0; padding:0 10px;
      border:1px solid var(--r-line-in); border-radius:8px; background:#fff; color:var(--r-ink);
      font-family:inherit; font-size:13px }
    .sp-grid select:invalid,.sp-grid select option[value=""]{ color:var(--r-ink4) }
    .sp-grid input:focus,.sp-grid select:focus{ outline:none; border-color:var(--r-acc);
      box-shadow:0 0 0 3px rgba(39,71,212,.12) }
    .sp-check{ display:flex; align-items:center; gap:9px; height:36px; padding:0 12px;
      border-radius:8px; background:var(--r-soft); font-size:13px; font-weight:600; color:var(--r-ink2);
      cursor:pointer }
    .sp-check input{ width:16px; height:16px; accent-color:var(--r-acc); margin:0 }
    .sp-run{ display:flex; flex-direction:column; gap:8px; border:0; padding:0; background:none }
    .sp-go{ display:flex; align-items:center; justify-content:center; gap:8px; width:100%; height:44px;
      border:0; border-radius:8px; background:var(--r-acc); color:#fff;
      font-family:inherit; font-size:14px; font-weight:700; cursor:pointer }
    .sp-go svg{ width:17px; height:17px }
    .sp-go:hover:not(:disabled){ background:var(--r-acc-d) }
    .sp-go:disabled{ opacity:.5; cursor:default }
    .sp-runrow{ display:grid; grid-template-columns:1fr 1.45fr; gap:8px }
    /* R-082: 패널 맨 아래 결과물 버튼 줄. sp-gap 뒤에 있어 패널 바닥에 붙는다. */
    .sp-outrow{ display:grid; grid-template-columns:1fr; gap:8px; margin-top:4px }
    .sp-sub{ display:inline-flex; align-items:center; justify-content:center; gap:6px; height:38px;
      padding:0 10px; border:1px solid var(--r-line-in); border-radius:8px; background:#fff;
      color:var(--r-ink2); font-family:inherit; font-size:12px; font-weight:600; cursor:pointer;
      line-height:1.2; text-align:center }
    .sp-sub svg{ width:15px; height:15px; flex:0 0 auto }
    .sp-sub:hover:not(:disabled){ background:var(--r-soft) }
    .sp-sub:disabled{ color:var(--r-ink4); background:var(--r-soft); cursor:default }
    .sp-sub.sm{ height:28px; font-size:11.5px; padding:0 10px; flex:0 0 auto }
    /* ---- R-080 데이터 저장 창 ---- */
    .sv-mask{ position:fixed; inset:0; z-index:90; display:flex; align-items:center; justify-content:center;
      background:rgba(15,20,32,.45); padding:24px }
    .sv-mask[hidden]{ display:none }
    .sv-box{ display:flex; flex-direction:column; width:min(720px,100%); max-height:100%;
      background:#fff; border-radius:12px; box-shadow:0 18px 48px rgba(15,20,32,.3); overflow:hidden }
    .sv-head{ display:flex; align-items:center; gap:10px; padding:14px 16px; border-bottom:1px solid var(--r-line) }
    .sv-head b{ font-size:14px; color:var(--r-ink) }
    .sv-head .sv-sub{ font-size:12px; color:var(--r-ink3); font-weight:500 }
    .sv-x{ margin-left:auto; width:28px; height:28px; border:0; border-radius:7px; background:none;
      color:var(--r-ink3); font-size:19px; line-height:1; cursor:pointer }
    .sv-x:hover{ background:var(--r-soft) }
    .sv-body{ padding:14px 16px; overflow:auto; display:flex; flex-direction:column; gap:10px }
    .sv-grid{ display:grid; grid-template-columns:1fr 1fr; gap:10px }
    .sv-grid .field{ display:flex; flex-direction:column; gap:5px; min-width:0 }
    .sv-grid .field.wide{ grid-column:1 / -1 }
    .sv-grid label{ font-size:12px; font-weight:600; color:var(--r-ink2) }
    .sv-grid input,.sv-grid select{ height:36px; width:100%; min-width:0; padding:0 10px;
      border:1px solid var(--r-line-in); border-radius:8px; background:#fff; color:var(--r-ink);
      font-family:inherit; font-size:13px }
    .sv-grid input:focus,.sv-grid select:focus{ outline:none; border-color:var(--r-acc);
      box-shadow:0 0 0 3px rgba(39,71,212,.12) }
    /* R-094: Rel. Type 드롭다운 오른쪽 Plan 버튼. 시험 조건 입력 창은 저장 창 위에 떠야 한다. */
    .sv-inline{ display:flex; gap:6px; align-items:center; min-width:0 }
    .sv-inline select{ flex:1 1 auto }
    .sv-inline .sp-sub.sm{ height:36px; padding:0 14px }
    #conditionModal{ z-index:95 }
    .sv-filehead{ display:flex; align-items:center; gap:8px }
    .sv-filehead .sp-label{ margin:0 }
    .sv-fileacts{ margin-left:auto; display:flex; gap:6px }
    .sv-files{ display:flex; flex-direction:column; gap:6px; min-height:56px; max-height:230px; overflow:auto;
      padding:8px; border:1px dashed var(--r-line-in); border-radius:8px; background:var(--r-soft) }
    .sv-empty{ margin:auto; font-size:12px; color:var(--r-ink4) }
    /* 한 줄에 Pre/Post · 파일명 · 해석 · 빼기 네 칸. 칸 수가 모자라면 빼기 버튼이
       다음 줄로 넘어가 줄 높이가 두 배가 된다. */
    .sv-file{ display:grid; grid-template-columns:auto minmax(0,1fr) auto auto; align-items:center;
      gap:4px 10px; padding:7px 8px; border:1px solid var(--r-line-in); border-radius:7px; background:#fff }
    .sv-kind{ display:inline-flex; border:1px solid var(--r-line-in); border-radius:6px; overflow:hidden }
    .sv-kind button{ height:24px; padding:0 9px; border:0; background:#fff; color:var(--r-ink3);
      font-family:inherit; font-size:11px; font-weight:700; cursor:pointer }
    .sv-kind button.active{ background:var(--r-acc); color:#fff }
    .sv-fname{ min-width:0; font-size:12px; color:var(--r-ink); word-break:break-all }
    .sv-fnote{ font-size:11.5px; color:var(--r-ink3); white-space:nowrap }
    .sv-warn{ grid-column:2 / -1; font-size:11.5px; color:#b26b00 }
    /* R-100: 줄마다 FT Temp.·항목·Read-out 을 받고 저장될 이름을 보여준다 */
    .sv-fset{ grid-column:2 / -1; display:flex; flex-wrap:wrap; gap:4px 6px; align-items:center }
    .sv-fset select,.sv-fset input{ height:24px; border:1px solid var(--r-line-in); border-radius:6px;
      background:#fff; color:var(--r-ink); font-family:inherit; font-size:11.5px; padding:0 5px }
    .sv-fset select:focus,.sv-fset input:focus{ outline:none; border-color:var(--r-acc) }
    .sv-fset .k{ color:var(--r-ink3); font-size:11px }
    .sv-fset input.na{ background:var(--r-soft); color:var(--r-ink3); text-align:center }
    .sv-newname{ grid-column:2 / -1; font-size:11.5px; color:var(--r-ink2); word-break:break-all }
    .sv-newname b{ color:var(--r-ink) }
    .sv-del{ width:24px; height:24px; border:0; border-radius:6px; background:none; color:var(--r-ink4);
      font-size:16px; line-height:1; cursor:pointer }
    .sv-del:hover{ background:var(--r-soft); color:var(--r-ink2) }
    /* ---- R-087 시험 조건 입력 ---- */
    .cd-box{ width:min(1480px,96vw) }
    /* R-108: 예전에 'width:100%' 가 칸을 짓눌러 S/S 의 58px 짜리 칸이 18px 로 잘렸다.
       원인은 전역 input[type=text]{width:100%} 이라 칸이 끝없이 줄어든 것이었고 아래에서
       풀었다. 칸폭이 최소폭을 잡아 주므로 100% 로 두어도 눌리지 않고, 자리가 모자라면
       머리글이 먼저 줄바꿈한다 (max-content 는 줄바꿈을 못 해 표가 창을 넘는다). */
    #cdBody{ min-width:0; overflow-x:auto; padding-bottom:2px }
    .cd-table{ width:100%; border-collapse:collapse; font-size:12px }
    .cd-table th,.cd-table td{ border:1px solid var(--r-line-in); padding:6px 8px; vertical-align:middle }
    .cd-table th{ background:var(--r-soft); font-weight:700; white-space:nowrap }
    .cd-item{ font-weight:700; color:var(--r-ink); white-space:nowrap }
    .cd-item small{ display:block; font-weight:500; color:var(--r-ink3); font-size:11px }
    /* R-108: 칸 이름은 둘째 머리글 줄에 있고, 각 줄은 그 열에 맞춰 떨어진다. */
    /* R-108(정정): 조건 칸은 한 열 안에서 나란히 흐르고, 자리가 모자라면 다음 줄로
       접힌다. 칸 하나는 '라벨 값 단위' 한 덩어리라 그 안에서는 끊기지 않는다. */
    .cd-fields{ display:flex; flex-wrap:wrap; gap:6px 14px; align-items:center }
    .cd-modes{ display:inline-flex; gap:7px; white-space:nowrap }
    /* R-110: 드롭다운 + '직접입력'. 고른 뒤에야 글자 칸이 붙는다. */
    .cd-table select.cd-pick{ max-width:190px }
    .cd-typed[hidden]{ display:none }
    .cd-modes label{ display:inline-flex; align-items:center; gap:2px; font-weight:500 }
    /* R-109: 여러 항목이 같이 쓰는 칸은 표 위에 한 번만. */
    .cd-common{ display:flex; flex-wrap:wrap; align-items:center; gap:7px 14px;
      background:var(--r-acc-s); border:1px solid #C6D0F5; border-radius:8px;
      padding:8px 12px; margin-bottom:10px; font-size:12px }
    .cd-common b{ font-weight:700 }
    .cd-common input{ height:26px; padding:0 6px; border:1px solid var(--r-line-in);
      border-radius:6px; font:inherit; background:#fff }
    .cd-f{ display:inline-flex; align-items:center; gap:5px; white-space:nowrap }
    .cd-f label{ color:var(--r-ink2); font-weight:600 }
    .cd-f .unit{ color:var(--r-ink3) }
    .cd-table input,.cd-table select{ height:26px; padding:0 6px; border:1px solid var(--r-line-in);
      border-radius:6px; background:#fff; color:var(--r-ink); font-family:inherit; font-size:12px }
    /* R-108: 이 페이지에는 전역으로 input[type=text]{width:100%} 와 select{min-width:240px}
       이 걸려 있다. 둘 다 .cd-num(0,1,0) 과 인라인 폭을 이겨 버려 '125' 가 '12!' 로 잘리고
       LU 의 Ta 가 240px 로 벌어졌다. 조건표 안에서만 풀어 칸이 제 폭을 갖게 한다. */
    .cd-table input[type="text"],.cd-common input[type="text"]{ width:auto }
    .cd-table select,.cd-common select{ min-width:0 }
    .cd-table input.cd-num{ width:58px }
    .cd-table input:focus,.cd-table select:focus{ outline:none; border-color:var(--r-acc) }
    .cd-table input[readonly]{ background:var(--r-soft); color:var(--r-ink3) }
    .cd-num{ width:58px; text-align:center }
    /* R-089: 항목별 체크박스 — 이 Lot 에서 그 시험을 하는지 */
    .cd-table input[type=checkbox]{ height:15px; width:15px; padding:0; accent-color:var(--r-acc) }
    .cd-chk{ width:34px; text-align:center }
    .cd-table tr.cd-off .cd-item,.cd-table tr.cd-off .cd-fields,
    .cd-table tr.cd-off .cd-num{ opacity:.45 }
    .cd-val{ width:92px }                 /* R-108 이후 칸폭은 내용에 맞춰 덮어쓴다 */
    .cd-note{ color:var(--r-ink3); font-size:11.5px }
    .cd-dur{ color:var(--r-ink3); font-size:11.5px; white-space:pre-line; max-width:210px }
    .cd-hint{ color:#b26b00 }
    /* R-105: 항목 추가 */
    .cd-add{ margin-top:12px; padding:10px 12px; border:1px solid var(--r-line-in);
      border-radius:8px; background:var(--r-soft) }
    .cd-addrow{ display:flex; flex-wrap:wrap; gap:8px 12px; align-items:flex-end }
    .cd-addrow label{ display:flex; flex-direction:column; gap:3px; font-size:11.5px; color:var(--r-ink2) }
    .cd-addrow input[type=text],.cd-addrow select{ height:26px; padding:0 6px;
      border:1px solid var(--r-line-in); border-radius:6px; background:#fff; font-size:12px }
    .cd-addrow .cd-addchk{ flex-direction:row; align-items:center; gap:5px; height:26px }
    .cd-del{ border:0; background:none; color:var(--r-ink3); cursor:pointer; font-size:14px; line-height:1 }
    .cd-del:hover{ color:#c0392b }
    /* R-097: 시험 등록 / 데이터 저장 탭 */
    .sp-pair{ display:flex; gap:6px }
    .sp-pair .sp-sub{ flex:1 1 0; min-width:0; padding:0 8px }
    .sv-regrow{ display:flex; align-items:center; gap:10px; margin-bottom:8px }
    .sv-regnote{ color:var(--r-ink3); font-size:12px }
    .sv-reghelp{ margin:0 0 10px; color:var(--r-ink3); font-size:12px; line-height:1.6 }
    .sv-reghelp b{ color:var(--r-ink2) }
    .sv-plan{ padding:10px 12px; border:1px solid var(--r-line-in); border-radius:8px;
      background:var(--r-soft); font-size:12px; color:var(--r-ink2); line-height:1.6 }
    .sv-plan b{ color:var(--r-ink) }
    .sv-plan .sv-path{ color:var(--r-ink3); font-size:11.5px; word-break:break-all }
    .sv-plan .sv-err{ color:#c0392b; font-weight:600 }
    .sv-foot{ display:flex; align-items:center; gap:8px; padding:12px 16px; border-top:1px solid var(--r-line) }
    .sv-foot .sv-msg{ margin-right:auto; font-size:12px; color:var(--r-ink3) }
    .sv-foot .sp-go{ width:auto; height:38px; padding:0 20px; font-size:13px }
    .status-pill{ display:inline-flex; align-items:center; gap:5px; height:22px; padding:0 9px;
      border-radius:999px; background:var(--r-ok-b); color:var(--r-ok-t);
      font-size:11.5px; font-weight:700; border:0 }
    .status-pill.st-warn{ background:var(--r-warn-s); color:var(--r-warn-t) }
    .status-pill.st-err{ background:#FDE8E7; color:#9B2C22 }
    .sp-gap{ flex:1 1 auto; min-height:8px }
    .sp-pathlabel{ margin-top:0 }
    .sp-path{ display:flex; align-items:flex-start; gap:8px; padding:9px 10px; border-radius:8px;
      background:var(--r-soft); border:1px solid var(--r-line) }
    .sp-path .pathtxt{ flex:1 1 auto; min-width:0; font-family:var(--r-mono); font-size:11.5px;
      color:var(--r-ink2); word-break:break-all; line-height:1.45; background:none; padding:0; border:0 }

    /* ── 결과 영역 공통 카드 ──────────────────────────────── */
    .resultarea .panel,.ra-tabs{ background:var(--r-card); border:1px solid var(--r-line);
      border-radius:12px; box-shadow:none; overflow:hidden }
    .resultarea .chead{ height:46px; padding:0 14px; border-bottom:1px solid var(--r-line);
      display:flex; align-items:center; gap:10px; background:#fff }
    .resultarea .chead h2{ font-size:13.5px; font-weight:700; color:var(--r-ink) }

    /* 시험 항목 탭 줄 */
    .ra-tabs{ flex:0 0 auto; padding:0 14px }
    .ra-tabs .analysis-filter-bar{ display:flex; align-items:center; gap:14px; min-height:56px }
    .ra-tabs .crow{ padding:0; gap:10px; border:0; min-height:56px }
    .ra-tabs .crow+.crow{ border-top:0; margin-left:auto }
    .ra-tabs .item-tabs{ gap:2px; height:auto; flex-wrap:nowrap; overflow-x:auto }
    .item-tab{ height:36px; padding:0 13px; border-radius:8px; gap:7px;
      font-size:12.5px; font-weight:700; color:var(--r-ink2); background:none }
    .item-tab:hover:not(:disabled):not(.active){ background:var(--r-soft) }
    /* R-076: 신뢰성 항목 탭의 선택 표시를 음영에서 밑줄로 바꾼다.
       밑줄 색·모양은 배지 카드(.summary-card.picked::after)와 같게 맞춘다 —
       아래 가장자리 전체(left/right 0), 높이 3px, var(--r-acc), 모서리 둥글림 없음.
       그래프 탭(CDF·Diff. CDF…)은 요청 범위 밖이라 종전 알약 모양 그대로 둔다. */
    .graph-tabs button.active{ background:var(--r-ink); color:#fff; border-radius:8px }
    .graph-tabs button.active::after{ display:none }
    /* R-076 후속: 선택 표시는 밑줄 하나로만 한다 — 항목명 색은 바꾸지 않는다.
       (R-075 의 빨강/파랑이 선택했다고 사라지면 어느 항목에 Fail 이 있는지 놓친다.) */
    .item-tab.active{ background:none; color:var(--r-ink2); border-radius:8px 8px 0 0 }
    .item-tab.active::after{ content:""; position:absolute; left:0; right:0; bottom:0;
      height:3px; background:var(--r-acc); border-radius:0 }
    .item-tab-badge{ font-size:11px; font-weight:600; font-family:var(--r-mono); color:var(--r-ink4);
      background:none; padding:0 }
    .item-tab.active .item-tab-badge{ color:var(--r-ink4); background:none }
    /* R-075: 신뢰성 항목 탭 — 빨강(Fail 있음) / 노랑(데이터 없음) / 파랑(전부 Pass).
       Fail Data Analysis 탭에서만 켠다(.tabs-colored). Pass 쪽은 종전 회색 그대로. */
    .item-tab-empty,.item-tab:disabled{ color:var(--r-ink4) }
    .tabs-colored .item-tab-has-fail{ color:#B3261E }
    .tabs-colored .item-tab-has-fail .item-tab-badge{ color:#B3261E; background:#FDECEA }
    .tabs-colored .item-tab-all-pass{ color:#1F6FEB }
    .tabs-colored .item-tab-all-pass .item-tab-badge{ color:#1F6FEB; background:#E8F1FD }
    .tabs-colored .item-tab-empty,.tabs-colored .item-tab:disabled{ color:#9A6B00 }
    .tabs-colored .item-tab-empty .item-tab-badge{ color:#9A6B00; background:#FFF4D6 }
    /* 선택돼도 상태 색(빨/파)을 유지한다 — R-076 후속 */
    .temp-filter-group,.filter-chip{ font-family:inherit }
    /* FT TEMP. 은 라벨·Multi 체크가 같은 상자에 들어 있어 알약 배경을 씌우면
       라벨까지 칩처럼 보인다. 배경 없이 '밑줄 탭'으로 둔다. */
    .temp-filter-group{ display:inline-flex; align-items:center; gap:4px; padding:0;
      background:none; border-radius:0 }
    .temp-filter-group .lbl{ font-size:11px; font-weight:700; letter-spacing:.06em;
      color:var(--r-ink3); margin-right:6px }
    .filter-chip{ position:relative; height:36px; padding:0 13px; border-radius:0; border:0;
      background:none; font-size:12.5px; font-weight:600; color:var(--r-ink3) }
    .filter-chip:hover:not(.active){ color:var(--r-ink) }
    .filter-chip.active{ background:none; box-shadow:none; color:var(--r-ink) }
    .filter-chip.active::after{ content:""; position:absolute; left:4px; right:4px; bottom:0;
      height:2px; background:var(--r-acc); border-radius:2px }
    .temp-filter-group .filter-check{ display:inline-flex; align-items:center; gap:6px;
      margin-left:8px; font-size:12px; font-weight:600; color:var(--r-ink2) }
    .temp-filter-group .filter-check input{ width:15px; height:15px; accent-color:var(--r-acc) }

    /* KPI 줄 */
    .summary-strip{ flex:0 0 auto; display:flex; height:auto; min-height:0; margin:0;
      background:var(--r-card); border:1px solid var(--r-line); border-radius:12px; overflow:hidden }
    .summary-card{ flex:1 1 0; min-width:0; display:flex; flex-direction:column; align-items:flex-start;
      justify-content:center; gap:3px; padding:10px 16px; border:0;
      border-right:1px solid var(--r-line); border-radius:0; background:none }
    .summary-card:last-of-type{ border-right:0 }
    .summary-card-label{ font-size:11.5px; font-weight:600; color:var(--r-ink3); white-space:nowrap }
    .summary-card-value{ font-size:22px; font-weight:600; font-family:var(--r-mono);
      font-variant-numeric:tabular-nums; letter-spacing:-.02em; line-height:1.15; color:var(--r-ink) }
    .summary-card-flag{ background:var(--r-warn-s) }
    /* R-064: 누를 수 있는 카드 + 선택 표시 */
    .summary-card.pickable{ cursor:pointer; position:relative }
    .summary-card.pickable:hover{ background:var(--r-soft) }
    .summary-card.summary-card-flag.pickable:hover{ background:#FFEBD2 }
    .summary-card.picked{ background:var(--r-acc-s) }
    .summary-card.picked .summary-card-label{ color:var(--r-acc-d) }
    .summary-card.picked .summary-card-value{ color:var(--r-acc-d) }
    .summary-card.picked::after{ content:""; position:absolute; left:0; right:0; bottom:0;
      height:3px; background:var(--r-acc) }
    .summary-strip.filtered .summary-card:not(.picked) .summary-card-value{ opacity:.5 }
    .summary-card-flag .summary-card-label{ color:var(--r-warn-t) }
    .summary-card-flag .summary-card-value{ color:var(--r-warn-t) }

    /* ── 2 x 2 격자 ───────────────────────────────────────── */
    .grid{ display:grid; grid-template-columns:minmax(0,1.15fr) minmax(0,1fr);
      grid-template-rows:minmax(240px,1.25fr) minmax(0,1fr); grid-template-areas:none;
      gap:16px; flex:1 1 auto; min-height:0; align-items:stretch }
    /* R-070: 우측은 그래프 카드 하나가 두 행을 모두 쓴다 (종전 우하단 = Wafer Map). */
    .grid>.summary-panel{ grid-area:1 / 1 } .grid>.chart-card{ grid-area:1 / 2 / 3 / 3 }
    .grid>.detail-panel { grid-area:2 / 1 }
    .grid>.over-panel{ display:none }
    .summary-panel,.chart-card,.detail-panel{
      display:flex; flex-direction:column; min-height:0; min-width:0 }
    /* wafer-panel 은 탭이라 display 를 여기서 주면 안 된다 — 항상 보이게 된다. */
    .wafer-panel{ flex-direction:column; min-height:0; min-width:0 }
    .chart-card>.ctl{ flex:0 0 auto; border:0; border-radius:0; background:none;
      border-bottom:1px solid var(--r-line); min-height:0; height:auto }
    .chart-card .chart-panel,.chart-card .diff-cdf-panel,.chart-card .ppf-panel,
    .chart-card .scatter-panel,.chart-card .wafer-panel{
      border:0; border-radius:0; flex:1 1 auto; min-height:0 }

    @media (max-width:1100px){
      .workspace{ grid-template-columns:1fr }
      .sidepanel{ border-right:0; border-bottom:1px solid var(--r-line) }
      .grid{ grid-template-columns:1fr; grid-template-rows:none }
      .grid>.summary-panel,.grid>.chart-card,.grid>.detail-panel{
        grid-area:auto; min-height:340px }
    }
    /* ══════════════════════════════════════════════════════════════════
       R-060 (2) — 결과 영역 컨테이너 중립화 / 카드 내부 스타일
       ══════════════════════════════════════════════════════════════════ */
    #rdaView.view.active{ display:flex; flex-direction:column; gap:14px;
      padding:16px; min-width:0; min-height:0; overflow:auto; background:var(--r-bg) }
    body:not(.results-window) #rdaView .analysis-results-section{
      border:0; background:none; box-shadow:none; padding:0; overflow:visible;
      border-radius:0; display:flex; flex-direction:column; flex:1 1 auto; min-height:0 }
    body:not(.results-window) #rdaView .analysis-results-scroll{
      padding:0; background:none; display:flex; flex-direction:column; gap:14px;
      flex:1 1 auto; min-height:0; overflow:visible }
    body:not(.results-window) #rdaView #passResultsGrid:not(.results-hidden){
      flex:1 1 auto; min-height:560px }
    #rdaView .condition-summary-line{ display:none !important }

    /* ── 카드 머리 / 탭 / 알약 버튼 ───────────────────────── */
    .resultarea,.grid>.panel{ min-width:0 }
    .grid>.panel>h2,.grid>.panel>.chead{ flex:0 0 auto }
    .summary-panel>.ptabs{ flex:0 0 auto; display:flex; align-items:center; gap:2px;
      height:46px; padding:0 8px; border-bottom:1px solid var(--r-line); background:#fff }
    .summary-panel>.ptabs .pt{ height:46px; padding:0 12px; border:0; background:none;
      font-family:inherit; font-size:13px; font-weight:700; color:var(--r-ink3); cursor:pointer;
      border-bottom:2px solid transparent; border-radius:0 }
    .summary-panel>.ptabs .pt:hover:not(.active){ color:var(--r-ink) }
    .summary-panel>.ptabs .pt.active{ color:var(--r-ink); border-bottom-color:var(--r-acc) }
    .ptool{ flex:0 0 auto; display:flex; align-items:center; flex-wrap:wrap; gap:8px;
      min-height:52px; padding:9px 12px; border-bottom:1px solid var(--r-line);
      background:var(--r-soft) }
    .ptool .r{ margin-left:auto; display:flex; align-items:center; gap:8px }
    /* R-077: 높이를 버튼에 맞춰 늘린다. 앞 블록의 .pill{height:26px} 이 그대로 남아
       버튼(28px)이 알약 밖으로 삐져나와 Items/Samples 가 옆 요소와 선이 안 맞았다. */
    .pill{ display:inline-flex; align-items:center; gap:2px; height:auto; padding:3px;
      background:var(--r-seg); border:0; border-radius:8px }
    .pill button{ height:28px; padding:0 11px; border:0; border-radius:6px; background:none;
      font-family:inherit; font-size:12px; font-weight:600; color:var(--r-ink3); cursor:pointer }
    .pill button.active{ background:#fff; color:var(--r-ink); box-shadow:0 1px 2px rgba(20,22,27,.10) }
    .gbtn,.column-toggle-btn{ height:28px; padding:0 11px; border:1px solid var(--r-line-in);
      border-radius:7px; background:#fff; color:var(--r-ink2); font-family:inherit;
      font-size:12px; font-weight:600; cursor:pointer }
    .gbtn:hover:not(:disabled){ background:var(--r-soft) }
    #shiftGateNote,#flagAlphaLabel,.chead .s{ font-size:11.5px; color:var(--r-ink3) }

    /* ── 표 ───────────────────────────────────────────────── */
    .grid .table-wrap{ flex:1 1 auto; min-height:0; overflow:auto }
    .grid table{ width:100%; border-collapse:separate; border-spacing:0; font-size:12px }
    .grid table th{ position:sticky; top:0; z-index:2; height:34px; padding:0 10px;
      background:var(--r-soft); border-bottom:1px solid var(--r-line);
      font-size:11px; font-weight:700; letter-spacing:.02em; color:var(--r-ink3);
      text-align:left; white-space:nowrap }
    .grid table td{ height:34px; padding:0 10px; border-bottom:1px solid var(--r-line-row);
      color:var(--r-ink2); white-space:nowrap }
    .grid table tbody tr:hover td{ background:var(--r-soft) }
    .grid table tbody tr.selected td,.grid table tbody tr.active td{ background:var(--r-acc-s) }
    .grid table td.num,.grid table th.num{ text-align:right; font-family:var(--r-mono);
      font-variant-numeric:tabular-nums }

    /* ── 그래프 카드 ──────────────────────────────────────── */
    .chart-card>.ctl{ display:flex; flex-direction:column; gap:0 }
    .chart-card .crow{ display:flex; align-items:center; gap:10px; min-height:46px;
      padding:0 12px; border:0 }
    .chart-card .crow+.crow{ border-top:1px solid var(--r-line) }
    .chart-card .gpick{ display:flex; align-items:center; gap:8px; min-width:0; flex:1 1 auto }
    .chart-card .gpick select{ height:30px; max-width:300px; min-width:0; padding:0 8px;
      border:1px solid var(--r-line-in); border-radius:7px; background:#fff;
      font-family:inherit; font-size:12px; color:var(--r-ink) }
    .chart-card .gsearch input{ height:30px; width:150px; padding:0 24px 0 9px;
      border:1px solid var(--r-line-in); border-radius:7px; background:#fff;
      font-family:inherit; font-size:12px }
    .chart-card .tail2{ margin-left:auto; flex:0 0 auto }
    .chart-card .graph-filter-bar{ display:flex; align-items:center; flex-wrap:wrap; gap:10px;
      padding:8px 12px; border-top:1px solid var(--r-line); background:var(--r-soft) }
    .chart-card .graph-tabs{ display:inline-flex; align-items:center; gap:2px; padding:3px;
      background:var(--r-seg); border-radius:8px }
    .chart-card .graph-tabs button{ height:28px; padding:0 11px; border:0; border-radius:6px;
      background:none; font-family:inherit; font-size:12px; font-weight:600;
      color:var(--r-ink3); cursor:pointer }
    .chart-card .graph-tabs button.active{ background:var(--r-ink); color:#fff }
    .chart-card .chart-box,.chart-card .scatter-box{ flex:1 1 auto; min-height:0; padding:10px 12px 12px }

    /* ── Wafer 카드 ───────────────────────────────────────── */
    .wafer-panel .wafer-box{ flex:1 1 auto; min-height:0; padding:10px 12px 12px }
    .wafer-panel .wafer-setup{ border-bottom:1px solid var(--r-line); background:var(--r-soft);
      padding:10px 12px; gap:10px }
    .wafer-panel .wafer-setup[hidden]{ display:none }
    /* R-057: 웨이퍼 선택 드롭박스 + 표시 옵션 토글 */
    /* min-width:0 이 필요하다 — 위쪽 `select { min-width:240px }` 가 폭을 밀어낸다 */
    .wafer-select{ flex:0 0 auto; height:28px; width:124px; min-width:0; padding:0 8px; border:1px solid var(--r-line-in);
      border-radius:7px; background:#fff; font-family:inherit; font-size:12px; color:var(--r-ink) }
    .wafer-select:disabled{ color:var(--r-ink4); background:var(--r-soft) }
    .wafer-view-bar{ flex:0 0 auto }
    .wafer-panel .chead #waferPanelMeta{ margin-left:4px; min-width:0; overflow:hidden;
      text-overflow:ellipsis; white-space:nowrap }
    #waferCanvas{ cursor:pointer }
    /* ══════════════════════════════════════════════════════════════════
       R-060 (3) — 기존 ID 규칙과 부딪히는 곳만 같은 무게로 되받는다
       ══════════════════════════════════════════════════════════════════ */
    /* 시험 항목 탭 줄: #analysisFilterBar 의 display:contents 를 되돌린다.
       display:contents 면 .ra-tabs 가 두 crow 를 직접 품어 세로로 쌓인다. */
    .ra-tabs #analysisFilterBar{ display:none; flex-direction:row; align-items:center;
      gap:14px; min-height:56px; padding:0; margin:0; border:0; background:none }
    .ra-tabs #analysisFilterBar.active{ display:flex }
    .ra-tabs .crow.tabs{ height:auto; min-height:56px; padding:0; align-items:center;
      border-top:0; flex:1 1 auto; min-width:0 }
    .ra-tabs .crow.foot{ height:56px; padding:0; border-top:0; margin-left:auto; flex:0 0 auto }
    .ra-tabs .crow.tabs .item-tabs{ flex-wrap:nowrap; overflow-x:auto; row-gap:0 }
    .ra-tabs .crow.tabs .item-tab{ height:36px }
    .ra-tabs .filter-group strong{ font-size:11px; font-weight:700; letter-spacing:.06em;
      color:var(--r-ink3); margin-right:4px }

    /* 왼쪽 패널 버튼: 예전 고정 폭(84/64/126px)을 패널 폭에 맞춘다 */
    #analyzeBtn.sp-go{ width:100%; min-height:44px; padding:0 12px }
    #stopAnalyzeBtn.sp-sub,#initializeBtn.sp-sub{ width:auto; min-height:38px; padding:0 8px }
    .sp-path #dataPath{ white-space:normal; overflow:visible; text-overflow:clip;
      max-height:48px; overflow-y:auto }

    /* 2 x 2 격자 높이: 위 줄(표·그래프)에 조금 더 준다 */
    .grid{ grid-template-rows:minmax(300px,1.3fr) minmax(240px,1fr) }
    /* ══════════════════════════════════════════════════════════════════
       R-060 (4) — 마감. 값·열 구성은 그대로, 보이는 방식만 손본다.
       ══════════════════════════════════════════════════════════════════ */
    /* 숫자는 자릿수가 맞아야 세로로 읽힌다 (값 자체는 그대로다) */
    .grid table{ font-variant-numeric:tabular-nums }
    .grid table td:first-child{ font-family:var(--r-mono); color:var(--r-ink3) }
    .grid #resultTable td:nth-child(2),.grid #overSampleTable td:nth-child(2){ font-weight:600; color:var(--r-ink) }
    .grid table th{ cursor:pointer; user-select:none }
    .grid table th:hover{ color:var(--r-ink) }
    .grid table tbody tr{ cursor:pointer }
    /* 샘플 번호는 누를 수 있는 곳이다 */
    .grid table .sample-link,.grid table a{ color:var(--r-acc); text-decoration:underline;
      text-underline-offset:2px; font-weight:600 }
    /* 체크박스 열 */
    .grid table input[type=checkbox]{ width:15px; height:15px; accent-color:var(--r-acc) }
    /* 빈 표 안내 */
    .grid table tbody tr.empty-row td{ color:var(--r-ink4); text-align:center; cursor:default }

    /* 카드 머리의 보조 설명 */
    .chead .s,#detailPanelMeta,#waferPanelMeta{ font-size:11.5px; color:var(--r-ink3) }
    .detail-panel .chead,.wafer-panel .chead{ gap:8px }
    .detail-panel .chead h2,.wafer-panel .chead h2{ position:relative; padding:0 2px 2px;
      border-bottom:2px solid var(--r-acc) }
    .detail-panel .chead .column-toggle-wrap,.wafer-panel .chead #waferSetupBtn{ margin-left:auto }

    /* 열 추가 메뉴 */
    .column-toggle-menu{ border:1px solid var(--r-line); border-radius:9px;
      box-shadow:0 12px 28px rgba(20,22,27,.14); background:#fff; font-size:12px }

    /* 오류 띠 */
    .analyze-error{ border-radius:10px; font-size:12.5px }

  </style>
</head>
<body>
  <main>
    <section class="app-shell">
      <div class="content">
        <header class="appbar">
          <span class="ab-logo"><svg viewBox="0 0 20 20" fill="none" stroke="#fff" stroke-width="1.5"><path d="M6 5.2h5.2a2.8 2.8 0 0 1 0 5.6H8.4v4"/></svg></span>
          <span class="ab-id"><b>Reliability Data Analysis</b><small>__APP_REVISION__</small></span>
          <span class="ab-crumb" id="conditionSummaryLine"></span>
          <span class="ab-state" id="statusTop"><span class="ab-state-text" id="statusTopText">Ready</span><span class="ab-bar" id="statusBar"><i></i></span></span>
          <span class="ab-last" title="마지막 분석 시각">Last <b id="latestAnalysisDate">-</b></span>
          <span class="ab-actions">
            <button id="rawExportBtn" class="ab-btn" type="button" disabled><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M10 3.5v9M6.4 9.3 10 12.9l3.6-3.6M3.8 15.6h12.4"/></svg> Raw Data Export</button>
          </span>
        </header>
        <div class="workspace" id="workspace">
          <aside class="sidepanel" id="conditionCard">
            <div class="sp-head">
              <button type="button" class="sp-fold" id="conditionSecBtn" aria-expanded="true" title="패널 접기"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4"><rect x="2.5" y="3.5" width="15" height="13" rx="2.5"/><path d="M8 3.5v13M14.5 7.5 12 10l2.5 2.5"/></svg></button>
            </div>
            <div class="sp-body" id="conditionBody">
              <!-- R-081: 데이터 경로와 저장을 맨 위로. 조건을 고르기 전에 먼저 정하는 것들이다. -->
              <div class="sp-label sp-pathlabel"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M2.8 6.2a1.4 1.4 0 0 1 1.4-1.4h3.1l1.5 1.8h6.3a1.4 1.4 0 0 1 1.4 1.4v6.2a1.4 1.4 0 0 1-1.4 1.4H4.2a1.4 1.4 0 0 1-1.4-1.4z"/></svg> DATA PATH</div>
              <div class="sp-path"><span class="pathtxt" id="dataPath">-</span><button type="button" class="sp-sub sm" id="browseDataPathBtn">경로 변경</button></div>
              <!-- R-097: 시험 등록 / 데이터 저장 버튼 둘. 각각 같은 창을 제 모드로 연다 (Eden 님 확정). -->
              <div class="sp-pair">
                <button type="button" class="sp-sub" id="registerTestBtn" title="시험 항목·조건을 등록하고 저장 폴더를 미리 만듭니다"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M3.6 5.2h12.8M3.6 10h12.8M3.6 14.8h8.2"/><path d="M14.6 13.2v4.2M12.5 15.3h4.2"/></svg> 시험 등록</button>
                <button type="button" class="sp-sub" id="saveDataBtn" title="데이터 파일을 폴더 규칙대로 저장합니다"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M4.6 3.5h8l3 3v9.3a.7.7 0 0 1-.7.7H4.6a.7.7 0 0 1-.7-.7V4.2a.7.7 0 0 1 .7-.7z"/><path d="M6.6 3.5v4.2h5.3V3.5M6.6 16.5v-4.6h6.8v4.6"/></svg> 데이터 저장</button>
              </div>
              <div class="sp-div"></div>
              <div class="sp-grid">
                <div class="field wide"><label>Product</label><input id="deviceInput" type="text" list="deviceOptions" placeholder="SM3502Q"><datalist id="deviceOptions"></datalist></div>
                <div class="field"><label>Rel. Type</label><select id="typeSelect" title="비워두면 구분 없이 전체 폴더를 봅니다. 폴더명이 4토막인 조건은 구분값이 없습니다."></select></div>
                <div class="field"><label>Ver.</label><select id="verSelect"></select></div>
                <div class="field wide"><label>Lot No.</label><select id="lotSelect"></select></div>
                <div class="field wide"><label>Purpose</label><select id="purposeSelect"></select></div>
              </div>
              <div class="sp-div"></div>
              <div class="sp-grid">
                <div class="field wide"><label>Reliability Items</label><select id="reliabilityItemSelect"></select></div>
                <div class="field"><label>Read-out</label><select id="readoutSelect"></select></div>
                <div class="field"><label>FT Temp.</label><select id="ftTempSelect"></select></div>
              </div>
              <label class="sp-check" title="체크하면 Post 데이터만 분석합니다. Pre 비교가 필요한 기능은 감춰집니다."><input id="postOnlyCheck" type="checkbox"><span>Post Only</span></label>
              <section id="executionToolbar" class="sp-run">
                <button id="analyzeBtn" class="sp-go"><svg viewBox="0 0 20 20" fill="currentColor"><path d="M7 4.8v10.4L16 10z"/></svg> Analyze</button>
                <div class="sp-runrow">
                  <button id="stopAnalyzeBtn" class="sp-sub" type="button" disabled><svg viewBox="0 0 20 20" fill="currentColor"><rect x="6" y="6" width="8" height="8" rx="1.2"/></svg> Stop</button>
                  <button id="initializeBtn" class="sp-sub" type="button"><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M16 10a6 6 0 1 1-1.9-4.4"/><path d="M16.3 3.4v3.1h-3.1"/></svg> Analysis Initialization</button>
                </div>
              </section>
              <div class="sp-gap"></div>
              <!-- R-085: 결과물 버튼 줄. Analysis Result 는 뺐다 (결과는 본 화면에 이미 떠 있다). -->
              <div class="sp-outrow">
                <button type="button" class="sp-sub" id="summaryBtn" title="템플릿 양식에 맞춰 Summary 를 만듭니다" disabled><svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M5 3.5h7.2L15.5 7v9.5a.8.8 0 0 1-.8.8H5a.8.8 0 0 1-.8-.8V4.3a.8.8 0 0 1 .8-.8z"/><path d="M7.2 9.4h5.6M7.2 12.2h5.6M7.2 6.6h2.8"/></svg> Summary</button>
              </div>
            </div>
          </aside>
        <section id="managerView" class="view">
          <div class="manager-section">
            <h2>On-Going RMA Status</h2>
            <div class="table-wrap">
              <table class="status-table">
                <thead><tr><th>RMA No.</th><th>Customer</th><th>Device</th><th>Ver.</th><th>Issued Phenomenon</th><th>Sample Received Date</th><th>WF Lot No. & WF #</th><th>Ass'y Lot No</th><th>Non_Destructive Analysis</th><th>Bench</th><th>FT</th><th>Design Analysis</th><th>PFA</th><th>Report Issue Data</th></tr></thead>
                <tbody>
                  <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
                  <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
                  <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
                  <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
                </tbody>
              </table>
            </div>
          </div>
          <div class="manager-section">
            <h2>On-Going Reliability Status</h2>
            <div class="table-wrap">
              <table class="status-table">
                <thead><tr><th>Device</th><th>Ver.</th><th>Qual. Type</th><th>Purpose</th><th>Issued Phenomenon</th><th>Sample Received Date</th><th>WF Lot No. & WF #</th><th>Ass'y Lot No</th><th>Non_Destructive Analysis</th><th>Bench</th><th>FT</th><th>Design Analysis</th><th>PFA</th><th>Report Issue</th></tr></thead>
                <tbody>
                  <tr><td>SM3502Q</td><td>MVT1-2</td><td>AEC-Q100</td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
                  <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
                  <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
                  <tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
                </tbody>
              </table>
            </div>
          </div>
        </section>
        <section id="rdaView" class="view active">
          <div id="analyzeError" class="analyze-error" role="alert"></div>
          <div class="ra-tabs"><section id="analysisFilterBar" class="analysis-filter-bar"></section></div>
          <section class="analysis-results-section">
            <div class="analysis-results-scroll">
        <section id="summaryStrip" class="summary-strip"></section>
        <section id="passResultsGrid" class="grid results-hidden">
      <section class="panel summary-panel">
        <div class="ptabs" id="resultModeBar" title="Abnormal Shift Items (Mea_S or Diff_S &gt; Grubbs threshold)">
          <button id="failModeBtn" class="pt" type="button" data-mode="fail">Fail Data Analysis</button>
          <button id="passModeBtn" class="pt active" type="button" data-mode="pass">Pass Data Analysis</button>
        </div>
        <div class="ptool">
          <div class="pill" id="resultViewBar">
            <button id="itemViewBtn" class="active" type="button" data-view="item">Items</button>
            <button id="sampleViewBtn" type="button" data-view="sample">Samples</button>
          </div>
          <div class="pill" id="detailBasisBar" title="판정에 걸린 것 중 무엇을 보여줄지 고른다. 판정 자체는 바뀌지 않는다."><button id="basisShiftBtn" class="active" type="button" data-basis="shift">스펙 대비 기준</button><button id="basisSigmaBtn" type="button" data-basis="sigma">산포 기준</button></div><div class="pill" id="failBasisBar" title="Marginal = 규격은 벗어났지만 이동량이 집단의 일반적 범위 안인 건(Tail). 판정 자체는 바뀌지 않는다." hidden><button id="basisAllFailBtn" type="button" data-fail-basis="all">전체</button><button id="basisNoTailBtn" class="active" type="button" data-fail-basis="no-tail">Marginal 제외</button></div><span id="shiftGateNote"></span><span id="postOnlyNote"></span>
          <span id="flagAlphaLabel" class="flag-alpha-label"></span>
          <div class="r"><div class="column-toggle-wrap" id="columnToggleWrap"><button id="columnToggleBtn" class="gbtn column-toggle-btn" type="button">＋ 열</button><div id="columnToggleMenu" class="column-toggle-menu"></div></div></div>
        </div>
        <div class="table-wrap" id="resultTableWrap"><table id="resultTable"></table></div>
        <div class="table-wrap" id="overSampleTableWrap"><table id="overSampleTable"></table></div>
      </section>
      <section class="panel over-panel">
        <h2><span class="panel-label"><span class="panel-icon icon-sample"></span>Abnormal Shift Sample</span></h2>
        <div class="table-wrap"><table id="overTable"></table></div>
      </section>
      <section class="panel detail-panel">
        <div class="chead"><h2>선택 항목 상세</h2><span class="s" id="detailPanelMeta"></span><div class="column-toggle-wrap detail-col-wrap" id="detailColumnToggleWrap"><button id="detailColumnToggleBtn" class="gbtn column-toggle-btn" type="button">＋ 열</button><div id="detailColumnToggleMenu" class="column-toggle-menu"></div></div></div>
        <div class="table-wrap"><table id="detailTable"></table></div>
      </section>
      <section class="panel chart-card">
        <div class="ctl">
        <div class="crow kpi gsum">
          <div class="gpick">
            <select id="itemSelect"></select>
            <div class="gsearch" id="itemSearchWrap">
              <input id="itemSearch" type="text" placeholder="Item 검색" autocomplete="off" spellcheck="false">
              <button id="itemSearchClear" type="button" class="gsearch-clear" title="검색어 지우기" tabindex="-1">×</button>
            </div>
            <span id="itemSearchCount" class="gsearch-count"></span>
          </div>
          <div class="gname"><span id="graphExcludeNote" class="graph-exclude-note"></span></div>
          <div class="tail2"><button class="gbtn copy-chart-btn" type="button" data-canvas="cdfCanvas">복사</button></div>
        </div>
        <section id="graphFilterBar" class="graph-filter-bar"></section>
        </div>
      <section class="panel chart-panel">
        <div class="chart-box"><canvas id="cdfCanvas"></canvas></div>
      </section>
      <section class="panel diff-cdf-panel">
        <div class="chart-box"><canvas id="diffCdfCanvas"></canvas></div>
      </section>
      <section class="panel ppf-panel">
        <div class="chart-box"><canvas id="ppfCanvas"></canvas></div>
      </section>
      <section class="panel scatter-panel">
        <div class="scatter-box"><canvas id="scatterCanvas"></canvas></div>
      </section>
      <section class="panel wafer-panel">
        <div class="chead"><h2>Wafer Map</h2><select id="waferSelect" class="wafer-select" title="표시할 웨이퍼"></select><div class="pill wafer-view-bar" id="waferViewBar" title="기본은 선택된 샘플 하나다. 나머지는 옵션."><button type="button" data-wview="sample" class="active">선택 샘플</button><button type="button" data-wview="fail">Fail 유닛</button><button type="button" data-wview="heat">값 히트맵</button></div><span class="s" id="waferPanelMeta"></span><button id="waferSetupBtn" class="gbtn wafer-setup-btn" type="button" title="다이 맵 설정">설정</button></div>
        <div class="wafer-setup" id="waferSetup" hidden>
          <label class="wafer-field wafer-field-wide">유효다이 Map
            <span class="wafer-file"><input id="dieMapPath" type="text" readonly placeholder="파일을 선택하세요"><button id="dieMapBrowse" class="gbtn" type="button">찾아보기</button></span>
          </label>
          <label class="wafer-field">원점 기준
            <select id="originBase"><option value="11">11, 11</option><option value="1">01, 01</option></select>
          </label>
          <label class="wafer-field">Flat Zone
            <select id="flatZone"><option value="12">12시</option><option value="3">3시</option><option value="6">6시</option><option value="9">9시</option></select>
          </label>
          <label class="wafer-field">Wafer No. 항목<input id="itemWafer" type="text" placeholder="예: OTP_0X19_POST" autocomplete="off" spellcheck="false"></label>
          <label class="wafer-field">X 좌표 항목<input id="itemX" type="text" placeholder="예: OTP_0X1A_POST" autocomplete="off" spellcheck="false"></label>
          <label class="wafer-field">Y 좌표 항목<input id="itemY" type="text" placeholder="예: OTP_0X1B_POST" autocomplete="off" spellcheck="false"></label>
          <div class="wafer-setup-note" id="waferSetupNote"></div>
        </div>
        <div class="wafer-box"><canvas id="waferCanvas"></canvas></div>
      </section>
      </section>
        </section>
            </div>
          </section>
        </section>
        <section id="fsView" class="view">
          <div class="view-header"><h2 class="view-title">FS Deliverables Management</h2><span class="status">Ready</span></div>
          <div class="manager-section"><h2>Deliverables Status</h2><div class="table-wrap"><table class="status-table"><thead><tr><th>Device</th><th>Version</th><th>Owner</th><th>Document</th><th>Status</th><th>Due Date</th><th>Remark</th></tr></thead><tbody><tr><td>SM3502Q</td><td>MVT1-2</td><td></td><td>FS</td><td></td><td></td><td></td></tr><tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr><tr><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr></tbody></table></div></div>
        </section>
        <section id="reportView" class="view">
          <div class="view-header"><h2 class="view-title">8D Report</h2><span class="status">Ready</span></div>
          <div class="manager-section"><h2>8D Report Status</h2><div class="table-wrap"><table class="status-table"><thead><tr><th>Issue No.</th><th>Customer</th><th>Device</th><th>Owner</th><th>D-Step</th><th>Status</th><th>Report Issue Date</th></tr></thead><tbody><tr><td></td><td></td><td>SM3502Q</td><td></td><td>D1</td><td></td><td></td></tr><tr><td></td><td></td><td></td><td></td><td>D2</td><td></td><td></td></tr><tr><td></td><td></td><td></td><td></td><td>D3</td><td></td><td></td></tr></tbody></table></div></div>
        </section>
        </div>
      </div>
    </section>
  </main>

  <!-- R-087: 시험 조건 입력 창. 입력칸의 사양은 템플릿의 'Condition 입력창' 시트가 정한다. -->
  <div class="sv-mask" id="conditionModal" hidden>
    <div class="sv-box cd-box" role="dialog" aria-modal="true" aria-labelledby="cdTitle">
      <div class="sv-head"><b id="cdTitle">시험 조건 입력</b><span class="sv-sub" id="cdSub"></span><button type="button" class="sv-x" id="cdCloseBtn" title="닫기">&times;</button></div>
      <div class="sv-body">
        <div id="cdBody"></div>
        <!-- R-105: 템플릿에 없는 항목을 더한다. 입력칸은 '본뜰 항목' 에서 복제한다. -->
        <div class="cd-add" id="cdAddBox" hidden>
          <div class="cd-addrow">
            <label>항목 이름<input id="cdNewItem" type="text" placeholder="THB"></label>
            <label>전체 이름<input id="cdNewLabel" type="text" placeholder="Temperature Humidity Bias"></label>
            <label>S/S<input id="cdNewSize" type="text" class="cd-num" placeholder="77"></label>
            <label>입력칸을 본뜰 항목<select id="cdNewCopy"></select></label>
            <label class="cd-addchk"><input id="cdNewReadout" type="checkbox" checked><span>Read-out 있음</span></label>
            <button type="button" class="sp-sub sm" id="cdNewAddBtn">추가</button>
            <button type="button" class="sp-sub sm" id="cdNewCancelBtn">닫기</button>
          </div>
          <p class="cd-note">항목 이름은 파일명에도 쓰입니다 — 공백과 언더바(_)는 쓸 수 없습니다.
            본뜬 항목의 입력칸이 그대로 생기고, 값은 따로 관리됩니다.</p>
        </div>
      </div>
      <div class="sv-foot">
        <button type="button" class="sp-sub" id="cdAddBtn">항목 추가</button>
        <span class="sv-msg" id="cdMsg"></span>
        <button type="button" class="sp-sub" id="cdCancelBtn">취소</button>
        <button type="button" class="sp-go" id="cdSaveBtn">저장</button>
      </div>
    </div>
  </div>

  <!-- R-080: 데이터 저장 창. 미리보기와 실제 저장이 같은 /save-plan 결과를 쓴다. -->
  <div class="sv-mask" id="saveDataModal" hidden>
    <div class="sv-box" role="dialog" aria-modal="true" aria-labelledby="svTitle">
      <div class="sv-head"><b id="svTitle">데이터 저장</b><span class="sv-sub" id="svSub">폴더 규칙대로 저장합니다</span><button type="button" class="sv-x" id="svCloseBtn" title="닫기">&times;</button></div>
      <div class="sv-body">
        <!-- R-092: Device 라벨·PRODUCT 소제목 삭제(Product 로). R-093: Product/Ver. · Rel. Type/Lot No. · Purpose.
             R-094: Rel. Type 오른쪽 Plan 버튼 = 시험 조건 입력 (이 창의 입력값을 조건 키로 쓴다). -->
        <div class="sv-grid">
          <div class="field"><label>Product</label><input id="svDevice" type="text" list="deviceOptions" placeholder="SM3502Q"></div>
          <!-- R-104: 있는 값은 목록에서 고르고, 새 값은 그냥 타이핑한다 (시험 등록은 없는 Lot 을 만드는 일이다). -->
          <div class="field"><label>Ver.</label><input id="svVer" type="text" list="svVerOptions" placeholder="MVT1-3"><datalist id="svVerOptions"></datalist></div>
          <div class="field"><label>Rel. Type</label><select id="svType"></select></div>
          <div class="field"><label>Lot No.</label><input id="svLot" type="text" list="svLotOptions" placeholder="1111"><datalist id="svLotOptions"></datalist></div>
          <div class="field wide"><label>Purpose</label><input id="svPurpose" type="text" list="svPurposeOptions" placeholder="111"><datalist id="svPurposeOptions"></datalist></div>
        </div>
        <div id="svPaneReg">
          <div class="sv-regrow">
            <button type="button" class="sp-sub" id="svPlanBtn" title="신뢰성 항목별 시험 조건과 투입 샘플 번호를 입력합니다">Plan — 시험 항목 · 조건 입력</button>
            <span class="sv-regnote" id="svPlanNote"></span>
          </div>
          <p class="sv-reghelp">등록을 누르면 조건 폴더와 Pre · Post 하위 폴더를 미리 만듭니다.
            데이터는 나중에 <b>데이터 저장</b> 탭에서 넣으면 됩니다.</p>
        </div>
        <div id="svPaneSave" hidden>
        <div class="sv-filehead">
          <div class="sp-label">DATA FILES</div>
          <div class="sv-fileacts">
            <button type="button" class="sp-sub sm" id="svAllPreBtn">전체 Pre</button>
            <button type="button" class="sp-sub sm" id="svAllPostBtn">전체 Post</button>
            <button type="button" class="sp-sub sm" id="svPickBtn">파일 선택</button>
          </div>
        </div>
        <div class="sv-files" id="svFiles"></div>
        <label class="sp-check"><input id="svOverwrite" type="checkbox"><span>같은 이름이 있으면 덮어쓰기</span></label>
        </div>
        <div class="sv-plan" id="svPlan"></div>
      </div>
      <div class="sv-foot">
        <span class="sv-msg" id="svMsg"></span>
        <button type="button" class="sp-sub" id="svCancelBtn">취소</button>
        <button type="button" class="sp-go" id="svSaveBtn" disabled>저장</button>
      </div>
    </div>
  </div>
<script>
let analysis = null;
let itemCache = {};
let selectedItem = "";
let highlightSample = null;
let highlightMode = null;
let sortState = { column: "qty", reverse: true };
let detailSortState = { column: null, reverse: false };
let analysisMode = "pass";
let resultViewMode = "item";
/* R-049: 샘플 기준 표 정렬 상태. 기본값은 지금까지의 표시 순서(Sample # 오름차순)와 같다. */
let overSortState = { column: "sample", reverse: false };
/* R-050: 샘플 기준 표에서 Sample # 을 누르면 선택 항목 상세가 "그 샘플이 걸린 항목 목록"
   으로 바뀐다. null 이면 지금까지와 같은 "그 항목의 샘플 목록" 이다. */
let detailSampleFocus = null;
/* R-066: 샘플 기준(Samples) 탭에서 Fail Item 셀을 누르면 그 샘플 하나만 본다.
   detailSampleFocus 와 다르다 — 그쪽은 Sample # 을 눌러 "그 샘플이 걸린 항목 목록" 으로
   상세 표를 통째로 바꾸는 것(R-050)이고, 이쪽은 상세 표와 그래프를 **지금 고른 항목의
   그 샘플 행** 으로만 좁히는 것이다. 같은 항목으로 걸린 다른 샘플은 빠진다. */
let itemSampleFocus = null;
function graphSampleFocus() {
  if (resultViewMode !== "sample") return null;
  return itemSampleFocus === null || itemSampleFocus === undefined ? null : itemSampleFocus;
}
/* R-048: 위/아래 방향키가 움직일 표와, 그 표에서 마지막으로 고른 행/열 */
let rowNavTableId = "";
let rowNavRowKey = "";
let rowNavCellIndex = -1;
let modePayloads = {};
let stopAnalysisRequested = false;
let activeAnalysisRunId = "";
let activeGraphTab = "cdf";
let needBenchState = {};
/* 그래프에서만 빼는 샘플. 판정·통계·표의 숫자에는 절대 손대지 않는다 (CLAUDE.md §5-1).
   키 형태는 needBenchState 와 동일 — 분석을 다시 돌리거나 항목/모드를 바꾸면 자연히 풀린다. */
let graphExcludeState = {};
let pendingItemLoads = {};
let analysisFilters = {
  reliability_item: "",
  ft_temp_multi: false,
  ft_temps: { Room: true, Hot: false, Cold: false },
  readouts: { pre_t0: true, post_t1: true, post_t2: true, post_t3: true },
  fail_exception: false,
  other_units: true          /* R-095: 타 항목 Fail 유닛 표시 — 기본 켜기 (Eden 님 확정) */
};

function chartPixelRatio() {
  return Math.max(2, Math.min(4, (window.devicePixelRatio || 1) * 2));
}

function setupHiResCanvas(canvas, minWidth, minHeight) {
  const box = canvas.parentElement.getBoundingClientRect();
  // 박스가 0(숨김 상태)일 때만 minWidth/minHeight 로 폴백한다.
  // 기존처럼 Math.max(min, box) 를 쓰면 박스가 min 보다 작을 때
  // canvas{width:100%;height:100%} 에 의해 그림이 눌리거나 잘린다.
  const width  = Math.max(80, Math.floor(box.width)  || minWidth);
  const height = Math.max(80, Math.floor(box.height) || minHeight);
  const ratio = chartPixelRatio();
  canvas.width  = Math.floor(width  * ratio);
  canvas.height = Math.floor(height * ratio);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  ctx.clearRect(0, 0, width, height);
  return { ctx, w: width, h: height, ratio };
}

function itemUnitForGraph(data) {
  const detailUnit = (data?.details || []).map(row => row?.unit).find(unit => String(unit || "").trim());
  return String(data?.unit || detailUnit || "").trim();
}
function isBinaryGraphItem(data) {
  const unit = itemUnitForGraph(data).toLowerCase().replace(/[^a-z0-9]/g, "");
  return unit === "binary" || unit === "binnary";
}
function drawGraphNotice(canvas, message, minWidth = 360, minHeight = 260) {
  if (!canvas) return;
  const { ctx, w, h } = setupHiResCanvas(canvas, minWidth, minHeight);
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, w, h);
  ctx.fillStyle = "#50627c";
  ctx.font = "700 14px Segoe UI";
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText(message, w / 2, h / 2);
}
function drawBinaryGraphNotice(canvas, minWidth = 360, minHeight = 260) {
  drawGraphNotice(canvas, "Binary unit item is excluded from graph display.", minWidth, minHeight);
}
// 표의 열 순서는 이 배열 순서를 그대로 따른다("+ 열" 로 켠 열도 여기 위치에 끼어든다).
// 앞의 10개가 기본 표시이고, 뒤쪽은 "+ 열" 메뉴에서 켜야 보인다.
const passColumns = [
  // ── 기본 표시 (R-020) ──
  // 읽는 순서: 식별(Test No.·Item) → 규격(Unit·LL·UL) → 중심값(Avg.) → 변화율(Delta Mean) → 개수(Q'ty)
  // 산포·범위(Stdev.·Min.·Max.)와 Pre 쪽 분포는 항목을 더블클릭해 Pre / Post 비교 새 창에서 본다. (R-022)
  ["test_number", "Test No."], ["item", "Item"], ["unit", "Unit"],
  ["lower_limit", "LL"], ["upper_limit", "UL"], ["avg", "Avg."],
  ["diff_mean", "Delta Mean"], ["qty", "Q'ty"],
  // ── 기본 숨김: "+ 열" 에서 켠다 ──
  ["sample_numbers", "Sample No."]
];
// Fail 목록도 Abnormal Pass 와 완전히 같은 열 구성을 쓴다 -- 두 탭을 오갈 때 열 위치가
// 바뀌지 않게 하기 위해서다. R-020 에서 Fail 행에 값이 없어 늘 N/A 로 뜨던 열
// (Shift·Shift/σ·Max |σ|)과 중복·오해 소지가 있던 열(Reason·N (σ n-1)·%)을 제거했다.
// 판정축은 선택 항목 상세의 Fail Type / Reason 열에서 본다.
const failColumns = passColumns;
// 기본으로 보여줄 열. 두 탭이 같은 목록을 쓴다.
/* R-078: 기본 표시 열 (Eden 님 지정) — Test No. · Item · Unit · LL · UL · Q'ty · Sample No.
   Avg. 와 Delta Mean 은 기본에서 빼고 "＋ 열" 에서 켠다. Sample No. 는 기본으로 올린다. */
const DEFAULT_COLUMN_KEYS = [
  "test_number", "item", "unit", "lower_limit", "upper_limit",
  "qty", "sample_numbers"
];
const DEFAULT_VISIBLE_COLUMNS_PASS = DEFAULT_COLUMN_KEYS;
const DEFAULT_VISIBLE_COLUMNS_FAIL = DEFAULT_COLUMN_KEYS;
const columnVisibility = {
  pass: new Set(DEFAULT_VISIBLE_COLUMNS_PASS),
  fail: new Set(DEFAULT_VISIBLE_COLUMNS_FAIL)
};
const reliabilityItems = ["HTOL", "HAST", "uHAST", "TC", "PTC", "HTSL", "HBM", "CDM", "LU"];
const AUTO_LATEST_READOUT = "__latest__";
const lookupOrder = [
  ["type", "typeSelect"],
  ["ver", "verSelect"],
  ["lot", "lotSelect"],
  ["purpose", "purposeSelect"],
  ["item", "reliabilityItemSelect"],
  ["readout", "readoutSelect"],
  ["ft_temp", "ftTempSelect"]
];
const lookupState = { device: "", type: "", ver: "", purpose: "", lot: "", item: "", readout: "", ft_temp: "" };
/* R-079: Reliability Type 은 필터이지 필수 선택이 아니다. 빈 항목 문구를 "Select" 가
   아니라 "전체" 로 둬서, 안 고르면 구분 없이 전부 본다는 뜻이 드러나게 한다. */
const LOOKUP_PLACEHOLDER = { type: "전체" };
let pendingLookup = null;   // 진행 중인 refreshLookup 체인
function normalizedAnalysisSelection(extra = {}) {
  const payload = { ...lookupState, ...extra };
  const hasBaseSelection = ["device", "ver", "purpose", "lot"].every(key => (payload[key] || "").trim());
  const hasCompleteDetailSelection = ["item", "readout", "ft_temp"].every(key => (payload[key] || "").trim());
  if (hasBaseSelection && !hasCompleteDetailSelection) {
    payload.item = "";
    payload.readout = "";
    payload.ft_temp = "";
  }
  return payload;
}
let dataRootPath = "";

function setStatus(text, percent = null) {
  /* R-074: 상태는 상단 appbar 한 곳에만 둔다. 조건 패널의 Status 줄은 없앴다.
     예전 폴백(#status 가 없으면 #dataPath)은 그대로 두면 데이터 경로 글자가 상태
     문구로 덮이므로 끊는다. */
  const top = document.getElementById("statusTop");
  const textNode = document.getElementById("statusTopText");
  if (textNode) textNode.textContent = text;
  if (top) {
    top.classList.remove("st-warn", "st-err");
    if (/fail|error|실패/i.test(text)) top.classList.add("st-err");
    else if (/running|searching|initial|stopp|preparing|\d%/i.test(text)) top.classList.add("st-warn");
  }
  const bar = document.getElementById("statusBar");
  if (bar) {
    const on = percent !== null && percent !== undefined;
    bar.classList.toggle("on", on);
    const fill = bar.firstElementChild;
    if (fill) fill.style.width = on ? `${Math.max(0, Math.min(100, Math.round(percent)))}%` : "0%";
  }
  const target = document.getElementById("status");
  if (!target) return;
  target.textContent = text;
  if (!target.classList.contains("status-pill")) return;
  target.classList.remove("st-ok", "st-warn", "st-err");
  target.classList.add(
    /fail|error|실패/i.test(text) ? "st-err"
    : /running|searching|initial|stopp|preparing|\d%/i.test(text) ? "st-warn"
    : "st-ok");
}
function showAnalyzeError(message, missingKeys = []) {
  const el = document.getElementById("analyzeError");
  if (el) { el.textContent = message; el.classList.add("open"); }
  document.querySelectorAll(".field.invalid").forEach(f => f.classList.remove("invalid"));
  const ID = { device: "deviceInput", ver: "verSelect", lot: "lotSelect", purpose: "purposeSelect" };
  missingKeys.forEach(k => document.getElementById(ID[k])?.closest(".field")?.classList.add("invalid"));
}
function clearAnalyzeError() {
  document.getElementById("analyzeError")?.classList.remove("open");
  document.querySelectorAll(".field.invalid").forEach(f => f.classList.remove("invalid"));
}
function updateReliabilityTabs() {
  const active = analysisFilters.reliability_item || "";
  document.querySelectorAll("#analysisFilterBar .item-tab").forEach(button => {
    button.classList.toggle("active", (button.dataset.item || "") === active);
  });
}
function bindNavigation() {
  const navButtons = document.querySelectorAll(".side-link[data-view], .tree-link[data-view]");
  navButtons.forEach(button => {
    if (!button.dataset.view) return;
    button.addEventListener("click", () => {
      const target = button.dataset.view;
      navButtons.forEach(item => item.classList.toggle("active", item === button));
      document.querySelectorAll(".view").forEach(view => view.classList.toggle("active", view.id === target));
      if (target === "rdaView" && analysis) setTimeout(drawCharts, 0);
    });
  });
  const exitBtn = document.getElementById("exitBtn");
  if (exitBtn) {
    exitBtn.addEventListener("click", async () => {
      if (!confirm("Exit this tool?")) return;
      exitBtn.disabled = true;
      setStatus("Closing tool...");
      try {
        await fetch("/shutdown", { method: "POST" });
        document.body.innerHTML = "<main style='padding:32px;font-family:Arial,sans-serif'><h1>Tool closed</h1><p>You can close this browser tab.</p></main>";
      } catch (err) {
        alert("Close failed. Please end the process from Task Manager.");
        exitBtn.disabled = false;
      }
    });
  }
}
function setSelectOptions(selectId, options, placeholder = "", disabled = false, labels = null) {
  const sel = document.getElementById(selectId);
  const previous = sel.value;
  sel.innerHTML = "";
  sel.disabled = disabled;
  const empty = document.createElement("option");
  empty.value = "";
  empty.textContent = placeholder;
  sel.appendChild(empty);
  options.forEach(value => {
    const opt = document.createElement("option");
    opt.value = value;
    /* R-103: 계획 밖 항목은 이름 옆에 그렇게 적는다 — 값은 그대로다. */
    opt.textContent = (labels && labels[value]) || value;
    sel.appendChild(opt);
  });
  if (options.includes(previous)) sel.value = previous;
}
function setReadoutOptions(options, placeholder = "Select") {
  const sel = document.getElementById("readoutSelect");
  const previous = sel.value;
  sel.innerHTML = "";
  sel.disabled = !lookupState.item || options.length === 0;
  if (options.length) {
    // 맨 위 "최신 자동" 이 기본값이다 - 특정 회차를 고르면 그 시점 기준으로
    // 판정하는 기존 동작은 그대로 유지된다.
    const auto = document.createElement("option");
    auto.value = AUTO_LATEST_READOUT;
    auto.textContent = "최신 자동";
    sel.appendChild(auto);
  } else {
    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = placeholder;
    sel.appendChild(empty);
  }
  options.forEach(value => {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = value;
    sel.appendChild(opt);
  });
  const nextValue = options.length
    ? (previous === AUTO_LATEST_READOUT || options.includes(previous) ? previous : AUTO_LATEST_READOUT)
    : "";
  sel.value = nextValue;
  lookupState.readout = nextValue;
}
function setFtTempOptions(options, placeholder = "Select") {
  setSelectOptions("ftTempSelect", options, placeholder, !lookupState.readout || options.length === 0);
}
function setDatalistOptions(listId, options) {
  const list = document.getElementById(listId);
  const current = Array.from(list.options).map(option => option.value);
  if (current.length === options.length && current.every((value, index) => value === options[index])) return;
  list.innerHTML = "";
  options.forEach(value => {
    const opt = document.createElement("option");
    opt.value = value;
    list.appendChild(opt);
  });
}
function setDataRootPath(path) {
  if (!path) return;
  dataRootPath = path;
  document.getElementById("dataPath").textContent = dataRootPath;
}
function resetLookupControls() {
  lookupState.device = "";
  const device = document.getElementById("deviceInput");
  if (device) device.value = "";
  lookupOrder.forEach(([key, selectId]) => {
    lookupState[key] = "";
    if (key === "readout") {
      setReadoutOptions([], "Select");
    } else if (key === "ft_temp") {
      setFtTempOptions([], "Select");
    } else {
      setSelectOptions(selectId, [], LOOKUP_PLACEHOLDER[key] || "Select");
    }
  });
}
function clearLookupAfter(field) {
  const index = lookupOrder.findIndex(([key]) => key === field);
  lookupOrder.slice(index + 1).forEach(([key, selectId]) => {
    lookupState[key] = "";
    if (key === "readout") {
      setReadoutOptions([], "Select");
    } else if (key === "ft_temp") {
      setFtTempOptions([], "Select");
    } else {
      setSelectOptions(selectId, [], LOOKUP_PLACEHOLDER[key] || "Select");
    }
  });
}
async function loadLookup(field) {
  const params = new URLSearchParams({ field, device: lookupState.device });
  lookupOrder.forEach(([key]) => {
    if (lookupState[key]) params.set(key, lookupState[key]);
  });
  const res = await fetch(`/lookup?${params.toString()}`);
  const data = await res.json();
  if (!res.ok || data.error) throw new Error(data.error || "Lookup failed");
  return data;
}
async function refreshLookup(field) {
  const task = _refreshLookupInner(field);
  pendingLookup = task;
  try { return await task; }
  finally { if (pendingLookup === task) pendingLookup = null; }
}
async function _refreshLookupInner(field) {
  if (field !== "device" && !lookupState.device) return;
  try {
    setStatus("Searching data...");
    const data = await loadLookup(field);
    if (field === "device") {
      setDatalistOptions("deviceOptions", data.options || []);
    } else {
      const entry = lookupOrder.find(([key]) => key === field);
      if (entry) {
        if (field === "readout") {
          setReadoutOptions(data.options || [], (data.options || []).length ? "Select" : "No data");
          if (lookupState.readout) await refreshLookup("ft_temp");
        } else if (field === "ft_temp") {
          setFtTempOptions(data.options || [], (data.options || []).length ? "Select" : "No data");
        } else {
          setSelectOptions(entry[1], data.options || [], LOOKUP_PLACEHOLDER[field] || "Select",
                           false, data.labels || null);          /* R-103 */
        }
      }
    }
    if (field === "purpose" && (data.options || []).length === 1) {
      const purposeSelect = document.getElementById("purposeSelect");
      purposeSelect.value = data.options[0];
      lookupState.purpose = data.options[0];
      const itemData = await loadLookup("item");
      setSelectOptions("reliabilityItemSelect", itemData.options || [], "전체 (미선택)",
                       false, itemData.labels || null);          /* R-103 */
    }
    if (field === "device") setDataRootPath(data.path);
    setStatus("Ready");
  } catch (err) {
    setStatus("Lookup failed");
    alert(err.message);
  }
}
function bindLookupControls() {
  const device = document.getElementById("deviceInput");
  const browseDataPathBtn = document.getElementById("browseDataPathBtn");
  let deviceLookupLoaded = false;
  refreshLookup("device");
  deviceLookupLoaded = true;
  if (browseDataPathBtn) {
    browseDataPathBtn.addEventListener("click", async () => {
      browseDataPathBtn.disabled = true;
      setStatus("Selecting data path...");
      try {
        const res = await fetch("/browse-data-root", { method: "POST" });
        const data = await res.json();
        if (!res.ok || data.error) throw new Error(data.error || "Path selection failed");
        setDataRootPath(data.path);
        if (data.changed) {
          resetLookupControls();
          await refreshLookup("device");
          deviceLookupLoaded = true;
        } else {
          setStatus("Ready");
        }
      } catch (err) {
        setStatus("Path selection failed");
        alert(err.message);
      } finally {
        browseDataPathBtn.disabled = false;
      }
    });
  }
  device.addEventListener("change", async () => {
    lookupState.device = device.value.trim();
    modePayloads = {};
    clearAnalysisDisplay("");
    lookupOrder.forEach(([key, selectId]) => {
      lookupState[key] = "";
      if (key === "readout") {
        setReadoutOptions([], "Select");
      } else if (key === "ft_temp") {
        setFtTempOptions([], "Select");
      } else {
        setSelectOptions(selectId, [], "Select");
      }
    });
    /* R-079: type 은 선택 사항이라, 안 골라도 Ver. 로 바로 넘어갈 수 있어야 한다.
       그래서 Device 를 고르면 type 목록과 ver 목록을 같이 채운다. type 만 채우면
       4토막 폴더(구분값 없음)를 쓰는 사람이 Ver. 에서 막힌다 (c4958dd 가 고친 버그). */
    await refreshLookup("type");
    await refreshLookup("ver");
  });
  device.addEventListener("focus", async () => {
    if (deviceLookupLoaded && document.getElementById("deviceOptions").options.length) return;
    await refreshLookup("device");
    deviceLookupLoaded = true;
  });
  lookupOrder.forEach(([key, selectId], index) => {
    const sel = document.getElementById(selectId);
    if (key === "readout") {
      setReadoutOptions([], "Select");
    } else if (key === "ft_temp") {
      setFtTempOptions([], "Select");
    } else {
      setSelectOptions(selectId, [], LOOKUP_PLACEHOLDER[key] || "Select");
    }
    sel.addEventListener("change", async () => {
      clearAnalyzeError();
      lookupState[key] = sel.value;
      modePayloads = {};
      clearAnalysisDisplay("");
      clearLookupAfter(key);
      const next = lookupOrder[index + 1];
      /* R-079: type 은 "전체"(빈 값)로 되돌려도 Ver. 를 다시 채워야 한다.
         다른 축은 값이 비면 전진하지 않는 기존 동작을 그대로 둔다. */
      if (next && (lookupState[key] || key === "type")) await refreshLookup(next[0]);
    });
  });
}

function fmt(v) {
  if (v === null || v === undefined || Number.isNaN(v)) return "";
  if (v === Infinity) return "INF";
  if (v === -Infinity) return "-INF";
  if (typeof v === "number") return Number(v.toPrecision(6)).toString();
  return v;
}
function fmtCell(v) {
  // Summary/Detail 표 전용: null(§S5 "정의 불가")은 빈칸이 아니라 "N/A"로 명시한다.
  if (v === null || v === undefined || (typeof v === "number" && Number.isNaN(v))) return "N/A";
  return fmt(v);
}
function naturalKey(v) {
  const text = String(v ?? "");
  return text.replace(/_/g, ".").split(".").map(p => {
    const n = Number(p);
    return Number.isFinite(n) ? n : p.toLowerCase();
  });
}
function compareValues(a, b, col) {
  let av = a[col], bv = b[col];
  if (col === "test_number") {
    const ak = naturalKey(av), bk = naturalKey(bv);
    for (let i = 0; i < Math.max(ak.length, bk.length); i++) {
      if (ak[i] === undefined) return -1;
      if (bk[i] === undefined) return 1;
      if (ak[i] < bk[i]) return -1;
      if (ak[i] > bk[i]) return 1;
    }
    return 0;
  }
  const an = Number(av), bn = Number(bv);
  if (Number.isFinite(an) && Number.isFinite(bn)) return an - bn;
  return String(av ?? "").localeCompare(String(bv ?? ""));
}
function setAnalyzeProgress(percent, label) {
  const value = Math.max(0, Math.min(100, Math.round(percent || 0)));
  // R-074: 단계 이름(label)은 길이가 계속 바뀌어 영역을 흔든다 — 문구에 넣지 않는다.
  setStatus(`Analyzing ${value}%`, value);
}
function emptyParallelProgressState() {
  return {
    pass: { progress: 0, message: "Waiting" },
    fail: { progress: 0, message: "Waiting" }
  };
}
let parallelAnalysisProgress = emptyParallelProgressState();
function modeDisplayName(mode) {
  return mode === "fail" ? "Fail" : "Pass";
}
function resetParallelAnalysisProgress() {
  parallelAnalysisProgress = emptyParallelProgressState();
}
function setParallelAnalysisProgress(mode, percent, message = "Analyzing") {
  const key = mode === "fail" ? "fail" : "pass";
  const value = Math.max(0, Math.min(100, Math.round(percent || 0)));
  parallelAnalysisProgress[key] = { progress: value, message };
  const pass = parallelAnalysisProgress.pass;
  const fail = parallelAnalysisProgress.fail;
  const total = Math.round((pass.progress + fail.progress) / 2);
  /* R-074: 「Pass 37% · Fail 12%」 고정 형식 + 진행 막대 (Eden 님 확정).
     종전에는 뒤에 단계 이름까지 붙어("Pass Classifying Fail Types 38%") 항목이 바뀔
     때마다 글자 길이가 달라져 영역 크기가 흔들렸다. */
  setStatus(`Pass ${pass.progress}% · Fail ${fail.progress}%`, total);
}
function setAnalysisMode(mode, renderExisting = true) {
  // R-064: Fail 탭(Fail Type)과 Pass 탭(셀렉 유형)은 유형 이름 자체가 다르다. 그대로
  // 들고 가면 건너편 탭에서 아무것도 안 걸려 빈 표가 된다 — 탭을 옮기면 푼다.
  if (analysisMode !== (mode === "fail" ? "fail" : "pass")) {
    typeFilter = "";
    invalidateTypeFilter();
  }
  analysisMode = mode === "fail" ? "fail" : "pass";
  updateResultTabButtons();
  updateResultTabVisibility();
  if (renderExisting && modePayloads[analysisMode]) {
    applyAnalysisPayload(modePayloads[analysisMode], false);
    refreshSelectedItem();
  } else if (renderExisting && analysis && analysis.analysis_mode !== analysisMode) {
    clearAnalysisDisplay("Select Analyze to display results.");
  }
}
function resultColumns() {
  return (analysis?.analysis_mode || analysisMode) === "fail" ? failColumns : passColumns;
}
/* R-073: Post Only 결과에서는 Pre 가 있어야 값이 나오는 열을 목록에서 뺀다.
   값이 전부 N/A 인 열을 남겨두면 고장으로 오해한다. */
const PRE_DEPENDENT_SUMMARY_COLS = ["diff_mean"];
const PRE_DEPENDENT_DETAIL_COLS = ["pre_value", "diff", "diff_s"];
function dropPreDependent(cols, keys, payload = analysis) {
  if (preAvailable(payload)) return cols;
  return cols.filter(([key]) => !keys.includes(key));
}
function resultColumnsForPayload(payload, mode = payload?.analysis_mode) {
  const resultMode = mode === "fail" ? "fail" : (payload?.analysis_mode || "pass");
  const cols = resultMode === "fail" ? failColumns : passColumns;
  return dropPreDependent(cols, PRE_DEPENDENT_SUMMARY_COLS, payload);   // R-073
}
function readoutDetailColumns() {
  const labels = (itemCache[selectedItem]?.post_readout_labels || analysis?.post_readout_labels || []).slice(0, 3);
  if (labels.length) {
    return labels.map((label, index) => [`post_t${index + 1}`, label]);
  }
  const details = itemCache[selectedItem]?.details || [];
  return details.some(row => row.post_value !== undefined) ? [["post_value", "Post"]] : [];
}
function postReadoutHeader(index) {
  const labels = itemCache[selectedItem]?.post_readout_labels || analysis?.post_readout_labels || [];
  const label = labels[index - 1];
  // 회차를 먼저 읽게 t1/t2/t3 를 앞에 두고, 실제 리드아웃 이름이 있으면 괄호로 병기한다. (R-020)
  return label ? `t${index} (${label})` : `t${index}`;
}
/* ── R-023: 상세 표 열 선택 ────────────────────────────────────
   Z-Score 두 열은 판정 근거라 늘 필요하진 않다 — 기본은 숨기고 "＋ 열"에서 켠다.
   열 폭은 표시 중인 열의 가중치를 100% 로 정규화해 계산한다. */
const DETAIL_OPTIONAL_KEYS = ["mea_s", "diff_s"];
const DETAIL_COLUMN_WEIGHT = {
  test_number: 9, item: 16,                     // R-050 (샘플 기준 상세 전용)
  sample: 8, spec_out_type: 11, pre_value: 8.5, post_t1: 8.5, post_t2: 8, post_t3: 8,
  unit: 6, mea_s: 9, diff: 8, diff_s: 9, graph_exclude: 7, need_bench: 9
};
let detailColumnVisibility = null;   // 첫 렌더에서 기본값으로 채운다
function defaultDetailColumnKeys() {
  return detailColumns().map(([key]) => key).filter(key => !DETAIL_OPTIONAL_KEYS.includes(key));
}
function ensureDetailColumnVisibility() {
  if (!detailColumnVisibility) detailColumnVisibility = new Set(defaultDetailColumnKeys());
  return detailColumnVisibility;
}
function visibleDetailColumns() {
  const visible = ensureDetailColumnVisibility();
  const cols = detailColumns().filter(([key]) => visible.has(key));
  return cols.length ? cols : detailColumns();   // 전부 끄면 빈 표가 되므로 방어
}
function detailColumnWidths(cols) {
  const weights = cols.map(([key]) => DETAIL_COLUMN_WEIGHT[key] || 8);
  const total = weights.reduce((a, c) => a + c, 0) || 1;
  return weights.map(w => (w / total * 100));
}
/* ── R-023: 열 선택 메뉴 열고 닫는 배선. 결과 목록과 선택 항목 상세가 같이 쓴다.
   .panel 이 overflow:hidden 이라 absolute 메뉴가 잘린다 — body 로 옮기고
   position:fixed 로 버튼 기준 좌표를 계산해 배치한다. */
function wireColumnToggleMenu(btnId, menuId) {
  const btn = document.getElementById(btnId);
  const menu = document.getElementById(menuId);
  if (!btn || !menu) return;
  document.body.appendChild(menu);
  const place = () => {
    const b = btn.getBoundingClientRect(), m = menu.getBoundingClientRect();
    let left = b.right - m.width;
    let top = b.bottom + 6;
    left = Math.max(8, Math.min(left, window.innerWidth - m.width - 8));
    if (top + m.height > window.innerHeight - 8) top = Math.max(8, b.top - m.height - 6);
    menu.style.left = `${Math.round(left)}px`;
    menu.style.top = `${Math.round(top)}px`;
  };
  const close = () => menu.classList.remove("open");
  btn.addEventListener("click", event => {
    event.stopPropagation();
    if (menu.classList.contains("open")) { close(); return; }
    menu.classList.add("open");
    place();
  });
  document.addEventListener("click", event => {
    if (!menu.classList.contains("open")) return;
    if (menu.contains(event.target) || event.target === btn) return;
    close();
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && menu.classList.contains("open")) close();
  });
  window.addEventListener("resize", () => { if (menu.classList.contains("open")) place(); });
  window.addEventListener("scroll", () => { if (menu.classList.contains("open")) place(); }, true);
}
let detailMenuSignature = null;
/* 체크 상태만 맞춘다. 열을 켜고 끌 때마다 메뉴를 통째로 다시 만들면 방금 누른
   체크박스가 DOM 에서 떨어져 나가, 연속으로 두 개를 켜면 두 번째가 먹히지 않는다. */
function syncDetailMenuChecks(menu, allCols, visible) {
  const boxes = Array.from(menu.querySelectorAll(".column-menu-body input"));
  boxes.forEach((box, i) => { if (allCols[i]) box.checked = visible.has(allCols[i][0]); });
  const allBox = menu.querySelector(".column-menu-head input");
  if (allBox) {
    const checked = allCols.filter(([key]) => visible.has(key)).length;
    allBox.checked = checked === allCols.length;
    allBox.indeterminate = checked > 0 && checked < allCols.length;
  }
}
function renderDetailColumnToggleMenu() {
  const menu = document.getElementById("detailColumnToggleMenu");
  if (!menu) return;
  const allCols = detailColumns();
  const visible = ensureDetailColumnVisibility();
  // 헤더 라벨은 탭(Fail Type / Reason)과 리드아웃 이름에 따라 바뀐다 — 그때만 다시 만든다.
  const signature = allCols.map(([key, label]) => `${key}|${label}`).join(",");
  if (detailMenuSignature === signature && menu.childElementCount) {
    syncDetailMenuChecks(menu, allCols, visible);
    return;
  }
  detailMenuSignature = signature;
  menu.innerHTML = "";
  const head = document.createElement("div");
  head.className = "column-menu-head";
  const allItem = document.createElement("label");
  allItem.className = "column-toggle-item";
  const allBox = document.createElement("input");
  allBox.type = "checkbox";
  const syncAll = () => {
    const checked = allCols.filter(([key]) => visible.has(key)).length;
    allBox.checked = checked === allCols.length;
    allBox.indeterminate = checked > 0 && checked < allCols.length;
  };
  allBox.addEventListener("change", () => {
    if (allBox.checked) allCols.forEach(([key]) => visible.add(key));
    else allCols.forEach(([key]) => visible.delete(key));
    renderDetailTable();
  });
  allItem.appendChild(allBox);
  allItem.appendChild(document.createTextNode("전체 선택"));
  head.appendChild(allItem);
  const reset = document.createElement("button");
  reset.type = "button";
  reset.className = "column-menu-reset";
  reset.textContent = "기본값으로";
  reset.addEventListener("click", () => {
    visible.clear();
    defaultDetailColumnKeys().forEach(key => visible.add(key));
    renderDetailTable();
  });
  head.appendChild(reset);
  menu.appendChild(head);
  const body = document.createElement("div");
  body.className = "column-menu-body";
  allCols.forEach(([key, label]) => {
    const item = document.createElement("label");
    item.className = "column-toggle-item";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = visible.has(key);
    box.addEventListener("change", () => {
      if (box.checked) visible.add(key); else visible.delete(key);
      syncAll();
      renderDetailTable();
    });
    item.appendChild(box);
    item.appendChild(document.createTextNode(label));
    body.appendChild(item);
  });
  menu.appendChild(body);
  syncAll();
}
function detailColumns() {
  // 같은 열에 담기는 값의 성격이 탭마다 다르다 — Fail 탭은 이탈 유형(Excessive·Slight…),
  // Abnormal Pass 탭은 판정축(Measured·Delta). 한 이름으로 묶으면 같은 종류로 오해된다. (R-020)
  const specOutHeader = (analysis?.analysis_mode || analysisMode) === "fail" ? "Fail Type" : "Reason";
  const cols = [
    ["sample", "Sample No."], ["spec_out_type", specOutHeader],
    ["pre_value", "Pre"], ["post_t1", postReadoutHeader(1)], ["post_t2", postReadoutHeader(2)], ["post_t3", postReadoutHeader(3)],
    ["unit", "Unit"], ["mea_s", "Z-Score (Value)"], ["diff", "Delta"],
    ["diff_s", "Z-Score (Delta)"], ["graph_exclude", "Exclude"], ["need_bench", "Need Bench?"]
  ];
  return dropPreDependent(cols, PRE_DEPENDENT_DETAIL_COLS);   // R-073
}
  function updatePanelMode() {
    const mode = analysis?.analysis_mode || analysisMode;
    const grid = document.getElementById("passResultsGrid");
    const section = document.querySelector(".analysis-results-section");
    const summaryTitle = document.querySelector(".summary-panel .panel-label");
    const detailTitle = document.querySelector(".detail-panel .panel-label");
    const overPanel = document.querySelector(".over-panel");
    if (grid) grid.classList.toggle("fail-grid", mode === "fail");
    if (section) section.classList.toggle("fail-layout", mode === "fail");
    // 결과 새 창도 본창과 같은 형식으로 통일한다.
    // (예전에는 새 창만 "1./2./3." 번호가 붙은 보고서 형식이었고 Fail 목록과
    //  Abnormal Pass 목록을 별도 패널로 분리했다 — 두 화면을 오갈 때 혼란스러웠다.)
    if (summaryTitle) summaryTitle.lastChild.textContent = "Fail & Abnormal Data Lists - All";
    if (detailTitle) detailTitle.lastChild.textContent = "Fail & Abnormal Data Analysis Result";
    if (overPanel) {
      overPanel.style.display = "none";
      const overTitle = overPanel.querySelector(".panel-label");
      if (overTitle) overTitle.lastChild.textContent = "Abnormal Shift Sample";
    }
    updateResultTabButtons();
    updateResultTabVisibility();
    updateGraphPanels();
  }
function emptyAnalysisPayload(mode = analysisMode, message = "") {
  return {
    results: [],
    selected_summary: [],
    over_sigma: [],
    select_count: 0,
    analysis_mode: mode,
    message
  };
}
function itemKey(row) {
  return row?.item_key || row?.item || "";
}
let itemNameMapCache = null;
let itemNameMapSource = null;
function itemNameMap() {
  // 전체 분석에서 item_key 는 "{item}__{sha1[:10]}" 형태라 그대로 표시하면 안 된다.
  // analysis 응답의 각 행에 깨끗한 item 이름이 함께 오므로 여기서 키->이름 표를 만든다.
  // analysis 객체가 교체되면(새 분석/모드 전환/초기화) 자동으로 다시 만들어진다.
  if (itemNameMapCache && itemNameMapSource === analysis) return itemNameMapCache;
  const map = new Map();
  for (const list of [analysis?.results, analysis?.selected_summary]) {
    for (const row of (list || [])) {
      const key = itemKey(row);
      if (key && row?.item && !map.has(key)) map.set(key, row.item);
    }
  }
  itemNameMapCache = map;
  itemNameMapSource = analysis;
  return map;
}
function itemDisplayName(key) {
  const data = itemCache[key];
  if (data?.item) return data.item;
  if (data?.display_item) return data.display_item;
  // 아직 클릭하지 않아 itemCache 에 없는 항목: payload 에서 이름을 찾는다.
  const name = itemNameMap().get(key);
  if (name) return name;
  // 최후 방어 — 그래도 못 찾으면 해시 접미사만 떼어낸다.
  return String(key || "").replace(/__[0-9a-f]{10}$/, "");
}
function summaryRowForItem(key) {
  return (analysis?.results || []).find(row => itemKey(row) === key)
    || (analysis?.selected_summary || []).find(row => itemKey(row) === key);
}
function selectedResultRow() {
  return summaryRowForItem(selectedItem);
}
function selectedItemTitleName() {
  const data = itemCache[selectedItem];
  const row = selectedResultRow();
  return data?.item || row?.item || data?.display_item || selectedItem || "";
}
function updateChartTitles() {
  const itemName = selectedItemTitleName();
  const nameNode = document.getElementById("graphItemName");
  if (nameNode) nameNode.textContent = itemName || "—";
  renderGraphExcludeNote();
}
function updateGraphPanels() {
  /* R-073: Post Only 결과로 바뀌면 Diff. CDF / Scattered Plot 탭이 사라진다.
     보고 있던 탭이 그 둘이면 아무 패널도 안 켜져 빈 칸이 되므로 CDF 로 되돌린다. */
  if (!graphTabOptions().some(([key]) => key === activeGraphTab)) activeGraphTab = "cdf";
  const panelMap = {
    cdf: "chart-panel",
    diff: "diff-cdf-panel",
    ppf: "ppf-panel",
    scatter: "scatter-panel",
    wafer: "wafer-panel"          // R-070
  };
  const canvasMap = {
    cdf: "cdfCanvas",
    diff: "diffCdfCanvas",
    ppf: "ppfCanvas",
    scatter: "scatterCanvas",
    wafer: "waferCanvas"
  };
  document.querySelectorAll(".graph-tabs button").forEach(button => {
    button.classList.toggle("active", button.dataset.graph === activeGraphTab);
  });
  Object.entries(panelMap).forEach(([key, className]) => {
    document.querySelectorAll(`.${className}`).forEach(panel => {
      panel.classList.toggle("active-graph", key === activeGraphTab);
    });
  });
  const copyBtn = document.querySelector(".crow.gsum .copy-chart-btn");
  if (copyBtn) copyBtn.dataset.canvas = canvasMap[activeGraphTab] || "cdfCanvas";
}
function itemOptionText(row) {
  return row.test_number ? `${row.test_number} - ${row.item}` : (row.item || "");
}
function resetAnalysisFilters() {
  analysisFilters = {
    reliability_item: "",
    ft_temp_multi: false,
    ft_temps: { Room: true, Hot: false, Cold: false },
    readouts: { pre_t0: true, post_t1: true, post_t2: true, post_t3: true },
    fail_exception: false,
    other_units: true        /* R-095 */
  };
}
function availableFilterTemps() {
  return ["Room", "Hot", "Cold"];
}
function ensureFtTempState() {
  if (!analysisFilters.ft_temps) analysisFilters.ft_temps = { Room: true, Hot: false, Cold: false };
  availableFilterTemps().forEach(temp => {
    if (analysisFilters.ft_temps[temp] === undefined) analysisFilters.ft_temps[temp] = temp === "Room";
  });
}
function selectedFtTemps() {
  ensureFtTempState();
  return availableFilterTemps().filter(temp => analysisFilters.ft_temps?.[temp]);
}
function setOnlyFtTemp(temp) {
  ensureFtTempState();
  availableFilterTemps().forEach(candidate => {
    analysisFilters.ft_temps[candidate] = candidate === temp;
  });
}
function tempSelectionCount() {
  return selectedFtTemps().length;
}
function singleSelectedFtTemp() {
  const temps = selectedFtTemps();
  return temps.length === 1 ? temps[0] : "";
}
function tempMatchesFilters(temp) {
  const temps = selectedFtTemps();
  if (!temps.length) return false;
  if (!temp) return true;
  return temps.includes(temp);
}
function graphTempMatches(temp) {
  return tempMatchesFilters(temp);
}
/* ── R-026: 실용적 유의성 게이트 ─────────────────────────────────────────
   판정(Grubbs)은 "통계적으로 튀는가"만 본다. 산포가 극히 작은 항목에서는 스펙폭의
   0.01% 밖에 안 움직인 샘플도 z-score 가 커져 SELECT 가 된다. 여기서는 그런 건들을
   화면에서만 접는다 — 서버의 result 필드도 골든 스냅샷도 바뀌지 않는다.

   행 단위 비율은 여기서 계산하고(상세 표), 항목 단위 집계는 서버가 payload.shift_gate 로
   내려준다(항목 표·요약). 항목 표는 첫 화면에 전 항목을 그려야 하는데 상세는 /item 으로
   지연 로딩돼서, 프런트가 항목 판정을 하려면 항목 수만큼 왕복해야 하기 때문이다.
   상세 행의 pre/post 와 항목의 LL/UL 은 반올림 없이 float64 원본이 오므로 서버 집계와
   여기 계산이 비트 단위로 일치한다. */
let detailBasis = "shift";   // pass 모드: "shift" = 스펙 대비(기본) | "sigma" = 산포(기존 Grubbs)
/* R-032: fail 모드 기준. "no-tail" = Marginal(Tail) 제외(기본) | "all" = 전체.
   Tail 은 규격은 벗어났지만 이탈량이 1% 미만이고 Mea·Diff 가 함께 임계를 넘지도 않은 건 —
   신뢰성 시험 후 모집단이 열화로 통째로 밀리면서 원래 경계에 있던 유닛이 딸려 넘어간 경우가
   여기 모인다. 혼자 유독 많이 움직여서 넘어간 것(Excessive/Slight)과 구분해 접는다. */
let failBasis = "no-tail";
function failGateInfo(payload = analysis) {
  const info = payload?.fail_gate;
  return (info && info.items) ? info : null;
}
function failGateOn(payload = analysis) {
  if (failBasis !== "no-tail") return false;
  if ((payload?.analysis_mode || analysisMode) !== "fail") return false;
  return !!failGateInfo(payload);
}
function failKeptSamples(key, payload = analysis) {
  const entry = failGateInfo(payload)?.items?.[key];
  return entry ? (entry.kept || []).map(String) : null;
}
function failItemFolded(key, payload = analysis) {
  const kept = failKeptSamples(key, payload);
  return kept !== null && kept.length === 0;
}
function failMarginalType(payload = analysis) {
  return failGateInfo(payload)?.excluded_type || "Tail";
}
/* R-061: 벤치에서 접히는 유형이 둘이 될 수 있다 (Tail = 꼬리, Unstable = 재시험 회복).
   옛 payload 는 excluded_types 가 없으므로 excluded_type 하나로 되돌아간다. */
function failExcludedTypes(payload = analysis) {
  const info = failGateInfo(payload);
  const list = info?.excluded_types;
  return Array.isArray(list) && list.length ? list : [failMarginalType(payload)];
}
function shiftGateInfo(payload = analysis) {
  const info = payload?.shift_gate;
  return (info && info.items) ? info : null;
}
function shiftGateTau(payload = analysis) {
  const tau = Number(shiftGateInfo(payload)?.tau);
  return Number.isFinite(tau) && tau > 0 ? tau : 0.05;
}
// Fail 탭에는 적용하지 않는다 — 이미 규격을 벗어난 유닛이라 "스펙 대비 미미"가 성립 안 함.
// 게이트 정보가 없는 payload(구 캐시 등)도 비활성 = 아무것도 접지 않는다.
function shiftGateOn(payload = analysis) {
  if (detailBasis !== "shift") return false;
  if ((payload?.analysis_mode || analysisMode) === "fail") return false;
  return !!shiftGateInfo(payload);
}
function specWidthOf(itemData) {
  const ll = Number(itemData?.lower_limit);
  const ul = Number(itemData?.upper_limit);
  if (!Number.isFinite(ll) || !Number.isFinite(ul)) return null;
  const width = Math.abs(ul - ll);
  return width || null;
}
function shiftSpecRatio(row, itemData) {
  const width = specWidthOf(itemData);
  if (width === null) return null;
  const pre = Number(row?.pre_value);
  const post = Number(row?.post_value);
  if (!Number.isFinite(pre) || !Number.isFinite(post)) return null;
  return Math.abs(post - pre) / width;
}
/* R-029: SELECT 를 만든 축의 "스펙 대비 크기". 서버 spec_relative_size() 와 같은 식이다.
   Mea 축 → |값-평균|/스펙폭,  Delta 축 → |Post-Pre|/스펙폭, 둘 다면 큰 쪽.
   Mea 축은 |값-평균|/스펙폭 = z/(6·Cp) 이므로 tau 하나가 Cp 비례 가중 임계가 된다. */
function specRelativeSize(row, itemData, resultRow) {
  const width = specWidthOf(itemData);
  if (width === null) return null;
  const sizes = [];
  const meaS = Number(row?.mea_s);
  const meaTh = Number(resultRow?.mea_threshold ?? itemData?.mea_threshold);
  const mean = Number(resultRow?.post_mean);
  const post = Number(row?.post_value);
  if (Number.isFinite(meaS) && Number.isFinite(meaTh) && meaTh > 0 && Math.abs(meaS) > meaTh
      && Number.isFinite(mean) && Number.isFinite(post)) {
    sizes.push(Math.abs(post - mean) / width);
  }
  const diffS = Number(row?.diff_s);
  const diffTh = Number(resultRow?.diff_threshold ?? itemData?.diff_threshold);
  if (Number.isFinite(diffS) && Number.isFinite(diffTh) && diffTh > 0 && Math.abs(diffS) > diffTh) {
    const ratio = shiftSpecRatio(row, itemData);
    if (ratio !== null) sizes.push(ratio);
  }
  const finite = sizes.filter(Number.isFinite);
  return finite.length ? Math.max(...finite) : null;
}
function detailRowFolded(row, itemData, resultRow) {
  const size = specRelativeSize(row, itemData, resultRow);
  return size !== null && size < shiftGateTau();
}
function itemGateCounts(key, payload = analysis) {
  return shiftGateInfo(payload)?.items?.[key] || null;
}
function itemFoldedByGate(key, payload = analysis) {
  const counts = itemGateCounts(key, payload);
  return !!counts && !counts.kept;
}
function gateTotals(payload = analysis) {
  // 현재 필터·기준 상태에서 화면이 말해야 할 "항목 / 샘플" 수 (R-027 요약 병기용).
  const rows = (payload?.selected_summary || []).filter(row => rowMatchesPayloadFilters(row, payload));
  const on = shiftGateOn(payload);
  let items = 0, samples = 0, foldedItems = 0, foldedSamples = 0;
  rows.forEach(row => {
    const key = itemKey(row);
    const counts = itemGateCounts(key, payload);
    const total = Number(row.qty) || 0;
    if (on && counts) {
      if (counts.kept) { items += 1; samples += counts.kept; }
      else foldedItems += 1;
      foldedSamples += counts.folded || 0;
    } else {
      items += 1;
      samples += total;
    }
  });
  return { items, samples, foldedItems, foldedSamples };
}
function renderShiftGateNote() {
  const node = document.getElementById("shiftGateNote");
  if (!node) return;
  updateBasisBars();
  if ((analysis?.analysis_mode || analysisMode) === "fail" && failBasis === "no-tail"
      && (analysis?.selected_summary || []).length && !failGateInfo()) {
    node.classList.remove("is-on");                       // R-034 안전망 (fail 쪽)
    node.textContent = "이 결과에는 기준 정보가 없습니다 — 다시 분석하세요 (옛 캐시)";
    return;
  }
  if (failGateOn()) {
    // R-032: fail 모드에서는 접힌 Marginal 건수를 표시한다.
    const info = failGateInfo();
    const folded = Object.values(info?.items || {}).reduce((sum, x) => sum + (x.folded || 0), 0);
    node.classList.toggle("is-on", !!folded);
    node.textContent = folded
      ? `Marginal ${folded}건 제외 (${failMarginalType()} — 이동량이 집단 범위 안)`
      : `Marginal 제외 없음`;
    return;
  }
  if (!shiftGateOn()) {
    // R-034 안전망: 게이트 정보가 없는 payload(옛 캐시 등)면 탭이 조용히 안 먹는다.
    // 왜 안 되는지 화면에 말해준다 — 이게 없어서 진단이 오래 걸렸다.
    const stale = detailBasis === "shift"
      && (analysis?.analysis_mode || analysisMode) !== "fail"
      && (analysis?.selected_summary || []).length
      && !shiftGateInfo();
    node.classList.remove("is-on");
    node.textContent = stale ? "이 결과에는 기준 정보가 없습니다 — 다시 분석하세요 (옛 캐시)" : "";
    return;
  }
  const { foldedItems, foldedSamples } = gateTotals();
  node.classList.add("is-on");
  const pct = (shiftGateTau() * 100).toFixed(shiftGateTau() < 0.01 ? 2 : 0);
  node.textContent = foldedSamples
    ? `스펙 대비 미미 ${foldedSamples}건 제외 (항목 ${foldedItems}개 · 스펙폭의 ${pct}% 미만)`
    : `스펙 대비 미미 제외 없음 (기준 ${pct}%)`;
}
/* R-073: Post Only 로 돌린 결과인가. 체크박스가 아니라 **분석 결과**를 본다 —
   분석 뒤에 체크박스만 바꿔도 화면이 따라 바뀌면 보고 있는 결과와 어긋난다.
   옛 캐시에는 include_pre 가 없으므로 없으면 Pre 가 있는 것으로 본다. */
function preAvailable(payload = analysis) {
  return (payload?.include_pre ?? true) !== false;
}
function renderPostOnlyNote() {
  const node = document.getElementById("postOnlyNote");
  if (!node) return;
  const on = !!analysis && !preAvailable();
  node.classList.toggle("is-on", on);
  node.textContent = on ? "Post Only — Pre 비교 항목(Delta · Diff. CDF · Scattered Plot · T0)은 제외됐습니다" : "";
}
function updateBasisBars() {
  // R-032: pass 모드는 "스펙 대비/산포", fail 모드는 "Marginal 제외/전체" — 성격이 달라 바를 나눈다.
  const isFail = (analysis?.analysis_mode || analysisMode) === "fail";
  const passBar = document.getElementById("detailBasisBar");
  const failBar = document.getElementById("failBasisBar");
  if (passBar) passBar.hidden = isFail;
  if (failBar) failBar.hidden = !isFail;
  /* R-073: 산포(Delta) 축은 Pre 가 있어야 성립한다. Post Only 면 그 축으로 걸린 건이
     하나도 없으므로 탭을 감추고 스펙 대비 기준으로 고정한다. */
  const sigmaBtn = document.getElementById("basisSigmaBtn");
  if (sigmaBtn) {
    const hideSigma = !preAvailable();
    sigmaBtn.hidden = hideSigma;
    if (hideSigma && detailBasis === "sigma") {
      detailBasis = "shift";
      document.querySelectorAll("#detailBasisBar button").forEach(button => {
        button.classList.toggle("active", button.dataset.basis === detailBasis);
      });
    }
  }
  renderPostOnlyNote();
  document.querySelectorAll("#failBasisBar button").forEach(button => {
    button.classList.toggle("active", button.dataset.failBasis === failBasis);
  });
}
function setFailBasis(basis) {
  const next = basis === "all" ? "all" : "no-tail";
  if (next === failBasis) return;
  failBasis = next;
  updateBasisBars();
  ensureSelectedItemVisibleForActiveTab();
  renderSummary();
  renderDetailTable();
  drawCharts();
}
function setDetailBasis(basis) {
  const next = basis === "sigma" ? "sigma" : "shift";
  if (next === detailBasis) return;
  detailBasis = next;
  document.querySelectorAll("#detailBasisBar button").forEach(button => {
    button.classList.toggle("active", button.dataset.basis === detailBasis);
  });
  // 기준이 바뀌면 지금 보던 항목이 사라질 수 있다 — 목록에 남는 항목으로 옮긴다.
  ensureSelectedItemVisibleForActiveTab();
  renderSummary();
  renderDetailTable();
  drawCharts();
}
function rowMatchesAnalysisFilters(row) {
  if (!analysis?.total_analysis) return true;
  if (analysisFilters.reliability_item && row.reliability_item !== analysisFilters.reliability_item) return false;
  if (!tempMatchesFilters(row.ft_temp)) return false;
  return true;
}
/* ignoreItem: 신뢰성 항목 필터만 건너뛴다 (온도 필터는 그대로).
   R-058 — 항목 칩의 왼쪽 수는 "그 항목의 Select 유닛 수" 여야 하는데, 이 필터를
   그대로 타는 바람에 HAST 를 고르면 HTOL·TC… 의 행이 전부 걸러져 0 이 됐다.
   분모는 unit_counts 에서 오므로 멀쩡했고, 그래서 "0 / 80" 처럼 어긋나 보였다. */
function rowMatchesPayloadFilters(row, payload, ignoreItem = false) {
  if (!payload?.total_analysis) return true;
  if (!ignoreItem && analysisFilters.reliability_item
      && row.reliability_item !== analysisFilters.reliability_item) return false;
  if (!tempMatchesFilters(row.ft_temp)) return false;
  return true;
}
function payloadForMode(mode) {
  const resultMode = mode === "fail" ? "fail" : "pass";
  if (modePayloads[resultMode]) return modePayloads[resultMode];
  if ((analysis?.analysis_mode || analysisMode) === resultMode) return analysis;
  return null;
}
function activatePayloadMode(mode, item = "") {
  const payload = payloadForMode(mode);
  if (!payload) return false;
  analysisMode = mode === "fail" ? "fail" : "pass";
  analysis = payload;
  itemCache = payload.items || {};
  if (item) selectedItem = item;
  return true;
}
/* ── R-054: 그래프 영역 Item 검색 ──────────────────────────────
   항목이 수백 개라 드롭박스를 끝까지 훑어 찾기 어렵다. 검색어를 넣으면 드롭박스
   목록 자체가 줄어, 드롭박스나 방향키로 넘길 때 검색된 것만 순서대로 보게 된다.
   완전 일치가 아니라 부분 일치(대소문자 무시)이고, 공백으로 나눈 여러 낱말은 AND 다.
   Test No. 도 대상이다 — 드롭박스에 "9.8 - VSTART" 로 보이므로 그 문자열로 찾는다.
   표시만 바꾼다 — 판정·집계·표에는 전혀 관여하지 않는다. */
let graphItemQuery = "";
/* ── R-064: 배지 카드로 유형 거르기 ───────────────────────────────
   배지 숫자만 보고는 "그래서 그게 어느 건인데" 를 알 수 없어 표를 손으로 뒤져야 했다.
   카드를 누르면 그 유형의 유닛만 남긴다 — 항목 기준 표·샘플 기준 표·선택 항목 상세
   표·그래프(드롭박스·CDF·산점도)가 함께 따라간다.

   표시 전용이다. payload·캐시 스키마·판정에 전혀 관여하지 않고, 배지 숫자 자체도
   필터와 무관하게 그대로 둔다 — 필터를 걸었다고 숫자가 변하면 기준을 잃는다.
     ""          필터 없음(기본)
     "<유형명>"  그 유형만 (Excessive / Separated / Tail / Unstable …)
     "__kept__"  제외 유형(Tail·Unstable)을 뺀 전부 = 벤치 검토 필요 */
const TYPE_FILTER_KEPT = "__kept__";
let typeFilter = "";
/* 지금 조건에서 "필터에 걸리는 샘플" 집합. 없으면 null(= 거르지 않음). */
function typeFilterSamples() {
  if (!typeFilter || !analysis) return null;
  const sets = unitTypeSetsByCondition();
  const excluded = (analysis.analysis_mode || analysisMode) === "fail" ? failExcludedTypes() : [];
  const out = new Set();
  Object.keys(sets).forEach(conditionKeyName => {
    const byType = sets[conditionKeyName] || {};
    Object.keys(byType).forEach(type => {
      const take = typeFilter === TYPE_FILTER_KEPT ? !excluded.includes(type) : type === typeFilter;
      if (take) byType[type].forEach(sample => out.add(String(sample)));
    });
  });
  return out;
}
/* 매 행마다 Set 을 다시 만들면 표가 수백 행일 때 눈에 띄게 느려진다. 한 번 그릴 때
   한 번만 만들어 두고 쓴다 — 필터·탭·분석이 바뀌면 버린다. */
let typeFilterCache = null;
function typeFilterSet() {
  if (typeFilterCache === null) typeFilterCache = { set: typeFilterSamples() };
  return typeFilterCache.set;
}
function invalidateTypeFilter() { typeFilterCache = null; }
function typeFilterOn() { return !!typeFilter; }
function sampleMatchesTypeFilter(sample) {
  const set = typeFilterSet();
  return !set || set.has(String(sample));
}
/* 항목은 "그 유형 샘플이 하나라도 걸린 항목인가" 로 남긴다.

   itemCache 는 **선택한 항목의 상세만** 들고 있어서 그걸로 판단하면 나머지 항목이
   전부 통과해 표가 거의 안 걸러진다. over_sigma 는 샘플마다 "그 샘플이 걸린 항목
   목록(items)" 을 들고 있고 전 항목을 덮으므로, 이것과 유형별 샘플 집합을 맞춰
   항목 키 집합을 만든다. */
/* R-064 보완(5차): 배지 하나를 누르면 "그 배지가 센 유닛" 과 "그 유형의 데이터" 가
   동시에 걸려야 한다 (Eden 님 확정).

     · 어느 유닛을 볼지 — 배지와 같은 규칙. unit_types 의 대표 유형(R-053: 한 유닛은
       가장 심한 유형 하나에만)이 고른 유형인 유닛만. 그래서 배지 숫자와 표의 행 수가
       같아진다.
     · 그 유닛 안에서 무엇을 볼지 — item_types 의 항목 단위 유형. 대표 유형이
       Excessive 인 유닛의 Tail 항목은 Excessive 배지에서도 보이지 않는다.

   두 조건을 한 번에 담은 (항목, 유닛) 쌍 집합을 만들어 표·상세·그래프·웨이퍼 맵이
   모두 이것 하나를 본다. 배지를 아무것도 안 고르면 전부 보인다. */
function typeFilterBuild() {
  if (typeFilterCache && typeFilterCache.pairs) return typeFilterCache;
  const unitSet = typeFilterSet();                 // 배지와 같은 유닛 집합
  const pairs = new Set();
  const items = new Set();
  if (!unitSet) return { pairs: null, items: null };
  const rows = (analysis?.item_types || {}).rows || [];
  if (rows.length) {
    const excluded = (analysis?.analysis_mode || analysisMode) === "fail" ? failExcludedTypes() : [];
    rows.forEach(row => {
      if (!rowMatchesPayloadFilters(row, analysis)) return;
      if (!unitSet.has(String(row.sample))) return;          // 배지가 센 유닛만
      const take = typeFilter === TYPE_FILTER_KEPT
        ? !excluded.includes(row.type)
        : row.type === typeFilter;
      if (!take || !row.item) return;
      pairs.add(typeFilterPairKey(row.item, row.sample));
      items.add(String(row.item));
    });
  } else {
    /* 옛 캐시(item_types 이전)로 열린 결과는 유닛 단위로만 거른다.
       CACHE_SCHEMA 가 올라가 재분석되면 위 경로를 탄다. */
    (analysis?.over_sigma || []).forEach(row => {
      if (!rowMatchesPayloadFilters(row, analysis)) return;
      if (!unitSet.has(String(row.sample))) return;
      (row.items || []).forEach(item => {
        if (!item) return;
        pairs.add(typeFilterPairKey(item, row.sample));
        items.add(String(item));
      });
    });
  }
  if (typeFilterCache) { typeFilterCache.pairs = pairs; typeFilterCache.items = items; }
  return { pairs, items };
}
function typeFilterItemKeys() {
  return typeFilterBuild().items;
}
function itemMatchesTypeFilter(row) {
  const keys = typeFilterItemKeys();
  return !keys || keys.has(itemKey(row));
}
function typeFilterPairSet() {
  return typeFilterBuild().pairs;
}
function typeFilterPairKey(item, sample) {
  return String(item) + "\u0000" + String(sample);
}
/** 이 (항목, 유닛) 이 지금 고른 배지에 들어가는가. */
function pairMatchesTypeFilter(item, sample) {
  const pairs = typeFilterPairSet();
  if (!pairs) return true;
  return pairs.has(typeFilterPairKey(item, sample));
}
async function applyTypeFilter(value) {
  typeFilter = (typeFilter === value) ? "" : (value || "");   // 같은 카드 재클릭 = 해제
  invalidateTypeFilter();
  itemSampleFocus = null;                                      // R-066
  // 보던 항목이 필터에 안 걸리면 첫 항목으로 옮긴다 (R-054 검색과 같은 규칙).
  const keys = graphItemKeys();                                // R-067
  if (keys.length && !keys.includes(selectedItem)) {
    selectedItem = keys[0];
    highlightSample = null;
    highlightMode = null;
    detailSampleFocus = null;
    itemSampleFocus = null;                      // R-066
    await refreshSelectedItem();
    renderSummaryStrip();
    return;
  }
  renderItemSelect();
  renderItemSearchCount();
  renderResultTable();
  renderOverTable();
  renderDetailTable();
  renderSummaryStrip();
  drawCharts();
}
function graphItemMatches(row) {
  const query = graphItemQuery.trim().toLowerCase();
  if (!query) return true;
  const text = itemOptionText(row).toLowerCase();
  return query.split(/\s+/).every(token => text.includes(token));
}
function searchedResultRows() {
  return filteredResultRows().filter(graphItemMatches);
}
/* R-067: 그래프 드롭다운은 판정에 걸린 항목이 아니라 **전체 시험 항목** 을 담는다.
   단 유형 필터가 켜져 있으면 그 유형 항목만 남긴다 — R-064 의 "배지를 누르면
   표·드롭박스·그래프가 모두 따라간다" 를 지키기 위해서다 (Eden 님 확정 (나)안).
   전체 목록은 값이 없는 이름표라, 안 걸린 항목을 고르면 /item 으로 따로 불러온다. */
function graphItemRows() {
  if (typeFilterOn()) return searchedResultRows();
  return graphItemTotalRows().filter(graphItemMatches);
}
function graphItemKeys() {
  return graphItemRows().map(itemKey);
}
/* 검색 카운터의 분모 — graphItemRows() 와 같은 목록에서 검색어만 뺀 것. */
function graphItemTotalRows() {
  if (typeFilterOn()) return filteredResultRows();
  const all = (analysis?.all_items || []).filter(row => rowMatchesPayloadFilters(row, analysis));
  return all.length ? all : filteredResultRows();
}
function renderItemSearchCount() {
  const wrap = document.getElementById("itemSearchWrap");
  const countEl = document.getElementById("itemSearchCount");
  const input = document.getElementById("itemSearch");
  if (input && input.value !== graphItemQuery) input.value = graphItemQuery;
  if (wrap) wrap.classList.toggle("on", !!graphItemQuery);
  if (!countEl) return;
  if (!graphItemQuery) { countEl.textContent = ""; countEl.classList.remove("none"); return; }
  const hit = graphItemRows().length;
  const total = graphItemTotalRows().length;
  countEl.textContent = `${hit} / ${total}`;
  countEl.classList.toggle("none", hit === 0);
}
async function applyGraphItemQuery(value) {
  graphItemQuery = value || "";
  const keys = graphItemKeys();             // R-067
  // 보고 있던 항목이 검색어에 안 걸리면 첫 결과로 옮긴다 — 검색하자마자 그래프가
  // 바뀌는 쪽이, 목록에 없는 항목이 선택된 채 남는 것보다 덜 헷갈린다(Eden 님 확정).
  // 하나도 안 걸리면 그래프는 그대로 두고 드롭박스만 비운다.
  if (keys.length && !keys.includes(selectedItem)) {
    selectedItem = keys[0];
    highlightSample = null;
    highlightMode = null;
    await refreshSelectedItem();
    return;
  }
  renderItemSelect();
  renderItemSearchCount();
}
function filteredResultRows() {
  return (analysis?.results || [])
    .filter(rowMatchesAnalysisFilters)
    // R-026 / R-032: 목록에서 뺀 항목이 자동 선택되지 않도록 같은 기준을 적용한다.
    .filter(row => !(shiftGateOn() && itemFoldedByGate(itemKey(row))))
    .filter(row => !(failGateOn() && failItemFolded(itemKey(row))))
    // R-064: 배지 카드 유형 필터. 여기에 얹으면 표·드롭박스·그래프가 모두 따라온다.
    .filter(itemMatchesTypeFilter);
}
function ensureSelectedItemVisible() {
  // R-067: 드롭다운이 전체 항목을 담으므로, 판정에 안 걸린 항목을 고른 상태도
  // 유효하다. 그 목록에 있으면 그대로 둔다.
  const graphKeys = graphItemKeys();
  if (graphKeys.includes(selectedItem)) return;
  const rows = filteredResultRows();
  if (!rows.length) {
    selectedItem = graphKeys.length ? graphKeys[0] : "";
    return;
  }
  if (!rows.some(row => itemKey(row) === selectedItem)) {
    selectedItem = itemKey(rows[0]);
  }
}
/* R-030: 서버 CdfCompareApp.sample_sort_key 와 같은 규칙 — 숫자로 읽히면 숫자 우선,
   아니면 문자열. 두 탭이 같은 순서를 쓰게 하려고 프런트에서 맞춘다. */
function sampleSortKey(sample) {
  const text = String(sample ?? "").trim();
  const number = Number(text);
  return (text !== "" && Number.isFinite(number)) ? [0, number] : [1, text.toLowerCase()];
}
function compareSamples(a, b) {
  const ka = sampleSortKey(a), kb = sampleSortKey(b);
  if (ka[0] !== kb[0]) return ka[0] - kb[0];
  if (ka[1] < kb[1]) return -1;
  if (ka[1] > kb[1]) return 1;
  return 0;
}
/* R-038: 배지·칩·Q'ty 가 모두 "게이트 적용 후 고유 유닛 수" 를 쓴다.
   over_sigma 는 샘플당 한 행이라 행 수가 곧 유닛 수다 — Q'ty 합(항목x샘플 쌍)과 다르고,
   "총 - Select = No Select" 가 성립하려면 반드시 유닛 기준이어야 한다.
   payload 를 인자로 받는 이유: 칩이 지금 보는 탭이 아닌 쪽 숫자도 함께 그린다. */
function gateKeptSamples(itemKeyValue, payload = analysis) {
  const mode = payload?.analysis_mode || analysisMode;
  if (mode === "fail") return failKeptSamples(itemKeyValue, payload);
  const entry = shiftGateInfo(payload)?.items?.[itemKeyValue];
  return entry ? (entry.kept_samples || []).map(String) : null;
}
function gateOnFor(payload = analysis) {
  return ((payload?.analysis_mode || analysisMode) === "fail")
    ? failGateOn(payload) : shiftGateOn(payload);
}
function selectUnitRowsRaw(payload = analysis, ignoreItem = false) {
  return (payload?.over_sigma || []).filter(row => rowMatchesPayloadFilters(row, payload, ignoreItem));
}
function applyGateToUnitRows(rows, payload = analysis) {
  return rows
    .map(row => ({
      ...row,
      items: (row.items || []).filter(item => {
        const kept = gateKeptSamples(item, payload);
        return kept === null || kept.includes(String(row.sample));
      }),
    }))
    .filter(row => row.items.length);
}
function selectUnitRows(payload = analysis) {
  // 현재 기준 탭 상태를 반영한다 (표·Q'ty·칩용).
  const rows = selectUnitRowsRaw(payload);
  return gateOnFor(payload) ? applyGateToUnitRows(rows, payload) : rows;
}
/* R-041: 배지는 기준 탭과 무관하게 "볼 것 / 접은 것"을 함께 보여준다. 그래서 게이트를
   켠 수와 안 켠 수를 둘 다 구한다 — 켠 수 = 벤치 검토 필요, 차이 = Marginal. */
function selectUnitCountsByCondition(payload, applyGate, ignoreItem = false) {
  const rows = applyGate
    ? applyGateToUnitRows(selectUnitRowsRaw(payload, ignoreItem), payload)
    : selectUnitRowsRaw(payload, ignoreItem);
  const sets = {};
  rows.forEach(row => {
    const key = conditionKey(row.reliability_item, row.ft_temp);
    (sets[key] = sets[key] || new Set()).add(String(row.sample));
  });
  const out = {};
  Object.keys(sets).forEach(key => { out[key] = sets[key].size; });
  return out;
}
/* R-053: 유형별 유닛 수. 세는 방식은 selectUnitCountsByCondition 과 똑같다 —
   조합(신뢰성 항목 x 온도)마다 샘플 Set 을 만들고, 화면 필터가 고른 조합만 합친다.
   온도가 다르면 같은 유닛의 재측정이라 합집합을 쓸 수 없기 때문이다 (R-040).
   서버가 유닛 하나를 가장 심한 유형 하나에만 넣어 주므로 카드 합이 유닛 수와 맞는다. */
function unitTypeSetsByCondition(payload = analysis) {
  const rows = ((payload?.unit_types || {}).rows || [])
    .filter(row => rowMatchesPayloadFilters(row, payload));
  const sets = {};
  rows.forEach(row => {
    const key = conditionKey(row.reliability_item, row.ft_temp);
    const byType = sets[key] = sets[key] || {};
    (byType[row.type] = byType[row.type] || new Set()).add(String(row.sample));
  });
  return sets;
}
function unitTypeCounts(payload = analysis) {
  const sets = unitTypeSetsByCondition(payload);
  const item = analysisFilters.reliability_item || "";
  const keys = item ? [conditionKey(item, representativeTemp(item, payload))] : Object.keys(sets);
  const out = {};
  keys.forEach(key => {
    Object.keys(sets[key] || {}).forEach(type => {
      out[type] = (out[type] || 0) + sets[key][type].size;
    });
  });
  return out;
}
function unitTypeOrder(payload = analysis) {
  return (payload?.unit_types || {}).order || [];
}
function selectUnitCountWithGate(payload, applyGate) {
  const item = analysisFilters.reliability_item || "";
  const byCondition = selectUnitCountsByCondition(payload, applyGate);
  if (!item) return Object.values(byCondition).reduce((sum, n) => sum + n, 0);
  return byCondition[conditionKey(item, representativeTemp(item, payload))] || 0;
}
/* R-040: 유닛 수는 조합(신뢰성 항목 x 온도) 단위로 센다.
   온도는 같은 유닛의 재측정이라 더할 수 없고, 이 데이터는 DEVICE_ID 가 비거나 중복인
   레코드가 있어 합집합도 못 쓴다(서버 unit_census_from_records 주석 참조).
   그래서 화면의 FT TEMP 필터가 고른 온도의 파일 숫자를 그대로 쓴다 — 파일과 정확히 맞는다.
   Multi 로 여러 온도를 켜면 유닛이 가장 많은 온도 하나를 대표로 쓴다(섞으면 산수가 깨진다). */
function conditionKey(reliabilityItem, temp) {
  return `${reliabilityItem || ""}||${temp || ""}`;
}
function representativeTemp(reliabilityItem, payload = analysis) {
  const byCondition = payload?.unit_counts?.by_condition || {};
  const temps = selectedFtTemps();
  let best = null, bestTotal = -1;
  temps.forEach(temp => {
    const entry = byCondition[conditionKey(reliabilityItem, temp)];
    const total = entry ? (entry.total || 0) : -1;
    if (total > bestTotal) { bestTotal = total; best = temp; }
  });
  return best;
}
function unitTotalsFor(reliabilityItem, payload = analysis) {
  const info = payload?.unit_counts;
  if (!info) return null;
  if (!reliabilityItem) return info;
  const temp = representativeTemp(reliabilityItem, payload);
  const byCondition = info.by_condition;
  // by_condition 이 있으면 그게 정답이다. 고른 온도에 데이터가 없으면 0 을 보여줘야지,
  // 다른 온도 숫자로 대신하면 Select 0 옆에 총 300 이 뜨는 어긋남이 생긴다 (R-040).
  if (byCondition) {
    return byCondition[conditionKey(reliabilityItem, temp)] || { total: 0, fail: 0, pass: 0 };
  }
  return (info.by_reliability || {})[reliabilityItem] || null;
}
function selectUnitCount(payload = analysis) {
  return selectUnitCountWithGate(payload, gateOnFor(payload));
}
function selectUnitCountByReliability(payload) {
  // 칩은 두 탭 모두 기준 탭을 따른다 (R-041).
  // R-058: 항목 필터는 건너뛴다 — 지금 고른 항목뿐 아니라 모든 항목의 수를 그려야 한다.
  const byCondition = selectUnitCountsByCondition(payload, gateOnFor(payload), true);
  const out = {};
  Object.keys(payload?.unit_counts?.by_reliability || {}).forEach(item => {
    out[item] = byCondition[conditionKey(item, representativeTemp(item, payload))] || 0;
  });
  return out;
}
function overSigmaRowsRaw() {
  // R-030: Fail 모드는 서버가 sample 정렬을 하지 않는다 — analyze_fail_to_json 의 over_rows 가
  // over.items() 를 그대로 순회해서 항목 순회 순서가 그대로 나온다(pass 모드는 sample_sort_key
  // 로 정렬한다). over_sigma 는 골든 스냅샷 비교 대상이라 서버 순서를 바꾸면 회귀가 깨지므로
  // 표시 계층에서 정렬한다. pass 모드는 이미 같은 규칙이라 이 정렬이 멱등이다.
  // filter() 가 새 배열을 주므로 sort() 가 analysis.over_sigma 를 건드리지 않는다.
  return (analysis?.over_sigma || [])
    .filter(rowMatchesAnalysisFilters)
    .sort((a, b) => compareSamples(a.sample, b.sample));
}
function overSigmaRows() {
  // R-038: 두 모드를 같은 규칙으로 거른다. 예전에는 fail 만 걸러서, pass 에서 기준 탭을
  // 바꿔도 샘플 기준 표가 그대로였다 (shift_gate 에 kept 개수만 있어 어떤 샘플이 접혔는지
  // 알 수 없었기 때문 — 이제 kept_samples 가 온다).
  if (!gateOnFor()) return overSigmaRowsRaw();
  return selectUnitRows().sort((a, b) => compareSamples(a.sample, b.sample));
}
function ensureSelectedOverItemVisible() {
  const keys = [];
  overSigmaRows().forEach(row => (row.items || []).forEach(item => { if (item) keys.push(item); }));
  if (!keys.length) {
    selectedItem = "";
    return;
  }
  if (!keys.includes(selectedItem)) {
    selectedItem = keys[0];
  }
}
function ensureSelectedItemVisibleForActiveTab() {
  if (resultViewMode === "sample") ensureSelectedOverItemVisible();
  else ensureSelectedItemVisible();
}
function updateResultTabButtons() {
  document.querySelectorAll("#resultModeBar button").forEach(button => {
    button.classList.toggle("active", button.dataset.mode === analysisMode);
  });
  document.querySelectorAll("#resultViewBar button").forEach(button => {
    button.classList.toggle("active", button.dataset.view === resultViewMode);
  });
}
function updateResultTabVisibility() {
  const resultWrap = document.getElementById("resultTableWrap");
  const overWrap = document.getElementById("overSampleTableWrap");
  const toggleWrap = document.getElementById("columnToggleWrap");
  const showOver = resultViewMode === "sample";
  if (resultWrap) resultWrap.style.display = showOver ? "none" : "";
  if (overWrap) overWrap.style.display = showOver ? "block" : "none";
  /* R-077: display:none 으로 빼면 이 줄에서 가장 큰 요소가 사라져 나머지가
     위로 4px 올라간다(실측 y 148 -> 144). 자리는 남기고 보이기만 감춘다. */
  if (toggleWrap) {
    toggleWrap.style.display = "";
    toggleWrap.style.visibility = showOver ? "hidden" : "";
    toggleWrap.setAttribute("aria-hidden", showOver ? "true" : "false");
  }
}
function setResultViewMode(view) {
  resultViewMode = view === "sample" ? "sample" : "item";
  /* R-050: 샘플 기준을 벗어나면 상세 표도 항목 기준으로 되돌린다. 항목 목록 아래에
     "어떤 샘플의 항목들" 표가 남아 있으면 위아래 두 표가 서로 맞지 않는다. */
  if (resultViewMode !== "sample") { detailSampleFocus = null; itemSampleFocus = null; }
  updateResultTabButtons();
  updateResultTabVisibility();
  ensureSelectedItemVisibleForActiveTab();
  refreshSelectedItem();
}
function renderAnalysisFilterBar() {
  const bar = document.getElementById("analysisFilterBar");
  if (!bar) return;
  // 본창과 동일한 조건. 예전에는 새 창이면 무조건 그려서, 단일 항목만 분석해도
  // HAST·uHAST·TC 처럼 데이터 없는 빈 탭이 줄줄이 뜨고 그만큼 여백도 남았다.
  if (!analysis || !analysis.total_analysis) {
    bar.classList.remove("active");
    bar.innerHTML = "";
    return;
  }
  bar.classList.add("active");
  bar.innerHTML = "";
  const reliabilityRow = document.createElement("div");
  reliabilityRow.className = "crow tabs";
  const secondaryRow = document.createElement("div");
  secondaryRow.className = "crow foot";
  const makeTempButton = temp => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "filter-chip";
    button.textContent = temp;
    button.classList.toggle("active", selectedFtTemps().includes(temp));
    button.addEventListener("click", async () => {
      ensureFtTempState();
      if (analysisFilters.ft_temp_multi) {
        analysisFilters.ft_temps[temp] = !analysisFilters.ft_temps[temp];
      } else {
        setOnlyFtTemp(temp);
      }
      renderAnalysisFilterBar();
      renderGraphFilterBar();
      ensureSelectedItemVisibleForActiveTab();
      renderSummary();
      await refreshSelectedItem();
    });
    return button;
  };
  const reliabilityGroup = document.createElement("div");
  /* R-075 후속: 탭 색(빨/노/파)은 Fail 유무가 기준이라 Pass Data Analysis 탭에서는
     의미가 없다. 그쪽에서는 색을 켜지 않는다 — 클래스는 그대로 두고 색만 범위를 건다.
     비활성(데이터 없음) 동작은 두 탭 모두 종전대로 유지된다. */
  const colorTabs = (analysis?.analysis_mode || analysisMode) === "fail";
  reliabilityGroup.className = colorTabs ? "item-tabs tabs-colored" : "item-tabs";
  reliabilityGroup.setAttribute("role", "tablist");
  reliabilityGroup.setAttribute("aria-label", "시험 항목");
  /* R-039: 칩은 "Select 수 / 총 수량" 이다. 두 숫자 모두 유닛(샘플) 기준이고,
     Select 는 기준 탭(게이트)을 따른다. 배지와 같은 규칙으로 탭마다 값이 바뀐다 —
     Fail 항목 탭이면 Fail Select 수 / 시험 투입 총 수량,
     Abnormal Pass 탭이면 Abnormal Pass Select 수 / Total Pass 샘플 수.
     (칩 합계가 배지 숫자와 맞아야 하므로 분모도 탭을 따른다.) */
  const selectUnits = selectUnitCountByReliability(analysis);
  const unitTotals = {};
  Object.keys(analysis?.unit_counts?.by_reliability || {}).forEach(item => {
    unitTotals[item] = unitTotalsFor(item) || { total: 0, pass: 0, fail: 0 };
  });
  const hasUnitInfo = !!analysis?.unit_counts?.by_reliability;
  const itemCounts = {};
  (analysis?.item_counts || []).forEach(entry => { itemCounts[entry.reliability_item] = entry; });
  /* R-075: 신뢰성 항목 탭을 세 가지로 나눈다 (Eden 님 확정).
       빨강  Fail 있는 항목        — 볼 것이 있다
       노랑  데이터가 아예 없는 항목 — 시험 자체가 없다 (누를 수 없다)
       파랑  전부 Pass 인 항목      — 분석은 됐고 Fail 이 0 이다
     판정은 unit_counts 인구조사(total/pass/fail)로 한다 — 탭(Fail/Pass)이나 기준 탭에
     따라 색이 흔들리면 안 되기 때문이다. */
  const tabState = value => {
    if (!hasUnitInfo) {
      /* 단일 조건 분석에는 항목별 인구조사(by_reliability)가 없다 — unit_counts 가
         조건 하나의 {total,fail,pass} 뿐이다. 정보가 없으면 색을 입히지 않고
         예전처럼 평범한 탭으로 둔다 (누를 수 있어야 한다). */
      const c = count0(value);
      if (!c) return "unknown";
      if (!c.total) return "none";
      return (c.select || 0) > 0 ? "fail" : "pass";
    }
    const totals = unitTotals[value];
    if (!(totals?.total || 0)) return "none";
    return (totals.fail || 0) > 0 ? "fail" : "pass";
  };
  const count0 = value => itemCounts[value] || null;
  const makeItemTab = (value, label, count) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "item-tab";
    button.dataset.item = value;
    const state = tabState(value);
    const isEmpty = state === "none";
    button.dataset.state = state;
    button.classList.toggle("item-tab-empty", isEmpty);
    button.classList.toggle("item-tab-has-fail", state === "fail");
    button.classList.toggle("item-tab-all-pass", state === "pass");
    button.title = isEmpty ? "데이터가 없는 시험 항목입니다"
      : !colorTabs ? ""
      : state === "pass" ? "분석됐고 Fail 이 없습니다 (전부 Pass)"
      : state === "fail" ? "Fail 이 있는 시험 항목입니다" : "";
    if (isEmpty) button.disabled = true;
    button.classList.toggle("active", (analysisFilters.reliability_item || "") === value);
    const labelSpan = document.createElement("span");
    labelSpan.className = "item-tab-label";
    labelSpan.textContent = label;
    button.appendChild(labelSpan);
    if (hasUnitInfo) {
      // 데이터가 없는 항목도 같은 모양(0 / 0)으로 그린다 — 표기가 섞이면 읽기 어렵다.
      const unitTotal = unitTotals[value] || { total: 0, pass: 0, fail: 0 };
      // R-041: 분모는 배지 첫 카드와 같은 숫자 — Fail 탭은 시험 진행 총수, Pass 탭은 양품 수.
      const denom = (analysisMode === "fail" ? unitTotal.total : unitTotal.pass) || 0;
      const selectN = selectUnits[value] || 0;   // 기준 탭을 따라 바뀐다
      const badge = document.createElement("span");
      badge.className = "item-tab-badge";
      badge.textContent = `${selectN} / ${denom}`;
      badge.title = analysisMode === "fail"
        ? `${failBasis === "no-tail" ? "Marginal 제외 " : ""}Fail ${selectN}대 / 총 진행 ${denom}대`
        : `${detailBasis === "shift" ? "Marginal 제외 " : ""}이상 산포 ${selectN}대 / Pass ${denom}대`;
      button.appendChild(badge);
    } else if (count) {
      const badge = document.createElement("span");
      badge.className = "item-tab-badge";
      badge.textContent = `${count.select}/${count.total}`;
      badge.title = "이 결과에는 샘플 수 정보가 없습니다 — 다시 분석하세요 (옛 캐시)";
      button.appendChild(badge);
    }
    button.addEventListener("click", async () => {
      analysisFilters.reliability_item = value;
      updateReliabilityTabs();
      ensureSelectedItemVisibleForActiveTab();
      renderSummary();
      await refreshSelectedItem();
    });
    return button;
  };
  const reliabilityOptions = analysis?.total_analysis ? reliabilityItems : (analysis.total_reliability_items?.length ? analysis.total_reliability_items : reliabilityItems);
  // 「전체」 탭을 없앴으므로, 선택이 비었거나 0건 항목이면 건수가 있는 첫 항목으로 이동
  const hasData = it => (hasUnitInfo ? (unitTotals[it]?.total || 0) : (itemCounts[it]?.total || 0)) > 0;
  const firstWithData = reliabilityOptions.find(hasData);
  const cur = analysisFilters.reliability_item || "";
  if (!cur || !hasData(cur)) {
    analysisFilters.reliability_item = firstWithData || reliabilityOptions[0] || "";
  }
  reliabilityOptions.forEach(item => reliabilityGroup.appendChild(makeItemTab(item, item, itemCounts[item] || null)));
  const reliabilityTabwrap = document.createElement("div");
  reliabilityTabwrap.className = "tabwrap";
  reliabilityTabwrap.appendChild(reliabilityGroup);
  reliabilityRow.appendChild(reliabilityTabwrap);
  bar.appendChild(reliabilityRow);

  const tempGroup = document.createElement("div");
  tempGroup.className = "filter-group temp-filter-group";
  tempGroup.innerHTML = "<span class=\"lbl\">FT TEMP.</span>";
  availableFilterTemps().forEach(temp => tempGroup.appendChild(makeTempButton(temp)));
  tempGroup.appendChild(makeGraphCheckbox("Multi", analysisFilters.ft_temp_multi, async checked => {
    analysisFilters.ft_temp_multi = checked;
    if (!checked) setOnlyFtTemp(selectedFtTemps()[0] || "Room");
    renderAnalysisFilterBar();
    renderGraphFilterBar();
    ensureSelectedItemVisible();
    renderSummary();
    await refreshSelectedItem();
  }));
  secondaryRow.appendChild(tempGroup);
  bar.appendChild(secondaryRow);
}
function makeGraphCheckbox(labelText, checked, onChange) {
  const label = document.createElement("label");
  label.className = "filter-check";
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.checked = checked;
  checkbox.addEventListener("change", () => onChange(checkbox.checked));
  label.appendChild(checkbox);
  label.appendChild(document.createTextNode(labelText));
  return label;
}
function graphTabOptions() {
  // R-070: Wafer Map 도 탭 하나로 들어온다. 종전에는 그래프 아래에 상시 표시였고,
  // 그 자리(2x2 격자의 우하단)는 그래프 패널이 세로로 내려받는다.
  const tabs = [["cdf", "CDF"], ["diff", "Diff. CDF"], ["ppf", "PPF"],
                ["scatter", "Scattered Plot"], ["wafer", "Wafer Map"]];
  // R-073: Diff. CDF 는 Pre 대비 변화량 분포이고 Scattered Plot 은 X축이 Diff_S 다.
  // Post Only 면 둘 다 그릴 값이 없어 탭에서 뺀다.
  if (preAvailable()) return tabs;
  return tabs.filter(([key]) => key !== "diff" && key !== "scatter");
}
function makeGraphTabButton(key, label) {
  const button = document.createElement("button");
  button.type = "button";
  button.dataset.graph = key;
  button.textContent = label;
  button.classList.toggle("active", activeGraphTab === key);
  button.addEventListener("click", () => {
    activeGraphTab = key;
    updateGraphPanels();
    drawCharts();
  });
  return button;
}
function renderGraphFilterBar() {
  const bar = document.getElementById("graphFilterBar");
  if (!bar) return;
  if (!analysis) {
    bar.classList.remove("active");
    bar.innerHTML = "";
    return;
  }
  bar.classList.add("active");
  bar.innerHTML = "";
  const tabsRow = document.createElement("div");
  tabsRow.className = "crow tabs";
  const graphTabs = document.createElement("div");
  graphTabs.className = "graph-tabs";
  graphTabs.setAttribute("role", "tablist");
  graphTabs.setAttribute("aria-label", "Graph Type");
  graphTabOptions().forEach(([key, label]) => graphTabs.appendChild(makeGraphTabButton(key, label)));
  const graphTabwrap = document.createElement("div");
  graphTabwrap.className = "tabwrap";
  graphTabwrap.appendChild(graphTabs);
  tabsRow.appendChild(graphTabwrap);
  bar.appendChild(tabsRow);

  const footRow = document.createElement("div");
  footRow.className = "crow foot";
  const readoutGroup = document.createElement("div");
  readoutGroup.className = "graph-filter-group";
  readoutGroup.innerHTML = "<strong>Read-out</strong>";
  // R-073: T0 은 Pre 곡선이다. Post Only 면 뺀다.
  const readoutKeys = preAvailable()
    ? [["pre_t0", "T0"], ["post_t1", "T1"], ["post_t2", "T2"], ["post_t3", "T3"]]
    : [["post_t1", "T1"], ["post_t2", "T2"], ["post_t3", "T3"]];
  readoutKeys.forEach(([key, label]) => {
    readoutGroup.appendChild(makeGraphCheckbox(label, analysisFilters.readouts[key] !== false, checked => {
      analysisFilters.readouts[key] = checked;
      drawCharts();
    }));
  });
  footRow.appendChild(readoutGroup);
  const graphGroup = document.createElement("div");
  graphGroup.className = "graph-filter-group graph-option-group";
  graphGroup.innerHTML = "<strong>Graph</strong>";
  graphGroup.appendChild(makeGraphCheckbox("Fail 항목 제외", analysisFilters.fail_exception, async checked => {
    analysisFilters.fail_exception = checked;
    drawCharts();
  }));
  /* R-095: 끄면 종전 그림 그대로다. 판정에는 어느 쪽이든 영향이 없다. */
  graphGroup.appendChild(makeGraphCheckbox("타 항목 Fail 포함", otherUnitsEnabled(), checked => {
    analysisFilters.other_units = checked;
    drawCharts();
  }));
  footRow.appendChild(graphGroup);
  bar.appendChild(footRow);
}
function setResultPanelsVisible(visible) {
  const grid = document.getElementById("passResultsGrid");
  if (grid) grid.classList.toggle("results-hidden", !visible);
  const rawExportBtn = document.getElementById("rawExportBtn");
  if (rawExportBtn) rawExportBtn.disabled = !visible;
  const summaryBtn = document.getElementById("summaryBtn");      /* R-082 */
  if (summaryBtn) summaryBtn.disabled = !visible;
  updatePanelMode();
}
function clearAnalysisDisplay(message = "") {
  analysis = emptyAnalysisPayload(analysisMode, message);
  setResultPanelsVisible(false);
  itemCache = {};
  selectedItem = "";
  highlightSample = null;
  highlightMode = null;
  sortState = { column: "qty", reverse: true };
  detailSortState = { column: null, reverse: false };
  overSortState = { column: "sample", reverse: false };
  detailSampleFocus = null;
  itemSampleFocus = null;                    // R-066
  graphItemQuery = "";                       // R-054
  resetAnalysisFilters();
  renderSummary();
  renderDetailTable();
  drawCharts();
  updateReliabilityTabs();
  /* R-081: 조건 패널의 상태 상자를 없앴다. 진행/완료 문구는 상단 상태바만 쓴다. */
}
function applyAnalysisPayload(data, remember = true) {
  analysis = data || emptyAnalysisPayload();
  if (remember) modePayloads[analysis.analysis_mode || analysisMode] = analysis;
  setResultPanelsVisible(true);
  itemCache = analysis.items || {};
  sortState = { column: "qty", reverse: true };
  detailSortState = { column: null, reverse: false };
  overSortState = { column: "sample", reverse: false };
  detailSampleFocus = null;
  itemSampleFocus = null;                    // R-066
  graphItemQuery = "";                       // R-054
  resetAnalysisFilters();
  selectedItem = itemKey(analysis.results?.[0]) || "";
  highlightSample = null;
  highlightMode = null;
  document.getElementById("latestAnalysisDate").textContent = analysis.analysis_date || "-";
  updateReliabilityTabs();
  renderSummary();
}
function delay(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}
function uploadAnalyze(fd) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/analyze");
    xhr.upload.onprogress = event => {
      if (event.lengthComputable) setAnalyzeProgress((event.loaded / event.total) * 20, "Uploading");
    };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText || "{}"); }
      catch (_err) { reject(new Error("Invalid server response.")); return; }
      if (xhr.status < 200 || xhr.status >= 300 || data.error) reject(new Error(data.error || "Analyze failed"));
      else resolve(data);
    };
    xhr.onerror = () => reject(new Error("Analyze request failed."));
    xhr.send(fd);
  });
}
async function waitForJob(jobId, label = "", mode = "") {
  while (true) {
    if (stopAnalysisRequested) throw new Error("Analysis stopped.");
    const res = await fetch(`/progress?id=${encodeURIComponent(jobId)}`);
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "Analyze failed");
    const rawMessage = data.message || "Analyzing";
    const message = `${label}${rawMessage}`;
    if (mode) {
      setParallelAnalysisProgress(mode, data.progress, rawMessage);
    } else {
      setAnalyzeProgress(data.progress, message);
    }
    if (data.status === "done") {
      const resultMode = mode === "fail" ? "fail" : "pass";
      const params = new URLSearchParams({ mode: resultMode });
      if (activeAnalysisRunId) params.set("run", activeAnalysisRunId);
      const latestRes = await fetch(`/latest-analysis?${params.toString()}`);
      const latest = await latestRes.json();
      if (!latestRes.ok || latest.error) throw new Error(latest.error || "Analyze failed");
      return latest;
    }
    if (data.status === "error") throw new Error(data.message || "Analyze failed");
    await delay(250);
  }
}

async function requestAnalysisMode(mode) {
  if (stopAnalysisRequested) throw new Error("Analysis stopped.");
  setParallelAnalysisProgress(mode, 0, "Preparing");
  const includePre = document.getElementById("postOnlyCheck").checked ? "0" : "1";
  const payload = normalizedAnalysisSelection({ analysis_mode: mode, include_pre: includePre, analysis_run_id: activeAnalysisRunId });
  const res = await fetch("/analyze-selection", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload)
  });
  const job = await res.json();
  if (!res.ok || job.error) throw new Error(`${mode === "pass" ? "Pass" : "Fail"} Analyze failed: ${job.error || "Analyze failed"}`);
  const data = await waitForJob(job.job_id, `${mode === "pass" ? "Pass" : "Fail"} `, mode);
  if (stopAnalysisRequested) throw new Error("Analysis stopped.");
  modePayloads[data.analysis_mode || mode] = data;
  return data;
}

async function runAnalysis() {
  const btn = document.getElementById("analyzeBtn");
  clearAnalyzeError();
  // 텍스트 입력의 change 는 blur 시점에 늦게 발생한다. Analyze 버튼 클릭이 그 blur 를
  // 유발하면 lookupState 가 비워진 채 payload 가 만들어진다 — 먼저 확정시킨다.
  document.getElementById("deviceInput")?.blur();
  await new Promise(r => setTimeout(r, 0));
  if (pendingLookup) { try { await pendingLookup; } catch (_) {} }
  // 화면의 select 값을 정본으로 삼아 lookupState 를 재동기화
  const deviceEl = document.getElementById("deviceInput");
  if (deviceEl && deviceEl.value.trim()) lookupState.device = deviceEl.value.trim();
  lookupOrder.forEach(([key, selectId]) => {
    const el = document.getElementById(selectId);
    if (el && el.value) lookupState[key] = el.value;
  });
  const stopBtn = document.getElementById("stopAnalyzeBtn");
  /* R-047: 분석 직후 제일 먼저 볼 것은 Fail 항목이다. 직전에 Abnormal Pass 탭이나
     샘플 기준을 보고 있었더라도 Fail 항목 / 항목 기준으로 되돌린 뒤 결과를 그린다. */
  const displayMode = "fail";
  resultViewMode = "item";
  detailSampleFocus = null;
  itemSampleFocus = null;                    // R-066
  activeAnalysisRunId = createAnalysisRunId();
  // 결과 새 창은 사용자가 "결과 새 창" 버튼을 눌렀을 때만 띄운다.
  // 예전에는 Analyze 를 누르면 매번 자동으로 팝업이 떠서 방해가 됐다.
  // (버튼은 분석 결과가 준비되면 활성화된다 — setResultPanelsVisible 참조)
  btn.disabled = true;
  stopBtn.disabled = false;
  stopAnalysisRequested = false;
  setAnalyzeProgress(0, "Preparing");
  try {
    modePayloads = {};
    clearAnalysisDisplay("Analysis is running...");
    resetParallelAnalysisProgress();
    await prepareAnalysisResultsRun(activeAnalysisRunId);
    const [passData, failData] = await Promise.all([
      requestAnalysisMode("pass"),
      requestAnalysisMode("fail")
    ]);
    const displayData = displayMode === "fail" ? failData : passData;
    setAnalysisMode(displayMode, false);
    applyAnalysisPayload(displayData);
    await refreshSelectedItem();
    const loaded = [passData, failData].every(data => data.cache_status === "loaded");
    setStatus(loaded ? "Loaded" : "Done");
    setConditionCollapsed(true);
  } catch (err) {
    if (stopAnalysisRequested || err.message === "Analysis stopped.") {
      setStatus("Stopped");
      await reportAnalysisResultsRunStatus("stopped", "Analysis stopped.");
    } else {
      setStatus("Failed");
      await reportAnalysisResultsRunStatus("error", err.message || "Analyze failed.");
      const sel = normalizedAnalysisSelection();
      const missing = ["device", "ver", "purpose", "lot"].filter(k => !(sel[k] || "").trim());
      showAnalyzeError(err.message || "Analyze failed.", missing);
    }
  } finally {
    btn.disabled = false;
    stopBtn.disabled = true;
  }
}

async function initializeAnalysis() {
  const btn = document.getElementById("initializeBtn");
  btn.disabled = true;
  setStatus("Initializing...");
  try {
    const includePre = document.getElementById("postOnlyCheck").checked ? "0" : "1";
    const payload = normalizedAnalysisSelection({ include_pre: includePre });
    const res = await fetch("/initialize-analysis", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "Initialization failed");
    modePayloads = {};
    clearAnalysisDisplay(`Initialized saved results (${data.deleted || 0})`);
    setStatus("Ready");
  } catch (err) {
    setStatus("Failed");
    alert(err.message);
  } finally {
    btn.disabled = false;
  }
}

function createAnalysisRunId() {
  if (window.crypto?.randomUUID) return window.crypto.randomUUID();
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

async function prepareAnalysisResultsRun(runId) {
  const res = await fetch("/prepare-analysis-results", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ run_id: runId })
  });
  const data = await res.json();
  if (!res.ok || data.error) throw new Error(data.error || "Preparing Analysis Results failed.");
}

async function reportAnalysisResultsRunStatus(status, message) {
  try {
    await fetch("/analysis-results-status", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status, message, run_id: activeAnalysisRunId })
    });
  } catch (_err) {
  }
}

function parseCssPixelLength(value) {
  if (value == null) return null;
  const normalized = String(value).trim();
  if (!normalized) return null;
  if (/^-?\d+(\.\d+)?$/.test(normalized)) return `${normalized}px`;
  if (/^-?\d+(\.\d+)?px$/i.test(normalized)) return `${parseFloat(normalized)}px`;
  return null;
}

function parseCssLength(value) {
  if (value == null) return null;
  const normalized = String(value).trim();
  if (!normalized) return null;
  if (/^-?\d+(\.\d+)?$/.test(normalized)) return `${normalized}px`;
  if (/^-?\d+(\.\d+)?(px|vh|vw|vmin|vmax|rem|em|%)$/i.test(normalized)) return normalized;
  return null;
}

function viewportMinusPixelLength(length) {
  const pixels = parseFloat(length);
  if (!Number.isFinite(pixels)) return null;
  if (pixels < 0) return `calc(100vh + ${Math.abs(pixels)}px)`;
  return `calc(100vh - ${pixels}px)`;
}

function parseOverflowValue(value) {
  if (value == null) return null;
  const normalized = String(value).trim().toLowerCase();
  if (["visible", "hidden", "auto", "scroll", "clip"].includes(normalized)) return normalized;
  return null;
}

function firstQueryValue(params, names) {
  for (const name of names) {
    if (params.has(name)) return params.get(name);
  }
  return null;
}

function parseToggleValue(value) {
  if (value == null) return null;
  const normalized = String(value).trim().toLowerCase();
  if (["1", "true", "yes", "on", "show", "visible"].includes(normalized)) return true;
  if (["0", "false", "no", "off", "hide", "hidden"].includes(normalized)) return false;
  return null;
}

function setParentResultsCssVar(name, value, applied, label) {
  if (!value) return false;
  document.documentElement.style.setProperty(name, value);
  applied.push(`${label}=${value}`);
  return true;
}

function applyParentResultsTuning(params) {
  const applied = [];
  const visibility = parseToggleValue(firstQueryValue(params, ["showParentResults", "parentResults"]));
  if (visibility === false) {
    document.body.classList.remove("parent-results-visible", "parent-results-fixed-height");
    document.body.classList.add("parent-results-hidden");
    return;
  }

  const sectionHeight = parseCssLength(firstQueryValue(params, [
    "parentResultsHeight", "analysisResultsHeight", "resultsSectionHeight", "sectionHeight"
  ]));
  const sectionOffset = parseCssPixelLength(firstQueryValue(params, [
    "parentResultsOffset", "analysisResultsOffset", "resultsSectionOffset", "heightOffset"
  ]));
  const sectionMaxHeight = parseCssLength(firstQueryValue(params, [
    "parentResultsMaxHeight", "analysisResultsMaxHeight", "resultsSectionMaxHeight"
  ]));
  const scrollHeight = parseCssLength(firstQueryValue(params, [
    "parentResultsScrollHeight", "resultsScrollHeight", "scrollHeight"
  ]));
  const gridHeight = parseCssLength(firstQueryValue(params, [
    "parentResultsGridHeight", "resultsGridHeight", "gridHeight"
  ]));
  const gridMinHeight = parseCssLength(firstQueryValue(params, [
    "parentResultsGridMinHeight", "resultsGridMinHeight", "gridMinHeight"
  ]));
  const sectionOverflow = parseOverflowValue(firstQueryValue(params, [
    "parentResultsOverflow", "resultsSectionOverflow", "sectionOverflow"
  ]));
  const scrollOverflow = parseOverflowValue(firstQueryValue(params, [
    "parentResultsScrollOverflow", "resultsScrollOverflow", "scrollOverflow"
  ]));
  const gridOverflow = parseOverflowValue(firstQueryValue(params, [
    "parentResultsGridOverflow", "resultsGridOverflow", "gridOverflow"
  ]));

  const adjustedHeight = sectionHeight || (sectionOffset ? viewportMinusPixelLength(sectionOffset) : null);
  const hasTuning = visibility === true || adjustedHeight || sectionMaxHeight || scrollHeight ||
    gridHeight || gridMinHeight || sectionOverflow || scrollOverflow || gridOverflow;
  if (!hasTuning) return;

  document.body.classList.remove("parent-results-hidden");
  document.body.classList.add("parent-results-visible");
  if (adjustedHeight) {
    setParentResultsCssVar("--parent-results-section-height", adjustedHeight, applied, "parentResultsHeight");
    document.body.classList.add("parent-results-fixed-height");
  }
  setParentResultsCssVar("--parent-results-section-max-height", sectionMaxHeight, applied, "parentResultsMaxHeight");
  setParentResultsCssVar("--parent-results-scroll-height", scrollHeight, applied, "parentResultsScrollHeight");
  setParentResultsCssVar("--parent-results-grid-height", gridHeight, applied, "parentResultsGridHeight");
  setParentResultsCssVar("--parent-results-grid-min-height", gridMinHeight, applied, "parentResultsGridMinHeight");
  setParentResultsCssVar("--parent-results-section-overflow", sectionOverflow, applied, "parentResultsOverflow");
  setParentResultsCssVar("--parent-results-scroll-overflow", scrollOverflow, applied, "parentResultsScrollOverflow");
  setParentResultsCssVar("--parent-results-grid-overflow", gridOverflow, applied, "parentResultsGridOverflow");
  if (visibility === true && !applied.length) applied.push("parentResults=show");
  if (applied.length) {
    document.title = `Pre/Post CDF Sigma Compare Tool (${applied.join(", ")})`;
  }
}

function exportRawData() {
  if (!analysis || !analysis.analysis_mode) {
    alert("Analysis result is not available.");
    return;
  }
  const runId = activeAnalysisRunId || analysis.analysis_run_id || "";
  const href = `/export-raw-data?run=${encodeURIComponent(runId)}`;
  const link = document.createElement("a");
  link.href = href;
  link.download = "";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

/* ── R-048: 위/아래 방향키로 이웃 행 ─────────────────────────────
   마우스로 행을 하나씩 눌러 가며 보는 검토가 번거로워, 마지막으로 누른 표를
   기억해 두고 위/아래 키로 이웃 행을 "누른다". 선택에 딸린 동작(항목 로드·
   그래프 갱신·하이라이트)이 전부 기존 onclick 에 묶여 있어서, 여기서 선택
   로직을 다시 짜면 두 벌이 된다 — 그래서 부르는 쪽만 만든다. */
const ROW_NAV_TABLE_IDS = ["resultTable", "overSampleTable", "detailTable"];
function rowNavClickableCells(tr) {
  // 행 자체에 onclick 이 없는 표(샘플 기준·항목 기준 상세)는 셀에 붙어 있다.
  return Array.from(tr.cells).filter(td => typeof td.onclick === "function");
}
function rowNavRows(table) {
  const body = table?.tBodies?.[0];
  if (!body) return [];
  return Array.from(body.rows)
    .filter(tr => typeof tr.onclick === "function" || rowNavClickableCells(tr).length);
}
function rowNavActivate(tr) {
  if (typeof tr.onclick === "function") { tr.click(); return true; }
  const cells = rowNavClickableCells(tr);
  if (!cells.length) return false;
  // 직전에 누른 것과 같은 열이 있으면 그 열로 — 항목 열을 보던 중이었다면 계속 항목 열.
  const same = cells.find(td => td.cellIndex === rowNavCellIndex);
  (same || cells[0]).click();
  return true;
}
function moveRowSelection(step) {
  const table = document.getElementById(rowNavTableId);
  if (!table || table.offsetParent === null) return false;   // 숨겨진 표는 움직이지 않는다
  const rows = rowNavRows(table);
  if (!rows.length) return false;
  let index = rows.findIndex(tr => tr.dataset.rowKey !== undefined && tr.dataset.rowKey === rowNavRowKey);
  if (index < 0) index = rows.findIndex(tr => tr.classList.contains("active"));
  if (index < 0) index = step > 0 ? -1 : rows.length;         // 고른 행이 없으면 양 끝에서 시작
  const next = index + step;
  if (next < 0 || next >= rows.length) return false;          // 끝에서는 멈춘다 (되돌지 않는다)
  const target = rows[next];
  rowNavRowKey = target.dataset.rowKey ?? "";
  if (!rowNavActivate(target)) return false;
  target.scrollIntoView({ block: "nearest" });
  return true;
}
function bindRowKeyNavigation() {
  // 캡처 단계에서 듣는다 — 셀 핸들러 중에 stopPropagation 을 쓰는 것이 있다.
  document.addEventListener("click", event => {
    const node = event.target;
    if (!node || typeof node.closest !== "function") return;
    const tr = node.closest("tbody tr");
    const table = tr && tr.closest("table");
    if (!table || !ROW_NAV_TABLE_IDS.includes(table.id)) return;
    rowNavTableId = table.id;
    rowNavRowKey = tr.dataset.rowKey ?? "";
    const cell = node.closest("td");
    rowNavCellIndex = (cell && typeof cell.onclick === "function") ? cell.cellIndex : -1;
  }, true);
  document.addEventListener("keydown", event => {
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    if (event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
    const node = event.target;
    const tag = (node?.tagName || "").toLowerCase();
    if (tag === "input" || tag === "select" || tag === "textarea" || node?.isContentEditable) return;
    if (moveRowSelection(event.key === "ArrowDown" ? 1 : -1)) event.preventDefault();
  });
}
function bindWaferSetup() {
  const toggle = document.getElementById("waferSetupBtn");
  const panel = document.getElementById("waferSetup");
  if (toggle && panel) {
    toggle.addEventListener("click", () => {
      panel.hidden = !panel.hidden;
      if (!panel.hidden) renderWaferSetup();
      drawWaferMap();
    });
  }
  const browse = document.getElementById("dieMapBrowse");
  if (browse) {
    browse.addEventListener("click", async () => {
      browse.disabled = true;
      try {
        const res = await fetch("/browse-die-map", { method: "POST" });
        const data = await res.json();
        if (!res.ok || data.error) throw new Error(data.error || "파일 선택 실패");
        if (data.changed) {
          waferSettings.die_map_path = data.path;
          dieMap = data;
          dieMapError = "";
          renderWaferSetup();
          await saveWaferSettings();
          drawWaferMap();
        }
      } catch (err) {
        dieMapError = err.message || String(err);
        renderWaferSetup();
      } finally {
        browse.disabled = false;
      }
    });
  }
  const bindChange = (id, key, onDone) => {
    const el = document.getElementById(id);
    if (!el) return;
    const apply = async () => {
      const value = el.tagName === "SELECT" ? Number(el.value) : el.value.trim();
      if (waferSettings[key] === value) return;
      waferSettings[key] = value;
      await saveWaferSettings();
      if (onDone) await onDone();
      drawWaferMap();
    };
    el.addEventListener("change", apply);
  };
  bindChange("originBase", "origin_base", async () => { renderWaferSetup(); });
  bindChange("flatZone", "flat_zone");
  // 항목명이 바뀌면 좌표를 다시 읽어야 한다 — 키를 비워 캐시를 무효화한다.
  const reload = async () => { dieCoordsKey = ""; await ensureDieCoords(); };
  bindChange("itemWafer", "item_wafer", reload);
  bindChange("itemX", "item_x", reload);
  bindChange("itemY", "item_y", reload);
}
function bindResultControls() {
  document.querySelectorAll("#resultModeBar button").forEach(button => {
    button.addEventListener("click", () => setAnalysisMode(button.dataset.mode));
  });
  document.querySelectorAll("#resultViewBar button").forEach(button => {
    button.addEventListener("click", () => setResultViewMode(button.dataset.view));
  });
  document.querySelectorAll("#detailBasisBar button").forEach(button => {
    button.addEventListener("click", () => setDetailBasis(button.dataset.basis));   // R-026
  });
  document.querySelectorAll("#failBasisBar button").forEach(button => {
    button.addEventListener("click", () => setFailBasis(button.dataset.failBasis));  // R-032
  });
  document.querySelectorAll(".copy-chart-btn").forEach(button => {
    button.addEventListener("click", () => copyCanvasToClipboard(button.dataset.canvas, button));
  });
  const rawExportBtn = document.getElementById("rawExportBtn");
  if (rawExportBtn) rawExportBtn.addEventListener("click", exportRawData);
  // R-054: 입력마다 전체 목록을 다시 그리므로 짧게 눌러 모은다.
  const itemSearch = document.getElementById("itemSearch");
  if (itemSearch) {
    let searchTimer = null;
    itemSearch.addEventListener("input", () => {
      const value = itemSearch.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => { applyGraphItemQuery(value); }, 150);
    });
    // 방향키가 표 행 이동(R-048)으로 새지 않게 검색창 안에서 막는다.
    itemSearch.addEventListener("keydown", event => {
      if (event.key === "Escape") { itemSearch.value = ""; applyGraphItemQuery(""); }
    });
  }
  const itemSearchClear = document.getElementById("itemSearchClear");
  if (itemSearchClear) {
    itemSearchClear.addEventListener("click", () => {
      const input = document.getElementById("itemSearch");
      if (input) input.value = "";
      applyGraphItemQuery("");
      if (input) input.focus();
    });
  }
  document.getElementById("itemSelect").addEventListener("change", async e => {
    selectedItem = e.target.value;
    highlightSample = null;
    highlightMode = null;
    itemSampleFocus = null;                      // R-066
    await refreshSelectedItem();
  });
  wireColumnToggleMenu("detailColumnToggleBtn", "detailColumnToggleMenu");   // R-023
  bindRowKeyNavigation();                                                   // R-048
  bindWaferSetup();                                                         // R-056
  const columnToggleBtn = document.getElementById("columnToggleBtn");
  const columnToggleMenu = document.getElementById("columnToggleMenu");
  if (columnToggleBtn && columnToggleMenu) {
    // .panel 은 overflow:hidden 이라 absolute 메뉴가 잘린다. body 로 옮기고
    // position:fixed 로 버튼 기준 좌표를 계산해 배치한다.
    document.body.appendChild(columnToggleMenu);
    const positionColumnMenu = () => {
      const btnRect = columnToggleBtn.getBoundingClientRect();
      const menuRect = columnToggleMenu.getBoundingClientRect();
      let left = btnRect.right - menuRect.width;
      let top = btnRect.bottom + 6;
      left = Math.max(8, Math.min(left, window.innerWidth - menuRect.width - 8));
      if (top + menuRect.height > window.innerHeight - 8) {
        top = Math.max(8, btnRect.top - menuRect.height - 6);
      }
      columnToggleMenu.style.left = `${Math.round(left)}px`;
      columnToggleMenu.style.top = `${Math.round(top)}px`;
    };
    const closeColumnMenu = () => columnToggleMenu.classList.remove("open");
    columnToggleBtn.addEventListener("click", event => {
      event.stopPropagation();
      if (columnToggleMenu.classList.contains("open")) {
        closeColumnMenu();
      } else {
        columnToggleMenu.classList.add("open");
        positionColumnMenu();
      }
    });
    document.addEventListener("click", event => {
      if (!columnToggleMenu.classList.contains("open")) return;
      if (columnToggleMenu.contains(event.target) || event.target === columnToggleBtn) return;
      closeColumnMenu();
    });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && columnToggleMenu.classList.contains("open")) closeColumnMenu();
    });
    window.addEventListener("resize", () => {
      if (columnToggleMenu.classList.contains("open")) positionColumnMenu();
    });
    window.addEventListener("scroll", () => {
      if (columnToggleMenu.classList.contains("open")) positionColumnMenu();
    }, true);
  }
}

function bindParentControls() {
  document.getElementById("analyzeBtn").addEventListener("click", runAnalysis);
  document.getElementById("stopAnalyzeBtn").addEventListener("click", () => {
    stopAnalysisRequested = true;
    setStatus("Stopping...");
  });
  document.getElementById("initializeBtn").addEventListener("click", initializeAnalysis);
  document.getElementById("summaryBtn")?.addEventListener("click", openSummary);   /* R-082 */
  bindLookupControls();
  bindConditionToggle();
  bindSaveData();                                   /* R-080 */
  bindConditionInput();                             /* R-087 */
}

/* ====================== R-080 데이터 저장 창 ======================
   저장할 곳을 계산하는 책임은 전부 서버(/save-plan)에 있다. 화면은 그 결과를
   그리기만 한다 — 미리보기에 보이는 경로와 실제로 파일이 들어가는 경로가
   어긋날 수 없게 하려는 것이다.                                        */
const RELIABILITY_TYPES = __RELIABILITY_TYPES__;
const RELIABILITY_ITEMS = __RELIABILITY_ITEMS__;   /* R-100: 저장 창의 항목 드롭다운 */
const NO_READOUT_ITEMS = __NO_READOUT_ITEMS__;     /* R-102: ESD·LU 는 Read-out 이 없다 */
function itemHasReadout(item) {
  const text = String(item || "").toUpperCase().replace(/^ESD_/, "");
  return !!text && !NO_READOUT_ITEMS.includes(text);
}
let saveFiles = [];          // [{path, name, kind}]
let savePlan = null;
let savePlanTimer = 0;
let savePlanSeq = 0;

function svEl(id) { return document.getElementById(id); }

/* ---- R-104: 저장 창의 Ver. · Lot No. · Purpose 목록 ---------------------------------
   분석 설정과 같은 /lookup 을 쓰되 lookupState 가 아니라 이 창의 입력값으로 묻는다.
   목록은 datalist 라 **있는 값은 고르고 새 값은 타이핑**할 수 있다 — 시험 등록은
   아직 없는 Lot 을 만드는 일이라 드롭다운으로 잠그면 안 된다. */
let savePickSeq = 0;

async function saveLookup(field, params) {
  const query = new URLSearchParams({ field, ...params });
  const res = await fetch("/lookup?" + query.toString());
  const data = await res.json();
  if (!res.ok || data.error) throw new Error(data.error || "목록을 읽지 못했습니다.");
  return data.options || [];
}

async function refreshSavePicks() {
  const seq = ++savePickSeq;
  const sel = saveSelectionFromForm();
  const fill = (listId, options) => { if (seq === savePickSeq) setDatalistOptions(listId, options); };
  if (!sel.device) { fill("svVerOptions", []); fill("svLotOptions", []); fill("svPurposeOptions", []); return; }
  try {
    fill("svVerOptions", await saveLookup("ver", { device: sel.device, type: sel.type }));
    if (!sel.ver) { fill("svLotOptions", []); fill("svPurposeOptions", []); return; }
    fill("svLotOptions", await saveLookup("lot", { device: sel.device, type: sel.type, ver: sel.ver }));
    if (!sel.lot) { fill("svPurposeOptions", []); return; }
    const purposes = await saveLookup("purpose",
      { device: sel.device, type: sel.type, ver: sel.ver, lot: sel.lot });
    fill("svPurposeOptions", purposes);
    /* 그 조건에 맞는 Purpose 가 하나뿐이면 채워 준다 — 기존 폴더에 데이터를 더 넣는 경우가 흔하다. */
    if (seq === savePickSeq && purposes.length === 1 && !svEl("svPurpose").value.trim()) {
      svEl("svPurpose").value = purposes[0];
      requestSavePlan();
      refreshPlanNote();
    }
  } catch (_err) {
    /* 목록을 못 읽어도 입력은 막지 않는다 — 새 조건을 만드는 길이 살아 있어야 한다. */
  }
}

/* ---- R-097: 시험 등록 / 데이터 저장 두 탭 ------------------------------------
   조건 다섯 칸은 두 탭이 같이 쓰므로 탭 위에 공통으로 둔다 (Eden 님 확정).
   등록 탭은 파일 없이 폴더만 만들므로 /save-plan 에 folder_only 를 실어 보낸다. */
let svActiveTab = "reg";

function setSaveTab(tab) {
  svActiveTab = tab === "save" ? "save" : "reg";
  const reg = svActiveTab === "reg";
  svEl("svPaneReg").hidden = !reg;
  svEl("svPaneSave").hidden = reg;
  svEl("svTitle").textContent = reg ? "시험 등록" : "데이터 저장";
  svEl("svSub").textContent = reg ? "조건을 등록하고 저장 폴더를 미리 만듭니다"
                                  : "폴더 규칙대로 저장합니다";
  svEl("svSaveBtn").textContent = reg ? "등록" : "저장";
  svEl("svMsg").textContent = "";
  if (reg) refreshPlanNote();
  requestSavePlan();
}

/* 이 조건에 Plan 이 몇 개 등록돼 있는지 한 줄로 보여준다 — 등록했는지 아닌지가 안 보이면
   같은 Lot 을 두 번 등록하게 된다. */
async function refreshPlanNote() {
  const note = svEl("svPlanNote");
  if (!note) return;
  const selection = saveSelectionFromForm();
  if (!selection.device || !selection.ver || !selection.lot || !selection.purpose) {
    note.textContent = "조건을 모두 채우면 등록 상태가 보입니다.";
    return;
  }
  try {
    const res = await fetch("/condition-settings?" + new URLSearchParams(selection).toString());
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "");
    const items = data.items || {};
    const checked = Object.keys(items).filter(name => items[name]?.selected);
    note.textContent = checked.length
      ? "시험 항목 " + checked.length + "개 등록됨" + (data.updated ? " · " + data.updated : "")
      : "아직 등록된 시험 조건이 없습니다.";
  } catch (_err) {
    note.textContent = "";
  }
}

function openSaveDataModal(mode = "save") {
  const typeSel = svEl("svType");
  typeSel.innerHTML = "";
  [["", "(없음 — 폴더명 4토막)"]].concat(RELIABILITY_TYPES.map(t => [t, t])).forEach(([value, label]) => {
    const opt = document.createElement("option");
    opt.value = value; opt.textContent = label;
    typeSel.appendChild(opt);
  });
  /* 지금 보고 있는 조건을 기본값으로 — 그 조건에 파일을 더 넣는 경우가 제일 흔하다. */
  svEl("svDevice").value = lookupState.device || "";
  typeSel.value = RELIABILITY_TYPES.includes(lookupState.type) ? lookupState.type : "";
  svEl("svVer").value = lookupState.ver || "";
  svEl("svLot").value = lookupState.lot || "";
  svEl("svPurpose").value = lookupState.purpose || "";
  svEl("svOverwrite").checked = false;
  saveFiles = [];
  savePlan = null;
  svEl("svMsg").textContent = "";
  renderSaveFiles();
  svEl("saveDataModal").hidden = false;
  svEl("svDevice").focus();
  setSaveTab(mode);                     /* R-097: 누른 버튼이 모드를 정한다 */
  refreshSavePicks();                   /* R-104 */
}

function closeSaveDataModal() {
  svEl("saveDataModal").hidden = true;
  savePlanSeq += 1;                     // 날아오던 응답을 버린다
}

function saveSelectionFromForm() {
  return {
    device: svEl("svDevice").value.trim(),
    type: svEl("svType").value,
    ver: svEl("svVer").value.trim(),
    lot: svEl("svLot").value.trim(),
    purpose: svEl("svPurpose").value.trim(),
  };
}

function renderSaveFiles() {
  const box = svEl("svFiles");
  box.innerHTML = "";
  if (!saveFiles.length) {
    const empty = document.createElement("div");
    empty.className = "sv-empty";
    empty.textContent = "저장할 데이터 파일을 선택하세요. 원본은 그대로 두고 복사합니다.";
    box.appendChild(empty);
    return;
  }
  const byPath = {};
  (savePlan?.files || []).forEach(f => { byPath[f.path] = f; });
  saveFiles.forEach((file, index) => {
    const info = byPath[file.path];
    const row = document.createElement("div");
    row.className = "sv-file";

    const kind = document.createElement("div");
    kind.className = "sv-kind";
    [["pre", "Pre"], ["post", "Post"]].forEach(([value, label]) => {
      const btn = document.createElement("button");
      btn.type = "button"; btn.textContent = label; btn.dataset.kind = value;
      if (file.kind === value) btn.classList.add("active");
      btn.addEventListener("click", () => {
        if (saveFiles[index].kind === value) return;
        saveFiles[index].kind = value;
        renderSaveFiles();
        requestSavePlan();
      });
      kind.appendChild(btn);
    });
    row.appendChild(kind);

    const name = document.createElement("div");
    name.className = "sv-fname";
    name.textContent = file.name;
    name.title = file.path;
    row.appendChild(name);

    const note = document.createElement("div");
    note.className = "sv-fnote";
    if (info?.conflict) note.textContent = "이미 있음";
    row.appendChild(note);

    const del = document.createElement("button");
    del.type = "button"; del.className = "sv-del"; del.textContent = "\u00d7"; del.title = "목록에서 빼기";
    del.addEventListener("click", () => {
      saveFiles.splice(index, 1);
      renderSaveFiles();
      requestSavePlan();
    });
    row.appendChild(del);

    /* R-100: Post 는 FT Temp. · 신뢰성 항목 · Read-out 을 줄에서 바로 고른다. */
    if (file.kind === "post") {
      const set = document.createElement("div");
      set.className = "sv-fset";
      const add = (label, control) => {
        const tag = document.createElement("span");
        tag.className = "k"; tag.textContent = label;
        set.appendChild(tag); set.appendChild(control);
      };
      const onEdit = key => control => {
        control.addEventListener("change", () => {
          saveFiles[index][key] = control.value.trim();
          renderSaveFiles(); requestSavePlan();
        });
        return control;
      };
      const pick = (values, current) => {
        const sel = document.createElement("select");
        [""].concat(values).forEach(value => {
          const opt = document.createElement("option");
          opt.value = value; opt.textContent = value || "(고르세요)";
          sel.appendChild(opt);
        });
        if (current && !values.includes(current)) {
          const opt = document.createElement("option");
          opt.value = current; opt.textContent = current;
          sel.appendChild(opt);
        }
        sel.value = current || "";
        return sel;
      };
      add("FT Temp.", onEdit("ft_temp")(pick(["Room", "Hot", "Cold"], file.ft_temp)));
      const itemSel = pick(RELIABILITY_ITEMS, file.item);
      itemSel.addEventListener("change", () => {
        /* R-102: ESD·LU 로 바꾸면 들고 있던 리드아웃을 버린다 — 파일명에 안 들어간다. */
        if (!itemHasReadout(itemSel.value)) saveFiles[index].readout = "";
      });
      add("항목", onEdit("item")(itemSel));
      const readout = document.createElement("input");
      readout.type = "text"; readout.style.width = "90px";
      if (file.item && !itemHasReadout(file.item)) {
        readout.value = "N/A"; readout.readOnly = true; readout.className = "na";
        readout.title = file.item + " 은(는) 중간 Read-out 이 없어 파일명에 안 들어갑니다";
        add("Read-out", readout);
      } else {
        readout.placeholder = "500hrs"; readout.value = file.readout || "";
        add("Read-out", onEdit("readout")(readout));
      }
      row.appendChild(set);
    }
    if (info?.name) {
      const newName = document.createElement("div");
      newName.className = "sv-newname";
      newName.appendChild(document.createTextNode("\u2192 "));
      const b = document.createElement("b");
      b.textContent = info.name;
      newName.appendChild(b);
      row.appendChild(newName);
    }
    (info?.warnings || []).forEach(text => {
      const warn = document.createElement("div");
      warn.className = "sv-warn";
      warn.textContent = "! " + text;
      row.appendChild(warn);
    });
    box.appendChild(row);
  });
}

function renderSavePlan(plan) {
  const box = svEl("svPlan");
  box.innerHTML = "";
  const line = (text, cls) => {
    const div = document.createElement("div");
    if (cls) div.className = cls;
    div.textContent = text;
    box.appendChild(div);
    return div;
  };
  if (!plan) { line("입력하는 대로 저장 위치를 보여줍니다."); return; }
  if (plan.folder) {
    const head = document.createElement("div");
    head.appendChild(document.createTextNode(plan.folder_exists ? "기존 폴더에 추가 · " : "새 폴더 생성 · "));
    const b = document.createElement("b");
    b.textContent = plan.folder;
    head.appendChild(b);
    if (!plan.device_exists) head.appendChild(document.createTextNode("  (새 Device 폴더도 만듭니다)"));
    box.appendChild(head);
    ["pre", "post"].forEach(kind => {
      const count = plan.files.filter(f => f.kind === kind).length;
      if (!count) return;
      const sub = plan.subdirs[kind];
      const conflict = plan.files.filter(f => f.kind === kind && f.conflict).length;
      let text = "   " + sub.name + (sub.exists ? " (기존)" : " (신규)") + " \u2190 " + count + "개";
      if (conflict) text += plan.overwrite ? "  · " + conflict + "개 덮어씀" : "  · " + conflict + "개 건너뜀";
      line(text);
    });
    if (plan.folder_only) line("   00_Pre · 01_Post 를 함께 만듭니다");   /* R-097 */
    if (plan.base) line(plan.base, "sv-path");
  }
  (plan.errors || []).forEach(text => line("! " + text, "sv-err"));
}

function requestSavePlan() {
  clearTimeout(savePlanTimer);
  savePlanTimer = setTimeout(async () => {
    const seq = ++savePlanSeq;
    const body = {
      selection: saveSelectionFromForm(),
      files: svActiveTab === "reg" ? [] : saveFiles.map(f => ({
        path: f.path, kind: f.kind, ft_temp: f.ft_temp || "", item: f.item || "", readout: f.readout || "",
      })),                                                    /* R-100 */
      overwrite: svEl("svOverwrite").checked,
      folder_only: svActiveTab === "reg",          /* R-097 */
    };
    try {
      const res = await fetch("/save-plan", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      const data = await res.json();
      if (seq !== savePlanSeq) return;
      if (!res.ok || data.error) throw new Error(data.error || "저장 위치를 계산하지 못했습니다.");
      savePlan = data;
      /* R-100: 서버가 파일명에서 읽어 준 값으로 빈 칸을 채운다 — 사람이 고친 값은 안 건드린다. */
      (data.files || []).forEach(f => {
        const row = saveFiles.find(x => x.path === f.path);
        if (!row) return;
        ["ft_temp", "item", "readout"].forEach(key => { if (!row[key] && f[key]) row[key] = f[key]; });
      });
      renderSavePlan(data);
      renderSaveFiles();
      svEl("svSaveBtn").disabled = !data.can_save;
    } catch (err) {
      if (seq !== savePlanSeq) return;
      savePlan = null;
      renderSavePlan(null);
      svEl("svSaveBtn").disabled = true;
      svEl("svMsg").textContent = err.message;
    }
  }, 220);
}

async function pickSaveFiles() {
  const btn = svEl("svPickBtn");
  btn.disabled = true;
  svEl("svMsg").textContent = "파일 선택창에서 고르세요...";
  try {
    const res = await fetch("/browse-data-files", { method: "POST" });
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "파일 선택에 실패했습니다.");
    const known = new Set(saveFiles.map(f => f.path));
    /* R-100: 줄마다 받는 세 칸. 서버가 파일명에서 읽은 값으로 채워준다. */
    (data.files || []).forEach(f => {
      if (!known.has(f.path)) saveFiles.push({ ft_temp: "", item: "", readout: "", ...f });
    });
    svEl("svMsg").textContent = "";
    renderSaveFiles();
    requestSavePlan();
  } catch (err) {
    svEl("svMsg").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
}

/* R-097: 파일 없이 폴더만 만든다. 이미 있으면 아무것도 바꾸지 않는다. */
async function commitRegisterTest() {
  const btn = svEl("svSaveBtn");
  btn.disabled = true;
  svEl("svMsg").textContent = "등록 중...";
  try {
    const res = await fetch("/register-test", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ selection: saveSelectionFromForm() }),
    });
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "등록에 실패했습니다.");
    svEl("svMsg").textContent = (data.folder_created ? "폴더를 만들었습니다 — " : "이미 있는 폴더입니다 — ")
      + data.folder;
    setStatus("시험 등록 완료 — " + data.folder);
    requestSavePlan();
    refreshPlanNote();
  } catch (err) {
    svEl("svMsg").textContent = err.message;
  } finally {
    btn.disabled = false;
  }
}

async function commitSaveData() {
  const btn = svEl("svSaveBtn");
  /* R-100: 복사라 원본이 그대로 남는다 (Eden 님 확정). 되돌릴 일이 없으므로 묻지 않는다. */
  btn.disabled = true;
  svEl("svMsg").textContent = "저장 중...";
  try {
    const res = await fetch("/save-data-files", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        selection: saveSelectionFromForm(),
        files: saveFiles.map(f => ({ path: f.path, kind: f.kind })),
        overwrite: svEl("svOverwrite").checked,
      }),
    });
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "저장에 실패했습니다.");
    closeSaveDataModal();
    const skipped = (data.skipped || []).length;
    setStatus("저장 완료 — " + data.copied.length + "건 복사" + (skipped ? " (건너뜀 " + skipped + "건)" : ""));
    await applySavedSelection(data.selection);
  } catch (err) {
    svEl("svMsg").textContent = err.message;
    btn.disabled = false;
  }
}

/* 저장한 조건을 조건 패널에 그대로 꽂아, 바로 Analyze 할 수 있게 한다. */
async function applySavedSelection(selection) {
  const device = document.getElementById("deviceInput");
  device.value = selection.device;
  lookupState.device = selection.device;
  modePayloads = {};
  clearAnalysisDisplay("");
  lookupOrder.forEach(([key, selectId]) => {
    lookupState[key] = "";
    if (key === "readout") setReadoutOptions([], "Select");
    else if (key === "ft_temp") setFtTempOptions([], "Select");
    else setSelectOptions(selectId, [], LOOKUP_PLACEHOLDER[key] || "Select");
  });
  await refreshLookup("device");
  await refreshLookup("type");
  lookupState.type = selection.type || "";
  document.getElementById("typeSelect").value = lookupState.type;
  await refreshLookup("ver");
  lookupState.ver = selection.ver;
  document.getElementById("verSelect").value = selection.ver;
  await refreshLookup("lot");
  lookupState.lot = selection.lot;
  document.getElementById("lotSelect").value = selection.lot;
  await refreshLookup("purpose");
  lookupState.purpose = selection.purpose;
  document.getElementById("purposeSelect").value = selection.purpose;
  await refreshLookup("item");
  renderConditionSummaryLine();
}

/* ====================== R-087 시험 조건 입력 ======================
   입력칸의 사양은 템플릿이 정한다(/condition-spec). 화면은 받은 사양대로 칸을 그리고
   값만 돌려준다 — 기본값·선택지를 화면에 또 적어두면 템플릿과 어긋난다. */
let conditionSpec = null;

/* R-094: 시험 조건 입력은 데이터 저장 창의 Plan 버튼에서 연다 — 조건 키도 그 창의 입력값이다.
   시험 전(폴더가 아직 없을 때)에 계획을 넣는 기능이라 분석 패널 선택값을 쓰면 안 된다.
   키 모양(device||type||ver||lot||purpose)은 그대로라 Summary 가 같은 값을 찾는다. */
function conditionSelection() {
  return {
    device: (document.getElementById("svDevice")?.value || "").trim(),
    type: document.getElementById("svType")?.value || "",
    ver: (document.getElementById("svVer")?.value || "").trim(),
    lot: (document.getElementById("svLot")?.value || "").trim(),
    purpose: (document.getElementById("svPurpose")?.value || "").trim(),
  };
}

/* ---- R-105: 항목 추가 ----------------------------------------------------------
   표를 다시 그리기 전에 지금 입력된 값을 걷어 '저장값' 으로 넘긴다 — 추가하다가
   적어둔 값을 잃으면 안 된다. */
async function reloadConditionTable(message) {
  const keep = { items: collectConditionItems() };
  const spec = await (await fetch("/condition-spec")).json();
  if (spec.error) throw new Error(spec.error);
  conditionSpec = spec;
  renderConditionTable(spec, keep, relTypeDefaults(spec));
  renderConditionAddBox(spec);
  if (message !== undefined) document.getElementById("cdMsg").textContent = message;
}

function renderConditionAddBox(spec) {
  const sel = document.getElementById("cdNewCopy");
  if (!sel) return;
  const previous = sel.value;
  sel.innerHTML = "";
  [["", "(빈 항목 — 입력칸 없음)"]].concat((spec.items || [])
    .filter(item => !item.custom).map(item => [item.item, item.item]))
    .forEach(([value, label]) => {
      const opt = document.createElement("option");
      opt.value = value; opt.textContent = label;
      sel.appendChild(opt);
    });
  sel.value = previous;
}

async function addCustomItem() {
  const msg = document.getElementById("cdMsg");
  const body = {
    item: document.getElementById("cdNewItem").value.trim(),
    label: document.getElementById("cdNewLabel").value.trim(),
    sample_size: document.getElementById("cdNewSize").value.trim(),
    copy_from: document.getElementById("cdNewCopy").value,
    has_readout: document.getElementById("cdNewReadout").checked,
  };
  try {
    const res = await fetch("/custom-items", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "항목을 더하지 못했습니다.");
    ["cdNewItem", "cdNewLabel", "cdNewSize"].forEach(id => { document.getElementById(id).value = ""; });
    await reloadConditionTable("'" + body.item + "' 을(를) 더했습니다. 저장을 눌러야 계획에 들어갑니다.");
  } catch (err) {
    msg.textContent = err.message;
  }
}

async function deleteCustomItem(name) {
  if (!window.confirm("'" + name + "' 항목을 목록에서 지웁니다.\n이미 저장한 값은 그대로 남습니다. 계속할까요?")) return;
  try {
    const res = await fetch("/custom-items", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "delete", item: name }),
    });
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "지우지 못했습니다.");
    await reloadConditionTable("'" + name + "' 을(를) 지웠습니다.");
  } catch (err) {
    document.getElementById("cdMsg").textContent = err.message;
  }
}

/* R-096: 지금 고른 Rel. Type 의 기본 선택 항목·조건. 템플릿 시트가 정본이라
   화면에는 어떤 값도 적어두지 않는다 — 템플릿만 고치면 따라 바뀐다. */
function relTypeDefaults(spec) {
  const type = (document.getElementById("svType")?.value || "").trim();
  return ((spec?.rel_types?.types) || {})[type] || {};
}
/* 체크박스 칸(ESD Mode)의 기본값. 템플릿은 "PWR, GND, I/O 모두 선택" 처럼 지시문으로 적는다. */
function defaultCheckboxValue(text, options) {
  const list = options || [];
  if (!text) return "";
  if (text.indexOf("모두") >= 0) return list.join(", ");
  const chosen = new Set(text.split(",").map(part => part.trim()).filter(Boolean));
  return list.filter(option => chosen.has(option)).join(", ");
}

/* R-110: 드롭다운의 '직접입력' 항목이 쓰는 값. 템플릿 선택지와 겹치면 안 되므로
   보통 글자로는 나올 수 없는 값을 쓴다. */
const CONDITION_FREE_PICK = "\u0000free";

/* R-088: 여러 항목에 걸쳐 병합된 칸(Datasheet Spec.)은 범위를 키로 써서 값을 공유한다. */
function conditionFieldKey(field) {
  return field.shared ? ("shared:" + field.shared) : (field.group + ":" + field.label);
}

/* 같은 키를 쓰는 다른 줄의 칸도 같이 채운다 — 공유 칸이 줄마다 따로 놀면 안 된다.
   R-110: 드롭다운+직접입력 칸은 값을 든 칸과 보이는 칸이 다르므로 제 설정자를 쓴다. */
function syncSharedCondition(key, value, origin) {
  document.querySelectorAll('[data-field="' + CSS.escape(key) + '"]').forEach(el => {
    if (el === origin || el.value === value) return;
    if (el._setConditionValue) el._setConditionValue(value); else el.value = value;
  });
}

/* R-099: Last # = First # + S/S - 1 (Eden 님 확정). Last # 는 읽기 전용이다 —
   공식과 화면이 어긋나면 어느 쪽이 맞는지 알 수 없다. 둘 중 하나라도 비면 Last # 도 비운다. */
function refreshSampleLast(tr) {
  const cell = key => tr.querySelector('[data-sample="' + key + '"]');
  const size = cell("sample_size"), first = cell("sample_first"), last = cell("sample_last");
  if (!size || !first || !last) return;
  const count = parseInt(size.value.trim(), 10);
  const start = parseInt(first.value.trim(), 10);
  last.value = (Number.isFinite(count) && Number.isFinite(start) && count > 0)
    ? String(start + count - 1) : "";
}

/* HAST·uHAST 의 Duration 은 Ta 값에서 따라온다. 바뀔 때마다 다시 계산한다. */
function refreshAutoDuration(tr) {
  tr.querySelectorAll("[data-auto-key]").forEach(target => {
    const sourceLabel = target.dataset.autoKey;
    const source = [...tr.querySelectorAll("[data-field]")]
      .find(el => el.dataset.fieldLabel === sourceLabel);
    const table = JSON.parse(target.dataset.autoMap || "{}");
    const value = source ? table[source.value.trim()] || "" : "";
    target.value = value;
  });
}

async function openConditionModal() {
  const msg = document.getElementById("cdMsg");
  msg.textContent = "";
  const selection = conditionSelection();
  const missing = [["device", "Product"], ["ver", "Ver."], ["lot", "Lot No."], ["purpose", "Purpose"]]
    .filter(([key]) => !selection[key]).map(([, label]) => label);
  if (missing.length) {
    alert(missing.join(", ") + " 을(를) 먼저 입력하세요. 시험 조건은 이 조건별로 저장됩니다.");
    return;
  }
  const params = new URLSearchParams(selection);
  try {
    const [specRes, savedRes] = await Promise.all([
      fetch("/condition-spec"),
      fetch("/condition-settings?" + params.toString()),
    ]);
    const spec = await specRes.json();
    const saved = await savedRes.json();
    if (!specRes.ok || spec.error) throw new Error(spec.error || "시험 조건 사양을 읽지 못했습니다.");
    if (!savedRes.ok || saved.error) throw new Error(saved.error || "저장된 조건을 읽지 못했습니다.");
    conditionSpec = spec;
    renderConditionTable(spec, saved, relTypeDefaults(spec));   /* R-096 */
    renderConditionAddBox(spec);                                /* R-105 */
    document.getElementById("cdAddBox").hidden = true;
    document.getElementById("cdSub").textContent =
      [conditionSelection().device, conditionSelection().ver,
       conditionSelection().lot ? "Lot " + conditionSelection().lot : ""].filter(Boolean).join(" · ")
      + (saved.updated ? "   마지막 저장 " + saved.updated : "   (저장된 값 없음)");
    /* R-096: 템플릿이 어긋나면 조용히 넘기지 않는다. */
    msg.textContent = (spec.rel_types?.warnings || []).join(" / ");
    document.getElementById("conditionModal").hidden = false;
  } catch (err) {
    alert(err.message);
  }
}

/* R-106: 입력칸 열 목록. 템플릿 2행 머리글이 정본이고, 서버가 그대로 실어 보낸다.
   예전 템플릿으로 띄운 창도 죽지 않게 항목들이 쓰는 라벨로 보충한다. */
function conditionColumns(spec) {
  const out = [], seen = new Set();
  (spec.columns || []).forEach(col => { seen.add(col.label); out.push(col); });
  (spec.items || []).forEach(item => (item.fields || []).forEach(field => {
    if (field.note || seen.has(field.label)) return;
    seen.add(field.label);
    out.push({ label: field.label, group: field.group, header: "" });
  }));
  return out;
}

/* R-106: 템플릿 기본값. Rel. Type 마다 기본이 갈리는 칸(HTOL 의 Duration)은
   지금 고른 Rel. Type 것을 쓴다 — 템플릿의 "168(Default if ERT)/500(Default if Qual.)". */
function conditionTemplateDefault(field) {
  const type = (document.getElementById("svType")?.value || "").trim();
  const byType = field.rel_default || {};
  return byType[type] || field.default || "";
}

/* 칸폭은 그 칸이 받을 수 있는 가장 긴 값에 맞춘다 — 전부 같은 폭으로 두면
   '77' 에도 넓은 칸을 쓰고 '-60 ~ 150' 은 잘린다. */
function conditionFieldWidth(field) {
  let longest = 3;
  (field.options || []).forEach(option => { longest = Math.max(longest, String(option).length); });
  longest = Math.max(longest, String(field.default || "").length, String(field.fixed || "").length);
  /* 칸은 border-box 라 좌우 여백 12px 와 테두리 2px 이 글자 자리를 먹는다.
     'ch' 만 주면 '125' 가 '12(' 로 잘리므로 여백을 따로 더한다. */
  return "calc(" + Math.min(Math.max(longest + 2, 5), 15) + "ch + 20px)";
}

/* 값에 단위가 이미 붙어 있으면(자동입력의 '96hrs') 단위를 또 쓰지 않는다. */
function syncConditionUnit(control, unitEl, unit) {
  if (!unitEl) return;
  const value = (control.value || "").trim().toLowerCase();
  unitEl.hidden = !!value && value.endsWith(String(unit).trim().toLowerCase());
}

/* 입력칸 하나를 만든다. 표 안과 공통 영역(R-109)이 같이 쓴다. */
function buildConditionControl(field, current, scope) {
  const cell = document.createElement("span");
  cell.className = "cd-f";
  const key = conditionFieldKey(field);
  let control;
  if (field.kind === "checkbox") {
    /* R-088: ESD 의 Mode, LU 의 I-Test/V-Test — 여러 개를 고른다. */
    control = document.createElement("input");
    control.type = "hidden"; control.value = current;
    const chosen = new Set(current.split(",").map(t => t.trim()).filter(Boolean));
    const modes = document.createElement("span");
    modes.className = "cd-modes";
    (field.options || []).forEach(option => {
      const wrap = document.createElement("label");
      const box = document.createElement("input");
      box.type = "checkbox"; box.checked = chosen.has(option);
      box.addEventListener("change", () => {
        if (box.checked) chosen.add(option); else chosen.delete(option);
        control.value = (field.options || []).filter(o => chosen.has(o)).join(", ");
      });
      wrap.appendChild(box);
      wrap.appendChild(document.createTextNode(option));
      modes.appendChild(wrap);
    });
    cell.appendChild(modes);
  } else if (field.kind === "auto") {
    /* 값이 다른 칸에서 따라오는 칸 — 직접 못 고친다. */
    control = document.createElement("input");
    control.type = "text"; control.readOnly = true; control.className = "cd-val";
    control.value = current;
    control.dataset.autoKey = field.auto_key || "";
    control.dataset.autoMap = JSON.stringify(field.auto || {});
    control.title = field.label + " 는 " + (field.auto_key || "") + " 값에 따라 자동으로 정해집니다";
  } else if (field.fixed) {
    control = document.createElement("input");
    control.type = "text"; control.readOnly = true; control.className = "cd-val";
    control.value = field.fixed;
    control.title = "템플릿에서 고정값으로 정한 칸입니다";
  } else if ((field.options || []).length && !field.free) {
    control = document.createElement("select");
    field.options.forEach(option => {
      const el = document.createElement("option");
      el.value = option; el.textContent = option; control.appendChild(el);
    });
    control.value = current;
  } else if ((field.options || []).length) {
    /* R-110: 선택지가 있고 '직접입력' 도 되는 칸. 예전에는 <input list> (datalist) 였는데
       크롬은 화살표를 안 그려서, 템플릿에 적어 둔 85/105/125/150 이 화면에 전혀 드러나지
       않았다 (칸을 눌러야만 떴다). 진짜 <select> 에 '직접입력' 항목을 더해 목록이 있다는
       것이 보이게 하고, 고르면 그 자리에 글자 칸이 붙는다.
       값은 숨은 칸이 들고 다닌다 — 값을 읽고 쓰는 쪽(collectConditionItems·
       refreshAutoDuration·syncSharedCondition)이 전부 [data-field] 하나만 보기 때문이다. */
    control = document.createElement("input");
    control.type = "hidden";
    control.value = current;
    const pick = document.createElement("select");
    pick.className = "cd-pick";
    if (!current) {
      const blank = document.createElement("option");
      blank.value = ""; blank.textContent = "선택";
      pick.appendChild(blank);
    }
    field.options.forEach(option => {
      const el = document.createElement("option");
      el.value = option; el.textContent = option; pick.appendChild(el);
    });
    const freeOpt = document.createElement("option");
    freeOpt.value = CONDITION_FREE_PICK; freeOpt.textContent = "직접입력";
    pick.appendChild(freeOpt);
    const typed = document.createElement("input");
    typed.type = "text"; typed.className = "cd-val cd-typed";
    typed.placeholder = "직접입력";
    typed.style.width = conditionFieldWidth(field);
    const commit = () => {
      control.dispatchEvent(new Event("input", { bubbles: true }));
      control.dispatchEvent(new Event("change", { bubbles: true }));
    };
    const show = value => {
      const listed = (field.options || []).indexOf(value) >= 0;
      pick.value = (!value || listed) ? (value || "") : CONDITION_FREE_PICK;
      typed.hidden = !value || listed;
      typed.value = typed.hidden ? "" : value;
      control.value = value;
    };
    pick.addEventListener("change", () => {
      if (pick.value === CONDITION_FREE_PICK) {
        typed.hidden = false; control.value = typed.value.trim();
        typed.focus();
      } else {
        typed.hidden = true; typed.value = ""; control.value = pick.value;
      }
      commit();
    });
    typed.addEventListener("input", () => { control.value = typed.value.trim(); commit(); });
    show(current);
    control._setConditionValue = show;
    cell.appendChild(pick);
    cell.appendChild(typed);
  } else {
    control = document.createElement("input");
    control.type = "text"; control.className = "cd-val";
    control.value = current;
    if (!field.default) control.placeholder = "직접입력";
  }
  /* select 는 가장 긴 선택지에 맞춰 브라우저가 폭을 잡는 편이 낫다 (R-110 의 '직접입력'
     까지 들어가야 한다). 숨은 칸은 폭이 없다. */
  if (control.tagName === "INPUT" && control.type !== "hidden") {
    control.style.width = conditionFieldWidth(field);
  }
  control.dataset.field = key;
  control.dataset.fieldLabel = field.label;
  if (field.shared) {
    control.title = "여러 항목이 같이 쓰는 칸입니다 — 한 곳을 고치면 같이 바뀝니다";
    control.addEventListener("input", () => syncSharedCondition(key, control.value, control));
    control.addEventListener("change", () => syncSharedCondition(key, control.value, control));
  }
  control.title = (control.title ? control.title + "\n" : "") + "템플릿: " + (field.raw || "");
  cell.appendChild(control);
  if (field.unit) {
    const unit = document.createElement("span");
    unit.className = "unit"; unit.textContent = field.unit;
    cell.appendChild(unit);
    syncConditionUnit(control, unit, field.unit);
    control.addEventListener("input", () => syncConditionUnit(control, unit, field.unit));
    control.addEventListener("change", () => syncConditionUnit(control, unit, field.unit));
  }
  return { cell, control };
}

/* R-109: Vcc Spec. 처럼 여러 항목이 같이 쓰는 칸은 줄마다 되풀이할 이유가 없다.
   표에서 빼고 위에 한 번만 그린다. 저장 형태는 그대로다 — collectConditionItems 가
   이 값을 그 칸을 쓰는 항목들에 도로 넣어준다. */
function renderConditionCommon(spec, saved, columns) {
  const bar = document.createElement("div");
  bar.className = "cd-common";
  bar.id = "cdCommon";
  const labels = new Set(columns.map(col => col.label));
  const done = new Set();
  (spec.items || []).forEach(item => {
    const entry = (saved.items || {})[item.item] || {};
    (item.fields || []).forEach(field => {
      if (field.note || !labels.has(field.label)) return;
      const key = conditionFieldKey(field);
      if (done.has(key)) return;
      done.add(key);
      const owners = (spec.items || [])
        .filter(other => (other.fields || []).some(f => conditionFieldKey(f) === key))
        .map(other => other.item);
      let current = "";
      owners.forEach(name => {
        const value = (((saved.items || {})[name] || {}).values || {})[key];
        if (!current && value) current = value;
      });
      if (!current) current = conditionTemplateDefault(field) || field.fixed || "";
      const title = document.createElement("b");
      title.textContent = field.label;
      bar.appendChild(title);
      bar.appendChild(buildConditionControl(field, current, "common").cell);
      /* 같은 이름의 칸이 둘 이상 올 수 있다 — 템플릿이 묶어 둔 칸과, R-105 로 더한
         항목이 복제해 간 제 칸은 값을 나눠 쓰지 않는다. 누구 것인지 적어 구분한다. */
      const note = document.createElement("small");
      note.className = "cd-note";
      note.textContent = owners.length > 1
        ? "(" + owners.join(" · ") + " 공통)"
        : "(" + owners.join("") + " 전용)";
      bar.appendChild(note);
    });
  });
  bar.hidden = !done.size;
  return bar;
}

function renderConditionTable(spec, saved, defaults = {}) {
  /* R-096: 저장값이 하나라도 있으면 그쪽이 정본이다. 아무것도 없을 때만 Rel. Type
     기본값으로 출발한다 — 사람이 고친 값을 템플릿이 덮으면 안 된다. */
  const useDefaults = !Object.keys(saved.items || {}).length;
  const box = document.getElementById("cdBody");
  box.innerHTML = "";

  /* R-109: 공통 칸(Vcc Spec.)은 표에서 빼 위로 올린다. */
  const columns = conditionColumns(spec);
  const commonCols = columns.filter(col => col.group === "spec");
  /* R-107: 묶음 머리글도 템플릿이 정한다 (1행). */
  const headText = (columns.find(col => col.group !== "spec" && col.header) || {}).header
    || "Stress Information";

  box.appendChild(renderConditionCommon(spec, saved, commonCols));

  const table = document.createElement("table");
  table.className = "cd-table";
  const thead = document.createElement("thead");
  const hr = document.createElement("tr");
  /* R-089: 맨 왼쪽은 '이 시험을 한다' 체크 — 헤더의 것은 전체 선택/해제 */
  const allTh = document.createElement("th");
  allTh.className = "cd-chk";
  const allBox = document.createElement("input");
  allBox.type = "checkbox";
  allBox.title = "전체 선택 / 해제";
  allBox.addEventListener("change", () => {
    document.querySelectorAll("#cdBody tbody [data-selected]").forEach(box => {
      box.checked = allBox.checked;
      box.dispatchEvent(new Event("change"));
    });
  });
  allTh.appendChild(allBox); hr.appendChild(allTh);
  ["Rel. Item", "S/S", "First #", "Last #"].forEach(label => {
    const th = document.createElement("th");
    th.textContent = label; hr.appendChild(th);
  });
  /* R-108(정정): 조건 칸은 한 열 안에서 '라벨 값 단위' 로 나란히 흐른다 (Eden 님 확정).
     열을 고정해 세로를 맞추면 수명시험 줄의 오른쪽과 ESD 줄의 왼쪽이 통째로 비어
     빈칸이 더 넓어진다. 줄마다 제 칸만 둔다. */
  const groupTh = document.createElement("th");
  groupTh.textContent = headText;
  hr.appendChild(groupTh);
  thead.appendChild(hr);
  table.appendChild(thead);
  const tbody = document.createElement("tbody");

  (spec.items || []).forEach(item => {
    const entry = (saved.items || {})[item.item] || {};
    const values = entry.values || {};
    const tr = document.createElement("tr");
    tr.dataset.item = item.item;

    /* R-089: 체크 = 이 제품/이 Lot 에서 이 항목을 시험한다는 초기 설정. */
    const chkCell = document.createElement("td");
    chkCell.className = "cd-chk";
    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.dataset.selected = "1";
    chk.checked = useDefaults ? Object.prototype.hasOwnProperty.call(defaults, item.item)
                              : entry.selected === true;   /* R-096 */
    chk.title = "체크하면 시험 목록에 들어갑니다 — 데이터가 아직 없으면 Summary 의 Remark 에 On-going 으로 적힙니다";
    const syncRow = () => tr.classList.toggle("cd-off", !chk.checked);
    chk.addEventListener("change", syncRow);
    syncRow();
    chkCell.appendChild(chk);
    tr.appendChild(chkCell);

    const name = document.createElement("td");
    name.className = "cd-item";
    name.appendChild(document.createTextNode(item.item));
    /* R-105: 더한 항목만 지울 수 있다 — 템플릿 항목은 템플릿에서 고친다. */
    if (item.custom) {
      const del = document.createElement("button");
      del.type = "button"; del.className = "cd-del"; del.textContent = "×";
      del.title = "더한 항목 지우기";
      del.addEventListener("click", () => deleteCustomItem(item.item));
      name.appendChild(del);
    }
    const full = document.createElement("small");
    full.textContent = item.label.replace(item.item, "").replace(/^\s*\(|\)\s*$/g, "");
    name.appendChild(full);
    tr.appendChild(name);

    /* R-099: S/S 기본값은 템플릿 B열이 정한다. 저장값이 있으면 그쪽이 우선이다.
       R-105: '저장값이 있다' 는 그 줄에 저장값이 있다는 뜻이다. 창을 다시 그릴 때
       방금 더한 항목은 저장값이 없으므로 기본값이 붙어야 한다. */
    const sizeDefault = Object.prototype.hasOwnProperty.call(saved.items || {}, item.item)
      ? "" : (item.sample_size || "");
    [["sample_size", entry.sample_size !== undefined ? entry.sample_size : sizeDefault],
     ["sample_first", entry.sample_first],
     ["sample_last", entry.sample_last]].forEach(([key, value]) => {
      const td = document.createElement("td");
      const input = document.createElement("input");
      input.type = "text"; input.className = "cd-num"; input.dataset.sample = key;
      input.value = value || "";
      if (key === "sample_last") {
        input.readOnly = true;
        input.title = "Last # = First # + S/S - 1 로 자동 계산됩니다";
      } else {
        input.addEventListener("input", () => refreshSampleLast(tr));
      }
      td.appendChild(input); tr.appendChild(td);
    });
    refreshSampleLast(tr);

    /* R-108(정정): 그 항목이 쓰는 칸만 템플릿 열 순서대로 나란히 둔다.
       R-109: 공통 칸(Vcc Spec.)은 위 공통 영역에 있으므로 줄에서는 뺀다. */
    const fieldsCell = document.createElement("td");
    const wrap = document.createElement("div");
    wrap.className = "cd-fields";
    (item.notes || []).forEach(text => {
      const note = document.createElement("span");
      note.className = "cd-note"; note.textContent = text;
      wrap.appendChild(note);
    });
    (item.fields || []).forEach(field => {
      if (field.note) {
        const note = document.createElement("span");
        note.className = "cd-note"; note.textContent = field.label + " " + field.note;
        wrap.appendChild(note); return;
      }
      if (field.group === "spec") return;
      /* R-096: 저장값 > Rel. Type 기본값 > 템플릿 기본값 순으로 고른다. */
      const key = conditionFieldKey(field);
      const relDefault = useDefaults ? ((defaults[item.item] || {})[field.label] || "") : "";
      const seeded = field.kind === "checkbox"
        ? defaultCheckboxValue(relDefault, field.options)
        : relDefault;
      const current = values[key] !== undefined ? values[key]
        : (seeded || field.fixed || conditionTemplateDefault(field) || "");
      const built = buildConditionControl(field, current, item.item);
      const label = document.createElement("label");
      label.textContent = field.label;
      built.cell.insertBefore(label, built.cell.firstChild);
      if (field.group === "env" || field.group === "volt") {
        built.control.addEventListener("change", () => refreshAutoDuration(tr));
        built.control.addEventListener("input", () => refreshAutoDuration(tr));
      }
      wrap.appendChild(built.cell);
    });
    fieldsCell.appendChild(wrap);
    tr.appendChild(fieldsCell);
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  box.appendChild(table);
  box.querySelectorAll("tbody tr").forEach(refreshAutoDuration);
  const foot = document.createElement("p");
  foot.className = "cd-note";
  foot.style.marginTop = "10px";
  foot.textContent = "입력칸과 기본값은 템플릿의 '" + spec.sheet + "' 시트가 정합니다. "
    + "칸에 마우스를 올리면 템플릿 원문이 보입니다. "
    + "회색 칸은 템플릿이 고정값으로 정했거나 다른 칸에서 따라오는 값입니다.";
  box.appendChild(foot);
}

function collectConditionItems() {
  const items = {};
  document.querySelectorAll("#cdBody tbody tr").forEach(tr => {
    const name = tr.dataset.item;
    const values = {};
    tr.querySelectorAll("[data-field]").forEach(el => { values[el.dataset.field] = el.value.trim(); });
    const size = tr.querySelector('[data-sample="sample_size"]')?.value.trim() || "";   /* R-099 */
    const first = tr.querySelector('[data-sample="sample_first"]')?.value.trim() || "";
    const last = tr.querySelector('[data-sample="sample_last"]')?.value.trim() || "";
    const selected = !!tr.querySelector("[data-selected]")?.checked;   /* R-089 */
    items[name] = { selected, sample_size: size, sample_first: first, sample_last: last, values };
  });
  /* R-109: 공통 칸(Vcc Spec.)은 표 밖에 있어 위 반복문이 보지 못한다. 그 칸을 쓰는
     항목들의 values 에 같은 키로 넣어 준다 — 저장 형태는 R-088 때와 똑같이 남는다. */
  document.querySelectorAll("#cdCommon [data-field]").forEach(el => {
    const key = el.dataset.field;
    ((conditionSpec || {}).items || []).forEach(item => {
      if (!items[item.item]) return;
      if ((item.fields || []).some(f => !f.note && conditionFieldKey(f) === key)) {
        items[item.item].values[key] = el.value.trim();
      }
    });
  });
  return items;
}

/* R-096: 체크한 항목의 스펙 칸(Vcc Spec.)은 비워 둘 수 없다 (Eden 님 확정 — 누락 방지).
   R-109: 그 칸이 표 위 공통 영역으로 올라갔다. 빈 공통 칸을 쓰는 항목 중 체크된 것이
   하나라도 있으면 막는다 — 칸 이름은 템플릿이 정하므로 코드에 박지 않는다. */
function missingConditionSpecFields() {
  const checked = new Set();
  document.querySelectorAll("#cdBody tbody tr").forEach(tr => {
    if (tr.querySelector("[data-selected]")?.checked) checked.add(tr.dataset.item);
  });
  const missing = [];
  document.querySelectorAll("#cdCommon [data-field]").forEach(el => {
    if (el.value.trim()) return;
    const key = el.dataset.field;
    const owners = ((conditionSpec || {}).items || [])
      .filter(item => (item.fields || []).some(f => !f.note && conditionFieldKey(f) === key))
      .map(item => item.item)
      .filter(name => checked.has(name));
    if (owners.length) missing.push(el.dataset.fieldLabel + " (" + owners.join(", ") + ")");
  });
  return missing;
}

async function saveConditionModal() {
  const btn = document.getElementById("cdSaveBtn");
  const msg = document.getElementById("cdMsg");
  const missing = missingConditionSpecFields();
  if (missing.length) {
    msg.textContent = "다음 칸을 입력하세요 — " + missing.join(" / ");
    return;
  }
  btn.disabled = true; msg.textContent = "저장 중...";
  try {
    const res = await fetch("/condition-settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ selection: conditionSelection(), items: collectConditionItems() }),
    });
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "저장에 실패했습니다.");
    document.getElementById("conditionModal").hidden = true;
    setStatus("시험 조건 저장 완료");
    refreshPlanNote();                 /* R-097 */
  } catch (err) {
    msg.textContent = err.message;
  } finally {
    btn.disabled = false;
  }
}

function bindConditionInput() {
  const open = document.getElementById("svPlanBtn");   /* R-094: 분석 패널 버튼에서 저장 창 Plan 으로 */
  if (!open) return;
  open.addEventListener("click", openConditionModal);
  const close = () => { document.getElementById("conditionModal").hidden = true; };
  document.getElementById("cdCloseBtn").addEventListener("click", close);
  document.getElementById("cdCancelBtn").addEventListener("click", close);
  document.getElementById("cdSaveBtn").addEventListener("click", saveConditionModal);
  /* R-105 */
  document.getElementById("cdAddBtn").addEventListener("click", () => {
    const box = document.getElementById("cdAddBox");
    box.hidden = !box.hidden;
    if (!box.hidden) document.getElementById("cdNewItem").focus();
  });
  document.getElementById("cdNewAddBtn").addEventListener("click", addCustomItem);
  document.getElementById("cdNewCancelBtn").addEventListener("click", () => {
    document.getElementById("cdAddBox").hidden = true;
  });
  document.getElementById("conditionModal").addEventListener("mousedown", event => {
    if (event.target === document.getElementById("conditionModal")) close();
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !document.getElementById("conditionModal").hidden) {
      event.preventDefault();             /* R-094: 아래 저장 창까지 같이 닫히지 않게 */
      close();
    }
  });
}

function bindSaveData() {
  const open = svEl("saveDataBtn");
  if (!open) return;
  open.addEventListener("click", () => openSaveDataModal("save"));
  svEl("registerTestBtn")?.addEventListener("click", () => openSaveDataModal("reg"));
  svEl("svCloseBtn").addEventListener("click", closeSaveDataModal);
  svEl("svCancelBtn").addEventListener("click", closeSaveDataModal);
  svEl("saveDataModal").addEventListener("mousedown", event => {
    if (event.target === svEl("saveDataModal")) closeSaveDataModal();
  });
  document.addEventListener("keydown", event => {
    /* R-094: 시험 조건 입력 창이 위에 떠 있으면 Esc 는 그 창만 닫는다. */
    if (event.defaultPrevented || !svEl("conditionModal").hidden) return;
    if (event.key === "Escape" && !svEl("saveDataModal").hidden) closeSaveDataModal();
  });
  ["svDevice", "svVer", "svLot", "svPurpose"].forEach(id => {
    svEl(id).addEventListener("input", () => { requestSavePlan(); refreshPlanNote(); });
  });
  /* R-104: 앞 칸이 정해질 때마다 다음 칸 목록을 다시 읽는다. */
  ["svDevice", "svVer", "svLot"].forEach(id => {
    svEl(id).addEventListener("change", refreshSavePicks);
  });
  svEl("svType").addEventListener("change", () => {
    requestSavePlan(); refreshPlanNote(); refreshSavePicks();
  });
  svEl("svOverwrite").addEventListener("change", requestSavePlan);
  svEl("svPickBtn").addEventListener("click", pickSaveFiles);
  svEl("svAllPreBtn").addEventListener("click", () => {
    saveFiles.forEach(f => { f.kind = "pre"; });
    renderSaveFiles(); requestSavePlan();
  });
  svEl("svAllPostBtn").addEventListener("click", () => {
    saveFiles.forEach(f => { f.kind = "post"; });
    renderSaveFiles(); requestSavePlan();
  });
  /* R-097: 기본 버튼은 탭에 따라 등록/저장으로 갈린다. */
  svEl("svSaveBtn").addEventListener("click", () => {
    if (svActiveTab === "reg") commitRegisterTest(); else commitSaveData();
  });
}

/* R-083: Summary Table 을 새 창에 그리고, 그 창에서 템플릿 서식대로 xlsx 를 받는다.
   행을 만드는 책임은 전부 서버(/summary-data)에 있다 — 화면은 받은 행을 그리기만 한다.
   화면 출력은 템플릿이 없어도 되고, 내보내기만 템플릿을 탄다. */
function summarySelectionParams() {
  const params = new URLSearchParams();
  params.set("run", activeAnalysisRunId || analysis?.analysis_run_id || "");
  ["device", "type", "ver", "lot", "purpose", "item", "readout", "ft_temp"]
    .forEach(key => params.set(key, lookupState[key] || ""));
  return params;
}

async function openSummary() {
  if (!analysis || !analysis.analysis_mode) {
    alert("Analysis Results are not available.");
    return;
  }
  const params = summarySelectionParams();
  let data;
  try {
    const res = await fetch("/summary-data?" + params.toString());
    data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "Summary 를 만들지 못했습니다.");
  } catch (err) {
    alert(err.message);
    return;
  }
  renderSummaryWindow(data, params);
}

function renderSummaryWindow(data, params) {
  const win = window.open("", "rtSummary", "width=1360,height=760");
  if (!win) { alert("새 창이 브라우저에서 차단됐습니다."); return; }
  const doc = win.document;
  doc.open(); doc.write("<!doctype html><html lang='ko'><head><meta charset='utf-8'></head><body></body></html>"); doc.close();
  doc.title = "Summary Table";
  const style = doc.createElement("style");
  style.textContent = [
    "body{margin:0;padding:20px;background:#F4F5F7;color:#1B1E23;",
    "  font-family:'맑은 고딕','Malgun Gothic',system-ui,sans-serif;font-size:13px}",
    ".wrap{max-width:1300px;margin:0 auto}",
    ".head{display:flex;align-items:flex-end;gap:12px;margin-bottom:10px}",
    ".head h1{margin:0;font-size:18px}",
    ".head .cond{color:#5B6270;font-size:12.5px}",
    ".head .acts{margin-left:auto;display:flex;gap:8px}",
    "button{height:34px;padding:0 14px;border:1px solid #D4D7DD;border-radius:8px;background:#fff;",
    "  font-family:inherit;font-size:12.5px;font-weight:600;color:#2B3038;cursor:pointer}",
    "button.go{background:#2747D4;border-color:#2747D4;color:#fff}",
    "button:disabled{color:#9AA1AC;background:#EDEFF2;cursor:default}",
    ".note{margin:0 0 10px;color:#5B6270;font-size:12px;line-height:1.6}",
    ".note b{color:#1B1E23}",
    ".warn{color:#8A5A00}",
    "table{border-collapse:collapse;background:#fff;width:100%}",
    "th,td{border:1px solid #C9CDD4;padding:6px 8px;text-align:center;vertical-align:middle}",
    "th{background:#EDEFF2;font-weight:700;white-space:nowrap}",
    "td.l{text-align:left}",
    "td.fail{color:#C0392B;font-weight:700} td.pass{color:#1E6FBF;font-weight:700}",
    "td.blank{background:#FAFBFC}",
  ].join("");
  doc.head.appendChild(style);

  const wrap = doc.createElement("div"); wrap.className = "wrap";
  const head = doc.createElement("div"); head.className = "head";
  const h1 = doc.createElement("h1"); h1.textContent = "Summary Table";
  const cond = doc.createElement("span"); cond.className = "cond";
  cond.textContent = [params.get("device"), params.get("type"), params.get("ver"),
                      params.get("lot") ? "Lot " + params.get("lot") : "", params.get("purpose")]
                     .filter(Boolean).join(" · ") + (data.analysis_date ? "   " + data.analysis_date : "");
  const acts = doc.createElement("div"); acts.className = "acts";
  const exportBtn = doc.createElement("button");
  exportBtn.className = "go";
  exportBtn.textContent = "엑셀로 내보내기";
  if (!data.template?.exists) {
    exportBtn.disabled = true;
    exportBtn.title = "템플릿이 없습니다: " + (data.template?.path || "");
  } else {
    exportBtn.addEventListener("click", () => { win.location.href = "/export-summary?" + params.toString(); });
  }
  acts.appendChild(exportBtn);
  head.appendChild(h1); head.appendChild(cond); head.appendChild(acts);
  wrap.appendChild(head);

  const note = doc.createElement("p"); note.className = "note";
  const lines = [];
  lines.push("신뢰성 항목 하나가 한 줄입니다. Result 는 온도별로 '불량 유닛 수 / 투입 유닛 수' 이고, " +
             (data.excluded_types || []).join(" · ") + " 를 뺀 기준입니다 — 화면의 'Marginal 제외' 와 같습니다.");
  lines.push("빈 칸은 그 온도로 시험하지 않았다는 뜻입니다.");
  /* R-087/089/090 으로 설명이 바뀌었다 — Condition·Duration·Remark 는 이제 툴이 채운다. */
  lines.push("Condition 과 Duration 은 '시험 조건 입력' 에서 체크한 항목만 채워집니다. "
             + "Judgement 는 비워두니 내보낸 엑셀에서 직접 적으세요.");
  lines.push("Remark 가 'On-going' 이면 시험 항목으로 체크했는데 아직 데이터가 없다는 뜻입니다.");
  if ((data.plan_warnings || []).length) {
    lines.push("※ 계획(First~Last)과 데이터가 다릅니다 — 분모는 계획 수량 그대로입니다:");
    data.plan_warnings.forEach(warn => lines.push("    · " + warn.text));
  } else {
    lines.push("점선 밑줄이 그어진 Result 칸은 계획 수량(시험 조건 입력의 First~Last)을 "
               + "분모로 쓴 칸입니다. 마우스를 올리면 계획과 데이터가 보입니다.");
  }
  if (!data.total_analysis) {
    lines.push("※ 지금은 항목 하나만 분석한 결과입니다. 표 전체를 채우려면 Reliability Items 를 '전체 (미선택)' 으로 두고 분석하세요.");
  }
  if (!data.template?.exists) {
    lines.push("※ 템플릿이 없어 내보내기를 쓸 수 없습니다: " + (data.template?.path || ""));
  }
  lines.forEach((text, index) => {
    if (index) note.appendChild(doc.createElement("br"));
    const span = doc.createElement("span");
    if (text.startsWith("※")) span.className = "warn";
    span.textContent = text;
    note.appendChild(span);
  });
  wrap.appendChild(note);

  /* R-084: 헤더가 두 줄이다 — Result 만 가로 3칸(Room/Hot/Cold), 나머지는 세로 2줄. */
  const table = doc.createElement("table");
  const thead = doc.createElement("thead");
  const topRow = doc.createElement("tr");
  (data.head || []).forEach(cell => {
    const th = doc.createElement("th");
    th.textContent = cell.label;
    if (cell.colspan > 1) th.colSpan = cell.colspan;
    if (cell.rowspan > 1) th.rowSpan = cell.rowspan;
    topRow.appendChild(th);
  });
  thead.appendChild(topRow);
  if ((data.subhead || []).length) {
    const subRow = doc.createElement("tr");
    data.subhead.forEach(label => {
      const th = doc.createElement("th"); th.textContent = label; subRow.appendChild(th);
    });
    thead.appendChild(subRow);
  }
  table.appendChild(thead);

  /* 조건 네 칸(Product/Ver./Rel. Type/Lot ID)은 줄마다 같은 값이라 세로로 합친다.
     엑셀과 같은 모양이어야 화면에서 본 것을 그대로 보고서로 쓸 수 있다. */
  const mergeCols = new Set((data.merge_columns || []).map(n => n - 1));
  const rows = data.rows || [];
  const tbody = doc.createElement("tbody");
  rows.forEach((row, rowIndex) => {
    const tr = doc.createElement("tr");
    (data.keys || []).forEach((key, colIndex) => {
      if (mergeCols.has(colIndex) && rowIndex) return;
      const td = doc.createElement("td");
      const value = row[key];
      td.textContent = value == null ? "" : String(value);
      if (mergeCols.has(colIndex) && rows.length > 1) td.rowSpan = rows.length;
      if (key.indexOf("result_") === 0) {
        if (!value) td.className = "blank";                 /* 그 온도로 시험 안 함 */
        else td.className = /^0F\//.test(String(value)) ? "pass" : "fail";
        /* R-090: 계획(First~Last)과 대조한 내용은 칸 툴팁으로만 본다. */
        const temp = { result_room: "Room", result_hot: "Hot", result_cold: "Cold" }[key];
        const planNote = (row.result_notes || {})[temp];
        if (planNote) { td.title = planNote; td.style.textDecoration = "underline dotted"; }
      }
      if (key === "fail_item") {
        td.className = "l";
        const all = row.fail_items_all || [];
        if (all.length > 1) td.title = all.join("\n");   /* 전체 목록은 여기서 본다 */
      }
      if (key === "condition" || key === "judgement" || key === "remark") td.className = "blank";
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  wrap.appendChild(table);
  doc.body.appendChild(wrap);
}

function setConditionCollapsed(collapsed) {
  const rdaView = document.getElementById("rdaView");
  if (!rdaView) return;
  rdaView.classList.toggle("condition-collapsed", collapsed);
  /* R-060: 조건 패널이 왼쪽 열이 되었으므로, 접기는 workspace 의 왼쪽 열을 48px 레일로 줄인다. */
  document.getElementById("workspace")?.classList.toggle("folded", collapsed);
  const toggle = document.getElementById("conditionSecBtn");
  if (toggle) toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
  renderConditionSummaryLine();
}

function renderConditionSummaryLine() {
  const line = document.getElementById("conditionSummaryLine");
  if (!line) return;
  const parts = [];
  if (lookupState.device) parts.push(lookupState.device);
  if (lookupState.type) parts.push(lookupState.type);   /* R-079 */
  if (lookupState.ver) parts.push(lookupState.ver);
  if (lookupState.lot) parts.push(`Lot ${lookupState.lot}`);
  if (lookupState.purpose) parts.push(lookupState.purpose);
  parts.push(lookupState.item ? lookupState.item : "전체 시험 항목");
  if (lookupState.readout && lookupState.readout !== AUTO_LATEST_READOUT) parts.push(lookupState.readout);
  if (lookupState.ft_temp) parts.push(lookupState.ft_temp);
  const includePre = !document.getElementById("postOnlyCheck")?.checked;
  if (!lookupState.device) { line.textContent = ""; return; }
  /* R-060: appbar 빵조각. 첫 토막(Device)만 강조하고 나머지는 그대로 이어 붙인다. */
  const head = parts.shift();
  const rest = parts.concat([includePre ? "Pre 포함" : "Post Only"]).join(" · ");
  line.innerHTML = "";
  const b = document.createElement("b");
  b.textContent = head;
  line.appendChild(b);
  line.appendChild(document.createTextNode(rest ? ` · ${rest}` : ""));
}

function bindConditionToggle() {
  /* R-060: 조건 입력이 바뀔 때마다 appbar 빵조각을 다시 그린다. */
  document.getElementById("conditionBody")?.addEventListener("change", () => renderConditionSummaryLine());
  renderConditionSummaryLine();
  document.getElementById("conditionSecBtn")?.addEventListener("click", () => {
    const view = document.getElementById("rdaView");
    const next = !view.classList.contains("condition-collapsed");
    setConditionCollapsed(next);
  });
}

bindResultControls();
bindParentControls();
applyParentResultsTuning(new URLSearchParams(window.location.search));

function renderSummary() {
  // R-064: 신뢰성 항목·FT Temp 필터가 바뀌면 유형별 샘플 집합도 달라진다. 여기서 버린다
  // (필터 바의 모든 핸들러가 renderSummary 를 거친다).
  invalidateTypeFilter();
  renderShiftGateNote();   // R-035: 기준 바·노트가 결과 패널로 올라왔다 — 요약을 그릴 때도 갱신한다.
  renderAnalysisFilterBar();
  renderGraphFilterBar();
  updateGraphPanels();
  ensureSelectedItemVisibleForActiveTab();
  renderItemSelect();
  renderResultTable();
  renderOverTable();
  renderFlagAlphaLabel();
  renderSummaryStrip();
}
function failSelectCount() {
  // "항목 List" 탭이므로 배지는 항목 수 기준으로 맞춘다(Pass 쪽 요약 스트립의
  // "이상 데이터 식별" 카드와 동일 단위). 상세(샘플) 건수는 참고용으로 병기한다.
  const payload = modePayloads.fail;
  if (!payload) return null;
  let itemCount = Array.isArray(payload.selected_summary) ? payload.selected_summary.length : null;
  let detailCount = payload.select_count;
  if (failGateOn(payload)) {
    // R-032: 화면이 접은 만큼 배지도 같이 줄인다(R-027 과 같은 원칙 — 화면은 한 기준으로 말한다).
    const entries = Object.values(failGateInfo(payload)?.items || {});
    itemCount = entries.filter(x => (x.kept || []).length).length;
    detailCount = entries.reduce((sum, x) => sum + (x.kept || []).length, 0);
  }
  return {
    items: Number.isFinite(itemCount) ? itemCount : null,
    details: Number.isFinite(detailCount) ? detailCount : null,
  };
}
function passSelectCount() {
  // R-027: 지금까지 항목 수만 셌다. 이상 샘플이 몇 건인지가 화면 어디에도 없어서 함께 낸다.
  // 샘플 수는 sum(selected_summary[].qty) 로 구한다 — 서버 payload 변경 없이 SELECT 상세
  // 쌍 수와 정확히 일치함을 실측 확인(138항목 / 158샘플). R-026 기준 탭 상태도 함께 반영된다.
  const payload = modePayloads.pass;
  if (!payload) return null;
  const totals = gateTotals(payload);
  const fallback = payload?.summary_counts?.select;
  if (!(payload.selected_summary || []).length && Number.isFinite(fallback)) {
    return { items: fallback, samples: null };
  }
  return { items: totals.items, samples: totals.samples };
}
function formatItemsSamples(counts) {
  if (!counts) return null;
  if (!Number.isFinite(counts.samples)) return `${counts.items}`;
  return `${counts.items} 항목 / ${counts.samples} 샘플`;
}
function overSampleItemCount(payload = modePayloads.pass) {
  if (!payload) return null;
  const keys = new Set();
  (payload.over_sigma || []).forEach(row => (row.items || []).forEach(item => { if (item) keys.add(item); }));
  return keys.size;
}
function setTabBadge(btn, value, title) {
  if (!btn) return;
  let badge = btn.querySelector(".tab-count-badge");
  if (value != null) {
    if (!badge) {
      badge = document.createElement("span");
      badge.className = "tab-count-badge";
      btn.appendChild(badge);
    }
    badge.textContent = value;
    if (title) badge.title = title;
  } else if (badge) {
    badge.remove();
  }
}
function renderSummaryStrip() {
  const strip = document.getElementById("summaryStrip");
  /* R-065: 탭 이름 옆 숫자를 뺀다. 바로 아래 배지 카드가 같은 값을 더 크게 보여주고
     있어 군더더기였고, 둘의 단위가 달라(탭=항목 수 / 배지=유닛 수) 오히려 헷갈렸다.
     옛 창이나 되돌린 상태에서 배지가 남아 있을 수 있으므로 있으면 지운다. */
  document.querySelectorAll("#resultModeBar .fail-count-badge, #resultModeBar .tab-count-badge")
    .forEach(badge => badge.remove());
  if (!strip) return;
  strip.innerHTML = "";
  /* R-038: 배지를 유닛(샘플) 기준 3장으로 통일한다 — 총 / Select / No Select.
     라벨이 위, 숫자가 아래다. 분모가 탭마다 다른 이유:
       Fail 탭        총 샘플 수      = 그 시험에 투입된 총 수량
       Abnormal Pass  총 샘플 수      = 그중 양품 수 (이상 이동 판정은 양품만 본다)
     Eden 님 확인 2026-09-05. Select 는 기준 탭(게이트) 적용 후 고유 유닛 수라,
     "총 - Select = No Select" 가 항상 맞아떨어진다. */
  const isFailMode = analysisMode === "fail";
  const totals = unitTotalsFor(analysisFilters.reliability_item || "");
  if (!totals) {
    // 옛 캐시 등 unit_counts 가 없는 payload — 조용히 0을 그리지 말고 이유를 말한다.
    const warn = document.createElement("div");
    warn.className = "summary-card summary-card-warn";
    warn.textContent = "이 결과에는 샘플 수 정보가 없습니다 — 다시 분석하세요 (옛 캐시)";
    strip.appendChild(warn);
    return;
  }
  /* R-041: 카드 3장 — 모집단 / 벤치 검토 필요 / Marginal.
     모집단은 Fail 탭이면 시험 진행 총수, Abnormal Pass 탭이면 그중 양품 수(Eden 님 확인) —
     칩 분모와 같은 숫자라 "칩 합계 = 배지" 가 성립한다.
     배지는 기준 탭에 반응하지 않는다. Marginal 수 자체가 알고 싶은 값이라, 기준 탭을 따라
     움직이면 그 수가 화면에서 사라진다. 대신 칩이 기준 탭을 따라간다. */
  const baseUnits = isFailMode ? (totals.total || 0) : (totals.pass || 0);
  const keptUnits = selectUnitCountWithGate(analysis, true);
  const allUnits = selectUnitCountWithGate(analysis, false);
  /* R-053: 카드 구성 (Eden 님 확정 2026-09-13)
       Fail 탭          총 진행 → 유형별 → Tail (Marginal) → 벤치 검토 필요
       Abnormal Pass    Pass 진행 → 유형별 → 벤치 검토 필요   (Marginal 카드 없음)
     유형별 카드는 유닛 수이고, 한 유닛은 가장 심한 유형 하나에만 들어간다(서버 집계).
     Fail 탭의 Tail 묶음은 정의상 Marginal 과 같은 수라 한 장으로 합쳐 표기한다.
     R-041 대로 배지는 기준 탭(Marginal 제외 / 전체)에 반응하지 않는다. */
  const marginalType = failMarginalType();
  const excludedTypes = failExcludedTypes();
  const typeCounts = unitTypeCounts();
  const cards = [
    { label: isFailMode ? "총 진행" : "Pass 진행", value: baseUnits,
      title: isFailMode
        ? "이 시험에 투입된 샘플 수 (선택한 FT Temp 파일 기준)"
        : "그중 양품 샘플 수 — 이상 산포 판정의 모집단" },
  ];
  unitTypeOrder().forEach(type => {
    if (isFailMode && excludedTypes.includes(type)) return;   // 아래 제외 카드로 뺀다
    cards.push({
      label: type, value: typeCounts[type] || 0, type,
      title: isFailMode
        ? `Fail Type 이 ${type} 인 샘플 수 (한 샘플은 가장 심한 유형 하나에만 들어갑니다)`
        : `판정축이 ${type} 인 샘플 수 (한 샘플은 가장 심한 유형 하나에만 들어갑니다)`,
    });
  });
  if (isFailMode) {
    /* 접힌 이유가 둘이면 카드도 둘로 나눈다 — 한 장에 합치면 "꼬리라서 뺀 것" 과
       "재시험에서 살아나서 뺀 것" 이 섞여 숫자의 뜻을 잃는다. */
    const folded = Math.max(allUnits - keptUnits, 0);
    const TITLES = {
      Tail: "규격은 벗어났지만 이동량이 집단의 일반적 범위 안인 샘플 — 벤치 검토에서 접히는 분",
      Unstable: "FT 에서 Fail 났지만 재시험에서 최종 Pass 한 샘플 — 최종 양품이라 벤치 대상이 아니다",
    };
    if (excludedTypes.length <= 1) {
      cards.push({ label: `${marginalType} (Marginal)`, value: folded, type: marginalType,
        title: TITLES[marginalType] || "벤치 검토에서 접히는 분" });
    } else {
      excludedTypes.forEach(type => {
        cards.push({
          label: type === marginalType ? `${type} (Marginal)` : type,
          value: typeCounts[type] || 0, type,
          title: TITLES[type] || "벤치 검토에서 접히는 분",
        });
      });
    }
  }
  cards.push({ label: "벤치 검토 필요", value: keptUnits, cls: "flag", pick: TYPE_FILTER_KEPT,
    title: isFailMode
      ? `Fail 샘플 중 Marginal(${marginalType})을 뺀 수 — 벤치(FA) 대상`
      : "이상 산포 샘플 중 스펙 대비 이동이 미미한 건을 뺀 수" });

  /* R-064: 유형 카드는 그 유형의 pick 값을 단다. 첫 카드(총 진행/Pass 진행)는 "" 라
     누르면 해제된다. 유형별 카드는 label 이 곧 유형명이다. */
  cards.forEach(card => {
    if (card.pick === undefined) card.pick = card.type !== undefined ? card.type : "";
  });
  strip.classList.toggle("filtered", typeFilterOn());

  cards.forEach(card => {
    const div = document.createElement("div");
    div.className = `summary-card${card.cls ? " summary-card-" + card.cls : ""}`;
    if (card.title) div.title = card.title;
    // 첫 카드(해제)는 필터가 걸려 있을 때만 누를 의미가 있다.
    const usable = card.pick !== "" || typeFilterOn();
    if (usable) {
      div.classList.add("pickable");
      div.classList.toggle("picked", typeFilter === card.pick && card.pick !== "");
      div.title = (card.title ? card.title + " — " : "")
        + (card.pick === "" ? "눌러서 필터 해제"
           : typeFilter === card.pick ? "다시 누르면 해제" : "눌러서 이 유형만 보기");
      div.onclick = () => applyTypeFilter(card.pick);
    }
    const labelEl = document.createElement("div");
    labelEl.className = "summary-card-label";
    labelEl.textContent = card.label;
    const valueEl = document.createElement("div");
    valueEl.className = "summary-card-value";
    valueEl.textContent = `${card.value}`;
    div.appendChild(labelEl);
    div.appendChild(valueEl);
    strip.appendChild(div);
  });
  // R-059: 배지 오른쪽의 "판정 기준 …" 문구는 Eden 님 지시로 뺐다 (두 탭 모두).
}
function renderFlagAlphaLabel() {
  // §S7: 판정 임계가 항목별 Grubbs(alpha 기반)로 바뀐 뒤, 패널 제목에 박혀 있던
  // 고정 "> 3" 문구가 실제 판정과 어긋나 보이는 걸 막기 위해 현재 alpha 를 표시한다.
  // 값 자체는 payload 의 flag_mode/flag_alpha 를 그대로 읽기만 한다(재계산 없음).
  const el = document.getElementById("flagAlphaLabel");
  if (!el) return;
  if (!analysis) { el.textContent = ""; return; }
  if (analysis.flag_mode === "fixed") {
    el.textContent = `(fixed limit=${analysis.flag_limit ?? 3})`;
  } else {
    const alpha = Number(analysis.flag_alpha);
    el.textContent = Number.isFinite(alpha) ? `(alpha=${alpha}, 항목별 n 기준 Grubbs 임계)` : "";
  }
}
async function copyCanvasToClipboard(canvasId, button) {
  const canvas = document.getElementById(canvasId);
  if (!canvas) return;
  if (!navigator.clipboard || !window.ClipboardItem) {
    alert("Clipboard image copy is not supported in this browser.");
    return;
  }
  const copyCanvas = document.createElement("canvas");
  const includeTestItem = canvasId === "cdfCanvas";
  const ratio = chartPixelRatio();
  const headerHeight = includeTestItem ? Math.max(44, Math.round(44 * ratio)) : 0;
  copyCanvas.width = canvas.width;
  copyCanvas.height = canvas.height + headerHeight;
  const ctx = copyCanvas.getContext("2d");
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, copyCanvas.width, copyCanvas.height);
  if (includeTestItem) {
    const itemText = document.getElementById("itemSelect")?.selectedOptions?.[0]?.textContent || selectedItem || "";
    ctx.fillStyle = "#17212b";
    ctx.font = `${Math.round(14 * ratio)}px Segoe UI, Arial, sans-serif`;
    ctx.textBaseline = "middle";
    ctx.fillText(`Test Item: ${itemText}`, Math.round(18 * ratio), Math.round(headerHeight / 2));
  }
  ctx.drawImage(canvas, 0, headerHeight);
  const blob = await new Promise(resolve => copyCanvas.toBlob(resolve, "image/png"));
  if (!blob) {
    alert("Chart copy failed.");
    return;
  }
  await navigator.clipboard.write([new ClipboardItem({ "image/png": blob })]);
  const oldText = button.textContent;
  button.textContent = "Copied";
  setTimeout(() => { button.textContent = oldText; }, 1200);
}
async function refreshSelectedItem() {
  try {
    renderGraphFilterBar();
    renderItemSelect();
    renderResultTable();
    renderOverTable();
    const itemSelect = document.getElementById("itemSelect");
    if (itemSelect) itemSelect.value = selectedItem;

    // 상세 표를 미리 그리지 않는다.
    // 예전에는 데이터가 오기 전에 한 번 그려서 헤더 + "Loading..." 한 줄로 표가
    // 접혔다가, 로드가 끝나면 다시 펼쳐졌다. 그 사이 패널 높이가 요동쳐서
    // 항목을 처음 고를 때마다 깜빡이는 것처럼 보였다(실측 173 → 70 → 173px).
    //   - 이미 캐시에 있으면 즉시 그린다 (서버 왕복이 없어 깜빡일 일이 없다)
    //   - 표가 아직 비어 있으면 그려준다 (접힐 내용이 없으므로 안전하고,
    //     첫 분석 직후 빈 패널만 보이는 것을 막는다)
    //   - 그 외에는 직전 내용을 그대로 두고 제목 옆에만 로딩 표시를 띄운다
    const detailCached = !!itemCache[selectedItem];
    const detailHasRows = !!document.querySelector("#detailTable tbody tr");
    if (detailCached || !detailHasRows) renderDetailTable();
    else setDetailLoading(true);

    try {
      await loadItem(selectedItem);
      await loadRelatedGraphItems();
      await ensureDieCoords();                 // R-056
    } finally {
      setDetailLoading(false);
    }
    renderDetailTable();
    renderGraphExcludeNote();
    drawCharts();
    if (analysis) setStatus("Done");
  } catch (err) {
    /* R-075: 전부 Pass 인(= 이 탭에 볼 행이 없는) 시험 항목을 누르면, 띄울 항목이
       없어 /item 이 실패하고 팝업이 떴다. 결과가 없는 것은 오류가 아니므로 조용히
       빈 화면으로 둔다. 진짜 실패(볼 행이 있는데 못 읽은 경우)만 팝업을 띄운다. */
    if (!filteredResultRows().length) {
      selectedItem = "";
      setDetailLoading(false);
      renderDetailTable();
      renderGraphExcludeNote();
      drawCharts();
      if (analysis) setStatus("Done");
      return;
    }
    setStatus("Failed");
    alert(err.message);
  }
}
function renderItemSelect() {
  const sel = document.getElementById("itemSelect");
  sel.innerHTML = "";
  const rows = graphItemRows();             // R-054 검색 + R-067 전체 항목
  if (!rows.length && graphItemQuery) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "일치하는 항목 없음";
    opt.disabled = true;
    sel.appendChild(opt);
    sel.value = "";
    renderItemSearchCount();
    return;
  }
  rows.forEach(r => {
    const opt = document.createElement("option");
    opt.value = itemKey(r);
    opt.textContent = itemOptionText(r);
    sel.appendChild(opt);
  });
  sel.value = selectedItem;
  renderItemSearchCount();
}
function numericValues(values) {
  // §S5: finiteNumber() 와 동일한 이유 -- Number(null)===0 이라 null 을 그냥 Number() 에
  // 넣으면 유효한 0 처럼 필터를 통과해버린다.
  return (values || []).map(finiteNumber).filter(value => value !== null);
}
function gateQty(row, payload = analysis) {
  // R-038: Q'ty 도 기준 탭을 따른다. 게이트가 꺼져 있거나 이 항목의 게이트 정보가
  // 없으면 서버 값(row.qty)을 그대로 쓴다.
  if (!gateOnFor(payload)) return null;
  const kept = gateKeptSamples(itemKey(row), payload);
  return kept === null ? null : kept.length;
}
/* R-064 보완(3차): 한 항목에 유형이 섞여 있을 수 있다 — 실측(HAST 96hrs Room)에서
   158개 항목 중 16개가 그랬다(예: BUCK_7V_4p6V_1mA = Excessive 3 / Separated 1).
   표의 Fail Type 열은 항목의 "가장 심한 유형"(worst_fail_type)이라, Separated 를
   눌러도 그 칸이 Excessive 로 찍혔다. 유형을 고른 동안에는 그 유형 기준으로 읽는다.
   Q'ty 도 같이 따라가야 "Separated 인데 4대" 같은 모순이 안 생긴다 (R-038 의
   gateQty 가 이미 같은 방식으로 Q'ty 를 게이트에 맞춘다). 배지 숫자는 그대로다. */
function typeFilterUnitCount(row) {
  const pairs = typeFilterPairSet();
  if (!pairs) return null;
  const key = itemKey(row);
  let n = 0;
  pairs.forEach(pair => { if (pair.slice(0, pair.indexOf("\u0000")) === key) n += 1; });
  return n;
}
function summaryCellValue(row, key, payload = analysis) {
  const data = (payload?.items || itemCache)[itemKey(row)] || {};
  const typeScoped = typeFilterOn() && payload === analysis && typeFilter !== TYPE_FILTER_KEPT;
  if (key === "fail_type" && typeScoped && itemMatchesTypeFilter(row)) return typeFilter;
  if (key === "qty") {
    if (typeScoped) {
      const scoped = typeFilterUnitCount(row);
      if (scoped !== null) return scoped;
    }
    const kept = gateQty(row, payload);
    return kept === null ? row.qty : kept;
  }
  if (key === "qty_ratio") {
    // §S5: null(정의 불가, n_pass=0)을 Number()로 강제 변환하면 0 이 되어 "0.0%"로
    // 새어나간다 -- null 은 계산 전에 걸러 N/A(fmtCell)로 떨어지게 한다.
    if (row.qty_ratio === null || row.qty_ratio === undefined) return null;
    let ratio = Number(row.qty_ratio);
    // R-038: Q'ty 가 게이트로 줄면 비율도 같은 분모(n_pass)로 다시 낸다.
    const kept = gateQty(row, payload);
    if (kept !== null && Number(row.qty) > 0) ratio = ratio * (kept / Number(row.qty));
    return Number.isFinite(ratio) ? `${(ratio * 100).toFixed(1)}%` : "";
  }
  if (key === "diff_mean") {
    if (row.diff_mean === null || row.diff_mean === undefined) return null;
    const ratio = Number(row.diff_mean);
    return Number.isFinite(ratio) ? `${(ratio * 100).toFixed(2)}%` : "";
  }
  // Fail 행에는 reason 이 없다 -- 같은 성격의 fail_type(이탈 유형)으로 대체한다.
  if (key === "reason") return row.reason || row.fail_type || "";
  if (key === "unit") return row.unit || data.unit || "";
  if (key === "lower_limit") return row.lower_limit ?? data.lower_limit;
  if (key === "upper_limit") return row.upper_limit ?? data.upper_limit;
  return row[key];
}
function compareSummaryValues(a, b, col, payload = analysis) {
  return compareValues({ [col]: summaryCellValue(a, col, payload) }, { [col]: summaryCellValue(b, col, payload) }, col);
}
function sortedResults() {
  const rows = [...(analysis.selected_summary || [])].filter(rowMatchesAnalysisFilters);
  if (sortState.column) {
    rows.sort((a, b) => compareSummaryValues(a, b, sortState.column) * (sortState.reverse ? -1 : 1));
  }
  return rows;
}
function sortedPayloadSummaryRows(payload) {
  /* R-064 보완(3차): 화면의 항목 기준 표는 selected_summary 로 그린다.
     R-064 1차에서 유형 필터를 filteredResultRows() 에만 얹었는데 그쪽은 드롭박스와
     그래프가 쓰는 목록이라, **표 자체는 배지를 눌러도 전혀 걸러지지 않고 있었다**
     (실측: Separated 를 눌러도 Excessive 항목이 그대로 남음). 여기에도 건다.
     다른 모드 payload(결과 새 창의 Fail/Pass 목록)에는 걸지 않는다 — 필터 상태는
     지금 보고 있는 분석에 매인 것이라 남의 목록에 적용하면 엉뚱하게 걸린다. */
  const applyTypeFilter = typeFilterOn() && payload === analysis;
  const rows = [...(payload?.selected_summary || [])]
    .filter(row => rowMatchesPayloadFilters(row, payload))
    // R-026: SELECT 샘플이 모두 게이트에 걸린 항목만 뺀다. 하나라도 남으면 목록에 둔다.
    .filter(row => !(shiftGateOn(payload) && itemFoldedByGate(itemKey(row), payload)))
    // R-032: fail 상세가 전부 Marginal 인 항목을 뺀다. 같은 규칙(하나라도 남으면 유지).
    .filter(row => !(failGateOn(payload) && failItemFolded(itemKey(row), payload)))
    .filter(row => !applyTypeFilter || itemMatchesTypeFilter(row));
  if (sortState.column) {
    rows.sort((a, b) => compareSummaryValues(a, b, sortState.column, payload) * (sortState.reverse ? -1 : 1));
  }
  return rows;
}
/* R-049 후속: 상세 표에는 "행에 없는 열" 이 있다 — Fail Type / Reason 은 fail_type 이
   없을 때 Mea_S·Diff_S 로 그 자리에서 만들고, Exclude / Need Bench? 는 화면 상태다.
   compareValues 는 row[col] 을 그대로 읽으므로 이런 열은 모든 행이 undefined 로 보여
   정렬이 아예 안 먹었다(2열 Fail Type 이 대표적). 표에 찍히는 값으로 비교한다.
   Delta 는 예외 — 표시는 % 지만 정렬은 원값 기준을 유지한다 (R-020). */
function detailSortValue(row, col, forItem = selectedItem) {
  if (col === "spec_out_type") return detailSpecOutType(row, forItem);
  if (col === "result") return detailResultLabel(row);
  if (col === "unit") return detailCellValue(row, "unit", forItem);
  if (col === "post_t1" || col === "post_t2" || col === "post_t3") return detailReadoutValue(row, col);
  if (col === "graph_exclude") return isGraphExcluded(row) ? 1 : 0;
  if (col === "need_bench") return needBenchState[needBenchKey(row)] ? 1 : 0;
  return row[col];
}
function compareDetailValues(a, b, col, aItem = selectedItem, bItem = selectedItem) {
  return compareValues({ [col]: detailSortValue(a, col, aItem) },
                       { [col]: detailSortValue(b, col, bItem) }, col);
}
function sortedDetails(details) {
  const mode = analysis?.analysis_mode || analysisMode;
  let rows = mode === "fail" ? details.filter(d => d.fail_type) : details.filter(d => d.result === "SELECT");
  if (failGateOn()) {
    // 행마다 fail_type 이 있으므로 서버 집계 없이 바로 거른다. (R-032)
    const marginal = failMarginalType();
    rows = rows.filter(row => row.fail_type !== marginal);
  }
  if (shiftGateOn()) {
    // LL/UL 은 항목 payload 에, 평균·임계값은 결과 행에 있다 (pass 모드 상세 행에는 없다).
    const itemData = itemCache[selectedItem];
    const resultRow = selectedResultRow() || {};
    rows = rows.filter(row => !detailRowFolded(row, itemData, resultRow));
  }
  // R-064 보완(2차): 배지 유형은 "이 항목에서의 유형" 으로 본다.
  // 유닛 대표 유형으로 거르면 같은 유닛의 다른 항목 판정이 끼어든다.
  if (typeFilterOn()) rows = rows.filter(row => pairMatchesTypeFilter(selectedItem, row.sample));
  // R-066: Samples 탭에서 Fail Item 을 눌러 고른 샘플이 있으면 그 행만 남긴다.
  const focus = graphSampleFocus();
  if (focus !== null) rows = rows.filter(row => String(row.sample) === String(focus));
  if (detailSortState.column) {
    rows.sort((a, b) => compareDetailValues(a, b, detailSortState.column) * (detailSortState.reverse ? -1 : 1));
  }
  return rows;
}
async function loadItemForPayload(payload, item, mode = "") {
  if (!payload || !item) return null;
  payload.items = payload.items || {};
  if (payload.items[item]) return payload.items[item];
  const resultMode = mode || payload.analysis_mode || analysisMode;
  const requestKey = `${resultMode}:${item}`;
  if (pendingItemLoads[requestKey]) return pendingItemLoads[requestKey];
  setStatus("Loading item...");
  pendingItemLoads[requestKey] = (async () => {
    const fetchItem = async requestedMode => {
      const params = new URLSearchParams({ name: item, mode: requestedMode });
      const res = await fetch(`/item?${params.toString()}`);
      const body = await res.json();
      return { ok: res.ok && !body.error, body };
    };
    let attempt = await fetchItem(resultMode);
    if (!attempt.ok && resultMode === "fail") {
      /* R-067: 드롭다운이 전체 시험 항목을 담으면서, Fail 판정이 하나도 없는 항목도
         고를 수 있게 됐다. Fail 분석의 app 은 Fail 유닛이 가진 항목만 들고 있어
         "Unknown Test Item." 이 난다. 그런 항목은 Fail 표본이 0 이라 분포가 Pass
         모집단과 같으므로 pass 쪽 결과를 그대로 쓴다 (마커는 그릴 것이 없다). */
      const retry = await fetchItem("pass");
      if (retry.ok) attempt = retry;
    }
    if (!attempt.ok) throw new Error(attempt.body.error || "Item load failed");
    const data = attempt.body;
    payload.items[item] = data;
    if (payload === analysis || resultMode === (analysis?.analysis_mode || analysisMode)) {
      itemCache[item] = data;
    }
    return data;
  })();
  try {
    return await pendingItemLoads[requestKey];
  } finally {
    delete pendingItemLoads[requestKey];
  }
}
async function loadItem(item) {
  if (!analysis || !item || itemCache[item]) return;
  await loadItemForPayload(analysis, item, analysis.analysis_mode || analysisMode);
}
function relatedGraphItemKeys(payload = analysis) {
  if (!payload || !selectedItem) return [];
  const baseRow = selectedResultRow() || {};
  const baseData = itemCache[selectedItem] || payload.items?.[selectedItem] || {};
  const targetItem = baseData.item || baseRow.item || "";
  const targetReliability = baseData.reliability_item || baseRow.reliability_item || "";
  const keys = new Set([selectedItem]);
  (payload.selected_summary || []).forEach(row => {
    if (targetItem && row.item !== targetItem) return;
    if (targetReliability && row.reliability_item && row.reliability_item !== targetReliability) return;
    if (!graphTempMatches(row.ft_temp)) return;
    const key = itemKey(row);
    if (key) keys.add(key);
  });
  return [...keys];
}
async function loadRelatedGraphItems() {
  if (!analysis || !selectedItem) return;
  const mode = analysis.analysis_mode || analysisMode;
  await Promise.all(relatedGraphItemKeys(analysis).map(item => loadItemForPayload(analysis, item, mode)));
}
function scheduleModeItemLoad(mode, item) {
  const payload = modePayloads[mode];
  if (!payload || !item || payload.items?.[item]) return;
  loadItemForPayload(payload, item, mode).then(() => {
    if (mode === "fail") drawCharts();
  }).catch(() => {});
}
function renderResultTable() {
  // 새 창도 본창과 동일하게 현재 모드(Fail / Abnormal Pass)의 목록을 그린다.
  // 예전에는 새 창이 항상 Fail 목록만 그려서, 같은 분석인데 표 내용이 달랐다.
  const table = document.getElementById("resultTable");
  renderSummaryListTable(table, analysis, analysis?.analysis_mode || analysisMode);
}
function renderFailDataListTable(table) {
  renderSummaryListTable(table, payloadForMode("fail"), "fail");
}
function renderAbnormalPassListTable(table) {
  renderSummaryListTable(table, payloadForMode("pass"), "pass");
}
function renderColumnToggleMenu(resultMode, allCols) {
  const menu = document.getElementById("columnToggleMenu");
  if (!menu) return;
  const defaultCols = resultMode === "fail" ? DEFAULT_VISIBLE_COLUMNS_FAIL : DEFAULT_VISIBLE_COLUMNS_PASS;
  const visible = columnVisibility[resultMode] || new Set(defaultCols);
  menu.innerHTML = "";

  const head = document.createElement("div");
  head.className = "column-menu-head";
  const selectAllItem = document.createElement("label");
  selectAllItem.className = "column-toggle-item";
  const selectAllBox = document.createElement("input");
  selectAllBox.type = "checkbox";
  const updateSelectAllState = () => {
    const total = allCols.length;
    const checkedCount = allCols.filter(([key]) => visible.has(key)).length;
    selectAllBox.checked = total > 0 && checkedCount === total;
    selectAllBox.indeterminate = checkedCount > 0 && checkedCount < total;
  };
  selectAllBox.addEventListener("change", () => {
    if (selectAllBox.checked) allCols.forEach(([key]) => visible.add(key));
    else allCols.forEach(([key]) => visible.delete(key));
    renderResultTable();
    renderOverTable();
  });
  selectAllItem.appendChild(selectAllBox);
  selectAllItem.appendChild(document.createTextNode("전체 선택"));
  head.appendChild(selectAllItem);

  const resetBtn = document.createElement("button");
  resetBtn.type = "button";
  resetBtn.className = "column-menu-reset";
  resetBtn.textContent = "기본값으로";
  resetBtn.addEventListener("click", () => {
    visible.clear();
    defaultCols.forEach(key => visible.add(key));
    renderResultTable();
    renderOverTable();
  });
  head.appendChild(resetBtn);
  menu.appendChild(head);

  const body = document.createElement("div");
  body.className = "column-menu-body";
  allCols.forEach(([key, label]) => {
    const item = document.createElement("label");
    item.className = "column-toggle-item";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = visible.has(key);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) visible.add(key); else visible.delete(key);
      updateSelectAllState();
      renderResultTable();
      renderOverTable();
    });
    item.appendChild(checkbox);
    item.appendChild(document.createTextNode(label));
    body.appendChild(item);
  });
  menu.appendChild(body);
  updateSelectAllState();
}
/* ── R-021: Pre / Post 비교 새 창 ───────────────────────────────
   항목 기준 표에서 뺀 Stdev./Min./Max. 와, 목록에 아예 없던 Pre 쪽 분포를
   한 화면에서 대조한다. 계산은 툴 본체와 같은 ddof=1 표본표준편차다. */
function prePostSeriesStats(values) {
  const nums = [];
  (values || []).forEach(v => { const n = Number(v); if (Number.isFinite(n)) nums.push(n); });
  if (!nums.length) return null;
  const n = nums.length;
  const mean = nums.reduce((a, c) => a + c, 0) / n;
  const sigma = n > 1
    ? Math.sqrt(nums.reduce((a, c) => a + (c - mean) * (c - mean), 0) / (n - 1))
    : null;
  let min = nums[0], max = nums[0];
  for (const v of nums) { if (v < min) min = v; if (v > max) max = v; }
  return { n, mean, sigma, min, max };
}
function prePostEscape(text) {
  return String(text ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}
function prePostCell(value, digits) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
  return digits === undefined ? fmt(value) : Number(value).toFixed(digits);
}
function openPrePostCompareWindow(itemName) {
  const data = itemCache[itemName];
  if (!data) { alert("항목 데이터를 먼저 불러온 뒤 다시 시도하세요."); return; }
  const rows = analysis?.selected_summary || analysis?.results || [];
  const summary = rows.find(r => itemKey(r) === itemName) || {};
  const unit = summary.unit || data.unit || "";
  const ll = summary.lower_limit ?? data.lower_limit;
  const ul = summary.upper_limit ?? data.upper_limit;
  const span = (Number.isFinite(Number(ll)) && Number.isFinite(Number(ul))) ? Number(ul) - Number(ll) : null;

  const series = [];
  const pre = prePostSeriesStats(data.pre_values);
  if (pre) series.push({ label: "Pre", stats: pre, diffMean: null });
  (data.post_readout_values || []).forEach(entry => {
    const stats = prePostSeriesStats(entry?.values);
    if (stats) series.push({ label: entry.label || entry.key, stats, diffMean: entry?.stats?.diff_mean ?? null });
  });
  if (series.length <= (pre ? 1 : 0)) {
    const post = prePostSeriesStats(data.post_values);
    if (post) series.push({ label: "Post", stats: post, diffMean: summary.diff_mean ?? null });
  }

  const distRows = series.map(s => {
    const shift = pre && s.label !== "Pre" ? s.stats.mean - pre.mean : null;
    return `<tr${s.label === "Pre" ? ' class="pre"' : ""}>
      <td class="k">${prePostEscape(s.label)}</td>
      <td>${s.stats.n}</td>
      <td>${prePostCell(s.stats.mean)}</td>
      <td>${prePostCell(s.stats.sigma)}</td>
      <td>${prePostCell(s.stats.min)}</td>
      <td>${prePostCell(s.stats.max)}</td>
      <td>${shift === null ? "—" : (shift > 0 ? "+" : "") + prePostCell(shift)}</td>
      <td>${s.diffMean === null || s.diffMean === undefined ? "—"
            : (Number(s.diffMean) > 0 ? "+" : "") + (Number(s.diffMean) * 100).toFixed(2) + "%"}</td>
    </tr>`;
  }).join("");

  const marginRows = series.map(s => {
    const low = Number.isFinite(Number(ll)) ? s.stats.min - Number(ll) : null;
    const high = Number.isFinite(Number(ul)) ? Number(ul) - s.stats.max : null;
    return `<tr${s.label === "Pre" ? ' class="pre"' : ""}>
      <td class="k">${prePostEscape(s.label)}</td>
      <td>${prePostCell(low)}</td>
      <td>${prePostCell(high)}</td>
      <td>${span && low !== null ? (low / span * 100).toFixed(1) + "%" : "—"}</td>
      <td>${span && high !== null ? (high / span * 100).toFixed(1) + "%" : "—"}</td>
    </tr>`;
  }).join("");

  const cond = document.getElementById("conditionSummaryLine")?.textContent?.trim() || "";
  const mea = Number(data.mea_threshold), diff = Number(data.diff_threshold);
  const html = `<!doctype html><html lang="ko"><head><meta charset="utf-8">
<title>Pre / Post 비교 — ${prePostEscape(itemName)}</title><style>
 body{font:13px "Segoe UI","맑은 고딕",sans-serif;color:#1b2430;margin:0;padding:22px;background:#f7f9fc}
 h1{font-size:19px;margin:0 0 4px}
 .sub{color:#5a6b7b;font-size:12px;margin-bottom:16px}
 .card{background:#fff;border:1px solid #d8e0e8;border-radius:8px;padding:14px 16px;margin-bottom:14px}
 .card h2{font-size:13px;margin:0 0 10px;color:#065a82;letter-spacing:.3px}
 table{border-collapse:collapse;width:100%}
 th,td{border:1px solid #e3e9ef;padding:6px 10px;text-align:right;white-space:nowrap}
 th{background:#1f3864;color:#fff;font-weight:600;text-align:center}
 td.k{text-align:left;font-weight:600;color:#21295c}
 tr.pre td{background:#f3f7fa}
 .spec span{display:inline-block;margin-right:22px}
 .spec b{color:#065a82}
 .foot{color:#5a6b7b;font-size:11.5px;margin-top:2px}
</style></head><body>
<h1>${prePostEscape(itemName)}${summary.test_number ? ` <span style="color:#5a6b7b;font-weight:400">· Test No. ${prePostEscape(summary.test_number)}</span>` : ""}</h1>
<div class="sub">${prePostEscape(cond)}</div>
<div class="card spec"><h2>규격</h2>
  <span>LL <b>${prePostCell(ll)}</b></span><span>UL <b>${prePostCell(ul)}</b></span>
  <span>스펙폭 <b>${prePostCell(span)}</b></span><span>단위 <b>${prePostEscape(unit) || "—"}</b></span></div>
<div class="card"><h2>분포 비교</h2>
  <table><thead><tr><th>구분</th><th>N</th><th>평균</th><th>표준편차</th><th>Min.</th><th>Max.</th><th>Δ 평균</th><th>Δ %</th></tr></thead>
  <tbody>${distRows}</tbody></table>
  <div class="foot">표준편차는 표본표준편차(ddof = 1) — 판정에 쓰이는 σ 와 같은 값입니다. (항목 기준 표의 Stdev. 는 ddof = 0 이라 미세하게 다릅니다 — R-024)</div></div>
<div class="card"><h2>규격 여유</h2>
  <table><thead><tr><th>구분</th><th>하한까지 (Min − LL)</th><th>상한까지 (UL − Max)</th><th>하한 여유 %</th><th>상한 여유 %</th></tr></thead>
  <tbody>${marginRows}</tbody></table>
  <div class="foot">여유 % 는 스펙폭 대비 비율입니다. 값이 음수면 그 방향으로 규격을 벗어난 유닛이 있다는 뜻입니다.</div></div>
<div class="card"><h2>판정 기준</h2>
  <div>Grubbs 검정 · alpha ${prePostEscape(analysis?.flag_alpha ?? 0.01)} · 표본표준편차(ddof = 1)</div>
  <div class="foot">Mea 임계 ${Number.isFinite(mea) ? mea.toFixed(4) : "—"} / Delta 임계 ${Number.isFinite(diff) ? diff.toFixed(4) : "—"} — 임계값은 표본 수 n 에 따라 항목마다 다릅니다.</div></div>
</body></html>`;

  const win = window.open("", "prePostCompareWindow", "width=980,height=760,resizable=yes,scrollbars=yes");
  if (!win) { alert("새 창이 브라우저에서 차단됐습니다."); return; }
  win.document.open(); win.document.write(html); win.document.close(); win.focus();
}
function renderSummaryListTable(table, payload, mode) {
  table.innerHTML = "";
  const thead = table.createTHead();
  const hr = thead.insertRow();
  const resultMode = mode === "fail" ? "fail" : (payload?.analysis_mode || "pass");
  const allCols = resultColumnsForPayload(payload, mode);
  const visible = columnVisibility[resultMode] || new Set(resultMode === "fail" ? DEFAULT_VISIBLE_COLUMNS_FAIL : DEFAULT_VISIBLE_COLUMNS_PASS);
  const cols = allCols.filter(([key]) => visible.has(key));
  renderColumnToggleMenu(resultMode, allCols);
  cols.forEach(([key, label]) => {
    const th = document.createElement("th");
    th.textContent = label + (sortState.column === key ? (sortState.reverse ? " ▼" : " ▲") : "");
    th.onclick = () => {
      if (sortState.column === key) sortState.reverse = !sortState.reverse;
      else sortState = { column: key, reverse: false };
      renderResultTable();
      renderOverTable();
    };
    hr.appendChild(th);
  });
  const tbody = table.createTBody();
  if (!payload) {
    const tr = tbody.insertRow();
    const td = tr.insertCell();
    td.colSpan = Math.max(1, cols.length);
    td.textContent = "No data";
    return;
  }
  sortedPayloadSummaryRows(payload).forEach(r => {
    const tr = tbody.insertRow();
    const key = itemKey(r);
    tr.dataset.rowKey = key;                       // R-048
    if (r.result === "SELECT") tr.classList.add("select-row");
    if (key === selectedItem && analysis?.analysis_mode === payload.analysis_mode) tr.classList.add("active");
    tr.onclick = async () => {
      if (!activatePayloadMode(mode, key)) return;
      selectedItem = key;
      highlightSample = null;
      highlightMode = null;
      detailSampleFocus = null;                    // R-050
      itemSampleFocus = null;                      // R-066
      await refreshSelectedItem();
    };
    // 목록에서 뺀 Stdev./Min./Max. 와 Pre 쪽 분포는 여기서 본다. (R-021)
    tr.title = "더블클릭하면 Pre / Post 비교 표가 새 창으로 열립니다";
    tr.ondblclick = async () => {
      if (!activatePayloadMode(mode, key)) return;
      selectedItem = key;
      await refreshSelectedItem();
      openPrePostCompareWindow(key);
    };
    cols.forEach(([key]) => {
      const td = tr.insertCell();
      td.textContent = fmtCell(summaryCellValue(r, key, payload));
      if (key === "item") td.className = "item";
      if (key === "sample_numbers") td.className = "item";
    });
  });
}
/* R-049: 표시 순서만 바꾼다 — 판정·집계가 쓰는 overSigmaRows() 자체는 건드리지 않는다.
   어느 열로 정렬하든 동점이면 Sample # 순서로 떨어져, 표가 매번 같은 모양이 된다. */
function sortedOverRows() {
  /* R-064 보완(2차): "그 유형 항목을 하나라도 가진 샘플" 로 거르고, Fail Items 열도
     그 유형 항목만 남긴다. 유닛 대표 유형으로 거르면 Tail 항목을 가진 Excessive 유닛이
     Tail 배지에서 통째로 사라졌다(실측 9행 -> 4행). */
  const rows = typeFilterOn()
    ? overSigmaRows().reduce((out, row) => {
        const kept = (row.items || []).filter(item => item && pairMatchesTypeFilter(item, row.sample));
        if (kept.length) out.push(Object.assign({}, row, { items: kept }));
        return out;
      }, [])
    : overSigmaRows().slice();
  const dir = overSortState.reverse ? -1 : 1;
  const itemCount = row => (row.items || []).filter(Boolean).length;
  const firstItem = row => itemDisplayName((row.items || []).filter(Boolean)[0] || "");
  if (overSortState.column === "count") {
    rows.sort((a, b) => (itemCount(a) - itemCount(b)) * dir || compareSamples(a.sample, b.sample));
  } else if (overSortState.column === "items") {
    rows.sort((a, b) => String(firstItem(a)).localeCompare(String(firstItem(b))) * dir
      || compareSamples(a.sample, b.sample));
  } else {
    rows.sort((a, b) => compareSamples(a.sample, b.sample) * dir);
  }
  return rows;
}
function renderOverTable() {
  renderOverSampleTable(document.getElementById("overSampleTable"));
}
function renderOverSampleTable(table) {
  if (!table) return;
  table.innerHTML = "";
  const overRows = sortedOverRows();           // R-049
  const maxItems = Math.max(1, ...overRows.map(r => r.items.length));
  const head = table.createTHead().insertRow();
  // 탭에 따라 목록의 성격이 다르다 — Fail 탭은 규격 이탈 항목, Abnormal Pass 탭은 통계 판정 항목.
  const isFailMode = (analysis?.analysis_mode || analysisMode) === "fail";
  const sampleItemsLabel = isFailMode ? "Fail Items" : "Abnormal Shift Items";
  // R-031: 그 샘플이 몇 개 항목에서 걸렸는지. 두 탭 모두에 둔다 — R-014 에서 열 폭을 두 탭에
  // 맞춰놨으므로 한쪽에만 열을 더하면 그 정렬이 깨진다.
  const countLabel = isFailMode ? "Fail 항목 수" : "이상 항목 수";
  // R-049: 앞 세 열은 헤더를 눌러 정렬한다. 이름 없는 나머지 항목 열은 같은 목록이
  // 옆으로 이어진 것뿐이라 정렬 기준이 되지 않는다.
  const headSpec = [["sample", "Sample #"], ["count", countLabel], ["items", sampleItemsLabel]]
    .concat(Array.from({ length: Math.max(0, maxItems - 1) }, () => [null, ""]));
  headSpec.forEach(([sortKey, label]) => {
    const th = document.createElement("th");
    th.textContent = label + (sortKey && overSortState.column === sortKey
      ? (overSortState.reverse ? " ▼" : " ▲") : "");
    if (sortKey) {
      th.onclick = () => {
        if (overSortState.column === sortKey) overSortState.reverse = !overSortState.reverse;
        else overSortState = { column: sortKey, reverse: false };
        renderOverTable();
      };
    }
    head.appendChild(th);
  });
  const body = table.createTBody();
  overRows.forEach(row => {
    const tr = body.insertRow();
    tr.dataset.rowKey = String(row.sample);     // R-048
    const sampleCell = tr.insertCell();
    sampleCell.textContent = row.sample;
    // R-050: Sample # 을 누르면 상세 표가 그 샘플이 걸린 항목 목록으로 바뀐다.
    sampleCell.className = "over-sample";
    sampleCell.title = "이 샘플이 걸린 항목을 Test No. / Item 순으로 봅니다";
    sampleCell.classList.toggle("active", String(detailSampleFocus) === String(row.sample));
    sampleCell.onclick = async () => {
      detailSampleFocus = row.sample;
      itemSampleFocus = null;                    // R-066: 항목 한정은 푼다
      highlightSample = row.sample;
      highlightMode = "sample";
      const keys = (row.items || []).filter(Boolean);
      if (keys.length && !keys.includes(selectedItem)) selectedItem = keys[0];
      await ensureSampleDetailItems(keys);
      await refreshSelectedItem();
    };
    const countCell = tr.insertCell();          // R-031
    countCell.textContent = (row.items || []).filter(Boolean).length;
    countCell.className = "over-count";
    for (let i = 0; i < maxItems; i++) {
      const td = tr.insertCell();
      const item = row.items[i] || "";
      const name = itemDisplayName(item);
      td.textContent = name;
      // 열 폭이 고정이라 긴 이름은 잘린다 -- 전체 이름은 툴팁으로 남긴다.
      if (name) td.title = name;
      if (item) {
        td.className = "over-item";
        // R-052: 항목만 비교하면 같은 항목을 가진 다른 샘플 행까지 전부 칠해져서,
        // 내가 누른 셀이 어느 행이었는지 알 수 없었다. 샘플까지 같을 때만 칠한다.
        td.classList.toggle("active",
          item === selectedItem && String(row.sample) === String(highlightSample));
        td.onclick = async () => {
          selectedItem = item;
          highlightSample = row.sample;
          highlightMode = "diff_s";
          detailSampleFocus = null;              // 상세 표는 "항목" 모드로 (R-050)
          itemSampleFocus = row.sample;          // R-066: 단 그 샘플 행만 본다
          document.getElementById("itemSelect").value = item;
          await refreshSelectedItem();
        };
      }
    }
  });
}
function detailResultLabel(row) {
  const mode = analysis?.analysis_mode || analysisMode;
  if (mode === "fail" || row.fail_type) return "Fail";
  if (row.result === "SELECT") return "Pass";
  return row.result || "";
}
function detailSpecOutType(row, forItem = selectedItem) {
  if (row.fail_type) return row.fail_type;
  const meaLimit = flagLimit("mea_s", forItem);
  const diffLimit = flagLimit("diff_s", forItem);
  if (Math.abs(Number(row.mea_s)) > meaLimit && Math.abs(Number(row.diff_s)) > diffLimit) return "Measured + Delta";
  if (Math.abs(Number(row.mea_s)) > meaLimit) return "Measured";
  if (Math.abs(Number(row.diff_s)) > diffLimit) return "Delta";
  return "";
}
function detailReadoutValue(row, key) {
  if (row[key] !== undefined) return row[key];
  return key === "post_t1" ? row.post_value : "";
}
function needBenchKey(row) {
  return [activeAnalysisRunId || "latest", analysis?.analysis_mode || analysisMode, selectedItem, row.sample].join("|");
}
function graphExcludeKey(row) {
  return needBenchKey(row);
}
/** 이 샘플을 그래프에서 뺐는가. row 든 point 든 sample 만 있으면 된다. */
function isGraphExcluded(entry) {
  if (!entry || entry.sample === undefined || entry.sample === null) return false;
  /* R-066: 고른 샘플이 있으면 나머지는 그래프에서 뺀다. 수동 제외와 같은 통로를
     쓰므로 마커·축 범위·CDF 위치가 한 번에 따라온다. 분포 곡선(모집단)은 그대로다 —
     빼는 것은 "같은 항목으로 걸린 다른 샘플의 점" 이다. */
  const focus = graphSampleFocus();
  if (focus !== null && String(entry.sample) !== String(focus)) return true;
  /* R-064 보완(4차): 유형 배지를 고르면 그 유형이 아닌 유닛의 점·마커도 뺀다.
     상세 표는 걸러지는데 그래프에는 그대로 찍혀서, Tail 배지를 고른 화면에
     Excessive 유닛의 점이 남아 축까지 늘려 놓았다(실측: 규격 -10.049~-9.951 인데
     축이 0.79 까지 벌어짐). 축 계산도 이 통로를 쓰므로 한 번에 맞는다. */
  if (typeFilterOn() && selectedItem && !pairMatchesTypeFilter(selectedItem, entry.sample)) return true;
  return !!graphExcludeState[graphExcludeKey(entry)];
}
/** 현재 항목에서 그래프에 안 그리기로 한 샘플 수 */
function graphExcludedCount() {
  const data = itemCache[selectedItem];
  if (!data) return 0;
  // R-066: 샘플 한정은 "제외" 가 아니라 보기 좁히기라 이 수에 넣지 않는다.
  return (data.details || []).filter(row => !!graphExcludeState[graphExcludeKey(row)]).length;
}
function clearGraphExcludes() {
  const data = itemCache[selectedItem];
  (data?.details || []).forEach(row => { delete graphExcludeState[graphExcludeKey(row)]; });
  renderGraphExcludeNote();
  renderDetailTable();
  drawCharts();
}
function renderGraphExcludeNote() {
  const el = document.getElementById("graphExcludeNote");
  if (!el) return;
  const n = graphExcludedCount();
  el.innerHTML = "";
  el.classList.toggle("on", n > 0);
  if (!n) return;
  el.appendChild(document.createTextNode(`그래프 제외 ${n}건`));
  const btn = document.createElement("button");
  btn.type = "button";
  btn.textContent = "되돌리기";
  btn.addEventListener("click", clearGraphExcludes);
  el.appendChild(btn);
}
function detailCellValue(row, key, forItem = selectedItem) {
  const data = itemCache[forItem] || {};
  const summary = summaryRowForItem(forItem) || {};
  if (key === "result") return detailResultLabel(row);
  if (key === "spec_out_type") return detailSpecOutType(row, forItem);
  // 항목 기준 표의 Delta Mean 이 % 라 여기도 % 로 맞춘다 — 같은 diff_ratio 인데
  // 한쪽은 비율 원값이라 표기가 어긋나 있었다. 정렬은 원값 기준 그대로다. (R-020)
  if (key === "diff") {
    if (row.diff === null || row.diff === undefined) return null;
    const ratio = Number(row.diff);
    return Number.isFinite(ratio) ? `${(ratio * 100).toFixed(2)}%` : "";
  }
  if (["post_t1", "post_t2", "post_t3"].includes(key)) return detailReadoutValue(row, key);
  if (key === "unit") return row.unit || summary.unit || data.unit || "";
  return row[key];
}
// 상세 표를 다시 그리지 않고 제목 옆에만 로딩 상태를 보여준다.
// 끄는 것은 곧바로 이어지는 renderDetailTable() 이 문구를 덮어쓰며 처리한다.
function setDetailLoading(on) {
  const meta = document.getElementById("detailPanelMeta");
  if (!meta) return;
  meta.classList.toggle("is-loading", !!on);
  if (on) meta.textContent = `${selectedItemTitleName()} · 불러오는 중…`;
}
/* ── R-050: 샘플 기준 상세 ──────────────────────────────────────
   샘플 기준 표에서 Sample # 을 누르면 선택 항목 상세가 뒤집힌다 —
   지금까지는 "항목 하나 x 샘플들" 이었고, 여기서는 "샘플 하나 x 항목들" 이다.
   1열 Test No. / 2열 Item 이고 나머지 열은 항목 기준 상세와 같다.
   행을 누르면 그 항목이 선택돼 그래프가 따라 바뀌므로, 방향키(R-048)와 합치면
   한 샘플이 걸린 항목들을 순차로 훑을 수 있다. */
function sampleFocusItemKeys() {
  const row = sortedOverRows().find(r => String(r.sample) === String(detailSampleFocus));
  return (row?.items || []).filter(Boolean);
}
async function ensureSampleDetailItems(keys) {
  // 항목 상세는 항목마다 따로 받는다 — 아직 없는 것만 모아 한 번에 받는다.
  const missing = (keys || []).filter(key => key && !itemCache[key]);
  if (!missing.length) return;
  await Promise.all(missing.map(key => loadItem(key).catch(() => null)));
}
function sampleDetailEntries() {
  const focus = detailSampleFocus;
  return sampleFocusItemKeys().map(key => {
    const data = itemCache[key] || {};
    const summary = summaryRowForItem(key) || {};
    const det = (data.details || []).find(d => String(d.sample) === String(focus)) || {};
    return Object.assign({}, det, {
      __key: key,
      test_number: summary.test_number ?? data.test_number ?? "",
      item: itemDisplayName(key),
      unit: det.unit || summary.unit || data.unit || ""
    });
  });
}
function sampleDetailColumns(entries) {
  const specOutHeader = (analysis?.analysis_mode || analysisMode) === "fail" ? "Fail Type" : "Reason";
  const visible = ensureDetailColumnVisibility();
  const hasReadout = key => entries.some(e => {
    const v = detailReadoutValue(e, key);
    return v !== undefined && v !== null && v !== "";
  });
  // Exclude / Need Bench? 는 (항목, 샘플) 짝에 붙는 상태라, 항목이 행마다 바뀌는
  // 이 표에서는 어느 항목의 상태인지가 흐려진다 — 항목 기준 상세에서만 쓴다.
  const rest = [
    ["spec_out_type", specOutHeader], ["pre_value", "Pre"],
    ["post_t1", postReadoutHeader(1)], ["post_t2", postReadoutHeader(2)], ["post_t3", postReadoutHeader(3)],
    ["unit", "Unit"], ["mea_s", "Z-Score (Value)"], ["diff", "Delta"],
    ["diff_s", "Z-Score (Delta)"]
  ].filter(([key]) => visible.has(key))
   .filter(([key]) => !key.startsWith("post_t") || hasReadout(key));
  return [["test_number", "Test No."], ["item", "Item"]].concat(rest);
}
function renderSampleDetailTable() {
  const entries = sampleDetailEntries();
  const metaNode = document.getElementById("detailPanelMeta");
  if (metaNode) metaNode.textContent = `Sample ${detailSampleFocus} · 항목 ${entries.length}건`;
  const table = document.getElementById("detailTable");
  table.innerHTML = "";
  const cols = sampleDetailColumns(entries);
  const widths = detailColumnWidths(cols);
  renderDetailColumnToggleMenu();
  const head = table.createTHead().insertRow();
  cols.forEach(([key, label], index) => {
    const th = document.createElement("th");
    th.style.width = `${widths[index].toFixed(3)}%`;
    th.textContent = label + (detailSortState.column === key ? (detailSortState.reverse ? " ▼" : " ▲") : "");
    th.onclick = () => {                                   // R-049
      if (detailSortState.column === key) detailSortState.reverse = !detailSortState.reverse;
      else detailSortState = { column: key, reverse: false };
      renderDetailTable();
    };
    head.appendChild(th);
  });
  const body = table.createTBody();
  const rows = [...entries];
  if (detailSortState.column) {
    rows.sort((a, b) => compareDetailValues(a, b, detailSortState.column, a.__key, b.__key)
      * (detailSortState.reverse ? -1 : 1));
  }
  if (!rows.length) {
    const tr = body.insertRow();
    const td = tr.insertCell();
    td.colSpan = cols.length;
    td.textContent = "이 샘플에 표시할 항목이 없습니다.";
    return;
  }
  rows.forEach(entry => {
    const tr = body.insertRow();
    tr.dataset.rowKey = entry.__key;                       // R-048
    if (entry.__key === selectedItem) tr.classList.add("active");
    tr.onclick = async () => {
      selectedItem = entry.__key;
      highlightSample = detailSampleFocus;
      highlightMode = "sample";
      await refreshSelectedItem();
    };
    cols.forEach(([key]) => {
      const td = tr.insertCell();
      td.textContent = fmtCell(detailCellValue(entry, key, entry.__key));
      // R-051: Test No. / Item 도 나머지 열과 같은 가운데 정렬·보통 굵기로 둔다.
      // (td.item 클래스가 왼쪽 정렬 + font-weight 600 이라 이 표만 튀어 보였다)
      if ((key === "mea_s" || key === "diff_s")
          && Math.abs(Number(entry[key])) > flagLimit(key, entry.__key)) {
        td.classList.add("sigma-fail");
      }
    });
  });
}
function renderDetailTable() {
  renderShiftGateNote();   // R-026
  // R-050: 샘플 기준에서 Sample # 을 누른 상태면 "그 샘플의 항목 목록" 을 그린다.
  if (detailSampleFocus !== null && resultViewMode === "sample") {
    renderSampleDetailTable();
    return;
  }
  const metaNode = document.getElementById("detailPanelMeta");
  if (metaNode) {
    // R-028: 지금까지 이 자리의 "N건" 은 표에 보이는 행 수가 아니라 항목의 전체 샘플 수였다.
    // 표에는 SELECT 된 행만 나오므로 둘이 크게 어긋난다(표 1행인데 "287건"). 보이는 행 수를
    // 앞에 두고 판정 모집단은 괄호로 병기한다.
    const item = itemCache[selectedItem];
    const allRows = item?.details || [];
    const shown = item ? sortedDetails(allRows).length : 0;
    const suffix = (allRows.length && allRows.length !== shown) ? ` (전체 ${allRows.length})` : "";
    metaNode.textContent = selectedItem ? `${selectedItemTitleName()} · ${shown}건${suffix}` : "";
  }
  const table = document.getElementById("detailTable");
  table.innerHTML = "";
  const head = table.createTHead().insertRow();
  const cols = visibleDetailColumns();
  const widths = detailColumnWidths(cols);
  renderDetailColumnToggleMenu();
  cols.forEach(([key, label], index) => {
    const th = document.createElement("th");
    th.style.width = `${widths[index].toFixed(3)}%`;
    th.textContent = label + (detailSortState.column === key ? (detailSortState.reverse ? " ▼" : " ▲") : "");
    th.onclick = () => {
      if (detailSortState.column === key) detailSortState.reverse = !detailSortState.reverse;
      else detailSortState = { column: key, reverse: false };
      renderDetailTable();
    };
    head.appendChild(th);
  });
  const body = table.createTBody();
  const item = itemCache[selectedItem];
  if (!item) {
    const tr = body.insertRow();
    const td = tr.insertCell();
    td.colSpan = cols.length;
    td.textContent = selectedItem ? "Loading..." : "";
    return;
  }
  sortedDetails(item.details).forEach(d => {
    const tr = body.insertRow();
    tr.dataset.rowKey = String(d.sample);        // R-048
    if (String(d.sample) === String(highlightSample)) tr.classList.add("active");
    cols.forEach(([key]) => {
      const td = tr.insertCell();
      if (key === "graph_exclude") {
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = isGraphExcluded(d);
        checkbox.title = "체크하면 이 샘플을 그래프에서 뺍니다 (판정·표의 숫자는 그대로)";
        checkbox.addEventListener("change", event => {
          event.stopPropagation();
          if (checkbox.checked) graphExcludeState[graphExcludeKey(d)] = true;
          else delete graphExcludeState[graphExcludeKey(d)];
          // 그래프에서 뺀 샘플이 하이라이트 중이면 하이라이트도 같이 푼다 — 안 그러면
          // 점과 Shift 화살표만 남아 좁혀진 축 밖으로 뻗는다. (R-016 후속)
          if (checkbox.checked && String(highlightSample) === String(d.sample)) {
            highlightSample = null;
            highlightMode = null;
          }
          renderGraphExcludeNote();
          renderDetailTable();
          drawCharts();
        });
        td.appendChild(checkbox);
        return;
      }
      if (key === "need_bench") {
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = !!needBenchState[needBenchKey(d)];
        checkbox.addEventListener("change", event => {
          event.stopPropagation();
          needBenchState[needBenchKey(d)] = checkbox.checked;
        });
        td.appendChild(checkbox);
        return;
      }
      td.textContent = fmtCell(detailCellValue(d, key));
      if (key === "sample") {
        if (isGraphExcluded(d)) {
          // 그래프에서 뺀 샘플은 하이라이트 대상이 아니다 — 눌러도 안 된다는 걸 눈으로 알린다.
          td.classList.add("sample-excluded");
          td.title = "그래프에서 제외된 샘플입니다 (Exclude 를 풀면 클릭할 수 있습니다)";
        } else {
          td.classList.add("sigma-action");
          td.title = "Show this sample on CDF Distribution and Scattered Plot";
          td.onclick = event => {
            event.stopPropagation();
            highlightSample = d.sample;
            highlightMode = "sample";
            renderDetailTable();
            drawCharts();
          };
          if (String(d.sample) === String(highlightSample) && highlightMode === "sample") {
            td.classList.add("active-cell");
          }
        }
      }
      if (key === "mea_s" || key === "diff_s") {
        if (Math.abs(Number(d[key])) > flagLimit(key)) {
          td.classList.add("sigma-fail");
        }
      }
    });
  });
}
function canvasPoint(canvas, value, cdf, min, max) {
  const w = canvas.width, h = canvas.height;
  const ml = 58, mr = 132, mt = 24, mb = 46;
  return [
    ml + (value - min) / (max - min) * (w - ml - mr),
    mt + (1 - cdf) * (h - mt - mb)
  ];
}
function cdfFraction(values, target) {
  if (target === null || target === undefined || !values.length) return null;
  let count = 0;
  values.forEach(v => { if (v <= target) count++; });
  return Math.max(count, 1) / values.length;
}
function postReadoutSeries(data) {
  return (data?.post_readout_values || [])
    .map(series => ({
      ...series,
      values: (series.values || []).map(Number).filter(value => Number.isFinite(value))
    }))
    .filter(series => series.values.length);
}
function selectedPostReadoutSeries(data) {
  return postReadoutSeries(data).filter(series => analysisFilters.readouts?.[series.key] !== false);
}
function tablePostReadoutSeries(data) {
  return postReadoutSeries(data);
}
function readoutColor(key, index = 0) {
  const palette = ["#d62728", "#ff7f0e", "#2ca02c", "#1f77b4", "#9467bd", "#2aa198", "#8c564b", "#e377c2", "#7f7f7f"];
  return palette[index % palette.length] || { post_t1: "#d62728", post_t2: "#ff7f0e", post_t3: "#2ca02c" }[key] || palette[0];
}
function finiteNumber(value) {
  // §S5: null/undefined("정의 불가")을 그냥 Number()에 넣으면 0 으로 굳어버려(Number(null)===0),
  // 이 함수를 쓰는 모든 그래프/포인트 필터("=== null 이면 점을 안 찍는다")가 무력화된다.
  // 숫자 변환 이전에 명시적으로 걸러야 한다.
  if (value === null || value === undefined) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}
function meanValue(values) {
  return values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : 0;
}
function populationStd(values) {
  if (values.length < 2) return 0;
  const avg = meanValue(values);
  return Math.sqrt(values.reduce((sum, value) => sum + Math.pow(value - avg, 2), 0) / values.length);
}
function diffFromPre(preValue, postValue) {
  // Denominator is abs(pre), not signed pre: pure move-direction (down=negative, up=positive),
  // not a degradation/improvement judgment. Must match diff_ratio() in cdf_compare_tool.py
  // exactly. See 통계개선_프롬프트.md §S4.
  const pre = finiteNumber(preValue);
  const post = finiteNumber(postValue);
  if (pre === null || post === null || pre === 0) return null;
  return (post - pre) / Math.abs(pre);
}
function graphValuesForReadoutSeries(data, series, fallbackValues = []) {
  const mode = analysis?.analysis_mode || analysisMode;
  const values = numericValues(series?.values || []);
  if (mode === "fail" && series?.key === "post_t1") {
    if (values.length) return values;
    const passValues = numericValues(data?.pass_post_values || []);
    if (passValues.length) return passValues;
  }
  return values.length ? values : numericValues(fallbackValues);
}
function graphDiffValuesForReadoutSeries(data, series, fallbackValues = []) {
  const mode = analysis?.analysis_mode || analysisMode;
  if (mode === "fail" && series?.key === "post_t1") {
    const passDiffValues = numericValues(data?.pass_diff_values || []);
    if (passDiffValues.length) return passDiffValues;
  }
  return numericValues(fallbackValues);
}
function readoutDetailSeries(data) {
  return postReadoutSeries(data).map((series, index) => {
    let postValues, diffValues, points;
    if (series.stats) {
      // Backend writes m{n}/d{n} (mea_s/diff_s for post_t{n}) onto each detail row (population-
      // dependent, must stay backend-authoritative - read only, never recomputed here). The raw
      // per-point "diff" is NOT sent by the backend (payload-size fix): it's a pure (post-pre)/
      // abs(pre) ratio with no population ambiguity, identical to diff_ratio() server-side, so
      // rebuilding it via diffFromPre() here is the doc's permitted "pure display/axis-range
      // calculation" - not a judgment recomputation.
      const key = series.key;
      const n = key.replace("post_t", "");
      postValues = numericValues(series.values || []);
      points = (data?.details || [])
        .map(row => {
          const postValue = finiteNumber(row[key]);
          if (postValue === null) return null;
          const preValue = finiteNumber(row.pre_value);
          // diffFromPre() = diff_ratio(): (post-pre)/abs(pre), 결정적 계산이라 여기서 만들어도
          // 백엔드 값과 항상 같다 (§S4 완료: 2026-08-05, 분모 부호 반전 버그 수정).
          return {
            sample: row.sample,
            pre_value: preValue,
            post_value: postValue,
            diff: diffFromPre(preValue, postValue),
            mea_s: row[`m${n}`] ?? null,
            diff_s: row[`d${n}`] ?? null,
            /* R-071: 상세 행을 같이 달고 간다.
               drawFailReadoutMarkers 가 failCdfForValue(value, point.row, ...) 로 규격
               이탈값을 0/1 끝에 붙이는데, 여기서 row 를 안 담아 보내 point.row 가
               undefined 였다. 그래서 마커만 핀이 안 걸려 cdfFraction 의 하한 1/n 에
               떠 있었고(실측 1/78 = 0.013), 같은 샘플을 선택하면 하이라이트는 d 를 받아
               0 에 붙어 같은 점이 두 높이에 찍혔다. */
            row,
          };
        })
        .filter(Boolean);
      const mode = analysis?.analysis_mode || analysisMode;
      diffValues = (mode === "fail" && key === "post_t1")
        ? numericValues(data?.pass_diff_values || [])
        : points.map(point => point.diff).filter(value => value !== null && value !== undefined);
    } else {
      // §S7: 예전엔 여기서 mea_s/diff_s 를 ddof=0 로 클라이언트 재계산했다(§V5 백엔드 sigma
      // 권위, §S3 NOT EVALUATED, §S4 EPS_REL 게이트를 전부 무시). 백엔드는 post_readout_values
      // 항목마다 항상 stats 를 채워 보내므로(post_readout_series_entry), 이 분기는 오직 이
      // 세션 이전 코드가 만든 캐시 버전(stats 필드 없음)이 아직 살아있을 때만 탄다 - 그런
      // 데이터는 재계산하지 않고 버리고, 사용자에게 다시 분석하라고 안내한다.
      console.warn(`readoutDetailSeries: series "${series.key}" has no backend stats (stale cache) - re-analyze required.`);
      setStatus("캐시 형식이 오래되었습니다. 다시 분석하세요.");
      postValues = [];
      diffValues = [];
      points = [];
    }
    return { ...series, values: postValues, color: readoutColor(series.key, index), points, post_values: postValues, diff_values: diffValues };
  }).filter(series => series.points.length || series.values.length);
}
function selectedReadoutDetailSeries(data) {
  return readoutDetailSeries(data).filter(series => analysisFilters.readouts?.[series.key] !== false);
}
function fallbackFailT1Series(source, sourceIndex = 0) {
  const mode = analysis?.analysis_mode || analysisMode;
  if (mode !== "fail" || analysisFilters.readouts?.post_t1 === false) return [];
  const points = (source?.details || [])
    .map(row => {
      const postValue = finiteNumber(row.post_value);
      if (postValue === null) return null;
      return { sample: row.sample, pre_value: finiteNumber(row.pre_value), post_value: postValue, diff: finiteNumber(row.diff), row };
    })
    .filter(Boolean);
  if (!points.length) return [];
  const pointValues = points.map(point => point.post_value);
  const pointDiffValues = points.map(point => point.diff).filter(value => value !== null);
  const seriesStub = { key: "post_t1", values: [] };
  const values = graphValuesForReadoutSeries(source, seriesStub, pointValues);
  const diffValues = graphDiffValuesForReadoutSeries(source, seriesStub, pointDiffValues);
  return [{
    key: "post_t1",
    label: source.post_readout_labels?.[0] || "T1",
    values,
    points,
    post_values: values,
    diff_values: diffValues,
    source,
    color: readoutColor("post_t1", sourceIndex * 3)
  }];
}
function graphSourcePayloads() {
  const base = itemCache[selectedItem];
  if (!base) return [];
  const row = selectedResultRow() || {};
  const targetItem = base.item || row.item || "";
  const targetReliability = base.reliability_item || row.reliability_item || "";
  const sources = Object.values(itemCache || {}).filter(data => {
    if (!data) return false;
    const itemMatches = targetItem ? data.item === targetItem : data === base;
    if (!itemMatches) return false;
    if (targetReliability && data.reliability_item && data.reliability_item !== targetReliability) return false;
    return graphTempMatches(data.ft_temp);
  });
  if (sources.length) return sources;
  return graphTempMatches(base.ft_temp) ? [base] : [];
}
function allGraphReadoutDetailSeries() {
  return graphSourcePayloads().flatMap((source, sourceIndex) => {
    const seriesList = readoutDetailSeries(source);
    const effectiveSeries = seriesList.length ? seriesList : fallbackFailT1Series(source, sourceIndex);
    return effectiveSeries.map((series, index) => ({
      ...series,
      source,
      color: readoutColor(series.key, sourceIndex * 3 + index),
      label: [source.ft_temp, series.label || series.readout || series.key].filter(Boolean).join(" ")
    }));
  });
}
function selectedGraphReadoutDetailSeries() {
  return allGraphReadoutDetailSeries().filter(series => analysisFilters.readouts?.[series.key] !== false);
}
function hasSelectedPreReadout() {
  return analysisFilters.readouts?.pre_t0 !== false;
}
function preColor(temp, index = 0) {
  const colors = { Room: "#1f77b4", Hot: "#7b61c9", Cold: "#0097a7" };
  return colors[temp] || ["#1f77b4", "#7b61c9", "#0097a7"][index % 3];
}
function allGraphPreSeries() {
  if (!hasSelectedPreReadout()) return [];
  const seenTemps = new Set();
  const series = [];
  graphSourcePayloads().forEach((source, index) => {
    const temp = source.ft_temp || "";
    const dedupeKey = temp || `source_${index}`;
    if (seenTemps.has(dedupeKey)) return;
    seenTemps.add(dedupeKey);
    const values = numericValues(source.pre_values || []);
    if (!values.length) return;
    series.push({
      key: `pre_${dedupeKey}`,
      label: temp ? `${temp} Pre` : "Pre",
      values,
      color: preColor(temp, index),
      source
    });
  });
  return series;
}
function selectedReadoutKeys() {
  return ["post_t1", "post_t2", "post_t3"].filter(key => analysisFilters.readouts?.[key] !== false);
}
function isPostT1Selected() {
  return analysisFilters.readouts?.post_t1 !== false;
}
function hasSelectedReadouts() {
  return selectedReadoutKeys().length > 0;
}
function hasSelectedAnyReadout() {
  return hasSelectedPreReadout() || hasSelectedReadouts();
}
function hasSelectedGraphTemps() {
  return tempSelectionCount() > 0;
}
function failExceptionEnabled() {
  return analysisFilters.fail_exception === true;
}
function selectedGraphSpecSource() {
  const temp = singleSelectedFtTemp();
  if (!temp) return null;
  return graphSourcePayloads().find(source => source?.ft_temp === temp) || null;
}
function selectedFailItemData() {
  return null;
}
function failOverlayPoints(data) {
  if (!data) return [];
  const keys = selectedReadoutKeys();
  if (!keys.length) return [];
  const points = [];
  (data.details || []).forEach(row => {
    const readoutValues = keys
      .map(key => ({ key, value: finiteNumber(row[key]) }))
      .filter(entry => entry.value !== null);
    if (readoutValues.length) {
      readoutValues.forEach(entry => points.push({ sample: row.sample, value: entry.value, key: entry.key, row }));
      return;
    }
    if (!keys.includes("post_t1")) return;
    const postValue = finiteNumber(row.post_value);
    if (postValue !== null) points.push({ sample: row.sample, value: postValue, key: "post_t1", row });
  });
  return points;
}
/* ---- R-095: 다른 항목에서 Fail 났지만 이 항목은 규격 안인 유닛 ----------------------
   판정(평균·σ·Grubbs 임계)에는 들어가지 않는다 — 서버가 other_details 로 따로 보낸다.
   그래프에만 회색 점으로 얹는다. 켜고 끄는 건 Graph 체크박스. */
const OTHER_UNIT_COLOR = "#9aa0a6";
function otherUnitsEnabled() {
  return analysisFilters.other_units !== false;
}
function otherUnitRows(data) {
  const mode = analysis?.analysis_mode || analysisMode;
  if (mode !== "fail" || !otherUnitsEnabled()) return [];
  return (data?.other_details || []).filter(row => !isGraphExcluded(row));
}
function otherUnitValues(data, key = "post_value") {
  return otherUnitRows(data)
    .map(row => finiteNumber(row[key]))
    .filter(value => value !== null);
}
function drawOtherUnitMarkers(ctx, rows, key, x, y, baselineValues) {
  if (!rows || !rows.length) return;
  ctx.save();
  ctx.fillStyle = OTHER_UNIT_COLOR;
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 1.2;
  rows.forEach(row => {
    const value = finiteNumber(row[key]);
    if (value === null) return;
    const cx = x(value);
    const cy = y(cdfFraction(baselineValues, value) ?? 0.5);
    ctx.beginPath(); ctx.arc(cx, cy, 3.2, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
    if (String(row.sample) === String(highlightSample)) {
      ctx.strokeStyle = "#111"; ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(cx, cy, 5.8, 0, Math.PI * 2); ctx.stroke();
      ctx.strokeStyle = "#ffffff"; ctx.lineWidth = 1.2;
    }
  });
  ctx.restore();
}
function drawFailOverlay(ctx, points, x, y, baselineValues) {
  if (!points.length) return;
  ctx.save();
  ctx.fillStyle = "#ff4d4f";
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 1.4;
  points.forEach(point => {
    const cdf = cdfFraction(baselineValues, point.value) ?? 0.5;
    const px = x(point.value);
    const py = y(cdf);
    ctx.fillRect(px - 4.5, py - 4.5, 9, 9);
    ctx.strokeRect(px - 4.5, py - 4.5, 9, 9);
    if (String(point.sample) === String(highlightSample)) {
      ctx.strokeStyle = "#111";
      ctx.lineWidth = 2;
      ctx.strokeRect(px - 7, py - 7, 14, 14);
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1.4;
    }
  });
  ctx.restore();
}
function drawReadoutLegend(ctx, series, x, y, align = "left") {
  if (!series.length) return;
  ctx.save();
  ctx.font = "10px Segoe UI";
  ctx.textAlign = "left";
  series.forEach((entry, index) => {
    const label = entry.label || entry.readout || entry.name || entry.key || "";
    const lineWidth = 18;
    const gap = 6;
    const width = lineWidth + gap + ctx.measureText(label).width;
    const startX = align === "center" ? x - width / 2 : x;
    ctx.strokeStyle = entry.color || readoutColor(entry.key, index);
    ctx.fillStyle = entry.color || readoutColor(entry.key, index);
    ctx.lineWidth = 2;
    if (entry.markerOnly) {
      ctx.beginPath();
      ctx.arc(startX + lineWidth / 2, y - 4, 4, 0, Math.PI * 2);
      ctx.fill();
    } else {
      ctx.beginPath();
      ctx.moveTo(startX, y - 4);
      ctx.lineTo(startX + lineWidth, y - 4);
      ctx.stroke();
    }
    ctx.fillStyle = "#233b5f";
    ctx.fillText(label, startX + lineWidth + gap, y);
    y += 16;
  });
  ctx.restore();
}
function failCdfForValue(value, row, fallbackValues = []) {
  /* R-091: 규격 이탈값이 이미 CDF 곡선(fallbackValues)에 들어 있으면 곡선 위 제 높이에 둔다.
     종전에는 무조건 0/1 끝에 붙여, 곡선 위의 점과 0/1 줄의 큰 마커로 같은 샘플이 두 번 찍혔다.
     곡선에 없는 값(곡선을 Pass 값만으로 그린 경우)만 지금처럼 0/1 끝에 붙인다. */
  if ((fallbackValues || []).some(entry => Number(entry) === value)) {
    return cdfFraction(fallbackValues, value) ?? 0.5;
  }
  const lower = finiteNumber(row?.lower_limit);
  const upper = finiteNumber(row?.upper_limit);
  if (lower !== null && value < lower) return 0;
  if (upper !== null && value > upper) return 1;
  return cdfFraction(fallbackValues, value) ?? 0.5;
}
/** Fail 마커로 실제 찍히는 값들. 축 범위 계산과 그리기가 같은 값을 보게 한다. */
function failReadoutMarkerValues(readoutSeries) {
  const out = [];
  (readoutSeries || []).forEach(series => {
    (series.points || []).forEach(point => {
      if (isGraphExcluded(point)) return;          // 그래프에서 뺀 샘플은 축도 늘리지 않는다
      const value = finiteNumber(point.post_value);
      if (value !== null) out.push(value);
    });
  });
  return out;
}
function drawFailReadoutMarkers(ctx, readoutSeries, x, y) {
  /* R-072: 선택된 샘플의 마커를 **맨 마지막에** 그린다.
     점이 겹치면 나중에 그린 쪽이 위로 온다. 종전에는 목록 순서대로 그려서, 뒤에 오는
     다른 샘플의 마커가 선택된 점을 덮어버렸다. 선택 표시 고리도 여기서 한 번만 그린다
     (예전에는 여기서 검은 고리 r6.5, drawShift 에서 색 고리를 또 그려 두 겹이었다). */
  ctx.save();
  const drawOne = (series, point, highlighted) => {
    const value = finiteNumber(point.post_value);
    if (value === null) return;
    const cx = x(value);
    const cy = y(failCdfForValue(value, point.row, series.post_values || series.values || []));
    ctx.fillStyle = series.color || getCss("--red");
    ctx.strokeStyle = "#ffffff";
    ctx.lineWidth = 1.4;
    ctx.beginPath();
    ctx.arc(cx, cy, 4.2, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
    if (!highlighted) return;
    ctx.strokeStyle = "#111";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.arc(cx, cy, 6.5, 0, Math.PI * 2);
    ctx.stroke();
  };
  const deferred = [];
  readoutSeries.forEach(series => {
    (series.points || []).forEach(point => {
      if (isGraphExcluded(point)) return;
      if (String(point.sample) === String(highlightSample)) deferred.push([series, point]);
      else drawOne(series, point, false);
    });
  });
  deferred.forEach(([series, point]) => drawOne(series, point, true));
  ctx.restore();
}
function drawChart() {
  const canvas = document.getElementById("cdfCanvas");
  const { ctx, w, h } = setupHiResCanvas(canvas, 360, 260);
  const data = itemCache[selectedItem];
  if (!data) return;
  if (isBinaryGraphItem(data)) { drawBinaryGraphNotice(canvas, 360, 260); return; }
  if (!hasSelectedGraphTemps()) return;
  if (!hasSelectedAnyReadout()) return;
  const mode = analysis?.analysis_mode || analysisMode;
  const hideFailData = mode === "fail" && failExceptionEnabled();
  const readoutSeries = selectedGraphReadoutDetailSeries();
  const preSeries = allGraphPreSeries();
  const hasReadoutSeries = readoutSeries.length > 0;
  const readoutSelected = hasSelectedReadouts();
  const fallbackPostSelected = readoutSelected && isPostT1Selected();
  const preSelected = hasSelectedPreReadout();
  const useSeriesLegend = true;
  const specSource = selectedGraphSpecSource();
  const showSpecLines = !!specSource;
  const ml = 58, mr = useSeriesLegend ? 220 : 150, mt = 24, mb = 78;
  const plotRight = w - mr;
  const legendX = plotRight + mr / 2;
  const legendY = mt + 16;
  const hasPre = preSeries.length > 0;
  const preAxisValues = preSeries.flatMap(series => series.values);
  const postAxisValues = mode === "fail"
    ? (hasReadoutSeries ? readoutSeries.flatMap(series => series.values) : [])
    : hasReadoutSeries ? readoutSeries.flatMap(series => series.values) : fallbackPostSelected ? data.post_values : [];
  const failOverlay = failOverlayPoints(selectedFailItemData());
  const failOverlayValues = failOverlay.map(point => point.value);
  /* Fail 마커는 series.points[].post_value 로 그리는데, 축 범위는 series.values 만
     보고 있었다. Fail 샘플은 CDF 곡선용 값 집합에 없으므로 축이 늘어나지 않아
     규격을 벗어난 Fail 값이 플롯 영역 밖에 찍혔다(실측: LSL 4.976 인데 Fail 4.8427).
     그리는 값은 전부 축 계산에 넣는다. */
  /* 그리는 조건과 **똑같이** 걸어야 한다. 안 그러면 마커를 그리지도 않는
     Abnormal Pass 그래프까지 축이 넓어진다. */
  const failMarkerValues = (mode === "fail" && !hideFailData && hasReadoutSeries)
    ? failReadoutMarkerValues(readoutSeries) : [];
  const otherRows = otherUnitRows(data);                      // R-095
  const otherValues = otherUnitValues(data);                  // 축 범위에도 넣는다
  const all = [...preAxisValues, ...postAxisValues, ...failOverlayValues, ...failMarkerValues, ...otherValues];
  if (showSpecLines && specSource.lower_limit !== null) all.push(specSource.lower_limit);
  if (showSpecLines && specSource.upper_limit !== null) all.push(specSource.upper_limit);
  if (!all.length) return;
  let min = Math.min(...all), max = Math.max(...all);
  if (min === max) { min -= 1; max += 1; }
  const x = v => ml + (v - min) / (max - min) * (w - ml - mr);
  const y = c => mt + (1 - c) * (h - mt - mb);
  ctx.strokeStyle = "#cfcfcf"; ctx.strokeRect(ml, mt, w - ml - mr, h - mt - mb);
  ctx.fillStyle = "#555"; ctx.font = "10px Segoe UI";
  [0, .25, .5, .75, 1].forEach(c => {
    ctx.strokeStyle = "#eee"; ctx.beginPath(); ctx.moveTo(ml, y(c)); ctx.lineTo(plotRight, y(c)); ctx.stroke();
    ctx.fillText(fmt(c), 8, y(c) + 4);
  });
  [min, (min + max) / 2, max].forEach(v => ctx.fillText(Number(v.toPrecision(2)).toString(), x(v) - 12, h - mb + 18));
  if (showSpecLines) {
    drawSpec(ctx, x, mt, h - mb, specSource.lower_limit, "LSL", getCss("--green"), plotRight);
    drawSpec(ctx, x, mt, h - mb, specSource.upper_limit, "USL", getCss("--purple"), plotRight);
  }
  if (mode === "fail") {
    preSeries.forEach(series => drawCdf(ctx, series.values, x, y, series.color));
    if (hasReadoutSeries) {
      readoutSeries.forEach(series => drawCdf(ctx, series.values, x, y, series.color));
    }
    if (!hideFailData && hasReadoutSeries) {
      drawFailReadoutMarkers(ctx, readoutSeries, x, y);
    }
    /* R-095: 판정 곡선(Pass 분포)은 그대로 두고 점만 얹는다. */
    drawOtherUnitMarkers(ctx, otherRows, "post_value", x, y,
      postAxisValues.length ? postAxisValues : (data.pass_post_values || data.post_values || []));
  } else {
    preSeries.forEach(series => drawCdf(ctx, series.values, x, y, series.color));
    if (hasReadoutSeries) {
      readoutSeries.forEach(series => drawCdf(ctx, series.values, x, y, series.color));
    } else if (fallbackPostSelected) {
      drawCdf(ctx, data.post_values, x, y, getCss("--red"));
    }
  }
  if (failOverlay.length) {
    const baselineValues = postAxisValues.length ? postAxisValues : data.post_values || [];
    drawFailOverlay(ctx, failOverlay, x, y, baselineValues);
  }
  if (preSelected && !hideFailData && (hasReadoutSeries || fallbackPostSelected)) drawShift(ctx, data, x, y, hasReadoutSeries ? readoutSeries : null, ml, plotRight);
  const readoutLegendY = drawLegend(ctx, legendX, legendY, mode, useSeriesLegend ? false : hasPre, useSeriesLegend, "center", showSpecLines);
  const displayedPreSeries = preSeries.map(series => ({ ...series, markerOnly: true }));
  const displayedReadoutSeries = mode === "fail"
    ? readoutSeries.map(series => ({ ...series, markerOnly: true }))
    : readoutSeries.map(series => ({ ...series, markerOnly: true }));
  /* R-095: 회색 점이 무엇인지 범례로 말해준다. */
  const otherLegend = otherRows.length
    ? [{ label: "타 항목 Fail (이 항목은 정상)", color: OTHER_UNIT_COLOR, markerOnly: true }] : [];
  drawReadoutLegend(ctx, [...(useSeriesLegend ? [...displayedPreSeries, ...displayedReadoutSeries] : displayedReadoutSeries), ...otherLegend], legendX, readoutLegendY, "center");
}
function standardNormalDensity(value) {
  return Math.exp(-0.5 * value * value) / Math.sqrt(2 * Math.PI);
}
function normalDensityAt(value, mean = 0, spread = 1) {
  const sigma = Math.max(Number(spread) || 0, 0.08);
  return standardNormalDensity((value - mean) / sigma) / sigma;
}
function normalPdfCurve(mean, spread, min, max) {
  const span = max - min || 1;
  const gridCount = 220;
  return Array.from({ length: gridCount }, (_, index) => {
    const value = min + (span * index) / (gridCount - 1);
    return { value, density: normalDensityAt(value, mean, spread) };
  });
}
function ppfReferenceValues(entry, data) {
  const sourcePre = numericValues(entry?.source?.pre_values || []);
  if (sourcePre.length) return sourcePre;
  return numericValues(data?.pre_values || []);
}
function ppfFitSeries(entry, data) {
  const values = numericValues(entry?.values || []);
  if (!values.length) return null;
  const refValues = ppfReferenceValues(entry, data);
  const reference = refValues.length ? refValues : values;
  const refMean = meanValue(reference);
  let refSigma = populationStd(reference);
  if (!Number.isFinite(refSigma) || refSigma <= 0) {
    refSigma = populationStd(values) || 1;
  }
  const isPre = String(entry?.key || "").startsWith("pre_");
  const meanZ = isPre ? 0 : (meanValue(values) - refMean) / refSigma;
  const sigmaZ = isPre ? 1 : Math.max(populationStd(values) / refSigma, 0.08);
  const baseLabel = entry.label || entry.readout || entry.key || "Series";
  const shiftLabel = isPre ? "Ref" : `μ ${fmt(meanZ)}σ`;
  return {
    ...entry,
    label: `${baseLabel} ${shiftLabel}`,
    meanZ,
    sigmaZ,
    isPre
  };
}
function drawDensityCurve(ctx, curve, x, y, color, dashed = false, lineWidth = 2.2) {
  if (!curve.length) return;
  ctx.save();
  ctx.strokeStyle = color;
  ctx.lineWidth = lineWidth;
  if (dashed) ctx.setLineDash([6, 4]);
  ctx.beginPath();
  curve.forEach((point, index) => {
    const px = x(point.value);
    const py = y(point.density);
    if (index === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  });
  ctx.stroke();
  ctx.restore();
}
function drawPpfChart() {
  const canvas = document.getElementById("ppfCanvas");
  if (!canvas) return;
  const { ctx, w, h } = setupHiResCanvas(canvas, 360, 260);
  const data = itemCache[selectedItem];
  if (!data) return;
  if (isBinaryGraphItem(data)) { drawBinaryGraphNotice(canvas, 360, 260); return; }
  if (!hasSelectedGraphTemps()) return;
  if (!hasSelectedAnyReadout()) return;
  const readoutSeries = selectedGraphReadoutDetailSeries();
  const preSeries = allGraphPreSeries();
  const fits = [...preSeries, ...readoutSeries]
    .map(entry => ppfFitSeries(entry, data))
    .filter(Boolean);
  if (!fits.length) return;
  const ml = 58, mr = 230, mt = 24, mb = 78;
  const plotRight = w - mr;
  const legendX = plotRight + mr / 2;
  const legendY = mt + 16;
  let min = Math.min(-4, ...fits.map(entry => entry.meanZ - 4 * entry.sigmaZ));
  let max = Math.max(4, ...fits.map(entry => entry.meanZ + 4 * entry.sigmaZ));
  if (!Number.isFinite(min) || !Number.isFinite(max) || min === max) { min = -4; max = 4; }
  const pad = Math.max((max - min) * 0.03, 0.15);
  min -= pad;
  max += pad;
  const curves = fits.map(entry => ({ ...entry, curve: normalPdfCurve(entry.meanZ, entry.sigmaZ, min, max) }));
  const maxDensity = Math.max(
    standardNormalDensity(0),
    ...curves.flatMap(entry => entry.curve.map(point => point.density)),
    0
  );
  if (!Number.isFinite(maxDensity) || maxDensity <= 0) return;
  const yMax = maxDensity * 1.08;
  const x = value => ml + (value - min) / (max - min) * (w - ml - mr);
  const y = density => mt + (1 - density / yMax) * (h - mt - mb);
  ctx.strokeStyle = "#cfcfcf";
  ctx.strokeRect(ml, mt, w - ml - mr, h - mt - mb);
  ctx.fillStyle = "#555";
  ctx.font = "10px Segoe UI";
  ctx.textAlign = "left";
  [0, .25, .5, .75, 1].map(ratio => yMax * ratio).forEach(density => {
    ctx.strokeStyle = "#eee";
    ctx.beginPath(); ctx.moveTo(ml, y(density)); ctx.lineTo(plotRight, y(density)); ctx.stroke();
    ctx.fillText(fmt(density), 8, y(density) + 4);
  });
  ctx.textAlign = "center";
  uniqueTicks([min, -6, -5, -4, -3, -2, -1, 0, 1, 2, 3, 4, 5, 6, max])
    .filter(value => value >= min && value <= max)
    .forEach(value => ctx.fillText(fmt(value), x(value), h - mb + 18));
  ctx.save();
  ctx.strokeStyle = "#9aa5b1";
  ctx.fillStyle = "#606b78";
  ctx.setLineDash([4, 4]);
  ctx.beginPath();
  ctx.moveTo(x(0), mt);
  ctx.lineTo(x(0), h - mb);
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.textAlign = "left";
  ctx.fillText("Pre Mean", x(0) + 4, mt + 14);
  ctx.restore();
  ctx.font = "700 10px Segoe UI";
  ctx.fillStyle = "#555";
  ctx.textAlign = "center";
  ctx.fillText("Z from Pre", (ml + plotRight) / 2, h - 18);
  ctx.save();
  ctx.beginPath();
  ctx.rect(ml, mt, plotRight - ml, h - mt - mb);
  ctx.clip();
  curves.forEach(entry => drawDensityCurve(ctx, entry.curve, x, y, entry.color, entry.isPre, entry.isPre ? 2 : 2.2));
  ctx.restore();
  const readoutLegendY = drawLegend(ctx, legendX, legendY, analysis?.analysis_mode || analysisMode, false, true, "center", false);
  drawReadoutLegend(ctx, curves, legendX, readoutLegendY, "center");
}
function drawCharts() {
  updateGraphPanels();
  updateChartTitles();
  drawChart();
  drawPpfChart();
  drawScatterPlot();
  drawDiffCdfChart();
  drawWaferMap();
}
/* ── R-056: 웨이퍼 다이 맵 ─────────────────────────────────────
   예전 이 자리는 Serial # 를 12 로 나눈 나머지에 점을 찍는 **가짜** 였다. 이제
   칩 OTP 에 심어둔 (Wafer No., X, Y) 를 읽어 실제 다이 위치를 찍는다.

   좌표 규칙 (Eden 님 정리):
     · 유효다이 맵 TXT 는 0/1 격자. 1 = 유효다이, 0 = 격자를 채우는 자리.
     · 1 이 있는 가장 왼쪽 열 -> X = base, 가장 위쪽 행 -> Y = base.
       두 기준을 각각 독립적으로 찾으므로 원점 칸 자체는 0 일 수 있다.
     · 오른쪽 +1, 아래 +1. base 는 11 또는 1.
     · OTP 에는 좌표값이 그대로 2진수로 들어간다 (오프셋 없음).
   Flat Zone 은 **화면에 그리는 방향에만** 쓴다 — 좌표 계산에는 관여하지 않는다.
   TXT 격자 그대로가 6시 상태이고, 한 칸 옮길 때마다 시계방향 90도 돌린다. */
let waferSettings = { die_map_path: "", origin_base: 11, flat_zone: 6,
                      item_wafer: "", item_x: "", item_y: "" };
/* R-057: 표시 옵션. 기본은 R-056 과 같은 "선택된 샘플 하나" 다.
   waferPick 은 사용자가 드롭박스로 직접 고른 웨이퍼. 비어 있으면 선택 샘플을 따라간다.
   waferHits 는 그리면서 쌓는 (화면칸 -> 샘플) 역조회 상자다 — 회전 역변환을 따로
   만드는 것보다 안전하다(회전 단계가 늘어도 그리는 쪽만 맞으면 클릭도 맞는다). */
let waferView = "sample";
let waferPick = "";
let waferHits = [];
let waferSettingsDevice = null;     // 어느 Device 의 설정을 들고 있는지
let dieMap = null;                  // 파싱된 격자 요약
let dieMapError = "";
let dieCoords = {};                 // sample -> {wafer, x, y}
let dieCoordsKey = "";              // 어느 조건 + 어느 항목명으로 읽었는지
let dieCoordsNote = "";
const FLAT_ZONE_ORDER = [6, 9, 12, 3];

function waferDeviceKey() {
  return (lookupState.device || "").trim();
}
function waferOriginBase() {
  return Number(waferSettings.origin_base) === 1 ? 1 : 11;
}
function flatRotationSteps() {
  const index = FLAT_ZONE_ORDER.indexOf(Number(waferSettings.flat_zone));
  return index < 0 ? 0 : index;
}
/** 격자를 시계방향으로 steps 번 돌렸을 때 (row, col) 이 가는 자리 */
function rotateCell(row, col, rows, cols, steps) {
  let r = row, c = col, R = rows, C = cols;
  for (let i = 0; i < steps; i++) {
    const nr = c, nc = R - 1 - r;
    r = nr; c = nc;
    const swap = R; R = C; C = swap;
  }
  return { row: r, col: c, rows: R, cols: C };
}
/** 좌표 (x, y) -> 원본 격자의 (row, col). 맵 밖이면 null */
function dieCellFor(x, y) {
  if (!dieMap) return null;
  const base = waferOriginBase();
  const row = dieMap.base_row + (Number(y) - base);
  const col = dieMap.base_col + (Number(x) - base);
  if (!Number.isFinite(row) || !Number.isFinite(col)) return null;
  if (row < 0 || col < 0 || row >= dieMap.rows || col >= dieMap.cols) return null;
  return { row, col };
}
function dieCoordRange() {
  const base = waferOriginBase();
  return { minX: base, maxX: base + (dieMap ? dieMap.span_x - 1 : 0),
           minY: base, maxY: base + (dieMap ? dieMap.span_y - 1 : 0) };
}
function dieCoordValid(entry) {
  if (!entry || !dieMap) return false;
  const { minX, maxX, minY, maxY } = dieCoordRange();
  const x = Number(entry.x), y = Number(entry.y);
  // OTP 에 좌표값이 그대로 들어가므로, base 미만이거나 맵을 벗어나면 미기입/판독실패다.
  return Number.isFinite(x) && Number.isFinite(y)
    && x >= minX && x <= maxX && y >= minY && y <= maxY;
}
async function loadWaferSettings(force = false) {
  const device = waferDeviceKey();
  if (!force && waferSettingsDevice === device) return waferSettings;
  waferSettingsDevice = device;
  try {
    const res = await fetch(`/wafer-settings?device=${encodeURIComponent(device)}`);
    const data = await res.json();
    if (data.settings) waferSettings = data.settings;
  } catch (_err) { /* 설정이 없으면 기본값으로 간다 */ }
  renderWaferSetup();
  await loadDieMap(waferSettings.die_map_path, true);
  return waferSettings;
}
async function saveWaferSettings() {
  const device = waferDeviceKey();
  try {
    await fetch("/wafer-settings", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ device, settings: waferSettings }),
    });
  } catch (_err) { /* 저장 실패는 화면 동작을 막지 않는다 */ }
}
async function loadDieMap(path, quiet = false) {
  dieMap = null;
  dieMapError = "";
  if (!path) { if (!quiet) renderWaferSetup(); return; }
  try {
    const res = await fetch(`/die-map?path=${encodeURIComponent(path)}`);
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "맵을 읽지 못했습니다.");
    dieMap = data;
  } catch (err) {
    dieMapError = err.message || String(err);
  }
  renderWaferSetup();
}
function renderWaferSetup() {
  const pathEl = document.getElementById("dieMapPath");
  if (pathEl) pathEl.value = waferSettings.die_map_path || "";
  const setValue = (id, value) => {
    const el = document.getElementById(id);
    if (el) el.value = value ?? "";
  };
  setValue("originBase", String(waferOriginBase()));
  setValue("flatZone", String(Number(waferSettings.flat_zone) || 6));
  setValue("itemWafer", waferSettings.item_wafer);
  setValue("itemX", waferSettings.item_x);
  setValue("itemY", waferSettings.item_y);
  const note = document.getElementById("waferSetupNote");
  if (!note) return;
  note.classList.remove("bad");
  if (dieMapError) {
    note.textContent = dieMapError;
    note.classList.add("bad");
  } else if (dieMap) {
    const { minX, maxX, minY, maxY } = dieCoordRange();
    const parts = [
      `${dieMap.rows}행 x ${dieMap.cols}열`,
      `유효다이 ${dieMap.die_count}개`,
      `X ${minX} ~ ${maxX}`,
      `Y ${minY} ~ ${maxY}`,
      dieMap.origin_is_die ? "원점 칸 = 유효다이" : "원점 칸은 유효다이 아님 (정상)",
    ];
    note.textContent = parts.concat(dieMap.warnings || []).join(" · ");
  } else {
    note.textContent = "유효다이 맵 파일을 선택하면 격자 정보가 여기에 표시됩니다.";
  }
}
/** 좌표를 읽어올 조건. 전체 분석이면 선택 항목이 속한 조건을 쓴다. */
function dieCoordCondition() {
  const row = selectedResultRow() || {};
  const base = normalizedAnalysisSelection();
  return Object.assign({}, base, {
    item: row.reliability_item || base.item,
    readout: row.readout || base.readout,
    ft_temp: row.ft_temp || base.ft_temp,
  });
}
async function ensureDieCoords() {
  await loadWaferSettings();
  const names = { wafer: waferSettings.item_wafer, x: waferSettings.item_x, y: waferSettings.item_y };
  if (!names.wafer || !names.x || !names.y) {
    dieCoords = {}; dieCoordsKey = ""; dieCoordsNote = "다이 정보 항목명이 설정되지 않았습니다.";
    return;
  }
  const condition = dieCoordCondition();
  const key = [condition.item, condition.readout, condition.ft_temp,
               names.wafer, names.x, names.y].join("|");
  if (key === dieCoordsKey) return;
  try {
    const res = await fetch("/die-coords", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ selection: condition, items: names }),
    });
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || "좌표를 읽지 못했습니다.");
    dieCoords = data.coords || {};
    dieCoordsKey = key;
    dieCoordsNote = (data.missing || []).length
      ? `항목을 찾지 못했습니다: ${data.missing.join(", ")}`
      : "";
  } catch (err) {
    dieCoords = {}; dieCoordsKey = ""; dieCoordsNote = err.message || String(err);
  }
}
/* R-057 ─ 보조 함수. 전부 표시 전용이며 판정에 쓰이는 값은 읽기만 한다. ── */

/** 유형별 색. unit_types.order 순서를 그대로 쓰므로 배지 카드와 같은 순서다. */
const WAFER_TYPE_COLORS = ["#D2612C", "#E2A03A", "#2747D4", "#7F93B2", "#8A2A1C", "#1C6B43"];
function waferTypeColor(type, order) {
  const index = order.indexOf(type);
  return WAFER_TYPE_COLORS[(index < 0 ? order.length : index) % WAFER_TYPE_COLORS.length];
}
/** 지금 조건에서 샘플 -> 유형(Fail Type / 셀렉 유형). R-053 의 unit_types 를 그대로 읽는다. */
function waferTypeBySample() {
  const out = {};
  const item = analysisFilters.reliability_item || "";
  ((analysis?.unit_types || {}).rows || []).forEach(row => {
    if (!rowMatchesPayloadFilters(row, analysis)) return;
    if (item && row.reliability_item !== item) return;
    out[String(row.sample)] = row.type;
  });
  return out;
}
/** 지금 탭·필터 기준으로 걸린 유닛(샘플) 집합. 샘플 기준 표와 같은 목록이다.
    R-064 보완(4차): sortedOverRows() 를 쓴다 — 유형 배지를 고르면 웨이퍼 맵도
    그 유형 유닛만 찍어야 표·그래프와 같은 화면이 된다. 필터가 꺼져 있으면
    overSigmaRows() 와 같은 집합이라 종전 동작 그대로다. */
function waferFailSamples() {
  return sortedOverRows().map(row => String(row.sample));
}
/** 좌표가 읽힌 샘플의 웨이퍼 번호 목록 + 그 웨이퍼의 Fail 유닛 수. */
function waferNumbers() {
  const failSet = new Set(waferFailSamples());
  const byWafer = {};
  Object.keys(dieCoords).forEach(sample => {
    const entry = dieCoords[sample];
    if (!dieCoordValid(entry)) return;
    const wafer = entry.wafer;
    if (wafer === null || wafer === undefined || wafer === "") return;
    const key = String(wafer);
    const bucket = byWafer[key] = byWafer[key] || { wafer: key, total: 0, fail: 0 };
    bucket.total += 1;
    if (failSet.has(String(sample))) bucket.fail += 1;
  });
  return Object.values(byWafer)
    .sort((a, b) => (Number(a.wafer) - Number(b.wafer)) || a.wafer.localeCompare(b.wafer));
}
/** 지금 그릴 웨이퍼. 사용자가 고른 것이 우선, 없으면 선택 샘플의 웨이퍼, 그다음 첫 장. */
function activeWaferNo() {
  const list = waferNumbers();
  if (waferPick && list.some(w => w.wafer === waferPick)) return waferPick;
  const sample = selectedWaferSample();
  const entry = sample === undefined || sample === null ? null : dieCoords[String(sample)];
  if (entry && dieCoordValid(entry) && entry.wafer !== null && entry.wafer !== undefined) {
    return String(entry.wafer);
  }
  return list.length ? list[0].wafer : "";
}
/** 그 웨이퍼에 좌표가 찍히는 샘플들. */
function waferSamplesOn(waferNo) {
  return Object.keys(dieCoords).filter(sample => {
    const entry = dieCoords[sample];
    return dieCoordValid(entry) && String(entry.wafer) === String(waferNo);
  });
}
/** 선택 항목의 샘플별 측정값(판정 회차 우선). 히트맵 전용 — 판정에는 쓰지 않는다. */
function waferHeatValues() {
  const rows = itemCache[selectedItem]?.details || [];
  const out = {};
  rows.forEach(row => {
    const value = [row.post_t3, row.post_t2, row.post_t1, row.pre_value]
      .map(v => finiteNumber(v)).find(v => v !== null);
    if (value !== null && value !== undefined) out[String(row.sample)] = value;
  });
  return out;
}
/** 드롭박스를 다시 그린다. 라벨은 "W03 (8)" — 번호 + 그 웨이퍼의 Fail 유닛 수. */
function renderWaferSelect() {
  const sel = document.getElementById("waferSelect");
  if (!sel) return;
  const list = waferNumbers();
  const active = activeWaferNo();
  sel.innerHTML = "";
  if (!list.length) {
    const option = document.createElement("option");
    option.value = ""; option.textContent = "웨이퍼 없음";
    sel.appendChild(option);
    sel.disabled = true;
    return;
  }
  sel.disabled = false;
  list.forEach(entry => {
    const option = document.createElement("option");
    option.value = entry.wafer;
    const no = /^\d+$/.test(entry.wafer) ? String(entry.wafer).padStart(2, "0") : entry.wafer;
    option.textContent = `W${no} (${entry.fail})`;
    option.title = `유닛 ${entry.total}개 중 걸린 유닛 ${entry.fail}개`;
    sel.appendChild(option);
  });
  sel.value = active;
}
/** 맵에서 다이를 눌렀을 때. 상세 표·그래프 하이라이트는 기존 경로를 그대로 쓴다. */
function bindWaferCanvas() {
  const canvas = document.getElementById("waferCanvas");
  if (!canvas || canvas.dataset.r57 === "1") return;
  canvas.dataset.r57 = "1";
  canvas.addEventListener("click", event => {
    if (!waferHits.length) return;
    const rect = canvas.getBoundingClientRect();
    const px = event.clientX - rect.left, py = event.clientY - rect.top;
    const hit = waferHits.find(box => px >= box.x0 && px <= box.x1 && py >= box.y0 && py <= box.y1);
    if (!hit) return;
    highlightSample = hit.sample;
    highlightMode = "sample";
    waferPick = "";                    // 고른 샘플의 웨이퍼로 자동 전환되게 한다
    renderDetailTable();
    drawCharts();
  });
  const sel = document.getElementById("waferSelect");
  if (sel && sel.dataset.r57 !== "1") {
    sel.dataset.r57 = "1";
    sel.addEventListener("change", () => { waferPick = sel.value; drawWaferMap(); });
  }
  const bar = document.getElementById("waferViewBar");
  if (bar && bar.dataset.r57 !== "1") {
    bar.dataset.r57 = "1";
    bar.addEventListener("click", event => {
      const button = event.target.closest("button[data-wview]");
      if (!button) return;
      waferView = button.dataset.wview;
      bar.querySelectorAll("button[data-wview]").forEach(other =>
        other.classList.toggle("active", other === button));
      drawWaferMap();
    });
  }
}
function selectedWaferSample() {
  const data = itemCache[selectedItem];
  const row = (data?.details || []).find(r => String(r.sample) === String(highlightSample))
    || (data?.details || [])[0] || {};
  return highlightSample ?? row.sample;
}
function drawWaferMap() {
  const sample = selectedWaferSample();
  const entry = sample === undefined || sample === null ? null : dieCoords[String(sample)];
  renderWaferSelect();                 // R-057
  bindWaferCanvas();                   // R-057 (한 번만 묶인다)
  const waferNo = activeWaferNo();     // R-057: 지금 그리는 웨이퍼
  const metaEl = document.getElementById("waferPanelMeta");
  if (metaEl) {
    const bits = [];
    if (sample !== undefined && sample !== null && sample !== "") bits.push(`Sample ${sample}`);
    if (dieCoordValid(entry)) bits.push(`X ${entry.x} · Y ${entry.y}`);
    else if (entry) bits.push("좌표 없음");
    metaEl.textContent = bits.join(" · ");
  }
  const canvas = document.getElementById("waferCanvas");
  if (!canvas) return;
  if (!dieMap) {
    drawGraphNotice(canvas, dieMapError
      || "유효다이 맵이 설정되지 않았습니다 — 패널 오른쪽 위 [설정] 에서 지정하세요.", 520, 300);
    return;
  }
  const { ctx, w, h } = setupHiResCanvas(canvas, 520, 300);
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, w, h);

  const steps = flatRotationSteps();
  const shape = rotateCell(0, 0, dieMap.rows, dieMap.cols, steps);
  const rows = shape.rows, cols = shape.cols;
  const legendReserve = Math.min(190, Math.max(110, w * 0.24));
  const left = 46, top = 30;
  const cell = Math.max(2, Math.min((w - left - legendReserve - 16) / cols,
                                    (h - top - 24) / rows));
  const gridW = cols * cell, gridH = rows * cell;
  const cellAt = (row, col) => ({ x: left + col * cell, y: top + row * cell });

  // 유효다이
  for (let row = 0; row < dieMap.rows; row++) {
    const line = dieMap.grid[row] || "";
    for (let col = 0; col < dieMap.cols; col++) {
      if (line[col] !== "1") continue;
      const at = rotateCell(row, col, dieMap.rows, dieMap.cols, steps);
      const pos = cellAt(at.row, at.col);
      ctx.fillStyle = "#E3EEF9";
      ctx.fillRect(pos.x, pos.y, Math.max(1, cell - 0.6), Math.max(1, cell - 0.6));
    }
  }

  /* R-057 ── 겹쳐 그리기. 좌표·판정은 읽기만 하고 아무것도 바꾸지 않는다.
     히트박스는 모드와 무관하게 "이 웨이퍼에 좌표가 있는 모든 샘플" 을 담는다 —
     옵션을 꺼 둔 상태에서도 다이를 눌러 샘플을 고를 수 있어야 한다. */
  waferHits = [];
  const pad = Math.max(1, cell - 0.6);
  const hitPad = Math.max(3, cell * 0.5);   // 칸이 작아 그대로는 누르기 어렵다
  const screenCell = (x, y) => {
    const origin = dieCellFor(x, y);
    if (!origin) return null;
    const at = rotateCell(origin.row, origin.col, dieMap.rows, dieMap.cols, steps);
    return cellAt(at.row, at.col);
  };
  const onWafer = waferSamplesOn(waferNo);
  onWafer.forEach(key => {
    const pos = screenCell(dieCoords[key].x, dieCoords[key].y);
    if (!pos) return;
    waferHits.push({ x0: pos.x - hitPad, y0: pos.y - hitPad,
                     x1: pos.x + pad + hitPad, y1: pos.y + pad + hitPad, sample: key });   // coords 의 키가 곧 샘플
  });

  const legend = [];
  if (waferView === "fail") {
    // "Fail 유닛" 은 조건 전체가 아니라 **지금 보고 있는 웨이퍼의** 걸린 유닛이다.
    const failSet = new Set(waferFailSamples());
    const typeBySample = waferTypeBySample();
    const order = unitTypeOrder();
    const used = {};
    onWafer.forEach(key => {
      if (!failSet.has(String(key))) return;
      const pos = screenCell(dieCoords[key].x, dieCoords[key].y);
      if (!pos) return;
      const type = typeBySample[String(key)] || "기타";
      const color = waferTypeColor(type, order);
      used[type] = (used[type] || 0) + 1;
      ctx.fillStyle = color;
      ctx.fillRect(pos.x, pos.y, pad, pad);
    });
    const names = order.filter(type => used[type]).concat(
      Object.keys(used).filter(type => !order.includes(type)));
    names.forEach(type => legend.push([waferTypeColor(type, order), `${type} ${used[type]}`]));
    if (!names.length) legend.push(["#E3EEF9", "이 웨이퍼에 걸린 유닛 없음"]);
  } else if (waferView === "heat") {
    // 선택 항목의 측정값 농도. 값 자체는 상세 표와 같은 것을 읽기만 한다.
    const values = waferHeatValues();
    const onThis = onWafer.filter(key => values[String(key)] !== undefined);
    const nums = onThis.map(key => values[String(key)]);
    const lo = Math.min(...nums), hi = Math.max(...nums);
    const span = (hi - lo) || 1;
    onThis.forEach(key => {
      const pos = screenCell(dieCoords[key].x, dieCoords[key].y);
      if (!pos) return;
      const t = (values[String(key)] - lo) / span;
      // 파랑(낮음) -> 주황(높음). 색각 이상에서도 명도가 같이 움직이도록 밝기를 섞는다.
      const r = Math.round(0x7F + t * (0xD2 - 0x7F));
      const g = Math.round(0x93 + t * (0x61 - 0x93));
      const b = Math.round(0xB2 + t * (0x2C - 0xB2));
      ctx.fillStyle = `rgb(${r},${g},${b})`;
      ctx.fillRect(pos.x, pos.y, pad, pad);
    });
    if (onThis.length) {
      legend.push(["rgb(127,147,178)", `min ${fmt(lo)}`]);
      legend.push(["rgb(210,97,44)", `max ${fmt(hi)}`]);
      /* 값은 payload 의 상세 행에서만 온다 — 즉 "그 항목 목록에 오른 유닛" 이다.
         전 유닛 값을 쓰려면 payload 에 키를 늘려야 해서(캐시 스키마 변경) 여기서는
         범위를 범례에 명시한다. Abnormal Pass 탭은 목록이 커서 더 촘촘히 보인다. */
      legend.push(["#E3EEF9", `${itemDisplayName(selectedItem)} 목록 ${onThis.length}개`]);
    } else {
      legend.push(["#E3EEF9", "이 웨이퍼에 값이 있는 유닛 없음"]);
    }
  }

  // 선택 샘플 — 어떤 모드에서든 맨 위에 그린다
  let marked = null;
  if (dieCoordValid(entry)) {
    const pos = screenCell(entry.x, entry.y);
    if (pos) {
      ctx.fillStyle = "#ff3b30";
      ctx.fillRect(pos.x, pos.y, pad, pad);
      // 칸이 작아 눈에 안 띄므로 테두리 원을 덧그린다
      ctx.strokeStyle = "#ff3b30";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.arc(pos.x + cell / 2, pos.y + cell / 2, Math.max(5, cell * 1.6), 0, Math.PI * 2);
      ctx.stroke();
      marked = pos;
    }
  }
  // 눈금 — 회전해도 축이 따라가도록, 좌표 두 점의 화면 위치로 방향을 구한다
  const { minX, maxX, minY, maxY } = dieCoordRange();
  const screenOf = (x, y) => {
    const origin = dieCellFor(x, y);
    if (!origin) return null;
    const at = rotateCell(origin.row, origin.col, dieMap.rows, dieMap.cols, steps);
    return cellAt(at.row, at.col);
  };
  ctx.font = "700 9px Segoe UI";
  ctx.fillStyle = "#0b438c";
  const drawTicks = (values, fixed, axis) => {
    values.forEach(value => {
      const a = axis === "x" ? screenOf(value, fixed) : screenOf(fixed, value);
      const b = axis === "x" ? screenOf(value, fixed + 1) : screenOf(fixed + 1, value);
      if (!a || !b) return;
      const dx = (a.x - b.x), dy = (a.y - b.y);
      const len = Math.hypot(dx, dy) || 1;
      ctx.textAlign = "center";
      ctx.fillText(String(value),
        a.x + cell / 2 + dx / len * cell * 1.3,
        a.y + cell / 2 + dy / len * cell * 1.3 + 3);
    });
  };
  const tickStep = Math.max(1, Math.ceil((maxX - minX + 1) / 12));
  const xs = [], ys = [];
  for (let v = minX; v <= maxX; v += tickStep) xs.push(v);
  for (let v = minY; v <= maxY; v += tickStep) ys.push(v);
  drawTicks(xs, minY, "x");
  drawTicks(ys, minX, "y");

  // Flat Zone 표시 — 격자 바깥쪽 해당 방향에 굵은 선
  const zone = Number(waferSettings.flat_zone) || 6;
  ctx.strokeStyle = "#5a6b7b";
  ctx.lineWidth = 3;
  ctx.beginPath();
  const cx = left + gridW / 2, cy = top + gridH / 2;
  const half = Math.min(gridW, gridH) * 0.22;
  if (zone === 6) { ctx.moveTo(cx - half, top + gridH + 6); ctx.lineTo(cx + half, top + gridH + 6); }
  else if (zone === 12) { ctx.moveTo(cx - half, top - 6); ctx.lineTo(cx + half, top - 6); }
  else if (zone === 9) { ctx.moveTo(left - 6, cy - half); ctx.lineTo(left - 6, cy + half); }
  else { ctx.moveTo(left + gridW + 6, cy - half); ctx.lineTo(left + gridW + 6, cy + half); }
  ctx.stroke();

  // 범례
  const legendX = Math.min(left + gridW + 30, w - 150);
  ctx.textAlign = "left";
  ctx.font = "10px Segoe UI";
  legend.unshift(["#ff3b30", sample ? `Sample ${sample}` : "선택 샘플"]);
  legend.push(["#E3EEF9", `유효다이 ${dieMap.die_count}`]);
  legend.forEach(([color, label], index) => {
    const y = top + 40 + index * 24;
    ctx.fillStyle = color;
    ctx.fillRect(legendX, y - 12, 16, 16);
    ctx.fillStyle = "#17345f";
    ctx.fillText(label, legendX + 24, y + 1);
  });
  ctx.fillStyle = "#5a6b7b";
  ctx.font = "9.5px Segoe UI";
  const waferLabel = waferNo === "" ? "웨이퍼 미상" : `Wafer ${waferNo}`;
  ctx.fillText(`${waferLabel} · Flat ${zone}시`, legendX, top + 40 + legend.length * 24 + 2);
  if (!marked) {
    ctx.fillStyle = "#b26a00";
    ctx.fillText(dieCoordsNote || "이 샘플의 좌표를 찾지 못했습니다",
                 legendX, top + 40 + legend.length * 24 + 20);
  }
}
function drawDiffCdfChart() {
  const canvas = document.getElementById("diffCdfCanvas");
  if (!canvas) return;
  const { ctx, w, h } = setupHiResCanvas(canvas, 360, 260);
  const data = itemCache[selectedItem];
  if (!data) return;
  if (isBinaryGraphItem(data)) { drawBinaryGraphNotice(canvas, 360, 260); return; }
  if (!hasSelectedGraphTemps()) return;
  if (!hasSelectedReadouts()) return;
  const mode = analysis?.analysis_mode || analysisMode;
  const allReadoutSeries = allGraphReadoutDetailSeries();
  const hideFailData = mode === "fail" && failExceptionEnabled();
  const readoutSeries = hideFailData ? [] : selectedGraphReadoutDetailSeries();
  const hasReadoutSeries = readoutSeries.length > 0;
  const fallbackPostSelected = isPostT1Selected();
  const ml = 58, mr = hasReadoutSeries ? 180 : 26, mt = 34, mb = 58;
  const plotRight = w - mr;
  const values = hasReadoutSeries ? readoutSeries.flatMap(series => series.diff_values) : fallbackPostSelected && !hideFailData ? data.details
    .map(row => finiteNumber(row.diff))
    .filter(value => value !== null) : [];
  const passValues = hasReadoutSeries || !fallbackPostSelected ? [] : numericValues(data.pass_diff_values || []);
  const failOverlayDiffs = fallbackPostSelected ? numericValues((selectedFailItemData()?.details || []).map(row => row.diff)) : [];
  if (!values.length && !passValues.length && !failOverlayDiffs.length) return;
  const failBaselineValues = hasReadoutSeries ? values : passValues.length ? passValues : values;
  const baseValues = mode === "fail" ? failBaselineValues : values;
  const statsValues = baseValues.length ? baseValues : [...values, ...passValues, ...failOverlayDiffs];
  const otherDiffRows = otherUnitRows(data);                  // R-095
  const otherDiffValues = otherUnitValues(data, "diff");
  const allValues = [...values, ...passValues, ...failOverlayDiffs, ...otherDiffValues];
  const avg = statsValues.reduce((sum, value) => sum + value, 0) / statsValues.length;
  const sigma = Math.sqrt(statsValues.reduce((sum, value) => sum + Math.pow(value - avg, 2), 0) / statsValues.length);
  let min = avg - 6 * sigma, max = avg + 6 * sigma;
  if (!Number.isFinite(min) || !Number.isFinite(max) || min === max) {
    min = Math.min(...allValues);
    max = Math.max(...allValues);
  } else {
    min = Math.min(min, ...allValues);
    max = Math.max(max, ...allValues);
  }
  if (min === max) { min -= 1; max += 1; }
  const x = value => ml + (value - min) / (max - min) * (w - ml - mr);
  const y = cdf => mt + (1 - cdf) * (h - mt - mb);
  ctx.strokeStyle = "#cfcfcf";
  ctx.strokeRect(ml, mt, plotRight - ml, h - mt - mb);
  ctx.fillStyle = "#555";
  ctx.font = "700 16px Segoe UI";
  ctx.textAlign = "center";
  ctx.fillText(itemDisplayName(selectedItem) || "", (w - ml - mr) / 2 + ml, 22);
  ctx.font = "10px Segoe UI";
  ctx.textAlign = "left";
  [0, .25, .5, .75, 1].forEach(cdf => {
    ctx.strokeStyle = "#eee";
    ctx.beginPath(); ctx.moveTo(ml, y(cdf)); ctx.lineTo(plotRight, y(cdf)); ctx.stroke();
    ctx.fillText(fmt(cdf), 8, y(cdf) + 4);
  });
  ctx.textAlign = "center";
  [min, (min + max) / 2, max].forEach(value => ctx.fillText(fmt(value), x(value), h - mb + 18));
  if (Number.isFinite(sigma) && sigma > 0) {
    const limit = flagLimit("mea_s");
    [avg - limit * sigma, avg + limit * sigma].forEach((value, index) => {
      ctx.save();
      ctx.strokeStyle = getCss("--red");
      ctx.fillStyle = getCss("--red");
      ctx.setLineDash([5, 4]);
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(x(value), mt);
      ctx.lineTo(x(value), h - mb);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.font = "10px Segoe UI";
      ctx.textAlign = index === 0 ? "left" : "right";
      ctx.fillText(`${index === 0 ? "-" : "+"}${fmt(limit)}σ`, x(value) + (index === 0 ? 4 : -4), mt + 14);
      ctx.restore();
    });
  }
  ctx.save();
  ctx.beginPath();
  ctx.rect(ml, mt, plotRight - ml, h - mt - mb);
  ctx.clip();
  if (hasReadoutSeries) {
    readoutSeries.forEach(series => drawCdf(ctx, series.diff_values, x, y, series.color));
  } else if (mode === "fail") {
    if (failBaselineValues.length) drawCdf(ctx, failBaselineValues, x, y, getCss("--blue"));
    if (!hideFailData) drawFailDirectionMarkers(ctx, data.details, "diff", x, y);
  } else {
    drawCdf(ctx, values, x, y, getCss("--blue"));
  }
  if (failOverlayDiffs.length) {
    drawFailOverlay(ctx, failOverlayDiffs.map((value, index) => ({ value, sample: index + 1 })), x, y, values.length ? values : allValues);
  }
  /* R-095 */
  drawOtherUnitMarkers(ctx, otherDiffRows, "diff", x, y,
    failBaselineValues.length ? failBaselineValues : allValues);
  ctx.restore();
  if (mode === "fail" && !hideFailData && !passValues.length && !hasReadoutSeries) {
    ctx.save();
    ctx.fillStyle = "#7a4f00";
    ctx.font = "10px Segoe UI";
    ctx.textAlign = "left";
    ctx.fillText("Pass Diff data unavailable; using fail Diff values as baseline.", ml + 6, mt + 18);
    ctx.restore();
  }
  if (highlightSample) {
    if (hasReadoutSeries) {
      readoutSeries.forEach(series => {
        const point = series.points.find(entry => String(entry.sample) === String(highlightSample));
        if (!point || point.diff === null) return;
        if (isGraphExcluded(point)) return;   // R-016 후속
        const cdf = cdfFraction(series.diff_values, point.diff);
        drawHighlightPoint(ctx, x(point.diff), y(cdf), series.color, `#${highlightSample} ${series.label || series.key} Diff ${fmt(point.diff)}`, "ring");
      });
    } else if (fallbackPostSelected) {
      const row = data.details.find(detail => String(detail.sample) === String(highlightSample));
      const diffValue = row ? finiteNumber(row.diff) : null;
      if (diffValue !== null && !isGraphExcluded(row) && sigmaOver3(row, "diff_s")) {   // R-016 후속
        const cdf = mode === "fail" ? failDirectionCdf(row) : cdfFraction(values, diffValue);
        drawHighlightPoint(ctx, x(diffValue), y(cdf), "#b00020", `#${highlightSample} Diff ${fmt(diffValue)}`, "ring");
      }
    }
  }
  if (hasReadoutSeries) drawReadoutLegend(ctx, readoutSeries, plotRight + mr / 2, mt + 18, "center");
}
function drawScatterPlot() {
  const canvas = document.getElementById("scatterCanvas");
  if (!canvas) return;
  const { ctx, w, h } = setupHiResCanvas(canvas, 360, 260);
  const data = itemCache[selectedItem];
  if (!data) return;
  if (isBinaryGraphItem(data)) { drawBinaryGraphNotice(canvas, 360, 260); return; }
  if (!hasSelectedGraphTemps()) return;
  if (!hasSelectedReadouts()) return;
  const allReadoutSeries = allGraphReadoutDetailSeries();
  const hideFailData = (analysis?.analysis_mode || analysisMode) === "fail" && failExceptionEnabled();
  const readoutSeries = hideFailData ? [] : selectedGraphReadoutDetailSeries();
  const hasReadoutSeries = readoutSeries.length > 0;
  const fallbackPostSelected = isPostT1Selected();
  const ml = 62, mr = hasReadoutSeries ? 180 : 26, mt = 42, mb = 58;
  const left = ml, right = w - mr, top = mt, bottom = h - mb;
  ctx.strokeStyle = "#cfcfcf";
  ctx.strokeRect(left, top, right - left, bottom - top);
  ctx.fillStyle = "#555";
  ctx.font = "700 16px Segoe UI";
  ctx.textAlign = "center";
  ctx.fillText(itemDisplayName(selectedItem) || "", (left + right) / 2, 22);
  ctx.font = "700 10px Segoe UI";
  ctx.fillText("Diff_S", (left + right) / 2, h - 18);
  ctx.save();
  ctx.translate(18, (top + bottom) / 2);
  ctx.rotate(-Math.PI / 2);
  ctx.fillText("Mea_S", 0, 0);
  ctx.restore();
  let rows = hasReadoutSeries ? readoutSeries.flatMap(series =>
    series.points
      .filter(point => !isGraphExcluded(point))
      .filter(point => finiteNumber(point.diff_s) !== null && finiteNumber(point.mea_s) !== null)
      .map(point => ({ ...point, series_label: series.label || series.key, color: series.color }))
  ) : fallbackPostSelected && !hideFailData ? [...data.details].filter(row =>
    !isGraphExcluded(row) && finiteNumber(row.diff_s) !== null && finiteNumber(row.mea_s) !== null
  ) : [];
  /* R-095: 타 항목 Fail 유닛도 같은 평면에 찍는다. other_unit 표시로 색만 달리한다. */
  rows = rows.concat(
    otherUnitRows(data)
      .filter(row => finiteNumber(row.diff_s) !== null && finiteNumber(row.mea_s) !== null)
      .map(row => ({ ...row, other_unit: true }))
  );
  const failScatterRows = fallbackPostSelected ? (selectedFailItemData()?.details || [])
    .filter(row => finiteNumber(row.diff_s) !== null && finiteNumber(row.mea_s) !== null)
    .map(row => ({ ...row, color: "#ff4d4f", overlay_fail: true })) : [];
  rows = rows.concat(failScatterRows);
  const xValues = rows.map(row => Number(row.diff_s));
  const yValues = rows.map(row => Number(row.mea_s));
  let minX = Math.min(-9, 0, ...xValues), maxX = Math.max(9, 0, ...xValues);
  let minY = Math.min(-9, 0, ...yValues), maxY = Math.max(9, 0, ...yValues);
  if (minX === maxX) { minX -= 1; maxX += 1; }
  if (minY === maxY) { minY -= 1; maxY += 1; }
  const padX = (maxX - minX) * 0.08;
  const padY = (maxY - minY) * 0.08;
  minX -= padX; maxX += padX; minY -= padY; maxY += padY;
  const x = value => left + (value - minX) / (maxX - minX) * (right - left);
  const y = value => bottom - (value - minY) / (maxY - minY) * (bottom - top);
  const xTicks = uniqueTicks([minX, -9, -6, -3, 0, 3, 6, 9, maxX]);
  const yTicks = uniqueTicks([minY, -9, -6, -3, 0, 3, 6, 9, maxY]);
  const diffLimit = flagLimit("diff_s");
  const meaLimit = flagLimit("mea_s");
  ctx.fillStyle = "rgba(31, 119, 180, 0.20)";
  ctx.fillRect(x(-diffLimit), y(meaLimit), x(diffLimit) - x(-diffLimit), y(-meaLimit) - y(meaLimit));
  ctx.font = "10px Segoe UI";
  ctx.textAlign = "center";
  xTicks.forEach(value => {
    ctx.strokeStyle = "#e8edf2";
    ctx.setLineDash([]);
    ctx.beginPath(); ctx.moveTo(x(value), top); ctx.lineTo(x(value), bottom); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#555";
    ctx.fillText(fmt(value), x(value), bottom + 18);
  });
  ctx.textAlign = "right";
  yTicks.forEach(value => {
    ctx.strokeStyle = "#e8edf2";
    ctx.setLineDash([]);
    ctx.beginPath(); ctx.moveTo(left, y(value)); ctx.lineTo(right, y(value)); ctx.stroke();
    ctx.setLineDash([]);
    ctx.fillStyle = "#555";
    ctx.fillText(fmt(value), left - 8, y(value) + 4);
  });
  // R-072: 선택된 샘플은 맨 마지막에 그려 겹칠 때 맨 앞으로 오게 한다.
  const drawScatterRow = row => {
    const px = x(Number(row.diff_s));
    const py = y(Number(row.mea_s));
    const fail = Math.abs(Number(row.diff_s)) > diffLimit || Math.abs(Number(row.mea_s)) > meaLimit;
    ctx.fillStyle = row.other_unit ? OTHER_UNIT_COLOR                               /* R-095 */
      : row.overlay_fail ? "#ff4d4f" : hasReadoutSeries ? row.color : fail ? getCss("--red") : getCss("--blue");
    ctx.beginPath(); ctx.arc(px, py, row.other_unit ? 3.2 : 4.2, 0, Math.PI * 2); ctx.fill();
    if (hasReadoutSeries && fail && !row.other_unit) {
      ctx.strokeStyle = getCss("--red");
      ctx.lineWidth = 1.8;
      ctx.beginPath(); ctx.arc(px, py, 6, 0, Math.PI * 2); ctx.stroke();
    }
    if (String(row.sample) === String(highlightSample)) {
      ctx.strokeStyle = "#111";
      ctx.lineWidth = 2;
      ctx.beginPath(); ctx.arc(px, py, 7, 0, Math.PI * 2); ctx.stroke();
    }
  };
  const scatterDeferred = [];
  rows.forEach(row => {
    if (String(row.sample) === String(highlightSample)) scatterDeferred.push(row);
    else drawScatterRow(row);
  });
  scatterDeferred.forEach(drawScatterRow);
  /* R-095: 산점도 범례에도 회색 점을 알린다. */
  const scatterOtherLegend = rows.some(row => row.other_unit)
    ? [{ label: "타 항목 Fail (이 항목은 정상)", color: OTHER_UNIT_COLOR, markerOnly: true }] : [];
  if (hasReadoutSeries || scatterOtherLegend.length) {
    drawReadoutLegend(ctx, [...(hasReadoutSeries ? readoutSeries : []), ...scatterOtherLegend],
      right + mr / 2, mt + 18, "center");
  }
}
function uniqueTicks(values) {
  const ticks = [];
  values.forEach(value => {
    if (!Number.isFinite(value)) return;
    const rounded = Math.abs(value) < 1e-9 ? 0 : Number(value.toPrecision(3));
    if (!ticks.some(existing => Math.abs(existing - rounded) < 1e-6)) ticks.push(rounded);
  });
  return ticks.sort((a, b) => a - b);
}
function getCss(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
function drawSpec(ctx, x, top, bottom, value, label, color, plotRight = null) {
  if (value === null || value === undefined) return;
  ctx.save(); ctx.strokeStyle = color; ctx.fillStyle = color; ctx.setLineDash([5,4]); ctx.lineWidth = 2;
  ctx.beginPath(); ctx.moveTo(x(value), top); ctx.lineTo(x(value), bottom); ctx.stroke();
  ctx.setLineDash([]);
  const px = x(value);
  const alignRight = plotRight !== null && px > plotRight - 70;
  ctx.textAlign = alignRight ? "right" : "left";
  ctx.fillText(`${label} ${fmt(value)}`, alignRight ? px - 4 : px + 4, top + 14);
  ctx.restore();
}
function drawCdf(ctx, values, x, y, color) {
  const sorted = numericValues(values).sort((a,b) => a-b);
  const n = sorted.length;
  if (!n) return;
  ctx.fillStyle = color;
  const drawPoint = index => {
    const cdf = (index + 1) / n;
    ctx.beginPath(); ctx.arc(x(sorted[index]), y(cdf), 2.3, 0, Math.PI * 2); ctx.fill();
  };
  // Tail outliers must never be thinned away regardless of where a 3σ/Grubbs cutoff
  // falls (that threshold lives in a different branch and can change independently),
  // so the two ends are always drawn in full and only the middle is subsampled.
  const edgeCount = Math.min(50, n);
  const middleStart = edgeCount;
  const middleEnd = n - edgeCount; // exclusive
  const middleLen = Math.max(0, middleEnd - middleStart);
  const middleBudget = Math.max(1, 1200 - edgeCount * 2);
  for (let index = 0; index < middleStart; index++) drawPoint(index);
  for (let index = Math.max(middleStart, middleEnd); index < n; index++) drawPoint(index);
  if (middleLen <= middleBudget) {
    for (let index = middleStart; index < middleEnd; index++) drawPoint(index);
  } else {
    // Fractional step + rounding (not integer modulo) so the drawn count lands close
    // to middleBudget instead of jumping in whole multiples of an integer step.
    const pointStep = middleLen / middleBudget;
    let lastIndex = -1;
    for (let k = 0; ; k++) {
      const index = middleStart + Math.round(k * pointStep);
      if (index >= middleEnd) break;
      if (index !== lastIndex) { drawPoint(index); lastIndex = index; }
    }
  }
}
function failDirectionCdf(row) {
  const post = Number(row?.post_value);
  const lower = Number(row?.lower_limit);
  const upper = Number(row?.upper_limit);
  if (Number.isFinite(lower) && Number.isFinite(post) && post < lower) return 0;
  if (Number.isFinite(upper) && Number.isFinite(post) && post > upper) return 1;
  return 0.5;
}
function flagLimit(key, forItem = selectedItem) {
  // 항목마다 n 이 달라 Grubbs 임계값도 다르다 — 현재 선택된 item 의 payload 에 실린
  // mea_threshold/diff_threshold(§S3) 를 우선 쓰고, 없으면(구 데이터/전역 표시용) 서버가
  // 내려준 flag_limit(고정 모드 값)으로 대체한다.
  // R-050: 샘플 기준 상세는 한 표 안에서 항목이 행마다 바뀌므로 항목을 지정해 묻는다.
  const data = itemCache[forItem] || analysis?.items?.[forItem] || {};
  const perItem = key === "diff_s" ? data.diff_threshold : data.mea_threshold;
  const value = Number(perItem);
  if (Number.isFinite(value)) return value;
  return Number(analysis?.flag_limit ?? 3);
}
function sigmaOver3(row, key) {
  return Math.abs(Number(row?.[key])) > flagLimit(key);
}
function drawFailDirectionMarkers(ctx, rows, valueKey, x, y) {
  // R-072: 선택된 샘플은 맨 마지막에 그려 겹칠 때 위로 오게 한다.
  ctx.save();
  ctx.fillStyle = "#b00020";
  ctx.strokeStyle = "#ffffff";
  ctx.lineWidth = 1.5;
  const drawOne = row => {
    const value = Number(row[valueKey]);
    if (!Number.isFinite(value)) return;
    const cy = y(failDirectionCdf(row));
    const cx = x(value);
    ctx.beginPath();
    ctx.arc(cx, cy, 4.5, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
  };
  const deferred = [];
  rows.forEach(row => {
    if (String(row.sample) === String(highlightSample)) deferred.push(row);
    else drawOne(row);
  });
  deferred.forEach(drawOne);
  ctx.restore();
}
function drawShift(ctx, data, x, y, readoutSeries = null, plotLeft = 58, plotRight = 0) {
  if (!highlightSample) return;
  const d = data.details.find(row => String(row.sample) === String(highlightSample));
  if (!d) return;
  // 그래프에서 뺀 샘플은 하이라이트도 그리지 않는다 — 체크박스 쪽에서 하이라이트를
  // 풀어주지만, 다른 경로로 들어와도 어긋나지 않도록 여기서도 막는다. (R-016 후속)
  if (isGraphExcluded(d)) return;
  const forceSampleHighlight = highlightMode === "sample";
  if (readoutSeries && readoutSeries.length) {
    readoutSeries.forEach((series, index) => {
      const point = (series.points || []).find(entry => String(entry.sample) === String(highlightSample));
      const postValue = point ? point.post_value : finiteNumber(d[series.key]);
      if (postValue === null || postValue === undefined) return;
      const mode = analysis?.analysis_mode || analysisMode;
      const cdf = mode === "fail"
        ? failCdfForValue(postValue, point?.row || d, series.post_values || series.values || [])
        : cdfFraction(series.values, postValue);
      const color = series.color || readoutColor(series.key, index);
      const label = series.label || series.key;
      const px = x(postValue);
      const py = y(cdf);
      /* R-072 후속: 선택 표시 고리를 누가 그리는지가 탭마다 다르다.
         Fail 탭은 drawFailReadoutMarkers 가 마커와 함께 검은 고리까지 그리므로
         여기서는 라벨만 얹는다. Pass 탭은 그 마커 자체가 없어서(그래프에 CDF 곡선만
         그린다) 여기서 고리를 안 그리면 선택해도 라벨만 뜨고 점 표시가 사라진다. */
      const postStyle = mode === "fail" ? "label" : "ring";
      const showMeasurement = forceSampleHighlight || (point ? Math.abs(Number(point.mea_s)) > flagLimit("mea_s") : sigmaOver3(d, "mea_s"));
      const showShift = forceSampleHighlight || (point ? Math.abs(Number(point.diff_s)) > flagLimit("diff_s") : sigmaOver3(d, "diff_s"));
      if (showMeasurement) {
        drawHighlightPoint(ctx, px, py, color, `#${highlightSample} ${label} ${fmt(postValue)}`, postStyle);
      }
      const preValue = point ? point.pre_value : finiteNumber(d.pre_value);
      if (!showShift || preValue === null || preValue === undefined) return;
      const sourceData = series.source || data;
      const preC = cdfFraction(sourceData.pre_values || data.pre_values, preValue);
      if (preC === null) return;
      const qx = x(preValue);
      const qy = y(preC);
      if (!showMeasurement) {
        drawHighlightPoint(ctx, px, py, color, `#${highlightSample} ${label} ${fmt(postValue)}`, postStyle);
      }
      drawHighlightPoint(ctx, qx, qy, "#004c99", `Pre ${fmt(preValue)}`);
      const top = y(1), bottom = y(0);
      const stagger = 22 + index * 20;
      const yLine = Math.min(Math.max(py - stagger, top + 20), bottom - 20);
      ctx.save();
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = 2.2;
      arrow(ctx, qx, yLine, px, yLine);
      const labelX = Math.min(Math.max((qx + px) / 2, plotLeft + 58), (plotRight || Math.max(qx, px)) - 58);
      ctx.font = "10px Segoe UI";
      ctx.textAlign = "center";
      ctx.fillText(`${label} Shift ${fmt(postValue - preValue)}`, labelX, yLine - 8);
      ctx.restore();
    });
    return;
  }
  const mode = analysis?.analysis_mode || analysisMode;
  const showMeasurement = forceSampleHighlight || sigmaOver3(d, "mea_s");
  const showShift = forceSampleHighlight || sigmaOver3(d, "diff_s");
  const postValue = finiteNumber(d.post_value);
  if (postValue === null) return;
  const failBaseline = numericValues(data.pass_post_values || data.post_values || []);
  const postC = mode === "fail" ? cdfFraction(failBaseline.length ? failBaseline : data.post_values, postValue) : cdfFraction(data.post_values, postValue);
  if (postC === null) return;
  const px = x(postValue), py = y(postC);
  if (showMeasurement) {
    drawHighlightPoint(ctx, px, py, "#b00020", `#${highlightSample} Post ${fmt(postValue)}`, "ring");
  }
  if (!showShift || d.pre_value === null || d.pre_value === undefined) return;
  const preValue = finiteNumber(d.pre_value);
  if (preValue === null) return;
  const preC = cdfFraction(data.pre_values, preValue);
  if (preC === null) return;
  const qx = x(preValue), qy = y(preC);
  drawHighlightPoint(ctx, qx, qy, "#004c99", `Pre ${fmt(preValue)}`);
  if (!showMeasurement) {
    drawHighlightPoint(ctx, px, py, "#b00020", `#${highlightSample} Post ${fmt(postValue)}`, "ring");
  }
  const top = y(1), bottom = y(0);
  const yLine = Math.min(Math.max(py - 28, top + 22), bottom - 22);
  ctx.save();
  ctx.strokeStyle = "#111"; ctx.fillStyle = "#111"; ctx.lineWidth = 2.5;
  arrow(ctx, qx, yLine, px, yLine);
  ctx.fillText(`Shift ${fmt(postValue - preValue)}`, Math.min(qx, px) + Math.abs(px - qx) / 2 + 6, yLine - 8);
  ctx.restore();
}
/* R-071: ringOnly 는 "이미 점이 찍혀 있는 자리" 에 쓴다.

   종전에는 선택 표시가 바깥 테두리(r=7, 굵기 3) + 안쪽 채운 점(r=3) 이었다. 그런데
   Fail 마커(r=4.2, 흰 테두리 1.4)가 이미 같은 자리에 있어서, 안쪽 점과 바깥 테두리
   사이에 마커의 흰 테두리가 그대로 남았다. 결과적으로 "빨간 점 - 흰 고리 - 빨간
   테두리" 가 되어 같은 점이 두 개로 보였다 (캡처 실측: 안쪽 덩어리 x44~52,
   빈 구간 x40~43 / x53~55, 바깥 고리 x36~39 / x56~60).
   그 자리에는 테두리만 그리고, 바탕에 점이 없는 Pre 쪽만 점을 같이 찍는다. */
function drawHighlightPoint(ctx, x, y, color, label, style = "full") {
  /* style
       "full"  — 바탕에 점이 없는 자리(Pre). 색 점 + 색 테두리.
       "ring"  — 바탕에 점이 있는 자리. 선택 테두리만.
       "label" — 테두리까지 이미 그려진 자리(Fail 마커). 라벨만.

     R-072 후속: 선택 테두리는 어느 탭·어느 그래프에서나 같은 모양이어야 한다.
     Fail 탭은 drawFailReadoutMarkers 가 검은 테두리(r 6.5, 굵기 2)를 그리므로,
     여기서 그리는 테두리도 같은 색·같은 크기로 맞춘다. 라벨만 계열 색을 쓴다. */
  ctx.save();
  ctx.fillStyle = color;
  if (style !== "label") {
    ctx.strokeStyle = style === "ring" ? "#111" : color;
    ctx.lineWidth = style === "ring" ? 2 : 3;
    ctx.beginPath(); ctx.arc(x, y, style === "ring" ? 6.5 : 7, 0, Math.PI * 2); ctx.stroke();
  }
  if (style === "full") { ctx.beginPath(); ctx.arc(x, y, 3, 0, Math.PI * 2); ctx.fill(); }
  ctx.fillStyle = color;
  ctx.fillText(label, x + 8, y - 8);
  ctx.restore();
}
function arrow(ctx, x1, y1, x2, y2) {
  ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
  const a = Math.atan2(y2-y1, x2-x1), len = 9;
  ctx.beginPath(); ctx.moveTo(x2, y2);
  ctx.lineTo(x2 - len*Math.cos(a - Math.PI/6), y2 - len*Math.sin(a - Math.PI/6));
  ctx.lineTo(x2 - len*Math.cos(a + Math.PI/6), y2 - len*Math.sin(a + Math.PI/6));
  ctx.closePath(); ctx.fill();
}
function drawLegend(ctx, x, y, mode = "pass", hasPre = true, readoutMode = false, align = "left", showSpecLines = true) {
  ctx.save();
  ctx.font = "10px Segoe UI";
  let offset = 0;
  const addLine = (label, color, dashed) => {
    lineLabel(ctx, x, y + offset, label, color, dashed, align);
    offset += 26;
  };
  const addMarker = (label, color) => {
    markerLabel(ctx, x, y + offset, label, color, align);
    offset += 26;
  };
  if (readoutMode) {
    if (showSpecLines) {
      addLine("LSL", getCss("--green"), true);
      addLine("USL", getCss("--purple"), true);
    }
    if (hasPre) addLine("Pre", getCss("--blue"), false);
    ctx.restore();
    return y + offset + 16;
  }
  if (mode === "fail") {
    if (hasPre) addLine("Pre", getCss("--blue"), false);
    addLine("Post(Pass)", getCss("--red"), false);
    addMarker("Post(Fail)", "#b00020");
    if (showSpecLines) {
      addLine("LSL", getCss("--green"), true);
      addLine("USL", getCss("--purple"), true);
    }
  } else {
    if (hasPre) addLine("Pre", getCss("--blue"), false);
    addLine("Post", getCss("--red"), false);
    if (showSpecLines) {
      addLine("LSL", getCss("--green"), true);
      addLine("USL", getCss("--purple"), true);
    }
  }
  ctx.restore();
  return y + offset + 16;
}
function lineLabel(ctx, x, y, label, color, dashed, align = "left") {
  ctx.save(); ctx.strokeStyle = color; ctx.fillStyle = "#111"; ctx.lineWidth = 2; if (dashed) ctx.setLineDash([5,4]);
  const lineWidth = 24;
  const gap = 6;
  const width = lineWidth + gap + ctx.measureText(label).width;
  const startX = align === "center" ? x - width / 2 : x;
  ctx.beginPath(); ctx.moveTo(startX, y); ctx.lineTo(startX + lineWidth, y); ctx.stroke(); ctx.setLineDash([]);
  ctx.fillText(label, startX + lineWidth + gap, y+4); ctx.restore();
}
function markerLabel(ctx, x, y, label, color, align = "left") {
  ctx.save();
  const markerWidth = 24;
  const gap = 6;
  const width = markerWidth + gap + ctx.measureText(label).width;
  const startX = align === "center" ? x - width / 2 : x;
  ctx.fillStyle = color;
  ctx.strokeStyle = "#fff";
  ctx.lineWidth = 1.4;
  ctx.beginPath();
  ctx.arc(startX + 12, y, 4.5, 0, Math.PI * 2);
  ctx.fill();
  ctx.stroke();
  ctx.fillStyle = "#111";
  ctx.fillText(label, startX + markerWidth + gap, y + 4);
  ctx.restore();
}
let chartRedrawRaf = 0;
let lastGraphBoxKey = "";
function scheduleChartRedraw() {
  if (chartRedrawRaf) return;
  chartRedrawRaf = requestAnimationFrame(() => {
    chartRedrawRaf = 0;
    if (analysis) drawCharts();
  });
}
window.addEventListener("resize", scheduleChartRedraw);
if (typeof ResizeObserver !== "undefined") {
  const graphColumn = document.querySelector(".result-graph-column");
  if (graphColumn) {
    new ResizeObserver(entries => {
      const box = entries[0] && entries[0].contentRect;
      if (!box) return;
      const key = `${Math.round(box.width)}x${Math.round(box.height)}`;
      if (key === lastGraphBoxKey) return;
      lastGraphBoxKey = key;
      scheduleChartRedraw();
    }).observe(graphColumn);
  }
}
</script>
</body>
</html>"""
# R-042: 리비전 옆에 빌드 식별자를 붙인다. 같은 리비전으로 여러 번 고쳐도 화면에서
# 빌드가 구분되어 "반영이 안 됐다" 를 바로 판별할 수 있다.
HTML = HTML.replace(
    "__APP_REVISION__",
    " · ".join(part for part in (APP_REVISION, BUILD_ID, f"Tail={TAIL_SHAPE_MODE}") if part)
)


class MultipartPart:
    def __init__(self, headers, content):
        self.headers = headers
        self.content = content
        disposition = headers.get("content-disposition", "")
        self.name = self._disposition_value(disposition, "name")
        self.filename = self._disposition_value(disposition, "filename")

    @staticmethod
    def _disposition_value(disposition, key):
        prefix = key + '="'
        start = disposition.find(prefix)
        if start < 0:
            return ""
        start += len(prefix)
        end = disposition.find('"', start)
        return disposition[start:end] if end >= 0 else ""


def parse_multipart(content_type, body):
    marker = "boundary="
    if marker not in content_type:
        raise ValueError("Invalid multipart request.")
    boundary = ("--" + content_type.split(marker, 1)[1].strip().strip('"')).encode()
    parts = {}
    for raw_part in body.split(boundary):
        raw_part = raw_part.strip(b"\r\n")
        if not raw_part or raw_part == b"--":
            continue
        header_blob, _, content = raw_part.partition(b"\r\n\r\n")
        headers = {}
        for line in header_blob.decode("utf-8", "replace").split("\r\n"):
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.lower()] = value.strip()
        if content.endswith(b"--"):
            content = content[:-2]
        part = MultipartPart(headers, content.rstrip(b"\r\n"))
        if part.name:
            parts[part.name] = part
    return parts


def write_upload(part):
    suffix = os.path.splitext(part.filename)[1] or ".csv"
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "wb") as fh:
        fh.write(part.content)
    return path


DISALLOWED_BIN1_UNITS = (
    "pass/fail",
    "passfail",
    "pass_fail",
    "boolean",
    "binary",
    "bool",
    "logic",
    "result",
    "bin",
    "code",
    "count",
    "cnt",
    "n/a",
    "n.a",
    "none",
    "-",
)


def unit_token_is_allowed(token):
    if not token:
        return False
    if re.fullmatch(r"(f|p|n|u|m|k|meg|g)?[va]", token):
        return True
    if re.fullmatch(r"(f|p|n|u|m|k)?s(ec)?", token):
        return True
    return token.endswith("ohm")


def unit_is_allowed(unit):
    raw = str(unit or "").strip()
    if raw in {"NA", "N.A", "N/A", "N\\A"}:
        return False
    text = raw.casefold()
    if not text:
        return False
    text = text.replace("µ", "u").replace("μ", "u").replace("ω", "ohm").replace("Ω", "ohm").replace("Ω", "ohm")
    compact = re.sub(r"[\s_]+", "", text)
    if compact in DISALLOWED_BIN1_UNITS or any(bad in compact for bad in DISALLOWED_BIN1_UNITS if len(bad) > 2):
        return False
    tokens = [token for token in re.split(r"[^a-z0-9]+", text) if token]
    return any(unit_token_is_allowed(token) for token in tokens) or unit_token_is_allowed(compact)


def item_has_allowed_unit(records):
    for record in records:
        if unit_is_allowed(record.get("unit", "")):
            return True
    return False


def filter_records_by_allowed_units(pre_records, post_records):
    all_items = set(pre_records) | set(post_records)
    allowed_items = {
        item
        for item in all_items
        if item_has_allowed_unit(pre_records.get(item, []))
        or item_has_allowed_unit(post_records.get(item, []))
    }
    return (
        {item: records for item, records in pre_records.items() if item in allowed_items},
        {item: records for item, records in post_records.items() if item in allowed_items},
    )


def excluded_items_by_unit(pre_records, post_records):
    """unit_is_allowed() 에서 걸러진 항목을 item/unit 단위로 모은다 (인라인 배너용)."""
    all_items = set(pre_records) | set(post_records)
    excluded = []
    for item in all_items:
        if item_has_allowed_unit(pre_records.get(item, [])) or item_has_allowed_unit(post_records.get(item, [])):
            continue
        records = post_records.get(item) or pre_records.get(item) or []
        unit = records[0].get("unit", "") if records else ""
        excluded.append({"item": item, "unit": unit, "reason": "unit_not_allowed"})
    excluded.sort(key=lambda row: natural_key(row["item"]))
    return excluded


RECORD_CACHE = {}
RECORD_CACHE_LOCK = threading.Lock()
RECORD_PARSE_LOCKS = {}


def file_stamp(path):
    """(abspath, mtime_ns, size). 존재하지 않으면 None."""
    try:
        stat = os.stat(path)
        return (os.path.abspath(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return None


def record_cache_key(path):
    stamp = file_stamp(path)
    if stamp is None:
        raise FileNotFoundError(path)
    return stamp


def raw_item_records(path):
    """파일 하나를 RAW 로 파싱한 결과 (last_sample 필터 적용 전). RAM(RECORD_CACHE) →
    디스크(parse cache) → 실제 파싱 순으로 조회한다. last_sample 유무는 키에 넣지 않으므로
    pass/fail 이 같은 파일을 다른 last_sample 값으로 동시에 요청해도 서로의 캐시를 축출하지 않는다.
    같은 키를 동시에 처음 요청하는 스레드끼리는 key 별 락으로 직렬화해, 콜드 캐시 상태에서
    pass/fail 이 동시에 들어와도 실제 파싱(및 read_table)이 파일당 한 번만 일어나게 한다."""
    if not path:
        return {}
    key = record_cache_key(path)
    with RECORD_CACHE_LOCK:
        cached = RECORD_CACHE.get(key)
        if cached is not None:
            return cached
        lock = RECORD_PARSE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            RECORD_PARSE_LOCKS[key] = lock
    with lock:
        with RECORD_CACHE_LOCK:
            cached = RECORD_CACHE.get(key)
            if cached is not None:
                return cached
        records = load_parse_cache(path, key)
        if records is None:
            records = extract_item_records(read_table(path))
            save_parse_cache(path, key, records)
        abs_path = key[0]
        with RECORD_CACHE_LOCK:
            for old_key in [old_key for old_key in RECORD_CACHE if old_key[0] == abs_path and old_key != key]:
                RECORD_CACHE.pop(old_key, None)
            RECORD_CACHE[key] = records
            RECORD_PARSE_LOCKS.pop(key, None)
    return records


def cached_item_records(path, last_sample=False):
    records = raw_item_records(path)
    if last_sample:
        records = filter_records_to_last_sample(records)
    return records


def make_app(pre_path, post_path, bin1_only, progress=None, include_pre=True):
    def update(percent, message):
        if progress:
            progress(percent, message)

    app = object.__new__(CdfCompareApp)
    update(1, "Starting")
    app.include_pre = include_pre
    if include_pre:
        update(6, "Reading Pre")
        app.pre_records = cached_item_records(pre_path)
    else:
        app.pre_records = {}
    update(12, "Reading Post")
    app.post_records = cached_item_records(post_path, last_sample=True)
    if bin1_only:
        update(16, "Filtering Pass Samples")
        app.pre_records, app.post_records = filter_pass_analysis_records(app.pre_records, app.post_records)
        app.excluded_items = excluded_items_by_unit(app.pre_records, app.post_records)
        app.pre_records, app.post_records = filter_records_by_allowed_units(app.pre_records, app.post_records)
    else:
        update(16, "Excluding Fail Samples")
        app.pre_records, app.post_records = filter_pass_analysis_records(app.pre_records, app.post_records)
        app.excluded_items = []
    # pre_cdf_values_for_item() 의 PASS_SAMPLE_IDS_AUTO 센티널을 여기서 한 번만 실제 값으로
    # 치환한다. 그렇지 않으면 item_to_json() 이 항목마다 pass_sample_ids_from_records(전체
    # pre_records)를 다시 순회한다 (항목 수 x pre 레코드 수 규모로 재계산, §2 벤치에서 실측:
    # payload_with_items 866s/921s = 94%). None 은 "bin 데이터 없음 = 필터 안 함"이라는 유효한
    # 결과이므로 센티널과 구분해 그대로 저장한다.
    app.pre_pass_samples = pass_sample_ids_from_records(app.pre_records) if include_pre else None
    update(20, "Preparing Items")
    app.pre_items = {item: [record["value"] for record in records] for item, records in app.pre_records.items()}
    app.post_items = {item: [record["value"] for record in records] for item, records in app.post_records.items()}
    app.item_analysis_cache = {}
    update(24, "Calculating")
    # R-074: 긴 구간이라 여기에 폭을 몰아준다 (24 -> 90, 항목마다 1%씩).
    app.results = calculate_results_vectorized(
        app, step_reporter(update, 24, 90, len(app.post_items), "Calculating"))
    return app


def to_jsonable(value):
    if value is None:
        return None
    if isinstance(value, float):
        if value != value:
            return None
        if value in (float("inf"), float("-inf")):
            return None
    return value


def natural_key(value):
    text = str(value or "").replace("_", ".")
    parts = []
    for part in text.split("."):
        try:
            parts.append((0, float(part)))
        except ValueError:
            parts.append((1, part.lower()))
    return parts


def item_sort_key(app, item):
    return (natural_key(CdfCompareApp.test_number_for_item(app, item)), item)


def item_metadata(app, item):
    metadata = {"unit": "", "lower_limit": None, "upper_limit": None}
    for records in (app.post_records.get(item, []), app.pre_records.get(item, [])):
        for record in records:
            if not metadata["unit"]:
                metadata["unit"] = record.get("unit", "")
            if metadata["lower_limit"] is None:
                metadata["lower_limit"] = record.get("lower_limit")
            if metadata["upper_limit"] is None:
                metadata["upper_limit"] = record.get("upper_limit")
            if metadata["unit"] and metadata["lower_limit"] is not None and metadata["upper_limit"] is not None:
                return metadata
    return metadata


def finite_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def records_values(records):
    return [record.get("value") for record in records if finite_number(record.get("value")) is not None]


def record_device_id(record):
    return str(record.get("device_id", "")).strip()


def record_sample_id(record):
    # Pre/Post join key: prefer DEVICE_ID (see CLAUDE.md §3-3 -- Pre and Post use
    # unrelated Serial # numbering, so every function that joins records via this
    # helper -- records_by_sample, filter_records_by_sample_ids,
    # pass_sample_ids_from_records, item_analysis -- becomes DEVICE_ID-aware for
    # free. Falls back to Serial # when this record has no DEVICE_ID value.
    device_id = record_device_id(record)
    if device_id:
        return device_id
    return str(record.get("sample", "")).strip()


def records_by_sample(records):
    by_sample = {}
    for record in records:
        sample = record_sample_id(record)
        if sample:
            by_sample[sample] = record
    return by_sample


def match_summary_for_files(pre_records_raw, post_records_raw):
    if not post_records_raw:
        return None
    ref_item = max(post_records_raw, key=lambda name: len(post_records_raw[name]))
    post_rows = post_records_raw[ref_item]
    if not post_rows:
        return None
    pre_device_ids = {
        record_device_id(record)
        for records in pre_records_raw.values()
        for record in records
        if record_device_id(record)
    }
    if pre_device_ids and any(record_device_id(record) for record in post_rows):
        matched = sum(1 for record in post_rows if record_device_id(record) in pre_device_ids)
        key = "device_id"
    else:
        pre_samples = {
            record_sample_id(record)
            for records in pre_records_raw.values()
            for record in records
            if record_sample_id(record)
        }
        matched = sum(1 for record in post_rows if record_sample_id(record) in pre_samples)
        key = "sample"
    return {
        "key": key,
        "post_units": len(post_rows),
        "matched": matched,
        "unmatched": len(post_rows) - matched,
    }


def vector_stats(values):
    # 판정용 sigma: 표본표준편차(ddof=1). §S2.
    return mean_of(values), std_of(values, ddof=1)


def vector_sigmas(values, center, spread):
    return zscore(values, center, spread)


def max_abs_finite(values):
    # 유한값이 하나도 없으면 None(정의 불가) — §S5. stats_core.max_abs_z 와 동일한 이유로
    # 0.0("이상치 없음")과 "잴 수 없음"을 구분해야 한다.
    nums = [abs(value) for value in values if value is not None and math.isfinite(value)]
    return max(nums) if nums else None


def paired_diffs_for_details(pre_values, post_values, pre_scale=None):
    count = min(len(pre_values), len(post_values))
    result = [None] * len(post_values)
    if count <= 0:
        return result, []
    pre_clean = [finite_number(value) for value in pre_values[:count]]
    post_clean = [finite_number(value) for value in post_values[:count]]
    if np is not None:
        pre = np.asarray([math.nan if value is None else value for value in pre_clean], dtype=float)
        post = np.asarray([math.nan if value is None else value for value in post_clean], dtype=float)
        valid = np.isfinite(pre) & np.isfinite(post) & (pre != 0)
        if pre_scale is not None and pre_scale > 0:
            # §S4(범위 축소판): pre 가 항목 스케일 대비 0 에 가까우면 diff_ratio 가
            # 폭발한다 — numpy 경로도 diff_ratio() 와 동일한 상대 임계로 걸러야 두 경로
            # 결과가 갈리지 않는다.
            valid &= np.abs(pre) >= (EPS_REL * pre_scale)
        diffs = np.empty(count, dtype=float)
        diffs.fill(np.nan)
        diffs[valid] = (post[valid] - pre[valid]) / np.abs(pre[valid])
        detail = diffs.tolist()
        for index, value in enumerate(detail):
            result[index] = float(value) if math.isfinite(value) else None
        return result, [float(value) for value in diffs[valid]]
    diff_values = []
    for index in range(count):
        pre_value = pre_clean[index]
        post_value = post_clean[index]
        diff = (
            diff_ratio(pre_value, post_value, pre_scale=pre_scale)
            if pre_value is not None and post_value is not None else None
        )
        result[index] = diff
        if diff is not None and math.isfinite(diff):
            diff_values.append(diff)
    return result, diff_values


def normal_cdf_value(z_value):
    if z_value is None or not math.isfinite(z_value):
        return None
    if z_value == math.inf:
        return 1.0
    if z_value == -math.inf:
        return 0.0
    return 0.5 * (1.0 + math.erf(z_value / math.sqrt(2.0)))


def item_analysis(app, item):
    cache = app.__dict__.get("item_analysis_cache")
    if cache is None:
        cache = {}
        app.item_analysis_cache = cache
    if item in cache:
        return cache[item]
    post_records = app.post_records.get(item, [])
    pre_records = app.pre_records.get(item, [])
    post_values = records_values(post_records)
    pre_values = records_values(pre_records)
    pre_by_sample = records_by_sample(pre_records)
    paired_pre_values = [
        pre_by_sample.get(record_sample_id(post_record), {}).get("value")
        for post_record in post_records
    ]
    post_mean, post_sigma = vector_stats(post_values)
    pre_mean, pre_sigma = vector_stats(pre_values)
    mea_s_values = vector_sigmas(post_values, post_mean, post_sigma)
    pre_scale = robust_pre_scale(pre_values)
    diff_detail_values, diff_values = paired_diffs_for_details(paired_pre_values, post_values, pre_scale=pre_scale)
    diff_mean, diff_sigma = vector_stats(diff_values)
    diff_s_values = vector_sigmas(diff_detail_values, diff_mean, diff_sigma)
    pre_mea_s_values = vector_sigmas(paired_pre_values, pre_mean, pre_sigma)
    mea_s_max = max_abs_finite(mea_s_values)
    diff_s_max = max_abs_finite(diff_s_values)
    n_post = len(post_values)
    n_diff = len(diff_values)
    # 판정 임계: mea_s 는 post 표본(n_post), diff_s 는 유효 diff 쌍(n_diff) 기준 — 표본이
    # 다를 수 있어 각자의 n 으로 독립 평가한다 (§S3).
    mea_threshold = threshold_for(n_post)
    diff_threshold = threshold_for(n_diff)
    result = "NO PRE ITEM"
    include_pre = app.__dict__.get("include_pre", True)
    if not include_pre:
        result = flag_result(mea_s_max, None, n_post, sigma=post_sigma, mean=post_mean, mea_threshold=mea_threshold)
    elif pre_values:
        result = flag_result(
            mea_s_max, diff_s_max, n_post, sigma=post_sigma, mean=post_mean,
            diff_n=n_diff, diff_sigma=diff_sigma, diff_mean=diff_mean,
            mea_threshold=mea_threshold, diff_threshold=diff_threshold,
        )
    metadata = item_metadata(app, item)
    details = []
    for index, post_record in enumerate(post_records):
        post_value = post_values[index] if index < len(post_values) else finite_number(post_record.get("value"))
        pre_value = paired_pre_values[index] if index < len(paired_pre_values) else None
        mea_s = mea_s_values[index] if index < len(mea_s_values) else None
        diff = diff_detail_values[index] if index < len(diff_detail_values) else None
        diff_s = diff_s_values[index] if index < len(diff_s_values) else None
        pre_mea_s = pre_mea_s_values[index] if index < len(pre_mea_s_values) else None
        detail_result = flag_result(
            mea_s, diff_s, n_post, sigma=post_sigma, mean=post_mean,
            diff_n=n_diff, diff_sigma=diff_sigma, diff_mean=diff_mean,
            mea_threshold=mea_threshold, diff_threshold=diff_threshold,
        )
        if include_pre and pre_value is None:
            detail_result = "NO PRE SAMPLE"
        details.append(
            {
                "sample": post_record.get("sample"),
                "pre_value": pre_value,
                "post_value": post_value,
                "pre_mea_s": pre_mea_s,
                "pre_cdf": normal_cdf_value(pre_mea_s),
                "post_cdf": normal_cdf_value(mea_s),
                "mea_s": mea_s,
                "diff": diff,
                "diff_s": diff_s,
                "result": detail_result,
            }
        )
    entry = {
        "result_row": {
            "test_number": CdfCompareApp.test_number_for_item(app, item),
            "item": item,
            "n_pre": len(pre_values),
            "n_post": len(post_values),
            "n_diff": n_diff if pre_values else None,
            "pre_mean": pre_mean if pre_values else None,
            "pre_sigma": pre_sigma if pre_values else None,
            "post_mean": post_mean,
            "post_sigma": post_sigma,
            "mea_s": mea_s_max,
            "mea_threshold": mea_threshold,
            "diff_mean": diff_mean if pre_values else None,
            "diff_sigma": diff_sigma if pre_values else None,
            "diff_s": diff_s_max if pre_values else None,
            "diff_threshold": diff_threshold if pre_values else None,
            "result": result,
        },
        "details": details,
        "metadata": metadata,
        "post_values": post_values,
        "pre_values": pre_values,
        "diff_values": diff_values,
    }
    cache[item] = entry
    return entry


def step_reporter(update, lo, hi, total, message):
    """항목 루프에서 1% 단위로 진행률을 올리는 보고기 (R-074).

    종전에는 단계마다 28/46/70/92/98 로만 보고해서, 항목이 500개든 5개든 같은 계단으로
    튀었다. 정수 퍼센트가 바뀔 때만 실제로 보고해 호출 비용을 줄인다.
    """
    state = {"last": -1}

    def report(index):
        if not total:
            return
        value = lo + int((hi - lo) * index / total)
        if value != state["last"]:
            state["last"] = value
            update(value, message)
    return report


def calculate_results_vectorized(app, report=None):
    items = sorted(app.post_items)
    rows = []
    for index, item in enumerate(items):
        if report:
            report(index)
        rows.append(item_analysis(app, item)["result_row"])
    return rows


def calculate_post_only_results(app):
    return calculate_results_vectorized(app)


def post_only_details_for_item(app, item):
    return item_analysis(app, item)["details"]


def items_over_mea_sigma_by_sample(app):
    over = {}
    for item in app.post_records:
        for detail in item_analysis(app, item)["details"]:
            if detail.get("result") != "SELECT":
                continue
            over.setdefault(detail["sample"], []).append(item)
    return over


def items_over_sigma_by_sample_cached(app):
    over = {}
    for item in app.post_records:
        for detail in item_analysis(app, item)["details"]:
            if detail.get("result") != "SELECT":
                continue
            over.setdefault(detail["sample"], []).append(item)
    return over


def details_for_item(app, item):
    return item_analysis(app, item)["details"]


def spec_status(value, lower_limit, upper_limit):
    if value is None:
        return None
    if lower_limit is not None and value < lower_limit:
        return "low"
    if upper_limit is not None and value > upper_limit:
        return "high"
    return "pass"


def spec_margin_ratio(value, lower_limit, upper_limit):
    status = spec_status(value, lower_limit, upper_limit)
    if status == "low" and lower_limit not in (None, 0):
        return abs((lower_limit - value) / lower_limit)
    if status == "high" and upper_limit not in (None, 0):
        return abs((value - upper_limit) / upper_limit)
    return 0.0


def bin_is_pass(value):
    text = str(value or "").strip()
    if not text:
        return False
    try:
        return float(text) == 1
    except ValueError:
        return text == "1"


def record_is_spec_fail(record):
    return spec_status(
        record.get("value"),
        record.get("lower_limit"),
        record.get("upper_limit"),
    ) in ("low", "high")


def row_has_spec_fail(row):
    return any(record_is_spec_fail(record) for record in (row.get("items") or {}).values())


def row_is_pass(row):
    return bin_is_pass(row.get("bin", "")) and not row_has_spec_fail(row)


def state_is_pass(state):
    if "final_pass" in state:
        return bool(state.get("final_pass"))
    return bin_is_pass(state.get("final_bin", "")) and not row_has_spec_fail(state)


def records_have_bin_data(records):
    return any(
        str(record.get("bin", "")).strip()
        for item_records in records.values()
        for record in item_records
    )


def merge_records_for_units(paths):
    """여러 post 파일의 레코드를 하나로 합친다 — 유닛 인구조사 전용."""
    merged = {}
    for path in (paths or []):
        try:
            records = cached_item_records(path, last_sample=False)
        except Exception:
            continue
        for item, item_records in records.items():
            merged.setdefault(item, []).extend(item_records)
    return merged


def unit_census_from_records(records):
    """한 조합(신뢰성 항목 x 온도)의 유닛 수를 센다 (R-040).

    유닛 = 그 파일 안의 Serial # 하나. DEVICE_ID 로 세면 안 되는 이유:
    이 데이터의 Post 파일에는 DEVICE_ID 가 비거나 중복인 레코드가 있어서
    record_sample_id() 가 어떤 레코드는 DEVICE_ID 를, 어떤 레코드는 Serial # 를
    돌려준다. 그 둘을 한 집합에 넣으면 같은 유닛이 두 번 세어진다 — 실제로
    HAST Hot 파일은 유닛 80개인데 id 는 94개(그중 14개가 Serial 폴백)였고,
    온도 간 합집합을 취하면서 HAST 96 / HTOL 85 처럼 파일과 안 맞는 수가 나왔다.
    Pre 조인에는 DEVICE_ID 가 맞지만(§3-3), "이 파일에 유닛이 몇 대 있나"는
    Serial # 가 정답이다.

    fail/pass 구분은 pass_sample_ids_from_records() 와 같은 규칙이다 —
    Bin 이 있으면 Bin 우선, 없으면 스펙 이탈 여부.
    """
    has_bin = False
    states = {}
    for item_records in (records or {}).values():
        for record in item_records:
            sample = record.get("sample")
            if sample is None:
                continue
            state = states.setdefault(str(sample), {"bin": "", "spec_fail": False})
            record_bin = str(record.get("bin", "")).strip()
            if record_bin:
                has_bin = True
                if not state["bin"]:
                    state["bin"] = record.get("bin", "")
            if record_is_spec_fail(record):
                state["spec_fail"] = True
    total = len(states)
    if not has_bin:
        fail = sum(1 for state in states.values() if state["spec_fail"])
    else:
        fail = sum(
            1 for state in states.values()
            if not (bin_is_pass(state["bin"]) and not state["spec_fail"])
        )
    # R-090: 계획(First/Last)과 대조하려면 수뿐 아니라 어떤 Serial # 인지도 있어야 한다.
    return {"total": total, "fail": fail, "pass": total - fail, "units": sorted(states)}


def pass_sample_ids_from_records(records):
    if not records:
        return None
    has_bin_data = False
    sample_states = {}
    for item_records in records.values():
        for record in item_records:
            sample = record_sample_id(record)
            if not sample:
                continue
            state = sample_states.setdefault(sample, {"bin": "", "spec_fail": False})
            record_bin = str(record.get("bin", "")).strip()
            if record_bin:
                has_bin_data = True
                if not state["bin"]:
                    state["bin"] = record.get("bin", "")
            if record_is_spec_fail(record):
                state["spec_fail"] = True
    if not has_bin_data:
        return None
    return {
        sample
        for sample, state in sample_states.items()
        if bin_is_pass(state["bin"]) and not state["spec_fail"]
    }


PASS_SAMPLE_IDS_AUTO = object()


def filter_records_by_sample_ids(records, allowed_samples):
    if allowed_samples is None:
        return records
    filtered = {}
    for item, item_records in records.items():
        kept = [record for record in item_records if record_sample_id(record) in allowed_samples]
        if kept:
            filtered[item] = kept
    return filtered


def filter_pass_analysis_records(pre_records, post_records):
    pass_samples = pass_sample_ids_from_records(post_records)
    if pass_samples is None:
        return pre_records, post_records
    pre_pass_samples = pass_sample_ids_from_records(pre_records)
    if pre_pass_samples is not None:
        pass_samples = pass_samples & pre_pass_samples
    return (
        filter_records_by_sample_ids(pre_records, pass_samples),
        filter_records_by_sample_ids(post_records, pass_samples),
    )


def pre_cdf_values_for_item(pre_records, item, pass_samples=PASS_SAMPLE_IDS_AUTO):
    records = pre_records.get(item, [])
    if not records:
        return []
    if pass_samples is PASS_SAMPLE_IDS_AUTO:
        pass_samples = pass_sample_ids_from_records(pre_records)
    return [
        record["value"]
        for record in records
        if record.get("value") is not None
        and (pass_samples is None or record_sample_id(record) in pass_samples)
    ]


def rows_from_records(records, sort_by_sample=False):
    if not records:
        return []
    seed_records = max(records.values(), key=len)
    order = []
    row_map = {}
    for record in seed_records:
        sample = str(record.get("sample", "")).strip()
        if sample and sample not in row_map:
            order.append(sample)
            row_map[sample] = {
                "source_sample": sample,
                "join_key": record_sample_id(record),
                "bin": record.get("bin", ""),
                "items": {},
            }
    for item, item_records in records.items():
        for record in item_records:
            sample = str(record.get("sample", "")).strip()
            if not sample:
                continue
            if sample not in row_map:
                order.append(sample)
                row_map[sample] = {
                    "source_sample": sample,
                    "join_key": record_sample_id(record),
                    "bin": record.get("bin", ""),
                    "items": {},
                }
            if not row_map[sample].get("bin") and record.get("bin"):
                row_map[sample]["bin"] = record.get("bin", "")
            if not row_map[sample].get("join_key") and record_sample_id(record):
                row_map[sample]["join_key"] = record_sample_id(record)
            row_map[sample]["items"][item] = record
    rows = [row_map[sample] for sample in order]
    if sort_by_sample:
        rows.sort(key=lambda row: natural_key(row.get("source_sample", "")))
    return rows


def read_post_stage_rows(path, sort_by_sample=False):
    records = cached_item_records(path)
    return rows_from_records(records, sort_by_sample=sort_by_sample)


def post_history_files_by_readout(base_path, reliability_item, ft_temp, limit=3):
    post_dir = child_dir_containing(base_path, "post")
    groups = {}
    for path in data_files(post_dir):
        parsed = parse_post_file_name(path)
        if not parsed:
            continue
        # R-037: 대소문자·별칭(HTS=HTSL)을 흡수해야 HTSL 을 골랐을 때 HTS 파일이 잡힌다.
        if not reliability_item_equal(parsed["item"], reliability_item):
            continue
        if ft_temp and not (ft_temp_from_code(parsed["temp_code"]) == ft_temp or file_matches_ft_temp(path, ft_temp)):
            continue
        groups.setdefault(parsed["readout"], []).append(path)
    return sorted(groups.items(), key=lambda entry: readout_sort_key(entry[0]))[:limit]


def primary_post_records_for_readout(files):
    candidates = []
    for path in files or []:
        try:
            records = cached_item_records(path)
        except Exception:
            continue
        row_count = max((len(item_records) for item_records in records.values()), default=0)
        candidates.append((row_count, stage_sort_key(path), records))
    if not candidates:
        return {}
    max_count = max(count for count, _sort_key, _records in candidates)
    for count, _sort_key, records in sorted(candidates, key=lambda entry: entry[1]):
        if count == max_count:
            return records
    return {}


def build_post_readout_history(base_path, reliability_item, ft_temp, limit=3):
    labels = []
    values = {}
    pass_values = {}
    for readout, files in post_history_files_by_readout(base_path, reliability_item, ft_temp, limit):
        column = f"post_t{len(labels) + 1}"
        labels.append(readout)
        graph_records = primary_post_records_for_readout(files)
        pass_samples = pass_sample_ids_from_records(graph_records)
        for item, item_records in graph_records.items():
            for record in item_records:
                sample = record_sample_id(record)
                if not sample:
                    continue
                if pass_samples is not None and sample not in pass_samples:
                    continue
                value = record.get("value")
                status = spec_status(value, record.get("lower_limit"), record.get("upper_limit"))
                if status not in ("low", "high"):
                    pass_values.setdefault(item, {}).setdefault(sample, {})[column] = value
        try:
            sample_states, _merged_files = merged_fail_rows(files)
        except Exception:
            continue
        for sample, state in sample_states.items():
            stage_items = {
                item
                for stage in state.get("stages", [])
                for item in stage.get("items", {})
            }
            for item in stage_items:
                record = latest_record_for_sample_item(state, item)
                if record is None:
                    continue
                values.setdefault(item, {}).setdefault(str(sample), {})[column] = record.get("value")
    return {"labels": labels, "values": values, "pass_values": pass_values}

def apply_post_readout_history_to_payload(payload, post_history):
    if not post_history:
        return payload
    labels = list(post_history.get("labels") or [])[:3]
    payload["post_readout_labels"] = labels
    values = post_history.get("values") or {}
    pass_values = post_history.get("pass_values") or {}
    fail_mode = payload.get("analysis_mode") == "fail"
    for item, item_payload in (payload.get("items") or {}).items():
        all_item_values = values.get(item, {})
        detail_item_values = all_item_values
        allowed_samples = {
            str(detail.get("sample", "")).strip()
            for detail in item_payload.get("details", [])
            if str(detail.get("sample", "")).strip()
        }
        if allowed_samples:
            detail_item_values = {
                str(sample): sample_values
                for sample, sample_values in all_item_values.items()
                if str(sample).strip() in allowed_samples
            }
        graph_item_values = pass_values.get(item, {}) if fail_mode else detail_item_values
        item_payload["post_readout_labels"] = labels

        # Join post_t{index} onto detail rows first so post_readout_series_entry below can reuse them.
        for detail_key in ("details", "normal_details"):
            detail_rows = item_payload.get(detail_key, [])
            if not detail_rows:
                continue
            row_samples = {
                str(detail.get("sample", "")).strip()
                for detail in detail_rows
                if str(detail.get("sample", "")).strip()
            }
            row_item_values = all_item_values
            if row_samples:
                row_item_values = {
                    str(sample): sample_values
                    for sample, sample_values in all_item_values.items()
                    if str(sample).strip() in row_samples
                }
            for detail in detail_rows:
                sample_values = row_item_values.get(str(detail.get("sample", "")), {})
                for index in range(1, 4):
                    detail[f"post_t{index}"] = sample_values.get(f"post_t{index}")

        pass_diff_values = item_payload.get("pass_diff_values") or []
        # §S4(범위 축소판): 이 항목의 정상(pass) pre 스케일 — normal_details 가 있으면(fail
        # 모드) 그쪽이 왜곡되지 않은 pre 모집단이고, 없으면(pass 모드) details 자체가 그것.
        detail_source = item_payload.get("normal_details") or item_payload.get("details") or []
        pre_scale = robust_pre_scale([detail.get("pre_value") for detail in detail_source])
        item_payload["post_readout_values"] = [
            post_readout_series_entry(
                index, labels, graph_item_values, item_payload.get("details", []),
                fail_mode, pass_diff_values, pre_scale,
            )
            for index in range(1, 4)
        ]
    return payload


def round_for_wire(value, sig=6):
    # UI only ever displays these via fmt()'s toPrecision(6) (see fmt() in the embedded script),
    # so shipping full float64 precision over the wire is pure payload bloat with no display
    # benefit. Rounds to `sig` significant digits instead of raw round(value, n) since these
    # per-point diff/mea_s/diff_s values span several orders of magnitude.
    if value is None or value == 0 or not math.isfinite(value):
        return value
    digits = sig - int(math.floor(math.log10(abs(value)))) - 1
    return round(value, digits)


def post_readout_series_entry(index, labels, graph_item_values, detail_rows, fail_mode, pass_diff_values, pre_scale=None):
    # detail_rows already carry sample/pre_value/post_t{index} (joined by the caller), so the
    # per-point diff/mea_s/diff_s are written back onto those same dicts instead of a separate
    # "points" array -- duplicating sample/pre_value/post_value per point blew up payload size
    # by ~44% on the 1000-item/2900-detail-row perf fixture (see v5_perf_bench.py results).
    key = f"post_t{index}"
    label = labels[index - 1] if index - 1 < len(labels) else f"T{index}"
    values = [
        value
        for value in (finite_number(sample_values.get(key)) for sample_values in graph_item_values.values())
        if value is not None
    ]
    post_mean, post_sigma = vector_stats(values)

    # Raw per-row diff ((post-pre)/abs(pre)) is NOT serialized here: it is a pure, population-independent
    # ratio the frontend can rebuild bit-for-bit from pre_value/post_t{n} (both already on the row)
    # via diffFromPre(), which is exactly diff_ratio()'s formula. This is the doc's explicit "pure
    # display/axis-range calculations may remain" carve-out -- unlike mea_s/diff_s below, which
    # depend on a population mean/sigma choice (the actual source of the original bug) and must
    # stay backend-authoritative. Skipping it here saved ~1/3 of this series' payload cost.
    rows_with_value = []
    diffs = []
    for detail in detail_rows:
        post_value = finite_number(detail.get(key))
        if post_value is None:
            continue
        pre_value = finite_number(detail.get("pre_value"))
        diff = diff_ratio(pre_value, post_value, pre_scale=pre_scale)
        rows_with_value.append((detail, post_value, diff))
        diffs.append(diff)

    # Matches the frontend's existing special case: for fail-mode post_t1, the diff
    # population is the item's own pass-baseline diffs, not this series' own points.
    if fail_mode and key == "post_t1":
        diff_population = pass_diff_values
    else:
        diff_population = [diff for diff in diffs if diff is not None]
    diff_mean, diff_sigma = vector_stats(diff_population)

    post_value_list = [post_value for _, post_value, _ in rows_with_value]
    mea_s_list = vector_sigmas(post_value_list, post_mean, post_sigma)
    diff_s_list = vector_sigmas(diffs, diff_mean, diff_sigma)
    # Short keys (m{n}/d{n} instead of post_t{n}_mea_s/post_t{n}_diff_s): these two fields alone are
    # written onto ~2.9M detail rows on the perf fixture, so key-name length is a direct payload
    # size lever (see v5_bytes_quick.py measurements: shortening these closed the last ~2.4pp gap
    # to the +10% budget).
    for (detail, _, diff), mea_s, diff_s in zip(rows_with_value, mea_s_list, diff_s_list):
        detail[f"m{index}"] = to_jsonable(round_for_wire(mea_s))
        detail[f"d{index}"] = to_jsonable(round_for_wire(diff_s)) if diff is not None else None

    return {
        "key": key,
        "label": label,
        "values": [to_jsonable(value) for value in values],
        "stats": {
            "mean": to_jsonable(post_mean),
            "sigma": to_jsonable(post_sigma),
            "diff_mean": to_jsonable(diff_mean),
            "diff_sigma": to_jsonable(diff_sigma),
            "n": len(values),
        },
    }

def has_base_analysis_selection(selection):
    required = ["device", "ver", "purpose", "lot"]
    return all(selection.get(field, "").strip() for field in required)


def has_complete_detail_selection(selection):
    return all(selection.get(field, "").strip() for field in ("item", "readout", "ft_temp"))


def normalize_analysis_selection(selection):
    normalized = dict(selection or {})
    if has_base_analysis_selection(normalized) and not has_complete_detail_selection(normalized):
        for field in ("item", "readout", "ft_temp"):
            normalized[field] = ""
    return normalized


def is_total_analysis_selection(selection):
    if not has_base_analysis_selection(selection):
        return False
    return not has_complete_detail_selection(selection)


def temp_sort_key(value):
    order = {"Room": 0, "Hot": 1, "Cold": 2}
    return order.get(value, 99), value


def reliability_sort_key(value):
    upper = value.upper()
    ordered = {item.upper(): index for index, item in enumerate(RELIABILITY_ITEMS)}
    return ordered.get(upper, 99), upper


def total_analysis_combinations(selection):
    # §W0: 조합 키에서 readout 을 뺀다 - 판정은 "분석 시점 기준 마지막 Read-out" 하나로만
    # 한다. T0~T3 (post_history) 는 추세 비교용일 뿐 판정에는 쓰지 않는다.
    base_path = selected_data_path(selection)
    post_dir = child_dir_containing(base_path, "post")
    groups = {}
    filename_warnings = []
    for path in data_files(post_dir):
        parsed = parse_post_file_name(path)
        if not parsed:
            continue
        if parsed.get("readout_missing"):
            filename_warnings.append({
                "file": os.path.basename(path),
                "reason": "readout_not_found",
                "used": parsed["readout"],
            })
        temps = file_ft_temps(path)
        if not temps:
            temp = ft_temp_from_code(parsed["temp_code"])
            temps = [temp] if temp else []
        for temp in temps:
            # R-037: 조합 키를 화면 표기로 맞춘다. 이 이름이 그대로 row["reliability_item"]
            # 과 item_counts 의 키가 되므로, 여기서 어긋나면 필터 바가 그 항목을 못 찾는다.
            key = (canonical_reliability_item(parsed["item"]), temp)
            groups.setdefault(key, {}).setdefault(parsed["readout"], []).append(path)
    combos = []
    for (item, ft_temp), readout_files in groups.items():
        # post_history_files_by_readout() 와 동일하게 readout_sort_key 로 정렬해
        # "마지막 회차"를 고른다 (재사용: 같은 정렬 기준을 두 곳에서 어긋나지 않게 유지).
        readout_history = sorted(readout_files.keys(), key=readout_sort_key)
        judged_readout = readout_history[-1]
        combos.append({
            "item": item,
            "readout": judged_readout,
            "judged_readout": judged_readout,
            "readout_history": readout_history,
            "ft_temp": ft_temp,
            "post_files": sorted(readout_files[judged_readout], key=stage_sort_key),
        })
    combos.sort(key=lambda row: (reliability_sort_key(row["item"]), temp_sort_key(row["ft_temp"])))
    # R-037: 화면 목록(RELIABILITY_ITEMS)에 없는 이름은 필터 바에 칩이 안 생겨서
    # 그 데이터가 화면에서 사라진다. 조용히 넘어가지 말고 경고로 띄운다.
    known = {name.upper() for name in RELIABILITY_ITEMS}
    for name in sorted({combo["item"] for combo in combos}):
        if name.upper() not in known:
            filename_warnings.append({"file": "", "reason": "unknown_reliability_item", "used": name})
    return base_path, combos, filename_warnings


def pre_file_for_total_combo(base_path, ft_temp, include_pre):
    if not include_pre:
        return None
    pre_dir = child_dir_containing(base_path, "pre")
    pre_files = [path for path in data_files(pre_dir) if file_matches_ft_temp(path, ft_temp)]
    if not pre_files:
        raise ValueError(f"No {ft_temp} Pre data file was found in 00_Pre.")
    return pre_files[-1]


def total_item_key(reliability_item, ft_temp, readout, item):
    raw = json.dumps([reliability_item, ft_temp, readout, item], ensure_ascii=False)
    suffix = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return f"{item}__{suffix}"


def decorate_combo_payload(payload, reliability_item, ft_temp, readout, readout_history=None):
    history = readout_history or [readout]
    # R-038/R-040: 병합에서 조합(신뢰성 항목 x 온도) 단위로 인구조사를 묶는 키.
    payload["reliability_item"] = reliability_item
    payload["ft_temp"] = ft_temp
    # R-083: 판정에 쓴 Read-out 을 payload 에도 올린다. 지금까지는 행에만 달려 있어서
    # Fail 이 하나도 없는 조합(행이 없는 조합)의 Read-out 을 읽을 길이 없었다.
    payload["judged_readout"] = readout
    key_by_item = {}
    for row in payload.get("results", []):
        original_item = row.get("item", "")
        key = total_item_key(reliability_item, ft_temp, readout, original_item)
        key_by_item[original_item] = key
        row["item_key"] = key
        row["reliability_item"] = reliability_item
        row["ft_temp"] = ft_temp
        row["readout"] = readout
        row["judged_readout"] = readout
        row["readout_history"] = history
    for row in payload.get("selected_summary", []):
        original_item = row.get("item", "")
        key = key_by_item.get(original_item) or total_item_key(reliability_item, ft_temp, readout, original_item)
        key_by_item[original_item] = key
        row["item_key"] = key
        row["reliability_item"] = reliability_item
        row["ft_temp"] = ft_temp
        row["readout"] = readout
        row["judged_readout"] = readout
        row["readout_history"] = history
    decorated_items = {}
    for original_item, item_payload in (payload.get("items") or {}).items():
        key = key_by_item.get(original_item) or total_item_key(reliability_item, ft_temp, readout, original_item)
        enriched = dict(item_payload)
        enriched["item"] = original_item
        enriched["item_key"] = key
        enriched["reliability_item"] = reliability_item
        enriched["ft_temp"] = ft_temp
        enriched["readout"] = readout
        enriched["judged_readout"] = readout
        enriched["readout_history"] = history
        decorated_items[key] = enriched
    payload["items"] = decorated_items
    # R-036: 게이트 집계(shift_gate / fail_gate)는 조합 단위에서 "항목 이름" 으로 키가 잡혀
    # 있다. 전체 분석에서는 위에서 행의 item_key 를 "{item}__{sha1[:10]}" 로 다시 발급하므로,
    # 게이트만 옛 키로 남으면 프런트가 itemKey(row) 로 찾을 때 전부 빗나가 기준 탭
    # (스펙 대비 / Marginal 제외)이 아무것도 안 접는다. 같은 key_by_item 표로 맞춰준다.
    for gate_name in ("shift_gate", "fail_gate"):
        gate = payload.get(gate_name)
        if not isinstance(gate, dict) or not gate.get("items"):
            continue
        rekeyed = {}
        for original_item, counts in gate["items"].items():
            key = key_by_item.get(original_item) or total_item_key(
                reliability_item, ft_temp, readout, original_item
            )
            rekeyed[key] = counts
        gate["items"] = rekeyed
    for row in payload.get("over_sigma", []):
        row["reliability_item"] = reliability_item
        row["ft_temp"] = ft_temp
        row["readout"] = readout
        row["judged_readout"] = readout
        row["readout_history"] = history
        row["items"] = [key_by_item.get(item, item) for item in row.get("items", [])]
    # R-053: 유형별 유닛 행도 over_sigma 와 같은 조건 필드를 달아야 화면 필터가 먹는다.
    for row in (payload.get("unit_types") or {}).get("rows", []):
        row["reliability_item"] = reliability_item
        row["ft_temp"] = ft_temp
        row["readout"] = readout
    # R-064 보완: 항목 단위 유형 행은 항목 키까지 다시 발급해야 itemKey(row) 와 맞는다.
    for row in (payload.get("item_types") or {}).get("rows", []):
        original_item = row.get("item", "")
        row["item"] = key_by_item.get(original_item) or total_item_key(
            reliability_item, ft_temp, readout, original_item
        )
        row["reliability_item"] = reliability_item
        row["ft_temp"] = ft_temp
        row["readout"] = readout
    # R-067: 전체 항목 목록도 같은 규칙으로 키를 발급한다.
    for row in payload.get("all_items", []):
        original_item = row.get("item", "")
        row["item_key"] = key_by_item.get(original_item) or total_item_key(
            reliability_item, ft_temp, readout, original_item
        )
        row["reliability_item"] = reliability_item
        row["ft_temp"] = ft_temp
        row["readout"] = readout
    return payload


def merge_combo_payloads(combo_payloads, mode):
    merged = {
        "results": [],
        "selected_summary": [],
        "over_sigma": [],
        "select_count": 0,
        "items": {},
        "analysis_mode": mode,
        "total_analysis": True,
        "total_reliability_items": [],
        "total_ft_temps": [],
        # R-083: Summary 의 Duration 칸은 "판정에 쓴 Read-out" 이다. Fail 이 하나도 없는
        # 항목은 selected_summary 에 행이 없어 거기서 못 읽으므로 조합 정보를 따로 싣는다.
        "total_conditions": [],
        "message": "",
    }
    reliability_seen = []
    temp_seen = []
    for payload in combo_payloads:
        if payload.get("reliability_item"):
            merged["total_conditions"].append({
                "item": payload.get("reliability_item"),
                "ft_temp": payload.get("ft_temp"),
                "readout": payload.get("judged_readout") or payload.get("readout") or "",
            })
        merged["results"].extend(payload.get("results", []))
        merged["selected_summary"].extend(payload.get("selected_summary", []))
        merged["over_sigma"].extend(payload.get("over_sigma", []))
        merged["select_count"] += payload.get("select_count", 0) or 0
        merged["items"].update(payload.get("items", {}))
        # R-026: 조합별 게이트 집계를 항목 단위로 합친다. 같은 항목이 여러 조합에 나오면
        # 각 조합의 kept/folded 를 더한다 — 한 조합에서라도 남으면 목록에 남아야 한다.
        combo_gate = payload.get("shift_gate") or {}
        if combo_gate.get("items"):
            merged.setdefault("shift_gate", {"tau": combo_gate.get("tau", SPEC_GATE_TAU), "items": {}})
            for item_key, counts in combo_gate["items"].items():
                agg = merged["shift_gate"]["items"].setdefault(
                    item_key, {"kept": 0, "folded": 0, "kept_samples": []}
                )
                agg["kept"] += counts.get("kept", 0) or 0
                agg["folded"] += counts.get("folded", 0) or 0
                agg["kept_samples"].extend(counts.get("kept_samples") or [])   # R-038
        # R-036: fail_gate 는 합치는 코드가 아예 없어서 전체 분석 fail 결과에는
        # 키 자체가 실리지 않았다 -> failGateOn() 이 항상 false. kept 는 샘플 번호
        # 목록이므로 더하지 말고 이어붙인다.
        combo_fail_gate = payload.get("fail_gate") or {}
        if combo_fail_gate.get("items"):
            merged.setdefault("fail_gate", {
                "excluded_type": combo_fail_gate.get("excluded_type", FAIL_MARGINAL_TYPE),
                # R-061: 제외 유형 목록도 같이 올린다 (조건마다 같은 값이다).
                "excluded_types": list(combo_fail_gate.get("excluded_types")
                                       or [combo_fail_gate.get("excluded_type", FAIL_MARGINAL_TYPE)]),
                "items": {},
            })
            for item_key, counts in combo_fail_gate["items"].items():
                agg = merged["fail_gate"]["items"].setdefault(
                    item_key, {"kept": [], "folded": 0, "folded_by_type": {}})
                agg["kept"].extend(counts.get("kept") or [])
                agg["folded"] += counts.get("folded", 0) or 0
                for type_name, count in (counts.get("folded_by_type") or {}).items():
                    agg["folded_by_type"][type_name] = agg["folded_by_type"].get(type_name, 0) + count
        # R-053: 유형별 유닛 행은 조건 필드를 달고 오므로 이어붙이기만 하면 된다.
        # 유닛 수는 화면에서 조합 단위로 Set 을 만들어 세므로 중복 걱정이 없다.
        combo_types = payload.get("unit_types") or {}
        if combo_types.get("rows"):
            agg_types = merged.setdefault("unit_types", {"order": [], "rows": []})
            for name in combo_types.get("order") or []:
                if name not in agg_types["order"]:
                    agg_types["order"].append(name)
            agg_types["rows"].extend(combo_types["rows"])
        # R-064 보완 / R-067: 항목 단위 유형 행과 전체 항목 목록도 이어붙인다.
        # R-061 때 excluded_types 를 여기서 빠뜨려 전체 분석 배지가 달라졌던 전례가 있다.
        combo_item_types = payload.get("item_types") or {}
        if combo_item_types.get("rows"):
            merged.setdefault("item_types", {"rows": []})["rows"].extend(combo_item_types["rows"])
        if payload.get("all_items"):
            merged.setdefault("all_items", []).extend(payload["all_items"])
        # R-073: 조합 중 하나라도 Pre 없이 돌았으면 Pre 비교 기능을 쓸 수 없다.
        if not payload.get("include_pre", True):
            merged["include_pre"] = False
        else:
            merged.setdefault("include_pre", True)
        for row in payload.get("results", []):
            rel = row.get("reliability_item", "")
            temp = row.get("ft_temp", "")
            if rel and rel not in reliability_seen:
                reliability_seen.append(rel)
            if temp and temp not in temp_seen:
                temp_seen.append(temp)
    merged["results"].sort(key=lambda row: (
        reliability_sort_key(row.get("reliability_item", "")),
        temp_sort_key(row.get("ft_temp", "")),
        readout_sort_key(row.get("readout", "")),
        natural_key(row.get("test_number", "")),
        row.get("item", ""),
    ))
    merged["selected_summary"].sort(key=lambda row: (
        reliability_sort_key(row.get("reliability_item", "")),
        temp_sort_key(row.get("ft_temp", "")),
        readout_sort_key(row.get("readout", "")),
        natural_key(row.get("test_number", "")),
        row.get("item", ""),
    ))
    merged["total_reliability_items"] = sorted(reliability_seen, key=reliability_sort_key)
    merged["total_ft_temps"] = sorted(temp_seen, key=temp_sort_key)
    merged["message"] = f"Total Analysis completed. Conditions {len(combo_payloads)}, Items {len(merged['selected_summary'])}"
    if mode == "pass":
        summary_counts = {"total_items": 0, "select": 0, "ok": 0, "not_evaluated": 0, "insufficient_n": 0}
        excluded_seen = {}
        item_counts_by_item = {}
        for payload in combo_payloads:
            counts = payload.get("summary_counts") or {}
            for key in ("total_items", "select", "ok", "not_evaluated", "insufficient_n"):
                summary_counts[key] += counts.get(key, 0) or 0
            for excl in payload.get("excluded_items", []):
                excluded_seen[(excl.get("item"), excl.get("unit"))] = excl
            for entry in payload.get("item_counts", []):
                item = entry.get("reliability_item", "")
                agg = item_counts_by_item.setdefault(item, {"reliability_item": item, "select": 0, "total": 0})
                agg["select"] += entry.get("select", 0) or 0
                agg["total"] += entry.get("total", 0) or 0
        summary_counts["excluded"] = len(excluded_seen)
        for item in RELIABILITY_ITEMS:
            item_counts_by_item.setdefault(item, {"reliability_item": item, "select": 0, "total": 0})
        merged["summary_counts"] = summary_counts
        merged["excluded_items"] = sorted(excluded_seen.values(), key=lambda row: natural_key(row.get("item", "")))
        merged["item_counts"] = sorted(
            item_counts_by_item.values(),
            key=lambda row: (reliability_sort_key(row["reliability_item"]), row["reliability_item"]),
        )
    elif mode == "fail":
        sample_counts = {"total": 0, "fail": 0, "pass": 0}
        item_counts_by_item = {}
        for payload in combo_payloads:
            counts = payload.get("sample_counts") or {}
            for key in ("total", "fail", "pass"):
                sample_counts[key] += counts.get(key, 0) or 0
            for entry in payload.get("item_counts", []):
                item = entry.get("reliability_item", "")
                agg = item_counts_by_item.setdefault(item, {"reliability_item": item, "select": 0, "total": 0})
                agg["select"] += entry.get("select", 0) or 0
                agg["total"] += entry.get("total", 0) or 0
        for item in RELIABILITY_ITEMS:
            item_counts_by_item.setdefault(item, {"reliability_item": item, "select": 0, "total": 0})
        merged["sample_counts"] = sample_counts
        merged["item_counts"] = sorted(
            item_counts_by_item.values(),
            key=lambda row: (reliability_sort_key(row["reliability_item"]), row["reliability_item"]),
        )
    if merged.get("unit_types"):
        # 조합마다 나온 유형이 달라 order 가 섞인다 — 정해진 심각도 순서로 다시 세운다.
        if mode == "fail":
            rank = lambda name: FAIL_TYPE_PRIORITY.get(name, 99)
        else:
            canonical = SELECT_TYPE_ORDER + ["기타"]
            rank = lambda name: canonical.index(name) if name in canonical else 99
        merged["unit_types"]["order"].sort(key=lambda name: (rank(name), name))
    merge_unit_counts(merged, combo_payloads)
    return merged


def merge_unit_counts(merged, combo_payloads):
    """조합(신뢰성 항목 x 온도)별 인구조사를 그대로 싣고, 항목 단위 대표값도 만든다 (R-040).

    온도는 같은 유닛의 재측정이라 더하면 안 되고, DEVICE_ID 품질이 고르지 않아
    합집합도 못 쓴다(unit_census_from_records 주석 참조). 그래서 조합별 수를 그대로
    두고 화면이 FT TEMP 필터에 맞춰 고르게 한다. by_reliability 는 필터가 없을 때
    쓰는 대표값 — 유닛이 가장 많은 온도를 그 항목의 "시험 투입 수량"으로 본다.
    """
    by_condition = {}
    for payload in combo_payloads:
        counts = payload.get("unit_counts") or {}
        if not counts:
            continue
        key = f"{payload.get('reliability_item') or ''}||{payload.get('ft_temp') or ''}"
        prev = by_condition.get(key)
        # 같은 조합이 여러 리드아웃으로 오면 유닛이 가장 많은 회차(=이탈 전)를 쓴다.
        if not prev or (counts.get("total", 0) or 0) > (prev.get("total", 0) or 0):
            by_condition[key] = dict(counts)
    by_reliability = {}
    for key, counts in by_condition.items():
        item = key.split("||", 1)[0]
        prev = by_reliability.get(item)
        if not prev or (counts.get("total", 0) or 0) > (prev.get("total", 0) or 0):
            by_reliability[item] = dict(counts)
    merged["unit_counts"] = {
        "total": sum(entry.get("total", 0) or 0 for entry in by_reliability.values()),
        "fail": sum(entry.get("fail", 0) or 0 for entry in by_reliability.values()),
        "pass": sum(entry.get("pass", 0) or 0 for entry in by_reliability.values()),
        "by_reliability": by_reliability,
        "by_condition": by_condition,
    }


def stage_sort_key(path):
    name = os.path.basename(path).casefold()
    if re.search(r"\b(3rd|third|3차)\b|3rd|third|3차", name):
        stage = 3
    elif re.search(r"\b(2nd|second|2차)\b|2nd|second|2차", name):
        stage = 2
    elif re.search(r"\b(1st|first|1차)\b|1st|first|1차", name):
        stage = 1
    elif "retest" in name or "r/t" in name:
        stage = 1
    else:
        stage = 0
    return (stage, natural_key(name))


def stage_history_from_records(records):
    """records(item -> [record,...], 파일 하나를 raw 파싱한 결과)에서 같은 물리적
    행(row_index)에 속한 항목별 레코드를 하나의 occurrence 로 묶고, join_key
    (record_sample_id — DEVICE_ID 우선) 별로 등장 순서를 보존한 재시험 이력을 만든다.

    §S6: 실제 데이터는 재시험이 별도 파일이 아니라 같은 파일 안에서 Serial # 가
    반복되는 행으로 나타난다 (CLAUDE.md §3-4). bin 은 행 단위 메타데이터라 그 행에
    속한 모든 item 레코드에서 동일한 값이므로, 그 행을 처음 만든 레코드의 bin 을
    그대로 쓰면 된다(항목 간 뒤섞임 없음).
    """
    rows_by_index = {}
    for item, item_records in records.items():
        for record in item_records:
            row_index = record.get("row_index")
            sample = str(record.get("sample", "")).strip()
            if row_index is None or not sample:
                continue
            row = rows_by_index.get(row_index)
            if row is None:
                row = {
                    "source_sample": sample,
                    "join_key": record_sample_id(record),
                    "bin": record.get("bin", ""),
                    "items": {},
                }
                rows_by_index[row_index] = row
            elif not row.get("join_key") and record_sample_id(record):
                row["join_key"] = record_sample_id(record)
            row["items"][item] = record
    history = {}
    for row_index in sorted(rows_by_index):
        row = rows_by_index[row_index]
        key = row.get("join_key") or row.get("source_sample")
        if not key:
            continue
        history.setdefault(key, []).append(row)
    return history


def sample_states_from_history(history_by_key):
    """stage_history_from_records() 의 결과(join_key -> 등장 순서 보존 occurrence 리스트)를
    merged_fail_rows() 가 쓰는 sample_states 형태로 변환한다. 실데이터 파일 없이도
    단위 테스트할 수 있도록 순수 함수로 분리했다 (§S6).

    대표 측정값 = 마지막 occurrence (요구사항 1, 기존 동작 유지).
    Bin 출처 통일: 이전에는 Bin=첫 회차, 측정값=마지막 회차로 출처가 어긋났다
    (CLAUDE.md §3-4). 대표 측정값이 마지막 회차이므로 Bin 도 마지막 회차로 통일한다.
    """
    sample_states = {}
    ordered_keys = sorted(
        history_by_key,
        key=lambda key: natural_key(history_by_key[key][0].get("source_sample", "")),
    )
    for key in ordered_keys:
        occurrences = history_by_key[key]
        first = occurrences[0]
        last = occurrences[-1]
        sample = str(last.get("source_sample", "")).strip() or key
        stages = [
            {
                "name": "FT" if index == 0 else f"Retest {index}",
                "items": occ["items"],
                "bin": occ.get("bin", ""),
                "spec_fail": row_has_spec_fail(occ),
            }
            for index, occ in enumerate(occurrences)
        ]
        sample_states[sample] = {
            "sample": sample,
            "serial": sample,
            "join_key": key,
            "final_bin": last.get("bin", ""),
            "final_spec_fail": row_has_spec_fail(last),
            "final_pass": row_is_pass(last),
            # 1회차 fail -> 마지막 회차 Bin1 로 회복 = Intermittent (NOTES.md P0 확정 요구사항 2).
            "is_intermittent": (not bin_is_pass(first.get("bin", ""))) and bin_is_pass(last.get("bin", "")),
            "stages": stages,
        }
    return sample_states


def merged_fail_rows(post_files):
    if not post_files:
        raise ValueError("No Post data file was found.")
    files = sorted(post_files, key=stage_sort_key)
    primary_records = cached_item_records(files[0])
    history_by_key = stage_history_from_records(primary_records)
    sample_states = sample_states_from_history(history_by_key)
    previous_retest_samples = [
        sample
        for sample in sorted(sample_states, key=natural_key)
        if not bin_is_pass(sample_states[sample].get("final_bin", ""))
    ]
    if len(files) == 1:
        return sample_states, files
    for stage_index, path in enumerate(files[1:], start=1):
        rows = read_post_stage_rows(path, sort_by_sample=False)
        next_retest_samples = []
        for sample, row in zip(previous_retest_samples, rows):
            state = sample_states.get(sample)
            if not state:
                continue
            state["final_bin"] = row.get("bin", "")
            state["final_spec_fail"] = row_has_spec_fail(row)
            state["final_pass"] = row_is_pass(row)
            state["stages"].append({"name": f"Retest {stage_index}", "items": row["items"], "bin": row.get("bin", ""), "spec_fail": row_has_spec_fail(row)})
            if not bin_is_pass(row.get("bin", "")):
                next_retest_samples.append(sample)
        previous_retest_samples = next_retest_samples
        if not previous_retest_samples:
            break
    return sample_states, files


def latest_record_for_sample_item(state, item):
    latest = None
    for stage in state.get("stages", []):
        record = stage.get("items", {}).get(item)
        if record is not None:
            latest = record
    return latest


def item_history_for_sample(state, item):
    history = []
    for index, stage in enumerate(state.get("stages", [])):
        record = stage.get("items", {}).get(item)
        if record is not None:
            history.append((index, record))
    return history


def fail_type_for_detail(
    initial_record, history, value, lower_limit, upper_limit, mea_s, diff_s,
    n, sigma, mean, diff_n=None, diff_sigma=None, diff_mean=None,
    mea_threshold=_UNSET, diff_threshold=_UNSET, unit_recovered=False,
    shape_verdict=None,
):
    # 분류 우선순위(암묵적이던 순서를 명시): Intermittent -> Unstable -> Excessive ->
    # Slight -> Tail. §S6b.
    #   Intermittent: 유닛 레벨. 1회차 fail, 마지막 회차 Bin pass (unit_recovered ==
    #     state["is_intermittent"], bin_sequence 기준) -- 유닛이 최종적으로 살아났으므로
    #     벤치(FA) 대상에서 제외한다.
    #   Unstable: 항목(item) 레벨. 유닛은 최종 fail 이지만 이 항목의 회차별 spec_status 가
    #     fail -> pass -> fail 로 오간다 -- 스펙 경계에서 불안정하다는 신호라 벤치 대상,
    #     오히려 주목해야 한다.
    # 유닛이 회복했다면(unit_recovered) 그게 더 상위 사실이므로 Intermittent 가 우선이고,
    # 이 항목이 개별적으로 flip-flop 했는지는 더 따지지 않는다(Bin pass 는 그 회차의 모든
    # 항목이 스펙 안이라는 뜻이라 항상 참이 된다).
    # R-061(shape): 재시험 축을 하나로 합친다. FT 에서 Fail 난 유닛을 모아 최대 3 회
    # 재시험하는데, 소켓 컨택 문제로도 뒤집히므로 T1<->T2<->T3 사이의 Pass/Fail 변화
    # 자체는 신호가 아니다 (Eden 님 확인 2026-10-17). 의미 있는 것은 최종 결과뿐 —
    # 재시험에서 살아난 유닛을 "Unstable" 하나로 묶고, 항목 단위 fail->pass->fail
    # 오락가락 판정(옛 Unstable)은 두지 않는다.
    if TAIL_SHAPE_MODE == "shape":
        if unit_recovered:
            return "Unstable"
    else:
        if unit_recovered:
            return "Intermittent"
        initial_failed = initial_record is not None and spec_status(
            initial_record.get("value"), initial_record.get("lower_limit"), initial_record.get("upper_limit")
        ) in ("low", "high")
        if initial_failed:
            for stage_index, record in history:
                if stage_index == 0:
                    continue
                if spec_status(record.get("value"), record.get("lower_limit"), record.get("upper_limit")) == "pass":
                    return "Unstable"
    if spec_margin_ratio(value, lower_limit, upper_limit) >= 0.01:
        return "Excessive"
    # R-043: 분포 형상 모드. Excessive 까지의 우선순위는 그대로 두고(이탈률 1% 이상은
    # 형상과 무관하게 Excessive), 그 아래를 항목 단위 형상 판정으로 대체한다.
    # 호출부가 항목마다 한 번 계산해 넘겨 준다 — 유닛마다 다시 재지 않는다.
    # R-061: 출력은 Tail / Separated 두 가지뿐이다. Slight 는 Separated 와 같은 뜻
    # (집단에서 떨어져 나온 개체)이라 흡수했고, Shift 는 tail_shape_verdict 에서
    # Separated 로 보낸다. 판정할 근거가 없으면(이탈 없음 등) 보수적으로 Separated.
    if TAIL_SHAPE_MODE == "shape":
        return shape_verdict or "Separated"
    # mea/diff 를 독립적으로 flag_result 로 평가 — pass 모집단(n, sigma, mean)의 Grubbs 임계값
    # 기준. §S3. mea_threshold/diff_threshold 를 넘기면(호출부가 루프 밖에서 한 번만 계산해둔
    # 값) grubbs_critical 재계산을 건너뛴다 — §S3 후속(성능).
    mea_status = flag_result(mea_s, None, n, sigma=sigma, mean=mean, mea_threshold=mea_threshold)
    diff_status = (
        flag_result(None, diff_s, n, sigma=sigma, mean=mean, diff_n=diff_n, diff_sigma=diff_sigma, diff_mean=diff_mean,
                    diff_threshold=diff_threshold)
        if diff_n is not None else None
    )
    if mea_status == "SELECT" and diff_status == "SELECT":
        return "Slight"
    return "Tail"


# Shift(집단 이동)·Separated(분리된 이상)는 R-043 형상 모드에서만 나온다. 기존 유형끼리의
# 상대 순서는 그대로라 legacy 모드의 worst_fail_type 결과는 변하지 않는다.
# Slight 와 Separated 는 같은 뜻이라 같은 순위다 (판정 경로만 Grubbs z / 분포 Gap 으로
# 다르고, 두 모드가 각자 한쪽만 내므로 실제로 같이 나오는 일은 없다). R-061 에서
# Shift 를 없앴다 — 집단 이동도 "꼬리가 아니다" 라는 점에서 Separated 와 같은 취급이다.
FAIL_TYPE_PRIORITY = {"Intermittent": 0, "Unstable": 1, "Excessive": 2,
                      "Slight": 3, "Separated": 3, "Tail": 4}

# R-032: Fail 목록에서 접을 "Marginal" 의 정의 — fail_type 이 Tail 인 건.
# Tail 은 fail_type_for_detail() 의 마지막 분기, 즉 규격은 벗어났지만 이탈량이 1% 미만
# (Excessive 아님)이고 Mea_S·Diff_S 가 함께 임계를 넘지도 않은(Slight 아님) 건이다.
# 신뢰성 시험 후에는 열화로 모집단 전체가 이동하는데, 그때 원래 규격 경계에 있던 유닛이
# 딸려 넘어간 경우가 여기 모인다 — 혼자 유독 많이 움직여서 넘어간 것과 구분해야 한다.
# 실측(Test Data, 상세 24건): Tail 17건의 이탈/스펙폭 중앙 0.500%, Diff_S 임계 초과는 1건뿐.
# (Excessive 32.667% · Slight 13.000% 와 자릿수가 다르다.)
FAIL_MARGINAL_TYPE = "Tail"


def bench_excluded_types():
    """벤치(FA) 검토에서 빼는 fail_type 들.

    legacy 는 Tail(Marginal) 하나뿐이다 — 기존 동작 그대로다.
    shape 는 Unstable 을 더한다: 재시험에서 최종 Pass 한 유닛이라 FA 대상이 아니다.
    (옛 Intermittent 는 주석에 "벤치에서 제외한다" 고 적혀 있었지만 실제로는
     fail_gate 가 Tail 만 걸러서 벤치에 포함되고 있었다 — R-061 에서 바로잡는다.)
    """
    if TAIL_SHAPE_MODE == "shape":
        return ("Tail", "Unstable")
    return (FAIL_MARGINAL_TYPE,)


def fail_marginal_gate(item_payloads):
    """항목별로 Marginal 이 아닌 fail 샘플 목록과 접히는 건수. payload 최상위 키로 나간다.

    kept 를 샘플 번호 목록으로 주는 이유: 프런트가 이 하나로 세 곳을 다 처리한다 —
    항목 기준 표(kept 가 비면 항목을 접는다), 샘플 기준 표(각 샘플에서 어떤 항목이 남는지),
    요약 숫자(kept 합계). 상세 표는 행마다 fail_type 이 있어 프런트가 직접 거른다.

    최상위 키인 이유는 shift_gate 와 같다 — 골든 스냅샷 비교 대상(results /
    selected_summary / over_sigma / items[].details)에 필드를 늘리면 회귀가 깨진다.
    """
    excluded = bench_excluded_types()
    items = {}
    for item, item_payload in item_payloads.items():
        kept, folded = [], 0
        folded_by_type = {}
        for detail in item_payload.get("details") or []:
            fail_type = detail.get("fail_type")
            if not fail_type:
                continue
            if fail_type in excluded:
                folded += 1
                # R-061: 접힌 이유가 두 가지(꼬리 / 재시험 회복)라 따로 센다 —
                # 한 숫자로 뭉치면 화면에서 둘을 구분할 수 없다.
                folded_by_type[fail_type] = folded_by_type.get(fail_type, 0) + 1
            else:
                kept.append(detail.get("sample"))
        items[item] = {"kept": kept, "folded": folded, "folded_by_type": folded_by_type}
    return {"excluded_type": FAIL_MARGINAL_TYPE,
            "excluded_types": list(excluded), "items": items}


SELECT_TYPE_ORDER = ["Measured + Delta", "Measured", "Delta"]


def _over_threshold(value, threshold):
    try:
        return threshold is not None and abs(float(value)) > float(threshold)
    except (TypeError, ValueError):
        return False


def _unit_type_payload(worst, order):
    """샘플 -> 유형 표를 표시용 최상위 키 모양으로 바꾼다 (R-053).

    최상위 키인 이유는 fail_gate / shift_gate 와 같다 — 골든 스냅샷 비교 대상
    (results / selected_summary / over_sigma / items[].details)에 필드를 늘리면
    회귀가 깨진다.

    rows 에는 sample 과 type 만 담는다. 조건(reliability_item / ft_temp)은 전체 분석
    태깅 단계에서 over_sigma 와 똑같이 붙으므로, 화면의 신뢰성 항목·온도 필터가
    그대로 먹는다. order 는 실제로 나온 유형만, 심각한 순서로 남긴다.
    """
    present = {name for name in worst.values()}
    seen = [name for name in order if name in present]
    seen += sorted(name for name in present if name not in order)
    index = {name: pos for pos, name in enumerate(seen)}
    rows = [{"sample": sample, "type": name} for sample, name in worst.items()]
    rows.sort(key=lambda row: (index.get(row["type"], 99), natural_key(str(row["sample"]))))
    return {"order": seen, "rows": rows}


def fail_unit_types(item_payloads):
    """Fail 유닛을 Fail Type 별로 묶는다 (R-053, 표시 전용).

    한 유닛이 여러 항목에서 걸리면 **가장 심한 유형 하나에만** 넣는다 — 그래야
    유형 카드의 합이 Fail 유닛 수와 정확히 맞는다(Eden 님 확정 2026-09-13).
    이 규칙 덕분에 Tail 묶음은 "모든 Fail 항목이 Tail 인 유닛" 이 되어
    기존 Marginal 수(게이트 적용 전 - 적용 후)와 같은 값이 된다.
    """
    worst = {}
    for item_payload in item_payloads.values():
        for detail in item_payload.get("details") or []:
            fail_type = detail.get("fail_type")
            if not fail_type:
                continue
            sample = detail.get("sample")
            current = worst.get(sample)
            if current is None or (FAIL_TYPE_PRIORITY.get(fail_type, 99)
                                   < FAIL_TYPE_PRIORITY.get(current, 99)):
                worst[sample] = fail_type
    order = [name for name, _ in sorted(FAIL_TYPE_PRIORITY.items(), key=lambda kv: kv[1])]
    return _unit_type_payload(worst, order)


def fail_item_types(item_payloads):
    """항목 x 유닛 단위 Fail Type 색인 (R-064 보완, 표시 전용).

    unit_types 는 유닛마다 "가장 심한 유형 하나" 만 남긴다(R-053). 그래서 전체로는
    Excessive 인 유닛이 어떤 항목에서는 Tail 로 걸렸어도 그 항목이 Excessive 필터에
    딸려 올라왔다. 유형 필터가 항목 기준 표를 정확히 거르려면 항목 단위 유형이 필요하다.

    최상위 키인 이유는 _unit_type_payload 주석과 같다 — 골든 스냅샷 비교 대상
    (results / selected_summary / over_sigma / items[].details)에는 필드를 늘리지 않는다.
    rows 의 item 은 전체 분석 태깅 단계에서 item_key 로 바뀐다(over_sigma 와 같은 규칙).
    """
    rows = []
    for item, item_payload in item_payloads.items():
        for detail in item_payload.get("details") or []:
            fail_type = detail.get("fail_type")
            if not fail_type:
                continue
            rows.append({"item": item, "sample": detail.get("sample"), "type": fail_type})
    return {"rows": rows}


def select_type_payloads(app):
    """SELECT 유닛의 판정축을 유닛 단위(R-053)와 항목 단위(R-064 보완)로 한 번에 만든다.

    item_analysis 는 항목마다 비싸다. 같은 루프를 두 번 돌지 않도록 한 번에 둘 다 낸다.
    """
    worst = {}
    item_rows = []
    order = SELECT_TYPE_ORDER + ["기타"]
    for item in app.post_records:
        entry = item_analysis(app, item)
        result_row = entry["result_row"]
        mea_threshold = result_row.get("mea_threshold")
        diff_threshold = result_row.get("diff_threshold")
        for detail in entry["details"]:
            if detail.get("result") != "SELECT":
                continue
            mea_hit = _over_threshold(detail.get("mea_s"), mea_threshold)
            diff_hit = _over_threshold(detail.get("diff_s"), diff_threshold)
            if mea_hit and diff_hit:
                name = "Measured + Delta"
            elif mea_hit:
                name = "Measured"
            elif diff_hit:
                name = "Delta"
            else:
                # 임계는 branch 마다 다를 수 있어 축을 못 가리는 SELECT 가 남을 수 있다.
                # 조용히 버리면 카드 합이 안 맞으므로 따로 센다.
                name = "기타"
            sample = detail.get("sample")
            item_rows.append({"item": item, "sample": sample, "type": name})
            current = worst.get(sample)
            if current is None or order.index(name) < order.index(current):
                worst[sample] = name
    return _unit_type_payload(worst, order), {"rows": item_rows}


def all_item_rows_from_records(records):
    """그래프 드롭다운용 전체 시험 항목 목록 (R-067, 표시 전용).

    판정에 걸린 항목만 담는 results 와 달리, 측정된 모든 항목을 싣는다.
    값은 싣지 않는다 — 실제 분포는 고를 때 /item 으로 따로 불러온다.
    """
    rows = []
    for item in records:
        rows.append({
            "test_number": cell_text_from_records(records.get(item) or [], "test_number"),
            "item": item,
        })
    rows.sort(key=lambda row: (natural_key(row["test_number"]), row["item"]))
    return rows


def all_item_rows_from_states(sample_states):
    """Fail 경로용 전체 시험 항목 목록 (R-067).

    item_names 는 Fail 유닛이 가진 항목만 모은 것이라 전체가 아니다.
    여기서는 Pass 유닛까지 포함한 모든 stage 의 항목을 훑는다.
    """
    seen = {}
    for state in sample_states.values():
        for stage in state.get("stages", []):
            for item, record in (stage.get("items") or {}).items():
                if item in seen:
                    continue
                seen[item] = str((record or {}).get("test_number") or "")
    rows = [{"test_number": seen[item], "item": item} for item in seen]
    rows.sort(key=lambda row: (natural_key(row["test_number"]), row["item"]))
    return rows


def select_unit_types(app):
    """SELECT 유닛을 판정축별로 묶는다 — Measured + Delta > Measured > Delta (R-053).

    상세 행에는 유형 문자열이 없다. 화면이 쓰는 것과 같은 규칙(그 항목의 Grubbs 임계와
    |mea_s| / |diff_s| 비교)으로 여기서 만든다.
    """
    worst = {}
    for item in app.post_records:
        entry = item_analysis(app, item)
        result_row = entry["result_row"]
        mea_threshold = result_row.get("mea_threshold")
        diff_threshold = result_row.get("diff_threshold")
        for detail in entry["details"]:
            if detail.get("result") != "SELECT":
                continue
            mea_hit = _over_threshold(detail.get("mea_s"), mea_threshold)
            diff_hit = _over_threshold(detail.get("diff_s"), diff_threshold)
            if mea_hit and diff_hit:
                name = "Measured + Delta"
            elif mea_hit:
                name = "Measured"
            elif diff_hit:
                name = "Delta"
            else:
                # 임계는 branch 마다 다를 수 있어 축을 못 가리는 SELECT 가 남을 수 있다.
                # 조용히 버리면 카드 합이 안 맞으므로 따로 센다.
                name = "기타"
            sample = detail.get("sample")
            current = worst.get(sample)
            order = SELECT_TYPE_ORDER + ["기타"]
            if current is None or order.index(name) < order.index(current):
                worst[sample] = name
    return _unit_type_payload(worst, SELECT_TYPE_ORDER + ["기타"])


def worst_fail_type(details):
    """항목의 detail 행들 중 가장 심각한 fail_type 을 고른다.

    우선순위는 fail_type_for_detail() 주석에 명시된 순서를 그대로 쓴다:
    Intermittent > Unstable > Excessive > Slight > Tail.
    """
    if not details:
        return ""
    return min(details, key=lambda detail: FAIL_TYPE_PRIORITY.get(detail.get("fail_type"), 99)).get("fail_type", "")


# R-062: Gap 검사에서 떨어진 건을 "꼬리 외삽" 으로 한 번 더 본다 (구제형).
# Gap 한계와 Near-Spec Zone 은 Core sigma(MAD — 분포 가운데 50% 의 기울기)로 잰다.
# 가운데는 가파른데 이탈한 쪽 꼬리만 넓게 퍼진 분포에서는 MAD 가 그 퍼짐을 못 봐서,
# 꼬리 끝이 자연스럽게 넘어간 것도 "빈칸이 크다" 며 Separated 로 떨어졌다.
# 구제형이라 판정은 Separated -> Tail 한 방향으로만 바뀐다 (기존 Tail 은 그대로).
# 끄려면 CDFTOOL_TAIL_RESCUE=0.
TAIL_RESCUE = (os.environ.get("CDFTOOL_TAIL_RESCUE", "1") or "1").strip() not in ("0", "false", "off")
TAIL_P10_Z = 1.2815515655446004          # 표준정규 P90 분위수 (= -P10)


def tail_shape_verdict(values, lower_limit, upper_limit, **kwargs):
    """항목 하나의 분포 형상으로 Spec Out 성격을 가른다 -> "Tail" / "Separated".

    상·하한 판정(tail_shape_verdicts)을 하나로 합친다 — 둘 다 이탈이 있고 판정이 갈리면
    보수적인 쪽(Separated). 이탈이 없으면 None (판정할 게 없다).
    분석 경로는 R-063 부터 쪽별 판정을 쓴다. 이 함수는 항목 단위 요약이 필요한 도구용이다.
    """
    sides = tail_shape_verdicts(values, lower_limit, upper_limit, **kwargs)
    if not sides:
        return None
    return min(sides.values(), key=lambda name: {"Separated": 0, "Tail": 1}[name])


def tail_shape_verdicts(values, lower_limit, upper_limit,
                        w_k=None, gap_k=None, res_k=None, n_min=None, rescue=None):
    """항목 하나의 분포 형상으로 Spec Out 성격을 상·하한 쪽별로 가른다 (R-063).

    -> {"high": "Tail"/"Separated", "low": ...}. 이탈이 있는 쪽만 키가 생긴다.
       이탈이 없거나 판정할 수 없으면 빈 dict.

    values 는 그 항목의 **전 유닛 Post 값**이어야 한다 (Pass + 이탈). Core 는 Median 과
    MAD 로 잡으므로 이탈값이 섞여 있어도 중심은 흔들리지 않는다.

    R-063: 한 항목에 하한 이탈과 상한 이탈이 함께 있으면 예전에는 두 판정을 보수적인 쪽
    하나로 합쳐 모든 이탈 유닛에 줬다. 그러면 상한 쪽 큰 이탈 하나가 하한 쪽 꼬리 유닛까지
    Separated 로 끌고 간다. 이제 각 유닛은 자기가 나간 쪽의 판정을 받는다.

    판정 순서 (상·하한 각각):
      1. Core 가 규격선에 닿음                     -> Separated (Shift 성격, 구제 안 함)
      2. Near-Spec Pass >= N_min 이고 Gap <= 한계   -> Tail
      3. (R-062) 꼬리 외삽: 이탈한 쪽 꼬리 sigma 로 본 최외곽 이탈값의 z 가
         Grubbs 임계(n, alpha) 이하                  -> Tail
      4. 나머지                                    -> Separated
    """
    w_k = TAIL_W_K if w_k is None else w_k
    gap_k = TAIL_GAP_K if gap_k is None else gap_k
    res_k = TAIL_RES_K if res_k is None else res_k
    n_min = TAIL_N_MIN if n_min is None else n_min
    rescue = TAIL_RESCUE if rescue is None else rescue

    nums = []
    for value in values or []:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            nums.append(number)
    if not nums or lower_limit is None or upper_limit is None:
        return {}
    try:
        low = float(lower_limit)
        high = float(upper_limit)
    except (TypeError, ValueError):
        return {}

    over = [x for x in nums if x > high]
    under = [x for x in nums if x < low]
    if not over and not under:
        return {}

    def _every_side(name):
        return {side: name for side, outside in (("high", over), ("low", under)) if outside}

    keep = sorted(x for x in nums if low <= x <= high)
    if not keep:
        return _every_side("Separated")    # 전량 이탈 — 꼬리라고 볼 수 없다

    def _median(seq):
        data = sorted(seq)
        half = len(data) // 2
        return data[half] if len(data) % 2 else (data[half - 1] + data[half]) / 2.0

    ordered = sorted(nums)
    median = _median(ordered)
    sigma = TAIL_MAD_TO_SIGMA * _median([abs(x - median) for x in ordered])
    # 측정 분해능 추정 — 서로 다른 값들 사이의 최소 간격. 데이터로그에 분해능 항목이 없다.
    uniq = sorted(set(ordered))
    resolution = min((b - a) for a, b in zip(uniq, uniq[1:])) if len(uniq) > 1 else 0.0
    # R-061: 양자화 항목은 형상 판정 대상이 아니다. sigma 가 분해능 몇 칸 수준이면
    # Near-Spec Zone(폭 = w_k x sigma)도 Gap 한계도 의미를 잃는다 — 실제로 sigma=0 인
    # 항목에서는 Zone 폭이 0 이라 Pass 가 들어올 수 없어 전부 Separated 로 떨어졌고,
    # LL=UL 인 무공차 항목은 median >= UL 이 항상 참이라 전부 Shift 로 떨어졌다.
    if sigma < TAIL_QUANT_K * resolution or (sigma == 0 and resolution == 0):
        return _every_side("Separated")
    limit = max(gap_k * sigma, res_k * resolution)
    width = w_k * sigma

    def _quantile(p):
        # 선형 보간 분위수 (numpy.percentile 기본값과 같은 정의)
        pos = p * (len(ordered) - 1)
        base = int(math.floor(pos))
        frac = pos - base
        if base + 1 >= len(ordered):
            return ordered[-1]
        return ordered[base] + frac * (ordered[base + 1] - ordered[base])

    def _extrapolates(inward, outside):
        """R-062: 이탈값이 그쪽 꼬리를 정규로 연장한 범위 안인가.

        꼬리 sigma = |P10(P90) - Median| / 1.2816. 분위점이 규격 밖이면(이탈이 10% 넘게
        몰려 있으면) 그건 꼬리가 아니라 무리이므로 구제하지 않는다.
        """
        q = _quantile(0.9 if inward else 0.1)
        if not (low <= q <= high):
            return False
        spread = (q - median) if inward else (median - q)
        if spread <= 0:
            return False
        tail_sigma = spread / TAIL_P10_Z
        worst = max(outside) if inward else min(outside)
        z = abs(worst - median) / tail_sigma
        critical = threshold_for(len(nums))
        return critical is not None and z <= critical

    sides = {}
    for side, outside, edge, inward in (("high", over, high, True), ("low", under, low, False)):
        if not outside:
            continue
        if inward:
            # Core 의 P95 적합값이 규격선에 닿았으면 이탈분은 꼬리가 아니라
            # 밀려온 집단의 선두다 — 꼬리가 아니라는 점에서 Separated 로 보낸다.
            if median + TAIL_Z95 * sigma >= edge:
                sides[side] = "Separated"
                continue
            near = [x for x in keep if x >= edge - width]
            gap = min(outside) - keep[-1]
        else:
            if median - TAIL_Z95 * sigma <= edge:
                sides[side] = "Separated"
                continue
            near = [x for x in keep if x <= edge + width]
            gap = keep[0] - max(outside)
        if len(near) >= n_min and gap <= limit:
            sides[side] = "Tail"
        elif rescue and _extrapolates(inward, outside):
            sides[side] = "Tail"
        else:
            sides[side] = "Separated"
    return sides


def spec_width(lower_limit, upper_limit):
    if lower_limit is None or upper_limit is None:
        return None
    try:
        width = abs(float(upper_limit) - float(lower_limit))
    except (TypeError, ValueError):
        return None
    return width if (math.isfinite(width) and width) else None


def shift_spec_ratio(pre_value, post_value, lower_limit, upper_limit):
    """|Post - Pre| / 스펙폭.  구할 수 없으면 None. Delta 축의 스펙 대비 크기이자
    Raw Data Export 의 "Shift/Spec %" 열 값이다. (R-026)"""
    width = spec_width(lower_limit, upper_limit)
    if width is None or pre_value is None or post_value is None:
        return None
    try:
        shift = abs(float(post_value) - float(pre_value))
    except (TypeError, ValueError):
        return None
    return (shift / width) if math.isfinite(shift) else None


def spec_relative_size(detail, result_row, lower_limit, upper_limit):
    """SELECT 를 만든 축의 "스펙 대비 크기". 구할 수 없으면 None(= 접지 않는다). (R-029)

    두 축이 모두 걸렸으면 큰 쪽을 쓴다 — 어느 한 축에서라도 스펙 대비 유의미하면 남긴다.
    프런트엔드가 상세 표 행마다 같은 식을 그대로 계산한다. 여기 쓰는 값(pre_value/
    post_value/mea_s/diff_s/post_mean/임계값/LL/UL)은 전부 round_for_wire 를 타지 않고
    float64 원본이 그대로 나가므로 서버 집계와 프런트 계산이 비트 단위로 일치한다 —
    경계값(정확히 tau)에서 양쪽이 엇갈리지 않는다.
    """
    width = spec_width(lower_limit, upper_limit)
    if width is None:
        return None
    sizes = []
    mea_s = detail.get("mea_s")
    mea_threshold = (result_row or {}).get("mea_threshold")
    post_mean = (result_row or {}).get("post_mean")
    post_value = detail.get("post_value")
    if (mea_s is not None and mea_threshold and abs(mea_s) > mea_threshold
            and post_mean is not None and post_value is not None):
        try:
            sizes.append(abs(float(post_value) - float(post_mean)) / width)
        except (TypeError, ValueError):
            pass
    diff_s = detail.get("diff_s")
    diff_threshold = (result_row or {}).get("diff_threshold")
    if diff_s is not None and diff_threshold and abs(diff_s) > diff_threshold:
        ratio = shift_spec_ratio(detail.get("pre_value"), post_value, lower_limit, upper_limit)
        if ratio is not None:
            sizes.append(ratio)
    sizes = [x for x in sizes if math.isfinite(x)]
    return max(sizes) if sizes else None


def shift_gate_summary(app):
    """항목별 SELECT 샘플 중 게이트 통과(kept)/차단(folded) 개수. payload 최상위 키로 나간다.

    왜 서버가 미리 세는가: 항목 기준 표와 요약 카드는 첫 화면에 전 항목을 그려야 하는데
    상세는 /item 으로 지연 로딩된다. 프런트가 항목 단위 판정을 하려면 항목 수만큼 왕복해야
    하므로 여기서 한 번에 집계한다.

    왜 최상위 키인가: 골든 스냅샷 비교 대상(results / selected_summary / over_sigma /
    items[].details)에 필드를 하나라도 늘리면 회귀 게이트가 깨진다 —
    tools/_regression_lib.py 의 _compare_dict 가 키의 **합집합**을 돌며 한쪽에만 있는 키를
    <missing> 불일치로 잡는다. 최상위 새 키는 비교 대상이 아니라 골든이 그대로 유지된다.

    LL/UL 은 item_metadata() 를 쓴다 — item_to_json() 이 항목 payload 의 lower_limit/
    upper_limit 를 채울 때 쓰는 것과 같은 출처라, 프런트가 읽는 값과 동일하다.
    (pass 모드 상세 행 자체에는 LL/UL 이 없다.)
    """
    items = {}
    for row in app.results:
        if row.get("result") != "SELECT":
            continue
        item = row.get("item")
        if not item or item in items:
            continue
        metadata = item_metadata(app, item)
        entry = item_analysis(app, item)
        result_row = entry.get("result_row") or {}
        kept_samples, folded = [], 0
        for detail in entry["details"]:
            if detail.get("result") != "SELECT":
                continue
            size = spec_relative_size(
                detail, result_row, metadata["lower_limit"], metadata["upper_limit"],
            )
            if size is not None and size < SPEC_GATE_TAU:
                folded += 1
            else:
                kept_samples.append(str(detail.get("sample")))
        # R-038: kept 는 개수 그대로 두고(기존 호출부 유지) 샘플 목록을 따로 싣는다.
        # 개수만으로는 "이 샘플이 접혔는지"를 알 수 없어 샘플 기준 표와 유닛 수 집계에서
        # 게이트를 정확히 적용할 수 없었다. fail_gate 의 kept 와 같은 모양이다.
        items[item] = {"kept": len(kept_samples), "folded": folded, "kept_samples": kept_samples}
    return {"tau": SPEC_GATE_TAU, "items": items}


def selected_summary_rows(app):
    rows = []
    for row in app.results:
        if row.get("result") != "SELECT":
            continue
        metadata = item_metadata(app, row["item"])
        entry = item_analysis(app, row["item"])
        details = entry["details"]
        post_values = entry["post_values"]
        samples = [
            detail["sample"]
            for detail in details
            if detail.get("result") == "SELECT"
        ]
        n_post = row.get("n_post")
        n_diff = row.get("n_diff")
        pre_mean = row.get("pre_mean")
        pre_sigma = row.get("pre_sigma")
        post_mean = row.get("post_mean")
        post_sigma = row.get("post_sigma")
        diff_mean = row.get("diff_mean")
        diff_sigma = row.get("diff_sigma")
        shift = (post_mean - pre_mean) if (post_mean is not None and pre_mean is not None) else None
        shift_sigma = (shift / pre_sigma) if (shift is not None and pre_sigma not in (None, 0)) else None
        max_mea_s = row.get("mea_s")
        max_diff_s = row.get("diff_s")
        # 항목별 임계값(threshold_for)이 branch 마다 다를 수 있어, reason 은 mea/diff 를
        # flag_result 로 각각 독립 평가해 얻는다 — NOT EVALUATED/INSUFFICIENT N 인 branch 는
        # SELECT 사유에서 제외된다 (§S3).
        mea_status = flag_result(max_mea_s, None, n_post, sigma=post_sigma, mean=post_mean,
                                  mea_threshold=row.get("mea_threshold"))
        diff_status = (
            flag_result(None, max_diff_s, n_post, sigma=post_sigma, mean=post_mean,
                        diff_n=n_diff, diff_sigma=diff_sigma, diff_mean=diff_mean,
                        diff_threshold=row.get("diff_threshold"))
            if n_diff is not None else None
        )
        mea_s_flag = mea_status == "SELECT"
        diff_s_flag = diff_status == "SELECT"
        if mea_s_flag and diff_s_flag:
            reason = "Measured + Delta"
        elif mea_s_flag:
            reason = "Measured"
        elif diff_s_flag:
            reason = "Delta"
        else:
            reason = ""
        severity_candidates = [
            abs(value) for value in (max_mea_s, max_diff_s)
            if value is not None and math.isfinite(value)
        ]
        severity = max(severity_candidates) if severity_candidates else None
        rows.append(
            {
                "test_number": row.get("test_number", ""),
                "item": row["item"],
                "n": n_post,
                "n_pre": row.get("n_pre"),
                "unit": metadata["unit"],
                "lower_limit": metadata["lower_limit"],
                "upper_limit": metadata["upper_limit"],
                "avg": post_mean,
                "stdev": post_sigma,
                "shift": shift,
                "shift_sigma": shift_sigma,
                "diff_mean": row.get("diff_mean"),
                "min": min(post_values) if post_values else None,
                "max": max(post_values) if post_values else None,
                "max_mea_s": max_mea_s,
                "max_diff_s": max_diff_s,
                "mea_threshold": row.get("mea_threshold"),
                "diff_threshold": row.get("diff_threshold"),
                "severity": severity,
                "reason": reason,
                "qty": len(samples),
                "qty_ratio": (len(samples) / n_post) if n_post else None,
                "sample_numbers": ", ".join(str(sample) for sample in sorted(samples, key=lambda sample: CdfCompareApp.sample_sort_key(app, sample))),
            }
        )
    return sorted(rows, key=lambda row: (natural_key(row["test_number"]), row["item"]))


def compute_summary_counts(results, excluded_items):
    """results 의 확정된 result 값을 세기만 한다 (판정 로직에는 관여하지 않음).

    SELECT/OK/INSUFFICIENT N 이외의 모든 result(NOT EVALUATED, NO PRE ITEM 등
    "판정 불가" 계열)는 not_evaluated 로 묶는다 (verdict_diff.classify_result 의
    판정불가 그룹과 동일한 분류 기준). 이렇게 하면 select+ok+not_evaluated+
    insufficient_n 합이 total_items 와 항상 일치한다.
    """
    select = ok = not_evaluated = insufficient_n = 0
    for row in results:
        result = row.get("result")
        if result == "SELECT":
            select += 1
        elif result == "OK":
            ok += 1
        elif result == "INSUFFICIENT N":
            insufficient_n += 1
        else:
            not_evaluated += 1
    return {
        "total_items": len(results),
        "select": select,
        "ok": ok,
        "not_evaluated": not_evaluated,
        "insufficient_n": insufficient_n,
        "excluded": len(excluded_items),
    }


def analyze_to_json(pre_path, post_path, bin1_only, progress=None, include_pre=True):
    app = make_app(pre_path, post_path, bin1_only, progress, include_pre)
    if progress:
        progress(92, "Building Summary")   # R-074: 뒤 집계 구간
    over = items_over_sigma_by_sample_cached(app)
    over_rows = [
        {"sample": sample, "items": sorted(items, key=lambda item: item_sort_key(app, item))}
        for sample, items in sorted(over.items(), key=lambda kv: CdfCompareApp.sample_sort_key(app, kv[0]))
    ]
    app.results.sort(key=lambda row: (natural_key(row.get("test_number")), row.get("item", "")))
    results = [{k: to_jsonable(v) for k, v in row.items()} for row in app.results]
    selected_summary = [{k: to_jsonable(v) for k, v in row.items()} for row in selected_summary_rows(app)]
    excluded_items = list(getattr(app, "excluded_items", []))
    # R-053 + R-064 보완: item_analysis 루프를 두 번 돌지 않도록 한 번에 받는다.
    select_unit_types_payload, select_item_types_payload = select_type_payloads(app)
    payload = {
        "results": results,
        "selected_summary": selected_summary,
        "over_sigma": over_rows,
        "select_count": CdfCompareApp.count_flags(app),
        "summary_counts": compute_summary_counts(results, excluded_items),
        "excluded_items": excluded_items,
        "flag_limit": FLAG_LIMIT,  # mode="fixed" 일 때만 쓰이는 값. grubbs 모드에서는 항목별 mea_threshold/diff_threshold 를 쓴다.
        "flag_mode": FLAG_MODE,
        "flag_alpha": FLAG_ALPHA,
        "shift_gate": shift_gate_summary(app),  # R-026 (표시 전용)
        "unit_types": select_unit_types_payload,  # R-053 (표시 전용)
        "item_types": select_item_types_payload,  # R-064 보완 (표시 전용)
        "all_items": all_item_rows_from_records(app.post_records),  # R-067 (표시 전용)
        "include_pre": bool(include_pre),  # R-073 (표시 전용) — 화면이 Pre 의존 기능을 감출 때 본다
    }
    # R-038: 배지가 유닛(샘플) 기준으로 바뀐다. pass payload 에는 지금까지 항목 수만
    # 있어서 "총 샘플 수"를 낼 수 없었다. 최상위 키라 골든 비교 대상이 아니다.
    # R-038/R-040: 배지·칩이 유닛(샘플) 기준이라 인구조사를 함께 싣는다. 최상위 키라
    # 골든 비교 대상이 아니다.
    payload["unit_counts"] = unit_census_from_records(
        cached_item_records(post_path, last_sample=False)
    )
    if include_pre:
        match_summary = match_summary_for_files(
            cached_item_records(pre_path),
            cached_item_records(post_path, last_sample=False),
        )
        if match_summary:
            payload["match_summary"] = match_summary
            payload["message"] = f"Pre 매칭 {match_summary['matched']}/{match_summary['post_units']}"
    if progress:
        progress(98, "Finalizing")
    return app, payload


def analyze_fail_to_json(pre_path, post_files, progress=None, include_pre=True):
    def update(percent, message):
        if progress:
            progress(percent, message)

    update(1, "Starting")
    update(8, "Reading Pre")
    pre_records = cached_item_records(pre_path) if include_pre else {}
    pre_rows = rows_from_records(pre_records, sort_by_sample=True) if include_pre else []
    pre_by_sample = {
        (row.get("join_key") or str(row.get("source_sample", "")).strip() or str(index)): row
        for index, row in enumerate(pre_rows, start=1)
    } if include_pre else {}
    pre_pass_samples = pass_sample_ids_from_records(pre_records) if include_pre else None
    update(16, "Merging Retest")
    sample_states, merged_files = merged_fail_rows(post_files)
    pass_sample_states = sample_states
    fail_samples = [
        sample
        for sample, state in sample_states.items()
        if not state_is_pass(state) or state.get("is_intermittent")
    ]
    pass_samples = [
        sample
        for sample, state in pass_sample_states.items()
        if state_is_pass(state)
    ]
    item_names = sorted(
        {
            item
            for sample in fail_samples
            for stage in sample_states[sample].get("stages", [])
            for item in stage.get("items", {})
        },
        key=lambda item: item_sort_key_for_records(sample_states, item),
    )
    update(20, "Classifying Fail Types")
    item_payloads = {}
    summary_rows = []
    results = []
    # R-074: 긴 구간이라 여기에 폭을 몰아준다 (20 -> 90, 항목마다 1%씩).
    report_item = step_reporter(update, 20, 90, len(item_names), "Classifying Fail Types")
    for loop_index, item in enumerate(item_names):
        report_item(loop_index)
        post_records = []
        # R-095: 다른 항목에서 Fail 났지만 이 항목은 규격 안인 유닛. 판정(평균·σ·Grubbs
        # 임계)과 Fail 목록에는 넣지 않고 그래프 표시용으로만 모은다 (Eden 님 확정).
        other_records = []
        pre_values_by_sample = {}
        # R-043: 형상 판정의 Core 는 "그 항목의 전 유닛" 이다. post_records 는 규격을
        # 벗어난 행만 남기고, pass_post_values 도 규격 안 pass 만 담는다 — 둘 다
        # 모집단이 아니다. 다른 항목 때문에 Bin fail 인데 이 항목은 정상인 유닛이
        # 빠지면 sigma_core 가 달라져 경계 판정이 흔들린다. 여기서 따로 모은다.
        shape_pool = []
        for sample in fail_samples:
            state = sample_states[sample]
            latest = latest_record_for_sample_item(state, item)
            if latest is None:
                continue
            shape_pool.append(latest.get("value"))
            lower = latest.get("lower_limit")
            upper = latest.get("upper_limit")
            # R-095: Pre 값은 두 묶음 모두 필요해서 분기 전에 받아 둔다.
            join_key = state.get("join_key") or sample
            pre_record = pre_by_sample.get(join_key, {}).get("items", {}).get(item)
            pre_values_by_sample[sample] = pre_record.get("value") if pre_record else None
            if spec_status(latest.get("value"), lower, upper) not in ("low", "high"):
                # 회복(Intermittent) 유닛은 마지막 회차 값이 정상이라 이 게이트에 걸리지만,
                # 1회차에 이 항목이 실제로 실패했다면 fail_type_for_detail 이 이력을 보고
                # "Intermittent" 로 분류할 수 있도록 통과시킨다. §S6.
                keep = False
                if state.get("is_intermittent"):
                    history = item_history_for_sample(state, item)
                    keep = bool(history) and spec_status(
                        history[0][1].get("value"),
                        history[0][1].get("lower_limit"),
                        history[0][1].get("upper_limit"),
                    ) in ("low", "high")
                if not keep:
                    other_records.append((sample, latest))   # R-095 — 표시 전용
                    continue
            post_records.append((sample, latest))
        if not post_records:
            continue
        post_samples = [sample for sample, _record in post_records]
        post_values = [record["value"] for _, record in post_records]
        post_pre_values = [pre_values_by_sample.get(sample) for sample in post_samples]
        pass_post_values = []
        pass_pre_values = []
        pass_pairs = []
        for sample in pass_samples:
            state = pass_sample_states[sample]
            pass_record = latest_record_for_sample_item(state, item)
            if pass_record is None:
                continue
            shape_pool.append(pass_record.get("value"))
            pass_lower = pass_record.get("lower_limit")
            pass_upper = pass_record.get("upper_limit")
            if spec_status(pass_record.get("value"), pass_lower, pass_upper) in ("low", "high"):
                continue
            join_key = state.get("join_key") or sample
            pre_record = pre_by_sample.get(join_key, {}).get("items", {}).get(item)
            pre_value = pre_record.get("value") if pre_record else None
            pass_post_values.append(pass_record["value"])
            pass_pre_values.append(pre_value)
            pass_pairs.append((sample, pass_record, pre_value))
        # pass 표본의 pre 값이 이 항목의 정상 스케일을 대표한다 — fail 표본의 pre 는 고장으로
        # 왜곡됐을 수 있어 스케일 기준으로 쓰지 않는다. §S4(범위 축소판).
        pre_scale = robust_pre_scale(pass_pre_values)
        pass_detail_diffs, pass_diff_values = paired_diffs_for_details(
            pass_pre_values, pass_post_values, pre_scale=pre_scale
        )
        post_mean = mean_of(pass_post_values)
        post_sigma = std_of(pass_post_values, ddof=1)  # 판정용 sigma. §S2.
        diff_mean = mean_of(pass_diff_values)
        diff_sigma = std_of(pass_diff_values, ddof=1)  # 판정용 sigma. §S2.
        pass_mea_s_values = vector_sigmas(pass_post_values, post_mean, post_sigma)
        pass_diff_s_values = vector_sigmas(pass_detail_diffs, diff_mean, diff_sigma)
        mea_s_values = vector_sigmas(post_values, post_mean, post_sigma)
        detail_diffs, _detail_diff_values = paired_diffs_for_details(post_pre_values, post_values, pre_scale=pre_scale)
        diff_s_values = vector_sigmas(detail_diffs, diff_mean, diff_sigma)
        metadata = metadata_from_records([record for _, record in post_records])
        details = []
        normal_details = []
        for index, (sample, record, pre_value) in enumerate(pass_pairs):
            value = pass_post_values[index] if index < len(pass_post_values) else record.get("value")
            diff = pass_detail_diffs[index] if index < len(pass_detail_diffs) else None
            mea_s = pass_mea_s_values[index] if index < len(pass_mea_s_values) else None
            diff_s = pass_diff_s_values[index] if index < len(pass_diff_s_values) else None
            normal_details.append(
                {
                    "sample": sample,
                    "pre_value": pre_value,
                    "post_value": value,
                    "unit": record.get("unit", ""),
                    "lower_limit": record.get("lower_limit"),
                    "upper_limit": record.get("upper_limit"),
                    "mea_s": mea_s,
                    "diff": diff,
                    "diff_s": diff_s,
                    "fail_type": "",
                    "result": "OK",
                }
            )
        # R-095: 표시 전용 묶음. 환산 기준(post_mean/post_sigma/diff_*)은 Pass 표본에서 나온
        # 지금 그대로다 — 이 유닛들은 어떤 통계에도 들어가지 않는다. 그래프에만 그린다.
        other_samples = [sample for sample, _record in other_records]
        other_values = [record.get("value") for _sample, record in other_records]
        other_pre_values = [pre_values_by_sample.get(sample) for sample in other_samples]
        other_mea_s = vector_sigmas(other_values, post_mean, post_sigma)
        other_diffs, _other_diff_values = paired_diffs_for_details(
            other_pre_values, other_values, pre_scale=pre_scale
        )
        other_diff_s = vector_sigmas(other_diffs, diff_mean, diff_sigma)
        other_details = []
        for index, (sample, record) in enumerate(other_records):
            other_details.append(
                {
                    "sample": sample,
                    "pre_value": other_pre_values[index],
                    "post_value": other_values[index],
                    "unit": record.get("unit", ""),
                    "lower_limit": record.get("lower_limit"),
                    "upper_limit": record.get("upper_limit"),
                    "mea_s": other_mea_s[index] if index < len(other_mea_s) else None,
                    "diff": other_diffs[index] if index < len(other_diffs) else None,
                    "diff_s": other_diff_s[index] if index < len(other_diff_s) else None,
                    "fail_type": "",
                    "result": "OTHER",
                }
            )

        # n_pass/diff 쌍 개수는 이 항목 안에서 고정이라 임계값을 루프 밖에서 한 번만 계산해
        # 재사용한다(§S3 후속 성능) — fail_type_for_detail 을 표본마다 부르며 매번 다시
        # grubbs_critical 을 계산하지 않도록.
        n_pass = len(pass_post_values)
        mea_threshold = threshold_for(n_pass) if n_pass else None
        diff_threshold = threshold_for(len(pass_diff_values)) if pass_diff_values else None
        # R-043: 형상 판정은 항목 단위다 — 유닛 루프 밖에서 한 번만 계산한다.
        # 모집단은 "그 항목의 전 유닛" 이라야 하므로 Pass 값과 이탈 값을 합친다.
        # R-063: 상·하한 쪽별 판정을 받아 두고, 유닛마다 자기가 나간 쪽 판정을 쓴다.
        # 규격 안 값(쪽이 없음)은 예전처럼 두 쪽을 합친 판정을 받는다.
        shape_sides = {}
        shape_verdict = None
        if TAIL_SHAPE_MODE == "shape":
            shape_sides = tail_shape_verdicts(
                shape_pool, metadata["lower_limit"], metadata["upper_limit"])
            if shape_sides:
                shape_verdict = min(shape_sides.values(),
                                    key=lambda name: {"Separated": 0, "Tail": 1}[name])
        for index, (sample, record) in enumerate(post_records):
            value = post_values[index]
            pre_value = post_pre_values[index]
            diff = detail_diffs[index] if index < len(detail_diffs) else None
            mea_s = mea_s_values[index] if index < len(mea_s_values) else None
            diff_s = diff_s_values[index] if index < len(diff_s_values) else None
            state = sample_states[sample]
            history = item_history_for_sample(state, item)
            initial_record = history[0][1] if history else None
            lower = record.get("lower_limit")
            upper = record.get("upper_limit")
            details.append(
                {
                    "sample": sample,
                    "pre_value": pre_value,
                    "post_value": value,
                    "unit": record.get("unit", ""),
                    "lower_limit": lower,
                    "upper_limit": upper,
                    "mea_s": mea_s,
                    "diff": diff,
                    "diff_s": diff_s,
                    "fail_type": fail_type_for_detail(
                        initial_record, history, value, lower, upper, mea_s, diff_s,
                        n_pass, post_sigma, post_mean,
                        diff_n=len(pass_diff_values), diff_sigma=diff_sigma, diff_mean=diff_mean,
                        mea_threshold=mea_threshold, diff_threshold=diff_threshold,
                        unit_recovered=bool(state.get("is_intermittent")),
                        shape_verdict=shape_sides.get(
                            spec_status(value, lower, upper), shape_verdict),
                    ),
                    "result": "SELECT",
                }
            )
        sample_numbers = sorted((detail["sample"] for detail in details), key=natural_key)
        test_number = cell_text_from_records([record for _, record in post_records], "test_number")
        summary_rows.append(
            {
                "test_number": test_number,
                "item": item,
                "n": n_pass if n_pass else None,
                "unit": metadata["unit"],
                "lower_limit": metadata["lower_limit"],
                "upper_limit": metadata["upper_limit"],
                "avg": post_mean if n_pass else None,
                "stdev": post_sigma if n_pass else None,
                "shift": None,
                "shift_sigma": None,
                "diff_mean": diff_mean if pass_diff_values else None,
                "mea_threshold": mea_threshold,
                "diff_threshold": diff_threshold,
                "min": min(pass_post_values) if n_pass else None,
                "max": max(pass_post_values) if n_pass else None,
                "qty": len(details),
                "qty_ratio": (len(details) / n_pass) if n_pass else None,
                "sample_numbers": ", ".join(sample_numbers),
                "fail_type": worst_fail_type(details),
            }
        )
        results.append({"test_number": test_number, "item": item, "result": "SELECT"})
        pre_values = pre_cdf_values_for_item(pre_records, item, pre_pass_samples)
        item_payloads[item] = {
            "pre_values": [to_jsonable(value) for value in pre_values],
            "post_values": [to_jsonable(value) for value in post_values],
            "pass_post_values": [to_jsonable(value) for value in pass_post_values],
            "pass_diff_values": [to_jsonable(value) for value in pass_diff_values],
            "mea_threshold": to_jsonable(mea_threshold),
            "diff_threshold": to_jsonable(diff_threshold),
            "lower_limit": to_jsonable(metadata["lower_limit"]),
            "upper_limit": to_jsonable(metadata["upper_limit"]),
            "details": [{key: to_jsonable(value) for key, value in row.items()} for row in details],
            "normal_details": [{key: to_jsonable(value) for key, value in row.items()} for row in normal_details],
            # R-095 — 표시 전용. 골든 비교 대상은 details 뿐이라 여기 추가해도 판정은 그대로다.
            "other_values": [to_jsonable(value) for value in other_values],
            "other_details": [{key: to_jsonable(value) for key, value in row.items()} for row in other_details],
        }
    summary_rows.sort(key=lambda row: (natural_key(row["test_number"]), row["item"]))
    results.sort(key=lambda row: (natural_key(row["test_number"]), row["item"]))
    over = {}
    for item, item_payload in item_payloads.items():
        for detail in item_payload["details"]:
            if not detail.get("fail_type"):
                continue
            over.setdefault(detail["sample"], []).append(item)
    over_rows = [
        {"sample": sample, "items": sorted(items, key=lambda item: item_sort_key_for_records(sample_states, item))}
        for sample, items in over.items()
    ]
    marginal_gate = fail_marginal_gate(item_payloads)   # R-032 (표시 전용)
    fail_unit_counts = unit_census_from_records(merge_records_for_units(post_files))  # R-038/R-040
    over_rows.sort(key=lambda row: (-len(row["items"]), natural_key(row["sample"])))
    message = f"Fail Items {len(summary_rows)}, Fail Samples {len(fail_samples)}, Files {len(merged_files)}"
    match_summary = (
        match_summary_for_files(pre_records, cached_item_records(merged_files[0])) if include_pre else None
    )
    payload = {
        "results": results,
        "selected_summary": [{key: to_jsonable(value) for key, value in row.items()} for row in summary_rows],
        "over_sigma": over_rows,
        "select_count": sum(row["qty"] for row in summary_rows),
        "items": item_payloads,
        "fail_gate": marginal_gate,  # R-032 (표시 전용)
        "unit_types": fail_unit_types(item_payloads),  # R-053 (표시 전용)
        "item_types": fail_item_types(item_payloads),  # R-064 보완 (표시 전용)
        "all_items": all_item_rows_from_states(sample_states),  # R-067 (표시 전용)
        "include_pre": bool(include_pre),  # R-073 (표시 전용)
        "message": message,
        "flag_limit": FLAG_LIMIT,  # mode="fixed" 일 때만 쓰이는 값. grubbs 모드에서는 항목별 mea_threshold/diff_threshold 를 쓴다.
        "flag_mode": FLAG_MODE,
        "flag_alpha": FLAG_ALPHA,
        # 유닛(Sample) 기준 요약 스트립용. fail_samples/pass_samples 는 이미 위에서
        # 판정 완료된 목록이라 새로 계산하지 않고 개수만 센다.
        "sample_counts": {
            "total": len(sample_states),
            "fail": len(fail_samples),
            "pass": len(pass_samples),
        },
        # R-038: 전체 분석에서 온도별로 같은 유닛을 다시 세지 않도록 id 집합도 싣는다.
        # sample_counts 와 달리 합집합을 취할 수 있다.
        # 유닛 인구조사는 두 탭이 같은 숫자를 내야 한다("시험이 된 총 수량"은 어느 탭에서
        # 보든 같다). 그래서 fail 판정 경로(sample_states)가 아니라 pass 쪽과 똑같이
        # post 파일 레코드에서 센다.
        "unit_counts": fail_unit_counts,
    }
    if match_summary:
        payload["match_summary"] = match_summary
        payload["message"] = f"{message}, Pre 매칭 {match_summary['matched']}/{match_summary['post_units']}"
    update(98, "Finalizing")
    app = object.__new__(CdfCompareApp)
    app.pre_records = pre_records
    app.post_records = {}
    app.pre_items = {}
    app.post_items = {}
    app.results = results
    return app, payload


def metadata_from_records(records):
    metadata = {"unit": "", "lower_limit": None, "upper_limit": None}
    for record in records:
        if not metadata["unit"]:
            metadata["unit"] = record.get("unit", "")
        if metadata["lower_limit"] is None:
            metadata["lower_limit"] = record.get("lower_limit")
        if metadata["upper_limit"] is None:
            metadata["upper_limit"] = record.get("upper_limit")
    return metadata


def cell_text_from_records(records, key):
    for record in records:
        value = record.get(key)
        if value not in (None, ""):
            return str(value)
    return ""


def item_sort_key_for_records(sample_states, item):
    for state in sample_states.values():
        for stage in state.get("stages", []):
            record = stage.get("items", {}).get(item)
            if record:
                return (natural_key(record.get("test_number", "")), item)
    return ([], item)


def item_to_json(app, item):
    if item not in app.post_records:
        raise ValueError("Unknown Test Item.")
    analysis_entry = item_analysis(app, item)
    metadata = analysis_entry["metadata"]
    lower = metadata["lower_limit"]
    upper = metadata["upper_limit"]
    details = analysis_entry["details"]
    return {
        "pre_values": pre_cdf_values_for_item(app.pre_records, item, app.__dict__.get("pre_pass_samples", PASS_SAMPLE_IDS_AUTO)),
        "post_values": analysis_entry["post_values"],
        "lower_limit": to_jsonable(lower),
        "upper_limit": to_jsonable(upper),
        "details": [{k: to_jsonable(v) for k, v in row.items()} for row in details],
        "mea_threshold": to_jsonable(analysis_entry["result_row"].get("mea_threshold")),
        "diff_threshold": to_jsonable(analysis_entry["result_row"].get("diff_threshold")),
    }


def pre_only_item_to_json(pre_records, item, pass_samples=PASS_SAMPLE_IDS_AUTO):
    pre_values = pre_cdf_values_for_item(pre_records, item, pass_samples)
    if not pre_values:
        return None
    metadata = metadata_from_records(pre_records.get(item, []))
    return {
        "pre_values": [to_jsonable(value) for value in pre_values],
        "post_values": [],
        "lower_limit": to_jsonable(metadata["lower_limit"]),
        "upper_limit": to_jsonable(metadata["upper_limit"]),
        "details": [],
    }


def add_pre_only_items_to_payload(payload, pre_records, target_items):
    if not pre_records or not target_items:
        return payload
    items = payload.setdefault("items", {})
    pre_pass_samples = pass_sample_ids_from_records(pre_records)
    for item in sorted(set(target_items), key=natural_key):
        if item in items:
            continue
        item_payload = pre_only_item_to_json(pre_records, item, pre_pass_samples)
        if item_payload:
            items[item] = item_payload
    return payload


def app_base_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


CACHE_SCHEMA = 33  # 32->33: 항목별 other_values/other_details 추가 (R-095 표시 전용).
#   올리지 않으면 옛 캐시를 그대로 불러와 새 키가 없는 payload 로 화면을 그린다 —
#   R-053 에서 실제로 그 일이 났다(배지 카드가 안 뜸). 구조가 늘면 같이 올린다.
# 스키마를 올리는 이유: 이 키들이 없던 시절 저장된 캐시를 그대로 불러오면 payload 에
# 게이트 정보가 없어 프런트의 기준 탭이 조용히 비활성된다 — 눌러도 아무것도 안 접히는데
# 화면에는 아무 경고도 없어서 "반영이 안 됐다"로 보인다. 실제로 그렇게 진단이 한참 헤맸다.
# payload 구조를 늘릴 때는 반드시 이 값을 함께 올린다.
CACHE_DIR = os.path.join(app_base_dir(), ".analysis_cache")

PARSE_CACHE_VERSION = 2  # 1->2: record 에 row_index 추가 (§S6, 파일 내 재시험 이력)
PARSE_CACHE_DIR = os.path.join(CACHE_DIR, "parse")
PARSE_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2GB
PARSE_CACHE_LOCK = threading.Lock()


def parse_cache_key(stamp):
    abspath, mtime_ns, size = stamp
    raw = f"{abspath}|{mtime_ns}|{size}|{PARSE_CACHE_VERSION}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_cache_file_path(stamp):
    return os.path.join(PARSE_CACHE_DIR, parse_cache_key(stamp) + ".npz")


def save_parse_cache(path, stamp, records):
    """records(item -> [record,...])를 디스크에 저장한다. 캐시는 최적화일 뿐이므로
    실패해도 조용히 무시하고 정상 파싱 결과는 그대로 돌려준다(호출부는 이미 records 를 들고 있음)."""
    if np is None:
        return
    try:
        items = list(records.keys())
        value_parts = []
        item_meta = []
        for item in items:
            item_records = records[item]
            value_parts.append(np.array([r["value"] for r in item_records], dtype=np.float64))
            item_meta.append({
                "count": len(item_records),
                "samples": [r.get("sample") for r in item_records],
                "device_ids": [r.get("device_id", "") for r in item_records],
                "bins": [r.get("bin") for r in item_records],
                "sites": [r.get("site") for r in item_records],
                "row_indexes": [r.get("row_index") for r in item_records],
                "test_number": item_records[0].get("test_number") if item_records else None,
                "unit": item_records[0].get("unit") if item_records else None,
                "lower_limit": item_records[0].get("lower_limit") if item_records else None,
                "upper_limit": item_records[0].get("upper_limit") if item_records else None,
            })
        value_blob = np.concatenate(value_parts) if value_parts else np.array([], dtype=np.float64)
        meta_bytes = pickle.dumps({"items": items, "item_meta": item_meta}, protocol=pickle.HIGHEST_PROTOCOL)
        meta_blob = np.frombuffer(meta_bytes, dtype=np.uint8)

        os.makedirs(PARSE_CACHE_DIR, exist_ok=True)
        final_path = parse_cache_file_path(stamp)
        tmp_path = final_path + f".{os.getpid()}.{threading.get_ident()}.tmp"
    except Exception:
        return
    try:
        with open(tmp_path, "wb") as fh:
            np.savez(fh, value_blob=value_blob, meta_blob=meta_blob)
        os.replace(tmp_path, final_path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        return
    enforce_parse_cache_budget()


def load_parse_cache(path, stamp):
    if np is None:
        return None
    final_path = parse_cache_file_path(stamp)
    if not os.path.isfile(final_path):
        return None
    try:
        with np.load(final_path, allow_pickle=False) as data:
            value_blob = data["value_blob"]
            meta_bytes = data["meta_blob"].tobytes()
        meta = pickle.loads(meta_bytes)
        items = meta["items"]
        item_meta = meta["item_meta"]
        records = {}
        offset = 0
        for item, m in zip(items, item_meta):
            count = m["count"]
            values = value_blob[offset:offset + count]
            offset += count
            item_records = []
            for i in range(count):
                record = {
                    "sample": m["samples"][i],
                    "value": float(values[i]),
                    "device_id": m["device_ids"][i],
                }
                if m["test_number"] is not None:
                    record["test_number"] = m["test_number"]
                if m["unit"] is not None:
                    record["unit"] = m["unit"]
                if m["lower_limit"] is not None:
                    record["lower_limit"] = m["lower_limit"]
                if m["upper_limit"] is not None:
                    record["upper_limit"] = m["upper_limit"]
                if m["bins"][i] is not None:
                    record["bin"] = m["bins"][i]
                if m["sites"][i] is not None:
                    record["site"] = m["sites"][i]
                if "row_indexes" in m and m["row_indexes"][i] is not None:
                    record["row_index"] = m["row_indexes"][i]
                item_records.append(record)
            records[item] = item_records
        return records
    except Exception:
        return None


def enforce_parse_cache_budget(max_bytes=PARSE_CACHE_MAX_BYTES):
    with PARSE_CACHE_LOCK:
        try:
            entries = []
            total = 0
            for name in os.listdir(PARSE_CACHE_DIR):
                full = os.path.join(PARSE_CACHE_DIR, name)
                if not os.path.isfile(full):
                    continue
                stat = os.stat(full)
                entries.append((stat.st_mtime, stat.st_size, full))
                total += stat.st_size
            if total <= max_bytes:
                return
            entries.sort(key=lambda entry: entry[0])
            for _mtime, size, full in entries:
                if total <= max_bytes:
                    break
                try:
                    os.remove(full)
                    total -= size
                except OSError:
                    pass
        except Exception:
            pass


def empty_analysis_payload(mode="pass", message=""):
    return {
        "results": [],
        "selected_summary": [],
        "over_sigma": [],
        "select_count": 0,
        "analysis_mode": mode,
        "message": message,
        "analysis_date": "",
        "items": {},
    }


def cache_key_for(selection, pre_path, post_path, mode, post_paths=None):
    """post_paths 를 넘기면 개별 실제 파일들의 (mtime, size) 를 키에 포함시켜, 파일 내용이
    바뀌면(파일명은 그대로여도) 캐시가 자동으로 무효화되게 한다. pass 모드도 post_files[-1]
    하나만이 아니라 전체 세트를 넘겨야 한다(호출부 책임)."""
    stamp_paths = list(post_paths) if post_paths else ([post_path] if post_path else [])
    fields = {
        "schema": CACHE_SCHEMA,
        "data_root": os.path.abspath(DATA_ROOT),
        "mode": mode,
        # R-061: 판정 모드와 그 파라미터도 키에 넣는다. 빠져 있으면 shape 로 한 번
        # 분석한 뒤 legacy 로 켰을 때 같은 키가 잡혀 shape 결과가 그대로 떠버린다
        # (mode 는 pass/fail 만 가리킨다). 환경변수로 켜고 끄는 값이라 더 위험하다.
        "tail_mode": TAIL_SHAPE_MODE,
        "tail_params": [TAIL_W_K, TAIL_GAP_K, TAIL_RES_K, TAIL_N_MIN, TAIL_QUANT_K,
                        "rescue-r062" if TAIL_RESCUE else "no-rescue", "sides-r063"]
                       if TAIL_SHAPE_MODE == "shape" else None,
        "pre_path": os.path.abspath(pre_path) if pre_path else "",
        "post_path": os.path.abspath(post_path) if post_path else "",
        "pre_stamp": file_stamp(pre_path) if pre_path else None,
        "post_stamps": [file_stamp(p) for p in stamp_paths],
        "device": selection.get("device", "").strip(),
        "ver": selection.get("ver", "").strip(),
        "type": selection.get("type", "").strip(),
        "purpose": selection.get("purpose", "").strip(),
        "lot": selection.get("lot", "").strip(),
        "item": selection.get("item", "").strip(),
        "readout": selection.get("readout", "").strip(),
        "ft_temp": selection.get("ft_temp", "").strip(),
        "include_pre": "1" if selection_includes_pre(selection) else "0",
    }
    blob = json.dumps(fields, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def selection_includes_pre(selection):
    return str(selection.get("include_pre", "1")).strip() not in ("0", "false", "False", "no", "No")


def cache_file_path(cache_key):
    return os.path.join(CACHE_DIR, f"{cache_key}.json")


def split_cache_dir(cache_key):
    return os.path.join(CACHE_DIR, cache_key)


def split_cache_manifest_path(cache_key):
    return os.path.join(split_cache_dir(cache_key), "manifest.json")


def split_cache_items_dir(cache_key):
    return os.path.join(split_cache_dir(cache_key), "items")


def payload_item_key(row):
    return str(row.get("item_key") or row.get("item") or "")


def cache_item_filename(item_key):
    digest = hashlib.sha256(str(item_key).encode("utf-8")).hexdigest()
    return f"{digest}.json"


def numeric_cache_values(values):
    nums = []
    for value in values or []:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            nums.append(number)
    return nums


def cache_stats(values):
    nums = numeric_cache_values(values)
    if not nums:
        return {"avg": None, "stdev": None, "min": None, "max": None}
    avg = sum(nums) / len(nums)
    return {
        "avg": avg,
        # 판정에 쓰는 sigma 와 같은 표본표준편차(ddof=1, §11-4)로 통일한다. 이전에는
        # n 으로 나눈 모표준편차(ddof=0)라, 화면의 stdev 로 옆 칸 Z-Score 를 손으로
        # 검산하면 답이 맞지 않았다 (R-024). n 이 작을수록 차이가 커진다.
        "stdev": std_of(nums, ddof=1),
        "min": min(nums),
        "max": max(nums),
    }


def cache_summary_values(item_payload):
    # 회차(t1/t2/t3)를 하나로 합쳐서 통계를 내면 안 된다 — 회차마다 모집단이 다르므로
    # 합친 표본의 평균·표준편차는 어느 회차도 설명하지 못하고, 판정 sigma 와도 어긋난다.
    # 항목 요약 행은 항목당 한 줄이므로 "분석 대상 리드아웃"(판정에 쓰는 바로 그 표본
    # = post_values, n_post/post_sigma 의 모집단) 하나만 쓴다. 회차별 통계가 필요하면
    # post_readout_values[].stats 에 회차별로 이미 들어 있고, Item 더블클릭 시 뜨는
    # Pre / Post 비교 창(R-021)이 그것을 회차별로 보여준다. (R-025)
    values = item_payload.get("post_values") or item_payload.get("pass_post_values") or []
    if values:
        return values
    # post_values 가 없는 payload(구 캐시 등)면 마지막 회차 하나로 대체한다 — 합치지 않는다.
    for series in reversed(item_payload.get("post_readout_values") or []):
        series_values = series.get("values") or []
        if series_values:
            return series_values
    return []


def enrich_payload_summary_stats(payload):
    items = payload.get("items") or {}
    if not items:
        return payload
    for row in payload.get("selected_summary", []):
        item_payload = items.get(payload_item_key(row))
        if not item_payload:
            continue
        stats = cache_stats(cache_summary_values(item_payload))
        for key, value in stats.items():
            row[key] = to_jsonable(value)
        row.setdefault("unit", item_payload.get("unit", ""))
        row.setdefault("lower_limit", item_payload.get("lower_limit"))
        row.setdefault("upper_limit", item_payload.get("upper_limit"))
    return payload


def slim_payload_for_cache(cache_key, payload, item_index):
    slim = dict(payload)
    slim["items"] = {}
    slim["item_index"] = dict(item_index)
    slim["split_cache"] = True
    slim["cache_key"] = cache_key
    return slim


def write_json_file(path, payload):
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)
    os.replace(tmp_path, path)


def load_cached_analysis(cache_key):
    manifest_path = split_cache_manifest_path(cache_key)
    if os.path.isfile(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as fh:
            cached = json.load(fh)
        if cached.get("schema") != CACHE_SCHEMA:
            return None
        payload = cached.get("payload") or {}
        payload["items"] = {}
        payload["cache_key"] = cache_key
        payload["split_cache"] = True
        return payload
    path = cache_file_path(cache_key)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        cached = json.load(fh)
    if cached.get("schema") != CACHE_SCHEMA:
        return None
    payload = cached.get("payload")
    if not payload:
        return None
    save_cached_analysis(None, cache_key, payload)
    return load_cached_analysis(cache_key)


def load_cached_item(cache_key, item_key):
    if not cache_key or not item_key:
        return None
    manifest_path = split_cache_manifest_path(cache_key)
    if os.path.isfile(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as fh:
            cached = json.load(fh)
        if cached.get("schema") != CACHE_SCHEMA:
            return None
        payload = cached.get("payload") or {}
        filename = (payload.get("item_index") or {}).get(item_key)
        if not filename:
            return None
        item_path = os.path.join(split_cache_items_dir(cache_key), filename)
        if not os.path.isfile(item_path):
            return None
        with open(item_path, "r", encoding="utf-8") as fh:
            item_cached = json.load(fh)
        if item_cached.get("schema") != CACHE_SCHEMA:
            return None
        return item_cached.get("payload")
    path = cache_file_path(cache_key)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as fh:
        cached = json.load(fh)
    if cached.get("schema") != CACHE_SCHEMA:
        return None
    return (cached.get("payload") or {}).get("items", {}).get(item_key)


def save_cached_analysis(app, cache_key, payload):
    os.makedirs(CACHE_DIR, exist_ok=True)
    payload = enrich_payload_summary_stats(payload)
    items_dir = split_cache_items_dir(cache_key)
    os.makedirs(items_dir, exist_ok=True)
    existing_items = payload.get("items") or {}
    item_index = {}
    seen_keys = set()
    for row in payload.get("results", []):
        item_key = payload_item_key(row)
        if not item_key or item_key in seen_keys:
            continue
        seen_keys.add(item_key)
        # Build the full item set on disk (not just the SELECT-ed ones already in
        # memory) so /item lazy-loading keeps working for every item. One item is
        # computed and written at a time -- never accumulated into a big dict --
        # since that accumulation is exactly the memory blowup this change removes.
        item_payload = existing_items.get(item_key)
        if item_payload is None and app is not None:
            item_payload = item_to_json(app, row.get("item"))
        if item_payload is None:
            continue
        filename = cache_item_filename(item_key)
        item_index[item_key] = filename
        item_path = os.path.join(items_dir, filename)
        write_json_file(item_path, {"schema": CACHE_SCHEMA, "item_key": item_key, "payload": item_payload})
    slim = slim_payload_for_cache(cache_key, payload, item_index)
    write_json_file(split_cache_manifest_path(cache_key), {"schema": CACHE_SCHEMA, "format": "split-v1", "payload": slim})
    old_path = cache_file_path(cache_key)
    if os.path.isfile(old_path):
        try:
            os.remove(old_path)
        except OSError:
            pass


def delete_cached_analysis(cache_key):
    deleted = 0
    path = cache_file_path(cache_key)
    if os.path.isfile(path):
        os.remove(path)
        deleted += 1
    cache_dir = split_cache_dir(cache_key)
    if os.path.isdir(cache_dir):
        for root, dirs, files in os.walk(cache_dir, topdown=False):
            for filename in files:
                try:
                    os.remove(os.path.join(root, filename))
                except OSError:
                    pass
            for dirname in dirs:
                try:
                    os.rmdir(os.path.join(root, dirname))
                except OSError:
                    pass
        try:
            os.rmdir(cache_dir)
            deleted += 1
        except OSError:
            pass
    return deleted


def set_current_analysis_status(mode, status, message):
    CURRENT_ANALYSIS_STATUS[mode] = {
        "status": status,
        "message": message,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def prepare_current_analysis_results(run_id="", message="Analysis is running..."):
    global CURRENT_APP, CURRENT_ITEMS, CURRENT_PAYLOADS, CURRENT_CACHE_KEYS, CURRENT_ANALYSIS_RUN_ID
    with APP_LOCK:
        CURRENT_APP = None
        CURRENT_ITEMS = {}
        CURRENT_PAYLOADS = {}
        CURRENT_CACHE_KEYS = {}
        CURRENT_ANALYSIS_RUN_ID = run_id
        CURRENT_ANALYSIS_STATUS.clear()
        for mode in ("pass", "fail"):
            set_current_analysis_status(mode, "running", message)


def clear_current_analysis_results(message="Analysis Results are not available."):
    global CURRENT_APP, CURRENT_ITEMS, CURRENT_PAYLOADS, CURRENT_CACHE_KEYS, CURRENT_ANALYSIS_RUN_ID
    with APP_LOCK:
        CURRENT_APP = None
        CURRENT_ITEMS = {}
        CURRENT_PAYLOADS = {}
        CURRENT_CACHE_KEYS = {}
        CURRENT_ANALYSIS_RUN_ID = ""
        CURRENT_ANALYSIS_STATUS.clear()
        for mode in ("pass", "fail"):
            set_current_analysis_status(mode, "empty", message)


def mark_current_analysis_results(status, message, run_id=""):
    global CURRENT_ANALYSIS_RUN_ID
    with APP_LOCK:
        if run_id and not CURRENT_ANALYSIS_RUN_ID:
            CURRENT_ANALYSIS_RUN_ID = run_id
        if run_id and CURRENT_ANALYSIS_RUN_ID and run_id != CURRENT_ANALYSIS_RUN_ID:
            return
        for mode in ("pass", "fail"):
            if mode not in CURRENT_PAYLOADS and CURRENT_ANALYSIS_STATUS.get(mode, {}).get("status") != "done":
                set_current_analysis_status(mode, status, message)


def current_analysis_error_response(mode, requested_run_id=""):
    if requested_run_id and requested_run_id != CURRENT_ANALYSIS_RUN_ID:
        return {
            "error": "Analysis is starting...",
            "status": "running",
            "updated_at": "",
        }, 202
    status = CURRENT_ANALYSIS_STATUS.get(mode) or {
        "status": "empty",
        "message": "Analysis Results are not available.",
    }
    http_status = 202 if status.get("status") == "running" else 500 if status.get("status") == "error" else 409 if status.get("status") == "stopped" else 404
    return {
        "error": status.get("message") or "Analysis Results are not available.",
        "status": status.get("status", "empty"),
        "updated_at": status.get("updated_at", ""),
    }, http_status


def payload_with_items(app, payload, mode, cache_status):
    items = dict(payload.get("items") or {})
    if not items:
        for row in payload.get("selected_summary", []):
            item = row.get("item")
            if item and item not in items:
                items[item] = item_to_json(app, item)
        for over_row in payload.get("over_sigma", []):
            for item in over_row.get("items", []):
                if item and item not in items:
                    items[item] = item_to_json(app, item)
    enriched = dict(payload)
    enriched["items"] = items
    enriched["analysis_mode"] = mode
    enriched["cache_status"] = cache_status
    enriched["items_are_partial"] = True
    enriched.setdefault("analysis_date", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    return enriched


LOOKUP_FIELDS = ["device", "type", "ver", "purpose", "lot", "item", "readout", "ft_temp"]
# R-102: LTOL 과 ELFR 이 빠져 있었다 (Eden 님 지적). 템플릿에는 둘 다 있는데 이 목록에
# 없어서 그 파일이 Post 로 안 잡히고(guess_file_kind) Reliability Items 에도 안 떴다.
# 순서는 템플릿 'Condition 입력창' 과 맞춘다 — 항목 탭 정렬도 이 순서를 쓴다.
RELIABILITY_ITEMS = ["HTOL", "LTOL", "HAST", "uHAST", "TC", "PTC", "HTSL", "ELFR",
                     "HBM", "CDM", "LU"]
# R-102: 중간 Read-out 이 없는 항목 (Eden 님 확정). 파일명에 리드아웃 토막을 넣지 않는다 —
# 실데이터도 "..._ROOM_HBM.csv" 처럼 리드아웃 없이 들어와 있다.
NO_READOUT_ITEMS = ("HBM", "CDM", "MM", "LU")

# R-079: 조건 폴더명의 신뢰성 시험 구분 토막. 폴더명은 4토막(순번_Ver_Lot_Purpose)과
# 5토막(순번_Ver_구분_Lot_Purpose)을 모두 허용하는데, 3번째 토막이 이 목록에 있을
# 때만 구분으로 읽는다. 언더바 개수만으로 가르면 Purpose 에 언더바가 들어간 4토막
# 폴더(예: 06_MVT1-3_1111_111_추가메모)를 5토막으로 오인한다.
# 새 구분값이 생기면 여기 한 줄만 추가한다. 토막에 언더바는 쓸 수 없다.
# R-096: PCN Qual. 추가 (Eden 님 확정). 폴더명 4·5토막 판정도 이 목록을 쓴다.
RELIABILITY_TYPES = ["ERT", "Qual.", "Qual. (Q100)", "PCN Qual.", "ORT"]

# R-080: 저장 창의 Reliability Type 드롭다운은 이 상수 하나만 본다. 프론트에 같은 목록을
# 또 적어두면 구분값이 늘어날 때 한쪽만 고쳐 조용히 어긋난다. HTML 은 위에서 이미
# 만들어졌으므로, 상수가 생긴 이 자리에서 한 번 더 치환한다.
HTML = HTML.replace("__RELIABILITY_TYPES__", json.dumps(RELIABILITY_TYPES, ensure_ascii=False))
HTML = HTML.replace("__RELIABILITY_ITEMS__", json.dumps(RELIABILITY_ITEMS, ensure_ascii=False))
# R-105: 더한 항목은 실행 중에 바뀐다. 저장 창은 /condition-spec 으로 받아 쓴다.
HTML = HTML.replace("__NO_READOUT_ITEMS__", json.dumps(list(NO_READOUT_ITEMS), ensure_ascii=False))

# R-037: 파일명 표기와 화면 표기가 다른 신뢰성 항목의 별칭 (키·값 모두 대문자 기준).
# 실데이터에서 UHAST(대소문자만 다름)와 HTS(약어가 다름)가 화면 목록과 어긋나
# 두 항목 2,264건이 필터 바에서 통째로 사라지고, 항목별 합이 전체와 안 맞았다.
# 새 표기가 나오면 여기 한 줄만 추가한다.
RELIABILITY_ITEM_ALIASES = {"HTS": "HTSL"}


def canonical_reliability_item(name):
    """파일명에서 읽은 신뢰성 항목 이름을 화면 표기로 맞춘다.

    별칭 -> 대소문자 -> 그대로. 마지막이 "그대로"인 이유는, 모르는 약어를 버리면
    그 데이터가 화면에서 조용히 사라지기 때문이다 (R-037 이 정확히 그 사고였다).
    """
    text = str(name or "").strip()
    if not text:
        return ""
    upper = RELIABILITY_ITEM_ALIASES.get(text.upper(), text.upper())
    for canonical in RELIABILITY_ITEMS:
        if canonical.upper() == upper:
            return canonical
    return text


def item_has_readout(item):
    """R-102: 그 항목에 Read-out 토막이 붙는가. ESD 와 LU 는 안 붙는다.

    R-105: 사람이 더한 항목은 추가할 때 고른 값을 따른다.
    """
    name = str(item or "").strip()
    for extra in load_custom_items():
        if reliability_item_equal(extra["item"], name):
            return bool(extra.get("has_readout", True))
    text = canonical_reliability_item(name).upper()
    if text.startswith("ESD_"):
        text = text[4:]
    return text not in NO_READOUT_ITEMS


def save_item_options():
    """R-105: 저장 창의 신뢰성 항목 드롭다운. 템플릿 9종 + 사람이 더한 항목."""
    options = list(RELIABILITY_ITEMS)
    for extra in load_custom_items():
        if not any(reliability_item_equal(extra["item"], known) for known in options):
            options.append(extra["item"])
    return options


def reliability_item_equal(left, right):
    """신뢰성 항목 이름 비교. 대소문자와 별칭을 흡수한다 (R-037)."""
    return canonical_reliability_item(left).upper() == canonical_reliability_item(right).upper()


def safe_child(parent, name):
    if not name:
        return parent
    candidate = os.path.abspath(os.path.join(parent, name))
    root = os.path.abspath(DATA_ROOT)
    if os.path.commonpath([root, candidate]) != root:
        raise ValueError("Invalid data path.")
    if not os.path.exists(candidate):
        raise ValueError(f"Data path not found: {name}")
    return candidate


def first_existing_child(parent, names):
    for name in names:
        candidate = os.path.join(parent, name)
        if os.path.isdir(candidate):
            return safe_child(parent, name)
    raise ValueError(f"Data folder not found: {' or '.join(names)}")


def child_dir_containing(parent, keyword):
    if not os.path.isdir(parent):
        raise ValueError(f"Data path not found: {parent}")
    target = keyword.casefold()
    matches = [
        entry.name
        for entry in os.scandir(parent)
        if entry.is_dir() and target in entry.name.casefold()
    ]
    if not matches:
        raise ValueError(f"Data folder containing '{keyword}' was not found.")
    matches.sort(key=lambda name: (0 if name.casefold() == target else 1, name.casefold()))
    return safe_child(parent, matches[0])


def child_dirs(path):
    if not os.path.isdir(path):
        return []
    return sorted(
        entry.name
        for entry in os.scandir(path)
        if entry.is_dir()
    )


# ── R-056: 웨이퍼 다이 맵 ─────────────────────────────────────────────────────
# 지금까지 Wafer Map 은 Serial # 를 12 로 나눈 자리에 점을 찍는 **가짜** 였다.
# 칩 OTP 에 심은 (Wafer No., X, Y) 를 읽어 실제 다이 위치를 찍는다.
#
# 좌표 규칙 (Eden 님 정리):
#   · 유효다이 맵 TXT 는 0/1 격자. 1 = 유효다이, 0 = 격자를 채우기 위한 자리.
#   · 1 이 있는 가장 왼쪽 열 -> X = base, 1 이 있는 가장 위쪽 행 -> Y = base.
#     두 기준을 **각각 독립적으로** 찾으므로 원점 칸 자체는 0 일 수 있다
#     (웨이퍼가 둥글어 거의 항상 그렇다).
#   · 오른쪽으로 +1, 아래로 +1. base 는 11 또는 1 중에서 고른다.
#   · OTP 에는 좌표값이 **그대로** 2진수로 들어간다 (오프셋 없음).
# 전부 표시 전용이다 — 판정·payload·골든에 관여하지 않는다.
WAFER_SETTINGS_FILE = "wafer_map_settings.json"
WAFER_SETTINGS_LOCK = threading.Lock()
FLAT_ZONE_CHOICES = (12, 3, 6, 9)
ORIGIN_BASE_CHOICES = (11, 1)
DIE_MAP_MAX_CELLS = 4_000_000       # 방어용 — 사람이 만드는 맵은 수만 칸 규모다


def wafer_settings_path():
    return os.path.join(app_base_dir(), WAFER_SETTINGS_FILE)


def default_wafer_settings():
    return {
        "die_map_path": "",
        "origin_base": 11,
        "flat_zone": 6,
        "item_wafer": "",
        "item_x": "",
        "item_y": "",
    }


def _coerce_wafer_settings(raw):
    settings = default_wafer_settings()
    if isinstance(raw, dict):
        for key in ("die_map_path", "item_wafer", "item_x", "item_y"):
            value = raw.get(key)
            if isinstance(value, str):
                settings[key] = value.strip()
        try:
            base = int(raw.get("origin_base", settings["origin_base"]))
            if base in ORIGIN_BASE_CHOICES:
                settings["origin_base"] = base
        except (TypeError, ValueError):
            pass
        try:
            zone = int(raw.get("flat_zone", settings["flat_zone"]))
            if zone in FLAT_ZONE_CHOICES:
                settings["flat_zone"] = zone
        except (TypeError, ValueError):
            pass
    return settings


def load_wafer_settings(device=""):
    """Device 별 설정을 읽는다.

    Device 를 키로 두는 이유: 항목명이 Device 마다 다르고 같은 Device 안에서는
    파일마다 같다 (Eden 님 확인 2026-09-16).
    """
    try:
        with io.open(wafer_settings_path(), encoding="utf-8") as fh:
            store = json.load(fh)
    except Exception:
        store = {}
    devices = store.get("devices") if isinstance(store, dict) else None
    saved = (devices or {}).get(device or "", {})
    return _coerce_wafer_settings(saved)


def save_wafer_settings(device, raw):
    settings = _coerce_wafer_settings(raw)
    with WAFER_SETTINGS_LOCK:
        try:
            with io.open(wafer_settings_path(), encoding="utf-8") as fh:
                store = json.load(fh)
        except Exception:
            store = {}
        if not isinstance(store, dict):
            store = {}
        store.setdefault("devices", {})[device or ""] = settings
        write_json_file(wafer_settings_path(), store)
    return settings


def read_die_grid(path):
    """0/1 격자 TXT 를 읽는다. 구분자(공백·쉼표·탭·붙여쓰기)는 줄마다 알아서 가른다."""
    if not path or not os.path.isfile(path):
        raise ValueError("유효다이 맵 파일을 찾을 수 없습니다: %s" % (path or "(미지정)"))
    with io.open(path, encoding="utf-8-sig", errors="replace") as fh:
        text = fh.read()
    grid, unknown = [], 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if "," in stripped:
            cells = stripped.split(",")
        elif "\t" in stripped:
            cells = stripped.split("\t")
        elif " " in stripped:
            cells = stripped.split()
        else:
            cells = list(stripped)
        row = []
        for cell in cells:
            token = cell.strip()
            if not token:
                continue
            if token == "1":
                row.append(1)
            elif token == "0":
                row.append(0)
            else:
                # 0/1 이 아닌 글자는 유효다이가 아닌 것으로 보되, 몇 개였는지 알린다.
                unknown += 1
                row.append(0)
        if row:
            grid.append(row)
    if not grid:
        raise ValueError("격자를 읽지 못했습니다 — 0 과 1 로 된 줄이 없습니다.")
    width = max(len(row) for row in grid)
    if width * len(grid) > DIE_MAP_MAX_CELLS:
        raise ValueError("맵이 너무 큽니다 (%d행 x %d열)." % (len(grid), width))
    # 줄 길이가 들쭉날쭉하면 뒤를 0 으로 채운다 — 좌표는 왼쪽 기준이라 영향이 없다.
    grid = [row + [0] * (width - len(row)) for row in grid]
    return grid, unknown


def die_map_summary(path):
    grid, unknown = read_die_grid(path)
    ones = [(r, c) for r, row in enumerate(grid) for c, value in enumerate(row) if value]
    if not ones:
        raise ValueError("유효다이(1)가 하나도 없습니다.")
    base_row = min(r for r, _c in ones)
    base_col = min(c for _r, c in ones)
    warnings = []
    if unknown:
        warnings.append("0/1 이 아닌 값 %d개는 유효다이가 아닌 것으로 봤습니다." % unknown)
    return {
        "path": os.path.abspath(path),
        "rows": len(grid),
        "cols": len(grid[0]),
        "die_count": len(ones),
        "base_row": base_row,
        "base_col": base_col,
        "span_x": max(c for _r, c in ones) - base_col + 1,
        "span_y": max(r for r, _c in ones) - base_row + 1,
        "origin_is_die": bool(grid[base_row][base_col]),
        "grid": ["".join(str(value) for value in row) for row in grid],
        "warnings": warnings,
    }


def binary_item_value(value):
    """datalog 의 2진수 문자열 측정값을 정수로 바꾼다.

    파서가 이미 숫자로 만들어 둬서 "1010010" 은 1010010.0 으로 들어온다.
    자릿수가 0 과 1 뿐이면 2진수로 다시 읽는다. 8비트라 정수 손실이 없다.
    """
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    text = str(number)
    if any(ch not in "01" for ch in text):
        return None
    return int(text, 2)


def die_coords_for_selection(selection, names):
    """선택한 조건의 판정 회차 파일에서 (Wafer, X, Y) 를 유닛별로 읽는다."""
    _pre, post_files, _base = resolve_selection_file_set(dict(selection))
    path = post_files[-1]                      # 판정은 마지막(최신) Read-out 으로 한다
    records = cached_item_records(path, last_sample=True)
    lowered = {key.strip().lower(): key for key in records}
    found, missing = {}, []
    for role in ("wafer", "x", "y"):
        name = (names.get(role) or "").strip()
        if not name:
            missing.append(role)
            continue
        key = lowered.get(name.lower())
        if key is None:
            missing.append(name)
        else:
            found[role] = key
    coords = {}
    if len(found) == 3:
        by_role = {
            role: {str(rec.get("sample")): binary_item_value(rec.get("value"))
                   for rec in records[key]}
            for role, key in found.items()
        }
        samples = set()
        for table in by_role.values():
            samples |= set(table)
        for sample in samples:
            coords[sample] = {
                "wafer": by_role["wafer"].get(sample),
                "x": by_role["x"].get(sample),
                "y": by_role["y"].get(sample),
            }
    return {
        "coords": coords,
        "missing": missing,
        "file": os.path.basename(path),
    }


def browse_die_map():
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        selected = filedialog.askopenfilename(
            title="유효다이 맵 파일 선택",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
            initialdir=DATA_ROOT if os.path.isdir(DATA_ROOT) else os.getcwd(),
        )
    finally:
        root.destroy()
    if not selected:
        return {"changed": False}
    return dict(die_map_summary(os.path.abspath(selected)), changed=True)


def browse_data_root():
    global DATA_ROOT
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        selected = filedialog.askdirectory(
            title="Select Reliability Test Data folder",
            initialdir=DATA_ROOT if os.path.isdir(DATA_ROOT) else os.getcwd(),
        )
    finally:
        root.destroy()
    if not selected:
        return {"path": DATA_ROOT, "changed": False}
    selected = os.path.abspath(selected)
    if not os.path.isdir(selected):
        raise ValueError("Selected data path was not found.")
    DATA_ROOT = selected
    return {"path": DATA_ROOT, "changed": True, "options": child_dirs(DATA_ROOT)}


# ---- R-080 데이터 파일 저장 -------------------------------------------------
# 분석 조건 패널에서 바로 데이터를 받아 폴더 규칙(§3-1)대로 저장한다.
# 미리보기와 실제 저장이 같은 계획 함수(build_save_plan)를 쓴다 — 화면에 보이는
# 경로와 실제로 파일이 들어가는 경로가 어긋날 수 없게 하려는 것이다.

SAVE_PRE_DEFAULT = "00_Pre"
SAVE_POST_DEFAULT = "01_Post"
# 윈도우에서 폴더명에 못 쓰는 문자. '_' 는 토막을 가르는 글자라 따로 본다.
_FORBIDDEN_NAME_CHARS = set('<>:"/\\|?*') | {chr(c) for c in range(32)}


# R-082: Summary 템플릿은 docs/ 아래 이 이름 하나만 본다. 실행 파일(exe) 옆의 docs/ 를
# 가리키므로, 소스로 돌리든 exe 로 돌리든 같은 자리다.
SUMMARY_TEMPLATE_NAME = "RT_Summary_Template.xlsx"


def summary_template_path():
    return os.path.join(app_base_dir(), "docs", SUMMARY_TEMPLATE_NAME)


def summary_template_state():
    path = summary_template_path()
    return {"path": path, "exists": os.path.isfile(path), "name": SUMMARY_TEMPLATE_NAME}


# ---- R-083 Summary Table ----------------------------------------------------
# 템플릿(docs/RT_Summary_Template.xlsx) 의 'Summary Table' 시트를 신뢰성 항목별 한 줄로
# 채운다. 값은 서버가 들고 있는 Fail 분석 결과(CURRENT_PAYLOADS)에서 만든다 —
# 화면이 보내주는 값을 믿지 않는다. 조건(Product/Ver./Lot) 만 화면에서 받는다.

SUMMARY_SHEET_NAME = "Summary Table"
# R-084: Result 를 온도 3칸으로 쪼갰다. 한 항목이 Room/Hot/Cold 로 나뉘어 시험되고
# 온도마다 Fail 수가 다르다 — 실측 HTOL 은 Room 9 / Hot 1 / Cold 13 이었다.
# 한 칸으로 합치면 어느 온도를 고르느냐에 따라 보고서 숫자가 1에서 13까지 흔들린다.
SUMMARY_TEMPS = ["Room", "Hot", "Cold"]
SUMMARY_COLUMNS = [
    ("product", "Product"), ("ver", "Ver."), ("rel_type", "Rel. Type"),
    ("lot", "Lot ID"), ("rel_item", "Rel. Item"), ("condition", "Condition"),
    ("duration", "Duration"),
    ("result_room", "Room"), ("result_hot", "Hot"), ("result_cold", "Cold"),
    ("fail_item", "Fail Item"), ("judgement", "Judgement"), ("remark", "Remark"),
]
# 헤더는 2줄이다 — Result 만 가로 3칸, 나머지는 세로 2줄 병합.
SUMMARY_HEAD = ([(label, 1, 2) for _, label in SUMMARY_COLUMNS[:7]]
                + [("Result", 3, 1)]
                + [(label, 1, 2) for _, label in SUMMARY_COLUMNS[10:]])
SUMMARY_FIRST_DATA_ROW = 3
# 조건 네 칸(Product/Ver./Rel. Type/Lot ID)은 줄마다 같은 값이라 세로로 병합한다.
SUMMARY_MERGE_COLUMNS = [1, 2, 3, 4]


def summary_fail_item_text(names):
    """Fail 항목이 여러 개면 대표 하나 + '외 N건'. 열 너비가 21자라 전부 늘어놓으면 넘친다.
    대표는 Fail 유닛이 가장 많은 항목이다(동률이면 이름순). 전체 목록은 화면에서 본다."""
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return "%s 외 %d건" % (names[0], len(names) - 1)


def summary_table_rows(selection, run_id=""):
    payloads, _ = current_export_payloads(run_id)
    fail = payloads.get("fail")
    if not fail:
        raise ValueError("Fail 분석 결과가 없습니다. 먼저 분석을 실행하세요.")
    # 화면의 'Marginal 제외' 기본값과 같은 기준을 쓴다 — 화면에서 보는 것과 어긋나면 안 된다.
    excluded = {str(name) for name in ((fail.get("fail_gate") or {}).get("excluded_types")
                                       or [FAIL_MARGINAL_TYPE])}
    default_item = (selection.get("item") or "").strip()
    default_readout = (selection.get("readout") or "").strip()
    if default_readout == AUTO_LATEST_READOUT:
        default_readout = ""

    order = [name for name in (fail.get("total_reliability_items") or []) if name]
    for name in ((fail.get("unit_counts") or {}).get("by_reliability") or {}):
        if name and name not in order:
            order.append(name)

    fallback_readout = (fail.get("judged_readout") or "").strip() or default_readout
    readouts = {}
    for combo in fail.get("total_conditions") or []:
        item = (combo.get("item") or "").strip()
        if item and item not in readouts and combo.get("readout"):
            readouts[item] = combo["readout"]

    default_temp = (selection.get("ft_temp") or "").strip()
    fail_counts = {}       # 신뢰성 항목 -> {테스트 항목명: Fail 유닛 수}
    fail_units = {}        # (신뢰성 항목, 온도) -> Fail 유닛 번호 집합
    for row in fail.get("selected_summary") or []:
        item = (row.get("reliability_item") or default_item).strip()
        name = str(row.get("item") or "").strip()
        if not item or not name:
            continue
        if item not in order:
            order.append(item)
        # 전체 분석은 readout, 단일 조건은 judged_readout 을 단다 — 둘 다 본다.
        readouts.setdefault(item, row.get("judged_readout") or row.get("readout") or fallback_readout)
        if str(row.get("fail_type") or "") in excluded:
            continue
        bucket = fail_counts.setdefault(item, {})
        bucket[name] = bucket.get(name, 0) + (row.get("qty") or 0)
        temp = (row.get("ft_temp") or default_temp).strip()
        units = fail_units.setdefault((item, temp), set())
        for sample in str(row.get("sample_numbers") or "").split(","):
            sample = sample.strip()
            if sample:
                units.add(sample)
    if not order and default_item:
        order = [default_item]

    # R-087: 시험 조건은 사람이 입력한 값이다. 템플릿이 사양을, 설정 파일이 값을 들고 있다.
    try:
        spec = condition_spec()
    except Exception:
        spec = {"items": []}            # 템플릿이 없어도 Summary 는 떠야 한다
    saved_conditions = load_condition_settings(selection, match_any_type=True).get("items") or {}

    # R-089: 체크는 "이 Lot 에서 이 시험을 한다" 는 초기 설정이다. 체크했는데 데이터가
    # 아직 없는 항목도 줄을 만들고 Remark 에 On-going 을 적는다 (Eden 님 확정).
    # 체크하지 않은 항목에 데이터가 있으면 지금처럼 그대로 줄이 나온다 — 분석 범위는 건드리지 않는다.
    selected_items = condition_selected_items(spec, saved_conditions)
    ongoing = [name for name in selected_items if name not in order]
    order = order + ongoing
    ongoing_set = set(ongoing)

    # R-090: 분모는 계획 수량(First~Last)이다 (Eden 님 확정). 계획은 체크한 항목에만 있다.
    # 계획 밖 Serial # 가 섞여 있어도 분모는 계획 수량 그대로 두고 경고만 띄운다.
    plans = {}
    for analysis_item, template_item in selected_items.items():
        entry = saved_conditions.get(template_item) or {}
        plan = planned_sample_range(entry.get("sample_first"), entry.get("sample_last"))
        if plan:
            plans[analysis_item] = plan
    plan_warnings = []

    # 분모는 그 (항목, 온도) 파일의 유닛 수다. 분자와 같은 파일에서 나온 수라야
    # "몇 대 중 몇 대" 가 성립한다 — 온도를 섞으면 분모와 분자가 다른 집합이 된다.
    by_condition = (fail.get("unit_counts") or {}).get("by_condition") or {}

    def result_text(item, temp):
        """(표시 문자열, 칸 툴팁). 계획이 있으면 분모는 계획 수량이다 (R-090)."""
        counts = by_condition.get("%s||%s" % (item, temp))
        if not counts:
            return "", ""                  # 그 온도로는 시험하지 않았다
        fails = len(fail_units.get((item, temp)) or ())
        found = counts.get("total", 0) or 0
        plan = plans.get(item)
        if not plan:
            return "%dF/%d" % (fails, found), ""
        first, last, planned = plan
        units = {str(value) for value in (counts.get("units") or ())}
        note = "계획 %d대 (Serial #%d~#%d)" % (len(planned), first, last)
        if units:
            missing = sorted(planned - units, key=serial_sort_key)
            extra = sorted(units - planned, key=serial_sort_key)
            note += " · 데이터 %d대" % len(units)
            bits = []
            if missing:
                bits.append("누락 " + serial_list_text(missing))
            if extra:
                bits.append("계획 밖 " + serial_list_text(extra))
            if bits:
                note += " · " + " · ".join(bits)
                plan_warnings.append({
                    "item": item, "temp": temp, "planned": len(planned), "found": len(units),
                    "missing": missing, "extra": extra,
                    "text": "%s %s — 계획 %d대 중 데이터 %d대 · %s"
                            % (item, temp, len(planned), len(units), " · ".join(bits)),
                })
        return "%dF/%d" % (fails, len(planned)), note

    rows = []
    for item in order:
        bucket = fail_counts.get(item) or {}
        names = sorted(bucket, key=lambda name: (-bucket[name], name))
        checked = item in selected_items
        results = {temp: result_text(item, temp) for temp in SUMMARY_TEMPS}
        rows.append({
            "product": (selection.get("device") or "").strip(),
            "ver": (selection.get("ver") or "").strip(),
            "rel_type": (selection.get("type") or "").strip(),
            "lot": (selection.get("lot") or "").strip(),
            "rel_item": item,
            # R-087 / R-089: 조건은 체크한 항목에만 적는다 — 안 하는 시험에 조건이 적히면 안 된다.
            "condition": condition_text_for_item(item, spec, saved_conditions) if checked else "",
            # R-088: 입력창에서 받은 Duration 이 있으면 그걸 쓴다 (Eden 님 확정).
            "duration": ((condition_duration_for_item(item, spec, saved_conditions) if checked else "")
                         or readouts.get(item) or fallback_readout),
            "result_room": results["Room"][0],
            "result_hot": results["Hot"][0],
            "result_cold": results["Cold"][0],
            # 화면 전용 — 칸 툴팁으로만 쓰고 템플릿에는 안 들어간다 (R-090)
            "result_notes": {temp: note for temp, (_text, note) in results.items() if note},
            "fail_item": summary_fail_item_text(names),
            "fail_items_all": names,  # 화면 전용 — 템플릿에는 안 들어간다
            "judgement": "",
            "remark": "On-going" if item in ongoing_set else "",      # R-089
        })
    return {
        "columns": [label for _, label in SUMMARY_COLUMNS],
        "keys": [key for key, _ in SUMMARY_COLUMNS],
        "head": [{"label": label, "colspan": colspan, "rowspan": rowspan}
                 for label, colspan, rowspan in SUMMARY_HEAD],
        "subhead": list(SUMMARY_TEMPS),
        "merge_columns": list(SUMMARY_MERGE_COLUMNS),
        "rows": rows,
        "plan_warnings": plan_warnings,     # R-090 — 화면 경고용, 엑셀에는 안 들어간다
        "excluded_types": sorted(excluded),
        "total_analysis": bool(fail.get("total_analysis")),
        "analysis_date": fail.get("analysis_date", ""),
        "template": summary_template_state(),
    }


def _xml_escape(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def set_sheet_cell(sheet_xml, ref, value):
    """시트 XML 의 셀 하나에 문자열 값을 꽂는다. 못 찾으면 None 을 돌려준다.

    빈 셀은 엑셀이 쓴 <c r="A3" s="3"/> 와 openpyxl 이 쓴 <c r="A3" s="3" t="n"></c> 두
    모양으로 온다. 둘 다 받아야 한다 — 템플릿을 어느 도구로 저장했느냐에 따라 달라진다.
    s(서식) 속성은 그대로 두고 t 만 inlineStr 로 바꾼다.
    """
    start = sheet_xml.find('<c r="%s"' % ref)
    if start < 0:
        return None
    gt = sheet_xml.find(">", start)
    if gt < 0:
        return None
    head = sheet_xml[start:gt + 1]
    if head.endswith("/>"):
        end = gt + 1
    else:
        close = sheet_xml.find("</c>", gt)
        if close < 0:
            return None
        end = close + 4
    attrs = head[len('<c r="%s"' % ref):].rstrip(">").rstrip("/")
    attrs = re.sub(r'\s+t="[^"]*"', "", attrs)
    filled = '<c r="%s"%s t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>' % (
        ref, attrs, _xml_escape(value))
    return sheet_xml[:start] + filled + sheet_xml[end:]


def add_sheet_merges(sheet_xml, refs):
    """<mergeCells> 에 병합 범위를 더한다. 없으면 만들어 넣는다."""
    if not refs:
        return sheet_xml
    added = "".join('<mergeCell ref="%s"/>' % ref for ref in refs)
    block = re.search(r'<mergeCells count="(\d+)">(.*?)</mergeCells>', sheet_xml, re.S)
    if block:
        count = int(block.group(1)) + len(refs)
        return (sheet_xml[:block.start()]
                + '<mergeCells count="%d">%s%s</mergeCells>' % (count, block.group(2), added)
                + sheet_xml[block.end():])
    # mergeCells 는 sheetData 바로 뒤에 와야 한다 (OOXML 순서가 틀리면 엑셀이 거부한다).
    anchor = sheet_xml.find("</sheetData>")
    if anchor < 0:
        return sheet_xml
    anchor += len("</sheetData>")
    return (sheet_xml[:anchor]
            + '<mergeCells count="%d">%s</mergeCells>' % (len(refs), added)
            + sheet_xml[anchor:])


def fill_summary_sheet_xml(sheet_xml, rows):
    """템플릿 시트의 빈 데이터 칸에 값만 꽂고, 조건 네 칸을 세로로 병합한다.

    행을 새로 끼워 넣지 않는 것이 핵심이다 — 행을 삽입하면 병합 셀과 행 높이가 틀어진다.
    병합한 칸은 맨 윗줄만 값을 갖는다(엑셀 규칙). 그래서 조건 칸은 첫 줄에만 쓴다.
    """
    written = 0
    skipped = 0
    merge_set = set(SUMMARY_MERGE_COLUMNS)
    for index, row in enumerate(rows):
        excel_row = SUMMARY_FIRST_DATA_ROW + index
        for column, (key, _label) in enumerate(SUMMARY_COLUMNS, start=1):
            if column in merge_set and index:
                continue                      # 병합 범위의 아래쪽 칸은 비워 둔다
            value = row.get(key)
            if value is None or str(value) == "":
                continue
            ref = "%s%d" % (xlsx_col_name(column), excel_row)
            updated = set_sheet_cell(sheet_xml, ref, value)
            if updated is None:
                skipped += 1
                continue
            sheet_xml = updated
            written += 1
    if len(rows) > 1:
        last = SUMMARY_FIRST_DATA_ROW + len(rows) - 1
        sheet_xml = add_sheet_merges(sheet_xml, [
            "%s%d:%s%d" % (xlsx_col_name(column), SUMMARY_FIRST_DATA_ROW,
                           xlsx_col_name(column), last)
            for column in SUMMARY_MERGE_COLUMNS
        ])
    return sheet_xml, written, skipped


def build_summary_workbook(selection, run_id=""):
    state = summary_template_state()
    if not state["exists"]:
        raise ValueError("Summary 템플릿이 없습니다: %s" % state["path"])
    data = summary_table_rows(selection, run_id)
    rows = data["rows"]
    with zipfile.ZipFile(state["path"]) as source:
        names = source.namelist()
        payloads = {name: source.read(name) for name in names}
    sheet_path = summary_sheet_path(payloads)
    sheet_xml = payloads[sheet_path].decode("utf-8")
    sheet_xml, written, skipped = fill_summary_sheet_xml(sheet_xml, rows)
    if skipped:
        raise ValueError(
            "템플릿의 빈 행이 모자랍니다 — %d칸을 못 넣었습니다. "
            "'%s' 시트에 서식이 잡힌 빈 행을 더 만들어 주세요 (지금 %d줄 필요)."
            % (skipped, SUMMARY_SHEET_NAME, len(rows)))
    payloads[sheet_path] = sheet_xml.encode("utf-8")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        for name in names:                      # 원본 순서를 그대로 지킨다
            out.writestr(name, payloads[name])
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    parts = [part for part in ("RT_Summary",
                               (selection.get("device") or "").strip(),
                               (selection.get("ver") or "").strip(), stamp) if part]
    filename = re.sub(r'[\\/:*?"<>|]+', "_", "_".join(parts)) + ".xlsx"
    return filename, buffer.getvalue(), written, len(rows)


def summary_sheet_path(payloads):
    """workbook.xml 에서 'Summary Table' 시트의 실제 XML 경로를 찾는다.
    시트 순서가 바뀌어도 sheet1.xml 로 못 박지 않기 위해서다."""
    # 속성 순서를 가정하지 않는다 — 엑셀은 Id 를 먼저, openpyxl 은 Target 을 먼저 쓴다.
    def attr(tag, name):
        found = re.search(r'\b%s="([^"]*)"' % re.escape(name), tag)
        return found.group(1) if found else ""

    workbook = payloads["xl/workbook.xml"].decode("utf-8")
    rel_id = ""
    for tag in re.findall(r"<sheet\b[^>]*/?>", workbook):
        if attr(tag, "name") == SUMMARY_SHEET_NAME:
            rel_id = attr(tag, "r:id") or attr(tag, "id")
            break
    if not rel_id:
        raise ValueError("템플릿에 '%s' 시트가 없습니다." % SUMMARY_SHEET_NAME)
    rels = payloads["xl/_rels/workbook.xml.rels"].decode("utf-8")
    target = ""
    for tag in re.findall(r"<Relationship\b[^>]*/?>", rels):
        if attr(tag, "Id") == rel_id:
            target = attr(tag, "Target")
            break
    if not target:
        raise ValueError("템플릿의 시트 관계를 읽지 못했습니다.")
    path = target.lstrip("/")
    return path if path.startswith("xl/") else "xl/" + path


# ---- R-087 시험 조건(Condition) ---------------------------------------------
# 입력칸의 사양은 코드가 아니라 템플릿의 'Condition 입력창' 시트가 정한다.
# Eden 님이 템플릿만 고치면 입력창이 따라 바뀐다. 해석이 안 되는 문구는 버리지 않고
# 자유 입력으로 떨어뜨린 뒤 원문을 힌트로 보여준다 — R-037 처럼 조용히 사라지면 안 된다.

CONDITION_SHEET_NAME = "Condition 입력창"
CONDITION_SETTINGS_FILE = "condition_settings.json"
CONDITION_SETTINGS_LOCK = threading.Lock()
# R-105: 템플릿에 없는 신뢰성 항목을 사람이 더한 것. 사람마다 다르므로 저장소에 올리지 않는다.
CUSTOM_ITEMS_FILE = "custom_items.json"
CUSTOM_ITEMS_LOCK = threading.Lock()
CONDITION_FIRST_ROW = 3
CONDITION_ADD_MARK = "+ add"
# 템플릿 항목 이름 -> 툴의 RELIABILITY_ITEMS 이름. 나머지(LTOL·ELFR·ESD_MM)는
# 툴이 분석하지 않으므로 입력만 받고 Summary 에는 줄이 생기지 않는다.
CONDITION_ITEM_ALIASES = {"ESD_HBM": "HBM", "ESD_CDM": "CDM"}


def condition_settings_path():
    return os.path.join(app_base_dir(), CONDITION_SETTINGS_FILE)


def custom_items_path():
    return os.path.join(app_base_dir(), CUSTOM_ITEMS_FILE)


def load_custom_items():
    """R-105: 사람이 더한 항목의 '정의' 만 보관한다.

    입력칸(fields)은 저장하지 않고 **본뜬 항목에서 그때그때 복제**한다. 파싱 결과를
    통째로 저장해 두면 템플릿이 바뀌었을 때 조용히 옛 구조로 남는다 — 정본은 여전히
    템플릿이어야 한다.
    """
    with CUSTOM_ITEMS_LOCK:
        try:
            with io.open(custom_items_path(), encoding="utf-8") as fh:
                store = json.load(fh)
        except Exception:
            store = {}
    items = store.get("items") if isinstance(store, dict) else None
    return [entry for entry in (items or []) if isinstance(entry, dict) and entry.get("item")]


def save_custom_items(items):
    with CUSTOM_ITEMS_LOCK:
        write_json_file(custom_items_path(), {"items": items,
                                              "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
    return items


def add_custom_item(payload):
    """항목 하나를 더한다. 이름은 파일명 토막으로도 쓰이므로 폴더명과 같은 규칙으로 막는다."""
    name = str((payload or {}).get("item") or "").strip()
    errors = []
    _value, errs = validate_name_token("항목 이름", name)
    errors += errs
    if name and " " in name:
        errors.append("항목 이름에는 공백을 쓸 수 없습니다 — 파일명 토막이 밀립니다.")
    spec_items = []
    try:
        spec_items = [entry["item"] for entry in (condition_spec().get("items") or [])]
    except Exception:
        spec_items = []
    if name and any(reliability_item_equal(name, known) for known in spec_items):
        errors.append("'%s' 은(는) 이미 있는 항목입니다." % name)
    copy_from = str((payload or {}).get("copy_from") or "").strip()
    if copy_from and copy_from not in spec_items:
        errors.append("본뜰 항목 '%s' 을(를) 찾을 수 없습니다." % copy_from)
    if errors:
        raise ValueError(errors[0])
    entry = {
        "item": name,
        "label": str((payload or {}).get("label") or "").strip() or name,
        "sample_size": str((payload or {}).get("sample_size") or "").strip(),
        "has_readout": bool((payload or {}).get("has_readout", True)),
        "copy_from": copy_from,
    }
    items = [row for row in load_custom_items() if not reliability_item_equal(row["item"], name)]
    items.append(entry)
    save_custom_items(items)
    return entry


def delete_custom_item(name):
    name = str(name or "").strip()
    items = load_custom_items()
    kept = [row for row in items if not reliability_item_equal(row["item"], name)]
    if len(kept) == len(items):
        raise ValueError("'%s' 은(는) 더한 항목이 아닙니다 — 템플릿 항목은 지울 수 없습니다." % name)
    save_custom_items(kept)
    return {"deleted": name}


def condition_settings_key(selection):
    """조건 폴더 하나를 가리키는 키. 같은 Lot 을 다시 분석하면 입력값이 그대로 뜬다."""
    return "||".join((selection.get(name) or "").strip()
                     for name in ("device", "type", "ver", "lot", "purpose"))


def _xlsx_attr(tag, name):
    found = re.search(r'\b%s="([^"]*)"' % re.escape(name), tag)
    return found.group(1) if found else ""


def _xlsx_text(xml):
    return html_module.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", xml, re.S)))


def read_xlsx_sheet(blobs, sheet_name):
    """표준 라이브러리만으로 시트 한 장을 읽는다 -> ({"A1": "값"}, ["A5:A6", ...]).

    엑셀은 sharedStrings, openpyxl 은 inlineStr 로 쓴다. 둘 다 받는다.
    """
    workbook = blobs["xl/workbook.xml"].decode("utf-8")
    rel_id = ""
    for tag in re.findall(r"<sheet\b[^>]*/?>", workbook):
        if _xlsx_attr(tag, "name") == sheet_name:
            rel_id = _xlsx_attr(tag, "r:id") or _xlsx_attr(tag, "id")
            break
    if not rel_id:
        raise ValueError("템플릿에 '%s' 시트가 없습니다." % sheet_name)
    target = ""
    for tag in re.findall(r"<Relationship\b[^>]*/?>", blobs["xl/_rels/workbook.xml.rels"].decode("utf-8")):
        if _xlsx_attr(tag, "Id") == rel_id:
            target = _xlsx_attr(tag, "Target")
            break
    if not target:
        raise ValueError("템플릿의 '%s' 시트 관계를 읽지 못했습니다." % sheet_name)
    path = target.lstrip("/")
    path = path if path.startswith("xl/") else "xl/" + path
    xml = blobs[path].decode("utf-8")

    shared = []
    if "xl/sharedStrings.xml" in blobs:
        shared = [_xlsx_text(block) for block in
                  re.findall(r"<si>(.*?)</si>", blobs["xl/sharedStrings.xml"].decode("utf-8"), re.S)]

    cells = {}
    data = re.search(r"<sheetData>(.*?)</sheetData>", xml, re.S)
    for match in re.finditer(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", data.group(1) if data else "", re.S):
        tag, inner = "<c" + match.group(1) + ">", match.group(2) or ""
        ref, kind = _xlsx_attr(tag, "r"), _xlsx_attr(tag, "t")
        if not ref:
            continue
        if kind == "s":
            raw = re.search(r"<v>(.*?)</v>", inner, re.S)
            index = int(raw.group(1)) if raw and raw.group(1).isdigit() else -1
            value = shared[index] if 0 <= index < len(shared) else ""
        elif kind == "inlineStr":
            value = _xlsx_text(inner)
        else:
            raw = re.search(r"<v>(.*?)</v>", inner, re.S)
            value = html_module.unescape(raw.group(1)) if raw else ""
        if value != "":
            cells[ref] = value
    merges = [ref for ref in (_xlsx_attr(tag, "ref")
              for tag in re.findall(r"<mergeCell\b[^>]*/?>", xml)) if ref]
    return cells, merges


def xlsx_col_index(letters):
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch.upper()) - 64)
    return index


def spread_xlsx_merges(cells, merges):
    """병합 범위의 값을 범위 전체로 퍼뜨리고, 각 칸이 속한 범위를 같이 돌려준다."""
    spread = dict(cells)
    span = {}
    for ref in merges:
        head, tail = ref.split(":")
        c1, r1 = re.match(r"([A-Z]+)(\d+)", head).groups()
        c2, r2 = re.match(r"([A-Z]+)(\d+)", tail).groups()
        value = cells.get(head, "")
        for ci in range(xlsx_col_index(c1), xlsx_col_index(c2) + 1):
            for ri in range(int(r1), int(r2) + 1):
                key = "%s%d" % (xlsx_col_name(ci), ri)
                span[key] = ref
                if value != "":
                    spread.setdefault(key, value)
    return spread, span


def parse_condition_choice(raw):
    """템플릿 문구 한 칸을 입력칸 사양으로 바꾼다.

    받는 문구 (전부 실제 템플릿에 있는 모양이다):
      125 (Default), 직접입력                 기본 125 + 자유 입력
      130 (Default), 110                      선택지 둘
      85 (고정값)                              수정 불가
      PWR, GND, I/O 체크박스 선택              다중 선택
      "500cls, 1000cls (Default), 직접입력"으로 드랍다운
      "96hrs (if Ta= 130), 256hrs (if Ta = 110)"로 자동입력
      N/A                                     칸 없음
    해석이 안 되면 버리지 않고 자유 입력으로 떨어뜨리고 원문을 힌트로 남긴다.
    """
    text = (raw or "").strip()
    if not text or text.upper() == "N/A":
        return None
    field = {"raw": text, "label": "", "options": [], "default": "", "free": False,
             "fixed": "", "note": "", "kind": "input", "mode": "",
             "auto_key": "", "auto": {}, "rel_default": {}}

    # R-088: "..." 으로 드랍다운 / "..." 로 자동입력 — 따옴표 안이 알맹이고 뒤는 지시어다.
    quoted = re.match(r'^["\u201c\u201d](.*?)["\u201c\u201d]\s*(?:(?:으)?로)?\s*(.*)$', text, re.S)
    body = text
    if quoted:
        body = quoted.group(1).strip()
        field["mode"] = "auto" if "자동" in quoted.group(2) else "dropdown"

    # R-088: 체크박스 다중 선택 (ESD 의 Mode)
    # R-106: 템플릿 문구가 "체크박스 선택" 에서 "체크박스로 선택" 으로 바뀌었다. 조사까지
    # 받아주지 않으면 통째로 드랍다운으로 떨어져 선택지가 'I','O를 체크박스로 선택' 로 깨진다.
    checkbox = re.match(r"^(.*?)\s*체크박스(?:로)?\s*선택\s*$", body, re.S)
    if checkbox:
        field["kind"] = "checkbox"
        head = re.sub(r"[를을]\s*$", "", checkbox.group(1).strip())
        field["options"] = [part.strip() for part in head.split(",") if part.strip()]
        return field

    # R-088: 자동입력 — 값마다 조건이 붙는다. 96hrs (if Ta= 130)
    if field["mode"] == "auto":
        # R-106: 템플릿이 값 사이를 ',' 에서 '/' 로 바꿨다. 둘 다 받는다.
        for token in re.split(r"(?<=\))\s*[,/]\s*", body):
            hit = re.match(r"^(.*?)\s*\(\s*if\s*([^=]+?)\s*=\s*([^)]+?)\s*\)$", token.strip(), re.I)
            if not hit:
                continue
            field["auto_key"] = hit.group(2).strip()
            field["auto"][hit.group(3).strip()] = hit.group(1).strip()
        if field["auto"]:
            field["kind"] = "auto"
            field["options"] = list(field["auto"].values())
            field["default"] = field["options"][0]
            return field
        field["note"] = text
        return field
    # R-106: Rel. Type 에 따라 기본값이 갈리는 칸 (HTOL Duration).
    #   168(Default if ERT)/500(Default if Qual.)/1000(Default if Qual. (Q100))/직접입력
    # 선택지는 전부 살리고, 어느 것이 기본인지는 Rel. Type 별로 따로 적어 둔다.
    # 이 갈래가 없으면 아래 'if' 검사에 걸려 입력칸이 통째로 안내문구가 되어 사라진다.
    if re.search(r"\(\s*Default\s+if\s", body, re.I):
        for token in re.split(r"/(?![^(]*\))", body):
            token = token.strip()
            if not token:
                continue
            if token == "직접입력":
                field["free"] = True
                continue
            hit = re.match(r"^(.+?)\s*\(\s*Default\s+if\s+(.+?)\s*\)$", token, re.I)
            value = hit.group(1).strip() if hit else token
            if value and value not in field["options"]:
                field["options"].append(value)
            if hit:
                field["rel_default"][hit.group(2).strip()] = value
        return field

    if "\n" in body or re.search(r"\bif\b", body):
        field["note"] = text                 # 조건부인데 지시어가 없으면 안내로만
        return field

    head = re.match(r"^([^:]{1,40}):\s*(.+)$", body, re.S)
    if head and not re.match(r"^[-\d]", head.group(1).strip()):
        field["label"], body = head.group(1).strip(), head.group(2).strip()
    for token in [part.strip() for part in re.split(r"[/,]", body) if part.strip()]:
        if token == "직접입력":
            field["free"] = True
            continue
        fixed = re.match(r"^(.*?)\s*\(고정값\)$", token)
        if fixed:
            field["fixed"] = fixed.group(1).strip()
            field["default"] = field["fixed"]
            continue
        default = re.match(r"^(.*?)\s*\(Default\)$", token, re.I)
        value = default.group(1).strip() if default else token
        if value and value not in field["options"]:
            field["options"].append(value)
        if default:
            field["default"] = value
    if not field["default"] and field["options"]:
        field["default"] = field["options"][0]
    if not field["options"] and not field["free"] and not field["fixed"]:
        field["free"] = True                 # 해석 실패 -> 자유 입력 + 원문 힌트
    # R-088: 선택지가 하나뿐이면 "기본값이고 필요하면 고친다" 로 읽어 직접 입력도 받는다
    # (Eden 님 확정: ESD 의 Start/End/Step 은 전부 Default 이고 직접입력이 되어야 한다).
    if len(field["options"]) == 1 and not field["fixed"]:
        field["free"] = True
    return field


REL_TYPE_SHEET_NAME = "Rel. Type 별 기본선택사항"
REL_TYPE_FIRST_ROW = 3
# Eden 님이 지우려다 남은 열 — 받을 입력칸이 없어 읽지 않는다.
REL_TYPE_SKIP_COLUMNS = ("Class",)


def rel_type_defaults():
    """R-096: Rel. Type 별 '기본 선택 항목 + 조건'. 템플릿 시트가 정본이다.

    A열에 값이 있으면 새 Rel. Type 블록이 시작되고, A가 빈 행은 같은 블록으로 읽는다.
    B열(기본선택항목 수)은 검산용이다 — 읽은 수와 다르면 경고를 올린다. 조용히 틀어지면
    "왜 항목이 하나 빠졌지" 를 한참 못 찾는다(R-037 과 같은 실수).
    조건 열은 2행의 라벨을 키로 쓴다. 'N/A' 와 빈칸은 값 없음이다.
    """
    state = summary_template_state()
    out = {"sheet": REL_TYPE_SHEET_NAME, "types": {}, "order": [], "warnings": []}
    if not state["exists"]:
        out["warnings"].append("Summary 템플릿이 없습니다: %s" % state["path"])
        return out
    try:
        with zipfile.ZipFile(state["path"]) as source:
            blobs = {name: source.read(name) for name in source.namelist()}
        cells, _merges = read_xlsx_sheet(blobs, REL_TYPE_SHEET_NAME)
    except Exception as exc:
        out["warnings"].append("'%s' 시트를 읽지 못했습니다: %s" % (REL_TYPE_SHEET_NAME, exc))
        return out

    columns = []
    for letter in [chr(code) for code in range(ord("D"), ord("Z") + 1)]:
        label = (cells.get("%s2" % letter) or "").strip()
        if label and label not in REL_TYPE_SKIP_COLUMNS:
            columns.append((letter, label))

    rows = sorted({int(re.match(r"[A-Z]+(\d+)", ref).group(1)) for ref in cells})
    expected, current = {}, ""
    for row in rows:
        if row < REL_TYPE_FIRST_ROW:
            continue
        name = (cells.get("A%d" % row) or "").strip()
        item = (cells.get("C%d" % row) or "").strip()
        if name:
            current = name
            out["types"].setdefault(current, {})
            if current not in out["order"]:
                out["order"].append(current)
            count = (cells.get("B%d" % row) or "").strip()
            if count:
                expected[current] = count
        if not current or not item:
            continue
        values = {}
        for letter, label in columns:
            raw = (cells.get("%s%d" % (letter, row)) or "").strip()
            if raw and raw.upper() != "N/A":
                values[label] = raw
        out["types"][current][item] = values

    for name, count in expected.items():
        try:
            want = int(float(count))
        except (TypeError, ValueError):
            continue
        got = len(out["types"].get(name) or {})
        if want != got:
            out["warnings"].append(
                "'%s' 의 기본선택항목 수는 %d 인데 %d개를 읽었습니다 — 템플릿을 확인하세요."
                % (name, want, got))
    return out


def condition_field_group(label, header):
    """입력칸이 어느 묶음에 드는지. Summary 의 Condition 한 줄과 Duration 칸이 이걸 본다.

    묶음은 화면 순서가 아니라 '쓰임' 이다 — env/volt 는 Condition 줄에 들어가고,
    dur 는 Duration 칸, spec 은 'Op. Max' 같은 말을 실제 전압으로 바꿔 쓸 때,
    vsample 은 Stress Voltage 당 Sample 수 칸이 가져간다.
    """
    name = (label or "").strip()
    head = (header or "").strip()
    if name == "Duration":
        return "dur"
    if "Spec" in head or "Spec" in name:
        return "spec"
    if "Sample" in head:
        return "vsample"
    if name in ("Vcc", "Start Voltage", "End Voltage", "Step", "Current Input"):
        return "volt"
    return "env"


def condition_spec():
    """템플릿의 Condition 시트를 읽어 항목별 입력칸 사양을 만든다."""
    state = summary_template_state()
    if not state["exists"]:
        raise ValueError("Summary 템플릿이 없습니다: %s" % state["path"])
    with zipfile.ZipFile(state["path"]) as source:
        blobs = {name: source.read(name) for name in source.namelist()}
    cells, merges = read_xlsx_sheet(blobs, CONDITION_SHEET_NAME)
    spread, span = spread_xlsx_merges(cells, merges)

    def wide(ref):
        rng = span.get(ref)
        if not rng:
            return False
        head, tail = rng.split(":")
        return (xlsx_col_index(re.match(r"([A-Z]+)", head).group(1))
                != xlsx_col_index(re.match(r"([A-Z]+)", tail).group(1)))

    # R-106: 템플릿이 '항목 1개 = 여러 줄, 라벨은 줄마다' 에서 '항목 1개 = 한 줄, 라벨은
    # 2행 머리글' 구조로 바뀌었다. 예전처럼 열 글자를 코드에 박아두면 조건 열을 하나
    # 끼울 때마다 코드가 통째로 밀린다 (R-099 때 실제로 열다섯 군데를 고쳤다).
    # 그래서 열 글자를 박지 않고 '찾는다':
    #   입력칸 = 2행 머리글이 그 열에서 시작하는 열 (병합이면 좌상단이 그 열)
    #   단위칸 = 그 입력칸과 다음 입력칸 사이에 낀 열 (없으면 단위 없음)
    # Mode(M2) 처럼 단위칸이 없는 열도, Step(R2) 처럼 머리글만 병합이 안 된 열도
    # 이 규칙 하나로 똑같이 풀린다.
    COL_ITEM, COL_SS = "A", "B"
    FIRST_FIELD_COL = "E"                 # A~D 는 Rel. Item / S/S / Sample # 자리다
    HEADER_GROUP_ROW, HEADER_LABEL_ROW = 1, 2

    def col_letter(index):
        letters = ""
        while index > 0:
            index, rest = divmod(index - 1, 26)
            letters = chr(65 + rest) + letters
        return letters

    def merge_rows(ref):
        """이 칸이 속한 병합의 (좌상단 열, 첫 줄, 끝 줄). 병합이 아니면 자기 자신."""
        hit = re.match(r"([A-Z]+)(\d+)", ref)
        rng = span.get(ref)
        if not rng:
            return hit.group(1), int(hit.group(2)), int(hit.group(2))
        head, tail = rng.split(":")
        top = re.match(r"([A-Z]+)(\d+)", head)
        return top.group(1), int(top.group(2)), int(re.match(r"[A-Z]+(\d+)", tail).group(1))

    last_index = xlsx_col_index(FIRST_FIELD_COL)
    for ref in cells:
        hit = re.match(r"([A-Z]+)(\d+)$", ref)
        if hit and int(hit.group(2)) <= HEADER_LABEL_ROW:
            last_index = max(last_index, xlsx_col_index(hit.group(1)))

    found = []
    for index in range(xlsx_col_index(FIRST_FIELD_COL), last_index + 1):
        letter = col_letter(index)
        start_col, start_row, _ = merge_rows(letter + "%d" % HEADER_LABEL_ROW)
        if start_col != letter:
            continue                      # 단위칸이거나 병합이 이어지는 칸
        label = (cells.get("%s%d" % (start_col, start_row)) or "").strip()
        if not label or label.upper() == "N/A":
            continue
        header = (spread.get(letter + "%d" % HEADER_GROUP_ROW) or "").strip()
        found.append({"col": letter, "index": index, "label": label,
                      "header": header if start_row == HEADER_LABEL_ROW else label})

    columns = []
    for n, entry in enumerate(found):
        nxt = found[n + 1]["index"] if n + 1 < len(found) else last_index + 1
        entry["unit_col"] = col_letter(entry["index"] + 1) if nxt - entry["index"] >= 2 else ""
        entry["group"] = condition_field_group(entry["label"], entry["header"])
        columns.append(entry)

    starts = []
    for row in range(CONDITION_FIRST_ROW, 300):
        name = cells.get(COL_ITEM + "%d" % row)
        if name and name.strip().lower().startswith(CONDITION_ADD_MARK):
            break
        if name:
            starts.append(row)
        elif starts and row - starts[-1] > 6:
            break
    items = []
    for start in starts:
        label = cells[COL_ITEM + "%d" % start].strip()
        key = re.split(r"\s*\(", label)[0].strip()
        fields, notes = [], []
        for column in columns:
            ref = column["col"] + "%d" % start
            raw = spread.get(ref)
            if wide(ref):
                text = (raw or "").strip()
                if text and text.upper() != "N/A":
                    notes.append(text)    # 여러 열에 걸친 칸은 입력칸이 아니라 안내문구다
                continue
            choice = parse_condition_choice(raw)
            if not choice:
                continue                  # 빈 칸과 N/A 는 입력칸을 만들지 않는다
            unit = ""
            if column["unit_col"]:
                unit = (spread.get(column["unit_col"] + "%d" % start) or "").strip()
                if unit.upper() == "N/A":
                    unit = ""
            # 여러 항목에 걸쳐 세로로 병합된 칸(Vcc Spec. 의 V3:V5)은 값이 하나다. 저장 키를
            # 병합 범위로 잡아 그 항목들이 같은 칸을 공유하게 한다 (R-088 에서 이어진 규칙).
            _, top, bottom = merge_rows(ref)
            shared = span.get(ref, "") if bottom > top else ""
            fields.append(dict(choice, group=column["group"], label=column["label"],
                               unit=unit, shared=shared))
        # R-106: 칸 순서는 템플릿 열 순서 그대로다 — 화면은 그 순서로 세로를 맞춘다.
        # R-099: B 열은 S/S(샘플 수량) 기본값이다. ESD 와 LU 는 비워 두셨다 (Eden 님).
        sample_size = (spread.get(COL_SS + "%d" % start) or "").strip()
        if sample_size.upper() == "N/A":
            sample_size = ""
        items.append({
            "item": key, "label": label, "notes": notes, "fields": fields,
            "sample_size": sample_size, "custom": False,       # R-105
            "duration": None, "analysis_item": CONDITION_ITEM_ALIASES.get(key, key),
        })
    # R-105: 사람이 더한 항목을 템플릿 항목 뒤에 붙인다. 입력칸은 '본뜬 항목' 에서 복제한다.
    known = {entry["item"] for entry in items}
    by_name = {entry["item"]: entry for entry in items}
    for extra in load_custom_items():
        if extra["item"] in known:
            continue
        source = by_name.get(extra.get("copy_from") or "")
        fields = []
        for field in (source or {}).get("fields", []):
            copied = dict(field)
            # 공유 칸(Datasheet Spec. 의 K3:K6 같은)은 복제하지 않는다 — 더한 항목이
            # 원래 항목들과 값을 나눠 쓰면 한 곳을 고칠 때 같이 바뀐다.
            copied.pop("shared", None)
            fields.append(copied)
        items.append({
            "item": extra["item"],
            "label": extra.get("label") or extra["item"],
            "notes": [], "fields": fields, "duration": None,
            "analysis_item": extra["item"],
            "sample_size": extra.get("sample_size") or "",
            "custom": True,                      # 화면이 '지우기' 를 붙일 때 쓴다
            "copy_from": extra.get("copy_from") or "",
            "has_readout": bool(extra.get("has_readout", True)),
        })
    # R-096: Rel. Type 별 기본값을 같이 싣는다 — 화면이 창을 열 때 바로 쓴다.
    # R-106/107/108: 화면이 세로를 맞추려면 '템플릿이 정한 열 순서' 를 알아야 한다.
    return {"sheet": CONDITION_SHEET_NAME, "template": state, "items": items,
            "columns": [{"label": c["label"], "group": c["group"], "header": c["header"]}
                        for c in columns],
            "rel_types": rel_type_defaults()}


def load_condition_settings(selection, match_any_type=False):
    key = condition_settings_key(selection)
    with CONDITION_SETTINGS_LOCK:
        try:
            with io.open(condition_settings_path(), encoding="utf-8") as fh:
                store = json.load(fh)
        except Exception:
            store = {}
    if not isinstance(store, dict):
        store = {}
    conditions = store.get("conditions") or {}
    entry = conditions.get(key) or {}
    if not entry and match_any_type and not (selection.get("type") or "").strip():
        # R-094: 시험 조건은 데이터 저장 창(Plan)에서 Rel. Type 까지 정해 저장하지만, 분석은
        # Rel. Type 을 '전체'(빈 값)로 두고 하는 일이 많다. 그때는 나머지 네 칸이 같은 저장값이
        # 정확히 하나일 때만 그것을 쓴다 — 둘 이상이면 어느 쪽인지 모르니 고르지 않는다.
        want = [(selection.get(name) or "").strip() for name in ("device", "ver", "lot", "purpose")]
        matches = [
            value for stored_key, value in conditions.items()
            if [part for index, part in enumerate(stored_key.split("||")) if index != 1] == want
        ]
        if len(matches) == 1:
            entry = matches[0] or {}
    return {"key": key, "updated": entry.get("updated", ""), "items": entry.get("items") or {}}


def save_condition_settings(selection, items):
    key = condition_settings_key(selection)
    clean = {}
    for name, entry in (items or {}).items():
        values = {str(k): ("" if v is None else str(v)) for k, v in (entry.get("values") or {}).items()}
        clean[str(name)] = {
            "selected": bool(entry.get("selected")),      # R-089
            "sample_size": str(entry.get("sample_size") or "").strip(),   # R-099
            "sample_first": str(entry.get("sample_first") or "").strip(),
            "sample_last": str(entry.get("sample_last") or "").strip(),
            "values": values,
        }
    with CONDITION_SETTINGS_LOCK:
        try:
            with io.open(condition_settings_path(), encoding="utf-8") as fh:
                store = json.load(fh)
        except Exception:
            store = {}
        if not isinstance(store, dict):
            store = {}
        store.setdefault("conditions", {})[key] = {
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "selection": {name: (selection.get(name) or "").strip()
                          for name in ("device", "type", "ver", "lot", "purpose")},
            "items": clean,
        }
        write_json_file(condition_settings_path(), store)
    return load_condition_settings(selection)


def condition_field_key(field):
    """저장 키. 여러 항목에 걸쳐 병합된 칸(Datasheet Spec.)은 범위를 키로 써서 공유한다."""
    if field.get("shared"):
        return "shared:%s" % field["shared"]
    return "%s:%s" % (field["group"], field["label"])


def condition_entry(analysis_item, spec):
    for item in (spec or {}).get("items", []):
        if item["analysis_item"] == analysis_item or item["item"] == analysis_item:
            return item
    return None


def serial_sort_key(value):
    text = str(value).strip()
    return (0, int(text), "") if text.isdigit() else (1, 0, text)


def planned_sample_range(first, last):
    """R-090: 투입 Serial # 범위. 둘 다 정수이고 First <= Last 일 때만 계획으로 본다."""
    first, last = str(first or "").strip(), str(last or "").strip()
    if not first.isdigit() or not last.isdigit():
        return None
    start, end = int(first), int(last)
    if end < start or end - start + 1 > 100000:
        return None
    return (start, end, {str(value) for value in range(start, end + 1)})


def serial_list_text(values, limit=6):
    shown = ", ".join("#%s" % value for value in values[:limit])
    return shown if len(values) <= limit else "%s 외 %d개" % (shown, len(values) - limit)


def condition_selected_items(spec, settings):
    """R-089: 체크한 항목. 분석 항목명 -> 템플릿 항목명 (ESD_HBM -> HBM 처럼 다르다)."""
    out = {}
    for entry in (spec or {}).get("items", []):
        if ((settings or {}).get(entry["item"]) or {}).get("selected"):
            out[entry["analysis_item"]] = entry["item"]
    return out


def condition_values(entry, settings):
    """저장값 + 기본값을 합쳐 필드별 최종 값을 만든다. 공유 칸은 어느 항목에 적혔든 찾는다."""
    settings = settings or {}
    saved = (settings.get(entry["item"]) or {}).get("values") or {}
    out = {}
    for field in entry["fields"]:
        key = condition_field_key(field)
        raw = (saved.get(key) or "").strip()
        if not raw and field.get("shared"):
            for other in settings.values():
                raw = ((other or {}).get("values") or {}).get(key, "").strip()
                if raw:
                    break
        out[key] = raw or field.get("fixed") or field.get("default") or ""
    return out


def _with_unit(text, unit):
    unit = (unit or "").strip()
    if not unit or not text or text.strip().lower().endswith(unit.lower()):
        return text
    return text + unit


def condition_duration_for_item(analysis_item, spec, settings):
    """입력창에서 받은 Duration. HAST·uHAST 는 Ta 값에 따라 자동으로 정해진다."""
    entry = condition_entry(analysis_item, spec)
    if not entry:
        return ""
    values = condition_values(entry, settings)
    for field in entry["fields"]:
        if field["group"] != "dur":
            continue
        if field.get("kind") == "auto":
            source = ""
            for other in entry["fields"]:
                if other["label"] == field.get("auto_key"):
                    source = values.get(condition_field_key(other), "")
                    break
            return (field.get("auto") or {}).get(source, "")
        return values.get(condition_field_key(field), "")
    return ""


def condition_text_for_item(analysis_item, spec, settings):
    """Summary 의 Condition 칸에 넣을 한 줄.

      일반   Ta 125℃ / Vcc 5.5V
      ESD    PWR, GND, I/O / 500V ~ 3k (Step: 500V)      (Eden 님 확정 표기)

    Vcc 의 'Op. Max' 처럼 스펙을 가리키는 값은 Datasheet Spec. 에 적은 전압으로 바꿔 쓴다.
    Duration 과 'Stress Voltage 당 Sample 수' 는 각자 제 칸이 있으므로 여기 넣지 않는다.
    """
    entry = condition_entry(analysis_item, spec)
    if not entry:
        return ""
    values = condition_values(entry, settings)
    def value_of(field):
        return values.get(condition_field_key(field), "")
    spec_value = ""
    for field in entry["fields"]:
        if field["group"] == "spec":
            spec_value = value_of(field)

    volts = {}
    parts = []
    for field in entry["fields"]:
        if field["group"] not in ("env", "volt") or field.get("note"):
            continue
        text = value_of(field)
        if not text:
            continue
        label = field["label"]
        if label in ("Start Voltage", "End Voltage", "Step"):
            volts[label] = _with_unit(text, field.get("unit"))
            continue
        if field.get("kind") == "checkbox":
            parts.append(text)                  # 고른 것만 쉼표로 (Mode)
            continue
        if spec_value and re.search(r"\b(max|min)\b", text, re.I):
            text = spec_value                   # 'Op. Max' -> 실제 전압
        parts.append("%s %s" % (label, _with_unit(text, field.get("unit"))))
    if volts.get("Start Voltage") and volts.get("End Voltage"):
        span = "%s ~ %s" % (volts["Start Voltage"], volts["End Voltage"])
        if volts.get("Step"):
            span += " (Step: %s)" % volts["Step"]
        parts.append(span)
    return " / ".join(parts)


def browse_data_files():
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        selected = filedialog.askopenfilenames(
            title="저장할 데이터 파일 선택",
            filetypes=[("데이터 파일", "*.csv *.CSV *.xlsx"), ("All files", "*.*")],
            initialdir=DATA_ROOT if os.path.isdir(DATA_ROOT) else os.getcwd(),
        )
    finally:
        root.destroy()
    files = []
    for path in selected or ():
        path = os.path.abspath(path)
        files.append({"path": path, "name": os.path.basename(path), "kind": guess_file_kind(path)})
    return {"files": files}


def safe_new_child(parent, name):
    """아직 없어도 되는 경로를 만든다. safe_child 와 달리 존재 검사를 하지 않고,
    DATA_ROOT 밖으로 나가는 것만 막는다 (저장 대상은 아직 없는 폴더다)."""
    if not name:
        raise ValueError("Empty folder name.")
    candidate = os.path.abspath(os.path.join(parent, name))
    root = os.path.abspath(DATA_ROOT)
    if os.path.commonpath([root, candidate]) != root:
        raise ValueError("Invalid data path.")
    return candidate


def validate_name_token(label, value, allow_underscore=False, required=True,
                        allow_trailing_dot=False):
    text = (value or "").strip()
    errors = []
    if not text:
        if required:
            errors.append("%s 을(를) 입력하세요." % label)
        return text, errors
    if not allow_underscore and "_" in text:
        errors.append("%s 에는 언더바(_)를 쓸 수 없습니다 — 폴더명 토막이 밀립니다." % label)
    bad = sorted({ch for ch in text if ch in _FORBIDDEN_NAME_CHARS})
    if bad:
        shown = " ".join(ch if ch.isprintable() else "\\x%02x" % ord(ch) for ch in bad)
        errors.append("%s 에 폴더명으로 쓸 수 없는 문자가 있습니다: %s" % (label, shown))
    # R-098: 마침표로 끝나는 것을 막는 이유는 윈도우가 '이름이 마침표로 끝나는 폴더' 를
    # 못 만들기 때문이다. 그런데 Ver.·Rel. Type·Lot No. 는 폴더명 가운데 토막이라
    # 마침표가 있어도 폴더명 자체는 마침표로 끝나지 않는다. 그 셋만 풀어준다 —
    # 안 그러면 'Qual.' 과 'PCN Qual.' 을 아예 쓸 수 없다(실제로 막혀 있었다).
    # Product 는 그 자체가 폴더명이고 Purpose 는 폴더명의 마지막 토막이라 그대로 막는다.
    if text.endswith(".") and not allow_trailing_dot:
        errors.append("%s 은(는) 마침표로 끝날 수 없습니다." % label)
    return text, errors


def find_condition_folder(device_path, ver, rel_type, lot, purpose):
    """조건 네 가지가 '정확히' 같은 폴더를 찾는다. 구분이 빈 값이면 4토막 폴더만 맞는다 —
    device_data_folders 의 필터(비면 전체)와 의미가 다르다. 저장은 전체가 아니라
    '바로 이 조건' 하나를 가리켜야 하므로 따로 둔다."""
    for name in child_dirs(device_path):
        parsed = parse_data_folder_name(name)
        if not parsed:
            continue
        if (parsed["ver"] == ver and parsed["type"] == rel_type
                and parsed["lot"] == lot and parsed["purpose"] == purpose):
            return parsed
    return None


def next_folder_sequence(device_path):
    """같은 Device 폴더 안에서 파서가 인정한 폴더들의 최대 순번 + 1 (두 자리)."""
    best = -1
    for name in child_dirs(device_path):
        if not parse_data_folder_name(name):
            continue
        head = name.split("_", 1)[0].strip().rstrip(".")
        if head.isdigit():
            best = max(best, int(head))
    return "%02d" % (best + 1)


def condition_folder_name(sequence, ver, rel_type, lot, purpose):
    parts = [sequence, ver] + ([rel_type] if rel_type else []) + [lot, purpose]
    return "_".join(parts)


def guess_file_kind(path):
    """파일명만 보고 Pre/Post 를 추측한다. 항목 토막이 RELIABILITY_ITEMS 에 걸리면 Post.
    실데이터 54개(Test Data/SM3502Q 네 조건)에 돌려 54/54 맞았다. 틀리면 화면에서 고친다."""
    parsed = parse_post_file_name(path)
    if not parsed:
        return "pre"
    if any(reliability_item_equal(parsed["item"], item) for item in RELIABILITY_ITEMS):
        return "post"
    return "pre"


def describe_post_file(path):
    """Post 로 저장했을 때 Reliability Items / Read-out / FT Temp. 에 어떻게 잡히는지
    미리 보여준다. 저장은 막지 않고 경고만 한다 — 판정에 쓰이지 않을 뿐이다."""
    parsed = parse_post_file_name(path)
    if not parsed:
        return None, ["파일명을 해석할 수 없습니다 — 드롭다운에 뜨지 않습니다."]
    warnings = []
    item = canonical_reliability_item(parsed["item"])
    if not any(reliability_item_equal(item, known) for known in RELIABILITY_ITEMS):
        warnings.append("신뢰성 항목 '%s' 은(는) 목록 9종에 없어 Reliability Items 에 뜨지 않습니다."
                        % parsed["item"])
    temps = file_ft_temps(path)
    if not temps:
        warnings.append("온도코드를 못 읽어 FT Temp. 에 뜨지 않습니다 "
                        "(RR/ER=Room, RH/EH=Hot, RC/EC=Cold. RT 는 인식 안 됩니다).")
    if parsed["readout_missing"]:
        warnings.append("리드아웃 토막이 없어 Read-out 이 'Post' 하나로 잡힙니다.")
    return {"item": item, "readout": parsed["readout"],
            "ft_temp": temps[0] if temps else None}, warnings


def save_file_name(path, kind, ft_temp, item, readout):
    """R-100: 저장될 파일 이름. 정보는 **맨 뒤**에 붙인다 (Eden 님 확정).

        Post   <원본이름>_Post_<FT Temp>_<항목>_<Readout><확장자>
        Pre    <원본이름>_Pre<확장자>

    맨 앞이 아니라 맨 뒤인 이유: 분석기는 파일명 **두 번째 토막**을 온도 코드로 읽고
    (SM3502Q_ER04_... -> Room) 끝 두 토막을 항목·리드아웃으로 읽는다. 앞에 붙이면
    두 번째 토막이 밀려 온도 판별이 깨진다. 뒤에 붙이면 기존 규칙이 그대로 산다.
    """
    stem, ext = os.path.splitext(os.path.basename(path or ""))
    parts = [stem, "Post" if kind == "post" else "Pre"]
    if kind == "post":
        parts += [t for t in (ft_temp, item, readout) if t]
    return "_".join(part for part in parts if part) + ext


def build_save_plan(payload):
    """입력값을 검증하고 '어디에 무엇이 들어가는지'를 통째로 계산한다.
    errors 가 비어야만 저장할 수 있다 (can_save)."""
    sel = payload.get("selection") or {}
    errors = []
    device, errs = validate_name_token("Product", sel.get("device")); errors += errs   # R-092: 화면 라벨과 같게
    # R-098: 가운데 토막 셋은 마침표로 끝나도 된다 (Qual. · PCN Qual.).
    ver, errs = validate_name_token("Ver.", sel.get("ver"), allow_trailing_dot=True); errors += errs
    rel_type, errs = validate_name_token("Reliability Type", sel.get("type"), required=False,
                                         allow_trailing_dot=True); errors += errs
    lot, errs = validate_name_token("Lot No.", sel.get("lot"), allow_trailing_dot=True); errors += errs
    purpose, errs = validate_name_token("Purpose", sel.get("purpose"), allow_underscore=True); errors += errs
    if rel_type and rel_type not in RELIABILITY_TYPES:
        errors.append("Reliability Type 은 %s 중 하나이거나 비어 있어야 합니다."
                      % " · ".join(RELIABILITY_TYPES))

    # R-101: DATA PATH 자체가 없으면 폴더를 만들 수 없다. 전에는 이 검사가 없어서
    # 미리보기가 "새 폴더 생성" 이라고 보여주고 버튼도 활성화된 채로 등록을 누르면
    # 그제서야 날것의 [WinError 3] 가 떴다 — 만들 수 없는 걸 만들 수 있다고 말한 셈이다.
    # 폴더명 계산은 그대로 해서 미리보기는 살리고, 저장만 막는다.
    data_root_path = os.path.abspath(DATA_ROOT)
    data_root_exists = os.path.isdir(data_root_path)
    if not data_root_exists:
        errors.append("DATA PATH 가 없습니다: %s — 왼쪽 위 '경로 변경' 으로 바꾸세요." % data_root_path)

    device_path = base = folder = None
    device_exists = folder_exists = False
    if device and not [e for e in errors if "DATA PATH" not in e]:
        device_path = safe_new_child(os.path.abspath(DATA_ROOT), device)
        device_exists = os.path.isdir(device_path)
        found = find_condition_folder(device_path, ver, rel_type, lot, purpose) if device_exists else None
        if found:
            folder, folder_exists = found["name"], True
        else:
            sequence = next_folder_sequence(device_path) if device_exists else "00"
            folder = condition_folder_name(sequence, ver, rel_type, lot, purpose)
        # 되읽기 검증 — 만들 이름을 파서에 다시 넣어 같은 값으로 돌아오는지 본다.
        # 예) 구분을 비우고 Lot 에 'ERT' 를 넣으면 5토막으로 읽혀 Lot 과 Purpose 가 밀린다.
        back = parse_data_folder_name(folder)
        if not back or (back["ver"], back["type"], back["lot"], back["purpose"]) != (ver, rel_type, lot, purpose):
            errors.append("폴더명 '%s' 이(가) 규칙대로 되읽히지 않습니다 — "
                          "Lot No. 나 Purpose 가 구분 토막으로 읽히고 있지 않은지 확인하세요." % folder)
        else:
            base = os.path.join(device_path, folder)

    subdirs = {}
    for kind, keyword, default in (("pre", "pre", SAVE_PRE_DEFAULT), ("post", "post", SAVE_POST_DEFAULT)):
        name, exists = default, False
        if base and os.path.isdir(base):
            # 이미 00_Pre 가 아닌 이름(Pre_old 등)을 쓰고 있으면 그 폴더를 그대로 쓴다.
            try:
                name = os.path.basename(child_dir_containing(base, keyword))
                exists = True
            except ValueError:
                pass
        subdirs[kind] = {"name": name, "exists": exists,
                         "path": os.path.join(base, name) if base else None}

    files_out = []
    seen = set()
    for entry in payload.get("files") or []:
        path = (entry.get("path") or "").strip()
        source_name = os.path.basename(path)
        kind = (entry.get("kind") or "").strip().lower()
        if kind not in ("pre", "post"):
            kind = guess_file_kind(path)
        # R-100: 줄마다 받는 세 칸. 비어 있으면 파일명에서 읽은 값으로 채운다.
        guessed, _ = describe_post_file(path) if path else (None, [])
        guessed = guessed or {}
        ft_temp = (entry.get("ft_temp") or "").strip() or (guessed.get("ft_temp") or "")
        item = (entry.get("item") or "").strip() or (guessed.get("item") or "")
        readout = (entry.get("readout") or "").strip() or (guessed.get("readout") or "")
        if kind != "post":
            ft_temp = item = readout = ""
        elif item and not item_has_readout(item):
            readout = ""                       # R-102: ESD·LU 는 리드아웃 토막이 없다
        name = save_file_name(path, kind, ft_temp, item, readout)
        info = {"path": path, "source_name": source_name, "name": name, "kind": kind,
                "ft_temp": ft_temp, "item": item, "readout": readout,
                "guess": guess_file_kind(path), "guessed": guessed,
                "parsed": None, "conflict": False, "size": None, "warnings": []}
        if not path or not os.path.isfile(path):
            errors.append("파일을 찾을 수 없습니다: %s" % (name or path))
            info["warnings"].append("파일을 찾을 수 없습니다.")
        else:
            info["size"] = os.path.getsize(path)
        if os.path.splitext(name)[1].lower() not in (".csv", ".xlsx"):
            info["warnings"].append("확장자가 .csv / .xlsx 가 아니라 분석에서 읽지 않습니다.")
        if kind == "post":
            # R-100: 세 칸은 Post 에서 필수다. 비면 분석 드롭다운에 안 뜬다.
            needed = [("FT Temp.", ft_temp), ("신뢰성 항목", item)]
            if not item or item_has_readout(item):          # R-102
                needed.append(("Read-out", readout))
            for label, value in needed:
                if not value:
                    errors.append("%s 의 %s 을(를) 고르세요." % (source_name, label))
            for label, value in (("신뢰성 항목", item), ("Read-out", readout)):
                if value and "_" in value:
                    errors.append("%s 의 %s 에는 언더바(_)를 쓸 수 없습니다 — 파일명 토막이 밀립니다." % (source_name, label))
            # 되읽기 검증 — 만든 이름을 분석기 파서에 다시 넣어 같은 값으로 돌아오는지 본다.
            if ft_temp and item and (readout or not item_has_readout(item)) and not errors:
                back = parse_post_file_name(name)
                # R-102: 리드아웃이 없는 항목은 파서가 마지막 토막을 항목으로 읽고
                # readout 을 "Post" 하나로 잡는다 — 그게 정상이므로 항목만 대조한다.
                readout_ok = (back["readout"].casefold() == readout.casefold()) if readout \
                    else bool(back and back["readout_missing"])
                if not back or not reliability_item_equal(back["item"], item) or not readout_ok:
                    info["warnings"].append("만든 이름이 규칙대로 되읽히지 않습니다: %s" % name)
                elif not (ft_temp_from_code(back["temp_code"]) == ft_temp
                          or ft_temp in file_ft_temps(name)):
                    info["warnings"].append("온도 %s 를 파일명에서 못 읽습니다 — FT Temp. 에 안 뜹니다." % ft_temp)
                # 원본 이름의 온도코드와 고른 온도가 다르면 두 온도에 다 잡힌다.
                source_temp = ft_temp_from_code(parse_post_file_name(source_name)["temp_code"]) \
                    if parse_post_file_name(source_name) else None
                if source_temp and source_temp != ft_temp:
                    info["warnings"].append(
                        "파일명의 온도코드는 %s 인데 %s 로 지정했습니다 — 두 온도 모두에 잡힙니다."
                        % (source_temp, ft_temp))
            # R-100: 경고는 '저장될 이름' 기준이다 — 원본 이름은 어차피 바뀐다.
            parsed, warns = describe_post_file(name)
            info["parsed"] = parsed
            # R-102: 리드아웃이 없는 항목에서 "리드아웃 토막이 없다" 는 경고가 아니다.
            if item and not item_has_readout(item):
                warns = [w for w in warns if "리드아웃" not in w]
            info["warnings"] += warns
        key = (kind, name.casefold())
        if key in seen:
            errors.append("같은 이름으로 저장되는 파일이 둘 있습니다: %s" % name)
        seen.add(key)
        target_dir = subdirs[kind]["path"]
        if target_dir:
            destination = os.path.join(target_dir, name)
            if os.path.isfile(destination):
                info["conflict"] = True
                info["warnings"].append("같은 이름의 파일이 이미 있습니다.")
            if path and os.path.normcase(os.path.abspath(path)) == os.path.normcase(destination):
                errors.append("원본과 저장 위치가 같습니다: %s" % name)
        files_out.append(info)
    # R-097: '시험 등록' 은 파일 없이 폴더만 만든다. 파일 관련 검사만 건너뛰고
    # 이름 검증·되읽기 검증은 그대로 탄다 — 폴더명이 틀리면 등록도 막아야 한다.
    folder_only = bool(payload.get("folder_only"))
    if not files_out and not folder_only:
        errors.append("저장할 파일을 하나 이상 고르세요.")

    overwrite = bool(payload.get("overwrite"))
    conflicts = sum(1 for f in files_out if f["conflict"])
    if files_out and conflicts == len(files_out) and not overwrite:
        # 전부 충돌이면 저장을 눌러도 0건이 복사된다. 성공처럼 보이는 빈 저장을 막는다.
        errors.append("고른 파일이 전부 같은 이름으로 이미 있습니다 — 덮어쓰기를 선택하거나 파일을 바꾸세요.")
    return {
        "selection": {"device": device, "type": rel_type, "ver": ver, "lot": lot, "purpose": purpose},
        "folder_only": folder_only,                      # R-097
        "data_root": data_root_path,
        "data_root_exists": data_root_exists,            # R-101
        "device_exists": device_exists,
        "folder": folder,
        "folder_exists": folder_exists,
        "base": base,
        "subdirs": subdirs,
        "files": files_out,
        "overwrite": overwrite,
        "errors": errors,
        "can_save": not errors,
        "counts": {
            "pre": sum(1 for f in files_out if f["kind"] == "pre"),
            "post": sum(1 for f in files_out if f["kind"] == "post"),
            "conflict": conflicts,
            "to_copy": len(files_out) - (0 if overwrite else conflicts),
        },
    }


def register_test_folder(payload):
    """R-097 '시험 등록': 데이터가 나오기 전에 조건 폴더와 Pre/Post 하위 폴더를 미리 만든다.

    시험 투입 시점에는 파일이 없다. 폴더를 먼저 만들어 두면 나중에 데이터만 넣으면 된다.
    이미 있으면 아무것도 바꾸지 않고 '기존 폴더' 로 돌려준다 (makedirs exist_ok).
    """
    payload = dict(payload or {})
    payload["folder_only"] = True
    payload["files"] = []
    plan = build_save_plan(payload)
    if not plan["can_save"]:
        raise ValueError(plan["errors"][0])
    created = not os.path.isdir(plan["base"])
    os.makedirs(plan["base"], exist_ok=True)
    made = []
    for kind in ("pre", "post"):
        path = plan["subdirs"][kind]["path"]
        if not os.path.isdir(path):
            made.append(os.path.basename(path))
        os.makedirs(path, exist_ok=True)
    return {"selection": plan["selection"], "folder": plan["folder"], "base": plan["base"],
            "subdirs": plan["subdirs"], "folder_created": created, "subdirs_created": made}


def save_data_files(payload):
    plan = build_save_plan(payload)
    if not plan["can_save"]:
        raise ValueError(plan["errors"][0])
    os.makedirs(plan["base"], exist_ok=True)          # Device 폴더도 같이 만들어진다
    for kind in {f["kind"] for f in plan["files"]}:
        os.makedirs(plan["subdirs"][kind]["path"], exist_ok=True)
    copied, skipped = [], []
    for info in plan["files"]:
        destination = os.path.join(plan["subdirs"][info["kind"]]["path"], info["name"])
        if info["conflict"] and not plan["overwrite"]:
            skipped.append(info["name"])
            continue
        # R-100: 복사다 (Eden 님 확정) — 원본은 그대로 남는다.
        shutil.copy2(info["path"], destination)
        copied.append({"name": info["name"], "kind": info["kind"], "path": destination,
                       "source_name": info.get("source_name") or info["name"]})
    return {"selection": plan["selection"], "folder": plan["folder"], "base": plan["base"],
            "subdirs": plan["subdirs"], "copied": copied, "skipped": skipped,
            "folder_created": not plan["folder_exists"]}


def parse_data_folder_name(name):
    """조건 폴더명을 읽는다. R-079 로 4토막과 5토막을 모두 받는다.

      4토막  순번_Ver_Lot_Purpose                 -> type = ""
      5토막  순번_Ver_구분_Lot_Purpose             -> type = 그 구분값

    5토막으로 읽는 조건은 "3번째 토막이 RELIABILITY_TYPES 에 있다" 하나뿐이다.
    Purpose 에 언더바가 들어갈 수 있으므로 남은 토막은 전부 Purpose 로 되붙인다.
    """
    parts = name.split("_")
    if len(parts) < 4:
        return None
    sequence = parts[0].strip().rstrip(".")
    if not sequence.isdigit():
        return None
    if len(parts) >= 5 and parts[2].strip() in RELIABILITY_TYPES:
        ver, rel_type, lot = parts[1], parts[2], parts[3]
        purpose = "_".join(parts[4:])
    else:
        ver, lot = parts[1], parts[2]
        rel_type = ""
        purpose = "_".join(parts[3:])
    return {
        "name": name,
        "ver": ver.strip(),
        "type": rel_type.strip(),
        "lot": lot.strip(),
        "purpose": purpose.strip(),
    }


def device_data_folders(device_path, ver=None, purpose=None, lot=None, rel_type=None):
    matches = []
    for name in child_dirs(device_path):
        parsed = parse_data_folder_name(name)
        if not parsed:
            continue
        if ver and parsed["ver"] != ver:
            continue
        # R-079: rel_type 이 비어 있으면 필터를 걸지 않는다 (4토막 폴더 호환).
        if rel_type and parsed["type"] != rel_type:
            continue
        if purpose and parsed["purpose"] != purpose:
            continue
        if lot and parsed["lot"] != lot:
            continue
        matches.append(parsed)
    return matches


def selected_data_path(selection):
    device = selection.get("device", "").strip()
    ver = selection.get("ver", "").strip()
    purpose = selection.get("purpose", "").strip()
    lot = selection.get("lot", "").strip()
    # R-079: Reliability Type 은 선택 축이다 — 필수에 넣지 않는다. 값이 있을 때만
    # 폴더를 좁히는 데 쓴다. 필수로 만들면 4토막 폴더가 선택 불가가 된다(c4958dd).
    rel_type = selection.get("type", "").strip()
    if not all([device, ver, purpose, lot]):
        raise ValueError("Device, Ver., Purpose, and Lot No. are required.")
    device_path = safe_child(DATA_ROOT, device)
    matches = device_data_folders(device_path, ver, purpose, lot, rel_type)
    if not matches:
        raise ValueError("Matching reliability data folder was not found.")
    return safe_child(device_path, matches[0]["name"])


def data_files(path):
    if not os.path.isdir(path):
        return []
    return sorted(
        entry.path
        for entry in os.scandir(path)
        if entry.is_file() and os.path.splitext(entry.name)[1].lower() in (".csv", ".xlsx")
    )


def _token_looks_like_readout(token):
    # 리드아웃 토큰(1000hrs, 168h, 500)은 항상 숫자를 포함한다. 반대로
    # RELIABILITY_ITEMS(HTOL, HAST, uHAST, TC, PTC, HTSL, HBM, CDM, LU)에는
    # 숫자를 포함하는 이름이 하나도 없어 이 기준과 절대 충돌하지 않는다.
    return bool(re.search(r"\d", token))


def parse_post_file_name(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    parts = [part.strip() for part in stem.split("_") if part.strip()]
    if not parts:
        return None
    temp_code = parts[1] if len(parts) > 1 else ""
    last = parts[-1]
    if len(parts) >= 2 and _token_looks_like_readout(last):
        item = parts[-2]
        readout = last
        readout_missing = False
    else:
        # 리드아웃 토큰이 없다 (예: "..._HTOL.CSV"). 파일을 버리지 않고
        # 기본 리드아웃 "Post" 하나로 취급한다 - 판정은 이 파일 하나로 한다.
        item = last
        readout = "Post"
        readout_missing = True
    if not item:
        return None
    return {
        "stem": stem,
        "temp_code": temp_code,
        "item": item,
        "readout": readout,
        "readout_missing": readout_missing,
    }


def post_file_contains_item(path, item):
    if not item:
        return False
    parsed = parse_post_file_name(path)
    return bool(parsed and reliability_item_equal(parsed["item"], item))   # R-037


def post_file_matches(path, item, readout):
    parsed = parse_post_file_name(path)
    if not parsed:
        return False
    return post_file_contains_item(path, item) and parsed["readout"].casefold() == readout.casefold()


def ft_temp_from_code(value):
    text = value.casefold()
    code = re.sub(r"[^a-z0-9]", "", text)
    if "room" in text or code.startswith(("rr", "er")):
        return "Room"
    if "hot" in text or code.startswith(("rh", "eh")):
        return "Hot"
    if "cold" in text or code.startswith(("rc", "ec")):
        return "Cold"
    return None


def file_matches_ft_temp(path, ft_temp):
    stem = os.path.splitext(os.path.basename(path))[0]
    parts = [part.strip() for part in re.split(r"[_\-\s]+", stem) if part.strip()]
    candidates = parts or [stem]
    return any(ft_temp_from_code(part) == ft_temp for part in candidates)


def file_ft_temps(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    parts = [part.strip() for part in re.split(r"[_\-\s]+", stem) if part.strip()]
    temps = []
    for part in parts or [stem]:
        temp = ft_temp_from_code(part)
        if temp and temp not in temps:
            temps.append(temp)
    return temps


def post_file_matches_ft_temp(path, item, readout, ft_temp):
    parsed = parse_post_file_name(path)
    if not parsed:
        return False
    if not post_file_contains_item(path, item):
        return False
    if parsed["readout"].casefold() != readout.casefold():
        return False
    return ft_temp_from_code(parsed["temp_code"]) == ft_temp or file_matches_ft_temp(path, ft_temp)


def readout_sort_key(value):
    parts = re.split(r"(\d+)", value)
    return [int(part) if part.isdigit() else part.casefold() for part in parts]


def post_file_readouts(path, item):
    if not item:
        return []
    readouts = set()
    for file_path in data_files(path):
        parsed = parse_post_file_name(file_path)
        if parsed and post_file_contains_item(file_path, item):
            readouts.add(parsed["readout"])
    return sorted(readouts, key=readout_sort_key)


def post_file_ft_temps(path, item, readout):
    if not item or not readout:
        return []
    available_temps = set()
    for file_path in data_files(path):
        parsed = parse_post_file_name(file_path)
        if not parsed:
            continue
        if reliability_item_equal(parsed["item"], item) and parsed["readout"].casefold() == readout.casefold():   # R-037
            for temp in file_ft_temps(file_path):
                available_temps.add(temp)
    order = {"Room": 0, "Hot": 1, "Cold": 2}
    return sorted(available_temps, key=lambda temp: order.get(temp, 99))


AUTO_LATEST_READOUT = "__latest__"


def resolve_auto_readout(post_dir, item, readout):
    # "최신 자동" 선택(sentinel) 이면 그 시점에 존재하는 회차 중 readout_sort_key
    # 기준 마지막 것으로 해석한다. 특정 회차를 고른 경우는 그대로 통과시켜
    # "500hrs 시점으로 다시 판정" 같은 기존 동작을 유지한다.
    if readout != AUTO_LATEST_READOUT:
        return readout
    options = post_file_readouts(post_dir, item)
    return options[-1] if options else ""


def resolve_selection_files(selection):
    pre_path, post_files, base = resolve_selection_file_set(selection)
    return pre_path, post_files[-1], base


def resolve_selection_file_set(selection):
    base = selected_data_path(selection)
    item = selection.get("item", "").strip()
    ft_temp = selection.get("ft_temp", "").strip()
    if not item or not ft_temp:
        raise ValueError("Reliability Items, Read-out, and FT Temp. are required.")
    post_dir = child_dir_containing(base, "post")
    readout = resolve_auto_readout(post_dir, item, selection.get("readout", "").strip())
    selection["readout"] = readout
    if not readout:
        raise ValueError("Reliability Items, Read-out, and FT Temp. are required.")
    include_pre = selection_includes_pre(selection)
    pre_files = []
    if include_pre:
        pre_dir = child_dir_containing(base, "pre")
        pre_files = [path for path in data_files(pre_dir) if file_matches_ft_temp(path, ft_temp)]
    post_files = [path for path in data_files(post_dir) if post_file_matches_ft_temp(path, item, readout, ft_temp)]
    if include_pre and not pre_files:
        raise ValueError(f"No {ft_temp} Pre data file was found in 00_Pre.")
    if not post_files:
        raise ValueError("선택 된 시험의 Data가 없습니다.")
    return pre_files[-1] if pre_files else None, sorted(post_files, key=stage_sort_key), base


def post_folder_items(post_path):
    """R-103: Post 폴더 파일명에서 읽히는 신뢰성 항목. 파일명만 보므로 싸다."""
    items = []
    try:
        names = sorted(os.listdir(post_path))
    except OSError:
        return items
    for name in names:
        if os.path.splitext(name)[1].lower() not in (".csv", ".xlsx"):
            continue
        parsed = parse_post_file_name(name)
        if not parsed:
            continue
        item = canonical_reliability_item(parsed["item"])
        if item and item not in items:
            items.append(item)
    return items


def reliability_item_options(data_path, selection):
    """R-103: Reliability Items 목록을 Plan 기준으로 짠다 (Eden 님 확정).

    체크한 항목이 앞, 계획에 없는데 데이터가 있는 항목이 뒤("계획 밖" 표시)다.
    **계획이 아예 없으면 지금까지대로 전체 목록**을 돌려준다 — R-087 이전에 쌓인
    데이터에는 Plan 기록이 없어서, 거르면 예전 Lot 을 아예 못 연다.
    계획 밖 항목을 숨기지 않는 이유도 같다: 시험했는데 체크를 빠뜨린 데이터가
    화면에서 조용히 사라지면 안 된다(R-037 과 같은 사고).
    """
    try:
        spec = condition_spec()
    except Exception:
        spec = {"items": []}
    saved = load_condition_settings(selection).get("items") or {}
    planned = []
    for entry in spec.get("items") or []:
        if (saved.get(entry["item"]) or {}).get("selected"):
            name = canonical_reliability_item(entry.get("analysis_item") or entry["item"])
            if name and name not in planned:
                planned.append(name)
    found = []
    try:
        found = post_folder_items(child_dir_containing(data_path, "post"))
    except (ValueError, OSError):
        found = []
    if not planned:
        return {"path": data_path, "options": list(RELIABILITY_ITEMS), "labels": {},
                "planned": [], "unplanned": [], "has_plan": False}
    # 계획 밖 항목도 항목 탭과 같은 순서로 보여준다 — 파일 이름순은 사람이 쓰는 순서가 아니다.
    extra = sorted((item for item in found if item not in planned), key=reliability_sort_key)
    return {"path": data_path, "options": planned + extra,
            "labels": {item: "%s (계획 밖)" % item for item in extra},
            "planned": planned, "unplanned": extra, "has_plan": True}


def lookup_options(query):
    field = query.get("field", ["type"])[0]
    if field not in LOOKUP_FIELDS:
        raise ValueError("Invalid lookup field.")
    if field == "device":
        return {"path": DATA_ROOT, "options": child_dirs(DATA_ROOT)}
    device = query.get("device", [""])[0].strip()
    if not device:
        return {"path": DATA_ROOT, "options": []}
    device_path = safe_child(DATA_ROOT, device)
    # R-079: rel_type 이 비어 있어도 아래 단계를 막지 않는다. 옛 구조는 type 이 비면
    # ver/lot/purpose 를 전부 빈 목록으로 돌려보내 4토막 폴더가 선택 불가였다.
    rel_type = query.get("type", [""])[0].strip()
    if field == "type":
        options = sorted({entry["type"] for entry in device_data_folders(device_path) if entry["type"]})
        return {"path": device_path, "options": options}
    if field == "ver":
        options = sorted({entry["ver"] for entry in device_data_folders(device_path, rel_type=rel_type)})
        return {"path": device_path, "options": options}
    ver = query.get("ver", [""])[0].strip()
    if not ver:
        return {"path": device_path, "options": []}
    if field == "lot":
        options = sorted({entry["lot"] for entry in device_data_folders(device_path, ver=ver, rel_type=rel_type)})
        return {"path": device_path, "options": options}
    lot = query.get("lot", [""])[0].strip()
    if not lot:
        return {"path": device_path, "options": []}
    if field == "purpose":
        options = sorted({entry["purpose"] for entry in device_data_folders(device_path, ver=ver, lot=lot, rel_type=rel_type)})
        return {"path": device_path, "options": options}
    purpose = query.get("purpose", [""])[0].strip()
    matches = device_data_folders(device_path, ver, purpose, lot, rel_type)
    data_path = safe_child(device_path, matches[0]["name"]) if matches else device_path
    if field == "item":
        return reliability_item_options(data_path, {       # R-103
            "device": device, "type": rel_type, "ver": ver, "lot": lot, "purpose": purpose})
    item = query.get("item", [""])[0].strip()
    if field == "readout":
        try:
            post_path = child_dir_containing(data_path, "post")
        except ValueError:
            return {"path": data_path, "options": []}
        return {"path": data_path, "options": post_file_readouts(post_path, item)}
    readout = query.get("readout", [""])[0].strip()
    if field == "ft_temp":
        try:
            post_path = child_dir_containing(data_path, "post")
        except ValueError:
            return {"path": data_path, "options": []}
        readout = resolve_auto_readout(post_path, item, readout)
        return {"path": data_path, "options": post_file_ft_temps(post_path, item, readout)}
    return {"path": data_path, "options": []}


def update_job(job_id, **updates):
    with JOB_LOCK:
        job = JOBS.setdefault(job_id, {})
        job.update(updates)


def get_job(job_id):
    with JOB_LOCK:
        job = JOBS.get(job_id)
        return dict(job) if job else None


def decorate_selected_summary_condition(payload, reliability_item, ft_temp, readout):
    """단일 조건 분석의 selected_summary 행에 Total 분석과 동일한 식별 필드를 싣는다.

    decorate_combo_payload() 와 달리 item_key 재발급이나 items dict 재구성은 하지
    않는다 (§U1에서 없앤 화면 열의 값만 복구하면 되고, items 키 구조를 바꾸면
    프런트엔드 단일 조건 표시 로직에 영향을 줄 수 있어 범위를 넘어선다).
    """
    # R-038: 단일 조건에서도 전체 분석과 같은 모양의 unit_counts 를 만든다 —
    # 프런트가 by_reliability 하나만 보고 두 경로를 똑같이 처리하게 하려는 것.
    counts = payload.get("unit_counts") or {}
    if counts and "by_reliability" not in counts:
        payload["unit_counts"] = dict(
            counts,
            by_reliability={reliability_item or "": dict(counts)},
            by_condition={f"{reliability_item or ''}||{ft_temp or ''}": dict(counts)},
        )
    # R-083: Summary 의 Duration 칸이 읽는 자리. 단일 조건에서도 전체 분석과 같게 둔다.
    if readout:
        payload["judged_readout"] = readout
    if not reliability_item and not ft_temp and not readout:
        return payload
    for row in payload.get("selected_summary", []):
        row["reliability_item"] = reliability_item
        row["ft_temp"] = ft_temp
        row["judged_readout"] = readout
    return payload


def run_analyze_job(job_id, pre_path, post_path, bin1_only, cleanup_files=True, cache_key=None, mode="pass", include_pre=True, reliability_item="", run_id="", post_history=None, ft_temp="", readout=""):
    def progress(percent, message):
        update_job(job_id, progress=percent, message=message)

    try:
        progress(22, "Starting")
        app, payload = analyze_to_json(pre_path, post_path, bin1_only, progress, include_pre)
        payload = payload_with_items(app, payload, mode, "saved" if cache_key else "none")
        apply_post_readout_history_to_payload(payload, post_history)
        decorate_selected_summary_condition(payload, reliability_item, ft_temp, readout)
        if mode == "pass":
            summary_counts = payload.get("summary_counts") or {}
            payload["item_counts"] = [
                {
                    "reliability_item": reliability_item,
                    "select": summary_counts.get("select", 0),
                    "total": summary_counts.get("total_items", 0),
                }
            ]
        payload["reliability_item"] = reliability_item
        payload["analysis_run_id"] = run_id
        if cache_key:
            save_cached_analysis(app, cache_key, payload)
        global CURRENT_APP, CURRENT_ITEMS, CURRENT_PAYLOADS, CURRENT_CACHE_KEYS
        with APP_LOCK:
            if not run_id or run_id == CURRENT_ANALYSIS_RUN_ID:
                CURRENT_APP = app
                CURRENT_ITEMS[mode] = payload.get("items", {})
                CURRENT_PAYLOADS[mode] = payload
                if cache_key:
                    CURRENT_CACHE_KEYS[mode] = cache_key
                set_current_analysis_status(mode, "done", "Done")
        update_job(job_id, status="done", progress=100, message="Done")
    except Exception as exc:
        with APP_LOCK:
            if not run_id or run_id == CURRENT_ANALYSIS_RUN_ID:
                set_current_analysis_status(mode, "error", str(exc))
        update_job(job_id, status="error", progress=100, message=str(exc))
    finally:
        for path in (pre_path, post_path):
            if cleanup_files and path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass


def run_fail_analyze_job(job_id, pre_path, post_files, cache_key=None, include_pre=True, reliability_item="", run_id="", post_history=None, ft_temp="", readout=""):
    def progress(percent, message):
        update_job(job_id, progress=percent, message=message)

    try:
        progress(22, "Starting")
        app, payload = analyze_fail_to_json(pre_path, post_files, progress, include_pre)
        payload = payload_with_items(app, payload, "fail", "saved" if cache_key else "none")
        apply_post_readout_history_to_payload(payload, post_history)
        decorate_selected_summary_condition(payload, reliability_item, ft_temp, readout)
        # Fail 모드 시험항목 탭 배지: 유닛(Sample) 기준 Fail 수 / 전체 수
        fail_sample_counts = payload.get("sample_counts") or {}
        payload["item_counts"] = [
            {
                "reliability_item": reliability_item,
                "select": fail_sample_counts.get("fail", 0),
                "total": fail_sample_counts.get("total", 0),
            }
        ]
        payload["reliability_item"] = reliability_item
        payload["analysis_run_id"] = run_id
        if cache_key:
            save_cached_analysis(app, cache_key, payload)
        global CURRENT_APP, CURRENT_ITEMS, CURRENT_PAYLOADS, CURRENT_CACHE_KEYS
        with APP_LOCK:
            if not run_id or run_id == CURRENT_ANALYSIS_RUN_ID:
                CURRENT_APP = None
                CURRENT_ITEMS["fail"] = payload.get("items", {})
                CURRENT_PAYLOADS["fail"] = payload
                if cache_key:
                    CURRENT_CACHE_KEYS["fail"] = cache_key
                set_current_analysis_status("fail", "done", "Done")
        update_job(job_id, status="done", progress=100, message="Done")
    except Exception as exc:
        with APP_LOCK:
            if not run_id or run_id == CURRENT_ANALYSIS_RUN_ID:
                set_current_analysis_status("fail", "error", str(exc))
        update_job(job_id, status="error", progress=100, message=str(exc))


def total_target_items_by_reliability(combos):
    target_items = {}
    for combo in combos:
        items = target_items.setdefault(combo["item"], set())
        for path in combo.get("post_files", []):
            try:
                records = cached_item_records(path, last_sample=True)
            except Exception:
                continue
            items.update(records.keys())
    return target_items


def analyze_total_combo(base_path, combo, mode="pass", cache_key=None, include_pre=True, target_items=None):
    pre_path = pre_file_for_total_combo(base_path, combo["ft_temp"], include_pre)
    post_history = build_post_readout_history(base_path, combo["item"], combo["ft_temp"])
    if mode == "fail":
        app, payload = analyze_fail_to_json(pre_path, combo["post_files"], None, include_pre)
        payload = payload_with_items(app, payload, "fail", "saved" if cache_key else "none")
        fail_sample_counts = payload.get("sample_counts") or {}
        payload["item_counts"] = [
            {
                "reliability_item": combo["item"],
                "select": fail_sample_counts.get("fail", 0),
                "total": fail_sample_counts.get("total", 0),
            }
        ]
    else:
        app, payload = analyze_to_json(pre_path, combo["post_files"][-1], True, None, include_pre)
        payload = payload_with_items(app, payload, "pass", "saved" if cache_key else "none")
        summary_counts = payload.get("summary_counts") or {}
        payload["item_counts"] = [
            {
                "reliability_item": combo["item"],
                "select": summary_counts.get("select", 0),
                "total": summary_counts.get("total_items", 0),
            }
        ]
    if include_pre:
        add_pre_only_items_to_payload(payload, app.pre_records, target_items or [])
    apply_post_readout_history_to_payload(payload, post_history)
    decorate_combo_payload(payload, combo["item"], combo["ft_temp"], combo["readout"], combo.get("readout_history"))
    return payload


def run_total_analyze_job(job_id, selection, mode="pass", cache_key=None, include_pre=True, run_id=""):
    def progress(percent, message):
        update_job(job_id, progress=percent, message=message)

    try:
        progress(18, "Scanning Total Analysis data")
        base_path, combos, filename_warnings = total_analysis_combinations(selection)
        if not combos:
            raise ValueError("Total Analysis data was not found.")
        target_items_by_reliability = total_target_items_by_reliability(combos) if include_pre else {}
        combo_payloads = []
        total = len(combos)
        worker_count = max(1, min(4, total, os.cpu_count() or 1))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = {
                executor.submit(
                    analyze_total_combo,
                    base_path,
                    combo,
                    mode,
                    cache_key,
                    include_pre,
                    target_items_by_reliability.get(combo["item"], set()),
                ): combo
                for combo in combos
            }
            for index, future in enumerate(as_completed(futures), start=1):
                combo = futures[future]
                progress(18 + (index / max(total, 1)) * 70, f"{combo['item']} {combo['ft_temp']} {combo['readout']}")
                try:
                    combo_payloads.append(future.result())
                except Exception:
                    continue
        if not combo_payloads:
            raise ValueError("No Total Analysis condition could be analyzed.")
        payload = merge_combo_payloads(combo_payloads, mode)
        payload["reliability_item"] = "Total"
        payload["analysis_run_id"] = run_id
        payload["cache_status"] = "saved" if cache_key else "none"
        payload["filename_warnings"] = filename_warnings
        if cache_key:
            save_cached_analysis(None, cache_key, payload)
        global CURRENT_APP, CURRENT_ITEMS, CURRENT_PAYLOADS, CURRENT_CACHE_KEYS
        with APP_LOCK:
            if not run_id or run_id == CURRENT_ANALYSIS_RUN_ID:
                CURRENT_APP = None
                CURRENT_ITEMS[mode] = payload.get("items", {})
                CURRENT_PAYLOADS[mode] = payload
                if cache_key:
                    CURRENT_CACHE_KEYS[mode] = cache_key
                set_current_analysis_status(mode, "done", "Done")
        update_job(job_id, status="done", progress=100, message="Done")
    except Exception as exc:
        with APP_LOCK:
            if not run_id or run_id == CURRENT_ANALYSIS_RUN_ID:
                set_current_analysis_status(mode, "error", str(exc))
        update_job(job_id, status="error", progress=100, message=str(exc))


EXPORT_RAW_COLUMNS = [
    "Mode", "Reliability", "FT Temp.", "Read-out", "Test No.", "Item",
    "Sample No.", "Detail Type", "Sample Result", "Spec.-Out Type", "Unit", "LL", "UL",
    "Pre", "Post", "T1", "T2", "T3", "Mea_S", "Delta", "Diff_S", "Need Bench",
    # R-026: 화면은 기준 탭에 따라 접히지만 내보낸 데이터에서는 아무것도 빠지지 않는다.
    # 대신 판단 근거 두 열을 붙여 엑셀에서 각자 기준으로 다시 거를 수 있게 한다
    # (데이터를 빼버리면 되돌릴 방법이 없다).
    "Shift/Spec %", "Practically Insignificant",
    "Analysis Date",
]


def xml_escape(value):
    text = "" if value is None else str(value)
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def xlsx_col_name(index):
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


def xlsx_cell(row_index, col_index, value):
    if value is None:
        return ""
    ref = f"{xlsx_col_name(col_index)}{row_index}"
    if isinstance(value, bool):
        value = "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return f'<c r="{ref}"><v>{format(value, ".15g")}</v></c>'
    text = xml_escape(value)
    return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'


def xlsx_sheet_xml(rows):
    sheet_rows = []
    for row_index, row in enumerate(rows, start=1):
        cells = "".join(xlsx_cell(row_index, col_index, value) for col_index, value in enumerate(row, start=1))
        sheet_rows.append(f'<row r="{row_index}">{cells}</row>')
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows)}</sheetData>'
        '</worksheet>'
    )


def safe_sheet_name(name, used):
    clean = re.sub(r"[\\/\?\*\[\]:]", " ", str(name or "Sheet")).strip() or "Sheet"
    clean = clean[:31]
    candidate = clean
    index = 2
    while candidate in used:
        suffix = f" {index}"
        candidate = clean[: 31 - len(suffix)] + suffix
        index += 1
    used.add(candidate)
    return candidate


def create_xlsx_workbook(sheets):
    buffer = io.BytesIO()
    used_names = set()
    normalized = [(safe_sheet_name(name, used_names), rows) for name, rows in sheets]
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        overrides = [
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        ]
        for index, _sheet in enumerate(normalized, start=1):
            overrides.append(
                f'<Override PartName="/xl/worksheets/sheet{index}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'{"".join(overrides)}'
            '</Types>',
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>',
        )
        sheet_entries = []
        rel_entries = []
        for index, (name, rows) in enumerate(normalized, start=1):
            sheet_entries.append(f'<sheet name="{xml_escape(name)}" sheetId="{index}" r:id="rId{index}"/>')
            rel_entries.append(
                f'<Relationship Id="rId{index}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{index}.xml"/>'
            )
            zf.writestr(f"xl/worksheets/sheet{index}.xml", xlsx_sheet_xml(rows))
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(sheet_entries)}</sheets>'
            '</workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(rel_entries)}'
            '</Relationships>',
        )
    return buffer.getvalue()


def payload_item_lookup(payload):
    lookup = {}
    for row in list(payload.get("results") or []) + list(payload.get("selected_summary") or []):
        key = payload_item_key(row)
        if key and key not in lookup:
            lookup[key] = row
        item = str(row.get("item", ""))
        if item and item not in lookup:
            lookup[item] = row
    return lookup


def payload_items_for_export(mode, payload, cache_key=""):
    items = dict(payload.get("items") or {})
    item_index = payload.get("item_index") or {}
    for item_key in item_index:
        if item_key in items:
            continue
        item_payload = load_cached_item(cache_key, item_key)
        if item_payload:
            items[item_key] = item_payload
    return items


def detail_type_for_export(mode, detail_key, detail):
    result = str(detail.get("result", "")).strip()
    if mode == "fail":
        return "Normal Data" if detail_key == "normal_details" else "Fail Data"
    return "Abnormal Pass" if result == "SELECT" else "Normal Data"


def export_shift_gate_cells(mode, detail, item_payload, context):
    """Raw Data Export 의 R-026 두 열: Shift/Spec % 와 실용적 무의미(Y/N).

    Fail 모드에는 게이트를 적용하지 않으므로(이미 규격을 벗어난 유닛이라 "스펙 대비 미미"가
    성립하지 않는다) 비율만 참고로 채우고 판정 칸은 비운다. 비율을 구할 수 없으면(스펙폭
    없음/0, pre·post 결측) 두 칸 모두 빈칸이며, 이는 화면에서 접지 않는 것과 같은 뜻이다.
    """
    lower = detail.get("lower_limit", item_payload.get("lower_limit", context.get("lower_limit")))
    upper = detail.get("upper_limit", item_payload.get("upper_limit", context.get("upper_limit")))
    ratio = shift_spec_ratio(detail.get("pre_value"), detail.get("post_value"), lower, upper)
    if ratio is None:
        return ["", ""]
    percent = round(ratio * 100, 4)
    if mode == "fail":
        return [percent, ""]
    return [percent, "Y" if ratio < SPEC_GATE_TAU else "N"]


def export_detail_rows(mode, payload, items):
    rows = []
    context_lookup = payload_item_lookup(payload)
    mode_label = "Fail" if mode == "fail" else "Pass"
    for item_key in sorted(items, key=natural_key):
        item_payload = items.get(item_key) or {}
        context = context_lookup.get(item_key) or context_lookup.get(str(item_payload.get("item", ""))) or {}
        item_name = item_payload.get("item") or context.get("item") or item_key
        test_number = context.get("test_number", "")
        reliability = item_payload.get("reliability_item") or context.get("reliability_item", "")
        ft_temp = item_payload.get("ft_temp") or context.get("ft_temp", "")
        readout = item_payload.get("readout") or context.get("readout", "")
        analysis_date = payload.get("analysis_date", "")
        detail_groups = [("details", item_payload.get("details") or [])]
        detail_groups.append(("normal_details", item_payload.get("normal_details") or []))
        for detail_key, details in detail_groups:
            for detail in details:
                rows.append([
                    mode_label,
                    reliability,
                    ft_temp,
                    readout,
                    test_number,
                    item_name,
                    detail.get("sample", ""),
                    detail_type_for_export(mode, detail_key, detail),
                    detail.get("result", ""),
                    detail.get("fail_type", ""),
                    detail.get("unit") or context.get("unit", ""),
                    detail.get("lower_limit", item_payload.get("lower_limit", context.get("lower_limit"))),
                    detail.get("upper_limit", item_payload.get("upper_limit", context.get("upper_limit"))),
                    detail.get("pre_value"),
                    detail.get("post_value"),
                    detail.get("post_t1"),
                    detail.get("post_t2"),
                    detail.get("post_t3"),
                    detail.get("mea_s"),
                    detail.get("diff"),
                    detail.get("diff_s"),
                    detail.get("need_bench", ""),
                    *export_shift_gate_cells(mode, detail, item_payload, context),   # R-026
                    analysis_date,
                ])
    return rows


def export_summary_rows(mode, payload):
    rows = []
    mode_label = "Fail" if mode == "fail" else "Pass"
    keys = [
        "test_number", "item", "n", "unit", "lower_limit", "upper_limit", "avg", "stdev",
        "shift", "shift_sigma", "diff_mean", "min", "max", "qty", "qty_ratio", "sample_numbers", "result",
    ]
    rows.append(["Mode", *keys])
    for row in payload.get("selected_summary") or []:
        rows.append([mode_label, *[row.get(key, "") for key in keys]])
    return rows


def current_export_payloads(run_id=""):
    with APP_LOCK:
        payloads = {
            mode: dict(payload)
            for mode, payload in CURRENT_PAYLOADS.items()
            if payload and (not run_id or payload.get("analysis_run_id") == run_id)
        }
        cache_keys = dict(CURRENT_CACHE_KEYS)
    return payloads, cache_keys


def build_raw_export_workbook(run_id=""):
    payloads, cache_keys = current_export_payloads(run_id)
    if not payloads:
        raise ValueError("Analysis result is not available.")
    raw_rows = [EXPORT_RAW_COLUMNS]
    summary_rows = [["Mode", "Test No.", "Item", "N", "Unit", "LL", "UL", "Avg.", "Stdev.", "Shift", "Shift/σ", "Δ Mean", "Min.", "Max.", "Q'ty", "%", "Sample No.", "Result"]]
    info_rows = [["Field", "Value"], ["Exported At", datetime.now().strftime("%Y-%m-%d %H:%M:%S")], ["Run ID", run_id]]
    for mode in ("fail", "pass"):
        payload = payloads.get(mode)
        if not payload:
            continue
        cache_key = payload.get("cache_key") or cache_keys.get(mode, "")
        items = payload_items_for_export(mode, payload, cache_key)
        raw_rows.extend(export_detail_rows(mode, payload, items))
        for row in export_summary_rows(mode, payload)[1:]:
            summary_rows.append(row)
        info_rows.append([f"{mode.title()} Analysis Date", payload.get("analysis_date", "")])
        info_rows.append([f"{mode.title()} Items", len(items)])
        info_rows.append([f"{mode.title()} Cache Status", payload.get("cache_status", "")])
    if len(raw_rows) == 1:
        raise ValueError("Exportable raw data was not found.")
    workbook = create_xlsx_workbook([
        ("Raw Data", raw_rows),
        ("Summary", summary_rows),
        ("Export Info", info_rows),
    ])
    filename = f"Raw_Data_Export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return filename, workbook

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(HTML.encode("utf-8"))
            return
        if parsed.path == "/condition-spec":                      # R-087
            try:
                self.send_json(condition_spec())
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/custom-items":                        # R-105
            try:
                self.send_json({"items": load_custom_items()})
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/condition-settings":                  # R-087
            try:
                query = parse_qs(parsed.query)
                selection = {key: query.get(key, [""])[0] for key in
                             ("device", "type", "ver", "lot", "purpose")}
                self.send_json(load_condition_settings(selection))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/summary-data":                        # R-083
            try:
                query = parse_qs(parsed.query)
                selection = {key: query.get(key, [""])[0] for key in
                             ("device", "type", "ver", "lot", "purpose", "item", "readout", "ft_temp")}
                self.send_json(summary_table_rows(selection, query.get("run", [""])[0]))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/export-summary":                      # R-083
            try:
                query = parse_qs(parsed.query)
                selection = {key: query.get(key, [""])[0] for key in
                             ("device", "type", "ver", "lot", "purpose", "item", "readout", "ft_temp")}
                filename, workbook, _written, _count = build_summary_workbook(
                    selection, query.get("run", [""])[0])
                self.send_download(
                    workbook, filename,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/summary-template":                    # R-082
            try:
                self.send_json(summary_template_state())
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/export-raw-data":
            try:
                query = parse_qs(parsed.query)
                filename, workbook = build_raw_export_workbook(query.get("run", [""])[0])
                self.send_download(
                    workbook,
                    filename,
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/latest-analysis":
            query = parse_qs(parsed.query)
            mode = query.get("mode", ["pass"])[0]
            mode = "fail" if mode == "fail" else "pass"
            requested_run_id = query.get("run", [""])[0]
            with APP_LOCK:
                payload = CURRENT_PAYLOADS.get(mode)
                if requested_run_id and payload and payload.get("analysis_run_id") != requested_run_id:
                    payload = None
                error_payload, error_status = current_analysis_error_response(mode, requested_run_id)
            if payload:
                self.send_json(payload)
            else:
                self.send_json(error_payload, status=error_status)
            return
        if parsed.path == "/item":
            try:
                query = parse_qs(parsed.query)
                item = query.get("name", [""])[0]
                mode = query.get("mode", [""])[0]
                mode = "fail" if mode == "fail" else "pass" if mode == "pass" else ""
                with APP_LOCK:
                    app = CURRENT_APP
                    payload = CURRENT_PAYLOADS.get(mode) if mode else None
                    # 모드가 다르면 캐시를 쓰지 않는다 — pass/fail 은 모집단이 다른
                    # 별개의 결과다 (R-017).
                    mode_items = CURRENT_ITEMS.get(mode, {}) if mode else {}
                    cached_item = (payload.get("items", {}) if payload else {}).get(item) or mode_items.get(item)
                    cache_key = (payload or {}).get("cache_key") or (CURRENT_CACHE_KEYS.get(mode) if mode else "")
                if cached_item:
                    self.send_json(cached_item)
                    return
                split_item = load_cached_item(cache_key, item)
                if split_item:
                    with APP_LOCK:
                        target_payload = CURRENT_PAYLOADS.get(mode) if mode else None
                        if target_payload is not None:
                            target_payload.setdefault("items", {})[item] = split_item
                        if mode:
                            CURRENT_ITEMS.setdefault(mode, {})[item] = split_item
                    self.send_json(split_item)
                    return
                if app is None:
                    raise ValueError("Analyze first.")
                self.send_json(item_to_json(app, item))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/progress":
            job_id = parse_qs(parsed.query).get("id", [""])[0]
            job = get_job(job_id)
            if not job:
                self.send_json({"error": "Unknown analyze job."}, status=404)
                return
            self.send_json({
                "job_id": job_id,
                "status": job.get("status"),
                "progress": job.get("progress"),
                "message": job.get("message"),
            })
            return
        if parsed.path == "/lookup":
            try:
                self.send_json(lookup_options(parse_qs(parsed.query)))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/wafer-settings":                      # R-056
            try:
                device = parse_qs(parsed.query).get("device", [""])[0].strip()
                self.send_json({"settings": load_wafer_settings(device)})
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if parsed.path == "/die-map":                             # R-056
            try:
                path = parse_qs(parsed.query).get("path", [""])[0].strip()
                self.send_json(die_map_summary(path))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        else:
            self.send_error(404)
            return

    def do_POST(self):
        global CURRENT_APP, CURRENT_ITEMS, CURRENT_PAYLOADS, CURRENT_CACHE_KEYS
        if self.path == "/browse-data-root":
            try:
                self.send_json(browse_data_root())
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/custom-items":                          # R-105
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if (body.get("action") or "add") == "delete":
                    self.send_json(delete_custom_item(body.get("item")))
                else:
                    self.send_json({"added": add_custom_item(body)})
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/condition-settings":                    # R-087
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                self.send_json(save_condition_settings(body.get("selection") or {},
                                                       body.get("items") or {}))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/browse-data-files":                     # R-080
            try:
                self.send_json(browse_data_files())
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/save-plan":                             # R-080
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                self.send_json(build_save_plan(body))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/register-test":                         # R-097
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                self.send_json(register_test_folder(body))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/save-data-files":                       # R-080
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                self.send_json(save_data_files(body))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/browse-die-map":                        # R-056
            try:
                self.send_json(browse_die_map())
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/wafer-settings":                        # R-056
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                saved = save_wafer_settings(body.get("device", ""), body.get("settings"))
                self.send_json({"settings": saved})
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/die-coords":                            # R-056
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                self.send_json(die_coords_for_selection(
                    body.get("selection") or {}, body.get("items") or {}))
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/shutdown":
            self.send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if self.path == "/prepare-analysis-results":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                prepare_current_analysis_results(payload.get("run_id", ""))
                self.send_json({"ok": True})
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/analysis-results-status":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                status = payload.get("status", "error")
                if status not in ("error", "stopped"):
                    status = "error"
                mark_current_analysis_results(status, payload.get("message", "Analyze failed."), payload.get("run_id", ""))
                self.send_json({"ok": True})
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/initialize-analysis":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                selection = normalize_analysis_selection(json.loads(self.rfile.read(length).decode("utf-8")))
                deleted = 0
                if is_total_analysis_selection(selection):
                    deleted += delete_cached_analysis(cache_key_for(selection, "", "TOTAL_ANALYSIS", "pass"))
                    deleted += delete_cached_analysis(cache_key_for(selection, "", "TOTAL_ANALYSIS", "fail"))
                else:
                    include_pre = selection_includes_pre(selection)
                    pre_path, post_files, _base_path = resolve_selection_file_set(selection)
                    post_path = post_files[-1]
                    fail_post_key = "\n".join(post_files)
                    deleted += delete_cached_analysis(cache_key_for(selection, pre_path, post_path, "pass", post_paths=post_files))
                    deleted += delete_cached_analysis(cache_key_for(selection, pre_path, fail_post_key, "fail", post_paths=post_files))
                clear_current_analysis_results()
                self.send_json({"ok": True, "deleted": deleted})
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path == "/analyze-selection":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                selection = normalize_analysis_selection(json.loads(self.rfile.read(length).decode("utf-8")))
                mode = selection.get("analysis_mode", "pass")
                reliability_item = selection.get("item", "").strip()
                run_id = selection.get("analysis_run_id", "")
                include_pre = selection_includes_pre(selection)
                if is_total_analysis_selection(selection):
                    base_path = selected_data_path(selection)
                    cache_key = cache_key_for(selection, "", "TOTAL_ANALYSIS", mode)
                    job_id = uuid.uuid4().hex
                    cached_payload = load_cached_analysis(cache_key)
                    if cached_payload:
                        cached_payload = dict(cached_payload)
                        cached_payload["cache_status"] = "loaded"
                        cached_payload["analysis_run_id"] = run_id
                        with APP_LOCK:
                            CURRENT_APP = None
                            CURRENT_ITEMS[mode] = cached_payload.get("items", {})
                            CURRENT_PAYLOADS[mode] = cached_payload
                            CURRENT_CACHE_KEYS[mode] = cache_key
                            set_current_analysis_status(mode, "done", "Loaded saved result")
                        update_job(job_id, status="done", progress=100, message="Loaded saved result")
                        self.send_json({"job_id": job_id, "base_path": base_path, "pre_path": "", "post_path": "TOTAL_ANALYSIS"})
                        return
                    with APP_LOCK:
                        CURRENT_PAYLOADS.pop(mode, None)
                        CURRENT_CACHE_KEYS.pop(mode, None)
                        set_current_analysis_status(mode, "running", "Total Analysis is running...")
                    update_job(
                        job_id,
                        status="running",
                        progress=15,
                        message="Total Analysis selected",
                        base_path=base_path,
                        pre_path="",
                        post_path="TOTAL_ANALYSIS",
                    )
                    threading.Thread(
                        target=run_total_analyze_job,
                        args=(job_id, selection, mode, cache_key, include_pre, run_id),
                        daemon=True,
                    ).start()
                    self.send_json({"job_id": job_id, "base_path": base_path, "pre_path": "", "post_path": "TOTAL_ANALYSIS"})
                    return
                pre_path, post_files, base_path = resolve_selection_file_set(selection)
                post_path = post_files[-1]
                try:
                    post_history = build_post_readout_history(base_path, reliability_item, selection.get("ft_temp", "").strip())
                except Exception:
                    post_history = {"labels": [], "values": {}}
                cache_post_key = "\n".join(post_files) if mode == "fail" else post_path
                cache_key = cache_key_for(selection, pre_path, cache_post_key, mode, post_paths=post_files)
                job_id = uuid.uuid4().hex
                cached_payload = load_cached_analysis(cache_key)
                if cached_payload:
                    cached_payload = dict(cached_payload)
                    cached_payload["cache_status"] = "loaded"
                    cached_payload["reliability_item"] = cached_payload.get("reliability_item") or reliability_item
                    cached_payload["analysis_run_id"] = run_id
                    with APP_LOCK:
                        CURRENT_APP = None
                        CURRENT_ITEMS[mode] = cached_payload.get("items", {})
                        CURRENT_PAYLOADS[mode] = cached_payload
                        CURRENT_CACHE_KEYS[mode] = cache_key
                        set_current_analysis_status(mode, "done", "Loaded saved result")
                    update_job(job_id, status="done", progress=100, message="Loaded saved result")
                    self.send_json({"job_id": job_id, "base_path": base_path, "pre_path": pre_path, "post_path": post_path})
                    return
                with APP_LOCK:
                    CURRENT_PAYLOADS.pop(mode, None)
                    CURRENT_CACHE_KEYS.pop(mode, None)
                    set_current_analysis_status(mode, "running", "Analysis is running...")
                if mode == "fail":
                    update_job(
                        job_id,
                        status="running",
                        progress=20,
                        message="Files selected",
                        base_path=base_path,
                        pre_path=pre_path,
                        post_path=post_path,
                    )
                    threading.Thread(
                        target=run_fail_analyze_job,
                        args=(job_id, pre_path, post_files, cache_key, include_pre, reliability_item, run_id, post_history, selection.get("ft_temp", "").strip(), selection.get("readout", "")),
                        daemon=True,
                    ).start()
                    self.send_json({"job_id": job_id, "base_path": base_path, "pre_path": pre_path, "post_path": post_path})
                    return
                update_job(
                    job_id,
                    status="running",
                    progress=20,
                    message="Files selected",
                    base_path=base_path,
                    pre_path=pre_path,
                    post_path=post_path,
                )
                threading.Thread(
                    target=run_analyze_job,
                    args=(job_id, pre_path, post_path, True, False, cache_key, "pass", include_pre, reliability_item, run_id, post_history, selection.get("ft_temp", "").strip(), selection.get("readout", "")),
                    daemon=True,
                ).start()
                self.send_json({"job_id": job_id, "base_path": base_path, "pre_path": pre_path, "post_path": post_path})
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=400)
            return
        if self.path != "/analyze":
            self.send_error(404)
            return
        pre_path = None
        post_path = None
        try:
            length = int(self.headers.get("Content-Length", "0"))
            parts = parse_multipart(self.headers.get("Content-Type", ""), self.rfile.read(length))
            if "pre_file" not in parts or "post_file" not in parts:
                raise ValueError("Pre/Post files are required.")
            pre_path = write_upload(parts["pre_file"])
            post_path = write_upload(parts["post_file"])
            bin1_only = parts.get("bin1_only") and parts["bin1_only"].content.decode("utf-8", "ignore") == "1"
            job_id = uuid.uuid4().hex
            update_job(job_id, status="running", progress=20, message="Uploaded")
            threading.Thread(
                target=run_analyze_job,
                args=(job_id, pre_path, post_path, bool(bin1_only)),
                daemon=True,
            ).start()
            pre_path = None
            post_path = None
            self.send_json({"job_id": job_id})
        except Exception as exc:
            self.send_json({"error": str(exc)}, status=400)
        finally:
            for path in (pre_path, post_path):
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

    def send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_download(self, body, filename, content_type):
        safe_filename = re.sub(r'[^A-Za-z0-9_.-]+', "_", filename or "download.xlsx")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Disposition", f'attachment; filename="{safe_filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt_text, *args):
        return


def open_browser():
    time.sleep(0.6)
    webbrowser.open(f"http://{HOST}:{PORT}/")


def create_server():
    """빈 포트를 찾아 서버를 연다.

    R-055: 첫 포트가 이미 차 있으면 그건 대개 "예전 프로세스가 아직 떠 있다" 는 뜻이다.
    그대로 다음 포트로 조용히 넘어가면, 브라우저에 열려 있던 예전 주소는 계속 예전 코드를
    돌려주고 화면만 보고는 알 수가 없다 — 실제로 그렇게 한참 헤맸다. 크게 알린다.
    """
    global PORT
    first_port, last_error, busy = PORT, None, []
    for port in range(PORT, PORT_END + 1):
        try:
            server = ThreadingHTTPServer((HOST, port), Handler)
            PORT = port
            if busy:
                print("")
                print("  [!] 포트 %s 는 이미 다른 인스턴스가 쓰고 있습니다."
                      % ", ".join(str(p) for p in busy))
                print("      브라우저에 그 주소가 열려 있다면 그 창은 **예전 코드**입니다.")
                print("      예전 창은 닫고 아래 새 주소를 쓰세요.")
                print("")
            return server
        except OSError as exc:
            last_error = exc
            busy.append(port)
    raise RuntimeError(f"No available port from {first_port} to {PORT_END}.") from last_error


def main():
    server = create_server()
    threading.Thread(target=open_browser, daemon=True).start()
    # R-055: 지금 도는 것이 어느 파일의 어느 내용인지 먼저 말한다. 화면 좌상단의
    # "Rev.x · <git>+<소스해시>" 와 같은 값이므로 둘을 맞춰 보면 예전 창인지 바로 안다.
    source = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
    print(f"{APP_TITLE} {APP_REVISION} · {BUILD_ID} · Tail={TAIL_SHAPE_MODE}")
    print(f"  소스   : {source}")
    print(f"  데이터 : {DATA_ROOT}")
    print(f"  주소   : http://{HOST}:{PORT}/")
    server.serve_forever()


if __name__ == "__main__":
    main()
