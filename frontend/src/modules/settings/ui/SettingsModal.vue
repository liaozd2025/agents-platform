<template>
  <div class="settings-modal">
    <div class="settings-container">
      <aside class="settings-sider" aria-label="系统设置导航">
        <button type="button" class="settings-back-btn" @click="handleClose">
          <ArrowLeft :size="16" />
          <span>返回应用</span>
        </button>

        <a-input
          v-model:value="settingsSearch"
          allow-clear
          placeholder="搜索设置..."
          class="settings-search"
          aria-label="搜索设置"
        >
          <template #prefix><Search :size="15" /></template>
        </a-input>

        <nav class="settings-sider-nav">
          <section v-for="group in navigationGroups" :key="group.label" class="nav-group">
            <div class="nav-group-label">{{ group.label }}</div>
            <RouterLink
              v-for="item in group.items"
              :key="item.id"
              :to="{ path: item.path, query: route.query }"
              class="sider-item"
              :class="{ activesec: activeTab === item.id }"
              :aria-current="activeTab === item.id ? 'page' : undefined"
            >
              <component :is="settingsTabIcons[item.id]" class="icon" :size="17" />
              <span>{{ item.label }}</span>
            </RouterLink>
          </section>

          <a-empty
            v-if="!navigationGroups.length"
            :image="false"
            description="未找到设置项"
            class="settings-nav-empty"
          />
        </nav>

        <div class="settings-sider-footer">
          <div v-if="userStore.isLoggedIn" class="settings-user-summary">
            <FallbackAvatar
              :src="userStore.avatar"
              :name="userStore.displayName || userStore.username"
              :seed="userStore.uid || userStore.username"
              kind="user"
              :size="28"
              shape="circle"
              :alt="userStore.displayName || userStore.username"
            />
            <!-- 优先展示中文姓名，未维护姓名时回退到登录账号。 -->
            <span class="summary-name">{{ userStore.displayName || userStore.username || userStore.uid }}</span>
            <span class="summary-role">{{ assignedRolesText }}</span>
          </div>
        </div>
      </aside>

      <header class="settings-mobile-header">
        <button type="button" class="settings-back-btn" @click="handleClose">
          <ArrowLeft :size="16" />
          <span>返回应用</span>
        </button>
        <span class="mobile-title">系统设置</span>
      </header>

      <nav class="settings-mobile-nav" aria-label="系统设置导航">
        <RouterLink
          v-for="item in mobileNavigationItems"
          :key="item.id"
          :to="{ path: item.path, query: route.query }"
          class="nav-item"
          :class="{ active: activeTab === item.id }"
          :aria-current="activeTab === item.id ? 'page' : undefined"
        >
          {{ item.label }}
        </RouterLink>
      </nav>

      <main class="settings-content-wrapper">
        <div
          class="settings-content"
          :class="{ 'wide-settings-content': ['user', 'role'].includes(activeTab) }"
        >
          <div v-show="activeTab === 'account'" v-if="userStore.isLoggedIn && loadedTabs.has('account')">
            <AccountSettingsComponent />
          </div>

          <!-- 菜单隐藏之外，内容区也仅为管理员挂载，防止直接访问路径加载页面。 -->
          <div v-show="activeTab === 'apiKeys'" v-if="loadedTabs.has('apiKeys') && userStore.hasPermission('system_config:manage')">
            <ApiKeyManagementComponent />
          </div>

          <!-- 与菜单保持一致，普通用户不能加载环境变量设置。 -->
          <div v-show="activeTab === 'agentEnv'" v-if="loadedTabs.has('agentEnv') && userStore.hasPermission('system_config:manage')">
            <AgentEnvSettingsCard />
          </div>

          <div v-show="activeTab === 'base'" v-if="userStore.hasPermission('system_config:manage') && loadedTabs.has('base')">
            <div class="settings-page-header">
              <div class="settings-page-title">基本设置</div>
              <p class="settings-page-description">配置系统默认模型与服务链接。</p>
            </div>
            <BasicSettingsSection />
          </div>

          <div v-show="activeTab === 'security'" v-if="loadedTabs.has('security') && userStore.hasPermission('system_config:manage')">
            <SecuritySettingsSection />
          </div>

          <div v-show="activeTab === 'ocr'" v-if="userStore.hasPermission('ocr:manage') && loadedTabs.has('ocr')">
            <div class="settings-page-header">
              <div class="settings-page-title">OCR 配置</div>
              <p class="settings-page-description">配置系统默认 OCR 方法及相关服务参数。</p>
            </div>
            <OCRSettingsSection />
          </div>

          <div v-show="activeTab === 'user'" v-if="loadedTabs.has('user') && userStore.hasPermission('user:read')">
            <UserManagementComponent />
          </div>

          <div
            v-show="activeTab === 'department'"
            v-if="
              loadedTabs.has('department') && (userStore.hasPermission('department:read') ||
              userStore.hasPermission('department:read_all'))
            "
          >
            <DepartmentManagementComponent />
          </div>

          <div v-show="activeTab === 'role'" v-if="loadedTabs.has('role') && userStore.hasPermission('role:read')">
            <RoleManagementComponent />
          </div>
        </div>
      </main>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { useConfigStore } from '@/modules/settings/model/config.js'
