import { afterEach, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { NConfigProvider, NForm, NSelect } from 'naive-ui'
import { createI18n } from 'vue-i18n'
import ExpenseFinalPayerField from '../../src/components/expenses/ExpenseFinalPayerField.vue'
import en from '../../src/locales/en.json'
import zh from '../../src/locales/zh.json'

afterEach(() => {
  document.body.innerHTML = ''
})

it('explains both payer options and operates through a real teleported select', async () => {
  const i18n = createI18n({ legacy: false, locale: 'en', messages: { en, zh } })
  const value = ref<'BUSINESS' | 'PRIVATE'>('BUSINESS')
  const host = defineComponent({
    components: { ExpenseFinalPayerField, NConfigProvider, NForm },
    setup: () => ({ value }),
    template: '<n-config-provider><n-form><ExpenseFinalPayerField v-model:value="value" /></n-form></n-config-provider>',
  })
  const view = mount(host, { attachTo: document.body, global: { plugins: [i18n] } })
  try {
    expect(view.text()).toContain('Final payer')
    expect(view.text()).toContain('private advances fully reimbursed')
    const select = view.getComponent(NSelect)
    const input = select.get<HTMLInputElement>('input')
    input.element.focus()
    expect(document.activeElement).toBe(input.element)
    await input.trigger('keydown', { key: 'ArrowDown' })
    await flushPromises()
    const privateOption = [...document.body.querySelectorAll<HTMLElement>('.n-base-select-option')]
      .find(option => option.textContent === 'Private')
    expect(privateOption).toBeDefined()
    privateOption?.click()
    await flushPromises()
    expect(value.value).toBe('PRIVATE')
    expect(view.text()).toContain('Business use is recorded separately')
    i18n.global.locale.value = 'zh'
    await flushPromises()
    expect(view.text()).toContain('最终承担方')
    expect(view.text()).toContain('私人承担')
    expect(view.text()).toContain('业务使用比例单独填写')
  } finally {
    view.unmount()
  }
})
