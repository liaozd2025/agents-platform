<template>
  <div class="report-template-page extension-page-root">
    <PageShoulder search-placeholder="搜索模板名称、医院或标识..." v-model:search="searchQuery">
      <template #actions>
        <a-button class="yuxi-refresh-button lucide-icon-btn" :disabled="loading" @click="fetchList">
          <RefreshCw :size="14" class="page-shoulder-refresh-icon" :class="{ 'is-spinning': loading }" />
        </a-button>
        <a-upload
          multiple
          accept=".docx,.zip"
          :show-upload-list="false"
          :custom-request="handleUpload"
          :disabled="uploading"
        >
          <a-button type="primary" :loading="uploading" class="lucide-icon-btn">
            <Upload :size="14" />
            <span>上传模板</span>
          </a-button>
        </a-upload>
      </template>
    </PageShoulder>

    <div class="report-template-hint">
      模板上传后会自动解析字段；状态为「待审核」的模板需确认字段落点后才能被智能体用于填表。
      支持单选或多选 .docx，也可上传 .zip 压缩包批量登记。
    </div>

    <div class="report-template-body">
      <a-table
        :data-source="filteredTemplates"
        :columns="columns"
        :loading="loading"
        :pagination="{ pageSize: 20, showSizeChanger: false }"
        row-key="id"
        size="middle"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'template'">
            <div class="template-name" @click="openDetail(record)">{{ record.name }}</div>
            <div class="template-slug">
              {{ record.slug }} · v{{ record.version }}
              <template v-if="record.hospital"> · {{ record.hospital }}</template>
            </div>
          </template>
          <template v-else-if="column.key === 'fields'">
            <div class="template-count">{{ record.field_count }}</div>
            <div class="template-slug">{{ record.filled_slots }} 个写入位</div>
          </template>
          <template v-else-if="column.key === 'coverage'">
            <div class="template-count">{{ coverageText(record) }}</div>
          </template>
          <template v-else-if="column.key === 'types'">
            <div class="template-chips">
              <a-tooltip v-for="chip in typeChips(record)" :key="chip.text" :title="chip.title">
                <span class="template-chip" :class="`is-${chip.cls}`">{{ chip.text }}</span>
              </a-tooltip>
              <a-tooltip v-if="!typeChips(record).length" :title="typeDistribution(record)">
                <span class="template-chip is-mute">全可填</span>
              </a-tooltip>
            </div>
          </template>
          <template v-else-if="column.key === 'status'">
            <div class="template-chips">
              <a-tooltip :title="statusText(record).title">
                <span class="template-chip" :class="`is-${statusText(record).cls}`">
                  {{ statusText(record).text }}
                </span>
              </a-tooltip>
              <a-tooltip v-if="missingCount(record)" title="必填字段在模板里没有位置">
                <span class="template-chip is-mute">缺必填 {{ missingCount(record) }}</span>
              </a-tooltip>
            </div>
          </template>
          <template v-else-if="column.key === 'created_at'">
            <span class="template-time">{{ formatTime(record.created_at) }}</span>
          </template>
          <template v-else-if="column.key === 'actions'">
            <div class="template-actions">
              <a-button type="primary" size="small" @click="openDetail(record)">详情</a-button>
              <a-button size="small" :disabled="!record.review_count" @click="openDetail(record)">
                审核
              </a-button>
              <a-button size="small" type="text" danger @click="handleDelete(record)">删除</a-button>
            </div>
          </template>
        </template>
      </a-table>
    </div>

    <a-drawer
      v-model:open="detailVisible"
      :title="detail?.name || '模板详情'"
      width="880"
      :destroy-on-close="true"
    >
      <template #extra>
        <a-space :size="8">
          <a-button size="small" @click="handleDownload(detail)">下载原件</a-button>
          <a-button
            v-if="detail && (detail.status === 'pending' || detail.status === 'failed')"
            size="small"
            @click="handleReparse(detail)"
          >
            重新解析
          </a-button>
        </a-space>
      </template>

      <a-spin :spinning="detailLoading">
        <div v-if="detail" class="template-detail">
          <a-descriptions :column="3" size="small" bordered>
            <a-descriptions-item label="标识">{{ detail.slug }}</a-descriptions-item>
            <a-descriptions-item label="版本">v{{ detail.version }}</a-descriptions-item>
            <a-descriptions-item label="状态">{{ statusText(detail).text }}</a-descriptions-item>
            <a-descriptions-item label="适用医院">{{ detail.hospital || '—' }}</a-descriptions-item>
            <a-descriptions-item label="原文文件">{{ detail.source_filename }}</a-descriptions-item>
            <a-descriptions-item label="上传者">{{ detail.created_by || '—' }}</a-descriptions-item>
            <a-descriptions-item label="字段数">{{ detail.field_count }}</a-descriptions-item>
            <a-descriptions-item label="可写位">{{ detail.filled_slots }}</a-descriptions-item>
            <a-descriptions-item label="覆盖率">{{ coverageText(detail) }}</a-descriptions-item>
          </a-descriptions>

          <div v-if="detail.type_stats" class="template-chips">
            <a-tooltip
              v-for="chip in typeChips(detail)"
              :key="chip.text"
              :title="chip.title"
            >
              <span class="template-chip" :class="`is-${chip.cls}`">{{ chip.text }}</span>
            </a-tooltip>
            <a-tooltip
              v-if="detail.type_stats.required_missing?.length"
              :title="`必填字段在模板里没有位置：${detail.type_stats.required_missing.join('、')}`"
            >
              <span class="template-chip is-mute">
                缺必填 {{ detail.type_stats.required_missing.length }}
              </span>
            </a-tooltip>
          </div>

          <a-alert
            v-if="detail.status === 'failed'"
            type="error"
            show-icon
            class="template-detail-alert"
            :message="detail.error || '解析失败'"
          />

          <div v-if="reviewRows.length" class="template-section">
            <div class="template-section-title">
              待人工确认的字段落点（{{ reviewRows.length }}）
            </div>
            <div class="template-section-desc">
              解析时无法确定这些标签对应哪个标准字段。确认后模板才能用于填表；不采用的落点会被跳过。
            </div>
            <a-table
              :data-source="reviewRows"
              :columns="reviewColumns"
              :pagination="false"
              row-key="idx"
              size="small"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'label'">{{ record.label || '（无标签）' }}</template>
                <template v-else-if="column.key === 'slot'">
                  <span class="template-slot">{{ record.slot || '—' }}</span>
                </template>
                <template v-else-if="column.key === 'confidence'">
                  {{ Math.round((record.confidence || 0) * 100) }}%
                </template>
                <template v-else-if="column.key === 'field'">
                  <a-select
                    v-model:value="reviewDraft[record.idx].field_key"
                    size="small"
                    style="width: 100%"
                    show-search
                    option-filter-prop="label"
                    placeholder="选择标准字段"
                    :options="fieldOptions"
                    :disabled="!reviewDraft[record.idx].accept"
                  />
                </template>
                <template v-else-if="column.key === 'accept'">
                  <a-switch v-model:checked="reviewDraft[record.idx].accept" size="small" />
                </template>
              </template>
            </a-table>
            <div class="template-section-actions">
              <a-button type="primary" :loading="reviewing" @click="submitReview">提交审核</a-button>
            </div>
          </div>

          <div v-if="detail.fields?.length" class="template-section">
            <div class="template-section-title">已绑定字段（{{ detail.fields.length }}）</div>
            <a-table
              :data-source="boundFields"
              :columns="boundColumns"
              :pagination="false"
              row-key="key"
              size="small"
            >
              <template #bodyCell="{ column, record }">
                <template v-if="column.key === 'key'">
                  <span class="template-slot">{{ record.key }}</span>
                </template>
                <template v-else-if="column.key === 'name'">{{ record.name }}</template>
                <template v-else-if="column.key === 'type'">{{ record.type }}</template>
                <template v-else-if="column.key === 'slots'">{{ record.slots }}</template>
              </template>
            </a-table>
          </div>
        </div>
        <a-empty v-else description="未读取到模板详情" />
      </a-spin>
    </a-drawer>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { message, Modal } from 'ant-design-vue'
