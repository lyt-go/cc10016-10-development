<template>
  <section class="permit-panel" data-testid="equipment-permit-panel">
    <header class="permit-head">
      <div>
        <h3>巡护装备领用许可</h3>
        <p class="page-desc">
          安排巡护前先查设备哪几天可领；领队只能申领自己负责的队伍时段，不能挤占救护组已确认的出勤。
        </p>
      </div>
      <div class="permit-tabs">
        <button
          v-for="tab in tabs"
          :key="tab.key"
          class="btn"
          :class="{ primary: activeTab === tab.key }"
          :data-testid="`permit-tab-${tab.key}`"
          type="button"
          @click="activeTab = tab.key"
        >
          {{ tab.label }}
        </button>
      </div>
    </header>

    <p v-if="message" class="permit-message" :class="{ error: hasError }" data-testid="permit-message">
      {{ message }}
    </p>

    <!-- 可领日期 -->
    <form v-if="activeTab === 'days'" class="permit-form" data-testid="permit-days-form" @submit.prevent="queryDays">
      <label>
        <span>设备编号</span>
        <input v-model="deviceCode" data-testid="permit-device" placeholder="如 TRAC-0001" />
      </label>
      <label>
        <span>开始日期</span>
        <input v-model="startDate" data-testid="permit-start-date" type="date" />
      </label>
      <label>
        <span>结束日期</span>
        <input v-model="endDate" data-testid="permit-end-date" type="date" />
      </label>
      <label>
        <span>领队</span>
        <input v-model="leader" data-testid="permit-leader" placeholder="领队姓名" />
      </label>
      <label>
        <span>队伍</span>
        <input v-model="team" data-testid="permit-team" placeholder="如 晚班" />
      </label>
      <button class="btn primary" data-testid="permit-query-days" type="submit">查询可领日期</button>
    </form>

    <div v-if="activeTab === 'days' && dayResult" class="permit-result" data-testid="permit-day-result">
      <p>
        设备 <strong>{{ dayResult.device_code }}</strong>：可领
        {{ dayResult.available_dates.length }} 天<template v-if="dayResult.available_dates.length">（{{ dayResult.available_dates.join('、') }}）</template>
      </p>
      <ul class="permit-day-list">
        <li
          v-for="day in dayResult.days"
          :key="day.date"
          :data-testid="`permit-day-${day.date}`"
          :data-available="String(day.available)"
        >
          <strong>{{ day.date }}</strong>
          <span v-if="day.available" class="tag ok">全天可领</span>
          <span v-else-if="day.lendable" class="tag candidate">部分时段可领</span>
          <span v-else class="tag blocked">不可领</span>
          <em v-for="window in day.free_windows" :key="window.start">
            空闲 {{ window.start }} - {{ window.end }}
          </em>
          <em v-for="conflict in day.conflicts" :key="conflict.kind + String(conflict.source_id)">
            {{ conflict.detail }}（{{ conflict.start }} - {{ conflict.end }}）
          </em>
        </li>
      </ul>
    </div>

    <!-- 时段查询 + 许可/预约 -->
    <form v-else class="permit-form" data-testid="permit-window-form" @submit.prevent="queryWindow">
      <label>
        <span>设备编号</span>
        <input v-model="deviceCode" data-testid="permit-device" placeholder="如 TRAC-0001" />
      </label>
      <label>
        <span>开始时间</span>
        <input v-model="startAt" data-testid="permit-start" placeholder="2026-09-01T11:30" />
      </label>
      <label>
        <span>结束时间</span>
        <input v-model="endAt" data-testid="permit-end" placeholder="2026-09-01T14:00" />
      </label>
      <label>
        <span>领队</span>
        <input v-model="leader" data-testid="permit-leader" placeholder="领队姓名" />
      </label>
      <label>
        <span>队伍</span>
        <input v-model="team" data-testid="permit-team" placeholder="如 晚班" />
      </label>
      <button class="btn primary" data-testid="permit-query-window" type="submit">查询可领性</button>
    </form>

    <div v-if="activeTab === 'window' && windowResult" class="permit-result" data-testid="permit-window-result">
      <p>
        <span class="tag" :class="windowResult.available ? 'ok' : windowResult.candidate ? 'candidate' : 'blocked'">
          {{ windowResult.available ? '可领用' : windowResult.candidate ? '候选' : '不可领用' }}
        </span>
        {{ windowResult.message }}
      </p>
      <ul v-if="windowResult.conflicts.length" class="permit-conflicts">
        <li v-for="(conflict, index) in windowResult.conflicts" :key="index">
          {{ conflict.kind }}：{{ conflict.start }} - {{ conflict.end }}（{{ conflict.detail }}）
        </li>
      </ul>
      <p v-if="windowResult.alternatives.length">
        可更换设备：{{ windowResult.alternatives.map((item: any) => item.device_code).join('、') }}
      </p>
      <div v-if="windowResult.receipt" class="receipt" data-testid="permit-receipt">
        <strong>回执 {{ windowResult.receipt.receipt_id }}</strong>
        <span class="tag" :class="windowResult.receipt.candidate ? 'candidate' : 'ok'">
          {{ windowResult.receipt.status }}
        </span>
        <p>{{ windowResult.receipt.message }}</p>
        <div class="page-actions">
          <button
            v-for="action in windowResult.receipt.next_actions"
            :key="action"
            class="btn"
            :data-testid="`receipt-action-${action}`"
            type="button"
            @click="handleReceipt(action, windowResult.receipt.receipt_id)"
          >
            {{ action }}
          </button>
        </div>
      </div>
    </div>

    <div v-if="activeTab === 'window'" class="permit-actions">
      <button class="btn" data-testid="permit-create" type="button" @click="submitPermitForm('confirm')">
        申领领用许可
      </button>
      <button class="btn" data-testid="permit-reserve-guarantee" type="button" @click="submitReservation('guarantee')">
        登记保障预约
      </button>
      <button class="btn" data-testid="permit-reserve-candidate" type="button" @click="submitReservation('candidate')">
        登记候选预约
      </button>
    </div>

    <div v-if="lastPermit" class="permit-result" data-testid="permit-last">
      <p>
        许可 <strong>{{ lastPermit.permit_no }}</strong>（#{{ lastPermit.id }}）
        <span class="tag" :class="permitTagClass(lastPermit.status)">{{ lastPermit.status }}</span>
      </p>
      <div class="page-actions">
        <button class="btn" data-testid="permit-checkout" type="button" @click="checkoutLast">按许可领用</button>
      </div>
    </div>

    <!-- 归还核销 -->
    <form v-if="activeTab === 'return'" class="permit-form" data-testid="permit-return-form" @submit.prevent="submitReturn">
      <label>
        <span>领用许可号</span>
        <input v-model="returnPermitId" data-testid="permit-return-id" placeholder="许可 id" />
      </label>
      <label>
        <span>实际归还时间</span>
        <input v-model="returnedAt" data-testid="permit-returned-at" placeholder="2026-09-01T12:00" />
      </label>
      <button class="btn primary" data-testid="permit-return-submit" type="submit">核销归还</button>
    </form>

    <p v-if="activeTab === 'return' && returnResult" class="permit-result" data-testid="permit-return-result">
      归还已登记：{{ returnResult.record?.status }}，核销按承诺日期
      {{ returnResult.record?.writeoff_start }} - {{ returnResult.record?.writeoff_end }}
    </p>
  </section>
