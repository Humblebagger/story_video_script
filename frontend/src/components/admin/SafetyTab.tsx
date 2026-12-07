import { useEffect, useRef, useState } from 'react'
import { Search, ShieldCheck } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n/core'
import { errValue, formatMsg } from '@/i18n/serverMsg'
import type { MsgLike } from '@/i18n/serverMsg'
import type { SafetyBlockRow } from '../../types'
import { adminSafetyBlocks, adminSafetyRelease, adminSafetyRevoke } from './api'
import { when } from './format'
import { Empty, ErrorBar, Segmented, TableSkeleton } from './LoadState'
import { PageHead, RefreshButton } from './PageHead'
import { useLoad } from './useLoad'

type Status = 'blocked' | 'released' | 'all'
/** 时间筛选：近几天；0 为全部时间 */
type Days = 0 | 7 | 30 | 90
/** 每页条数（与后端的缺省一致） */
const PAGE = 50

/** 内容拦截：被内容限制拦下的记录（最近的在前），可按状态、时间筛，按编号查，放行与撤回放行，每页 50 条。
 *  列表含摘录，打开页面与切换筛选各记一次审计（翻页不记）。
 *  focusRef：地址里带来的拦截编号（错误页的链接）——筛选切到「全部」、翻到有那一行的页、滚过去并高亮，不用再输入。
 *  onChanged：放行或撤回成功后通知外框立刻刷新导航上的未放行计数。 */