import { RefreshCw, Upload } from '@lucide/vue'
import { resolveApiErrorMessage } from '@/apis/base.js'
import { reportTemplateApi } from '@/apis/report_template_api.js'
import PageShoulder from '@/shared/ui/PageShoulder.vue'

const loading = ref(false)
const uploading = ref(false)
const templates = ref([])
const searchQuery = ref('')

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref(null)
const reviewing = ref(false)
const reviewDraft = reactive({})

// 列顺序与报表工作台一致：模板 → 字段 → 覆盖率 → 类型 → 状态 → 注册时间 → 操作
const columns = [
  { title: '模板', key: 'template', width: 320 },
  { title: '字段', key: 'fields', width: 100 },
  { title: '覆盖率', key: 'coverage', width: 90 },
  { title: '类型', key: 'types', width: 320 },
  { title: '状态', key: 'status', width: 160 },
  { title: '注册时间', key: 'created_at', width: 140 },
  { title: '操作', key: 'actions', width: 200 }
]

const reviewColumns = [
  { title: '模板标签', key: 'label' },
  { title: '位置类型', key: 'slot', width: 110 },
  { title: '置信度', key: 'confidence', width: 90 },
  { title: '标准字段', key: 'field', width: 260 },
  { title: '采用', key: 'accept', width: 70 }
]