</template>

<script setup lang="ts">
import { ref } from 'vue'

import {
  checkAvailability,
  checkoutPermit,
  continueFromReceipt,
  createPermit,
  createReservation,
  listAvailableDays,
  replaceByReceipt,
  returnPermit,
  submitPermit,
} from '@/api/backend-service'

const tabs = [
  { key: 'days', label: '可领日期' },
  { key: 'window', label: '时段与预约' },
  { key: 'return', label: '归还核销' },
]
const activeTab = ref('days')
const deviceCode = ref('TRAC-0001')
const startDate = ref('2026-09-01')
const endDate = ref('2026-09-03')
const startAt = ref('2026-09-01T11:30')
const endAt = ref('2026-09-01T14:00')
const team = ref('晚班')
const leader = ref('李队')
const message = ref('')
const hasError = ref(false)
const dayResult = ref<any>(null)
const windowResult = ref<any>(null)
const lastPermit = ref<any>(null)
const returnPermitId = ref('')
const returnedAt = ref('')
const returnResult = ref<any>(null)

function setMessage(text: string, error = false) {
  message.value = text
  hasError.value = error
}

function permitTagClass(status: string) {
  if (['已确认', '已领用', '已审核', '已归还'].includes(status)) return 'ok'
  if (['候选', '已保障'].includes(status)) return 'candidate'
  return 'blocked'
}

