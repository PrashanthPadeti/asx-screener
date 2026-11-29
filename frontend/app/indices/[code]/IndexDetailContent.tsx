'use client'
import { useState, useEffect, useMemo } from 'react'
import Link from 'next/link'
import {
  ArrowLeft, TrendingUp, TrendingDown, Minus,
  RefreshCw, ChevronUp, ChevronDown,
  Search, ExternalLink, Download, Bell, Bookmark, AlertTriangle, History,
} from 'lucide-react'
import {
  ResponsiveContainer, LineChart, Line, XAxis, YAxis,
  Tooltip, CartesianGrid, PieChart, Pie, Cell, BarChart, Bar,
  Legend,
} from 'recharts'
import {
  IndexDetail, IndexConstituent, IndexSectorBreakdown,
  getIndexHistory, getIndexDetail,
} from '@/lib/api'
import { cn, formatMarketCap } from '@/lib/utils'
import { insertGaps, describeGaps } from '@/lib/chartGaps'

// ── Constants ─────────────────────────────────────────────────────────────────

const SECTOR_COLORS: Record<string, string> = {
  'Financials':             '#3b82f6',
  'Materials':              '#f59e0b',
  'Health Care':            '#10b981',
  'Consumer Staples':       '#8b5cf6',
  'Consumer Discretionary': '#f97316',
  'Industrials':            '#06b6d4',
  'Energy':                 '#ef4444',
  'Information Technology': '#6366f1',
  'Communication Services': '#ec4899',
  'Real Estate':            '#84cc16',
  'Utilities':              '#14b8a6',
  'Other':                  '#94a3b8',
}

const COMPARE_COLORS = [
  '#3b82f6', '#10b981', '#f59e0b', '#ef4444', '#8b5cf6',
  '#f97316', '#06b6d4', '#ec4899', '#84cc16', '#94a3b8',
]

const ALL_INDICES = ['ASX20', 'ASX50', 'ASX100', 'ASX200', 'ASX300', 'AXJO', 'AXFJ', 'AXMJ', 'AXEJ', 'AXHJ']

const PERIOD_DAYS: Record<string, number> = { '1M': 30, '3M': 90, '6M': 180, '1Y': 365, '3Y': 1095, '5Y': 1825 }

// ── Helpers ───────────────────────────────────────────────────────────────────

function fmtPct(v: number | null, decimals = 2) {
  if (v == null) return '—'
  const sign = v > 0 ? '+' : ''
  return `${sign}${(v * 100).toFixed(decimals)}%`
}

function fmtNum(v: number | null, decimals = 0) {
  if (v == null) return '—'
  return v.toLocaleString('en-AU', { maximumFractionDigits: decimals })
}

function retColor(v: number | null) {
  if (v == null) return 'text-slate-400'
  return v > 0 ? 'text-emerald-400' : v < 0 ? 'text-red-400' : 'text-slate-400'
}

// Two local market-cap formatters stood here, and between them they held
// three wrong statements about units:
//
//   fmtIndexTotalCap said total_market_cap_bn was "stored in millions of AUD
//   despite the _bn suffix". It is THOUSANDS. The comment also contradicted
//   the code directly beneath it, since millions to billions is a divide by
//   1,000, not 1,000,000 -- the arithmetic was right for a stated reason that
//   was wrong, which is the most fragile state to leave code in: the next
//   person to trust the comment over the formula breaks it.
//
//   fmtMktCapM said a constituent market cap was "stored in millions". It is
//   raw AUD, so CBA's A$279 billion rendered as "$278727.62T".
//
// Both are replaced by formatMarketCap from lib/utils, which takes whole AUD.
// There is now one formatter and one unit, so there is nothing left to state
// incorrectly.

function exportDetailCSV(constituents: IndexConstituent[], code: string) {
  const headers = ['#', 'Code', 'Company', 'Sector', 'Mkt Cap', 'Weight %', '1D %', '1Y %', 'Div Yield %']
  const rows = constituents.map((c, i) => [
    i + 1,
    c.asx_code,
    `"${c.company_name}"`,
    c.sector ?? '',
    c.market_cap != null ? (c.market_cap >= 1000 ? `${(c.market_cap / 1000).toFixed(1)}B` : `${c.market_cap}M`) : '',
    c.weight_pct     != null ? c.weight_pct.toFixed(2) : '',
    c.return_1d      != null ? (c.return_1d  * 100).toFixed(2) : '',
    c.return_1y      != null ? (c.return_1y  * 100).toFixed(2) : '',
    c.dividend_yield != null ? (c.dividend_yield * 100).toFixed(1) : '',
  ])
  const csv  = [headers, ...rows].map(r => r.join(',')).join('\n')
  const blob = new Blob([csv], { type: 'text/csv' })
  const url  = URL.createObjectURL(blob)
  const a    = document.createElement('a')
  a.href     = url
  a.download = `${code}-constituents-${new Date().toISOString().split('T')[0]}.csv`
  a.click()
  URL.revokeObjectURL(url)
}