import { useUserStore } from '@/modules/identity'
import {
  ArrowLeft,
  CircleUser,
  Key,
  ScanText,
  Search,
  Settings,
  ShieldCheck,
  SquareTerminal,
  User,
  Users
} from '@lucide/vue'
import { createAsyncPanel } from '@/shared/lib/asyncPanel.js'

const AccountSettingsComponent = createAsyncPanel(
  () => import('@/modules/settings/ui/AccountSettingsComponent.vue')
)
const AgentEnvSettingsCard = createAsyncPanel(() => import('@/modules/settings/ui/AgentEnvSettingsCard.vue'))
const BasicSettingsSection = createAsyncPanel(() => import('@/modules/settings/ui/BasicSettingsSection.vue'))
const SecuritySettingsSection = createAsyncPanel(() => import('@/modules/settings/ui/SecuritySettingsSection.vue'))
const OCRSettingsSection = createAsyncPanel(() => import('@/modules/settings/ui/OCRSettingsSection.vue'))
const ApiKeyManagementComponent = createAsyncPanel(
  () => import('@/modules/settings/ui/ApiKeyManagementComponent.vue')
)
const UserManagementComponent = createAsyncPanel(
  () => import('@/modules/settings/ui/UserManagementComponent.vue')
)
const DepartmentManagementComponent = createAsyncPanel(
  () => import('@/modules/settings/ui/DepartmentManagementComponent.vue')
)
const RoleManagementComponent = createAsyncPanel(() => import('@/modules/settings/ui/RoleManagementComponent.vue'))
import FallbackAvatar from '@/shared/ui/FallbackAvatar.vue'
import { getSettingsNavigationGroups } from '@/shared/lib/settingsNavigation.js'
import { sanitizeRedirect } from '@/modules/identity'

const settingsTabIcons = {
  account: CircleUser,
  agentEnv: SquareTerminal,
  base: Settings,
  security: ShieldCheck,
  user: User,
  department: Users,
  role: ShieldCheck,
  apiKeys: Key,
  ocr: ScanText
}
const loadedTabs = ref(new Set())
const configStore = useConfigStore()
const userStore = useUserStore()
const route = useRoute()
const router = useRouter()
const activeTab = computed(() => route.meta.settingsTab)
const settingsSearch = ref('')

const permissions = computed(() => ({
  isLoggedIn: userStore.isLoggedIn,
  effectivePermissions: userStore.effectivePermissions
}))
const allNavigationGroups = computed(() => getSettingsNavigationGroups(permissions.value))
const navigationGroups = computed(() =>
  getSettingsNavigationGroups(permissions.value, settingsSearch.value)
)
const mobileNavigationItems = computed(() =>
  allNavigationGroups.value.flatMap((group) => group.items)
)
const assignedRolesText = computed(
  () => userStore.userRoles.map((role) => role.name).join('、') || '未分配角色'
)

