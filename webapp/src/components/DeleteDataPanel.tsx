import { useCallback, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { apiFetch } from '../api/client'
import { useAuth } from '../auth/useAuth'
import { BottomSheet, Card } from './halo'

/** Settings card: data deletion with a confirmation that lists what goes and what stays. */
export default function DeleteDataPanel() {
  const { t } = useTranslation()
  const { logout } = useAuth()
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const [result, setResult] = useState<{ intervals_disconnected: boolean } | null>(null)
  const close = useCallback(() => (result ? logout() : setOpen(false)), [result, logout])

  const deleteData = async () => {
    setBusy(true)
    setFailed(false)
    try {
      setResult(await apiFetch<{ intervals_disconnected: boolean }>('/api/account/delete-data', { method: 'POST' }))
    } catch (e) {
      console.error('Data deletion failed:', e)
      setFailed(true)
      setBusy(false)
    }
  }

  return (
    <Card>
      <div className="text-[14px] font-semibold text-halo-ink">{t('settings.delete_data.title')}</div>
      <p className="mt-1 text-[12px] leading-relaxed text-halo-ink-dim">
        {t('settings.delete_data.desc')}{' '}
        <Link to="/privacy" className="text-halo-brand no-underline">{t('privacy.link')}</Link>
      </p>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="mt-3 rounded-[10px] border border-halo-border bg-halo-surface px-3.5 py-2 text-[13px] font-semibold text-halo-coral cursor-pointer font-sans hover:bg-halo-surface-2"
      >
        {t('settings.delete_data.button')}
      </button>
      <BottomSheet
        open={open}
        onClose={close}
        title={t(result ? 'settings.delete_data.done_title' : 'settings.delete_data.confirm_title')}
      >
        {result ? (
          <>
            <div className="px-2 text-[13px] leading-relaxed text-halo-ink-dim">
              <p>{t('settings.delete_data.done')}</p>
              {!result.intervals_disconnected && (
                <p className="mt-2 font-semibold text-halo-ink">{t('settings.delete_data.revoke_manually')}</p>
              )}
            </div>
            <button
              type="button"
              onClick={logout}
              className="mt-4 w-full rounded-card border border-halo-border bg-halo-surface py-3 text-[14px] font-semibold text-halo-ink cursor-pointer font-sans"
            >
              {t('settings.delete_data.done_button')}
            </button>
          </>
        ) : (
          <>
            <div className="px-2 text-[13px] leading-relaxed text-halo-ink-dim">
              <p><span className="font-semibold text-halo-ink">{t('settings.delete_data.erased_label')}</span> {t('settings.delete_data.erased')}</p>
              <p className="mt-2"><span className="font-semibold text-halo-ink">{t('settings.delete_data.kept_label')}</span> {t('settings.delete_data.kept')}</p>
              <p className="mt-2 font-semibold text-halo-ink">{t('settings.delete_data.irreversible')}</p>
              {failed && <p className="mt-2 text-halo-coral">{t('settings.delete_data.failed')}</p>}
            </div>
            <div className="mt-4 flex flex-col gap-2">
              <button
                type="button"
                onClick={deleteData}
                disabled={busy}
                className="rounded-card border-none bg-halo-coral py-3 text-[14px] font-semibold text-white cursor-pointer font-sans disabled:cursor-not-allowed disabled:opacity-60"
              >
                {busy ? t('settings.delete_data.busy') : t('settings.delete_data.confirm')}
              </button>
              <button
                type="button"
                onClick={close}
                disabled={busy}
                className="rounded-card border border-halo-border bg-halo-surface py-3 text-[14px] font-semibold text-halo-ink cursor-pointer font-sans"
              >
                {t('settings.delete_data.cancel')}
              </button>
            </div>
          </>
        )}
      </BottomSheet>
    </Card>
  )
}