export function SafetyTab({ focusRef, onChanged }: { focusRef?: string; onChanged?: () => void }) {
  const { t, locale } = useI18n()
  const [status, setStatus] = useState<Status>(focusRef ? 'all' : 'blocked')
  const [days, setDays] = useState<Days>(0)
  const [q, setQ] = useState('')
  const [ref, setRef] = useState('')
  const [offset, setOffset] = useState(0)
  const [focus, setFocus] = useState<string | undefined>(focusRef)      // 本次取数要落到哪一条所在的页
  const [hit, setHit] = useState<string | undefined>(focusRef)          // 高亮哪一条（改了筛选才取消）
  const [arming, setArming] = useState<{ id: string; kind: 'release' | 'revoke' } | null>(null)
  const [fail, setFail] = useState<MsgLike>(null)
  const turn = useRef(false)                                            // 这一次取数是翻页：不写查看审计
  const body = useRef<HTMLTableSectionElement | null>(null)
  const { data, error, reload } = useLoad(() => {
    const pageTurn = turn.current
    turn.current = false
    return adminSafetyBlocks({
      ...(ref ? { ref } : status === 'all' ? {} : { status }),
      ...(days ? { days } : {}), offset, ...(focus ? { focus } : {}), pageTurn })
  }, [status, days, ref, offset, focus])
  useEffect(() => {                         // 已打开本页时又带着新编号进来（同页跳转）
    if (!focusRef) return
    setStatus('all'); setDays(0); setRef(''); setQ(''); setOffset(0); setFocus(focusRef); setHit(focusRef)
  }, [focusRef])
  const here = data?.offset ?? offset
  const rows = data?.blocks
  const want = hit?.toUpperCase()
  useEffect(() => {                         // 取到数据后滚到被指的那一行
    if (!want || !rows?.some((r) => r.id === want)) return
    const el = body.current?.querySelector(`[data-testid="safety-row-${want}"]`) as { scrollIntoView?: (o?: unknown) => void } | null
    el?.scrollIntoView?.({ block: 'center', behavior: 'smooth' })
  }, [rows, want])

  const c = (k: string) => t(`admin.safety.cols.${k}` as 'admin.safety.cols.time')
  const code = (key: string) => formatMsg({ code: key, params: {} }, locale)
  const filtered = () => { setOffset(0); setFocus(undefined); setHit(undefined) }     // 改筛选：回第一页、取消定位
  const act = async (id: string, kind: 'release' | 'revoke') => {
    setArming(null); setFail(null)
    try {
      await (kind === 'release' ? adminSafetyRelease(id) : adminSafetyRevoke(id))
      reload(); onChanged?.()               // 导航上的未放行计数立刻刷新，不等 60 秒轮询
    } catch (e) { setFail(errValue(e)) }
  }
  const notes = (r: SafetyBlockRow) => (
    <span className="adm__note" data-testid={`safety-note-${r.id}`}>
      {t('admin.safety.releaseNote')}
      {r.stage === 'convert' && ` ${t('admin.safety.releaseNoteConvert')}`}
      {r.stage === 'tts' && ` ${t('admin.safety.releaseNoteTts')}`}
    </span>
  )
  const confirm = (r: SafetyBlockRow, kind: 'release' | 'revoke') => (
    <span className="adm__confirm" data-testid={`safety-confirm-${r.id}`}>
      <span className="adm__bar">
        <Button size="sm" variant="destructive" type="button" onClick={() => { void act(r.id, kind) }}>
          {t(kind === 'release' ? 'admin.safety.confirm' : 'admin.safety.revokeConfirm')}
        </Button>
        <Button size="sm" variant="outline" type="button" onClick={() => setArming(null)}>{t('admin.safety.cancel')}</Button>
      </span>
      {kind === 'release' ? notes(r) : <span className="adm__note">{t('admin.safety.revokeNote')}</span>}
    </span>
  )
  const action = (r: SafetyBlockRow) => {
    if (r.status === 'released') {
      return (
        <span className="adm__confirm">
          <span>{t('admin.safety.released', { by: r.released_by ?? '—' })}</span>
          {arming?.id === r.id && arming.kind === 'revoke' ? confirm(r, 'revoke')
            : <Button size="sm" variant="outline" type="button" onClick={() => setArming({ id: r.id, kind: 'revoke' })}>{t('admin.safety.revoke')}</Button>}
        </span>
      )
    }
    if (!r.releasable) return <span className="text-muted-foreground">{t('admin.safety.refused')}</span>
    if (arming?.id === r.id && arming.kind === 'release') return confirm(r, 'release')
    return <Button size="sm" variant="outline" type="button" onClick={() => setArming({ id: r.id, kind: 'release' })}>{t('admin.safety.release')}</Button>
  }
  /** 理由：系统理由的代码在前；命中词表又有分类理由时两个都显示 */
  const reason = (r: SafetyBlockRow) => {
    if (r.reason_code && r.reason) return t('admin.safety.viaBlocklist', { reason: r.reason })
    return r.reason_code ? code(r.reason_code) : r.reason || t('admin.safety.cleared')
  }
  const row = (r: SafetyBlockRow) => (
    <tr key={r.id} className={`adm__row${r.id === want ? ' is-hit' : ''}`} data-testid={`safety-row-${r.id}`}
        data-hit={r.id === want ? 'true' : undefined}>
      <td data-label={c('time')}>{when(r.last_at)}</td>
      <td data-label={c('user')}>
        {r.username ?? r.last_user_id ?? '—'}
        <span className="adm__note block" data-testid={`safety-users-${r.id}`}>
          {t(r.users_capped ? 'admin.safety.usersMore' : 'admin.safety.users', { n: r.user_count })}
        </span>
      </td>
      <td data-label={c('where')}>{r.novel_title ?? t('admin.deleted')} / {r.chapter_title ?? t('admin.deleted')}{r.clip_id ? ` · ${r.clip_id}` : ''}</td>
      <td data-label={c('stage')}>{t(`admin.safety.stage.${r.stage}` as 'admin.safety.stage.convert')}</td>
      <td data-label={c('category')}>{code(`safety.category.${r.category}`)}</td>
      <td data-label={c('reason')}>{reason(r)}</td>
      <td className="adm__json adm__cell--wide" data-label={c('excerpt')}>{r.excerpt || t('admin.safety.cleared')}</td>
      <td className="is-num" data-label={c('hits')}>{r.hits}</td>
      <td className="adm__mono" data-label={c('ref')}>{r.id}</td>
      <td data-label={c('action')}>{action(r)}</td>
    </tr>
  )
  const total = data?.total ?? 0
  const turnTo = (next: number) => {
    next = Math.max(0, next)
    if (next === offset && !focus) return        // 没有变化就不会取数，别把「翻页」标记留给下一次取数
    turn.current = true; setFocus(undefined); setOffset(next)
  }
  let table
  if (error) table = <ErrorBar error={error} onRetry={reload} />
  else if (!data) table = <TableSkeleton />
  else if (!data.blocks.length) table = <Empty tone="blue" icon={<ShieldCheck aria-hidden />}
                                     title={t('admin.safety.empty')} hint={t('admin.safety.emptyHint')} />
  else table = (
    <table className="adm__table adm__table--cards">
      <thead>
        <tr>
          <th>{c('time')}</th><th>{c('user')}</th><th>{c('where')}</th><th>{c('stage')}</th><th>{c('category')}</th>
          <th>{c('reason')}</th><th>{c('excerpt')}</th><th>{c('hits')}</th><th>{c('ref')}</th><th>{c('action')}</th>
        </tr>
      </thead>
      <tbody ref={body}>{data.blocks.map(row)}</tbody>
    </table>
  )
  return (
    <section className="adm__sec">
      <PageHead title={t('admin.nav.pages.safety')} hint={t('admin.safety.hint')}>
        <RefreshButton label={t('admin.safety.refresh')} onClick={reload} />
      </PageHead>
      <form className="adm__bar" onSubmit={(e) => { e.preventDefault(); filtered(); setRef(q.trim()) }}>
        <Segmented label={t('admin.safety.filter.label')} value={status} testId="safety-status"
                   onChange={(v) => { setRef(''); setQ(''); filtered(); setStatus(v as Status) }}
                   items={[
                     ['blocked', t('admin.safety.filter.blocked')],
                     ['released', t('admin.safety.filter.released')],
                     ['all', t('admin.safety.filter.all')],
                   ]} />
        <Segmented<Days> label={t('admin.safety.days.label')} value={days} testId="safety-days"
                         onChange={(v) => { filtered(); setDays(v) }}
                         items={[
                           [7, t('admin.safety.days.d7')], [30, t('admin.safety.days.d30')],
                           [90, t('admin.safety.days.d90')], [0, t('admin.safety.days.all')],
                         ]} />
        <Input className="adm__search h-9 w-64" value={q} onChange={(e) => setQ(e.target.value)}
               placeholder={t('admin.safety.placeholder')} aria-label={t('admin.safety.lookup')} />
        <Button size="sm" type="submit"><Search aria-hidden />{t('admin.safety.lookup')}</Button>
      </form>
      {fail && <p role="alert" className="text-sm text-destructive">{formatMsg(fail, locale)}</p>}
      {table}
      {data && total > 0 && (
        <nav className="adm__bar" aria-label={t('admin.safety.page.label')} data-testid="safety-pager">
          <Button size="sm" variant="outline" type="button" disabled={here <= 0}
                  onClick={() => turnTo(here - PAGE)}>{t('admin.safety.page.prev')}</Button>
          <span className="adm__note" data-testid="safety-total">
            {t('admin.safety.page.range', { from: here + 1, to: Math.min(here + PAGE, total) })} · {t('admin.safety.page.total', { n: total })}
          </span>
          <Button size="sm" variant="outline" type="button" disabled={here + PAGE >= total}
                  onClick={() => turnTo(here + PAGE)}>{t('admin.safety.page.next')}</Button>
        </nav>
      )}
    </section>
  )
}
