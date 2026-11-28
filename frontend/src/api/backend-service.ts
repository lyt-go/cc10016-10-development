import { request } from './client'
import { moduleMeta } from '@/data/modules'
import type { ActionResult, EntryRow, OverviewResult, PageResult } from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}?${query}`)
  if (!response.ok) throw new Error('业务数据读取失败')
  return await response.json()
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
  values: Record<string, string> = {},
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({ action, values }),
  })
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}

// 跨模块数据流 API
export async function buildMigrationFromLocations(trackIndividual: string): Promise<any> {
  const response = await request(`/api/cross/migration/from-locations?track_individual=${encodeURIComponent(trackIndividual)}`)
  if (!response.ok) throw new Error('迁徙路线生成失败')
  return await response.json()
}

export async function analyzeBehavior(speciesName: string): Promise<any> {
  const response = await request(`/api/cross/analysis/from-behavior?species_name=${encodeURIComponent(speciesName)}`)
  if (!response.ok) throw new Error('行为分析失败')
  return await response.json()
}

export async function triggerThreatFromPatrol(patrolId: number): Promise<any> {
  const response = await request(`/api/cross/threat/from-patrol/${patrolId}`, { method: 'POST' })
  if (!response.ok) throw new Error('威胁评估触发失败')
  return await response.json()
}

export async function updateSpeciesFromCensus(censusId: number): Promise<any> {
  const response = await request(`/api/cross/species/from-census/${censusId}`, { method: 'POST' })
  if (!response.ok) throw new Error('普查同步失败')
  return await response.json()
}

export async function linkRescueToSpecies(rescueId: number): Promise<any> {
  const response = await request(`/api/cross/species/from-rescue/${rescueId}`, { method: 'POST' })
  if (!response.ok) throw new Error('救护关联失败')
  return await response.json()
}

export async function checkDeviceLocations(deviceCode: string): Promise<any> {
  const response = await request(`/api/cross/locations/from-device?device_code=${encodeURIComponent(deviceCode)}`)
  if (!response.ok) throw new Error('设备信号检查失败')
  return await response.json()
}

export async function createResearchFromGenetic(sampleId: number): Promise<any> {
  const response = await request(`/api/cross/research/from-genetic/${sampleId}`, { method: 'POST' })
  if (!response.ok) throw new Error('研究成果生成失败')
  return await response.json()
}

export async function buildAnnualSummary(year: number): Promise<any> {
  const response = await request(`/api/cross/annual-summary?year=${year}`)
  if (!response.ok) throw new Error('年度总结生成失败')
  return await response.json()
}

export async function loadDataQuality(): Promise<any> {
  const response = await request('/api/cross/overview/data-quality')
  if (!response.ok) throw new Error('数据质量概览读取失败')
  return await response.json()
}

// 巡护装备领用许可 API
export type PermitResult = {
  ok: boolean
  permit?: Record<string, any>
  receipt?: Record<string, any>
  checkout?: Record<string, any>
  conflicts?: Record<string, any>[]
  alternatives?: Record<string, any>[]
  duplicate?: boolean
  message: string
  code?: string
}

async function sendPermitRequest(path: string, init?: RequestInit): Promise<any> {
  const response = await request(path, init)
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) {
    const detail = payload?.detail
    const message = typeof detail === 'string'
      ? detail
      : detail?.message ?? payload?.message ?? `接口返回 ${response.status}`
    const error = new Error(message) as Error & Record<string, any>
    if (detail && typeof detail === 'object') Object.assign(error, detail)
    throw error
  }
  return payload
}

function permitQuery(values: Record<string, string>): string {
  const query = new URLSearchParams()
  Object.entries(values).forEach(([key, value]) => {
    if (value) query.set(key, value)
  })
  return query.toString()
}

export async function listAvailableDays(params: {
  deviceCode: string
  startDate: string
  endDate: string
  team?: string
  leader?: string
}): Promise<any> {
  const query = permitQuery({
    start_date: params.startDate,
    end_date: params.endDate,
    team: params.team ?? '',
    leader: params.leader ?? '',
  })
  return sendPermitRequest(`/api/patrol-equipment/devices/${encodeURIComponent(params.deviceCode)}/available-days?${query}`)
}

export async function checkAvailability(params: {
  deviceCode: string
  start: string
  end: string
  team?: string
  leader?: string
}): Promise<any> {
  const query = permitQuery({ start: params.start, end: params.end, team: params.team ?? '', leader: params.leader ?? '' })
  return sendPermitRequest(`/api/patrol-equipment/devices/${encodeURIComponent(params.deviceCode)}/availability?${query}`)
}

export async function createPermit(values: Record<string, any>): Promise<PermitResult> {
  return sendPermitRequest('/api/patrol-equipment/permits', {
    method: 'POST',
    body: JSON.stringify(values),
  })
}

export async function submitPermit(permitId: number): Promise<PermitResult> {
  return sendPermitRequest(`/api/patrol-equipment/permits/${permitId}/submit`, {
    method: 'POST',
    body: JSON.stringify({}),
  })
}

export async function checkoutPermit(permitId: number, values: Record<string, any> = {}): Promise<PermitResult> {
  return sendPermitRequest(`/api/patrol-equipment/permits/${permitId}/checkout`, {
    method: 'POST',
    body: JSON.stringify(values),
  })
}

export async function returnPermit(values: Record<string, any>): Promise<PermitResult> {
  return sendPermitRequest('/api/patrol-equipment/returns', {
    method: 'POST',
    body: JSON.stringify(values),
  })
}

export async function createReservation(values: Record<string, any>): Promise<PermitResult> {
  return sendPermitRequest('/api/patrol-equipment/reservations', {
    method: 'POST',
    body: JSON.stringify(values),
  })
}

export async function continueFromReceipt(receiptId: string, values: Record<string, any> = {}): Promise<PermitResult> {
  return sendPermitRequest(`/api/patrol-equipment/receipts/${encodeURIComponent(receiptId)}/continue`, {
    method: 'POST',
    body: JSON.stringify(values),
  })
}

export async function replaceByReceipt(receiptId: string, values: Record<string, any>): Promise<PermitResult> {
  return sendPermitRequest(`/api/patrol-equipment/receipts/${encodeURIComponent(receiptId)}/replacement`, {
    method: 'POST',
    body: JSON.stringify(values),
  })
}
