import { Component, lazy, Suspense, useEffect, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from './api'
import Gallery from './Gallery'
import JobsPanel from './Jobs'
import './panels.css'

const Analytics = lazy(() => import('./Analytics'))

class ErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state = { error: null as Error | null }

  static getDerivedStateFromError(error: Error) {
    return { error }
  }

  render() {
    if (this.state.error) {
      return <div className="empty">页面加载失败：{String(this.state.error)}</div>
    }
    return this.props.children
  }
}

type Theme = 'dark' | 'light'
type Tab = 'gallery' | 'maintenance' | 'sync' | 'analytics'

const TABS: Array<{ key: Tab; label: string; desc: string }> = [
  { key: 'gallery', label: '画廊浏览', desc: '本地数据资产检索与 PDF 快照预览' },
  { key: 'maintenance', label: '批量管理', desc: '批量清理、备份与数据质检任务' },
  { key: 'sync', label: '云端同步', desc: '多云存储同步与配额水位监控' },
  { key: 'analytics', label: '统计大盘', desc: '资产规模、渠道分布与归档趋势' },
]

const ICONS: Record<Tab, ReactNode> = {
  gallery: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect x="3.25" y="4.25" width="17.5" height="15.5" rx="3.5" />
      <circle cx="8.6" cy="9.6" r="1.6" />
      <path d="M4.5 17.2l4.3-4.3a2 2 0 0 1 2.83 0l7.87 7.87" />
    </svg>
  ),
  maintenance: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M4 7.5h8M16.5 7.5H20M4 16.5h3.5M12 16.5h8" />
      <circle cx="14.25" cy="7.5" r="2.1" />
      <circle cx="9.75" cy="16.5" r="2.1" />
    </svg>
  ),
  sync: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M7 18.5a4.25 4.25 0 0 1-.72-8.44A5.9 5.9 0 0 1 17.6 9.4 3.7 3.7 0 0 1 17.5 18.5H7z" />
      <path d="M12 15.4v-4.2M10.2 12.9 12 11.1l1.8 1.8" />
    </svg>
  ),
  analytics: (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M4 19.5h16" />
      <rect x="5.5" y="12" width="3.4" height="5.2" rx="1.4" />
      <rect x="10.3" y="7.5" width="3.4" height="9.7" rx="1.4" />
      <rect x="15.1" y="10.2" width="3.4" height="7" rx="1.4" />
    </svg>
  ),
}

const SUN_ICON = (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
    <circle cx="12" cy="12" r="4" />
    <path d="M12 2.8v2.2M12 19v2.2M4.6 4.6l1.6 1.6M17.8 17.8l1.6 1.6M2.8 12H5M19 12h2.2M4.6 19.4l1.6-1.6M17.8 6.2l1.6-1.6" />
  </svg>
)

const MOON_ICON = (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M20 14.2A8.2 8.2 0 0 1 9.8 4a8.4 8.4 0 1 0 10.2 10.2z" />
  </svg>
)

function useTheme() {
  const [theme, setTheme] = useState<Theme>(
    () => (localStorage.getItem('fuli-theme') as Theme | null) ?? 'light',
  )
  useEffect(() => {
    document.documentElement.dataset.theme = theme
    localStorage.setItem('fuli-theme', theme)
  }, [theme])
  return [theme, setTheme] as const
}

function basename(path: string): string {
  const normalized = path.replace(/\\/g, '/').replace(/\/+$/, '')
  return normalized.slice(normalized.lastIndexOf('/') + 1)
}

export default function App() {
  const [theme, setTheme] = useTheme()
  const [tab, setTab] = useState<Tab>('gallery')
  // 记住最近一次进入的任务分组：切到画廊/统计时保持 key 不变，
  // 否则 JobsPanel 会被卸载重挂载，正在查看的日志与控制台状态全部丢失。
  const [jobGroup, setJobGroup] = useState<'maintenance' | 'sync'>('maintenance')
  useEffect(() => {
    if (tab === 'maintenance' || tab === 'sync') setJobGroup(tab)
  }, [tab])
  // 磁盘孤儿数由服务端后台扫描刷新，定期重取以显示最新统计
  const statsQuery = useQuery({
    queryKey: ['stats'],
    queryFn: api.stats,
    refetchInterval: 60_000,
  })
  const formatNumber = (value: number) => value.toLocaleString('zh-CN')
  const statText = (value: number | undefined) => (value === undefined ? '—' : formatNumber(value))
  const active = TABS.find((item) => item.key === tab) ?? TABS[0]
  const stats = statsQuery.data

  return (
    <div className="app">
      <aside className="rail">
        <div className="rail-brand" title="资源库工作台">
          <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
            <path d="M12 2.6l2.1 6.1 6.1 2.1-6.1 2.1L12 19l-2.1-6.1L3.8 10.8l6.1-2.1L12 2.6z" />
          </svg>
        </div>
        <nav className="rail-nav">
          {TABS.map((item) => (
            <button
              key={item.key}
              className={`rail-btn ${tab === item.key ? 'active' : ''}`}
              title={item.desc}
              onClick={() => setTab(item.key)}
            >
              <span className="rail-icon">{ICONS[item.key]}</span>
              <span className="rail-label">{item.label}</span>
            </button>
          ))}
        </nav>
        <div className="rail-foot">
          <button
            className="rail-theme"
            title={theme === 'dark' ? '切换到浅色模式' : '切换到深色模式'}
            onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}
          >
            {theme === 'dark' ? SUN_ICON : MOON_ICON}
          </button>
        </div>
      </aside>

      <main className="shell">
        <header className="shell-head">
          <div className="head-title">
            <h1>{active.label}</h1>
            <p
              title={stats ? `${stats.db_path}\n${stats.pdf_dir}` : undefined}
            >
              {active.desc}
              {stats ? ` · 库 ${basename(stats.db_path)} · PDF ${basename(stats.pdf_dir)}` : ''}
            </p>
          </div>

          <div className="head-stats">
            <div className="stat-chip" title={stats?.db_path}>
              <span className="stat-value">{statText(stats?.total)}</span>
              <span className="stat-label">总记录</span>
            </div>
            <div className="stat-chip">
              <span className="stat-value">{statText(stats?.has_pdf_record)}</span>
              <span className="stat-label">关联 PDF</span>
            </div>
            <div className="stat-chip">
              <span className="stat-value">{statText(stats?.sources.length)}</span>
              <span className="stat-label">来源渠道</span>
            </div>
            <div className="stat-chip">
              <span className="stat-value">{statText(stats?.categories.length)}</span>
              <span className="stat-label">内容分类</span>
            </div>
            <div className="stat-chip">
              <span className="stat-value">{statText(stats?.orphan_count)}</span>
              <span className="stat-label">磁盘孤儿</span>
            </div>
          </div>
        </header>

        <div className="shell-body">
          {tab === 'gallery' ? <Gallery /> : null}
          {tab === 'analytics' ? (
            <ErrorBoundary>
              <Suspense fallback={<div className="empty">正在加载统计大盘…</div>}>
                <Analytics theme={theme} />
              </Suspense>
            </ErrorBoundary>
          ) : null}
          <div
            className="tab-host"
            style={{ display: tab === 'maintenance' || tab === 'sync' ? 'flex' : 'none' }}
          >
            <JobsPanel key={jobGroup} group={jobGroup} />
          </div>
        </div>
      </main>
    </div>
  )
}
