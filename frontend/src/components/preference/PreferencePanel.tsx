/** 偏好面板：用户层（不传 nid，放在「我的偏好」弹窗里）与作品层（传 nid，放在「剧情与记忆」页）共用。
 *  文字框可改可存、开关、建议卡（采纳 / 忽略）、进度、清空（二次确认）、收集说明。读取失败只显示一行原因，不抛。 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { FormField } from '@/components/ui/form-field'
import { Textarea } from '@/components/ui/textarea'
import { useConfirm } from '@/components/common/ConfirmDialog'
import { useI18n } from '@/i18n/core'
import { errText, formatMsg } from '@/i18n/serverMsg'
import { notice } from '@/lib/notice'
import {
  acceptPreference, clearPreference, dismissPreference, getPreference, putPreference, setPreferenceEnabled,
} from '../../api'
import type { PreferenceState } from '../../types'

export function PreferencePanel({ nid }: { nid?: string }) {
  const { t, locale } = useI18n()
  const [ask, confirmUi] = useConfirm()
  const [state, setState] = useState<PreferenceState | null>(null)
  const [failed, setFailed] = useState('')
  const [script, setScript] = useState('')
  const [video, setVideo] = useState('')
  const [busy, setBusy] = useState(false)

  /** 用服务器返回的状态更新界面；keepInput 为真时不动输入框（里面有没保存的修改） */
  const adopt = useCallback((s: PreferenceState, keepInput = false) => {
    setState(s)
    if (!keepInput) {
      setScript(s.script)
      setVideo(s.video ?? '')
    }
    setFailed('')
  }, [])

  // 换作品、换界面语言都重新读一次（读取时把语言带给后端，整理出的文字跟随它）
  useEffect(() => {
    let alive = true
    setState(null)
    setFailed('')
    getPreference(nid)
      .then((s) => { if (alive) adopt(s) })
      .catch((e) => { if (alive) setFailed(errText(e)) })
    return () => { alive = false }
  }, [nid, locale, adopt])

  // 窗口重新获得焦点时再读一次（不轮询）；输入框里有没保存的修改时只更新状态、不动输入
  const dirtyRef = useRef(false)
  useEffect(() => {
    let alive = true
    const refresh = () => {
      getPreference(nid)
        .then((s) => { if (alive) adopt(s, dirtyRef.current) })
        .catch(() => { /* 刷新失败保持现状 */ })
    }
    window.addEventListener('focus', refresh)
    return () => { alive = false; window.removeEventListener('focus', refresh) }
  }, [nid, locale, adopt])

  const isDirty = (s: PreferenceState | null) =>
    !!s && (script !== s.script || (!!nid && video !== (s.video ?? '')))

  /** keep：输入框里有没保存的修改时，开关、忽略建议这类操作只更新其他字段，不覆盖输入 */
  const run = async (fn: () => Promise<PreferenceState>, done: string, keep = false) => {
    const keepInput = keep && isDirty(state)
    setBusy(true)
    try {
      adopt(await fn(), keepInput)
      notice.ok(done)
    } catch (e) {
      notice.err(t('pref.failed'), errText(e))
    } finally {
      setBusy(false)
    }
  }

  const clear = async () => {
    const ok = await ask({
      title: t(nid ? 'pref.clearTitleNovel' : 'pref.clearTitleUser'),
      body: t(nid ? 'pref.clearBodyNovel' : 'pref.clearBodyUser'),
      action: t('pref.clear'), danger: true,
    })
    if (ok) await run(() => clearPreference(nid), t('pref.cleared'))
  }

  if (!state) {
    return (
      <p className="lib__hint" data-testid="pref-loading">
        {failed ? t('pref.loadFailed', { error: failed }) : t('pref.loading')}
      </p>
    )
  }

  const accept = async () => {
    if (isDirty(state)) {       // 采纳会覆盖输入框：有没保存的修改时先问
      const ok = await ask({ title: t('pref.acceptOverwriteTitle'), body: t('pref.acceptOverwriteBody'), action: t('pref.accept') })
      if (!ok) return
    }
    await run(() => acceptPreference(nid), t('pref.accepted'))
  }

  const dirty = isDirty(state)
  dirtyRef.current = dirty
  const pastAt = state.gen_count >= state.next_at
  const status = !pastAt ? ''
    : !state.enabled ? t('pref.statusOff')
    : !state.enough ? (state.signals_missing ? t('pref.notEnoughN', { n: state.signals_missing }) : t('pref.notEnough'))
    : t('pref.statusBusy')
  const sug = state.suggestion
  return (
    <div className="pref" data-testid={nid ? 'pref-novel' : 'pref-user'}>
      <p className="lib__hint">{t(nid ? 'pref.descNovel' : 'pref.descUser')}</p>
      <label className="check">
        <Checkbox checked={state.enabled} disabled={busy} data-testid="pref-enabled"
                  onChange={(e) => void run(() => setPreferenceEnabled(nid, e.target.checked), t('pref.saved'), true)} />
        {t(nid ? 'pref.enableNovel' : 'pref.enableUser')}
      </label>
      <FormField label={t('pref.script')} hint={t('pref.scriptHint')} asLabel>
        <Textarea rows={4} maxLength={300} value={script} data-testid="pref-script"
                  onChange={(e) => setScript(e.target.value)} />
      </FormField>
      {nid && (
        <FormField label={t('pref.video')} hint={t('pref.videoHint')} asLabel>
          <Textarea rows={2} maxLength={120} value={video} data-testid="pref-video"
                    onChange={(e) => setVideo(e.target.value)} />
        </FormField>
      )}
      {dirty && <p className="lib__hint" data-testid="pref-dirty">{t('pref.unsaved')}</p>}
      <div className="pref__acts">
        <Button size="sm" disabled={busy || !dirty} data-testid="pref-save"
                onClick={() => void run(() => putPreference(nid, nid ? { script, video } : { script }), t('pref.saved'))}>
          {t('pref.save')}
        </Button>
        <Button size="sm" variant="outline" disabled={busy} data-testid="pref-clear" onClick={() => void clear()}>
          {t('pref.clear')}
        </Button>
        <span className="pref__source">{t(state.source === 'manual' ? 'pref.sourceManual' : 'pref.sourceAuto')}</span>
      </div>
      {sug && (
        <div className="pref__suggest" data-testid="pref-suggestion">
          <b>{t('pref.suggestTitle')}</b>
          <p>{sug.script}</p>
          {nid && sug.video && <p className="pref__suggest-video">{t('pref.suggestVideo', { text: sug.video })}</p>}
          <div className="pref__acts">
            <Button size="sm" disabled={busy} data-testid="pref-accept"
                    onClick={() => void accept()}>
              {t('pref.accept')}
            </Button>
            <Button size="sm" variant="ghost" disabled={busy} data-testid="pref-dismiss"
                    onClick={() => void run(() => dismissPreference(nid), t('pref.dismissed'), true)}>
              {t('pref.dismiss')}
            </Button>
          </div>
        </div>
      )}
      <p className="lib__hint" data-testid="pref-progress">
        {t(nid ? 'pref.progressNovel' : 'pref.progressUser', { n: state.gen_count, m: state.next_at })}
        {status ? ` · ${status}` : ''}
      </p>
      {state.last_error_msg && (
        <p className="text-xs text-destructive" data-testid="pref-error">{formatMsg(state.last_error_msg, locale)}</p>
      )}
      <details className="pref__about">
        <summary>{t('pref.aboutSum')}</summary>
        <p>{t('pref.about')}</p>
      </details>
      {confirmUi}
    </div>
  )
}