async function queryDays() {
  setMessage('')
  try {
    dayResult.value = await listAvailableDays({
      deviceCode: deviceCode.value,
      startDate: startDate.value,
      endDate: endDate.value,
      team: team.value,
      leader: leader.value,
    })
    setMessage(dayResult.value.message)
  } catch (error) {
    dayResult.value = null
    setMessage(error instanceof Error ? error.message : '可领日期查询失败', true)
  }
}

async function queryWindow() {
  setMessage('')
  windowResult.value = null
  try {
    windowResult.value = await checkAvailability({
      deviceCode: deviceCode.value,
      start: startAt.value,
      end: endAt.value,
      team: team.value,
      leader: leader.value,
    })
    setMessage(windowResult.value.message)
  } catch (error) {
    setMessage(error instanceof Error ? error.message : '可领性查询失败', true)
  }
}

async function submitPermitForm(mode: string) {
  setMessage('')
  try {
    const created = await createPermit({
      device_code: deviceCode.value,
      start: startAt.value,
      end: endAt.value,
      team: team.value,
      leader: leader.value,
      idempotency_key: `${deviceCode.value}-${startAt.value}-${team.value}`,
    })
    lastPermit.value = created.permit
    const submitted = await submitPermit(Number(created.permit?.id))
    lastPermit.value = submitted.permit ?? created.permit
    windowResult.value = { ...windowResult.value, receipt: submitted.receipt, conflicts: submitted.conflicts ?? [] }
    setMessage(submitted.message)
  } catch (error) {
    setMessage(error instanceof Error ? error.message : '许可申领失败', true)
  }
}

async function submitReservation(mode: 'guarantee' | 'candidate') {
  setMessage('')
  try {
    const result = await createReservation({
      device_code: deviceCode.value,
      start: startAt.value,
      end: endAt.value,
      team: team.value,
      leader: leader.value,
      mode,
    })
    windowResult.value = { ...windowResult.value, receipt: result.receipt }
    setMessage(result.message)
  } catch (error) {
    setMessage(error instanceof Error ? error.message : '预约登记失败', true)
  }
}

async function checkoutLast() {
  if (!lastPermit.value) return
  setMessage('')
  try {
    const result = await checkoutPermit(Number(lastPermit.value.id), { operator: leader.value })
    lastPermit.value = result.permit ?? lastPermit.value
    setMessage(result.message)
  } catch (error) {
    const detail = error as Error & { receipt?: any; conflicts?: any[] }
    windowResult.value = { ...windowResult.value, receipt: detail.receipt, conflicts: detail.conflicts ?? [] }
    setMessage(error instanceof Error ? error.message : '领用失败', true)
  }
}

function receiptPermitId(receiptId: string): string {
  const receipt = windowResult.value?.receipt
  if (receipt?.receipt_id === receiptId && receipt?.permit_id != null) {
    return String(receipt.permit_id)
  }
  return String(lastPermit.value?.id ?? '')
}

async function handleReceipt(action: string, receiptId: string) {
  setMessage('')
  try {
    if (action === '继续领用') {
      const result = await continueFromReceipt(receiptId, { actual_start: startAt.value })
      setMessage(result.message)
      lastPermit.value = result.permit ?? lastPermit.value
      returnPermitId.value = receiptPermitId(receiptId)
    } else if (action === '接办更换') {
      const alternatives = windowResult.value?.alternatives ?? []
      const replacement = alternatives[0]?.device_code
      if (!replacement) {
        setMessage('没有可更换的设备，请先查询可用设备', true)
        return
      }
      const result = await replaceByReceipt(receiptId, {
        replacement_device_code: replacement,
        actual_start: startAt.value,
      })
      setMessage(result.message)
      lastPermit.value = result.permit ?? lastPermit.value
      returnPermitId.value = receiptPermitId(receiptId)
    } else if (action === '归还核销') {
      activeTab.value = 'return'
      returnPermitId.value = receiptPermitId(receiptId)
    }
  } catch (error) {
    setMessage(error instanceof Error ? error.message : '回执处理失败', true)
  }
}

async function submitReturn() {
  setMessage('')
  returnResult.value = null
  try {
    const result = await returnPermit({
      permit_id: Number(returnPermitId.value),
      returned_at: returnedAt.value,
    })
    returnResult.value = result
    setMessage(result.message)
  } catch (error) {
    setMessage(error instanceof Error ? error.message : '归还核销失败', true)
  }
}
</script>
