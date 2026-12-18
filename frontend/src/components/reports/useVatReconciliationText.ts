import { useI18n } from 'vue-i18n'

export function useVatReconciliationText() {
  const { t } = useI18n()

  function vatBasisText(text: string, generated?: boolean | null) {
    return generated ? t('vatBalance.supplementBasis') : text
  }

  function vatReasonText(text: string, generated?: boolean | null) {
    return generated ? t('vatBalance.defaultReason') : text
  }

  return { vatBasisText, vatReasonText }
}
