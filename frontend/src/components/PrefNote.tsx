import { useI18n } from '@/i18n/core'

/** 提交一段视频或自由节点之前，在提交按钮附近提示将附加的作品层画面偏好短句（关着或为空时不显示）。
 *  短句来自 GET /novels/{nid}/preference，由 useFilm 读出（film.prefVideo）。 */
export function PrefNote({ phrase, className = 'film__line' }: { phrase: string; className?: string }) {
  const { t } = useI18n()
  if (!phrase) return null
  return <p className={className} data-testid="pref-will-attach">{t('film.panel.prefWillAttach', { phrase })}</p>
}