const boundColumns = [
  { title: '字段 key', key: 'key', width: 220 },
  { title: '中文名', key: 'name' },
  { title: '类型', key: 'type', width: 100 },
  { title: '落点数', key: 'slots', width: 90 }
]

const filteredTemplates = computed(() => {
  const keyword = searchQuery.value.trim().toLowerCase()
  if (!keyword) return templates.value
  return templates.value.filter((item) =>
    [item.name, item.slug, item.hospital, item.description, item.source_filename]
      .filter(Boolean)
      .some((text) => String(text).toLowerCase().includes(keyword))
  )
})

const fieldOptions = computed(() =>
  (detail.value?.dictionary || []).map((item) => ({
    value: item.key,
    label: `${item.name}（${item.key}）`
  }))
)

const reviewRows = computed(() =>
  (detail.value?.candidates || []).filter((item) => item.policy === 'review')
)

const boundFields = computed(() => {
  const dictionary = new Map((detail.value?.dictionary || []).map((item) => [item.key, item]))
  return (detail.value?.fields || []).map((field) => ({
    key: field.key,
    name: dictionary.get(field.key)?.name || (field.locs?.[0]?.label ?? field.key),
    type: dictionary.get(field.key)?.type || 'text',
    slots: (field.locs || []).length
  }))
})

const statsOf = (record) => record?.type_stats || {}
const missingCount = (record) => (statsOf(record).required_missing || []).length

const coverageText = (record) => {
  const value = record?.coverage
  return value == null ? '—' : `${Math.round(Number(value) * 100)}%`
}

