import { apiDelete, apiGet, apiPost } from './base'

/**
 * 报表模板库 API：模板登记、解析状态、人工审核与原件下载。
 * 模板是平台共享资源，接口不区分个人空间。
 */
export const reportTemplateApi = {
  /** 列出模板；默认只返回各模板的当前版本 */
  list: async ({ query = '', status = '', currentOnly = true, limit = 200, offset = 0 } = {}) => {
    const params = new URLSearchParams()
    if (query) params.set('query', query)
    if (status) params.set('status', status)
    params.set('current_only', String(currentOnly))
    params.set('limit', String(limit))
    params.set('offset', String(offset))
    return apiGet(`/api/report-templates?${params.toString()}`)
  },

  /** 模板详情：字段清单、待审候选与标准字段字典 */
  get: async (id) => apiGet(`/api/report-templates/${encodeURIComponent(id)}`),

  /** 单份上传，请求内完成解析 */
  upload: async (file, meta = {}) => {
    const form = new FormData()
    form.append('file', file)
    if (meta.name) form.append('name', meta.name)
    if (meta.hospital) form.append('hospital', meta.hospital)
    if (meta.description) form.append('description', meta.description)
    return apiPost('/api/report-templates', form)
  },

  /** 批量上传：多份文件或 zip，解析交给后台任务 */
  uploadBatch: async (files) => {
    const form = new FormData()
    files.forEach((file) => form.append('files', file))
    return apiPost('/api/report-templates/batch', form)
  },

  /** 提交人工审核结论 */
  review: async (id, decisions) =>
    apiPost(`/api/report-templates/${encodeURIComponent(id)}/review`, { decisions }),

  /** 重新解析解析失败或停在 pending 的模板 */
  reparse: async (id) => apiPost(`/api/report-templates/${encodeURIComponent(id)}/reparse`, {}),

  /** 下载模板原件 */
  download: async (id) =>
    apiGet(`/api/report-templates/${encodeURIComponent(id)}/download`, {}, true, 'blob'),

  /** 删除模板记录 */
  remove: async (id) => apiDelete(`/api/report-templates/${encodeURIComponent(id)}`)
}
