/** 「我的偏好」弹窗：用户层（跨作品）的偏好面板。入口在账号菜单与侧边栏底部（AppShell）。打开时才挂面板、才发请求。 */
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { useI18n } from '@/i18n/core'
import { PreferencePanel } from './PreferencePanel'

export function PreferenceDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const { t } = useI18n()
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent data-testid="pref-dialog" className="max-h-[85vh] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>{t('pref.titleUser')}</DialogTitle>
          <DialogDescription className="sr-only">{t('pref.descUser')}</DialogDescription>
        </DialogHeader>
        {open && <PreferencePanel />}
      </DialogContent>
    </Dialog>
  )
}
