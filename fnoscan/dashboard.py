"""Lightweight local web dashboard for NSE F&O Smart Money Alerts.
Displays Intraday (Market Hours 09:15-15:30) and Swing (Post-Market 15:45+) alerts side-by-side.
Zero extra dependencies - uses standard library http.server.
"""
from __future__ import annotations
import json, logging, math, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import pandas as pd

log = logging.getLogger("fnoscan.dashboard")

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>NSE F&O Smart Money Alerts Dashboard</title>
  <script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>
  <style>
    :root {
      --bg: #0b0f19;
      --card: #111827;
      --card-border: #1f2937;
      --accent: #3b82f6;
      --bull: #10b981;
      --bear: #ef4444;
      --text: #f9fafb;
      --muted: #9ca3af;
    }
    body { background-color: var(--bg); color: var(--text); font-family: ui-sans-serif, system-ui, sans-serif; }
    .card-border { border-color: var(--card-border); }
    .custom-scroll::-webkit-scrollbar { width: 6px; height: 6px; }
    .custom-scroll::-webkit-scrollbar-track { background: transparent; }
    .custom-scroll::-webkit-scrollbar-thumb { background: #374151; border-radius: 3px; }
  </style>
</head>
<body class="min-h-screen flex flex-col p-4 md:p-6 space-y-6">

  <!-- Top Header -->
  <header class="flex flex-col md:flex-row md:items-center justify-between gap-4 pb-4 border-b card-border">
    <div>
      <div class="flex items-center gap-3">
        <h1 class="text-xl md:text-2xl font-bold tracking-tight text-white flex items-center gap-2">
          <span class="inline-block w-3 h-3 rounded-full bg-blue-500 animate-pulse"></span>
          NSE F&O Smart Money Scanner
        </h1>
        <span class="text-xs px-2.5 py-0.5 rounded-full bg-slate-800 text-slate-300 font-mono">v2.0 Real-Time</span>
      </div>
      <p class="text-xs text-gray-400 mt-1">Rule-based deterministic SMC trade signals on Angel One SmartAPI</p>
    </div>

    <!-- Live Market Clock & Status -->
    <div class="flex items-center gap-4 bg-gray-900 px-4 py-2 rounded-xl border card-border">
      <div class="text-right">
        <div id="istClock" class="font-mono text-sm font-semibold tracking-wide text-gray-100">--:--:-- IST</div>
        <div id="marketBadge" class="text-xs font-medium text-gray-400 flex items-center justify-end gap-1.5 mt-0.5">
          <span class="w-2 h-2 rounded-full bg-gray-500"></span> Checking status...
        </div>
      </div>
      <button onclick="refreshData()" class="p-2 rounded-lg bg-gray-800 hover:bg-gray-700 text-gray-300 transition" title="Refresh Now">
        <svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15"></path></svg>
      </button>
    </div>
  </header>

  <!-- Controls & Filters Bar -->
  <div class="flex flex-wrap items-center justify-between gap-3 bg-gray-900/80 p-3 rounded-xl border card-border">
    <div class="flex flex-wrap items-center gap-3">
      <!-- Search -->
      <div class="relative">
        <input id="searchInput" type="text" placeholder="Search symbol (e.g. RELIANCE)..." 
               class="bg-gray-800 text-xs text-gray-200 pl-8 pr-3 py-1.5 rounded-lg border border-gray-700 focus:outline-none focus:border-blue-500 w-52"
               oninput="renderBothColumns()">
        <svg class="w-3.5 h-3.5 absolute left-2.5 top-2.5 text-gray-400" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M21 21l-6-6m2-5a7 7 0 11-14 0 7 7 0 0114 0z"></path></svg>
      </div>

      <!-- Direction Filter -->
      <select id="dirFilter" onchange="renderBothColumns()" class="bg-gray-800 text-xs text-gray-200 px-3 py-1.5 rounded-lg border border-gray-700 focus:outline-none">
        <option value="ALL">Direction: All</option>
        <option value="BULLISH">Bullish Only</option>
        <option value="BEARISH">Bearish Only</option>
      </select>

      <!-- Grade Filter -->
      <select id="gradeFilter" onchange="renderBothColumns()" class="bg-gray-800 text-xs text-gray-200 px-3 py-1.5 rounded-lg border border-gray-700 focus:outline-none">
        <option value="ALL">Grade: All (A/B/C)</option>
        <option value="A">Grade A Only</option>
        <option value="B">Grade B & Above</option>
      </select>

      <!-- Status Toggle -->
      <div class="flex items-center gap-1 bg-gray-800 p-0.5 rounded-lg border border-gray-700 text-xs">
        <button id="tabAlerts" onclick="setStatusTab('ALL')" class="px-2.5 py-1 rounded bg-blue-600 text-white font-medium">All</button>
        <button id="tabConfirmed" onclick="setStatusTab('ALERT')" class="px-2.5 py-1 rounded text-gray-300 hover:text-white font-medium">Confirmed</button>
        <button id="tabWatch" onclick="setStatusTab('WATCHLIST')" class="px-2.5 py-1 rounded text-gray-300 hover:text-white font-medium">Watchlist</button>
      </div>
    </div>

    <!-- Summary Counts -->
    <div class="text-xs text-gray-400 flex items-center gap-4">
      <span>Intraday: <strong id="intradayCount" class="text-white">0</strong></span>
      <span>Swing: <strong id="swingCount" class="text-white">0</strong></span>
      <span class="text-gray-500">Auto-refresh: 15s</span>
    </div>
  </div>

  <!-- Side-by-Side Main Grid -->
  <main class="grid grid-cols-1 lg:grid-cols-2 gap-6 flex-1">

    <!-- LEFT COLUMN: INTRADAY ALERTS -->
    <section class="flex flex-col bg-gray-900/60 rounded-2xl border card-border overflow-hidden">
      <!-- Section Header -->
      <div class="px-5 py-3.5 border-b card-border bg-gray-900/90 flex items-center justify-between">
        <div class="flex items-center gap-2.5">
          <div class="w-3 h-3 rounded-full bg-emerald-500"></div>
          <div>
            <h2 class="text-sm font-bold text-gray-100 flex items-center gap-2">
              Intraday Setups
              <span id="intradaySessionTag" class="text-[10px] font-normal px-2 py-0.5 rounded bg-emerald-950 text-emerald-400 border border-emerald-800">
                09:15 - 15:30 IST
              </span>
            </h2>
            <p class="text-[11px] text-gray-400">5m Execution &bull; 15m Structure Break &bull; Session VWAP &bull; Active Market Hours</p>
          </div>
        </div>
        <span id="intraBadge" class="text-xs px-2 py-0.5 rounded font-mono bg-gray-800 text-gray-300">0 Setups</span>
      </div>

      <!-- Intraday Cards List (Separated Bullish / Bearish, Priority Sorted) -->
      <div id="intradayList" class="flex-1 p-4 space-y-5 overflow-y-auto custom-scroll max-h-[calc(100vh-280px)]">
        <div class="text-center py-12 text-gray-500 text-xs">Loading intraday alerts...</div>
      </div>
    </section>

    <!-- RIGHT COLUMN: SWING ALERTS -->
    <section class="flex flex-col bg-gray-900/60 rounded-2xl border card-border overflow-hidden">
      <!-- Section Header -->
      <div class="px-5 py-3.5 border-b card-border bg-gray-900/90 flex items-center justify-between">
        <div class="flex items-center gap-2.5">
          <div class="w-3 h-3 rounded-full bg-purple-500"></div>
          <div>
            <h2 class="text-sm font-bold text-gray-100 flex items-center gap-2">
              Swing Setups
              <span class="text-[10px] font-normal px-2 py-0.5 rounded bg-purple-950 text-purple-300 border border-purple-800">
                Post-Market (15:45+ IST)
              </span>
            </h2>
            <p class="text-[11px] text-gray-400">Daily Demand/Supply &bull; 4H Shift &bull; Weekly Alignment &bull; RS20 vs NIFTY</p>
          </div>
        </div>
        <span id="swingBadge" class="text-xs px-2 py-0.5 rounded font-mono bg-gray-800 text-gray-300">0 Setups</span>
      </div>

      <!-- Swing Cards List (Separated Bullish / Bearish, Priority Sorted) -->
      <div id="swingList" class="flex-1 p-4 space-y-5 overflow-y-auto custom-scroll max-h-[calc(100vh-280px)]">
        <div class="text-center py-12 text-gray-500 text-xs">Loading swing alerts...</div>
      </div>
    </section>

  </main>

  <!-- Modal for Setup Details -->
  <div id="setupModal" class="fixed inset-0 bg-black/75 backdrop-blur-sm z-50 hidden flex items-center justify-center p-4">
    <div class="bg-gray-900 border border-gray-700 rounded-2xl max-w-2xl w-full p-6 space-y-4 shadow-2xl overflow-y-auto max-h-[90vh] custom-scroll">
      <div class="flex items-start justify-between border-b card-border pb-3">
        <div>
          <div class="flex items-center gap-2">
            <h3 id="modalTitle" class="text-lg font-bold text-white">RELIANCE</h3>
            <span id="modalCategory" class="text-xs px-2 py-0.5 rounded bg-blue-900 text-blue-200">INTRADAY</span>
            <span id="modalDirection" class="text-xs px-2 py-0.5 rounded bg-emerald-900 text-emerald-300 font-bold">BULLISH</span>
          </div>
          <div id="modalSubtitle" class="text-xs text-gray-400 mt-1">LTP: 2840.50 &bull; Grade A &bull; R:R 2.4</div>
        </div>
        <button onclick="closeModal()" class="text-gray-400 hover:text-white p-1 rounded-lg bg-gray-800">
          <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"></path></svg>
        </button>
      </div>

      <!-- Modal Body -->
      <div id="modalBody" class="space-y-4 text-xs"></div>
    </div>
  </div>

  <script>
    let rawAlerts = { intraday: [], swing: [] };
    let shownAlerts = { intraday: [], swing: [] };
    let marketInfo = {};
    let activeStatusTab = 'ALL';

    function updateClock() {
      const now = new Date();
      const istTime = new Intl.DateTimeFormat('en-IN', {
        timeZone: 'Asia/Kolkata',
        hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false
      }).format(now);
      document.getElementById('istClock').innerText = istTime + ' IST';
    }
    setInterval(updateClock, 1000);
    updateClock();

    function setStatusTab(tab) {
      activeStatusTab = tab;
      ['ALL', 'ALERT', 'WATCHLIST'].forEach(t => {
        const btn = document.getElementById(t === 'ALL' ? 'tabAlerts' : t === 'ALERT' ? 'tabConfirmed' : 'tabWatch');
        if (t === tab) {
          btn.className = 'px-2.5 py-1 rounded bg-blue-600 text-white font-medium';
        } else {
          btn.className = 'px-2.5 py-1 rounded text-gray-300 hover:text-white font-medium';
        }
      });
      renderBothColumns();
    }

    async function refreshData() {
      try {
        const res = await fetch('/api/alerts', { cache: 'no-store' });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        rawAlerts = data.alerts || { intraday: [], swing: [] };
        marketInfo = data.market || {};
        renderMarketStatus();
        renderBothColumns();
      } catch (err) {
        console.error('Failed to fetch alerts:', err);
        const msg = `<div class="text-center py-12 text-rose-400 text-xs">Failed to load alerts (${err.message || err}). Retrying in 15s...</div>`;
        document.getElementById('intradayList').innerHTML = msg;
        document.getElementById('swingList').innerHTML = msg;
      }
    }

    function renderMarketStatus() {
      const badge = document.getElementById('marketBadge');
      const intraTag = document.getElementById('intradaySessionTag');
      if (marketInfo.is_open) {
        badge.innerHTML = '<span class="w-2 h-2 rounded-full bg-emerald-500 animate-ping"></span> <span class="text-emerald-400 font-semibold">NSE LIVE</span> (Closes 15:30)';
        intraTag.className = 'text-[10px] font-normal px-2 py-0.5 rounded bg-emerald-950 text-emerald-400 border border-emerald-700 animate-pulse';
        intraTag.innerText = '● LIVE SCANNING';
      } else {
        badge.innerHTML = '<span class="w-2 h-2 rounded-full bg-amber-500"></span> <span class="text-amber-400">Market Closed</span> (Next: 09:15)';
        intraTag.className = 'text-[10px] font-normal px-2 py-0.5 rounded bg-gray-800 text-gray-400 border border-gray-700';
        intraTag.innerText = 'Closed • 09:15-15:30 IST';
      }
    }

    function effDirection(s) {
      return (s.direction === 'BULLISH' || s.direction === 'BEARISH') ? s.direction : (s.lean || 'BULLISH');
    }

    function prioritySort(items) {
      const gradeRank = { A: 0, B: 1, C: 2, D: 3 };
      return [...items].sort((a, b) => {
        // 1. Confirmed ALERT before WATCHLIST
        const sa = a.status === 'ALERT' ? 0 : 1;
        const sb = b.status === 'ALERT' ? 0 : 1;
        if (sa !== sb) return sa - sb;
        // 2. Open/active before resolved outcomes
        const oa = (!a.outcome || a.outcome === 'OPEN') ? 0 : 1;
        const ob = (!b.outcome || b.outcome === 'OPEN') ? 0 : 1;
        if (oa !== ob) return oa - ob;
        // 3. Grade A -> B -> C -> D
        const ga = gradeRank[a.grade || 'C'] ?? 9;
        const gb = gradeRank[b.grade || 'C'] ?? 9;
        if (ga !== gb) return ga - gb;
        // 4. Higher score ratio / raw score first
        const sca = (typeof a.score === 'number' ? a.score : 0);
        const scb = (typeof b.score === 'number' ? b.score : 0);
        if (scb !== sca) return scb - sca;
        // 5. Higher R:R first
        const rra = (typeof a.rr === 'number' && Number.isFinite(a.rr) ? a.rr : 0);
        const rrb = (typeof b.rr === 'number' && Number.isFinite(b.rr) ? b.rr : 0);
        if (rrb !== rra) return rrb - rra;
        // 6. Alphabetical fallback
        return String(a.symbol || '').localeCompare(String(b.symbol || ''));
      });
    }

    function matchesFilters(s) {
      const q = document.getElementById('searchInput').value.trim().toUpperCase();
      if (q && !(s.symbol || '').toUpperCase().includes(q) && !(s.name || '').toUpperCase().includes(q)) return false;

      const dir = document.getElementById('dirFilter').value;
      const effDir = effDirection(s);
      if (dir !== 'ALL' && effDir !== dir) return false;

      const gr = document.getElementById('gradeFilter').value;
      if (gr === 'A' && s.grade !== 'A') return false;
      if (gr === 'B' && s.grade !== 'A' && s.grade !== 'B') return false;

      if (activeStatusTab !== 'ALL' && s.status !== activeStatusTab) return false;
      return true;
    }

    function fmtNum(v, d = 2) {
      return (typeof v === 'number' && Number.isFinite(v)) ? v.toFixed(d) : 'n/a';
    }

    function createCardHTML(s, bucket, idx) {
      const effDir = effDirection(s);
      const isBull = effDir === 'BULLISH';
      const isAlert = s.status === 'ALERT';
      const gr = s.grade || 'B';
      const gradeBadgeClass = gr === 'A'
        ? 'bg-amber-950/90 text-amber-300 border-amber-600/60 font-bold'
        : gr === 'B'
          ? 'bg-blue-950/80 text-blue-300 border-blue-700/60'
          : 'bg-gray-800 text-gray-300 border-gray-700';
      const borderClass = isBull
        ? (gr === 'A' && isAlert ? 'border-emerald-500/60 hover:border-emerald-400 ring-1 ring-emerald-500/15' : 'border-emerald-500/25 hover:border-emerald-500')
        : (gr === 'A' && isAlert ? 'border-rose-500/60 hover:border-rose-400 ring-1 ring-rose-500/15' : 'border-rose-500/25 hover:border-rose-500');
      const pillClass = isBull ? 'bg-emerald-950 text-emerald-300 border-emerald-800' : 'bg-rose-950 text-rose-300 border-rose-800';
      const pillText = isAlert ? effDir : `WATCHLIST · ${effDir}`;

      const entryZone = (Array.isArray(s.entry_zone) && s.entry_zone.length === 2)
        ? `${fmtNum(s.entry_zone[0])} - ${fmtNum(s.entry_zone[1])}`
        : fmtNum(s.entry_ref ?? s.entry);
      const target1 = (Array.isArray(s.targets) && s.targets[0])
        ? fmtNum(s.targets[0][1])
        : fmtNum(s.target1);
      const stop = fmtNum(s.invalidation ?? s.stop);
      const rr = fmtNum(s.rr, 1);

      // SMC Confluence Tags
      const tags = [];
      if (s.evidence && Array.isArray(s.evidence)) {
        s.evidence.slice(0, 3).forEach(e => {
          const short = String(e).split(':')[0].replace('confirmed', '').trim();
          tags.push(`<span class="px-1.5 py-0.5 rounded bg-gray-800 text-gray-300 text-[10px] border border-gray-700">${short}</span>`);
        });
      }

      const scoreBadge = (s.score != null && s.max_score) ? ` (${s.score}/${s.max_score})` : '';
      return `
        <div onclick="openModal('${bucket}', ${idx})"
             class="bg-gray-900 p-3.5 rounded-xl border ${borderClass} cursor-pointer transition hover:bg-gray-800/70 hover:shadow-lg space-y-2.5">
          <!-- Card Top: Symbol & Status -->
          <div class="flex items-center justify-between">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="font-bold text-sm text-white tracking-wide">${s.symbol || ''}</span>
              <span class="text-[10px] font-bold px-2 py-0.5 rounded border ${pillClass}">${pillText}</span>
              <span class="text-[10px] px-1.5 py-0.5 rounded border font-mono ${gradeBadgeClass}">Grade ${gr}${scoreBadge}</span>
            </div>
            <div class="text-right shrink-0">
              <span class="text-xs font-mono font-bold text-white">₹${fmtNum(s.price)}</span>
              <div class="text-[10px] text-gray-400">${isAlert ? '<span class="text-emerald-400 font-medium">● CONFIRMED</span>' : '<span class="text-amber-400">WAIT FOR TRIGGER</span>'}</div>
            </div>
          </div>

          <!-- Key Metrics Grid -->
          <div class="grid grid-cols-4 gap-2 bg-gray-950/70 p-2 rounded-lg text-[11px] font-mono border border-gray-800">
            <div>
              <span class="text-[10px] text-gray-500 block">ENTRY</span>
              <span class="text-gray-200">${entryZone}</span>
            </div>
            <div>
              <span class="text-[10px] text-gray-500 block">INVALIDATION</span>
              <span class="text-rose-400">${stop}</span>
            </div>
            <div>
              <span class="text-[10px] text-gray-500 block">TARGET 1</span>
              <span class="text-emerald-400">${target1}</span>
            </div>
            <div>
              <span class="text-[10px] text-gray-500 block">R:R</span>
              <span class="text-blue-400 font-bold">${rr}R</span>
            </div>
          </div>

          <!-- SMC Evidence Chips -->
          <div class="flex flex-wrap items-center gap-1 pt-1">
            ${tags.join('')}
            ${s.htf_bias ? `<span class="px-1.5 py-0.5 rounded bg-blue-950 text-blue-300 text-[10px] border border-blue-800">HTF: ${s.htf_bias}</span>` : ''}
            ${(s.outcome && s.outcome !== 'OPEN') ? `<span class="px-1.5 py-0.5 rounded bg-slate-800 text-slate-300 text-[10px] border border-slate-700">${s.outcome}</span>` : ''}
          </div>
        </div>
      `;
    }

    function renderDirectionGroup(items, bucket, dirLabel, isBull, indexMap) {
      if (!items.length) return '';
      const hdrColor = isBull
        ? 'bg-emerald-950/50 border-emerald-800/60 text-emerald-300'
        : 'bg-rose-950/50 border-rose-800/60 text-rose-300';
      const arrow = isBull ? '▲' : '▼';
      const gradeA = items.filter(x => x.grade === 'A').length;
      const confirmed = items.filter(x => x.status === 'ALERT').length;

      // Sub-group by Grade priority (A -> B -> C -> D)
      const gradeOrder = ['A', 'B', 'C', 'D'];
      const gradeMeta = {
        A: { label: 'Priority 1 · Grade A (High Confluence)', cls: 'text-amber-300 bg-amber-950/60 border-amber-700/50' },
        B: { label: 'Priority 2 · Grade B (Standard Confluence)', cls: 'text-blue-300 bg-blue-950/50 border-blue-800/50' },
        C: { label: 'Priority 3 · Grade C (Lower Confluence)', cls: 'text-slate-300 bg-slate-800/70 border-slate-700' },
        D: { label: 'Priority 4 · Grade D', cls: 'text-gray-400 bg-gray-800/60 border-gray-700' },
      };

      let tiersHTML = '';
      for (const g of gradeOrder) {
        const tierItems = items.filter(x => (x.grade || 'C') === g);
        if (!tierItems.length) continue;
        const gm = gradeMeta[g];
        const cards = tierItems.map(s => createCardHTML(s, bucket, indexMap.get(s))).join('');
        tiersHTML += `
          <div class="space-y-2">
            <div class="flex items-center justify-between px-2.5 py-1 rounded-md border text-[11px] font-semibold ${gm.cls}">
              <span>${gm.label}</span>
              <span class="font-mono text-[10px] opacity-85">${tierItems.length}</span>
            </div>
            <div class="space-y-2.5">${cards}</div>
          </div>
        `;
      }

      return `
        <div class="space-y-3 bg-gray-950/40 p-3 rounded-xl border border-gray-800/80">
          <div class="flex items-center justify-between px-3 py-2 rounded-lg border ${hdrColor}">
            <div class="flex items-center gap-2">
              <span class="text-xs font-bold tracking-wide">${arrow} ${dirLabel} TRADES</span>
              ${confirmed ? `<span class="text-[10px] px-1.5 py-0.5 rounded bg-black/30 font-mono">${confirmed} Confirmed</span>` : ''}
              ${gradeA ? `<span class="text-[10px] px-1.5 py-0.5 rounded bg-amber-950/80 text-amber-300 border border-amber-700/50 font-mono">${gradeA} Grade A</span>` : ''}
            </div>
            <span class="text-xs font-mono font-bold">${items.length}</span>
          </div>
          <div class="space-y-4">${tiersHTML}</div>
        </div>
      `;
    }

    function renderColumn(listEl, items, bucket, emptyHint) {
      if (items.length === 0) {
        listEl.innerHTML = `
          <div class="text-center py-12 text-gray-500 text-xs">
            No ${bucket} setups matching filters.<br>
            <span class="text-[11px] text-gray-600 mt-1 block">${emptyHint}</span>
          </div>`;
        return;
      }
      const sorted = prioritySort(items);
      shownAlerts[bucket] = sorted;
      const indexMap = new Map();
      sorted.forEach((s, i) => indexMap.set(s, i));

      const bullish = sorted.filter(s => effDirection(s) === 'BULLISH');
      const bearish = sorted.filter(s => effDirection(s) === 'BEARISH');

      listEl.innerHTML =
        renderDirectionGroup(bullish, bucket, 'BULLISH', true, indexMap) +
        renderDirectionGroup(bearish, bucket, 'BEARISH', false, indexMap);
    }

    function renderBothColumns() {
      const intraFiltered = prioritySort((rawAlerts.intraday || []).filter(matchesFilters));
      const swingFiltered = prioritySort((rawAlerts.swing || []).filter(matchesFilters));
      shownAlerts.intraday = intraFiltered;
      shownAlerts.swing = swingFiltered;

      const intraBull = intraFiltered.filter(s => effDirection(s) === 'BULLISH').length;
      const intraBear = intraFiltered.filter(s => effDirection(s) === 'BEARISH').length;
      const swingBull = swingFiltered.filter(s => effDirection(s) === 'BULLISH').length;
      const swingBear = swingFiltered.filter(s => effDirection(s) === 'BEARISH').length;

      document.getElementById('intradayCount').innerText = intraFiltered.length;
      document.getElementById('swingCount').innerText = swingFiltered.length;
      document.getElementById('intraBadge').innerText = `${intraBull} Bull · ${intraBear} Bear`;
      document.getElementById('swingBadge').innerText = `${swingBull} Bull · ${swingBear} Bear`;

      renderColumn(
        document.getElementById('intradayList'),
        intraFiltered,
        'intraday',
        'Intraday setups scan every 5 min during market hours (09:15 - 15:30 IST).'
      );
      renderColumn(
        document.getElementById('swingList'),
        swingFiltered,
        'swing',
        'Swing setups generate post-market after the 15:30 session closes.'
      );
    }

    function openModal(bucket, idx) {
      const s = (shownAlerts[bucket] || [])[idx];
      if (!s) return;
      const effDir = (s.direction === 'BULLISH' || s.direction === 'BEARISH') ? s.direction : (s.lean || s.direction);
      document.getElementById('modalTitle').innerText = s.symbol + (s.name ? ' (' + s.name + ')' : '');
      document.getElementById('modalCategory').innerText = s.category;
      document.getElementById('modalDirection').innerText = s.direction === 'WATCHLIST' ? `WATCHLIST (${effDir})` : effDir;
      document.getElementById('modalDirection').className = effDir === 'BULLISH' ? 'text-xs px-2 py-0.5 rounded bg-emerald-950 text-emerald-300 font-bold border border-emerald-800' : 'text-xs px-2 py-0.5 rounded bg-rose-950 text-rose-300 font-bold border border-rose-800';
      document.getElementById('modalSubtitle').innerText = `LTP: ₹${fmtNum(s.price)} | Quality Grade ${s.grade || 'B'} (${s.score || '-'}/${s.max_score || '-'}) | Status: ${s.status}`;

      const evArr = Array.isArray(s.evidence) ? s.evidence : [];
      const missArr = Array.isArray(s.missing) ? s.missing : (typeof s.missing === 'string' && s.missing ? s.missing.split(';').map(x => x.trim()).filter(Boolean) : []);
      const riskArr = Array.isArray(s.risks) ? s.risks : [];

      const evList = evArr.map(e => `<li class="text-gray-300 flex items-start gap-1.5"><span class="text-emerald-400 mt-0.5">✓</span> <span>${e}</span></li>`).join('') || '<li class="text-gray-500">See report markdown for full evidence</li>';
      const missList = missArr.map(m => `<li class="text-gray-400 flex items-start gap-1.5"><span class="text-amber-400 mt-0.5">•</span> <span>${m}</span></li>`).join('') || '<li class="text-gray-500">None</li>';
      const riskList = riskArr.map(r => `<li class="text-amber-300 flex items-start gap-1.5"><span class="text-rose-400 mt-0.5">⚠</span> <span>${r}</span></li>`).join('') || '<li class="text-gray-500">None detected</li>';

      const entryZone = (Array.isArray(s.entry_zone) && s.entry_zone.length === 2) ? `${fmtNum(s.entry_zone[0])} - ${fmtNum(s.entry_zone[1])}` : fmtNum(s.entry_ref ?? s.entry);
      const stop = fmtNum(s.invalidation ?? s.stop);
      const targets = (Array.isArray(s.targets) && s.targets.length)
        ? s.targets.map(t => `${t[0]}: ₹${fmtNum(t[1])}`).join(' &bull; ')
        : (s.target1 != null ? `Target 1: ₹${fmtNum(s.target1)}` : 'n/a');

      document.getElementById('modalBody').innerHTML = `
        <div class="grid grid-cols-3 gap-2 bg-gray-950 p-3 rounded-xl border card-border font-mono">
          <div><span class="text-gray-500 block text-[10px]">ENTRY TRIGGER</span><strong class="text-white">${s.entry_trigger || 'Limit at Zone'}</strong><div class="text-gray-400 text-[10px]">Zone: ${entryZone}</div></div>
          <div><span class="text-gray-500 block text-[10px]">INVALIDATION (SL)</span><strong class="text-rose-400">₹${stop}</strong><div class="text-gray-400 text-[10px]">Structural Stop</div></div>
          <div><span class="text-gray-500 block text-[10px]">TARGETS</span><strong class="text-emerald-400">${targets}</strong><div class="text-gray-400 text-[10px]">R:R: ${fmtNum(s.rr, 1)}R</div></div>
        </div>

        <div>
          <h4 class="text-xs font-bold text-gray-200 uppercase tracking-wider mb-1.5">Confirmed SMC Confluences</h4>
          <ul class="space-y-1 bg-gray-950/60 p-2.5 rounded-lg border card-border">${evList}</ul>
        </div>

        <div>
          <h4 class="text-xs font-bold text-gray-200 uppercase tracking-wider mb-1.5">Missing Confirmations / Watch Rules</h4>
          <ul class="space-y-1 bg-gray-950/60 p-2.5 rounded-lg border card-border">${missList}</ul>
        </div>

        <div>
          <h4 class="text-xs font-bold text-gray-200 uppercase tracking-wider mb-1.5">Risk & Contract Flags</h4>
          <ul class="space-y-1 bg-gray-950/60 p-2.5 rounded-lg border card-border">${riskList}</ul>
        </div>

        <div class="text-[10px] text-gray-500 pt-2 border-t card-border">
          Timestamp: ${s.data_ts || s.created_ts || 'n/a'} &bull; Source: ${s.data_source || 'Angel One SmartAPI'} &bull; Key: ${s.setup_key || 'n/a'}
        </div>
      `;

      document.getElementById('setupModal').classList.remove('hidden');
    }

    function closeModal() {
      document.getElementById('setupModal').classList.add('hidden');
    }

    // Auto-refresh loop
    setInterval(refreshData, 15000);
    refreshData();
  </script>
</body>
</html>
"""


def _sanitize_json(obj):
    """Recursively convert NaN/Inf/pandas NA values to None so json.dumps produces strict valid JSON."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    try:
        if pd.isna(obj):
            return None
    except Exception:
        pass
    return obj


def _normalize_csv_rows(df: pd.DataFrame) -> list[dict]:
    """Normalize latest_*.csv records to match the dashboard UI schema."""
    rows = []
    for raw in df.to_dict(orient="records"):
        r = _sanitize_json(raw)
        direction = str(r.get("direction") or "")
        r["status"] = "ALERT" if direction in ("BULLISH", "BEARISH") else "WATCHLIST"
        if "htf_bias" not in r and "htf" in r:
            r["htf_bias"] = r["htf"]
        if "entry" not in r and "entry_ref" in r:
            r["entry"] = r["entry_ref"]
        if "stop" not in r and "invalidation" in r:
            r["stop"] = r["invalidation"]
        if "live_status" not in r and "live" in r:
            r["live_status"] = r["live"]
        miss = r.get("missing")
        if isinstance(miss, str):
            r["missing"] = [m.strip() for m in miss.split(";") if m.strip()]
        elif not isinstance(miss, list):
            r["missing"] = []
        r.setdefault("evidence", [])
        r.setdefault("risks", [])
        rows.append(r)
    return rows


_GRADE_RANK = {"A": 0, "B": 1, "C": 2, "D": 3}


def _priority_key(s: dict):
    """Sort setups by priority: Confirmed ALERT > WATCHLIST, Open > Resolved, Grade A > B > C > D, Score, R:R."""
    status_rank = 0 if s.get("status") == "ALERT" else 1
    outcome_rank = 0 if (not s.get("outcome") or s.get("outcome") == "OPEN") else 1
    grade_rank = _GRADE_RANK.get(str(s.get("grade") or "C").upper(), 9)
    score = s.get("score")
    score_val = float(score) if isinstance(score, (int, float)) and not math.isnan(score) else 0.0
    rr = s.get("rr")
    rr_val = float(rr) if isinstance(rr, (int, float)) and not math.isnan(rr) else 0.0
    return (status_rank, outcome_rank, grade_rank, -score_val, -rr_val, str(s.get("symbol") or ""))


def _load_alerts_from_store(store) -> tuple[list, list]:
    """Reads alerts from SQLite AlertStore and separates into priority-sorted Intraday and Swing."""
    if store is None or (not hasattr(store, "list_alerts") and not hasattr(store, "db")):
        return [], []
    try:
        if hasattr(store, "list_alerts"):
            rows = store.list_alerts(limit=500)
        else:
            cur = store.db.execute(
                "SELECT id, setup_key, created_ts, symbol, category, direction, status, price, entry, stop, target1, rr, grade, payload, outcome FROM alerts ORDER BY id DESC LIMIT 500"
            )
            cols = [c[0] for c in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        intraday, swing = [], []
        seen = set()
        for r in rows:
            key = r.get("setup_key")
            if key in seen:
                continue
            seen.add(key)
            payload_str = r.get("payload")
            data = {}
            if payload_str:
                try:
                    data = json.loads(payload_str)
                except Exception:
                    pass
            item = {**r, **data}
            item.pop("payload", None)
            # Fallback fields
            if "name" not in item:
                item["name"] = item.get("symbol", "").replace("-EQ", "")
            cat = str(item.get("category", "")).upper()
            if cat == "INTRADAY":
                intraday.append(item)
            elif cat == "SWING":
                swing.append(item)
        intraday.sort(key=_priority_key)
        swing.sort(key=_priority_key)
        return intraday, swing
    except Exception as e:
        log.warning("error reading alerts for dashboard: %s", e)
        return [], []


class DashboardHandler(BaseHTTPRequestHandler):
    app = None

    def log_message(self, format, *args):
        # Silence default terminal request logging
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/" or parsed.path == "/index.html":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(DASHBOARD_HTML.encode("utf-8"))
        elif parsed.path == "/api/alerts":
            app = self.app
            cal = getattr(app, "cal", None)
            now = cal.now() if cal else pd.Timestamp.now(tz="Asia/Kolkata")
            is_open = cal.is_open(now) if cal else False
            today = now.date()
            is_trading = cal.is_trading_day(today) if cal else True

            intraday, swing = _load_alerts_from_store(getattr(app, "alerts", None))

            # If store is empty, check latest CSVs
            if not intraday and Path("out/latest_intraday.csv").exists():
                try:
                    df = pd.read_csv("out/latest_intraday.csv")
                    if not df.empty:
                        intraday = sorted(_normalize_csv_rows(df), key=_priority_key)
                except Exception:
                    pass
            if not swing and Path("out/latest_swing.csv").exists():
                try:
                    df = pd.read_csv("out/latest_swing.csv")
                    if not df.empty:
                        swing = sorted(_normalize_csv_rows(df), key=_priority_key)
                except Exception:
                    pass

            market_status = {
                "is_open": is_open,
                "is_trading_day": is_trading,
                "current_time": now.strftime("%Y-%m-%d %H:%M:%S"),
            }

            resp = _sanitize_json({
                "market": market_status,
                "alerts": {"intraday": intraday, "swing": swing},
                "counts": {"intraday": len(intraday), "swing": len(swing)},
            })

            body = json.dumps(resp, default=str, allow_nan=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


def start_dashboard(app, port: int = 8080, blocking: bool = True):
    DashboardHandler.app = app
    server = ThreadingHTTPServer(("0.0.0.0", port), DashboardHandler)
    url = f"http://localhost:{port}"
    print(f"\n=======================================================")
    print(f" NSE F&O Live Alert Dashboard running at:")
    print(f" -> {url}")
    print(f" - Intraday Alerts: Market Hours (09:15 - 15:30 IST)")
    print(f" - Swing Alerts: Post-Market (15:45+ IST)")
    print(f" Press Ctrl+C to stop.")
    print(f"=======================================================\n")
    if blocking:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down dashboard server...")
            server.server_close()
    else:
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        return server
