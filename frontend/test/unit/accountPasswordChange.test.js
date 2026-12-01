import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'

// 普通用户在「账户设置」页自助修改登录密码的装配链：
// auth_api 暴露 changePassword → 组件收集三个输入并调用接口 → 字段名与后端 UserPasswordChange 一致。
// 这里按项目既有风格用源码断言固定契约，字段名写错会直接让接口 422，属于必须在测试里钉住的点。
const readSource = (relativePath) =>
  readFileSync(new URL(`../../src/${relativePath}`, import.meta.url), 'utf8')

test('auth_api 暴露 changePassword 并请求 PUT /api/auth/password', () => {
  const source = readSource('apis/auth_api.js')

  assert.match(
    source,
    /async function changePassword\(passwordData\) \{\s*return apiPut\('\/api\/auth\/password', passwordData\)/
  )
  // 必须挂到导出对象上，否则组件拿不到这个方法
  assert.match(source, /^\s*changePassword,$/m)
})

test('改密弹窗校验三个输入，仅发送原密码与新密码，关闭时清空', () => {
  const account = readSource('modules/settings/ui/AccountSettingsComponent.vue')
  const dialog = readSource('modules/settings/ui/ChangePasswordModal.vue')
  assert.match(account, /<ChangePasswordModal v-model:open="passwordModalOpen"/)
  for (const field of ['current_password', 'new_password', 'confirmation']) {
    assert.ok(dialog.includes(`v-model:value="passwords.${field}"`))
    assert.ok(dialog.includes(`passwords.${field} = ''`))
  }
  assert.match(dialog, /min: 8/)
  assert.match(dialog, /value !== passwords.new_password/)
  assert.match(dialog, /passwords.current_password === passwords.new_password/)
  assert.match(dialog, /authApi.changePassword\(\{\s*old_password: passwords.current_password,\s*new_password: passwords.new_password\s*\}\)/)
  assert.match(dialog, /请确认原密码是否正确/)
})
