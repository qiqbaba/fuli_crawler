import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  api,
  jobStreamUrl,
  type JobState,
  type ToolParam,
  type ToolSpec,
} from './api'
import Artifacts from './Artifacts'
import CloudUsage from './CloudUsage'
import R2CleanupPreview from './R2CleanupPreview'

type ParamValue = string | number | boolean
type ParamValues = Record<string, ParamValue>

const STATUS_LABEL: Record<string, string> = {
  pending: '排队中',
  running: '运行中',
  cancelling: '取消中',
  succeeded: '已完成',
  failed: '失败',
  cancelled: '已取消',
}
const TERMINAL = new Set(['succeeded', 'failed', 'cancelled'])

// 参数间的联动约束：与 registry.py 的 argv_builder 语义保持一致
const DEPENDENCIES: Record<string, Record<string, string>> = {
  'r2-download': { delete_missing: 'delete_after' },
}
// 会产生落盘文件的工具，展示「产物文件」面板
const ARTIFACT_TOOLS = new Set([
  'db-backup', 'export-links', 'pdf-dedup', 'clean-missing', 'clean-noise',
  'record-duplicates', 'fanhao', 'check-dates',
])

function defaultValues(tool: ToolSpec | null): ParamValues {
  const values: ParamValues = {}
  for (const spec of tool?.params ?? []) values[spec.name] = spec.default
  return values
}

function ParamField({
  spec, value, onChange, disabled,
}: {
  spec: ToolParam
  value: ParamValue
  onChange: (next: ParamValue) => void
  disabled: boolean
}) {
  if (spec.type === 'bool') {
    return (
      <label className={`param-field param-check ${disabled ? 'disabled' : ''}`}>
        <input
          type="checkbox"
          checked={Boolean(value)}
          disabled={disabled}
          onChange={(event) => onChange(event.target.checked)}
        />
        <span title={spec.help}>{spec.label}</span>
      </label>
    )
  }
  if (spec.type === 'select') {
    return (
      <label className="param-field">
        <span title={spec.help}>{spec.label}</span>
        <select
          value={String(value)}
          disabled={disabled}
          onChange={(event) => onChange(event.target.value)}
        >
          {spec.options.map((option) => (
            <option key={option} value={option}>{option}</option>
          ))}
        </select>
      </label>
    )
  }
  if (spec.type === 'int') {
    return (
      <label className="param-field">
        <span title={spec.help}>{spec.label}</span>
        <input
          type="number"
          min={spec.min ?? undefined}
          max={spec.max ?? undefined}
          value={Number(value)}
          disabled={disabled}
          onChange={(event) => onChange(Number(event.target.value))}
        />
      </label>
    )
  }
  return (
    <label className="param-field">
      <span title={spec.help}>{spec.label}</span>
      <input
        type="text"
        value={String(value)}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
      />
    </label>
  )
}

