'use client'
import { useState, useCallback, useEffect, useRef, useMemo } from 'react'
import { useSearchParams } from 'next/navigation'
import {
  runScreener, getScreenerFields, getScreenerPresets, exportScreener,
  exportNlScreener,
  nlScreener, queryScreener, getQueryFields, exportQueryScreener,
  type ScreenerFilter, type ScreenerRow, type ScreenerFieldMeta,
  type ScreenerPreset, type NLScreenerResponse, type QueryFieldRef,
  type UnevaluableCriterion,
  type OrderingExclusion,
} from '@/lib/api'
import {
  formatPrice, formatVolume, formatMarketCap,
  formatRatio, formatRatioChange, formatPctRaw, cn, SECTOR_COLORS, SECTORS,
} from '@/lib/utils'
import {
  Plus, Trash2, Play, ChevronUp, ChevronDown, RefreshCw,
  ChevronLeft, ChevronRight, SlidersHorizontal, Zap, X, Download,
  Sparkles, Search, Lock, Bookmark, Globe, Eye, EyeOff, Pencil,
  Code2, AlertCircle, FileText, Info,
} from 'lucide-react'
import Link from 'next/link'
import WatchlistButton from '@/components/WatchlistButton'
import { HelpDrawer } from '@/components/HelpDrawer'
import { SCREENER_SECTIONS } from '@/lib/helpContent'
import { useAuth } from '@/lib/auth'
import {
  saveScreen, getMyScreens, updateScreen, deleteScreen,
  getCommunityScreens, incrementScreenUse,
  type SavedScreen,
} from '@/lib/api'
import BrowseSectors from '@/app/screener/components/BrowseSectors'
import { SCREENER_FIELDS_CLAIM } from '@/lib/claims'
import { MetricValue } from '@/components/MetricValue'
import type { GovernedColumns } from '@/lib/metric-states'

// ── Column definitions ────────────────────────────────────────────────────────

interface ColDef {
  key:     keyof ScreenerRow | '_badge'
  label:   string
  sortKey?: string          // key used for ORDER BY (must be in SORTABLE_COLS)
  default: boolean
  always?: boolean
  align?:  'left' | 'right'
  render:  (r: ScreenerRow) => React.ReactNode
}


// ── Multibagger potential presentation ───────────────────────────────────────
// The score measures characteristics associated with long-term compounders. It
// is NOT a prediction of returns, and the wording here is deliberate: sorting is
// labelled by the score, never "best multibaggers".
const MB_TOOLTIP =
  'Measures characteristics associated with potential long-term compounders, using ' +
  'growth, capital efficiency, earnings stability, margin expansion, shareholder ' +
  'dilution, momentum and an ownership-alignment proxy. It is a screening score, ' +
  'not a prediction of future returns.'

const MB_BANDS: { min: number; label: string; cls: string }[] = [
  { min: 85, label: 'Exceptional',   cls: 'text-emerald-700' },
  { min: 75, label: 'Strong',        cls: 'text-green-600'   },
  { min: 65, label: 'Above Average', cls: 'text-lime-600'    },
  { min: 50, label: 'Moderate',      cls: 'text-amber-600'   },
  { min: 35, label: 'Weak',          cls: 'text-orange-500'  },
  { min: 0,  label: 'Very Weak',     cls: 'text-red-500'     },
]

function mbBand(score: number) {
  return MB_BANDS.find(b => score >= b.min) ?? MB_BANDS[MB_BANDS.length - 1]
}

