import assert from 'node:assert/strict'
import test from 'node:test'

import {
  SETTINGS_ROUTES,
  getSettingsNavigationGroups
} from '../../src/shared/lib/settingsNavigation.js'

test('所有设置菜单都有独立路由', () => {
  assert.deepEqual(
    SETTINGS_ROUTES.map(({ id, path }) => [id, path]),
    [
      ['account', '/settings/account'],
      ['agentEnv', '/settings/agent-env'],
      ['base', '/settings/base'],
      ['security', '/settings/security'],
      ['user', '/settings/user'],
      ['department', '/settings/department'],
      ['role', '/settings/role'],
      ['apiKeys', '/settings/api-keys'],
      ['ocr', '/settings/ocr']
    ]
  )
})

test('设置导航按权限分组并支持搜索', () => {
  const fullPermissionGroups = getSettingsNavigationGroups(
    {
      isLoggedIn: true,
      effectivePermissions: [
        'department:read_all',
        'role:read',
        'role:manage',
        'user:read',
        'system_config:manage',
        'ocr:manage'
      ]
    },
    ''
  )
  assert.deepEqual(
    fullPermissionGroups.map((group) => [group.label, group.items.map((item) => item.id)]),
    [
      ['个人', ['account', 'agentEnv']],
      ['系统', ['base', 'security', 'user', 'department', 'role']],
      ['平台能力', ['apiKeys', 'ocr']]
    ]
  )

  const userGroups = getSettingsNavigationGroups(
    { isLoggedIn: true, effectivePermissions: [] },
    ''
  )
  assert.deepEqual(
    userGroups.map((group) => [group.label, group.items.map((item) => item.id)]),
    [['个人', ['account']]]
  )

  const managementGroups = getSettingsNavigationGroups(
    {
      isLoggedIn: true,
      effectivePermissions: [
        'role:read',
        'user:read',
        'system_config:manage',
        'ocr:manage'
      ]
    },
    ''
  )
  assert.deepEqual(
    managementGroups.map((group) => [group.label, group.items.map((item) => item.id)]),
    [
      ['个人', ['account', 'agentEnv']],
      ['系统', ['base', 'security', 'user', 'role']],
      ['平台能力', ['apiKeys', 'ocr']]
    ]
  )

  const searchResult = getSettingsNavigationGroups(
    {
      isLoggedIn: true,
      effectivePermissions: [
        'department:read',
        'role:read',
        'role:manage',
        'user:read',
        'system_config:manage',
        'ocr:manage'
      ]
    },
    '组织'
  )
  assert.deepEqual(searchResult, [
    {
      label: '系统',
      items: [{ id: 'department', label: '组织机构', path: '/settings/department' }]
    }
  ])

  assert.deepEqual(
    getSettingsNavigationGroups(
      {
        isLoggedIn: true,
        effectivePermissions: [
          'role:read',
          'role:manage',
          'user:read',
          'system_config:manage',
          'ocr:manage'
        ]
      },
      '角色'
    ),
    [
      {
        label: '系统',
        items: [{ id: 'role', label: '角色与权限', path: '/settings/role' }]
      }
    ]
  )

  assert.deepEqual(
    getSettingsNavigationGroups({ isLoggedIn: true, effectivePermissions: [] }, 'env'),
    []
  )
})

test('角色入口只依赖服务端有效权限', () => {
  const groups = getSettingsNavigationGroups({
    isLoggedIn: true,
    effectivePermissions: ['role:read']
  })

  assert.deepEqual(
    groups.map((group) => [group.label, group.items.map((item) => item.id)]),
    [
      ['个人', ['account']],
      ['系统', ['role']]
    ]
  )
})

test('用户管理入口只依赖服务端有效权限', () => {
  const groups = getSettingsNavigationGroups({
    isLoggedIn: true,
    effectivePermissions: ['user:read']
  })

  assert.deepEqual(
    groups.map((group) => [group.label, group.items.map((item) => item.id)]),
    [
      ['个人', ['account']],
      ['系统', ['user']]
    ]
  )
})

test('平台设置入口只依赖对应功能权限', () => {
  const groups = getSettingsNavigationGroups({
    isLoggedIn: true,
    effectivePermissions: ['system_config:manage', 'ocr:manage']
  })

  assert.deepEqual(
    groups.map((group) => [group.label, group.items.map((item) => item.id)]),
    [
      ['个人', ['account', 'agentEnv']],
      ['系统', ['base', 'security']],
      ['平台能力', ['apiKeys', 'ocr']]
    ]
  )
})