export default function JobsPanel({ group }: { group: 'maintenance' | 'sync' }) {
  const toolsQuery = useQuery({
    queryKey: ['tools'],
    queryFn: api.tools,
    staleTime: 5 * 60_000,
  })
  const tools = (toolsQuery.data?.tools ?? []).filter((tool) => tool.group === group)
  const grouped = useMemo(() => {
    const sections = new Map<string, ToolSpec[]>()
    for (const tool of tools) {
      const list = sections.get(tool.section) ?? []
      list.push(tool)
      sections.set(tool.section, list)
    }
    return [...sections.entries()].sort(
      ([, left], [, right]) => (left[0]?.section_order ?? 99) - (right[0]?.section_order ?? 99),
    )
  }, [tools])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const selected = tools.find((tool) => tool.id === selectedId) ?? tools[0] ?? null
  const [values, setValues] = useState<ParamValues>({})
  const [jobId, setJobId] = useState<string | null>(null)
  const [streamNonce, setStreamNonce] = useState(0)
  const [logs, setLogs] = useState<string[]>([])
  const [status, setStatus] = useState<JobState | null>(null)
  const [error, setError] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const logRef = useRef<HTMLDivElement>(null)
  const requestSeq = useRef(0)
  // 区分「用户刚提交的任务」与「从最近任务打开的旧任务」：
  // 前者即使瞬间完成也必须刷新统计，后者不应触发全量刷新。
  const justSubmitted = useRef(false)

  const jobsQuery = useQuery({
    queryKey: ['jobs'],
    queryFn: api.jobs,
    refetchInterval: 4000,
  })
  const groupToolIds = new Set(tools.map((tool) => tool.id))
  const recentJobs = (jobsQuery.data?.jobs ?? [])
    .filter((job) => groupToolIds.has(job.tool_id))
    .slice(0, 12)

  const queryClient = useQueryClient()
  const statsQuery = useQuery({
    queryKey: ['stats'],
    queryFn: api.stats,
    refetchInterval: 60_000,
  })
  const cacheQuery = useQuery({
    queryKey: ['cache-overview'],
    queryFn: api.cacheOverview,
    enabled: selected?.id === 'warmup-cache',
  })

  const previousStatus = useRef<string | null>(null)
  useEffect(() => {
    const next = status?.status ?? null
    const previous = previousStatus.current
    previousStatus.current = next
    if (!next || !TERMINAL.has(next)) return
    const submittedNow = justSubmitted.current
    if (submittedNow) {
      justSubmitted.current = false
    } else if (previous === null || TERMINAL.has(previous)) {
      // 打开历史任务时状态可能直接从 null 变为终态，不应触发全量刷新
      return
    }
    queryClient.invalidateQueries({ queryKey: ['artifacts'] })
    queryClient.invalidateQueries({ queryKey: ['cache-overview'] })
    queryClient.invalidateQueries({ queryKey: ['stats'] })
    queryClient.invalidateQueries({ queryKey: ['analytics'] })
    queryClient.invalidateQueries({ queryKey: ['records'] })
    queryClient.invalidateQueries({ queryKey: ['filter-options'] })
    queryClient.invalidateQueries({ queryKey: ['pdf-refs'] })
  }, [status?.status, queryClient])

  const currentToolId = selected?.id ?? ''
  useEffect(() => {
    setValues(defaultValues(selected))
    setError('')
  }, [currentToolId])

  useEffect(() => {
    if (!jobId) return
    let disposed = false
    let doneReceived = false
    const source = new EventSource(jobStreamUrl(jobId))
    source.onmessage = (event) => {
      try {
        const payload = JSON.parse(event.data) as { type?: string; line?: string }
        if (payload.type === 'log' && typeof payload.line === 'string') {
          const line = payload.line
          setLogs((previous) =>
            previous.length >= 2000 ? [...previous.slice(-1500), line] : [...previous, line],
          )
        }
      } catch {
        // 忽略心跳与非 JSON 数据
      }
    }
    const readState = (event: Event) => {
      try {
        const payload = JSON.parse((event as MessageEvent).data) as Partial<JobState> & { reason?: string }
        // done 帧在超时/任务被淘汰时只带 reason，不能覆盖已有状态
        if (!payload || typeof payload.status !== 'string') return
        setStatus(payload as JobState)
      } catch {
        // 忽略格式异常的状态帧
      }
    }
    source.addEventListener('status', readState)
    source.addEventListener('done', (event) => {
      doneReceived = true
      try {
        const payload = JSON.parse((event as MessageEvent).data) as {
          status?: string
          reason?: string
        }
        // 只有超时 / 任务被淘汰时 done 帧才只带 reason，不能静默关闭连接，
        // 否则控制台会一直停留在「运行中」看起来像卡死
        if (!payload.status && payload.reason) {
          setError(
            payload.reason === 'timeout'
              ? '日志流超时已断开，任务可能仍在运行；可从「最近任务」重新打开该任务'
              : '任务不存在或日志流已结束；可从「最近任务」重新打开',
          )
          if (payload.reason === 'job_not_found') {
            // 任务已被淘汰/服务已重启，不能继续显示“运行中”和可用的取消按钮
            setStatus((current) => (current ? { ...current, status: 'failed' } : current))
          }
        }
      } catch {
        // 忽略格式异常的 done 帧
      }
      readState(event)
      source.close()
    })
    source.onerror = () => {
      source.close()
      if (disposed || doneReceived) return
      setError('日志连接中断，已读取任务最新快照；可从「最近任务」重新打开该任务')
      void jobsQuery.refetch()
      void api.job(jobId).then((snapshot) => {
        if (disposed) return
        setStatus(snapshot)
        if (snapshot.logs) setLogs(snapshot.logs.slice(-2000))
      }).catch(() => {
        // 任务已被淘汰时保留当前控制台内容
      })
    }
    return () => {
      disposed = true
      source.close()
    }
  }, [jobId, streamNonce])

  useEffect(() => {
    const element = logRef.current
    if (element) element.scrollTop = element.scrollHeight
  }, [logs])

  const presets = selected?.presets

  const setParam = (name: string, next: ParamValue) => {
    setValues((previous) => {
      const updated = { ...previous, [name]: next }
      // 父开关关闭时同步清空依赖它的子参数：界面虽然灰显，但残留的
      // checked=true 会在下次重新开启父项时被悄悄带上（如 r2-download
      // 的 delete_missing 依赖 delete_after，误传 --delete-force）。
      const dependencyMap = DEPENDENCIES[selected?.id ?? ''] ?? {}
      if (!Boolean(next)) {
        for (const [child, parent] of Object.entries(dependencyMap)) {
          if (parent === name) updated[child] = false
        }
      }
      if (selected?.id === 'replace-domain' && name === 'preset' && presets) {
        const pair = presets[String(next)]
        if (pair) {
          updated.old = pair.old
          updated.new = pair.new
        }
      }
      return updated
    })
  }

  const isDisabled = (spec: ToolParam): boolean => {
    const dependency = DEPENDENCIES[selected?.id ?? '']?.[spec.name]
    if (dependency && !Boolean(values[dependency])) return true
    if (
      selected?.id === 'replace-domain' && presets &&
      (spec.name === 'old' || spec.name === 'new') &&
      presets[String(values.preset ?? '自定义')]
    ) return true
    return false
  }

  const submit = async () => {
    if (!selected) return
    setSubmitting(true)
    setError('')
    const seq = ++requestSeq.current
    try {
      const payload: Record<string, unknown> = { ...values }
      const job = await api.createJob(selected.id, payload)
      if (seq !== requestSeq.current) {
        // 请求期间用户打开了历史任务：后端已经启动该 Job，不能静默丢弃。
        // 刷新最近任务列表让用户能看到并重新打开它，避免任务在后台
        // 运行而界面毫无提示。
        void jobsQuery.refetch()
        setError(`任务已提交（${job.title}，ID ${job.id}），控制台已切换到其他任务；可从「最近任务」重新打开`)
        return
      }
      // 只有创建成功后才清空旧控制台；创建失败时保留正在观看的任务状态。
      setLogs([])
      setStatus(job)
      setJobId(job.id)
      justSubmitted.current = true
    } catch (cause) {
      if (seq === requestSeq.current) setError(String(cause))
    } finally {
      setSubmitting(false)
    }
  }

  const cancel = async () => {
    if (!jobId) return
    try {
      await api.cancelJob(jobId)
    } catch (cause) {
      setError(String(cause))
    }
  }

  const openJob = (id: string) => {
    requestSeq.current += 1
    setLogs([])
    setStatus(null)
    setError('')
    setJobId(id)
    // 重复点击当前任务时 jobId 不变，借助 nonce 强制重建 SSE 连接并回放日志
    setStreamNonce((value) => value + 1)
  }

  return (
    <div className="jobs-layout">
      <aside className="tool-list">
        <div className="panel-title">
          {group === 'maintenance' ? '批量管理工具' : '云端同步工具'} · {tools.length}
        </div>
        {toolsQuery.isError && <div className="panel-error">{String(toolsQuery.error)}</div>}
        {grouped.map(([section, list]) => (
          <div className="tool-group" key={section}>
            <div className="tool-group-title">{section} · {list.length}</div>
            {list.map((tool) => (
              <button
                key={tool.id}
                className={`tool-item ${selected?.id === tool.id ? 'active' : ''}`}
                onClick={() => setSelectedId(tool.id)}
              >
                <span className="tool-head">
                  <span className="tool-name">{tool.title}</span>
                </span>
                <span className="tool-desc">{tool.description}</span>
              </button>
            ))}
          </div>
        ))}
      </aside>

      <section className="job-main">
        {group === 'sync' && <CloudUsage />}
        {!selected ? (
          <div className="empty">工具目录加载中或为空</div>
        ) : (
          <>
            <div className="job-form">
              <h2>{selected.title}</h2>
              <p>{selected.description}</p>
              {(selected.id === 'db-backup' || selected.id === 'db-vacuum') && (
                <p className="hint" title={statsQuery.data?.db_path}>
                  当前数据库：{statsQuery.data?.db_path ?? '…'} · {statsQuery.data?.db_size_mb ?? 0} MB
                </p>
              )}
              <div className="param-grid">
                {selected.params.map((spec) => (
                  <ParamField
                    key={spec.name}
                    spec={spec}
                    value={values[spec.name] ?? spec.default}
                    disabled={isDisabled(spec)}
                    onChange={(next) => setParam(spec.name, next)}
                  />
                ))}
              </div>
              <div className="form-actions">
                <button className="primary" onClick={submit} disabled={submitting}>
                  {submitting ? '提交中…' : '执行任务'}
                </button>
                <span className="hint">
                  同时最多 {toolsQuery.data?.max_concurrent ?? 2} 个任务并行
                </span>
              </div>
              {error && <div className="panel-error">{error}</div>}
            </div>

            {status?.metrics && status.metrics.length > 0 && (
              <div className="metrics-row">
                {status.metrics.map((metric) => (
                  <div className="metric-card" key={metric.label}>
                    <span>{metric.label}</span>
                    <strong>{metric.value}</strong>
                  </div>
                ))}
              </div>
            )}

            {ARTIFACT_TOOLS.has(selected.id) && <Artifacts />}

            {selected.id === 'r2-clean' && (
              <R2CleanupPreview
                prefix={String(values.prefix ?? 'pdf/')}
                localDir={String(values.local_dir ?? '')}
              />
            )}

            {selected.id === 'warmup-cache' && (
              <div className="aux-panel">
                <div className="panel-title">缩略图缓存覆盖率</div>
                {cacheQuery.isError && (
                  <div className="panel-error">{String(cacheQuery.error)}</div>
                )}
                {cacheQuery.data && (
                  <>
                    <div className="aux-stats">
                      <div>
                        <span>含 PDF 记录</span>
                        <strong>{cacheQuery.data.pdf_records.toLocaleString('zh-CN')}</strong>
                      </div>
                      <div>
                        <span>已预热文档</span>
                        <strong>{cacheQuery.data.warm_units.toLocaleString('zh-CN')}</strong>
                      </div>
                      <div>
                        <span>页图缓存</span>
                        <strong>{cacheQuery.data.page_images.toLocaleString('zh-CN')}</strong>
                      </div>
                      <div>
                        <span>覆盖率</span>
                        <strong>{cacheQuery.data.coverage}%</strong>
                      </div>
                    </div>
                    <div className="coverage-track">
                      <i style={{ width: `${Math.min(cacheQuery.data.coverage, 100)}%` }} />
                    </div>
                    <span className="hint">缓存目录: {cacheQuery.data.cache_dir}</span>
                  </>
                )}
              </div>
            )}

            <div className="job-console">
              <div className="console-head">
                <span className={`job-status ${status?.status ?? 'idle'}`}>
                  {status ? STATUS_LABEL[status.status] ?? status.status : '等待任务'}
                </span>
                <span className="console-title">{status?.title ?? '实时日志'}</span>
                <span className="console-meta">
                  {logs.length} 行 · 退出码 {status?.exit_code ?? '-'}
                </span>
                <button
                  onClick={cancel}
                  disabled={!status || TERMINAL.has(status.status)}
                >
                  取消任务
                </button>
              </div>
              <div ref={logRef} className="console-log">
                {logs.length === 0 ? (
                  <div className="log-placeholder">执行任务后，这里会实时显示子进程输出</div>
                ) : (
                  logs.map((line, index) => (
                    <div key={index} className="log-line">{line}</div>
                  ))
                )}
              </div>
            </div>

            <div className="recent-jobs">
              <div className="panel-title">最近任务</div>
              {recentJobs.length === 0 ? (
                <span className="hint">暂无任务记录</span>
              ) : (
                recentJobs.map((job) => (
                  <button
                    key={job.id}
                    className="recent-item"
                    disabled={submitting}
                    onClick={() => openJob(job.id)}
                  >
                    <span className={`dot ${job.status}`} />
                    <span>{job.title}</span>
                    <span className="recent-status">
                      {STATUS_LABEL[job.status] ?? job.status}
                    </span>
                    <span className="recent-time">
                      {new Date(job.created_at * 1000).toLocaleTimeString('zh-CN')}
                    </span>
                  </button>
                ))
              )}
            </div>
          </>
        )}
      </section>
    </div>
  )
}