const ALL_COLUMNS: ColDef[] = [
  // Always visible
  {
    key: 'asx_code', label: 'Code', sortKey: 'asx_code',
    always: true, default: true, align: 'left',
    render: r => (
      <div className="flex items-center gap-1.5">
        <WatchlistButton code={r.asx_code} size="sm" />
        <Link href={`/company/${r.asx_code}`}
          className="font-mono font-bold text-blue-600 hover:text-blue-800 hover:underline">
          {r.asx_code}
        </Link>
      </div>
    ),
  },
  {
    key: 'company_name', label: 'Company',
    always: true, default: true, align: 'left',
    render: r => <span className="text-gray-800 max-w-[160px] truncate block">{r.company_name}</span>,
  },
  // Default columns
  {
    key: 'sector', label: 'Sector',
    default: true, align: 'left',
    render: r => r.sector
      ? <span className={cn('text-xs px-2 py-0.5 rounded-full font-medium whitespace-nowrap',
          SECTOR_COLORS[r.sector] || SECTOR_COLORS['Other'])}>{r.sector}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'price', label: 'Price', sortKey: 'price',
    default: true, align: 'right',
    render: r => <span className="font-medium text-gray-900">{formatPrice(r.price)}</span>,
  },
  {
    key: 'market_cap', label: 'Mkt Cap', sortKey: 'market_cap',
    default: true, align: 'right',
    render: r => <span className="text-gray-700">{formatMarketCap(r.market_cap)}</span>,
  },
  {
    key: 'pe_ratio', label: 'P/E', sortKey: 'pe_ratio',
    default: true, align: 'right',
    render: r => r.pe_ratio != null
      ? <span className="text-gray-700">{r.pe_ratio.toFixed(1)}x</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'roe', label: 'ROE %', sortKey: 'roe',
    default: true, align: 'right',
    render: r => r.roe != null
      ? <span className={r.roe >= 0.15 ? 'text-green-600 font-medium' : 'text-gray-700'}>
          {formatRatio(r.roe)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'dividend_yield', label: 'Div Yield', sortKey: 'dividend_yield',
    default: true, align: 'right',
    render: r => r.dividend_yield != null
      ? <span className="text-gray-700">{formatRatio(r.dividend_yield)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'grossed_up_yield', label: 'Grossed-Up', sortKey: 'grossed_up_yield',
    default: true, align: 'right',
    render: r => r.grossed_up_yield != null
      ? <span className={r.grossed_up_yield >= 0.06 ? 'text-green-600 font-medium' : 'text-gray-700'}>
          {formatRatio(r.grossed_up_yield)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'franking_pct', label: 'Franking', sortKey: 'franking_pct',
    default: true, align: 'right',
    render: r => r.franking_pct != null
      ? <span className={cn('text-xs font-medium px-1.5 py-0.5 rounded',
          r.franking_pct === 100 ? 'bg-green-100 text-green-700' :
          r.franking_pct > 0    ? 'bg-yellow-100 text-yellow-700' :
                                   'bg-gray-100 text-gray-500')}>
          {formatPctRaw(r.franking_pct, 0)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'piotroski_f_score', label: 'F-Score', sortKey: 'piotroski_f_score',
    default: true, align: 'right',
    render: r => r.piotroski_f_score != null
      ? <span className={cn('text-xs font-bold px-1.5 py-0.5 rounded',
          r.piotroski_f_score >= 7 ? 'bg-green-100 text-green-700' :
          r.piotroski_f_score >= 4 ? 'bg-yellow-100 text-yellow-700' :
                                      'bg-red-100 text-red-700')}>
          {r.piotroski_f_score}/9
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_1y', label: '1Y Return', sortKey: 'return_1y',
    default: true, align: 'right',
    render: r => r.return_1y != null
      ? <span className={r.return_1y >= 0 ? 'text-green-600 font-medium' : 'text-red-600 font-medium'}>
          {formatRatioChange(r.return_1y)}
        </span>
      : <span className="text-gray-300">—</span>,
  },

  // Optional columns
  {
    key: 'forward_pe', label: 'Fwd P/E', sortKey: 'forward_pe',
    default: false, align: 'right',
    render: r => r.forward_pe != null
      ? <span className="text-gray-700">{r.forward_pe.toFixed(1)}x</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'price_to_book', label: 'P/B', sortKey: 'price_to_book',
    default: false, align: 'right',
    render: r => r.price_to_book != null
      ? <span className="text-gray-700">{r.price_to_book.toFixed(2)}x</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'ev_to_ebitda', label: 'EV/EBITDA', sortKey: 'ev_to_ebitda',
    default: false, align: 'right',
    render: r => r.ev_to_ebitda != null
      ? <span className="text-gray-700">{r.ev_to_ebitda.toFixed(1)}x</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'net_margin', label: 'Net Margin', sortKey: 'net_margin',
    default: false, align: 'right',
    render: r => r.net_margin != null
      ? <span className={r.net_margin >= 0 ? 'text-gray-700' : 'text-red-500'}>
          {formatRatio(r.net_margin)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'ebitda_margin', label: 'EBITDA Mgn', sortKey: 'ebitda_margin',
    default: false, align: 'right',
    render: r => r.ebitda_margin != null
      ? <span className="text-gray-700">{formatRatio(r.ebitda_margin)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'gross_margin', label: 'Gross Mgn', sortKey: 'gross_margin',
    default: false, align: 'right',
    render: r => r.gross_margin != null
      ? <span className="text-gray-700">{formatRatio(r.gross_margin)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'revenue_growth_1y', label: 'Rev Growth 1Y', sortKey: 'revenue_growth_1y',
    default: false, align: 'right',
    render: r => r.revenue_growth_1y != null
      ? <span className={r.revenue_growth_1y >= 0 ? 'text-green-600' : 'text-red-500'}>
          {formatRatioChange(r.revenue_growth_1y)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'revenue_growth_hoh', label: 'Rev HoH ★', sortKey: 'revenue_growth_hoh',
    default: false, align: 'right',
    render: r => r.revenue_growth_hoh != null
      ? <span className={r.revenue_growth_hoh >= 0 ? 'text-green-600 font-medium' : 'text-red-500'}>
          {formatRatioChange(r.revenue_growth_hoh)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'eps_growth_hoh', label: 'EPS HoH ★', sortKey: 'eps_growth_hoh',
    default: false, align: 'right',
    render: r => r.eps_growth_hoh != null
      ? <span className={r.eps_growth_hoh >= 0 ? 'text-green-600 font-medium' : 'text-red-500'}>
          {formatRatioChange(r.eps_growth_hoh)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'debt_to_equity', label: 'D/E', sortKey: 'debt_to_equity',
    default: false, align: 'right',
    render: r => r.debt_to_equity != null
      ? <span className={r.debt_to_equity > 2 ? 'text-red-500' : 'text-gray-700'}>
          {r.debt_to_equity.toFixed(2)}x
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'current_ratio', label: 'Curr Ratio', sortKey: 'current_ratio',
    default: false, align: 'right',
    render: r => r.current_ratio != null
      ? <span className={r.current_ratio >= 1.5 ? 'text-green-600' : r.current_ratio < 1 ? 'text-red-500' : 'text-gray-700'}>
          {r.current_ratio.toFixed(2)}x
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'altman_z_score', label: 'Altman Z', sortKey: 'altman_z_score',
    default: false, align: 'right',
    render: r => r.altman_z_score != null
      ? <span className={r.altman_z_score >= 2.99 ? 'text-green-600' : r.altman_z_score < 1.81 ? 'text-red-500' : 'text-yellow-600'}>
          {r.altman_z_score.toFixed(2)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'rsi_14', label: 'RSI 14', sortKey: 'rsi_14',
    default: false, align: 'right',
    render: r => r.rsi_14 != null
      ? <span className={r.rsi_14 >= 70 ? 'text-red-500' : r.rsi_14 <= 30 ? 'text-green-600' : 'text-gray-700'}>
          {r.rsi_14.toFixed(1)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_ytd', label: 'YTD Return', sortKey: 'return_ytd',
    default: false, align: 'right',
    render: r => r.return_ytd != null
      ? <span className={r.return_ytd >= 0 ? 'text-green-600' : 'text-red-600'}>
          {formatRatioChange(r.return_ytd)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_3m', label: '3M Return', sortKey: 'return_3m',
    default: false, align: 'right',
    render: r => r.return_3m != null
      ? <span className={r.return_3m >= 0 ? 'text-green-600' : 'text-red-600'}>
          {formatRatioChange(r.return_3m)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'short_pct', label: 'Short %', sortKey: 'short_pct',
    default: false, align: 'right',
    render: r => r.short_pct != null
      ? <span className={r.short_pct >= 5 ? 'text-red-500' : 'text-gray-700'}>
          {formatPctRaw(r.short_pct)}
        </span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'volume', label: 'Volume', sortKey: 'volume',
    default: false, align: 'right',
    render: r => <span className="text-gray-600">{formatVolume(r.volume)}</span>,
  },

  // ── Additional Returns ────────────────────────────────────────────────────
  {
    key: 'return_1w', label: '1W Return', sortKey: 'return_1w',
    default: false, align: 'right',
    render: r => r.return_1w != null
      ? <span className={r.return_1w >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_1w)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_6m', label: '6M Return', sortKey: 'return_6m',
    default: false, align: 'right',
    render: r => r.return_6m != null
      ? <span className={r.return_6m >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_6m)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_2y', label: '2Y Return', sortKey: 'return_2y',
    default: false, align: 'right',
    render: r => r.return_2y != null
      ? <span className={r.return_2y >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_2y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_3y', label: '3Y Return', sortKey: 'return_3y',
    default: false, align: 'right',
    render: r => r.return_3y != null
      ? <span className={r.return_3y >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_3y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_4y', label: '4Y Return', sortKey: 'return_4y',
    default: false, align: 'right',
    render: r => r.return_4y != null
      ? <span className={r.return_4y >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_4y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_5y', label: '5Y Return', sortKey: 'return_5y',
    default: false, align: 'right',
    render: r => r.return_5y != null
      ? <span className={r.return_5y >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_5y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_6y', label: '6Y Return', sortKey: 'return_6y',
    default: false, align: 'right',
    render: r => r.return_6y != null
      ? <span className={r.return_6y >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_6y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_7y', label: '7Y Return', sortKey: 'return_7y',
    default: false, align: 'right',
    render: r => r.return_7y != null
      ? <span className={r.return_7y >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_7y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_8y', label: '8Y Return', sortKey: 'return_8y',
    default: false, align: 'right',
    render: r => r.return_8y != null
      ? <span className={r.return_8y >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_8y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_9y', label: '9Y Return', sortKey: 'return_9y',
    default: false, align: 'right',
    render: r => r.return_9y != null
      ? <span className={r.return_9y >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_9y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'return_10y', label: '10Y Return', sortKey: 'return_10y',
    default: false, align: 'right',
    render: r => r.return_10y != null
      ? <span className={r.return_10y >= 0 ? 'text-green-600' : 'text-red-600'}>{formatRatioChange(r.return_10y)}</span>
      : <span className="text-gray-300">—</span>,
  },

  // ── Profitability & Quality ───────────────────────────────────────────────
  {
    key: 'roa', label: 'ROA %', sortKey: 'roa',
    default: false, align: 'right',
    render: r => r.roa != null
      ? <span className={r.roa >= 0 ? 'text-gray-700' : 'text-red-500'}>{formatRatio(r.roa)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'roce', label: 'ROCE %', sortKey: 'roce',
    default: false, align: 'right',
    render: r => r.roce != null
      ? <span className={r.roce >= 0.15 ? 'text-green-600' : r.roce < 0 ? 'text-red-500' : 'text-gray-700'}>{formatRatio(r.roce)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'roic', label: 'ROIC %', sortKey: 'roic',
    default: false, align: 'right',
    render: r => r.roic != null
      ? <span className={r.roic >= 0.15 ? 'text-green-600' : r.roic < 0 ? 'text-red-500' : 'text-gray-700'}>{formatRatio(r.roic)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'operating_margin', label: 'Op Margin', sortKey: 'operating_margin',
    default: false, align: 'right',
    render: r => r.operating_margin != null
      ? <span className={r.operating_margin >= 0 ? 'text-gray-700' : 'text-red-500'}>{formatRatio(r.operating_margin)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'eps_fy0', label: 'EPS', sortKey: 'eps_fy0',
    default: false, align: 'right',
    render: r => r.eps_fy0 != null
      ? <span className={r.eps_fy0 >= 0 ? 'text-gray-700' : 'text-red-500'}>${r.eps_fy0.toFixed(3)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'avg_roe_3y', label: 'Avg ROE 3Y', sortKey: 'avg_roe_3y',
    default: false, align: 'right',
    render: r => r.avg_roe_3y != null
      ? <span className={r.avg_roe_3y >= 0.15 ? 'text-green-600' : 'text-gray-700'}>{formatRatio(r.avg_roe_3y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'avg_roce_3y', label: 'Avg ROCE 3Y', sortKey: 'avg_roce_3y',
    default: false, align: 'right',
    render: r => r.avg_roce_3y != null
      ? <span className={r.avg_roce_3y >= 0.15 ? 'text-green-600' : 'text-gray-700'}>{formatRatio(r.avg_roce_3y)}</span>
      : <span className="text-gray-300">—</span>,
  },

  // ── Growth ────────────────────────────────────────────────────────────────
  {
    key: 'earnings_growth_1y', label: 'Profit Gr 1Y', sortKey: 'earnings_growth_1y',
    default: false, align: 'right',
    render: r => r.earnings_growth_1y != null
      ? <span className={r.earnings_growth_1y >= 0 ? 'text-green-600' : 'text-red-500'}>{formatRatioChange(r.earnings_growth_1y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'eps_growth_1y', label: 'EPS Gr 1Y', sortKey: 'eps_growth_1y',
    default: false, align: 'right',
    render: r => r.eps_growth_1y != null
      ? <span className={r.eps_growth_1y >= 0 ? 'text-green-600' : 'text-red-500'}>{formatRatioChange(r.eps_growth_1y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'revenue_growth_3y_cagr', label: 'Rev CAGR 3Y', sortKey: 'revenue_growth_3y_cagr',
    default: false, align: 'right',
    render: r => r.revenue_growth_3y_cagr != null
      ? <span className={r.revenue_growth_3y_cagr >= 0 ? 'text-green-600' : 'text-red-500'}>{formatRatioChange(r.revenue_growth_3y_cagr)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'revenue_cagr_5y', label: 'Rev CAGR 5Y', sortKey: 'revenue_cagr_5y',
    default: false, align: 'right',
    render: r => r.revenue_cagr_5y != null
      ? <span className={r.revenue_cagr_5y >= 0 ? 'text-green-600' : 'text-red-500'}>{formatRatioChange(r.revenue_cagr_5y)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'eps_growth_3y_cagr', label: 'EPS CAGR 3Y', sortKey: 'eps_growth_3y_cagr',
    default: false, align: 'right',
    render: r => r.eps_growth_3y_cagr != null
      ? <span className={r.eps_growth_3y_cagr >= 0 ? 'text-green-600' : 'text-red-500'}>{formatRatioChange(r.eps_growth_3y_cagr)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'eps_cagr_5y', label: 'EPS CAGR 5Y', sortKey: 'eps_cagr_5y',
    default: false, align: 'right',
    render: r => r.eps_cagr_5y != null
      ? <span className={r.eps_cagr_5y >= 0 ? 'text-green-600' : 'text-red-500'}>{formatRatioChange(r.eps_cagr_5y)}</span>
      : <span className="text-gray-300">—</span>,
  },

  // ── Technicals ────────────────────────────────────────────────────────────
  {
    key: 'beta_1y', label: 'Beta', sortKey: 'beta_1y',
    default: false, align: 'right',
    render: r => r.beta_1y != null
      ? <span className="text-gray-700">{r.beta_1y.toFixed(2)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'volatility_20d', label: 'Vol 20D', sortKey: 'volatility_20d',
    default: false, align: 'right',
    render: r => r.volatility_20d != null
      ? <span className="text-gray-700">{formatRatio(r.volatility_20d)}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'sma_200', label: '200D MA', sortKey: 'sma_200',
    default: false, align: 'right',
    render: r => r.sma_200 != null
      ? <span className="text-gray-700">${r.sma_200 < 1 ? r.sma_200.toFixed(3) : r.sma_200.toFixed(2)}</span>
      : <span className="text-gray-300">—</span>,
  },

  // ── Factor Scores (percentile 0–100) ─────────────────────────────────────
  {
    key: 'multibagger_potential_score', label: 'MB Potential',
    sortKey: 'multibagger_potential_score',
    default: false, align: 'right',
    render: r => {
      const v = r.multibagger_potential_score
      // Null is not zero. A stock with no history must never look like one that
      // scored badly, so it says so rather than showing a number or a dash.
      if (v == null) {
        return (
          <span className="text-[11px] text-gray-400 italic"
                title={`Insufficient data to score. ${MB_TOOLTIP}`}>
            Insufficient data
          </span>
        )
      }
      const band = mbBand(v)
      const coverage = r.mb_valid_weight_pct != null
        ? `\n\nData coverage: ${r.mb_valid_weight_pct.toFixed(1)}%` : ''
      const version = r.multibagger_version ? `\nVersion: ${r.multibagger_version}` : ''
      return (
        <span className="inline-flex flex-col items-end leading-tight"
              title={`${MB_TOOLTIP}${coverage}${version}`}>
          <span className={cn('font-semibold', band.cls)}>{v.toFixed(1)}</span>
          <span className="text-[10px] text-gray-400">{band.label}</span>
        </span>
      )
    },
  },
  {
    key: 'composite_score', label: 'Score', sortKey: 'composite_score',
    default: true, align: 'right',
    render: r => r.composite_score != null
      ? <span className={r.composite_score >= 70 ? 'text-green-600 font-semibold' : r.composite_score < 40 ? 'text-red-500' : 'text-gray-700'}>{r.composite_score}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'value_score', label: 'Value Sc.', sortKey: 'value_score',
    default: false, align: 'right',
    render: r => r.value_score != null
      ? <span className={r.value_score >= 70 ? 'text-green-600' : r.value_score < 40 ? 'text-red-500' : 'text-gray-700'}>{r.value_score}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'quality_score', label: 'Quality Sc.', sortKey: 'quality_score',
    default: false, align: 'right',
    render: r => r.quality_score != null
      ? <span className={r.quality_score >= 70 ? 'text-green-600' : r.quality_score < 40 ? 'text-red-500' : 'text-gray-700'}>{r.quality_score}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'growth_score', label: 'Growth Sc.', sortKey: 'growth_score',
    default: false, align: 'right',
    render: r => r.growth_score != null
      ? <span className={r.growth_score >= 70 ? 'text-green-600' : r.growth_score < 40 ? 'text-red-500' : 'text-gray-700'}>{r.growth_score}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'momentum_score', label: 'Momentum Sc.', sortKey: 'momentum_score',
    default: false, align: 'right',
    render: r => r.momentum_score != null
      ? <span className={r.momentum_score >= 70 ? 'text-green-600' : r.momentum_score < 40 ? 'text-red-500' : 'text-gray-700'}>{r.momentum_score}</span>
      : <span className="text-gray-300">—</span>,
  },
  {
    key: 'income_score', label: 'Income Sc.', sortKey: 'income_score',
    default: false, align: 'right',
    render: r => r.income_score != null
      ? <span className={r.income_score >= 70 ? 'text-green-600' : r.income_score < 40 ? 'text-red-500' : 'text-gray-700'}>{r.income_score}</span>
      : <span className="text-gray-300">—</span>,
  },
]

// ── Market Cap tier quick-filter ──────────────────────────────────────────────
// Values are in AUD millions (market_cap field has scale=1_000_000 in the backend)

type CapTierKey = 'all' | 'mega' | 'large' | 'mid' | 'small' | 'micro' | 'nano'

const CAP_TIER_LABELS: Record<CapTierKey, string> = {
  all:   'All',
  mega:  'Mega ≥$50B',
  large: 'Large $10B–$50B',
  mid:   'Mid $2B–$10B',
  small: 'Small $300M–$2B',
  micro: 'Micro $50M–$300M',
  nano:  'Nano <$50M',
}

// gte / lt values in AUD millions (backend multiplies by 1_000_000)
const CAP_TIER_RANGES: Record<CapTierKey, { gte?: number; lt?: number }> = {
  all:   {},
  mega:  { gte: 50_000 },
  large: { gte: 10_000, lt: 50_000 },
  mid:   { gte: 2_000,  lt: 10_000 },
  small: { gte: 300,    lt: 2_000 },
  micro: { gte: 50,     lt: 300 },
  nano:  { lt: 50 },
}

// ── Filter row types ──────────────────────────────────────────────────────────

import { OPERATORS, operatorFor as resolveOperator } from '@/lib/screener-operators'

interface FilterRow { id: number; field: string; operator: string; value: string }

let nextId = 1

// Operators by field type

// ── Column picker popover ─────────────────────────────────────────────────────

const COLUMN_GROUPS: Record<string, string> = {
  // Identity / Price
  sector: 'General', price: 'General', market_cap: 'General', volume: 'General',
  // Valuation
  pe_ratio: 'Valuation', forward_pe: 'Valuation', price_to_book: 'Valuation',
  ev_to_ebitda: 'Valuation', peg_ratio: 'Valuation', price_to_fcf: 'Valuation',
  // Dividends
  dividend_yield: 'Dividends', grossed_up_yield: 'Dividends', franking_pct: 'Dividends',
  dps_ttm: 'Dividends', payout_ratio: 'Dividends', dividend_cagr_3y: 'Dividends',
  // Margins
  net_margin: 'Margins', ebitda_margin: 'Margins', gross_margin: 'Margins',
  operating_margin: 'Margins',
  // Profitability
  roe: 'Profitability', roa: 'Profitability', roce: 'Profitability', roic: 'Profitability',
  eps_fy0: 'Profitability', avg_roe_3y: 'Profitability', avg_roce_3y: 'Profitability',
  // Growth
  revenue_growth_1y: 'Growth', revenue_growth_hoh: 'Growth', eps_growth_hoh: 'Growth',
  earnings_growth_1y: 'Growth', eps_growth_1y: 'Growth',
  revenue_growth_3y_cagr: 'Growth', revenue_cagr_5y: 'Growth',
  eps_growth_3y_cagr: 'Growth', eps_cagr_5y: 'Growth',
  // Balance Sheet
  debt_to_equity: 'Balance Sheet', current_ratio: 'Balance Sheet',
  // Returns
  return_ytd: 'Returns', return_1w: 'Returns', return_3m: 'Returns', return_6m: 'Returns',
  return_1y: 'Returns', return_2y: 'Returns', return_3y: 'Returns', return_4y: 'Returns',
  return_5y: 'Returns', return_6y: 'Returns', return_7y: 'Returns', return_8y: 'Returns',
  return_9y: 'Returns', return_10y: 'Returns',
  // Quality
  piotroski_f_score: 'Quality', altman_z_score: 'Quality', short_pct: 'Sentiment',
  // Technical
  rsi_14: 'Technical', beta_1y: 'Technical', volatility_20d: 'Technical', sma_200: 'Technical',
  // Factor Scores
  multibagger_potential_score: 'Factor Scores',
  composite_score: 'Factor Scores', value_score: 'Factor Scores', quality_score: 'Factor Scores',
  growth_score: 'Factor Scores', momentum_score: 'Factor Scores', income_score: 'Factor Scores',
}

const COL_GROUP_ORDER = [
  'General', 'Valuation', 'Dividends', 'Margins', 'Profitability',
  'Growth', 'Balance Sheet', 'Returns', 'Quality', 'Sentiment',
  'Technical', 'Factor Scores',
]

function ColumnPicker({
  visibleKeys, onChange,
}: { visibleKeys: Set<string>; onChange: (keys: Set<string>) => void }) {
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const ref = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [])

  const optional = ALL_COLUMNS.filter(c => !c.always)
  const q = search.trim().toLowerCase()
  const filtered = q ? optional.filter(c => c.label.toLowerCase().includes(q)) : optional

  const toggle = (key: string) => {
    const next = new Set(visibleKeys)
    if (next.has(key)) next.delete(key)
    else next.add(key)
    onChange(next)
  }

  const grouped: Record<string, ColDef[]> = {}
  for (const col of filtered) {
    const g = COLUMN_GROUPS[col.key as string] || 'Other'
    if (!grouped[g]) grouped[g] = []
    grouped[g].push(col)
  }

  return (
    <div className="relative" ref={ref}>
      <button onClick={() => { setOpen(o => !o); setSearch('') }}
        className="flex items-center gap-1.5 px-3 py-1.5 text-sm border border-gray-300 rounded-lg
                   bg-white hover:bg-gray-50 text-gray-700 font-medium">
        <SlidersHorizontal className="w-4 h-4" /> Columns
      </button>
      {open && (
        <div className="absolute right-0 top-full mt-1 z-20 bg-white border border-gray-200
                        rounded-xl shadow-lg p-3 w-[520px]">
          <div className="flex items-center justify-between mb-2">
            <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide">
              Toggle Columns
            </p>
            <div className="flex gap-3 text-xs">
              <button onClick={() => onChange(new Set(optional.map(c => c.key as string)))}
                className="text-blue-600 hover:underline">Select all</button>
              <button onClick={() => onChange(new Set(
                ALL_COLUMNS.filter(c => c.default && !c.always).map(c => c.key as string)
              ))} className="text-gray-500 hover:underline">Reset defaults</button>
            </div>
          </div>
          <input
            type="text"
            placeholder="Search columns..."
            value={search}
            onChange={e => setSearch(e.target.value)}
            className="w-full mb-3 px-2.5 py-1.5 text-sm border border-gray-200 rounded-lg
                       focus:outline-none focus:ring-1 focus:ring-blue-500"
          />
          <div className="max-h-[480px] overflow-y-auto space-y-3 pr-1">
            {(q ? Object.keys(grouped) : COL_GROUP_ORDER).filter(g => grouped[g]?.length).map(g => (
              <div key={g}>
                <p className="text-[10px] font-bold text-gray-400 uppercase tracking-widest mb-1 pb-0.5
                              border-b border-gray-100">
                  {g}
                </p>
                <div className="grid grid-cols-2 gap-x-6 gap-y-0.5">
                  {grouped[g].map(col => (
                    <label key={col.key as string}
                      className="flex items-center gap-2 text-sm text-gray-700 cursor-pointer
                                 hover:text-gray-900 py-0.5">
                      <input type="checkbox"
                        checked={visibleKeys.has(col.key as string)}
                        onChange={() => toggle(col.key as string)}
                        className="w-3.5 h-3.5 rounded border-gray-300 text-blue-600 shrink-0" />
                      <span className="truncate">{col.label}</span>
                    </label>
                  ))}
                </div>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}

// ── Preset tier helper ────────────────────────────────────────────────────────
function presetTier(p: ScreenerPreset): 'free' | 'pro' | 'premium' {
  if (p.min_plan === 'premium') return 'premium'
  if (p.premium)                return 'pro'
  return 'free'
}

// ── Main page ─────────────────────────────────────────────────────────────────

const NL_EXAMPLES = [
  'Profitable miners under $1B market cap',
  'High dividend yield with franking credit',
  'REITs with low debt and positive earnings',
  'Momentum stocks near 52-week high',
  'Cheap banks with P/E under 12',
  'Small caps with strong revenue growth',
  'Energy stocks with low P/E and high yield',
  'Healthcare companies with no debt',
]

// ── Query Mode errors ───────────────────────────────────────────────────────
// A typo and an unsupported capability are both 422s and used to share one
// heading. "Parse Error" sent a customer hunting for a mistake in
// `roe > net_margin`, where both field names are valid and the query parsed
// perfectly -- the build simply cannot compare two governed metrics yet. The
// Field Reference hint was wrong in that case for the same reason, so it is
// shown only where a field name could actually be at fault.
//
// Keyed on a code the API sets at the raising site. Matching the message
// prose would break the first time the wording is improved.
interface QueryError { code: string; message: string }

const QUERY_ERROR_PRESENTATION: Record<string,
  { title: string; checkFields: boolean }> = {
  parse_error:              { title: 'Parse Error',   checkFields: true  },
  comparison_unsupported:   { title: 'Not Supported Yet', checkFields: false },
}

const DEFAULT_QUERY_ERROR = { title: 'Query Error', checkFields: false }

/**
 * Normalise whatever a failed screener call carries into {code, message}.
 *
 * `detail` is now an object for Query Mode and AI Query refusals and a bare
 * string everywhere else, including transport failures. Rendering an object
 * as a React child THROWS, so a caller that reaches for `detail` directly
 * turns a handled 422 into a blank page -- which is what AI Query would have
 * done, since it shares these raise sites and displays `detail` as text.
 */
function toQueryError(e: unknown): QueryError {
  const detail = (e as { response?: { data?: { detail?: unknown } } })
    ?.response?.data?.detail
  if (detail && typeof detail === 'object') {
    const d = detail as { code?: string; message?: string }
    if (typeof d.message === 'string') {
      return { code: d.code ?? '', message: d.message }
    }
  }
  if (typeof detail === 'string') return { code: '', message: detail }
  return { code: '', message: (e as Error)?.message || 'Request failed' }
}

export default function ScreenerPage() {
  const { user } = useAuth()
  const userPlan  = user?.plan ?? 'free'
  const isFree    = !['pro', 'premium', 'enterprise_pro', 'enterprise_premium'].includes(userPlan)
  const isPro     = ['pro', 'premium', 'enterprise_pro', 'enterprise_premium'].includes(userPlan)
  const isPremium = ['premium', 'enterprise_premium'].includes(userPlan)
  const isAdmin   = user?.is_admin ?? false
  const searchParams = useSearchParams()

  // null = closed; 'pro' or 'premium' = show relevant upgrade modal
  const [upgradeForTier, setUpgradeForTier] = useState<'pro' | 'premium' | null>(null)

  // Filter state
  const [filters, setFilters] = useState<FilterRow[]>([])

  // API-loaded field metadata (for the filter builder dropdowns)
  const [fieldsByCategory, setFieldsByCategory] =
    useState<Record<string, ScreenerFieldMeta[]>>({})
  const [allFields, setAllFields] = useState<ScreenerFieldMeta[]>([])
  // Column -> canonical metric, from the API. Never reconstructed locally:
  // 8 of the 72 governed metrics spell column and canonical differently.
  const [governed, setGoverned] = useState<GovernedColumns>(null)

  // Presets
  const [presets, setPresets] = useState<ScreenerPreset[]>([])
  const [activePreset, setActivePreset] = useState<string | null>(null)

  // Index auto-run support (?index=ASX200 from Indices page)
  const [pendingIndexParam, setPendingIndexParam] = useState<string | null>(null)

  // Results state
  const [unevaluable, setUnevaluable] = useState<UnevaluableCriterion[]>([])
  // How many members the current sort could actually rank, and who it could
  // not. The API has always sent both; nothing read them, so a screen sorted
  // by a metric nobody can be ranked on looked like a screen that matched
  // nothing.
  const [excluded, setExcluded] = useState<OrderingExclusion | null>(null)
  const [results, setResults]       = useState<ScreenerRow[]>([])
  const [total, setTotal]           = useState(0)
  const [page, setPage]             = useState(1)
  const [totalPages, setTotalPages] = useState(0)
  const [loading, setLoading]       = useState(false)
  const [ran, setRan]               = useState(false)
  const [resultsStale, setResultsStale] = useState(false)
  const [exporting, setExporting]       = useState(false)
  const [nlExporting, setNlExporting]   = useState(false)
  const [isCapped, setIsCapped]     = useState(false)
  const [totalRaw, setTotalRaw]     = useState(0)   // actual unfiltered count (for capped banner)
  const [sortBy, setSortBy]         = useState('market_cap')
  const [sortDir, setSortDir]       = useState<'asc' | 'desc'>('desc')

  // Screener mode
  const [screenerMode, setScreenerMode] = useState<'manual' | 'ai' | 'query'>('manual')

  // Browse Sectors
  const [selectedSector, setSelectedSector] = useState<string | undefined>(undefined)

  // Query Mode state
  const queryTextareaRef                              = useRef<HTMLTextAreaElement>(null)
  const [queryText, setQueryText]                     = useState('')
  const [queryLoading, setQueryLoading]               = useState(false)
  const [queryError, setQueryError]                   = useState<QueryError | null>(null)
  const [upgradeNotice, setUpgradeNotice]             = useState<string | null>(null)
  const [queryFields, setQueryFields]                 = useState<QueryFieldRef[]>([])
  const [queryFieldSearch, setQueryFieldSearch]       = useState('')
  const [queryFieldsLoaded, setQueryFieldsLoaded]     = useState(false)
  const [queryFieldsError, setQueryFieldsError]       = useState(false)
  const [showQuerySaveModal, setShowQuerySaveModal]   = useState(false)
  const [querySaveName, setQuerySaveName]             = useState('')
  const [querySaveDesc, setQuerySaveDesc]             = useState('')
  const [querySaving, setQuerySaving]                 = useState(false)
  const [queryPublic, setQueryPublic]                 = useState(false)
  const [showQueryMyScreens, setShowQueryMyScreens]   = useState(false)

  // NL screener state
  const [nlQuery, setNlQuery]               = useState('')
  const [nlLoading, setNlLoading]           = useState(false)
  const [nlError, setNlError]               = useState<string | null>(null)
  const [nlResult, setNlResult]             = useState<NLScreenerResponse | null>(null)
  const [nlPage, setNlPage]                 = useState(1)
  const [nlTotalPages, setNlTotalPages]     = useState(0)
  const [nlTotal, setNlTotal]               = useState(0)
  const [nlRows, setNlRows]                 = useState<ScreenerRow[]>([])

  // Saving an AI query keeps both halves: the question as the name, and the
  // filters it produced, so it re-runs without another AI call and can still be
  // opened and edited in Filter Screen mode.
  const [showAiSaveModal, setShowAiSaveModal] = useState(false)
  const [aiSaveName, setAiSaveName]           = useState('')
  const [aiSaveDesc, setAiSaveDesc]           = useState('')
  const [aiPublic, setAiPublic]               = useState(false)
  const [aiSaving, setAiSaving]               = useState(false)
  const [showAiMyScreens, setShowAiMyScreens] = useState(false)

  // Saved screens state
  const [myScreens, setMyScreens]           = useState<SavedScreen[]>([])
  const [showSaveModal, setShowSaveModal]   = useState(false)
  const [saveName, setSaveName]             = useState('')
  const [saveDesc, setSaveDesc]             = useState('')
  const [savePublic, setSavePublic]         = useState(false)
  const [saving, setSaving]                 = useState(false)
  const [showMyScreens, setShowMyScreens]   = useState(false)
  const [editingScreen, setEditingScreen]   = useState<SavedScreen | null>(null)
  const [screenError, setScreenError]       = useState<string | null>(null)

  // Column visibility — persisted to localStorage
  const STORAGE_KEY = 'screener_visible_columns_v1'
  const defaultVisible = new Set(
    ALL_COLUMNS.filter(c => c.default || c.always).map(c => c.key as string)
  )
  const [visibleKeys, setVisibleKeysState] = useState<Set<string>>(defaultVisible)

  // Restore from localStorage on mount (client-only)
  useEffect(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY)
      if (saved) {
        const parsed: string[] = JSON.parse(saved)
        if (Array.isArray(parsed) && parsed.length > 0) {
          // Always include 'always' columns
          const alwaysKeys = ALL_COLUMNS.filter(c => c.always).map(c => c.key as string)
          setVisibleKeysState(new Set([...alwaysKeys, ...parsed]))
        }
      }
    } catch { /* ignore */ }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Persist + update state
  const setVisibleKeys = (keys: Set<string>) => {
    setVisibleKeysState(keys)
    try {
      // Save only optional keys (always-visible are implicit)
      const optional = [...keys].filter(k =>
        ALL_COLUMNS.find(c => c.key === k && !c.always)
      )
      localStorage.setItem(STORAGE_KEY, JSON.stringify(optional))
    } catch { /* ignore */ }
  }

  // Load fields and presets on mount
  useEffect(() => {
    getScreenerFields().then(d => {
      setFieldsByCategory(d.categories)
      const flat = Object.values(d.categories).flat()
      setAllFields(flat)
      setGoverned(d.governed_columns ?? null)
    }).catch(console.error)

    getScreenerPresets().then(d => {
      setPresets(d.presets)
      // Auto-apply preset from URL ?preset=id
      const presetId = searchParams.get('preset')
      if (presetId) {
        const found = d.presets.find((p: ScreenerPreset) => p.id === presetId)
        if (found) applyPresetDirect(found)
        else console.warn(`Unknown preset id in URL: "${presetId}" — no filters applied`)
      }
    }).catch(console.error)

    // Auto-apply sector filter (?sector=Energy)
    // ?autorun=true (added by Indices page links) immediately runs the screen.
    // Without autorun (e.g. Market heatmap links), filter is set but user clicks Run Screen.
    const sectorParam  = searchParams.get('sector')
    const autorunParam = searchParams.get('autorun') === 'true'
    if (sectorParam) {
      setFilters([{ id: nextId++, field: 'sector', operator: 'eq', value: sectorParam }])
      if (autorunParam) {
        // Call fetchResults directly to avoid stale-closure issues with buildApiFilters.
        // fetchResults has stable [] deps so it's safe to reference here.
        setTimeout(() => fetchResults(1, 'market_cap', 'desc', [
          { field: 'sector', operator: 'eq', value: sectorParam },
        ]), 50)
      }
    }

    // Auto-apply index membership filter + auto-run (?index=ASX200 from Indices page)
    const indexParam = searchParams.get('index')
    if (indexParam) {
      setPendingIndexParam(indexParam.toUpperCase())
    }

    // Sort from URL (?sort=composite_score&dir=desc) — lets a page link through
    // to the screener showing the same ranking the user was already looking at.
    const sortParam = searchParams.get('sort')
    if (sortParam) {
      setSortBy(sortParam)
      setSortDir(searchParams.get('dir') === 'asc' ? 'asc' : 'desc')
      // Reveal the column being sorted on, otherwise the deep link arrives ordered
      // by something the user can't see.  Needed for anyone with saved column
      // preferences, who won't pick up a newly-defaulted column.  Not persisted —
      // this is for the current visit, not a permanent change to their layout.
      if (ALL_COLUMNS.some(c => c.key === sortParam)) {
        setVisibleKeysState(prev => new Set([...prev, sortParam]))
      }
    }

    // Auto-load community screen from URL ?screen=id
    const screenId = searchParams.get('screen')
    if (screenId) {
      getCommunityScreens().then(d => {
        const found = d.screens.find(s => s.id === screenId)
        if (found) {
          loadSavedScreen(found)
          incrementScreenUse(screenId)
        }
      }).catch(console.error)
    }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // Map ASX index codes to screener boolean field names.
  // AXJO: series provenance unverified — the backend withholds its figures.
  // Previously commented here as "All Ordinaries, ~500 stocks" while the API
  // described it as S&P/ASX 200 Accumulation; that contradiction is part of the
  // finding. No dedicated screener field either way.
  // See docs/finding_2026-10-09_axjo_accumulation_is_price_series.md
  const INDEX_FIELD_MAP: Record<string, string> = {
    ASX20:  'is_asx20',
    ASX50:  'is_asx50',
    ASX100: 'is_asx100',
    ASX200: 'is_asx200',
    ASX300: 'is_asx300',
  }

  // When allFields loads and we have a pending index param, set the filter and auto-run.
  // Calls fetchResults directly (stable [] deps) to avoid stale-closure issues.
  useEffect(() => {
    if (!pendingIndexParam || allFields.length === 0) return
    const field = INDEX_FIELD_MAP[pendingIndexParam]
    if (!field) { setPendingIndexParam(null); return }
    const fieldMeta = allFields.find(f => f.key === field)
    if (!fieldMeta) { setPendingIndexParam(null); return }
    setFilters([{ id: nextId++, field, operator: 'eq', value: 'true' }])
    setTimeout(() => fetchResults(1, 'market_cap', 'desc', [
      { field, operator: 'eq', value: 'true' },
    ]), 50)
    setPendingIndexParam(null)
  }, [pendingIndexParam, allFields]) // eslint-disable-line react-hooks/exhaustive-deps

  // Filter operations
  const addFilter = () => {
    const firstField = allFields[0]?.key || 'pe_ratio'
    const firstType  = allFields[0]?.type || 'number'
    const firstOp    = firstType === 'boolean' ? 'eq' : 'gte'
    const firstValue = firstType === 'boolean' ? 'true' : ''
    setFilters(f => [...f, { id: nextId++, field: firstField, operator: firstOp, value: firstValue }])
    setActivePreset(null)
    setScreenError(null)
    if (ran) setResultsStale(true)
  }

  const removeFilter = (id: number) => {
    setFilters(f => f.filter(r => r.id !== id))
    setActivePreset(null)
    if (ran) setResultsStale(true)
  }

  const updateFilter = (id: number, key: keyof FilterRow, val: string) => {
    setFilters(f => f.map(r => {
      if (r.id !== id) return r
      const updated = { ...r, [key]: val }
      // Auto-reset operator + value when field type changes
      if (key === 'field') {
        const meta  = allFields.find(x => x.key === val)
        const ftype = meta?.type || 'text'   // default text → eq, not number → gte
        const ops   = OPERATORS[ftype] ?? OPERATORS.text
        updated.operator = ops[0].value
        // Boolean fields must default to 'true' so buildApiFilters doesn't skip them
        updated.value    = ftype === 'boolean' ? 'true' : ''
      }
      return updated
    }))
    setActivePreset(null)
    if (ran) setResultsStale(true)
  }

  // The operator to show and to send for a row, which are the same operator.
  //
  // The stored value is never rewritten. The previous version corrected it in
  // the render body, and that is where the preset bug came from: the
  // correction ran before the field list had loaded, every field resolved to
  // 'text', 'gte' is not a text operator, and so each preset's operator was
  // overwritten with 'eq' and persisted. By the time the field list arrived,
  // 'eq' was valid for a number and nothing put the original back. Every
  // preset opened reading "=" and matched nothing: market_cap = 50 wants a
  // company capitalised at exactly fifty million dollars.
  //
  // Normalising for display instead of rewriting state keeps the two failure
  // modes apart. An unknown field means "not loaded yet", and the answer is
  // to leave the choice alone; an operator a known type cannot take is a
  // real mismatch, and the answer is to show the first valid one.
  //
  // Used by the operator <select> and by buildApiFilters, so what the screen
  // shows and what the request carries cannot disagree.
  const operatorFor = useCallback((row: FilterRow): string =>
    resolveOperator(row.operator,
                    allFields.find(x => x.key === row.field)?.type),
  [allFields])

  const applyPresetDirect = (preset: ScreenerPreset) => {
    const rows: FilterRow[] = preset.filters.map(f => ({
      id:       nextId++,
      field:    f.field,
      operator: f.operator,
      value:    String(f.value),
    }))
    setFilters(rows)
    setSortBy(preset.sort_by)
    setSortDir(preset.sort_dir as 'asc' | 'desc')
    setActivePreset(preset.id)
    setScreenError(null)
  }

  const applyPreset = (preset: ScreenerPreset) => {
    const tier = presetTier(preset)
    if (tier === 'premium' && !isPremium) { setUpgradeForTier('premium'); return }
    if (tier === 'pro'     && !isPro)     { setUpgradeForTier('pro');     return }
    applyPresetDirect(preset)
  }

  // Derive the active cap tier from the current market_cap filters (stays in sync automatically)
  const derivedCapTier = useMemo<CapTierKey>(() => {
    const mcap = filters.filter(f => f.field === 'market_cap')
    if (mcap.length === 0) return 'all'
    const gte = mcap.find(f => f.operator === 'gte')
    const lt  = mcap.find(f => f.operator === 'lt')
    const gteVal = gte ? Number(gte.value) : null
    const ltVal  = lt  ? Number(lt.value)  : null
    for (const [tier, range] of Object.entries(CAP_TIER_RANGES) as [CapTierKey, typeof CAP_TIER_RANGES[CapTierKey]][]) {
      if (tier === 'all') continue
      const matchGte = range.gte !== undefined ? gteVal === range.gte : gteVal == null
      const matchLt  = range.lt  !== undefined ? ltVal  === range.lt  : ltVal  == null
      if (matchGte && matchLt) return tier
    }
    return 'all' // custom range — no tier highlighted
  }, [filters])

  const applyCapTier = (tier: CapTierKey) => {
    setFilters(prev => {
      const withoutMcap = prev.filter(f => f.field !== 'market_cap')
      if (tier === 'all') return withoutMcap
      const range = CAP_TIER_RANGES[tier]
      const newRows: FilterRow[] = []
      if (range.gte !== undefined)
        newRows.push({ id: nextId++, field: 'market_cap', operator: 'gte', value: String(range.gte) })
      if (range.lt !== undefined)
        newRows.push({ id: nextId++, field: 'market_cap', operator: 'lt',  value: String(range.lt) })
      return [...withoutMcap, ...newRows]
    })
    setActivePreset(null)
    if (tier !== 'all') setScreenError(null)
  }

  const clearAll = () => {
    setFilters([])
    setActivePreset(null)
    setResults([])
    setUnevaluable([])
    setRan(false)
  }

  // Handle sector selection from BrowseSectors component
  const handleSectorSelect = (sector: string) => {
    // Clear existing filters and set sector filter
    setFilters([{ id: nextId++, field: 'sector', operator: 'eq', value: sector }])
    setActivePreset(null)
    setSelectedSector(sector)
    // Immediately run the screener with the sector filter
    setTimeout(() => fetchResults(1, 'market_cap', 'desc', [
      { field: 'sector', operator: 'eq', value: sector },
    ]), 50)
  }

  // Load my screens when panel opens
  const loadMyScreens = async () => {
    if (!user) return
    try {
      const d = await getMyScreens()
      setMyScreens(d.screens)
    } catch { /* ignore */ }
  }

  const handleSaveScreen = async () => {
    if (!saveName.trim()) return
    setSaving(true)
    try {
      const screen = await saveScreen({
        name:      saveName.trim(),
        description: saveDesc.trim() || undefined,
        filters:   buildApiFilters(),
        sort_by:   sortBy,
        sort_dir:  sortDir,
        is_public: savePublic,
      })
      setMyScreens(s => [screen, ...s])
      setShowSaveModal(false)
      setSaveName('')
      setSaveDesc('')
      setSavePublic(false)
    } catch { /* ignore */ } finally {
      setSaving(false)
    }
  }

  const handleSaveAiQuery = async () => {
    if (!aiSaveName.trim() || !nlResult) return
    setAiSaving(true)
    try {
      const screen = await saveScreen({
        name:        aiSaveName.trim(),
        description: aiSaveDesc.trim() || nlResult.interpretation || undefined,
        filters:     nlResult.filters,
        sort_by:     nlResult.sort_by || sortBy,
        sort_dir:    sortDir,
        is_public:   aiPublic,
        query_text:  nlQuery.trim(),
      })
      setMyScreens(s => [screen, ...s])
      setShowAiSaveModal(false)
      setAiSaveDesc('')
      setAiPublic(false)
    } catch { /* ignore */ } finally {
      setAiSaving(false)
    }
  }

  // Re-run a saved AI screen from its stored filters — no second AI call, so the
  // results are identical every time.
  const loadSavedAiScreen = (s: SavedScreen) => {
    if (s.query_text) setNlQuery(s.query_text)
    setFilters(s.filters.map(f => ({
      id: nextId++, field: f.field, operator: f.operator, value: String(f.value),
    })))
    setSortBy(s.sort_by)
    setSortDir(s.sort_dir as 'asc' | 'desc')
    setScreenerMode('manual')
    setShowAiMyScreens(false)
  }

  const handleUpdateScreen = async (id: string, patch: { is_public?: boolean; name?: string; description?: string }) => {
    try {
      const updated = await updateScreen(id, patch)
      setMyScreens(s => s.map(x => x.id === id ? updated : x))
    } catch { /* ignore */ }
  }

  const handleDeleteScreen = async (id: string) => {
    try {
      await deleteScreen(id)
      setMyScreens(s => s.filter(x => x.id !== id))
    } catch { /* ignore */ }
  }

  const loadSavedScreen = (screen: SavedScreen) => {
    if (screen.query_text) {
      if (!isAdmin && !isPro) {
        setUpgradeNotice('This community screen uses Query Mode, which requires a Pro or Premium plan. Upgrade to Pro to run it.')
        return
      }
      setQueryText(screen.query_text)
      setSortBy(screen.sort_by)
      setSortDir(screen.sort_dir as 'asc' | 'desc')
      setScreenerMode('query')
      return
    }
    const rows: FilterRow[] = screen.filters.map(f => ({
      id:       nextId++,
      field:    f.field,
      operator: f.operator,
      value:    String(f.value),
    }))
    setFilters(rows)
    setSortBy(screen.sort_by)
    setSortDir(screen.sort_dir as 'asc' | 'desc')
    setActivePreset(null)
    setScreenerMode('manual')
  }

  // Build API filters from current filter rows
  const buildApiFilters = useCallback((): ScreenerFilter[] =>
    filters
      .filter(f => f.value !== '')
      .map(f => {
        const meta = allFields.find(x => x.key === f.field)
        let value: string | number | boolean = f.value
        if (meta?.type === 'number') value = parseFloat(f.value)
        if (meta?.type === 'boolean') value = f.value === 'true'
        return { field: f.field, operator: operatorFor(f), value }
      }),
  [filters, allFields, operatorFor])

  // Core fetch function — accepts explicit sort so state-update latency is bypassed
  const fetchResults = useCallback(async (
    p: number,
    by: string,
    dir: 'asc' | 'desc',
    apiFilters: ScreenerFilter[],
  ) => {
    setLoading(true)
    setRan(true)
    setResultsStale(false)
    try {
      const res = await runScreener(apiFilters, { sort_by: by, sort_dir: dir, page: p, page_size: 50 })
      setResults(res.data)
      setUnevaluable(res.unevaluable_criteria ?? [])
      setExcluded(res.excluded_from_ordering ?? null)
      setTotal(res.total)
      setPage(res.page)
      setTotalPages(res.total_pages)
      setIsCapped(res.is_capped ?? false)
      if (res.is_capped) setTotalRaw(res.free_limit ?? 500)
    } catch (e) {
      console.error(e)
    } finally {
      setLoading(false)
    }
  }, [])

  // Run screen (button click)
  const runScreen = useCallback((p = 1) => {
    const apiFilters = buildApiFilters()
    // Running with nothing set returns the entire universe, which is a listing
    // rather than a screen — and an expensive one. Ask for a criterion instead.
    if (apiFilters.length === 0) {
      setScreenError('Add at least one filter before running a screen.')
      return
    }
    setScreenError(null)
    fetchResults(p, sortBy, sortDir, apiFilters)
  }, [fetchResults, sortBy, sortDir, buildApiFilters])

  // Sort header click — update state AND immediately re-fetch with new sort
  const handleSortAndRun = useCallback((col: ColDef) => {
    if (!col.sortKey) return
    const newBy  = col.sortKey
    const newDir: 'asc' | 'desc' =
      sortBy === col.sortKey ? (sortDir === 'asc' ? 'desc' : 'asc') : 'desc'
    setSortBy(newBy)
    setSortDir(newDir)
    fetchResults(1, newBy, newDir, buildApiFilters())
  }, [sortBy, sortDir, fetchResults, buildApiFilters])

  // Export current screen as CSV
  const handleExport = useCallback(async () => {
    setExporting(true)
    try {
      if (screenerMode === 'query' && queryText.trim()) {
        await exportQueryScreener({ query: queryText.trim(), sort_by: sortBy, sort_dir: sortDir })
      } else {
        await exportScreener(buildApiFilters(), { sort_by: sortBy, sort_dir: sortDir })
      }
    } catch (e) {
      console.error('Export failed', e)
    } finally {
      setExporting(false)
    }
  }, [buildApiFilters, sortBy, sortDir, screenerMode, queryText])

  // Export AI query results as CSV — reuses the same filters Claude generated
  const handleNlExport = useCallback(async () => {
    if (!nlResult) return
    setNlExporting(true)
    try {
      // The resolved plan, not the hard filters. `nlResult.filters` carries
      // only what RESTRICTED the universe, and an AI query often restricts
      // nothing -- "Monopoly Stocks" resolved entirely to preferred criteria,
      // which rank rather than filter. Exporting those filters therefore
      // exported an empty screen: 2,147 rows under a heading of 200.
      await exportNlScreener(nlResult)
    } catch (e) {
      console.error('NL export failed', e)
    } finally {
      setNlExporting(false)
    }
  }, [nlResult])

  // Resolve visible columns in order
  const visibleCols = ALL_COLUMNS.filter(c => c.always || visibleKeys.has(c.key as string))

  const SortIcon = ({ col }: { col: ColDef }) => {
    if (!col.sortKey || sortBy !== col.sortKey) return null
    return sortDir === 'asc'
      ? <ChevronUp className="w-3 h-3 inline ml-0.5" />
      : <ChevronDown className="w-3 h-3 inline ml-0.5" />
  }

  // Run NL screener — page=1 re-invokes Claude; page>1 re-uses the same query
  const runNLScreen = async (page = 1) => {
    if (!nlQuery.trim()) return
    setNlLoading(true)
    setNlError(null)
    try {
      const res = await nlScreener(nlQuery.trim(), page)
      setNlResult(res)
      setNlRows(res.data)
      setNlTotal(res.total)
      setNlTotalPages(res.total_pages)
      setNlPage(page)
    } catch (e: unknown) {
      // Through the normaliser: AI Query shares the Query Mode raise sites,
      // whose detail is now an object. Assigning that to a string state and
      // rendering it throws.
      setNlError(toQueryError(e).message || 'Failed to run AI screen')
    } finally {
      setNlLoading(false)
    }
  }

  // ── Query Mode — run SQL-like query ───────────────────────────────────────
  const runQueryScreen = async (page = 1) => {
    if (!queryText.trim()) return
    setQueryLoading(true)
    setQueryError(null)
    setRan(true)
    try {
      const res = await queryScreener({
        query:     queryText.trim(),
        sort_by:   sortBy,
        sort_dir:  sortDir,
        page,
        page_size: 50,
      })
      setResults(res.data)
      setUnevaluable(res.unevaluable_criteria ?? [])
      setExcluded(res.excluded_from_ordering ?? null)
      setTotal(res.total)
      setPage(res.page)
      setTotalPages(res.total_pages)
      setIsCapped(res.is_capped ?? false)
    } catch (e: unknown) {
      setQueryError(toQueryError(e))
    } finally {
      setQueryLoading(false)
    }
  }

  // Auto-load field reference whenever Query Mode becomes active
  useEffect(() => {
    if (screenerMode === 'query' && (isAdmin || isPro)) loadQueryFields()
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [screenerMode])

  // Load field reference when Query Mode is entered
  const loadQueryFields = async (force = false) => {
    if (queryFieldsLoaded && !force) return
    setQueryFieldsError(false)
    try {
      const fields = await getQueryFields()
      setQueryFields(fields)
      setQueryFieldsLoaded(true)
    } catch {
      setQueryFieldsError(true)
    }
  }

  // Insert field key at current cursor position in the query textarea
  const insertFieldAtCursor = (fieldKey: string) => {
    const ta = queryTextareaRef.current
    if (!ta) {
      setQueryText(prev => prev + (prev ? ' ' : '') + fieldKey)
      return
    }
    const start = ta.selectionStart
    const end   = ta.selectionEnd
    let before   = queryText.slice(0, start)
    const after  = queryText.slice(end)

    // Replace the partial field name being typed instead of appending beside
    // it. Typing "net" to narrow the Field Reference panel and then clicking
    // net_margin produced "roe > net net_margin" -- a parse error naming a
    // field nobody meant to write, with the panel telling the customer to go
    // and check their field names.
    //
    // Only when the clicked key actually continues what was typed, so
    // "roe > " followed by a click still appends, an operator is never eaten,
    // and a non-empty selection keeps its existing replace behaviour.
    if (start === end) {
      const partial = before.match(/[A-Za-z_][A-Za-z0-9_]*$/)
      if (partial && fieldKey.toLowerCase().startsWith(partial[0].toLowerCase())) {
        before = before.slice(0, before.length - partial[0].length)
      }
    }

    const sep    = before && !before.endsWith(' ') && !before.endsWith('\n') ? ' ' : ''
    const newText = before + sep + fieldKey + after
    setQueryText(newText)
    // Restore cursor after the inserted text
    setTimeout(() => {
      ta.focus()
      const newPos = before.length + sep.length + fieldKey.length
      ta.setSelectionRange(newPos, newPos)
    }, 0)
  }

  // Smart textarea: auto-insert newline after AND/OR keywords for readability
  const handleQueryKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault()
      runQueryScreen(1)
      return
    }
  }

  const handleQueryChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    const val = e.target.value
    setQueryText(val)
    setQueryError(null)

    // Auto-newline: if user just typed " AND " or " OR ", replace the trailing
    // space with a newline so each condition goes on its own line.
    // Skip when inside an open quote (an odd count of ' or " means an
    // unterminated string value like sector = 'Oil and ...) so we don't break it.
    const upper = val.toUpperCase()
    const singleQuotes = (val.match(/'/g) || []).length
    const doubleQuotes = (val.match(/"/g) || []).length
    const insideString = singleQuotes % 2 === 1 || doubleQuotes % 2 === 1
    if (!insideString && (upper.endsWith(' AND ') || upper.endsWith(' OR '))) {
      const keyword = upper.endsWith(' AND ') ? ' AND ' : ' OR '
      const base    = val.slice(0, val.length - keyword.length)
      const kw      = val.slice(val.length - keyword.length).trimEnd()
      setQueryText(base + kw + '\n')
    }
  }

  // CSV download for field reference
  const downloadFieldRefCSV = () => {
    if (!queryFields.length) return
    const header = 'Field Key,Label,Unit,Category,Type,Aliases'
    const rows   = queryFields.map(f =>
      [f.key, f.label, f.unit, f.category, f.type, f.aliases.join(' | ')]
        .map(v => `"${String(v).replace(/"/g, '""')}"`)
        .join(',')
    )
    const csv  = [header, ...rows].join('\n')
    const blob = new Blob([csv], { type: 'text/csv' })
    const url  = URL.createObjectURL(blob)
    const a    = document.createElement('a')
    a.href     = url
    a.download = 'asx_screener_query_fields.csv'
    a.click()
    URL.revokeObjectURL(url)
  }

  const handleSaveQuery = async () => {
    if (!querySaveName.trim() || !queryText.trim()) return
    setQuerySaving(true)
    try {
      const screen = await saveScreen({
        name:       querySaveName.trim(),
        description: querySaveDesc.trim() || undefined,
        filters:    [],
        sort_by:    sortBy,
        sort_dir:   sortDir,
        is_public:  queryPublic,
        query_text: queryText.trim(),
      })
      setMyScreens(s => [screen, ...s])
      setShowQuerySaveModal(false)
      setQuerySaveName('')
      setQuerySaveDesc('')
      setQueryPublic(false)
    } catch { /* ignore */ } finally {
      setQuerySaving(false)
    }
  }

  const loadSavedQuery = (screen: SavedScreen) => {
    if (!screen.query_text) return
    setQueryText(screen.query_text)
    setShowQueryMyScreens(false)
    setQueryError(null)
    setResults([])
    setUnevaluable([])
    setTotal(0)
    setRan(false)
  }

  return (
    <>
      {/* Upgrade notice — shown when a free user tries to open a Query Mode community screen */}
      {upgradeNotice && (
        <div className="flex items-start sm:items-center justify-between gap-3 p-4 bg-orange-50 border border-orange-200 rounded-xl">
          <div className="flex items-start gap-3">
            <div className="w-9 h-9 rounded-lg bg-orange-100 flex items-center justify-center flex-shrink-0">
              <Lock className="w-4 h-4 text-orange-600" />
            </div>
            <div>
              <p className="text-sm font-semibold text-orange-900">Query Mode — Pro &amp; Premium Feature</p>
              <p className="text-sm text-orange-700 mt-0.5">This community screen was built with Query Mode, which lets Pro and Premium users write SQL-like filters. Upgrade to unlock it.</p>
            </div>
          </div>
          <div className="flex items-center gap-2 flex-shrink-0">
            <Link href="/pricing" className="text-xs bg-orange-500 hover:bg-orange-600 text-white px-3 py-1.5 rounded-lg font-semibold transition-colors">
              Upgrade
            </Link>
            <button onClick={() => setUpgradeNotice(null)} className="text-orange-400 hover:text-orange-600">
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>
      )}

      {/* Header + Mode Tabs — always full width */}
      <div className="flex items-center justify-between flex-wrap gap-3">
        <h1 className="text-xl font-bold text-gray-900">Stock Screener</h1>
        <div className="flex items-center gap-2">
          <HelpDrawer sections={SCREENER_SECTIONS} title="Screener Guide" subtitle="Filter Screen · AI Query · SQL Query Mode explained" />
          <div className="flex items-center gap-1.5">
          {/* ── Filter Screen ── */}
          <button
            onClick={() => setScreenerMode('manual')}
            className={cn(
              'flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-sm font-semibold transition-all border',
              screenerMode === 'manual'
                ? 'bg-blue-600 text-white border-blue-600 shadow-sm'
                : 'bg-white text-gray-600 border-gray-200 hover:border-blue-300 hover:text-blue-600'
            )}
          >
            <SlidersHorizontal className="w-3.5 h-3.5" />
            Filter Screen
          </button>
          {/* ── AI Query ── */}
          <button
            onClick={() => setScreenerMode('ai')}
            className={cn(
              'flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-sm font-semibold transition-all border',
              screenerMode === 'ai'
                ? 'bg-purple-600 text-white border-purple-600 shadow-sm'
                : 'bg-white text-gray-600 border-gray-200 hover:border-purple-300 hover:text-purple-600'
            )}
          >
            <Sparkles className={cn('w-3.5 h-3.5', screenerMode === 'ai' ? 'text-white' : 'text-purple-500')} />
            AI Query
            {isPremium
              ? <span className={cn('text-[10px] rounded px-1.5 py-0.5 font-bold', screenerMode === 'ai' ? 'bg-white/20 text-white' : 'bg-purple-100 text-purple-700')}>PREMIUM</span>
              : <span className={cn('text-[10px] rounded px-1.5 py-0.5 font-bold', screenerMode === 'ai' ? 'bg-white/20 text-white' : 'bg-amber-100 text-amber-700')}>UPGRADE</span>
            }
          </button>
          {/* ── Query Mode — always visible; gated for free users ── */}
          <button
            onClick={() => {
              setScreenerMode('query')
              if (isAdmin || isPro) loadQueryFields()
            }}
            className={cn(
              'flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-sm font-semibold transition-all border',
              screenerMode === 'query'
                ? 'bg-orange-500 text-white border-orange-500 shadow-sm'
                : 'bg-white text-gray-600 border-gray-200 hover:border-orange-300 hover:text-orange-600'
            )}
          >
            <Code2 className={cn('w-3.5 h-3.5', screenerMode === 'query' ? 'text-white' : 'text-orange-500')} />
            Query Mode
            {(isAdmin || isPro)
              ? <span className={cn('text-[10px] rounded px-1.5 py-0.5 font-bold', screenerMode === 'query' ? 'bg-white/20 text-white' : 'bg-orange-100 text-orange-700')}>
                  {isPremium ? 'PREMIUM' : isPro ? 'PRO' : 'ADMIN'}
                </span>
              : <span className="text-[10px] rounded px-1.5 py-0.5 font-bold bg-amber-100 text-amber-700">UPGRADE</span>
            }
          </button>
        </div>
        </div>
      </div>

      {/* Main content area — flex layout with sidebar */}
      <div className="flex flex-col lg:flex-row gap-4">

      {/* ── AI Query Mode ────────────────────────────────────────── */}
      {screenerMode === 'ai' && (
        <div className="w-full space-y-4">
          {isPremium ? (
            <div className="bg-gradient-to-br from-slate-900 via-blue-950 to-indigo-950 rounded-2xl border border-white/10 overflow-hidden">
              {/* Search area */}
              <div className="p-6">
                <div className="flex items-center gap-2 mb-4">
                  <Sparkles className="w-5 h-5 text-blue-400" />
                  <span className="text-base font-bold text-white">AI Natural Language Query</span>
                  <span className="text-xs text-slate-400">Powered by Claude</span>
                </div>

                <div className="flex gap-3">
                  <input
                    type="text"
                    value={nlQuery}
                    onChange={e => setNlQuery(e.target.value)}
                    onKeyDown={e => e.key === 'Enter' && runNLScreen(1)}
                    placeholder='e.g. "show me profitable miners under $1B"'
                    className="flex-1 bg-white/10 border border-white/20 text-white placeholder-slate-400
                               rounded-xl px-4 py-3 text-sm focus:outline-none focus:border-blue-400
                               focus:bg-white/15 transition-all"
                    autoFocus
                  />
                  <button
                    onClick={() => runNLScreen(1)}
                    disabled={nlLoading || !nlQuery.trim()}
                    className="flex items-center gap-2 px-6 py-3 bg-blue-600 hover:bg-blue-500
                               disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm
                               font-semibold rounded-xl transition-colors shrink-0">
                    {nlLoading
                      ? <span className="w-4 h-4 border-2 border-white/30 border-t-white rounded-full animate-spin" />
                      : <Search className="w-4 h-4" />}
                    {nlLoading ? 'Thinking…' : 'Search'}
                  </button>
                </div>

                {/* Example chips */}
                <div className="mt-3">
                  <p className="text-xs text-slate-500 mb-2">Try an example:</p>
                  <div className="flex flex-wrap gap-1.5">
                    {NL_EXAMPLES.map(q => (
                      <button
                        key={q}
                        onClick={() => { setNlQuery(q); setTimeout(() => runNLScreen(1), 50) }}
                        className="text-xs px-3 py-1.5 rounded-full bg-white/10 hover:bg-white/20
                                   text-slate-300 hover:text-white border border-white/10
                                   hover:border-white/20 transition-colors"
                      >
                        {q}
                      </button>
                    ))}
                  </div>
                </div>

                {nlError && (
                  <div className="mt-3 flex items-start gap-2 px-4 py-3 bg-red-900/30 border border-red-500/30 rounded-xl">
                    <span className="text-sm text-red-400">{nlError}</span>
                  </div>
                )}

                {nlResult && !nlLoading && (
                  <div className="mt-4 px-4 py-3 bg-white/5 rounded-xl border border-white/10 space-y-2">
                    <p className="text-sm text-blue-300 leading-snug">
                      <span className="font-semibold text-white">Interpreted as:</span> {nlResult.interpretation}
                    </p>
                    {/* Criteria are shown by class: what restricted the universe,
                        what merely influenced the order, and what was ignored. */}
                    {(nlResult.mandatory ?? nlResult.filters).length > 0 && (
                      <div>
                        <p className="text-[10px] uppercase tracking-wide text-slate-400 mb-1">
                          Required — every result meets these
                        </p>
                        <div className="flex flex-wrap gap-1.5">
                          {(nlResult.mandatory ?? nlResult.filters).map((f, i) => (
                            <span key={i} className="text-xs bg-blue-500/20 text-blue-100 border border-blue-400/30
                                                      px-2 py-0.5 rounded-full font-mono">
                              {f.field} {f.operator} {String(f.value)}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}

                    {!!nlResult.exclusions?.length && (
                      <div>
                        <p className="text-[10px] uppercase tracking-wide text-slate-400 mb-1">
                          Excluded — results never match these
                        </p>
                        <div className="flex flex-wrap gap-1.5">
                          {nlResult.exclusions.map((f, i) => (
                            <span key={i} className="text-xs bg-red-500/15 text-red-200 border border-red-400/30
                                                      px-2 py-0.5 rounded-full font-mono line-through decoration-red-400/50">
                              {f.field} {f.operator} {String(f.value)}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}

                    {!!nlResult.preferred?.length && (
                      <div>
                        <p className="text-[10px] uppercase tracking-wide text-slate-400 mb-1">
                          Preferred — ranked higher, but not excluded
                        </p>
                        <div className="flex flex-wrap gap-1.5">
                          {nlResult.preferred.map((f, i) => (
                            <span key={i} className="text-xs bg-white/10 text-slate-300 border border-white/10
                                                      px-2 py-0.5 rounded-full font-mono">
                              {f.field} {f.operator} {String(f.value)}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}

                    {!!nlResult.ranking?.length && (
                      <div>
                        <p className="text-[10px] uppercase tracking-wide text-slate-400 mb-1">
                          Ordered by
                        </p>
                        <div className="flex flex-wrap gap-1.5">
                          {nlResult.ranking.map((r, i) => (
                            <span key={i} className="text-xs bg-white/5 text-slate-400 border border-white/10
                                                      px-2 py-0.5 rounded-full font-mono">
                              {r.field} {r.direction === 'asc' ? '↑' : '↓'}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}

                    {!!nlResult.notes?.length && (
                      <div className="border-t border-white/10 pt-2 mt-1 space-y-1">
                        {nlResult.notes.map((n, i) => (
                          <p key={i} className="text-xs text-amber-300/90">{n}</p>
                        ))}
                      </div>
                    )}

                    <p className="text-xs text-slate-500">
                      {(() => {
                        const shown = Math.min(nlRows.length, nlTotal)
                        const ranked = nlResult.ranked_universe ?? nlTotal
                        // Say what was actually ranked. Claiming to rank the
                        // eligible universe while ordering a capped slab was the
                        // wording this replaces.
                        if (nlResult.ranking_mode === 'sql_full_universe') {
                          return `${shown.toLocaleString()} shown — ranked across all ${ranked.toLocaleString()} eligible ${ranked === 1 ? 'stock' : 'stocks'}`
                        }
                        if (nlResult.total_candidates != null && nlResult.candidate_cap != null
                            && nlResult.total_candidates > nlResult.candidate_cap) {
                          return `${shown.toLocaleString()} shown — ${nlResult.total_candidates.toLocaleString()} met the required criteria, top ${nlResult.candidate_cap} ranked by preference`
                        }
                        return `${nlTotal.toLocaleString()} ranked ${nlTotal === 1 ? 'match' : 'matches'}`
                      })()}
                    </p>
                    <p className="text-xs text-amber-400/80 border-t border-white/10 pt-2 mt-1">
                      Results are filtered data only — not investment advice. Always verify independently before acting.
                    </p>
                  </div>
                )}

                {/* Save / browse — mirrors Filter Screen and Query Mode */}
                {user && (
                  <div className="flex flex-wrap items-center gap-2 mt-4">
                    {nlResult && !nlLoading && (
                      <button
                        onClick={() => { setAiSaveName(nlQuery.trim().slice(0, 120)); setShowAiSaveModal(true) }}
                        className="flex items-center gap-1.5 px-3 py-2 text-sm rounded-lg font-medium
                                   bg-white/10 border border-white/15 text-white
                                   hover:bg-white/15 transition-colors"
                      >
                        <Bookmark className="w-3.5 h-3.5" /> Save Screen
                      </button>
                    )}
                    <button
                      onClick={() => { setShowAiMyScreens(v => !v); if (!showAiMyScreens) loadMyScreens() }}
                      className={cn(
                        'flex items-center gap-1.5 px-3 py-2 text-sm rounded-lg font-medium border transition-colors',
                        showAiMyScreens
                          ? 'bg-blue-500/20 border-blue-400/40 text-blue-200'
                          : 'bg-white/10 border-white/15 text-white hover:bg-white/15'
                      )}
                    >
                      <Eye className="w-3.5 h-3.5" /> My Screens
                    </button>
                  </div>
                )}

                {/* My Screens panel */}
                {showAiMyScreens && user && (
                  <div className="border-t border-white/10 pt-3 mt-3">
                    <p className="text-xs font-semibold text-slate-400 uppercase tracking-wide mb-2">Saved Screens</p>
                    {myScreens.length === 0 ? (
                      <p className="text-sm text-slate-500">
                        No saved screens yet. Run a query and click &quot;Save Screen&quot;.
                      </p>
                    ) : (
                      <div className="space-y-1.5">
                        {myScreens.map(s => (
                          <div key={s.id} className="flex items-center gap-2 group">
                            <button
                              onClick={() => loadSavedAiScreen(s)}
                              className="flex-1 text-left px-3 py-2 rounded-lg border border-white/10
                                         hover:border-blue-400/40 hover:bg-white/5 transition-colors"
                            >
                              <span className="text-sm font-medium text-slate-100">{s.name}</span>
                              {s.query_text && (
                                <span className="ml-2 text-[10px] uppercase tracking-wide text-blue-300/70">AI</span>
                              )}
                              {s.description && <p className="text-xs text-slate-500 mt-0.5">{s.description}</p>}
                            </button>
                            <button
                              onClick={() => handleDeleteScreen(s.id)}
                              title="Delete"
                              className="p-1.5 text-slate-500 hover:text-red-400 opacity-0
                                         group-hover:opacity-100 transition-opacity"
                            >
                              <Trash2 className="w-4 h-4" />
                            </button>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>

              {/* AI Results table */}
              {nlRows.length > 0 && (
                /* Light surface: the column renderers are shared with Filter Screen
                   and use light-theme text colours, which were unreadable on the
                   dark panel. */
                <div className="bg-white">
                  {/* Table header */}
                  <div className="flex items-center justify-between px-6 py-3 bg-gray-50 border-b border-gray-200">
                    <span className="text-sm font-semibold text-gray-900">
                      {nlTotal.toLocaleString()} results
                    </span>
                    <div className="flex items-center gap-2">
                      <button
                        onClick={handleNlExport}
                        disabled={nlExporting}
                        title="Download AI query results as CSV"
                        className="flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg border
                                   border-gray-300 text-gray-700 hover:bg-gray-100
                                   disabled:opacity-50 disabled:cursor-not-allowed transition-colors font-medium">
                        <Download className="w-3.5 h-3.5" />
                        {nlExporting ? 'Exporting…' : 'Export CSV'}
                      </button>
                      <ColumnPicker visibleKeys={visibleKeys} onChange={setVisibleKeys} />
                    </div>
                  </div>

                  <div className="overflow-x-auto">
                    <table className="w-full text-sm">
                      <thead className="bg-gray-50 border-b border-gray-200">
                        <tr>
                          {visibleCols.map(col => (
                            <th key={col.key as string}
                              className={cn(
                                'px-3 py-2.5 text-xs font-semibold text-gray-500 uppercase tracking-wide whitespace-nowrap',
                                col.align === 'right' ? 'text-right' : 'text-left',
                              )}>
                              {col.label}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-gray-100">
                        {nlRows.map(r => (
                          <tr key={r.asx_code} className="hover:bg-blue-50/50 transition-colors">
                            {visibleCols.map(col => (
                              <td key={col.key as string}
                                className={cn('px-3 py-2.5',
                                  col.align === 'right' ? 'text-right' : 'text-left')}>
                                <MetricValue field={col.key as string}
                          states={r.metric_states} governed={governed}
                          value={col.render(r)} />
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>

                  {/* Pagination */}
                  {nlTotalPages > 1 && (
                    <div className="flex items-center justify-between px-6 py-3 border-t border-gray-200 bg-white">
                      <span className="text-sm text-gray-500">
                        Page {nlPage} of {nlTotalPages}
                      </span>
                      <div className="flex gap-2">
                        <button onClick={() => runNLScreen(nlPage - 1)} disabled={nlPage <= 1 || nlLoading}
                          className="flex items-center gap-1 px-3 py-1.5 text-sm rounded-lg border border-gray-300
                                     disabled:opacity-40 hover:bg-gray-100 font-medium text-gray-700">
                          <ChevronLeft className="w-4 h-4" /> Prev
                        </button>
                        <button onClick={() => runNLScreen(nlPage + 1)} disabled={nlPage >= nlTotalPages || nlLoading}
                          className="flex items-center gap-1 px-3 py-1.5 text-sm rounded-lg border border-gray-300
                                     disabled:opacity-40 hover:bg-gray-100 font-medium text-gray-700">
                          Next <ChevronRight className="w-4 h-4" />
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              )}

              {nlResult && !nlLoading && nlRows.length === 0 && (
                <div className="border-t border-white/10 px-6 py-10 text-center">
                  <p className="text-slate-400">No stocks matched your query.</p>
                  <p className="text-sm text-slate-500 mt-1">Try relaxing the criteria or rephrasing.</p>
                </div>
              )}
            </div>
          ) : (
            /* Upgrade CTA for non-premium users */
            <div className="bg-gradient-to-br from-slate-900 via-blue-950 to-indigo-950 rounded-2xl p-8 border border-white/10 text-center">
              <Sparkles className="w-10 h-10 text-purple-400 mx-auto mb-3" />
              <h2 className="text-lg font-bold text-white mb-2">AI Natural Language Query</h2>
              <p className="text-slate-400 text-sm max-w-md mx-auto mb-4">
                Ask questions in plain English — <span className="text-white">&quot;show me profitable miners under $1B&quot;</span> — and AI instantly queries the ASX database for you.
              </p>
              <div className="flex flex-wrap justify-center gap-1.5 mb-6">
                {['Profitable miners under $1B', 'High franked dividends', 'REITs with low debt', 'Momentum near 52W high'].map(q => (
                  <span key={q} className="text-xs px-3 py-1.5 rounded-full bg-white/10 text-slate-400 border border-white/10">{q}</span>
                ))}
              </div>
              <span className="inline-block mb-3 text-xs font-semibold px-3 py-1 rounded-full bg-purple-700/40 text-purple-300 border border-purple-500/30">
                Premium Plan Feature
              </span>
              <br />
              <Link
                href="/pricing"
                className="inline-flex items-center gap-2 px-6 py-2.5 bg-purple-600 hover:bg-purple-500
                           text-white text-sm font-semibold rounded-xl transition-colors mt-2"
              >
                <Zap className="w-4 h-4" /> Upgrade to Premium
              </Link>
            </div>
          )}
        </div>
      )}

      {/* ── Query Mode upgrade panel for free users ── */}
      {screenerMode === 'query' && !isAdmin && !isPro && (
        <div className="bg-gradient-to-br from-slate-900 via-orange-950 to-amber-950 rounded-2xl p-8 border border-white/10 text-center">
          <Code2 className="w-10 h-10 text-orange-400 mx-auto mb-3" />
          <h2 className="text-lg font-bold text-white mb-2">SQL-Like Query Mode</h2>
          <p className="text-slate-400 text-sm max-w-md mx-auto mb-4">
            Write powerful filters in plain SQL syntax — <span className="text-white">&quot;roe &gt; 15 AND roce &gt; 15 AND market_cap &gt; 500&quot;</span> — with full AND/OR/parentheses support across {SCREENER_FIELDS_CLAIM} fields.
          </p>
          <div className="flex flex-wrap justify-center gap-1.5 mb-6">
            {['roe > 15 AND roce > 15', 'dividend_yield > 5 AND franking_pct = 100', 'pe_ratio < 10 AND earnings_growth_1y > 10', 'market_cap > 1000 AND debt_to_equity < 0.5'].map(q => (
              <span key={q} className="text-xs px-3 py-1.5 rounded-full bg-white/10 text-slate-400 border border-white/10 font-mono">{q}</span>
            ))}
          </div>
          <span className="inline-block mb-3 text-xs font-semibold px-3 py-1 rounded-full bg-orange-700/40 text-orange-300 border border-orange-500/30">
            Pro &amp; Premium Feature
          </span>
          <br />
          <Link
            href="/pricing"
            className="inline-flex items-center gap-2 px-6 py-2.5 bg-orange-500 hover:bg-orange-400
                       text-white text-sm font-semibold rounded-xl transition-colors mt-2"
          >
            <Zap className="w-4 h-4" /> Upgrade to Pro
          </Link>
        </div>
      )}

      {/* ── Query Mode — two-column row (textarea + sidebar) ──────── */}
      {screenerMode === 'query' && (isAdmin || isPro) && (
      <div className="w-full flex flex-col lg:flex-row gap-4">
        <div className="flex-1 min-w-0 flex flex-col">

          {/* Query input card — stretches to match sidebar height */}
          <div className="bg-white border border-gray-200 rounded-xl shadow-sm overflow-hidden flex flex-col flex-1">
            {/* Header */}
            <div className="flex items-center justify-between px-4 py-3 bg-orange-50 border-b border-orange-100">
              <div className="flex items-center gap-2">
                <Code2 className="w-4 h-4 text-orange-600" />
                <span className="font-semibold text-gray-800 text-sm">Query Mode</span>
                <span className="text-[10px] bg-orange-100 text-orange-700 border border-orange-200 rounded px-1.5 py-0.5 font-bold">
                  {isPremium ? 'PREMIUM' : isPro ? 'PRO' : 'ADMIN'}
                </span>
              </div>
              <span className="text-xs text-gray-500 hidden sm:block">
                Field names + operators · compare to a number or another field · AND / OR · ( ) grouping · Ctrl+Enter to run
              </span>
            </div>

            {/* Textarea */}
            <div className="p-4 flex flex-col flex-1">
              <textarea
                ref={queryTextareaRef}
                value={queryText}
                onChange={handleQueryChange}
                onKeyDown={handleQueryKeyDown}
                placeholder={`market_cap > 1000 AND\nsector = 'Materials' AND\ntotal_equity > total_debt AND\n(roe > 10 OR roce > 10)`}
                rows={8}
                className="w-full flex-1 font-mono text-sm bg-gray-50 border border-gray-200 rounded-lg p-3
                           text-gray-800 placeholder-gray-400 focus:outline-none focus:ring-2
                           focus:ring-orange-300 focus:border-orange-400 resize-none leading-relaxed"
                spellCheck={false}
                autoCapitalize="off"
                autoCorrect="off"
              />

              {/* Actions row */}
              <div className="flex items-center gap-2 mt-3 flex-wrap">
                <button
                  onClick={() => runQueryScreen(1)}
                  disabled={queryLoading || !queryText.trim()}
                  className="flex items-center gap-2 px-4 py-2 bg-orange-500 hover:bg-orange-600
                             disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm
                             font-semibold rounded-lg transition-colors"
                >
                  {queryLoading
                    ? <RefreshCw className="w-4 h-4 animate-spin" />
                    : <Play className="w-4 h-4" />
                  }
                  {queryLoading ? 'Running…' : 'Run Query'}
                </button>
                <button
                  onClick={() => { setQueryText(''); setQueryError(null); setResults([]); setUnevaluable([]); setTotal(0); setRan(false) }}
                  className="flex items-center gap-1.5 px-3 py-2 text-sm text-gray-500 hover:text-gray-700
                             border border-gray-200 rounded-lg transition-colors"
                >
                  <X className="w-3.5 h-3.5" />
                  Clear
                </button>
                {user && queryText.trim() && (
                  <button
                    onClick={() => setShowQuerySaveModal(true)}
                    className="flex items-center gap-1.5 px-3 py-2 text-sm text-orange-600 hover:text-orange-700
                               border border-orange-200 hover:border-orange-400 bg-orange-50 rounded-lg transition-colors font-medium"
                  >
                    <Bookmark className="w-3.5 h-3.5" />
                    Save Query
                  </button>
                )}
                {user && (
                  <button
                    onClick={() => { setShowQueryMyScreens(v => !v); if (!showQueryMyScreens) loadMyScreens() }}
                    className={cn(
                      'flex items-center gap-1.5 px-3 py-2 text-sm border rounded-lg font-medium transition-colors',
                      showQueryMyScreens
                        ? 'bg-orange-50 border-orange-300 text-orange-700'
                        : 'bg-white border-gray-300 text-gray-700 hover:bg-gray-50'
                    )}
                  >
                    <Eye className="w-3.5 h-3.5" /> My Queries
                  </button>
                )}
                {ran && !queryLoading && total > 0 && (
                  <span className="ml-auto text-xs text-gray-500">
                    {total.toLocaleString()} result{total !== 1 ? 's' : ''}
                  </span>
                )}
              </div>

              {/* My Queries panel */}
              {showQueryMyScreens && user && (
                <div className="border-t border-orange-100 pt-3 mt-3">
                  <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide mb-2">Saved Queries</p>
                  {myScreens.filter(s => s.query_text).length === 0 ? (
                    <p className="text-sm text-gray-400">No saved queries yet. Write a query and click &quot;Save Query&quot;.</p>
                  ) : (
                    <div className="space-y-1.5">
                      {myScreens.filter(s => s.query_text).map(s => (
                        <div key={s.id} className="flex items-center gap-2 group">
                          <button
                            onClick={() => loadSavedQuery(s)}
                            className="flex-1 text-left px-3 py-2 rounded-lg border border-gray-200
                                       hover:border-orange-300 hover:bg-orange-50 transition-colors">
                            <span className="text-sm font-medium text-gray-800">{s.name}</span>
                            {s.description && <p className="text-xs text-gray-400 mt-0.5">{s.description}</p>}
                          </button>
                          <button
                            onClick={() => handleDeleteScreen(s.id)}
                            title="Delete"
                            className="p-1.5 text-gray-400 hover:text-red-500 opacity-0 group-hover:opacity-100 transition-opacity">
                            <Trash2 className="w-4 h-4" />
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {/* Error banner */}
              {queryError && (() => {
                const presentation =
                  QUERY_ERROR_PRESENTATION[queryError.code] ?? DEFAULT_QUERY_ERROR
                return (
                  <div className="flex items-start gap-2 mt-3 p-3 bg-red-50 border border-red-200 rounded-lg">
                    <AlertCircle className="w-4 h-4 text-red-500 flex-shrink-0 mt-0.5" />
                    <div>
                      <p className="text-sm font-semibold text-red-700">{presentation.title}</p>
                      <p className="text-sm text-red-600 mt-0.5">{queryError.message}</p>
                      {presentation.checkFields && (
                        <p className="text-xs text-red-400 mt-1">
                          Check the Field Reference panel on the right for valid field names.
                        </p>
                      )}
                    </div>
                  </div>
                )
              })()}
            </div>
          </div>

        </div>

        {/* ── Field Reference sidebar ── */}
        <div className="hidden lg:flex lg:w-72 flex-shrink-0 flex-col">
          <div className="bg-white border border-gray-200 rounded-xl shadow-sm overflow-hidden flex flex-col">
            {/* Header */}
            <div className="flex items-center justify-between px-4 py-3 border-b border-gray-100">
              <div className="flex items-center gap-2">
                <FileText className="w-4 h-4 text-gray-500" />
                <span className="font-semibold text-gray-700 text-sm">Field Reference</span>
                {queryFields.length > 0 && (
                  <span className="text-xs text-gray-400">{queryFields.length} fields</span>
                )}
              </div>
              <button
                onClick={downloadFieldRefCSV}
                disabled={queryFields.length === 0}
                className="flex items-center gap-1.5 text-xs text-gray-500 hover:text-gray-700
                           disabled:opacity-40 border border-gray-200 rounded px-2 py-1 transition-colors"
              >
                <Download className="w-3 h-3" />
                CSV
              </button>
            </div>

            {/* Search */}
            <div className="px-3 py-2 border-b border-gray-100">
              <div className="relative">
                <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-gray-400" />
                <input
                  type="text"
                  value={queryFieldSearch}
                  onChange={e => setQueryFieldSearch(e.target.value)}
                  placeholder="Search fields…"
                  className="w-full pl-7 pr-3 py-1.5 text-xs border border-gray-200 rounded-lg
                             focus:outline-none focus:ring-2 focus:ring-orange-200"
                />
              </div>
            </div>

            {/* Fields list — fills remaining height, scrollable */}
            <div className="overflow-y-auto" style={{ maxHeight: 'calc(100vh - 280px)' }}>
              {queryFields.length === 0 ? (
                <div className="px-4 py-6 text-center text-sm text-gray-400">
                  {queryFieldsError ? (
                    <div className="space-y-2">
                      <p className="text-red-500">Failed to load fields.</p>
                      <button
                        onClick={() => loadQueryFields(true)}
                        className="text-xs text-orange-600 hover:underline"
                      >
                        Retry
                      </button>
                    </div>
                  ) : (
                    'Loading field reference…'
                  )}
                </div>
              ) : (() => {
                const search = queryFieldSearch.toLowerCase()
                const filtered = queryFields.filter(f =>
                  !search ||
                  f.key.includes(search) ||
                  f.label.toLowerCase().includes(search) ||
                  f.category.toLowerCase().includes(search) ||
                  f.aliases.some(a => a.includes(search))
                )
                // Group by category
                const byCategory: Record<string, QueryFieldRef[]> = {}
                filtered.forEach(f => {
                  ;(byCategory[f.category] = byCategory[f.category] || []).push(f)
                })

                return Object.entries(byCategory).map(([cat, fields]) => (
                  <div key={cat}>
                    <div className="px-3 py-1.5 text-[10px] font-bold text-gray-400 uppercase tracking-wider
                                    bg-gray-50 border-b border-gray-100 sticky top-0">
                      {cat}
                    </div>
                    {fields.map(f => (
                      <div
                        key={f.key}
                        className="flex items-start justify-between px-3 py-2 hover:bg-orange-50
                                   border-b border-gray-50 group cursor-pointer"
                        onClick={() => insertFieldAtCursor(f.key)}
                        title={`Click to insert "${f.key}" into query`}
                      >
                        <div className="flex-1 min-w-0">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <code className="text-[11px] font-mono font-semibold text-orange-700 bg-orange-50
                                             px-1 py-0.5 rounded border border-orange-100">{f.key}</code>
                            {f.unit && (
                              <span className="text-[10px] text-gray-400">{f.unit}</span>
                            )}
                            {f.type === 'text' && (
                              <span className="text-[9px] font-medium text-purple-600 bg-purple-50
                                               border border-purple-100 rounded px-1 py-0.5"
                                    title="Text field — use = or != with a quoted value, e.g. sector = 'Materials'">
                                = &apos;text&apos;
                              </span>
                            )}
                            {f.type === 'boolean' && (
                              <span className="text-[9px] font-medium text-emerald-600 bg-emerald-50
                                               border border-emerald-100 rounded px-1 py-0.5"
                                    title="True/false field — use = true or = false (or just the field name to mean true)">
                                = true/false
                              </span>
                            )}
                          </div>
                          <p className="text-[11px] text-gray-600 mt-0.5 truncate">{f.label}</p>
                        </div>
                        <span className="ml-2 flex-shrink-0 opacity-0 group-hover:opacity-100 text-[10px]
                                         text-orange-600 font-medium transition-opacity">
                          +
                        </span>
                      </div>
                    ))}
                  </div>
                ))
              })()}
            </div>
          </div>
        </div>
      </div>
      )}

      {/* ── Manual Filter Mode (Left Column) ────────────────────── */}
      <div className={screenerMode === 'manual' ? 'space-y-4 flex-1' : 'hidden'}>

      {/* Filter builder — manual mode only [MOVED TO TOP] */}
      {screenerMode === 'manual' && <div className="bg-white border-2 border-blue-200 rounded-xl p-4 space-y-3 shadow-sm hover:shadow-md transition-shadow">
        <div className="flex items-center justify-between px-3 py-2 -mx-4 -mt-4 mb-2 bg-blue-50 border-l-4 border-blue-500 rounded-t-lg">
          <h2 className="font-semibold text-gray-800 text-sm flex items-center gap-2">
            <SlidersHorizontal className="w-4 h-4 text-blue-600" />
            Filters
          </h2>
          <div className="flex items-center gap-3">
            {filters.length > 0 && (
              <button onClick={clearAll}
                className="flex items-center gap-1 text-sm text-gray-400 hover:text-gray-600">
                <X className="w-3.5 h-3.5" /> Clear
              </button>
            )}
            <button onClick={addFilter}
              className="flex items-center gap-1 text-sm text-blue-600 hover:text-blue-700 font-medium">
              <Plus className="w-4 h-4" /> Add Filter
            </button>
          </div>
        </div>

        {/* Market Cap Tier quick filter */}
        <div className="flex items-center gap-2 flex-wrap pb-2 border-b border-gray-100">
          <span className="text-xs font-medium text-gray-500 whitespace-nowrap">Market Cap</span>
          <div className="flex gap-1 flex-wrap">
            {(Object.keys(CAP_TIER_LABELS) as CapTierKey[]).map(t => (
              <button key={t} onClick={() => applyCapTier(t)}
                className={`px-2.5 py-1 text-xs font-semibold rounded-md border transition-colors ${
                  derivedCapTier === t
                    ? 'bg-blue-600 text-white border-blue-600'
                    : 'bg-white text-gray-600 border-gray-200 hover:border-blue-400 hover:text-blue-600'
                }`}>
                {CAP_TIER_LABELS[t]}
              </button>
            ))}
          </div>
        </div>

        {filters.length === 0 && (
          <p className="text-sm text-gray-400 py-2">
            No filters — click "Add Filter" to start or select a Quick Screen below
          </p>
        )}

        {filters.map(f => {
          const meta   = allFields.find(x => x.key === f.field)
          // An UNKNOWN field type is not a text field.
          //
          // The field list and the preset list load as two independent
          // promises. When presets won that race, applyPresetDirect set the
          // filters while allFields was still empty, every field resolved to
          // 'text' here, and 'gte' is not a valid text operator -- so the
          // correction below rewrote the preset's operator to 'eq' and
          // PERSISTED it. By the time the field list arrived, 'eq' was a
          // valid number operator, so nothing ever put it back.
          //
          // That is why every preset opened reading "=" and returned nothing:
          // market_cap = 50 matches a company capitalised at exactly fifty
          // million dollars.
          //
          // So the fallback is only for a field we have metadata for and do
          // not recognise. While the metadata is missing we render the
          // number operators, which every preset filter uses, and correct
          // nothing.
          const ftype  = meta?.type ?? (allFields.length ? 'text' : 'number')
          const ops    = OPERATORS[ftype] ?? OPERATORS.text
          const isBool = ftype === 'boolean'
          const isText = ftype === 'text'

          return (
            <div key={f.id} className="flex items-center gap-2 flex-wrap">

              {/* Field selector — grouped by category */}
              <select value={f.field}
                onChange={e => updateFilter(f.id, 'field', e.target.value)}
                className="text-sm border border-gray-300 rounded-lg px-2 py-1.5 bg-white
                           focus:outline-none focus:ring-2 focus:ring-blue-500 max-w-[220px]">
                {Object.entries(fieldsByCategory).map(([cat, fields]) => (
                  <optgroup key={cat} label={cat}>
                    {fields.map(fi => (
                      <option key={fi.key} value={fi.key}>{fi.label}</option>
                    ))}
                  </optgroup>
                ))}
              </select>

              {/* Operator — the stored value, not a guess corrected in
                  render. If it is genuinely invalid for this field's type,
                  the effect above fixes it once the metadata is loaded. */}
              <select value={operatorFor(f)}
                onChange={e => updateFilter(f.id, 'operator', e.target.value)}
                className="text-sm border border-gray-300 rounded-lg px-2 py-1.5 bg-white
                           focus:outline-none focus:ring-2 focus:ring-blue-500 w-16">
                {ops.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
              </select>

              {/* Value */}
              {isBool ? (
                <select value={f.value}
                  onChange={e => updateFilter(f.id, 'value', e.target.value)}
                  className="text-sm border border-gray-300 rounded-lg px-2 py-1.5 bg-white
                             focus:outline-none focus:ring-2 focus:ring-blue-500">
                  <option value="true">Yes</option>
                  <option value="false">No</option>
                </select>
              ) : isText && f.field === 'sector' ? (
                <select value={f.value}
                  onChange={e => updateFilter(f.id, 'value', e.target.value)}
                  className="text-sm border border-gray-300 rounded-lg px-2 py-1.5 bg-white
                             focus:outline-none focus:ring-2 focus:ring-blue-500">
                  <option value="">Select…</option>
                  {SECTORS.map(s => <option key={s} value={s}>{s}</option>)}
                </select>
              ) : (
                <div className="flex items-center gap-1">
                  <input type={isText ? 'text' : 'number'}
                    value={f.value}
                    onChange={e => updateFilter(f.id, 'value', e.target.value)}
                    placeholder={meta?.unit ? `Value (${meta.unit})` : 'Value'}
                    className="text-sm border border-gray-300 rounded-lg px-2 py-1.5 w-28
                               focus:outline-none focus:ring-2 focus:ring-blue-500"
                  />
                  {meta?.unit && (
                    <span className="text-xs text-gray-400">{meta.unit}</span>
                  )}
                </div>
              )}

              <button onClick={() => removeFilter(f.id)}
                className="text-gray-400 hover:text-red-500 p-1">
                <Trash2 className="w-4 h-4" />
              </button>
            </div>
          )
        })}

        <div className="pt-2 flex items-center gap-3 flex-wrap">
          <button onClick={() => runScreen(1)} disabled={loading}
            className="flex items-center gap-2 px-4 py-2 bg-blue-600 text-white text-sm font-semibold
                       rounded-lg hover:bg-blue-700 transition-colors disabled:opacity-60">
            <Play className="w-4 h-4" />
            {loading ? 'Running…' : 'Run Screen'}
          </button>
          {user && filters.length > 0 && (
            <button
              onClick={() => setShowSaveModal(true)}
              className="flex items-center gap-1.5 px-3 py-2 text-sm border border-gray-300 rounded-lg
                         bg-white hover:bg-gray-50 text-gray-700 font-medium">
              <Bookmark className="w-4 h-4" /> Save Screen
            </button>
          )}
          {user && (
            <button
              onClick={() => { setShowMyScreens(v => !v); if (!showMyScreens) loadMyScreens() }}
              className={cn(
                'flex items-center gap-1.5 px-3 py-2 text-sm border rounded-lg font-medium transition-colors',
                showMyScreens
                  ? 'bg-blue-50 border-blue-300 text-blue-700'
                  : 'bg-white border-gray-300 text-gray-700 hover:bg-gray-50'
              )}>
              <Eye className="w-4 h-4" /> My Screens
            </button>
          )}
          {ran && !loading && !screenError && (
            <span className="text-sm text-gray-500">
              {total.toLocaleString()} stocks matched
            </span>
          )}
        </div>

        {screenError && (
          <div className="mt-3 flex items-start gap-2 p-3 bg-amber-50 border border-amber-200 rounded-lg">
            <AlertCircle className="w-4 h-4 text-amber-500 flex-shrink-0 mt-0.5" />
            <div>
              <p className="text-sm font-semibold text-amber-800">{screenError}</p>
              <p className="text-xs text-amber-600 mt-0.5">
                Use <span className="font-semibold">Add Filter</span>, pick a Market Cap band,
                or choose a Quick Screen below.
              </p>
            </div>
          </div>
        )}

        {/* My Screens panel */}
        {showMyScreens && user && (
          <div className="border-t border-gray-100 pt-3 mt-1">
            <p className="text-xs font-semibold text-gray-500 uppercase tracking-wide mb-2">My Saved Screens</p>
            {myScreens.length === 0 ? (
              <p className="text-sm text-gray-400">No saved screens yet. Run a screen and click &quot;Save Screen&quot;.</p>
            ) : (
              <div className="space-y-2">
                {myScreens.map(s => (
                  <div key={s.id} className="flex items-center gap-2 group">
                    <button
                      onClick={() => loadSavedScreen(s)}
                      className="flex-1 text-left px-3 py-2 rounded-lg border border-gray-200
                                 hover:border-blue-300 hover:bg-blue-50 transition-colors">
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-medium text-gray-800">{s.name}</span>
                        {s.is_public
                          ? <span className="text-[10px] px-1.5 py-0.5 rounded bg-green-100 text-green-700 font-semibold">Public</span>
                          : <span className="text-[10px] px-1.5 py-0.5 rounded bg-gray-100 text-gray-500 font-semibold">Private</span>
                        }
                      </div>
                      {s.description && <p className="text-xs text-gray-400 mt-0.5">{s.description}</p>}
                    </button>
                    <button
                      onClick={() => handleUpdateScreen(s.id, { is_public: !s.is_public })}
                      title={s.is_public ? 'Make private' : 'Make public'}
                      className="p-1.5 text-gray-400 hover:text-blue-600 opacity-0 group-hover:opacity-100 transition-opacity">
                      {s.is_public ? <EyeOff className="w-4 h-4" /> : <Globe className="w-4 h-4" />}
                    </button>
                    <button
                      onClick={() => handleDeleteScreen(s.id)}
                      title="Delete"
                      className="p-1.5 text-gray-400 hover:text-red-500 opacity-0 group-hover:opacity-100 transition-opacity">
                      <Trash2 className="w-4 h-4" />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>}


      {/* Upgrade modal — Pro */}
      {upgradeForTier === 'pro' && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 px-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-sm p-6 text-center">
            <div className="w-12 h-12 bg-blue-100 rounded-full flex items-center justify-center mx-auto mb-4">
              <Lock className="w-6 h-6 text-blue-600" />
            </div>
            <h2 className="text-lg font-bold text-slate-900 mb-2">Pro Screen</h2>
            <p className="text-sm text-slate-500 mb-5">
              This is a <span className="font-semibold text-blue-600">Pro screen</span>.
              Upgrade to Pro or Premium to unlock it, plus CSV export and more advanced screens.
            </p>
            <div className="flex gap-3">
              <button onClick={() => setUpgradeForTier(null)}
                className="flex-1 px-4 py-2 text-sm border border-slate-200 rounded-lg text-slate-600 hover:bg-slate-50">
                Maybe later
              </button>
              <Link href="/pricing" onClick={() => setUpgradeForTier(null)}
                className="flex-1 px-4 py-2 text-sm bg-blue-600 hover:bg-blue-700 text-white rounded-lg font-semibold">
                Upgrade to Pro
              </Link>
            </div>
          </div>
        </div>
      )}

      {/* Upgrade modal — Premium */}
      {upgradeForTier === 'premium' && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 px-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-sm p-6 text-center">
            <div className="w-12 h-12 bg-purple-100 rounded-full flex items-center justify-center mx-auto mb-4">
              <Lock className="w-6 h-6 text-purple-600" />
            </div>
            <h2 className="text-lg font-bold text-slate-900 mb-2">Premium Screen</h2>
            <p className="text-sm text-slate-500 mb-5">
              This is a <span className="font-semibold text-purple-600">Premium screen</span>.
              Upgrade to Premium to unlock advanced ASX insights — AI Ranked screens, Mining Value, A-REIT Income, Franking Optimiser and more.
            </p>
            <div className="flex gap-3">
              <button onClick={() => setUpgradeForTier(null)}
                className="flex-1 px-4 py-2 text-sm border border-slate-200 rounded-lg text-slate-600 hover:bg-slate-50">
                Maybe later
              </button>
              <Link href="/pricing" onClick={() => setUpgradeForTier(null)}
                className="flex-1 px-4 py-2 text-sm bg-purple-600 hover:bg-purple-700 text-white rounded-lg font-semibold">
                Upgrade to Premium
              </Link>
            </div>
          </div>
        </div>
      )}

      {/* Save Screen modal */}
      {showSaveModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 px-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md p-6">
            <div className="flex items-center justify-between mb-4">
              <h2 className="text-lg font-bold text-gray-900">Save Screen</h2>
              <button onClick={() => setShowSaveModal(false)} className="text-gray-400 hover:text-gray-600">
                <X className="w-5 h-5" />
              </button>
            </div>
            <div className="space-y-4">
              <div>
                <label className="text-sm font-medium text-gray-700 block mb-1">Name *</label>
                <input
                  value={saveName}
                  onChange={e => setSaveName(e.target.value)}
                  placeholder="e.g. High Yield Franked Miners"
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm
                             focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
              </div>
              <div>
                <label className="text-sm font-medium text-gray-700 block mb-1">Description (optional)</label>
                <textarea
                  value={saveDesc}
                  onChange={e => setSaveDesc(e.target.value)}
                  placeholder="What does this screen look for?"
                  rows={2}
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm
                             focus:outline-none focus:ring-2 focus:ring-blue-500 resize-none"
                />
              </div>
              <div className="flex items-center gap-3">
                <button
                  onClick={() => setSavePublic(v => !v)}
                  className={cn(
                    'flex items-center gap-2 px-3 py-2 rounded-lg border text-sm font-medium transition-colors',
                    savePublic
                      ? 'bg-green-50 border-green-300 text-green-700'
                      : 'bg-gray-50 border-gray-300 text-gray-600'
                  )}>
                  {savePublic ? <Globe className="w-4 h-4" /> : <EyeOff className="w-4 h-4" />}
                  {savePublic ? 'Public — visible to Premium members' : 'Private — only you'}
                </button>
              </div>
              <p className="text-xs text-gray-400">
                {filters.filter(f => f.value !== '').length} filter{filters.filter(f => f.value !== '').length !== 1 ? 's' : ''} will be saved
              </p>
            </div>
            <div className="flex gap-3 mt-6">
              <button onClick={() => setShowSaveModal(false)}
                className="flex-1 px-4 py-2 text-sm border border-gray-200 rounded-lg text-gray-600 hover:bg-gray-50">
                Cancel
              </button>
              <button
                onClick={handleSaveScreen}
                disabled={saving || !saveName.trim()}
                className="flex-1 px-4 py-2 text-sm bg-blue-600 hover:bg-blue-700 text-white
                           rounded-lg font-semibold disabled:opacity-60">
                {saving ? 'Saving…' : 'Save Screen'}
              </button>
            </div>
          </div>
        </div>
      )}


      </div>

      {/* Browse Sectors Sidebar — Manual Mode Only */}
      {screenerMode === 'manual' && (
        <div className="hidden lg:block lg:w-64 flex-shrink-0">
          <BrowseSectors onSectorSelect={handleSectorSelect} selectedSector={selectedSector} />
        </div>
      )}
      </div>

      {/* ── Results table — manual + query modes ── */}
      {(screenerMode === 'manual' || screenerMode === 'query') && results.length > 0 && (
        <div className="bg-white border border-gray-200 rounded-xl overflow-hidden">

          {/* Free-tier cap banner */}
          {isCapped && (
            <div className="flex items-center justify-between px-4 py-2.5 bg-amber-50 border-b border-amber-200">
              <span className="text-sm text-amber-800">
                <span className="font-semibold">Free plan:</span> showing first 500 stocks.
                Upgrade to <span className="font-semibold">Pro or Premium</span> to see all results and export to CSV.
              </span>
              <Link href="/pricing"
                className="flex-shrink-0 ml-4 px-3 py-1 text-xs font-semibold rounded-lg
                           bg-amber-500 text-white hover:bg-amber-600 transition-colors">
                Upgrade →
              </Link>
            </div>
          )}

          {resultsStale && screenerMode === 'manual' && (
            <div className="flex items-center gap-2 px-4 py-2 bg-amber-50 border-b border-amber-200 text-xs text-amber-700 font-medium">
              <RefreshCw className="w-3.5 h-3.5 shrink-0" />
              Filters changed — click <button onClick={() => runScreen(1)} className="underline font-semibold hover:text-amber-900">Run Screen</button> to apply them.
            </div>
          )}

          {/* Some members cannot be placed in this ordering. They are still
              here — after every ranked company — and saying so is the whole
              point: the API has reported this since the ordering contract
              shipped and the page read neither field, so a screen sorted by
              a metric nobody has rendered as "No stocks match your filters"
              over a non-zero count. */}
          {excluded && excluded.count > 0 && (
            <div className="flex items-start gap-2 px-4 py-2.5 bg-slate-50 border-b border-slate-200">
              <Info className="w-4 h-4 text-slate-400 shrink-0 mt-0.5" />
              <p className="text-xs text-slate-600">
                {excluded.count >= total ? (
                  <>
                    <span className="font-semibold text-slate-700">
                      None of these {total.toLocaleString()} companies can be ranked by{' '}
                      {allFields.find(f => f.key === excluded.metric)?.label ?? excluded.metric}.
                    </span>{' '}
                    That metric is unavailable for every one of them, so the rows below are
                    in code order rather than ranked. They still match your filters — choose
                    another sort column to rank them.
                  </>
                ) : (
                  <>
                    <span className="font-semibold text-slate-700">
                      {excluded.count.toLocaleString()} of {total.toLocaleString()} companies
                      cannot be ranked by{' '}
                      {allFields.find(f => f.key === excluded.metric)?.label ?? excluded.metric}.
                    </span>{' '}
                    They match your filters and are listed after the ranked ones, not dropped.
                  </>
                )}
              </p>
            </div>
          )}

          <div className="flex items-center justify-between px-4 py-2.5 border-b border-gray-200 bg-gray-50">
            <span className="text-sm font-semibold text-gray-700">
              {total.toLocaleString()} results
              {screenerMode === 'manual' && filters.length > 0 && (
                <span className="text-gray-400 font-normal"> · {filters.length} filter{filters.length > 1 ? 's' : ''}</span>
              )}
            </span>
            <div className="flex items-center gap-2">
              {isPro ? (
                <button
                  onClick={handleExport}
                  disabled={exporting}
                  title="Download CSV (max 5,000 rows)"
                  className="flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg border border-gray-300
                             text-gray-600 hover:border-blue-400 hover:text-blue-600 disabled:opacity-50
                             transition-colors font-medium bg-white">
                  <Download className="w-3.5 h-3.5" />
                  {exporting ? 'Exporting…' : 'Export CSV'}
                </button>
              ) : (
                <button
                  disabled
                  title="Export CSV — Pro or Premium plan required"
                  className="flex items-center gap-1.5 px-3 py-1.5 text-sm rounded-lg border border-gray-200
                             text-gray-400 cursor-not-allowed opacity-60 font-medium bg-gray-50">
                  <Download className="w-3.5 h-3.5" />
                  Export CSV
                  <Lock className="w-3 h-3" />
                </button>
              )}
              <ColumnPicker visibleKeys={visibleKeys} onChange={setVisibleKeys} />
            </div>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="bg-gray-50 border-b border-gray-200">
                <tr>
                  {visibleCols.map(col => (
                    <th key={col.key as string}
                      onClick={() => { if (col.sortKey) handleSortAndRun(col) }}
                      className={cn(
                        'px-3 py-2 text-xs font-semibold text-gray-500 uppercase tracking-wide whitespace-nowrap',
                        col.align === 'right' ? 'text-right' : 'text-left',
                        col.sortKey && 'cursor-pointer hover:text-gray-800',
                        sortBy === col.sortKey && 'text-blue-600',
                      )}>
                      {col.label} <SortIcon col={col} />
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-100">
                {results.map(r => (
                  <tr key={r.asx_code} className="hover:bg-blue-50 transition-colors">
                    {visibleCols.map(col => (
                      <td key={col.key as string}
                        className={cn('px-3 py-2.5',
                          col.align === 'right' ? 'text-right' : 'text-left')}>
                        {col.render(r)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {/* Pagination */}
          <div className="flex items-center justify-between px-4 py-3 border-t border-gray-200 bg-gray-50">
            <span className="text-sm text-gray-500">
              Page {page} of {totalPages}
            </span>
            <div className="flex gap-2">
              <button
                onClick={() => screenerMode === 'query' ? runQueryScreen(page - 1) : runScreen(page - 1)}
                disabled={page <= 1 || loading || queryLoading}
                className="flex items-center gap-1 px-3 py-1.5 text-sm rounded-lg border border-gray-300
                           disabled:opacity-40 hover:bg-white font-medium text-gray-600">
                <ChevronLeft className="w-4 h-4" /> Prev
              </button>
              <button
                onClick={() => screenerMode === 'query' ? runQueryScreen(page + 1) : runScreen(page + 1)}
                disabled={page >= totalPages || loading || queryLoading}
                className="flex items-center gap-1 px-3 py-1.5 text-sm rounded-lg border border-gray-300
                           disabled:opacity-40 hover:bg-white font-medium text-gray-600">
                Next <ChevronRight className="w-4 h-4" />
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Empty state — manual + query modes */}
      {(screenerMode === 'manual' || screenerMode === 'query') && ran && !loading && !queryLoading && results.length === 0 && !queryError && (
        <div className="text-center py-12 bg-white border border-gray-200 rounded-xl">
          {unevaluable.length > 0 ? (
            /* Not an empty result — an unanswerable one. The sidecar has
               always recorded why; until now the page threw it away and
               rendered the same "no stocks match" as an honest empty screen.
               Ten of thirty-one preset screens looked like this. */
            <div className="max-w-xl mx-auto px-6 text-left">
              <p className="text-gray-700 font-semibold text-center">
                This screen cannot be answered.
              </p>
              <p className="text-sm text-gray-500 mt-1 text-center">
                {unevaluable.length === 1 ? 'One filter uses data that is' : 'Some filters use data that is'}
                {' '}unavailable for every company, so no result is possible —
                this is not the same as nothing matching.
              </p>
              <ul className="mt-4 space-y-2">
                {unevaluable.map(u => (
                  <li key={u.field}
                      className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2">
                    <p className="text-sm font-medium text-amber-900">{u.label}</p>
                    <p className="text-xs text-amber-800 mt-0.5">
                      {u.reason
                        ? u.reason
                        : 'Not computed for any company in the universe.'}
                    </p>
                    <p className="text-[11px] text-amber-700/80 mt-1 font-mono">
                      {u.affected.toLocaleString()} of {u.universe.toLocaleString()} companies
                      {u.state ? ` · ${u.state}` : ''}{u.cause ? ` · ${u.cause}` : ''}
                    </p>
                  </li>
                ))}
              </ul>
              <p className="text-xs text-gray-400 mt-4 text-center">
                Remove {unevaluable.length === 1 ? 'that filter' : 'those filters'} to run the rest of this screen.
              </p>
            </div>
          ) : total > 0 ? (
            /* Members exist and none of them came back. That is never "no
               stocks match" — it is this page failing to show what the count
               above it is counting, and it is exactly how the unrankable-sort
               defect presented: "9 stocks matched" over "No stocks match your
               filters". The cause is fixed upstream; this branch exists so
               the two numbers can never again contradict each other silently. */
            <>
              <p className="text-gray-700 font-semibold">
                {total.toLocaleString()} {total === 1 ? 'company matches' : 'companies match'}, but
                none could be shown on this page.
              </p>
              <p className="text-sm text-gray-500 mt-1">
                This is a display fault, not an empty result. Try page 1, or a different sort column.
              </p>
            </>
          ) : (
            <>
              <p className="text-gray-500 font-medium">No stocks match your {screenerMode === 'query' ? 'query' : 'filters'}.</p>
              <p className="text-sm text-gray-400 mt-1">Try relaxing the criteria.</p>
            </>
          )}
        </div>
      )}

      {/* Save Query modal — outside all hidden divs so it renders in query mode */}
      {/* Save AI screen modal */}
      {showAiSaveModal && nlResult && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 px-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md p-6">
            <div className="flex items-center justify-between mb-4">
              <div className="flex items-center gap-2">
                <Sparkles className="w-5 h-5 text-blue-500" />
                <h2 className="text-lg font-bold text-gray-900">Save Screen</h2>
              </div>
              <button onClick={() => setShowAiSaveModal(false)} className="text-gray-400 hover:text-gray-600">
                <X className="w-5 h-5" />
              </button>
            </div>
            <div className="space-y-4">
              <div>
                <label className="text-sm font-medium text-gray-700 block mb-1">Name *</label>
                <input
                  value={aiSaveName}
                  onChange={e => setAiSaveName(e.target.value)}
                  onKeyDown={e => { if (e.key === 'Enter') handleSaveAiQuery() }}
                  placeholder="e.g. Profitable miners under $1B"
                  autoFocus
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm
                             focus:outline-none focus:ring-2 focus:ring-blue-400"
                />
              </div>
              <div>
                <label className="text-sm font-medium text-gray-700 block mb-1">Description (optional)</label>
                <textarea
                  value={aiSaveDesc}
                  onChange={e => setAiSaveDesc(e.target.value)}
                  placeholder={nlResult.interpretation || 'What does this screen look for?'}
                  rows={2}
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm
                             focus:outline-none focus:ring-2 focus:ring-blue-400 resize-none"
                />
              </div>
              <div className="flex items-center gap-3">
                <button
                  onClick={() => setAiPublic(v => !v)}
                  className={cn(
                    'flex items-center gap-2 px-3 py-2 rounded-lg border text-sm font-medium transition-colors',
                    aiPublic
                      ? 'bg-green-50 border-green-300 text-green-700'
                      : 'bg-gray-50 border-gray-300 text-gray-600'
                  )}>
                  {aiPublic ? <Globe className="w-4 h-4" /> : <EyeOff className="w-4 h-4" />}
                  {aiPublic ? 'Public — visible to Premium members' : 'Private — only you'}
                </button>
              </div>
              <div className="bg-blue-50 border border-blue-100 rounded-lg px-3 py-2">
                <p className="text-xs text-blue-700">
                  Saves the {nlResult.filters.length} filter{nlResult.filters.length !== 1 ? 's' : ''} the
                  AI produced, so it re-runs instantly and always returns the same screen.
                </p>
                <p className="text-[10px] text-blue-400 mt-0.5 font-mono truncate">{nlQuery.trim()}</p>
              </div>
            </div>
            <div className="flex gap-3 mt-6">
              <button onClick={() => setShowAiSaveModal(false)}
                className="flex-1 px-4 py-2 text-sm border border-gray-200 rounded-lg text-gray-600 hover:bg-gray-50">
                Cancel
              </button>
              <button
                onClick={handleSaveAiQuery}
                disabled={!aiSaveName.trim() || aiSaving}
                className="flex-1 px-4 py-2 text-sm bg-blue-600 text-white rounded-lg font-medium
                           hover:bg-blue-700 disabled:opacity-50">
                {aiSaving ? 'Saving…' : 'Save Screen'}
              </button>
            </div>
          </div>
        </div>
      )}

      {showQuerySaveModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 px-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md p-6">
            <div className="flex items-center justify-between mb-4">
              <div className="flex items-center gap-2">
                <Code2 className="w-5 h-5 text-orange-500" />
                <h2 className="text-lg font-bold text-gray-900">Save Query</h2>
              </div>
              <button onClick={() => setShowQuerySaveModal(false)} className="text-gray-400 hover:text-gray-600">
                <X className="w-5 h-5" />
              </button>
            </div>
            <div className="space-y-4">
              <div>
                <label className="text-sm font-medium text-gray-700 block mb-1">Name *</label>
                <input
                  value={querySaveName}
                  onChange={e => setQuerySaveName(e.target.value)}
                  onKeyDown={e => { if (e.key === 'Enter') handleSaveQuery() }}
                  placeholder="e.g. High Quality Compounders"
                  autoFocus
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm
                             focus:outline-none focus:ring-2 focus:ring-orange-400"
                />
              </div>
              <div>
                <label className="text-sm font-medium text-gray-700 block mb-1">Description (optional)</label>
                <textarea
                  value={querySaveDesc}
                  onChange={e => setQuerySaveDesc(e.target.value)}
                  placeholder="What does this query look for?"
                  rows={2}
                  className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm
                             focus:outline-none focus:ring-2 focus:ring-orange-400 resize-none"
                />
              </div>
              <div className="flex items-center gap-3">
                <button
                  onClick={() => setQueryPublic(v => !v)}
                  className={cn(
                    'flex items-center gap-2 px-3 py-2 rounded-lg border text-sm font-medium transition-colors',
                    queryPublic
                      ? 'bg-green-50 border-green-300 text-green-700'
                      : 'bg-gray-50 border-gray-300 text-gray-600'
                  )}>
                  {queryPublic ? <Globe className="w-4 h-4" /> : <EyeOff className="w-4 h-4" />}
                  {queryPublic ? 'Public — visible to Premium members' : 'Private — only you'}
                </button>
              </div>
              <div className="bg-orange-50 border border-orange-100 rounded-lg px-3 py-2">
                <p className="text-xs font-mono text-orange-700 truncate">{queryText.trim().split('\n')[0]}{queryText.trim().split('\n').length > 1 ? ' …' : ''}</p>
                <p className="text-[10px] text-orange-400 mt-0.5">{queryText.trim().split('\n').length} line{queryText.trim().split('\n').length !== 1 ? 's' : ''} · query mode</p>
              </div>
            </div>
            <div className="flex gap-3 mt-6">
              <button onClick={() => setShowQuerySaveModal(false)}
                className="flex-1 px-4 py-2 text-sm border border-gray-200 rounded-lg text-gray-600 hover:bg-gray-50">
                Cancel
              </button>
              <button
                onClick={handleSaveQuery}
                disabled={querySaving || !querySaveName.trim()}
                className="flex-1 px-4 py-2 text-sm bg-orange-500 hover:bg-orange-600 text-white
                           rounded-lg font-semibold disabled:opacity-60">
                {querySaving ? 'Saving…' : 'Save Query'}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  )
}
