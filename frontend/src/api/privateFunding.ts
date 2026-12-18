import { get, put } from './http'
import type { components } from './schema'

type Schemas = components['schemas']
export type PrivateFundingPreview = Schemas['PrivateFundingPreview']
export type FundingItem = Schemas['FundingItem']
export type FundingOverlap = Schemas['FundingOverlap']
export type FundingAction = Schemas['FundingAction']
export type FundingCommand = Schemas['FundingAlreadyRecorded'] | Schemas['FundingSeparateEvents']

function path(year: number) {
  return `/api/v1/reports/income-tax/${year}/private-funding`
}

export function readPrivateFunding(year: number) {
  return get<PrivateFundingPreview>(path(year))
}

export function decidePrivateFunding(year: number, command: FundingCommand) {
  return put<PrivateFundingPreview>(`${path(year)}/decisions`, command)
}
