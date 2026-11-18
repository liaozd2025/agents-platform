import { apiDelete, apiGet, apiPatch, apiPost } from './base'

/**
 * 产品事实表（Fact Layer）API 模块
 * 事实表已与知识库解耦，接口路径不依赖 kb_id；kbId 参数仅为兼容既有调用保留。
 */
export const factLayerApi = {
  /**
   * 获取产品事实表现值数据（宽表：一个产品一行，每个事实项一列）
   * @param {string} kbId - 保留参数兼容既有调用，实际请求不使用
   * @param {string} product - 产品名过滤（模糊匹配，可选）
   * @returns {Promise} - { columns, rows, total }
   */
  getFactLayerTable: async (kbId, product = '') => {
    const query = product ? `?product=${encodeURIComponent(product)}` : ''
    return apiGet(`/api/fact-layer${query}`)
  },

  /**
   * 编辑某个产品的事实项现值
   * @param {string} kbId - 保留参数兼容既有调用，实际请求不使用
   * @param {string} productId - 产品名（product_id）
   * @param {Object} updates - { 事实项: 新值 }，空字符串表示清空
   * @returns {Promise} - { updated, product_id, fact_items }
   */
  updateFactLayerRow: async (kbId, productId, updates) => {
    return apiPatch(`/api/fact-layer/${encodeURIComponent(productId)}`, { updates })
  },

  /**
   * 新增一个产品行
   * @param {string} kbId - 保留参数兼容既有调用，实际请求不使用
   * @param {string} productId - 产品名
   * @param {Object} values - 可选初始值 { 事实项: 值 }
   * @returns {Promise} - { created, product_id }
   */
  createFactLayerRow: async (kbId, productId, values = {}) => {
    return apiPost('/api/fact-layer', { product_id: productId, values })
  },

  /**
   * 删除一个产品行
   * @param {string} kbId - 保留参数兼容既有调用，实际请求不使用
   * @param {string} productId - 产品名
   * @returns {Promise} - { deleted, product_id }
   */
  deleteFactLayerRow: async (kbId, productId) => {
    return apiDelete(`/api/fact-layer/${encodeURIComponent(productId)}`)
  }
}
