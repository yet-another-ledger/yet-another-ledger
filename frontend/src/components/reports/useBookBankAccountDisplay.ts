import { useI18n } from 'vue-i18n'
import type { RouteLocationRaw } from 'vue-router'
import type { components } from '../../api/schema'

type BankAccount = components['schemas']['BookBankAccountCoverage']

export function bankAccountLink(sourceId: string): RouteLocationRaw {
  return { name: 'bank-ledger', query: { account: sourceId } }
}

export function useBookBankAccountDisplay() {
  const { t } = useI18n()

  return function bankAccountLabel(sourceId: string, account?: BankAccount, reference?: string | null) {
    const label = reference || account?.label
    const identifier = account?.iban
      ? t('incomeTax.balance.bankAccounts.iban', { iban: account.iban })
      : t('incomeTax.balance.bankAccounts.accountId', { id: sourceId })
    return label && label !== sourceId
      ? t('incomeTax.balance.bankAccounts.labelWithIdentifier', { label, identifier })
      : identifier
  }
}