const handleClose = () => {
  router.push(sanitizeRedirect(route.query.returnTo || '/workspace'))
}

onMounted(async () => {
  if (!userStore.hasPermission('system_config:manage') || Object.keys(configStore.config).length) {
    return
  }

  try {
    await configStore.refreshConfig()
  } catch (error) {
    console.warn('加载系统配置失败:', error)
  }
})
watch(activeTab, (tab) => { if (tab) loadedTabs.value.add(tab) }, { immediate: true })
</script>

<style lang="less">
.settings-modal.ant-modal {
  .ant-modal-content {
    border: 1px solid var(--gray-200);
    border-radius: 12px;
    display: flex;
    flex-direction: column;
    position: relative;
    padding: 0;
    overflow: hidden;
  }

  .ant-modal-body {
    padding: 0;
  }
}

.settings-container {
  display: flex;
  height: min(84vh, 840px);
  width: 100%;
  height: 100dvh;
  overflow: hidden;
}

.settings-modal .settings-container {
  display: flex;
  width: 100%;
  height: 100dvh;
  overflow: hidden;
  background: var(--gray-0);
}

.settings-modal .settings-back-btn {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  min-height: 36px;
  padding: 8px 10px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--gray-700);
  font-size: 14px;
  cursor: pointer;

  &:hover {
    background: var(--gray-150);
    color: var(--gray-900);
  }

  &:focus-visible {
    outline: 2px solid var(--main-400);
    outline-offset: 2px;
  }
}

.settings-modal .settings-sider {
  display: flex;
  flex: 0 0 264px;
  flex-direction: column;
  height: 100%;
  padding: 14px 12px;
  overflow: hidden;
  border-right: 1px solid var(--gray-150);
  background: var(--gray-50);

  .settings-back-btn {
    width: 100%;
  }
}

.settings-modal .settings-search {
  margin: 8px 2px 12px;

  &.ant-input-affix-wrapper {
    height: 34px;
    border-color: var(--gray-200);
    border-radius: 8px;
    background: var(--gray-0);

    .ant-input-prefix {
      color: var(--gray-500);
    }
  }
}

.settings-modal .settings-sider-nav {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
  overflow-y: auto;
}

.settings-modal .nav-group + .nav-group {
  margin-top: 8px;
}

.settings-modal .nav-group-label {
  padding: 8px 10px 4px;
  color: var(--gray-500);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.06em;
}

.settings-modal .sider-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 36px;
  padding: 8px 10px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--gray-700);
  font-size: 14px;
  text-align: left;
  text-decoration: none;
  cursor: pointer;

  &:hover {
    background: var(--gray-150);
  }

  &:focus-visible {
    outline: 2px solid var(--main-400);
    outline-offset: -2px;
  }

  &.activesec {
    background: var(--gray-200);
    color: var(--main-700);
    font-weight: 500;
  }

  .icon {
    flex-shrink: 0;
  }
}

.settings-modal .settings-nav-empty {
  margin-top: 28px;

  .ant-empty-description {
    color: var(--gray-500);
    font-size: 13px;
  }
}

.settings-modal .settings-sider-footer {
  margin-top: auto;
  padding-top: 12px;
}