// ── Return badge ──────────────────────────────────────────────────────────────

function ReturnBadge({ value }: { value: number | null }) {
  if (value == null) return <span className="text-slate-500 text-xs">—</span>
  return (
    <span className={cn('inline-flex items-center gap-0.5 text-xs font-semibold', retColor(value))}>
      {value > 0 ? <TrendingUp className="w-3 h-3" /> : value < 0 ? <TrendingDown className="w-3 h-3" /> : <Minus className="w-3 h-3" />}
      {fmtPct(value)}
    </span>
  )
}

// ── Dark sub-components ───────────────────────────────────────────────────────

function StatCard({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="bg-slate-800 border border-slate-700 rounded-xl p-4">
      <p className="text-xs text-slate-400 mb-1">{label}</p>
      <p className="text-lg font-bold text-slate-100">{value}</p>
      {sub && <p className="text-xs text-slate-500 mt-0.5">{sub}</p>}
    </div>
  )
}

function SectionCard({ title, children, className }: { title: string; children: React.ReactNode; className?: string }) {
  return (
    <div className={cn('bg-slate-800 border border-slate-700 rounded-xl overflow-hidden', className)}>
      <div className="px-5 py-3 border-b border-slate-700">
        <h2 className="text-sm font-semibold text-slate-200">{title}</h2>
      </div>
      <div className="p-5">{children}</div>
    </div>
  )
}

// ── Chart tooltip style ───────────────────────────────────────────────────────

const DARK_TOOLTIP = {
  contentStyle: { background: '#0f172a', border: '1px solid #334155', borderRadius: 8, color: '#f1f5f9' },
  labelStyle:   { color: '#94a3b8', fontSize: 11 },
  itemStyle:    { color: '#e2e8f0' },
}

// ── Performance Chart ─────────────────────────────────────────────────────────

