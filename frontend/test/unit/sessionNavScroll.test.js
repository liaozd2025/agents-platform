import assert from 'node:assert/strict'
import test from 'node:test'
import { createPinia, disposePinia, setActivePinia } from 'pinia'
import { createSSRApp, h, nextTick, reactive } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { createTestServer } from '../helpers/createTestServer.js'

test('会话列表仅在可见且接近底部时自动加载一页', async (t) => {
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }
  const server = await createTestServer({ server: { middlewareMode: true } })
  const pinia = createPinia()
  setActivePinia(pinia)
  t.after(async () => { disposePinia(pinia); await server.close(); delete globalThis.localStorage })
  const { default: Section } = await server.ssrLoadModule('/src/modules/session/ui/SessionNavSection.vue')
  const props = reactive({ projects: [], chatsList: [], visible: true, hasMoreChats: true, isLoadingMore: false, projectsLoading: false, chatsLoading: false })
  const events = []
  let state
  const app = createSSRApp({ setup() {
    state = Section.setup(props, { expose() {}, emit: event => events.push(event) })
    return () => h('div')
  } })
  app.use(pinia)
  await renderToString(app)
  state.listElement.value = { scrollTop: 180, scrollHeight: 500, clientHeight: 200 }
  state.recentExpanded.value = true
  state.saveScrollPosition()
  assert.equal(state.navigationScrollTop.value, 180)
  assert.deepEqual(events, [])
  state.listElement.value.scrollTop = 181
  state.saveScrollPosition()
  state.saveScrollPosition()
  assert.deepEqual(events, ['load-more-chats'])
  await nextTick()
  for (const [key, value] of [['visible', false], ['hasMoreChats', false], ['isLoadingMore', true], ['chatsLoading', true]]) {
    props[key] = value
    state.saveScrollPosition()
    props[key] = !value
  }
  state.recentExpanded.value = false
  state.saveScrollPosition()
  assert.deepEqual(events, ['load-more-chats'])
})