const formatTime = (value) => {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return String(value).replace('T', ' ').slice(5, 16)
  const pad = (num) => String(num).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(
    date.getMinutes()
  )}`
}

/**
 * 列表「类型」列的徽章，与解析产出的三本账一一对应：
 * 禁区（类型不可写）、未识别（判据没命中）、评分矩阵（量化表逐行）、
 * 不可见机制（窗体域/内容控件/域代码）。都为零时显示「全可填」并把类型分布放进 tooltip。
 */
const typeChips = (record) => {
  const stats = statsOf(record)
  const chips = []
  if (stats.blocked) {
    chips.push({
      cls: 'bad',
      text: `禁区 ${stats.blocked}`,
      title: '签字/审批/盖章、模板已预勾、版面结构文字：这些位置确定了也不能程序写，所以既不在字段里也不在待审里'
    })
  }
  if (stats.unknown_slot) {
    chips.push({
      cls: 'warn',
      text: `未识别 ${stats.unknown_slot}`,
      title: '现有判据没命中的形态：陌生模板里的缺口靠它冒出来，不是静默少提'
    })
  }
  if (stats.regions) {
    chips.push({
      cls: 'mute',
      text: `评分矩阵 ${stats.regions} 区/${stats.matrix_rows || 0} 行`,
      title: '量化评分表逐行登记进 regions，不当普通候选淹没字段'
    })
  }
  const kinds = Object.keys(stats.form_kinds || {})
  if (kinds.length) {
    chips.push({
      cls: 'mute',
      text: `不可见机制 ${kinds.length} 类`,
      title: `窗体域/内容控件/域代码等文本层看不见的机制：${kinds
        .map((kind) => `${kind}×${stats.form_kinds[kind]}`)
        .join(' ')}`
    })
  }
  return chips
}

const typeDistribution = (record) => {
  const tops = (statsOf(record).top_slots || []).map((item) => `${item.name} ${item.count}`)
  return tops.length ? `类型分布：${tops.join(' / ')}` : '没有字段类型统计'
}

const statusText = (record) => {
  const stats = statsOf(record)
  switch (record?.status) {
    case 'ready':
      return { cls: 'ok', text: '就绪', title: '字段落点已全部确认，可以被智能体用于填表' }
    case 'review':
      return {
        cls: 'warn',
        text: `待审 ${record.review_count ?? stats.unresolved ?? 0}`,
        title: '还有字段落点需要人工确认，确认后才能填表'
      }
    case 'failed':
      return { cls: 'bad', text: '解析失败', title: record.error || '解析失败' }
    case 'parsing':
      return { cls: 'mute', text: '解析中', title: '正在解析字段落点' }
    case 'pending':
      return { cls: 'mute', text: '排队中', title: '已登记，等待后台解析' }
    default:
      return { cls: 'mute', text: record?.status || '—', title: record?.status || '' }
  }
}

const fetchList = async () => {
  loading.value = true
  try {
    const result = await reportTemplateApi.list({ query: '' })
    templates.value = result?.items || []
  } catch (error) {
    message.error(resolveApiErrorMessage(error, '加载模板库失败'))
  } finally {
    loading.value = false
  }
}

const handleUpload = async ({ file, onSuccess, onError }) => {
  uploading.value = true
  try {
    // 压缩包走批量登记接口（后台解析），单份 docx 走同步解析接口。
    const isArchive = String(file.name || '').toLowerCase().endsWith('.zip')
    if (isArchive) {
      const batchResult = await reportTemplateApi.uploadBatch([file])
      const accepted = batchResult?.accepted || 0
      const rejected = batchResult?.rejected || []
      if (accepted) message.success(`已登记 ${accepted} 份模板，正在后台解析`)
      rejected.forEach((item) => message.warning(`${item.filename}：${item.reason}`))
      onSuccess?.(batchResult)
      await fetchList()
      return
    }
    const result = await reportTemplateApi.upload(file)
    const template = result
    if (template?.status === 'review') {
      message.warning(`已解析，还有 ${template.review_count} 处字段待审核`)
    } else {
      message.success('模板已上传并解析完成')
    }
    onSuccess?.(result)
    await fetchList()
    if (template?.id && template.status === 'review') await openDetail(template)
  } catch (error) {
    message.error(resolveApiErrorMessage(error, '上传模板失败'))
    onError?.(error)
  } finally {
    uploading.value = false
  }
}

const openDetail = async (record) => {
  detailVisible.value = true
  detailLoading.value = true
  detail.value = null
  try {
    const result = await reportTemplateApi.get(record.id)
    detail.value = result || null
    Object.keys(reviewDraft).forEach((key) => delete reviewDraft[key])
    for (const item of reviewRows.value) {
      reviewDraft[item.idx] = {
        accept: Boolean(item.field_key),
        field_key: item.field_key || undefined
      }
    }
  } catch (error) {
    message.error(resolveApiErrorMessage(error, '读取模板详情失败'))
  } finally {
    detailLoading.value = false
  }
}

const submitReview = async () => {
  if (!detail.value) return
  const decisions = reviewRows.value.map((item) => ({
    idx: item.idx,
    accept: Boolean(reviewDraft[item.idx]?.accept),
    field_key: reviewDraft[item.idx]?.field_key || null
  }))
  const missing = decisions.filter((item) => item.accept && !item.field_key)
  if (missing.length) {
    message.warning('已采用的行必须选择标准字段')
    return
  }
  reviewing.value = true
  try {
    const result = await reportTemplateApi.review(detail.value.id, decisions)
    detail.value = result || detail.value
    message.success(
      detail.value.status === 'ready' ? '审核完成，模板已可用于填表' : '已保存审核结果'
    )
    await fetchList()
  } catch (error) {
    message.error(resolveApiErrorMessage(error, '提交审核失败'))
  } finally {
    reviewing.value = false
  }
}

const handleReparse = async (record) => {
  try {
    await reportTemplateApi.reparse(record.id)
    message.success('已提交重新解析')
    await fetchList()
  } catch (error) {
    message.error(resolveApiErrorMessage(error, '重新解析失败'))
  }
}

const handleDownload = async (record) => {
  if (!record?.id) return
  try {
    // apiGet 在 blob 模式下返回原始 Response，需要再取出二进制。
    const response = await reportTemplateApi.download(record.id)
    const blob = await response.blob()
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = record.source_filename || `${record.slug}.docx`
    link.click()
    URL.revokeObjectURL(url)
  } catch (error) {
    message.error(resolveApiErrorMessage(error, '下载模板失败'))
  }
}

const handleDelete = (record) => {
  Modal.confirm({
    title: `删除模板 ${record.name}`,
    content: '删除后该模板不再出现在模板库；同一标识的其它版本会回退为当前版本。',
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        await reportTemplateApi.remove(record.id)
        message.success('模板已删除')
        if (detail.value?.id === record.id) detailVisible.value = false
        await fetchList()
      } catch (error) {
        message.error(resolveApiErrorMessage(error, '删除模板失败'))
      }
    }
  })
}

watch(searchQuery, (value) => {
  if (!value) void fetchList()
})

onMounted(fetchList)

defineExpose({ fetchList, loading })
</script>

<style lang="less" scoped>
.report-template-page {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
}

.report-template-hint {
  padding: 10px var(--page-padding) 0;
  color: var(--gray-500);
  font-size: 12px;
  line-height: 18px;
}

.report-template-body {
  flex: 1;
  min-height: 0;
  padding: 12px var(--page-padding) 24px;
  overflow-y: auto;
}

.template-name {
  color: var(--gray-900);
  font-weight: 600;
  cursor: pointer;

  &:hover {
    color: var(--main-color);
  }
}

.template-slug {
  margin-top: 2px;
  color: var(--gray-400);
  font-size: 12px;
}

.template-count {
  color: var(--gray-900);
  font-variant-numeric: tabular-nums;
}

.template-time {
  color: var(--gray-500);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.template-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

/* 徽章配色沿用报表工作台：可写=青、待确认=琥珀、禁区=红、结构性事实=灰 */
.template-chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 9px;
  border-radius: 20px;
  font-size: 12px;
  line-height: 18px;
  white-space: nowrap;

  &.is-ok {
    color: var(--main-color);
    background: color-mix(in srgb, var(--main-color) 12%, transparent);
  }

  &.is-warn {
    color: #b45309;
    background: #fdf3e3;
  }

  &.is-bad {
    color: #b42318;
    background: #fdeceb;
  }

  &.is-mute {
    color: var(--gray-500);
    background: var(--gray-100, #f0f2f5);
  }
}

.template-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.template-detail {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.template-detail-alert {
  margin-top: -4px;
}

.template-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.template-section-title {
  color: var(--gray-800);
  font-size: 14px;
  font-weight: 600;
}

.template-section-desc {
  color: var(--gray-500);
  font-size: 12px;
  line-height: 18px;
}

.template-section-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

.template-slot {
  color: var(--gray-600);
  font-family: var(--font-mono, monospace);
  font-size: 12px;
}
</style>