function PerformanceChart({ code, unavailable, stale }: { code: string; unavailable?: boolean; stale?: boolean }) {
  const [period, setPeriod] = useState('1Y')
  const [history, setHistory] = useState<{ date: string; close: number | null }[]>([])
  const [sourceChange, setSourceChange] = useState<{ note?: string } | null>(null)
  // A bounded stretch of stored history known to hold the wrong series.
  // Declared by the backend, not listed here: a hardcoded index code in the
  // UI would outlive the repair that removes it.
  const [badWindow, setBadWindow] = useState<{ note?: string } | null>(null)
  // History that was restated. Distinct from badWindow: that one warns the
  // line is wrong, this one explains why it changed since you last looked.
  const [repair, setRepair] = useState<{ note?: string } | null>(null)
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    setLoading(true)
    getIndexHistory(code, PERIOD_DAYS[period])
      .then(r => {
        setHistory(r.history)
        setSourceChange((r as any).source_change ?? null)
        setBadWindow((r as any).known_bad_window ?? null)
        setRepair((r as any).history_repair ?? null)
      })
      .finally(() => setLoading(false))
  }, [code, period])

  // Break the line where sessions are missing.
  //
  // Absent days are not in `history` at all, so without this the chart plots
  // 2026-05-29 adjacent to the next available date and joins them -- an
  // unbroken line across 95 sessions that were never recorded. Inserting an
  // explicit null makes Recharts (connectNulls defaults to false) leave the
  // gap visible. A gap in the data should look like a gap.
  const points = history
    .filter(h => h.close != null)
    .map(h => ({ date: h.date, close: h.close as number }))

  const { points: formatted, gaps } = insertGaps(points)

  const minY = points.length ? Math.min(...points.map(h => h.close)) * 0.98 : 0
  const maxY = points.length ? Math.max(...points.map(h => h.close)) * 1.02 : 100

  return (
    <SectionCard title="Historical Performance">
      <div className="flex gap-1 mb-4">
        {Object.keys(PERIOD_DAYS).map(p => (
          <button
            key={p}
            onClick={() => setPeriod(p)}
            className={cn(
              'px-3 py-1 text-xs rounded-lg font-medium transition-colors',
              period === p ? 'bg-blue-600 text-white' : 'bg-slate-700 text-slate-300 hover:bg-slate-600'
            )}
          >
            {p}
          </button>
        ))}
      </div>
      {stale && (
        <p className="text-[11px] text-orange-300/90 mb-2">
          This series has stopped updating. The chart shows real history up to
          its last published close; it is not current.
        </p>
      )}
      {loading ? (
        <div className="h-64 flex items-center justify-center">
          <RefreshCw className="w-5 h-5 text-slate-500 animate-spin" />
        </div>
      ) : points.length === 0 ? (
        <div className="h-64 flex items-center justify-center text-center px-6">
          {/* "not available YET" implies the data is coming. For a withheld
              series it is not coming, and the distinction is the point of the
              containment. */}
          {unavailable ? (
            <p className="text-amber-400/90 text-sm max-w-md">
              <span className="font-semibold">Chart unavailable.</span>{' '}
              This series&apos; source could not be verified, so its figures are
              withheld. Stored values are not valid for this index and are not
              charted.
            </p>
          ) : (
            <span className="text-slate-500 text-sm">No price history available yet</span>
          )}
        </div>
      ) : (
        <ResponsiveContainer width="100%" height={280}>
          <LineChart data={formatted} margin={{ top: 5, right: 10, left: 10, bottom: 5 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
            <XAxis
              dataKey="date"
              tickFormatter={d => new Date(d).toLocaleDateString('en-AU', { day: 'numeric', month: 'short' })}
              tick={{ fontSize: 11, fill: '#94a3b8' }}
              interval="preserveStartEnd"
            />
            <YAxis
              domain={[minY, maxY]}
              tickFormatter={v => v.toLocaleString('en-AU', { maximumFractionDigits: 0 })}
              tick={{ fontSize: 11, fill: '#94a3b8' }}
              width={60}
            />
            <Tooltip
              {...DARK_TOOLTIP}
              formatter={(v: unknown) => [(v as number).toLocaleString('en-AU', { maximumFractionDigits: 2 }), 'Close']}
              labelFormatter={l => new Date(l).toLocaleDateString('en-AU', { day: 'numeric', month: 'short', year: 'numeric' })}
            />
            <Line type="monotone" dataKey="close" stroke="#3b82f6" strokeWidth={2} dot={false} />
          </LineChart>
        </ResponsiveContainer>
      )}

      {/* A break in the line needs a sentence, or it reads as a rendering
          artefact rather than missing data. */}
      {gaps.length > 0 && (
        <p className="text-[11px] text-slate-400 mt-2">
          {gaps.length === 1 ? 'Gap: ' : 'Gaps: '}
          {describeGaps(gaps)}
        </p>
      )}
      {sourceChange?.note && (
        <p className="text-[11px] text-slate-400 mt-1">{sourceChange.note}</p>
      )}

      {/* Louder than the notes above, deliberately. A gap and a source change
          are facts about how the series was assembled; this one says part of
          the line being drawn is wrong. Grey 11px would bury it. */}
      {badWindow?.note && (
        <div className="mt-3 flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2">
          <AlertTriangle className="w-3.5 h-3.5 text-amber-600 shrink-0 mt-0.5" />
          <p className="text-[11px] leading-relaxed text-amber-800">{badWindow.note}</p>
        </div>
      )}

      {/* Deliberately NOT amber. Amber says "do not trust this line"; this
          says "this line changed, and here is why". Dressing a completed
          correction as a warning teaches people to ignore the warnings. */}
      {repair?.note && (
        <div className="mt-3 flex items-start gap-2 rounded-lg border border-slate-200 bg-slate-50 px-3 py-2">
          <History className="w-3.5 h-3.5 text-slate-500 shrink-0 mt-0.5" />
          <p className="text-[11px] leading-relaxed text-slate-600">{repair.note}</p>
        </div>
      )}
    </SectionCard>
  )
}

// ── Compare Chart ─────────────────────────────────────────────────────────────

function CompareChart({ currentCode }: { currentCode: string }) {
  const [selected, setSelected] = useState<string[]>([])
  const [period, setPeriod] = useState('1Y')
  const [seriesData, setSeriesData] = useState<Record<string, { date: string; value: number }[]>>({})
  const [loading, setLoading] = useState(false)

  const allSelected = [currentCode, ...selected]

  useEffect(() => {
    if (allSelected.length === 0) return
    setLoading(true)
    Promise.all(allSelected.map(c => getIndexHistory(c, PERIOD_DAYS[period]).then(r => ({ code: c, history: r.history }))))
      .then(results => {
        const map: Record<string, { date: string; value: number }[]> = {}
        results.forEach(({ code, history }) => {
          const valid = history.filter(h => h.close != null)
          if (valid.length === 0) return
          const base = valid[0].close as number
          map[code] = valid.map(h => ({ date: h.date, value: Math.round(((h.close as number) / base) * 1000) / 10 }))
        })
        setSeriesData(map)
      })
      .finally(() => setLoading(false))
  }, [selected, period, currentCode]) // eslint-disable-line react-hooks/exhaustive-deps

  const mergedDates = useMemo(() => {
    const dates = new Set<string>()
    Object.values(seriesData).forEach(series => series.forEach(p => dates.add(p.date)))
    return Array.from(dates).sort()
  }, [seriesData])

  const chartData = mergedDates.map(date => {
    const point: Record<string, unknown> = { date }
    allSelected.forEach(c => {
      const match = seriesData[c]?.find(p => p.date === date)
      if (match) point[c] = match.value
    })
    return point
  })

  return (
    <SectionCard title="Compare Indices">
      <div className="mb-4 flex flex-wrap gap-2">
        {ALL_INDICES.filter(c => c !== currentCode).map(c => (
          <button
            key={c}
            onClick={() => setSelected(prev => prev.includes(c) ? prev.filter(x => x !== c) : [...prev, c])}
            className={cn(
              'px-2.5 py-1 text-xs font-medium rounded-lg border transition-colors',
              selected.includes(c)
                ? 'bg-blue-600 text-white border-blue-600'
                : 'bg-slate-700 text-slate-300 border-slate-600 hover:border-slate-400'
            )}
          >
            {c}
          </button>
        ))}
        <div className="flex gap-1 ml-auto">
          {Object.keys(PERIOD_DAYS).map(p => (
            <button
              key={p}
              onClick={() => setPeriod(p)}
              className={cn('px-2 py-1 text-xs rounded font-medium transition-colors',
                period === p ? 'bg-blue-600 text-white' : 'bg-slate-700 text-slate-300 hover:bg-slate-600')}
            >
              {p}
            </button>
          ))}
        </div>
      </div>

      {loading ? (
        <div className="h-64 flex items-center justify-center">
          <RefreshCw className="w-5 h-5 text-slate-500 animate-spin" />
        </div>
      ) : chartData.length === 0 ? (
        <div className="h-64 flex items-center justify-center text-sm text-slate-500">Select indices to compare</div>
      ) : (
        <ResponsiveContainer width="100%" height={280}>
          <LineChart data={chartData} margin={{ top: 5, right: 10, left: 10, bottom: 5 }}>
            <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
            <XAxis dataKey="date" tickFormatter={d => new Date(d).toLocaleDateString('en-AU', { month: 'short', year: '2-digit' })} tick={{ fontSize: 11, fill: '#94a3b8' }} interval="preserveStartEnd" />
            <YAxis tickFormatter={v => `${v}`} tick={{ fontSize: 11, fill: '#94a3b8' }} width={45} />
            <Tooltip
              {...DARK_TOOLTIP}
              formatter={(v: unknown, name: unknown) => [`${(v as number).toFixed(1)} (rebased 100)`, name as string]}
              labelFormatter={l => new Date(l).toLocaleDateString('en-AU', { day: 'numeric', month: 'short', year: 'numeric' })}
            />
            <Legend wrapperStyle={{ color: '#94a3b8', fontSize: 11 }} />
            {allSelected.map((c, i) => (
              <Line key={c} type="monotone" dataKey={c} stroke={COMPARE_COLORS[i % COMPARE_COLORS.length]} strokeWidth={2} dot={false} />
            ))}
          </LineChart>
        </ResponsiveContainer>
      )}
      <p className="text-[10px] text-slate-500 mt-2">All series rebased to 100 at the start of the selected period.</p>
    </SectionCard>
  )
}

// ── Sector Breakdown ──────────────────────────────────────────────────────────

function SectorBreakdown({ data }: { data: IndexSectorBreakdown[] }) {
  const [view, setView] = useState<'pie' | 'bar'>('pie')

  return (
    <SectionCard title="Sector Breakdown">
      <div className="flex gap-2 mb-4">
        {(['pie', 'bar'] as const).map(v => (
          <button
            key={v}
            onClick={() => setView(v)}
            className={cn('px-3 py-1 text-xs rounded-lg font-medium transition-colors capitalize',
              view === v ? 'bg-blue-600 text-white' : 'bg-slate-700 text-slate-300 hover:bg-slate-600')}
          >
            {v === 'pie' ? 'Pie Chart' : 'Bar Chart'}
          </button>
        ))}
      </div>

      {data.length === 0 ? (
        <p className="text-sm text-slate-500 text-center py-8">No sector data available</p>
      ) : (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {view === 'pie' ? (
            <ResponsiveContainer width="100%" height={260}>
              <PieChart>
                <Pie
                  data={data} dataKey="weight_pct" nameKey="sector"
                  cx="50%" cy="50%" outerRadius={100}
                  label={({ name, value }: { name?: string; value?: number }) => `${(name ?? '').split(' ')[0]} ${(value ?? 0).toFixed(1)}%`}
                  labelLine={false}
                >
                  {data.map(entry => (
                    <Cell key={entry.sector} fill={SECTOR_COLORS[entry.sector] || SECTOR_COLORS['Other']} />
                  ))}
                </Pie>
                <Tooltip {...DARK_TOOLTIP} formatter={(v: unknown) => [`${(v as number).toFixed(2)}%`, 'Weight']} />
              </PieChart>
            </ResponsiveContainer>
          ) : (
            <ResponsiveContainer width="100%" height={260}>
              <BarChart data={data} layout="vertical" margin={{ left: 100, right: 20 }}>
                <XAxis type="number" tickFormatter={v => `${v.toFixed(0)}%`} tick={{ fontSize: 11, fill: '#94a3b8' }} />
                <YAxis type="category" dataKey="sector" tick={{ fontSize: 11, fill: '#94a3b8' }} width={100} />
                <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
                <Tooltip {...DARK_TOOLTIP} formatter={(v: unknown) => [`${(v as number).toFixed(2)}%`, 'Weight']} />
                <Bar dataKey="weight_pct" radius={[0, 4, 4, 0]}>
                  {data.map(entry => (
                    <Cell key={entry.sector} fill={SECTOR_COLORS[entry.sector] || SECTOR_COLORS['Other']} />
                  ))}
                </Bar>
              </BarChart>
            </ResponsiveContainer>
          )}

          <div className="space-y-1.5">
            {data.map(s => (
              <div key={s.sector} className="flex items-center gap-2">
                <div className="w-3 h-3 rounded-sm shrink-0" style={{ background: SECTOR_COLORS[s.sector] || SECTOR_COLORS['Other'] }} />
                <span className="text-sm text-slate-300 flex-1">{s.sector}</span>
                <span className="text-xs text-slate-500">{s.count}co</span>
                <span className="text-sm font-semibold text-slate-200 w-14 text-right">{s.weight_pct.toFixed(1)}%</span>
              </div>
            ))}
          </div>
        </div>
      )}
    </SectionCard>
  )
}

// ── Constituents Table ────────────────────────────────────────────────────────

type SortKey = 'market_cap' | 'weight_pct' | 'return_1d' | 'return_1y' | 'dividend_yield'

function ConstituentsTable({ constituents, code }: { constituents: IndexConstituent[]; code: string }) {
  const [sortKey, setSortKey] = useState<SortKey>('weight_pct')
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc')
  const [search, setSearch]   = useState('')

  function toggleSort(key: SortKey) {
    if (sortKey === key) setSortDir(d => d === 'desc' ? 'asc' : 'desc')
    else { setSortKey(key); setSortDir('desc') }
  }

  const sorted = useMemo(() => {
    const filtered = constituents.filter(c =>
      c.asx_code.toLowerCase().includes(search.toLowerCase()) ||
      c.company_name.toLowerCase().includes(search.toLowerCase())
    )
    return [...filtered].sort((a, b) => {
      const av = a[sortKey] ?? -Infinity
      const bv = b[sortKey] ?? -Infinity
      return sortDir === 'desc' ? (bv as number) - (av as number) : (av as number) - (bv as number)
    })
  }, [constituents, sortKey, sortDir, search])

  function SortIcon({ k }: { k: SortKey }) {
    if (sortKey !== k) return <ChevronDown className="w-3 h-3 text-slate-600" />
    return sortDir === 'desc'
      ? <ChevronDown className="w-3 h-3 text-blue-400" />
      : <ChevronUp className="w-3 h-3 text-blue-400" />
  }

  function ColHeader({ label, k }: { label: string; k: SortKey }) {
    return (
      <th className="px-3 py-2 text-right cursor-pointer hover:bg-slate-700/50 select-none transition-colors" onClick={() => toggleSort(k)}>
        <span className="inline-flex items-center gap-1 justify-end text-xs font-semibold text-slate-400">
          {label}<SortIcon k={k} />
        </span>
      </th>
    )
  }

  const maxWeight = Math.max(...constituents.map(c => c.weight_pct ?? 0))

  return (
    <SectionCard title={`Constituents (${constituents.length})`}>
      <div className="mb-3 flex items-center justify-between gap-3 flex-wrap">
        <div className="relative">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-slate-500" />
          <input
            type="text"
            value={search}
            onChange={e => setSearch(e.target.value)}
            placeholder="Search by code or name…"
            className="pl-9 pr-3 py-1.5 text-sm bg-slate-700 border border-slate-600 text-slate-200 placeholder-slate-500 rounded-lg focus:outline-none focus:ring-2 focus:ring-blue-500 w-64"
          />
        </div>
        <button
          onClick={() => exportDetailCSV(constituents, code)}
          className="flex items-center gap-1.5 px-3 py-1.5 bg-slate-700 hover:bg-slate-600 rounded-lg text-xs text-slate-300 transition-colors"
        >
          <Download className="w-3.5 h-3.5" />
          Export CSV
        </button>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-slate-700 bg-slate-900/50">
              <th className="px-3 py-2 text-left text-xs font-semibold text-slate-400 w-8">#</th>
              <th className="px-3 py-2 text-left text-xs font-semibold text-slate-400">Code</th>
              <th className="px-3 py-2 text-left text-xs font-semibold text-slate-400">Company</th>
              <th className="px-3 py-2 text-left text-xs font-semibold text-slate-400">Sector</th>
              <ColHeader label="Mkt Cap" k="market_cap" />
              <ColHeader label="Weight" k="weight_pct" />
              <ColHeader label="1D" k="return_1d" />
              <ColHeader label="1Y" k="return_1y" />
              <ColHeader label="Div Yield" k="dividend_yield" />
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-700/50">
            {sorted.map((c, i) => (
              <tr key={c.asx_code} className="hover:bg-slate-700/30 transition-colors">
                <td className="px-3 py-2 text-xs text-slate-500">{i + 1}</td>
                <td className="px-3 py-2">
                  <Link
                    href={`/company/${c.asx_code}`}
                    className="inline-block px-2 py-0.5 bg-slate-700 text-slate-200 text-xs font-bold rounded hover:bg-blue-600 hover:text-white transition-colors"
                  >
                    {c.asx_code}
                  </Link>
                </td>
                <td className="px-3 py-2 text-sm text-slate-300 max-w-[180px] truncate">{c.company_name}</td>
                <td className="px-3 py-2">
                  {c.sector && (
                    <span
                      className="text-[10px] font-semibold px-1.5 py-0.5 rounded"
                      style={{
                        background: `${SECTOR_COLORS[c.sector] || '#94a3b8'}25`,
                        color: SECTOR_COLORS[c.sector] || '#94a3b8',
                      }}
                    >
                      {c.sector}
                    </span>
                  )}
                </td>
                <td className="px-3 py-2 text-right text-xs text-slate-300">
                  {formatMarketCap(c.market_cap)}
                </td>
                <td className="px-3 py-2 text-right">
                  <div className="flex items-center gap-2 justify-end">
                    <div className="w-16 bg-slate-700 rounded-full h-1.5 hidden sm:block">
                      <div
                        className="bg-blue-500 h-1.5 rounded-full"
                        style={{ width: `${maxWeight > 0 ? ((c.weight_pct ?? 0) / maxWeight) * 100 : 0}%` }}
                      />
                    </div>
                    <span className="text-xs font-medium text-slate-200 w-10 text-right">
                      {c.weight_pct != null ? `${c.weight_pct.toFixed(2)}%` : '—'}
                    </span>
                  </div>
                </td>
                <td className="px-3 py-2 text-right"><ReturnBadge value={c.return_1d} /></td>
                <td className="px-3 py-2 text-right"><ReturnBadge value={c.return_1y} /></td>
                <td className="px-3 py-2 text-right text-xs text-slate-300">
                  {c.dividend_yield != null ? `${(c.dividend_yield * 100).toFixed(1)}%` : '—'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </SectionCard>
  )
}

// ── Gainers / Losers ──────────────────────────────────────────────────────────

function GainersLosers({ constituents }: { constituents: IndexConstituent[] }) {
  const valid   = constituents.filter(c => c.return_1d != null)
  const gainers = [...valid].sort((a, b) => (b.return_1d ?? 0) - (a.return_1d ?? 0)).slice(0, 5)
  const losers  = [...valid].sort((a, b) => (a.return_1d ?? 0) - (b.return_1d ?? 0)).slice(0, 5)

  function MoverRow({ c }: { c: IndexConstituent }) {
    return (
      <div className="flex items-center gap-2 py-2 border-b border-slate-700/50 last:border-0">
        <Link href={`/company/${c.asx_code}`} className="text-xs font-bold px-2 py-0.5 bg-slate-700 text-slate-200 rounded hover:bg-blue-600 hover:text-white transition-colors">
          {c.asx_code}
        </Link>
        <span className="text-sm text-slate-300 flex-1 truncate">{c.company_name}</span>
        <ReturnBadge value={c.return_1d} />
      </div>
    )
  }

  return (
    <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
      <SectionCard title="Top Gainers (1D)">
        {gainers.length === 0
          ? <p className="text-sm text-slate-500">No data available</p>
          : gainers.map(c => <MoverRow key={c.asx_code} c={c} />)
        }
      </SectionCard>
      <SectionCard title="Top Losers (1D)">
        {losers.length === 0
          ? <p className="text-sm text-slate-500">No data available</p>
          : losers.map(c => <MoverRow key={c.asx_code} c={c} />)
        }
      </SectionCard>
    </div>
  )
}

// ── Main component ────────────────────────────────────────────────────────────

export default function IndexDetailContent({
  initialData,
  code,
}: {
  initialData: IndexDetail
  code: string
}) {
  const [data, setData]         = useState<IndexDetail>(initialData)
  const [refreshing, setRefreshing] = useState(false)

  function refresh() {
    setRefreshing(true)
    getIndexDetail(code)
      .then(setData)
      .finally(() => setRefreshing(false))
  }

  const p = data.price

  // AXJO: series provenance unverified — the backend withholds its figures.
  // Previously commented here as "All Ordinaries, ~500 stocks" while the API
  // described it as S&P/ASX 200 Accumulation; that contradiction is part of the
  // finding. No dedicated screener field either way.
  // See docs/finding_2026-10-09_axjo_accumulation_is_price_series.md
  const screenerHref: Record<string, string> = {
    ASX20:  '/screener?index=ASX20',
    ASX50:  '/screener?index=ASX50',
    ASX100: '/screener?index=ASX100',
    ASX200: '/screener?index=ASX200',
    ASX300: '/screener?index=ASX300',
    AXFJ:   '/screener?sector=Financials&autorun=true',
    AXMJ:   '/screener?sector=Materials&autorun=true',
    AXEJ:   '/screener?sector=Energy&autorun=true',
    AXHJ:   '/screener?sector=Health%20Care&autorun=true',
  }
  const currentScreenerHref = screenerHref[code]

  return (
    <div className="min-h-screen bg-slate-900 text-slate-100">
      {/* Hero */}
      <div className="bg-gradient-to-br from-slate-800 via-slate-800 to-slate-900 border-b border-slate-700">
        <div className="max-w-7xl mx-auto px-6 py-6">
          <Link href="/indices" className="inline-flex items-center gap-1.5 text-slate-400 hover:text-white text-sm mb-4 transition-colors">
            <ArrowLeft className="w-4 h-4" /> Back to Indices
          </Link>

          <div className="flex items-start justify-between gap-4 flex-wrap">
            <div>
              <div className="flex items-center gap-3 mb-2 flex-wrap">
                <span className="text-2xl font-bold tracking-tight text-white">{code}</span>
                <span className="text-lg text-slate-300">{data.display_name}</span>
                {data.rebalance_freq && (
                  <span className="text-xs px-2 py-0.5 bg-slate-700 rounded-full text-slate-300">
                    {data.rebalance_freq} rebalance
                  </span>
                )}
              </div>

              {/* Without this the price header simply vanishes under
                  suppression, which reads as a loading failure rather than a
                  deliberate withholding. Visible text, no tooltip: a title=
                  attribute is unreachable by keyboard and absent on touch. */}
              {p?.data_status === 'series_provenance_unverified' && (
                <div className="mt-3 rounded-lg border border-amber-700/60 bg-amber-900/25 px-4 py-3">
                  <p className="text-sm font-semibold text-amber-300">Figures unavailable</p>
                  <p className="text-xs text-amber-200/90 mt-1 leading-relaxed">
                    This series&apos; source could not be verified, so its price and
                    return figures are withheld. Stored values are not valid for
                    this index and are not shown.
                  </p>
                </div>
              )}

              {p?.data_status === 'delayed' && (
                <div className="mt-3 rounded-lg border border-slate-600/60 bg-slate-800/50 px-4 py-2.5">
                  <p className="text-xs text-slate-300">
                    Last close {p.price_date}
                    {p.sessions_behind ? ` — ${p.sessions_behind} trading session${p.sessions_behind > 1 ? 's' : ''} behind the expected session.` : '.'}
                    {' '}Figures are shown as published.
                  </p>
                </div>
              )}

              {p?.data_status === 'stale' && (
                <div className="mt-3 rounded-lg border border-orange-700/60 bg-orange-900/25 px-4 py-3">
                  <p className="text-sm font-semibold text-orange-300">
                    Not updating{p.sessions_behind ? ` — ${p.sessions_behind} trading sessions behind` : ''}
                  </p>
                  <p className="text-xs text-orange-200/90 mt-1 leading-relaxed">
                    The last recorded close was {p.price_date} and is shown as history.
                    Returns and the 52-week range are withheld, because they describe
                    a period ending today and were last computed on that date.
                  </p>
                </div>
              )}

              {p?.close_price && (
                <div className="flex items-center gap-4 mt-2 flex-wrap">
                  <span className="text-3xl font-bold text-white">{fmtNum(p.close_price, 2)}</span>
                  <ReturnBadge value={p.return_1d} />
                  {p.price_date && (
                    <span className="text-xs text-slate-400">
                      as of {new Date(p.price_date).toLocaleDateString('en-AU', { day: 'numeric', month: 'short', year: 'numeric' })}
                    </span>
                  )}
                </div>
              )}

              {data.market_coverage && (
                <p className="text-sm text-slate-400 mt-2">{data.market_coverage}</p>
              )}

              {currentScreenerHref && (
                <Link
                  href={currentScreenerHref}
                  className="inline-flex items-center gap-1.5 mt-3 text-sm text-blue-400 hover:text-blue-300 transition-colors font-medium"
                >
                  <ExternalLink className="w-4 h-4" />
                  View in Screener
                </Link>
              )}
            </div>

            <div className="flex items-center gap-2 flex-wrap">
              {data.constituents.length > 0 && (
                <button
                  onClick={() => exportDetailCSV(data.constituents, code)}
                  className="flex items-center gap-1.5 px-3 py-1.5 text-sm bg-slate-700 hover:bg-slate-600 rounded-lg transition-colors"
                  title="Export constituents as CSV"
                >
                  <Download className="w-4 h-4" />
                  Export CSV
                </button>
              )}
              <Link
                href={`/alerts?index=${encodeURIComponent(code)}`}
                className="flex items-center gap-1.5 px-3 py-1.5 text-sm bg-slate-700 hover:bg-amber-600 rounded-lg transition-colors"
                title="Create a price alert"
              >
                <Bell className="w-4 h-4" />
                Alert
              </Link>
              <Link
                href={`/watchlist?add_index=${encodeURIComponent(code)}`}
                className="flex items-center gap-1.5 px-3 py-1.5 text-sm bg-slate-700 hover:bg-blue-600 rounded-lg transition-colors"
                title="Add to watchlist"
              >
                <Bookmark className="w-4 h-4" />
                Watchlist
              </Link>
              <button
                onClick={refresh}
                disabled={refreshing}
                className="flex items-center gap-1.5 px-3 py-1.5 text-sm bg-slate-700 hover:bg-slate-600 rounded-lg transition-colors disabled:opacity-50"
              >
                <RefreshCw className={cn('w-4 h-4', refreshing && 'animate-spin')} />
                Refresh
              </button>
            </div>
          </div>
        </div>
      </div>

      <div className="max-w-7xl mx-auto px-6 py-6 space-y-6">
        {/* Performance cards — 1D / 1W / 1M / 3M / 6M / 1Y / YTD */}
        {p && (
          <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-7 gap-3">
            {[
              { label: '1 Day',   value: fmtPct(p.return_1d),  color: retColor(p.return_1d) },
              { label: '1 Week',  value: fmtPct(p.return_1w),  color: retColor(p.return_1w) },
              { label: '1 Month', value: fmtPct(p.return_1m),  color: retColor(p.return_1m) },
              { label: '3 Month', value: fmtPct(p.return_3m),  color: retColor(p.return_3m) },
              { label: '6 Month', value: fmtPct(p.return_6m),  color: retColor(p.return_6m) },
              { label: '1 Year',  value: fmtPct(p.return_1y),  color: retColor(p.return_1y) },
              { label: 'YTD',     value: fmtPct(p.return_ytd), color: retColor(p.return_ytd) },
            ].map(({ label, value, color }) => (
              <div key={label} className="bg-slate-800 border border-slate-700 rounded-xl p-3 text-center">
                <p className="text-[10px] text-slate-500 mb-1 uppercase tracking-wide">{label}</p>
                <p className={cn('text-sm font-bold', color)}>{value}</p>
              </div>
            ))}
          </div>
        )}

        {/* Stats row */}
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
          <StatCard label="Constituents"    value={String(data.constituent_count)} />
          <StatCard label="Total Market Cap" value={formatMarketCap(data.total_market_cap_aud)} />
          {p?.high_52w && <StatCard label="52W High" value={fmtNum(p.high_52w, 2)} />}
          {p?.low_52w  && <StatCard label="52W Low"  value={fmtNum(p.low_52w,  2)} />}
        </div>

        {/* About + ETF */}
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div className="lg:col-span-2">
            <SectionCard title="About this Index">
              {data.description && (
                <p className="text-sm text-slate-300 leading-relaxed mb-4">{data.description}</p>
              )}
              {data.eligibility && (
                <div className="bg-blue-900/20 border border-blue-800/40 rounded-lg p-3 mb-4">
                  <p className="text-xs font-semibold text-blue-400 mb-1">Eligibility Criteria</p>
                  <p className="text-xs text-blue-300 leading-relaxed">{data.eligibility}</p>
                </div>
              )}
              {data.methodology && (
                <div className="bg-slate-700/40 border border-slate-600/40 rounded-lg p-3">
                  <p className="text-xs font-semibold text-slate-400 mb-1">Methodology</p>
                  <p className="text-xs text-slate-300 leading-relaxed">{data.methodology}</p>
                </div>
              )}
            </SectionCard>
          </div>

          {data.primary_etf?.asx_code && (
            <SectionCard title="Primary Tracking ETF">
              <div className="text-center space-y-3">
                <Link href={`/funds/${data.primary_etf.asx_code}`} className="inline-block text-2xl font-bold text-blue-400 hover:text-blue-300 transition-colors">
                  {data.primary_etf.asx_code}
                </Link>
                <p className="text-sm text-slate-300">{data.primary_etf.name}</p>
                {data.primary_etf.mer_pct != null && (
                  <div className="bg-slate-700/50 rounded-lg p-3">
                    <p className="text-xs text-slate-400">Management Expense Ratio</p>
                    <p className="text-xl font-bold text-slate-100">{(data.primary_etf.mer_pct * 100).toFixed(2)}% p.a.</p>
                  </div>
                )}
                <Link href={`/funds/${data.primary_etf.asx_code}`} className="flex items-center justify-center gap-1.5 text-sm text-blue-400 hover:text-blue-300 transition-colors">
                  View ETF Details <ExternalLink className="w-3.5 h-3.5" />
                </Link>
              </div>
            </SectionCard>
          )}
        </div>

        {/* Historical chart */}
        <PerformanceChart code={code} unavailable={p?.data_status === 'series_provenance_unverified'}
          stale={p?.data_status === 'stale'} />

        {/* Compare */}
        <CompareChart currentCode={code} />

        {/* Sector breakdown */}
        {data.sector_breakdown.length > 0 && <SectorBreakdown data={data.sector_breakdown} />}

        {/* Gainers / Losers */}
        {data.constituents.length > 0 && <GainersLosers constituents={data.constituents} />}

        {/* Constituents table */}
        {data.constituents.length > 0 && <ConstituentsTable constituents={data.constituents} code={code} />}

        {/* Footer note */}
        <div className="flex items-start gap-2 text-xs text-slate-600 pb-4">
          <p>
            Index data is updated from the latest available market data. Returns are price returns and do not include dividends.
            S&P/ASX indices are rebalanced quarterly. Past performance is not indicative of future results.
          </p>
        </div>
      </div>
    </div>
  )
}