.settings-modal .settings-user-summary {
  display: flex;
  align-items: center;
  gap: 9px;
  margin-top: 12px;
  padding: 12px 10px 2px;
  border-top: 1px solid var(--gray-150);
  color: var(--gray-700);
  font-size: 13px;

  .summary-name {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  .summary-role {
    margin-left: auto;
    color: var(--gray-500);
    font-size: 12px;
    white-space: nowrap;
  }
}

.settings-modal .settings-content-wrapper {
  flex: 1;
  min-width: 0;
  height: 100%;
  overflow-y: auto;
  background: var(--gray-0);
}

.settings-modal .settings-content {
  width: 100%;
  max-width: 880px;
  min-height: 100%;
  margin: 0 auto;
  padding: 56px 48px 96px;

  .model-providers-section,
  .user-management,
  .department-management,
  .apikey-management {
    min-height: auto;
  }

  .settings-page-header {
    margin-bottom: 26px;
  }

  .header-section {
    display: flex;
    justify-content: space-between;
    gap: 16px;
  }

  .header-content {
    flex: 1;
    min-width: 0;
  }

  .settings-page-title {
    margin: 0;
    color: var(--gray-900);
    font-size: 26px;
    font-weight: 600;
    line-height: 1.3;
  }

  .settings-page-description {
    margin: 7px 0 0;
    color: var(--gray-600);
    font-size: 14px;
    line-height: 1.55;
  }

  .section-subtitle {
    margin: 0;
    color: var(--gray-900);
    font-size: 16px;
    font-weight: 500;
  }

  .add-btn {
    display: inline-flex;
    flex-shrink: 0;
    align-items: center;
    gap: 6px;
  }

  .account-settings,
  .agent-env-settings,
  .apikey-management,
  .user-management,
  .department-management {
    // 子模块使用 scoped 样式，这里统一全屏设置中心的页面标题层级。
    > .header-section {
      align-items: flex-start !important;
      margin-bottom: 26px !important;

      > .header-content {
        > .section-title {
          margin: 0 !important;
          color: var(--gray-900) !important;
          font-size: 26px !important;
          font-weight: 600 !important;
          line-height: 1.3 !important;
        }

        > .section-description {
          margin: 7px 0 0 !important;
          color: var(--gray-600) !important;
          font-size: 14px !important;
          line-height: 1.55 !important;
        }
      }
    }
  }
}

.settings-modal .settings-content.wide-settings-content {
  max-width: 1120px;
  padding-top: 36px;
}

.settings-modal .settings-mobile-header,
.settings-modal .settings-mobile-nav {
  display: none;
}

@media (max-width: 900px) {
  .settings-modal .settings-container {
    flex-direction: column;
  }

  .settings-modal .settings-sider {
    display: none;
  }

  .settings-modal .settings-mobile-header {
    position: relative;
    display: flex;
    flex-shrink: 0;
    align-items: center;
    min-height: 52px;
    padding: 8px 12px;
    border-bottom: 1px solid var(--gray-150);
    background: var(--gray-50);

    .mobile-title {
      position: absolute;
      left: 50%;
      color: var(--gray-900);
      font-size: 15px;
      font-weight: 600;
      transform: translateX(-50%);
    }
  }

  .settings-modal .settings-mobile-nav {
    display: flex;
    flex-shrink: 0;
    padding: 0 8px;
    overflow-x: auto;
    border-bottom: 1px solid var(--gray-150);
    background: var(--gray-0);
    scrollbar-width: none;

    &::-webkit-scrollbar {
      display: none;
    }

    .nav-item {
      flex-shrink: 0;
      padding: 12px 14px 10px;
      border: none;
      border-bottom: 2px solid transparent;
      background: transparent;
      color: var(--gray-600);
      font-size: 14px;
      font-weight: 500;
      text-decoration: none;
      white-space: nowrap;
      cursor: pointer;

      &.active {
        border-bottom-color: var(--main-color);
        color: var(--main-color);
      }

      &:focus-visible {
        outline: 2px solid var(--main-400);
        outline-offset: -3px;
      }
    }
  }

  .settings-modal .settings-content-wrapper {
    height: auto;
  }

  .settings-modal .settings-content {
    max-width: none;
    padding: 28px 20px 64px;

    .settings-page-title {
      font-size: 22px;
    }

    .account-settings,
    .agent-env-settings,
    .apikey-management,
    .user-management,
    .department-management {
      > .header-section {
        flex-wrap: wrap;
        margin-bottom: 22px !important;

        > .header-content > .section-title {
          font-size: 22px !important;
        }
      }
    }
  }

  .settings-modal .settings-content.wide-settings-content {
    padding-top: 28px;
  }
}
</style>
