import { useTranslation } from 'react-i18next'
import Layout from '../components/Layout'

const CONTACT_EMAIL = 'xazrad@gmail.com'

interface PolicySection {
  title: string
  items: string[]
}

/** `/privacy` — public page, reachable without login (linked from the login screen). */
export default function Privacy() {
  const { t } = useTranslation()
  const sections = t('privacy.sections', { returnObjects: true }) as PolicySection[]

  return (
    <Layout maxWidth="640px" backTo="/" backLabel={t('privacy.back')} hideBottomTabs>
      <div className="pb-6 font-sans text-halo-ink">
        <h1 className="mt-4 text-[26px] font-semibold leading-tight tracking-[-0.6px]">{t('privacy.title')}</h1>
        <p className="mt-1.5 text-[12px] text-halo-ink-dim">{t('privacy.updated')}</p>
        {sections.map(section => (
          <section key={section.title} className="mt-6">
            <h2 className="text-[16px] font-semibold">{section.title}</h2>
            {section.items.map(item => (
              <p key={item} className="mt-2 text-[14px] leading-relaxed text-halo-ink-dim">{item}</p>
            ))}
          </section>
        ))}
        <p className="mt-8 border-t border-halo-border pt-4 text-[14px] text-halo-ink-dim">
          {t('privacy.contact_label')}{' '}
          <a href={`mailto:${CONTACT_EMAIL}`} className="text-halo-brand no-underline">{CONTACT_EMAIL}</a>
        </p>
      </div>
    </Layout>
  )
}
