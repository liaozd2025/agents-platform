import { parseOAEmbedAllowedOrigins } from './src/shared/lib/oaEmbedBridge.js'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath, URL } from 'node:url'
import { constants } from 'node:zlib'
import compression from 'compression'
import { defineConfig, loadEnv } from 'vite'
import esbuild from 'esbuild'
import vue from '@vitejs/plugin-vue'
import { fileViewerRenderers } from '@file-viewer/vite-plugin'

let jszipEsmPromise
const jszipBrowserBuild = () => {
  const wordRenderer = createRequire(import.meta.url).resolve('@file-viewer/renderer-word')
  const docx = createRequire(wordRenderer).resolve('@file-viewer/docx')
  return createRequire(docx).resolve('jszip/dist/jszip.min.js')
}
const jszipEsmPlugin = {
  name: 'yuxi-jszip-esm',
  enforce: 'pre',
  resolveId(id) {
    const normalized = String(id || '').split('?')[0]
    if (
      normalized === 'jszip' ||
      normalized.endsWith('/jszip/lib/index.js') ||
      normalized.endsWith('/jszip/dist/jszip.js') ||
      normalized.endsWith('/jszip/dist/jszip.min.js')
    ) {
      return '\0yuxi-jszip-esm'
    }
  },
  async load(id) {
    if (id !== '\0yuxi-jszip-esm') return
    jszipEsmPromise ??= esbuild
      .build({
        entryPoints: [jszipBrowserBuild()],
        bundle: true,
        format: 'esm',
        platform: 'browser',
        write: false,
        logLevel: 'silent'
      })
      .then((result) => result.outputFiles[0].text)
    return jszipEsmPromise
  }
}

// 只压缩开发模块及其内联 source map，API 代理和 SSE 直接流式交付。
const devModuleCompression = {
  name: 'dev-module-compression',
  configureServer(server) {
    const compress = compression({
      level: constants.Z_BEST_SPEED,
      brotli: { params: { [constants.BROTLI_PARAM_QUALITY]: 1 } }
    })
    server.middlewares.use('/src', compress)
    server.middlewares.use('/node_modules', compress)
    server.middlewares.use('/@vite', compress)
    server.middlewares.use('/@id', compress)
  }
}

/** 代理只发布实际连接地址，客户端自带的 X-Real-IP 不能成为可信身份。 */
function configureApiProxy(proxy) {
  proxy.on('proxyReq', (proxyRequest, request) => {
    const address = request.socket.remoteAddress
    if (address) proxyRequest.setHeader('X-Real-IP', address)
    else proxyRequest.removeHeader('X-Real-IP')
  })
}

// 快照只在构建进程读取，浏览器只接收展示字段；模型覆盖随锁定依赖更新。
const modelMetadataPlugin = {
  name: 'model-display-metadata',
  resolveId(id) {
    if (id === 'virtual:model-display-metadata') return '\0' + id
  },
  async load(id) {
    if (id !== '\0virtual:model-display-metadata') return
    const { providers } = await import('@opencode-ai/models/snapshot')
    const catalog = Object.fromEntries(
      Object.entries(providers).map(([providerId, provider]) => [
        providerId,
        {
          models: Object.fromEntries(
            Object.entries(provider.models).map(([modelId, model]) => [
              modelId,
              {
                modalities: { input: model.modalities?.input },
                limit: { context: model.limit?.context },
                cost: model.cost
              }
            ])
          )
        }
      ])
    )
    // 这是从快照生成的纯数据，逐字段源码映射会重复传输整份目录。
    return { code: `export const providers = ${JSON.stringify(catalog)}`, map: { mappings: '' } }
  }
}

const PDFJS_CMAPS_REQUEST_PATH = '/assets/pdfjs-cmaps/'

const pdfjsCmapsDir = fileURLToPath(new URL('./node_modules/pdfjs-dist/cmaps', import.meta.url))

// basename 限制请求只落在 cmaps 目录内的 .bcmap 文件上。
const resolvePdfjsCmapFile = (requestUrl) => {
  try {
    const name = path.basename(decodeURIComponent(String(requestUrl || '')))
    if (!name.endsWith('.bcmap')) return null
    const file = path.join(pdfjsCmapsDir, name)
    return fs.existsSync(file) ? file : null
  } catch {
    return null
  }
}

// pdf.js 的 CMap 资源随应用本地发布，预览不依赖外部 CDN；
// 开发态由中间件直读依赖目录，构建态复制进静态产物。
const pdfjsCmapsPlugin = {
  name: 'yuxi-pdfjs-cmaps',
  configureServer(server) {
    server.middlewares.use(PDFJS_CMAPS_REQUEST_PATH, (req, res, next) => {
      const file = resolvePdfjsCmapFile(req.url)
      if (!file) {
        next()
        return
      }
      res.setHeader('Content-Type', 'application/octet-stream')
      res.setHeader('Cache-Control', 'public, max-age=31536000, immutable')
      fs.createReadStream(file).pipe(res)
    })
  },
  generateBundle() {
    for (const entry of fs.readdirSync(pdfjsCmapsDir, { withFileTypes: true })) {
      if (!entry.isFile()) continue
      this.emitFile({
        type: 'asset',
        fileName: 'assets/pdfjs-cmaps/' + entry.name,
        source: fs.readFileSync(path.join(pdfjsCmapsDir, entry.name))
      })
    }
  }
}

export default defineConfig(({ mode }) => {
  // eslint-disable-next-line no-undef
  const env = loadEnv(mode, process.cwd(), '')
  const rawEmbedOrigins = env.VITE_YUXI_EMBED_ALLOWED_ORIGINS || ''
  const configuredEmbedOrigins = rawEmbedOrigins.split(/[\s,]+/).filter(Boolean)
  const embedOrigins = parseOAEmbedAllowedOrigins(rawEmbedOrigins)
  if (configuredEmbedOrigins.some((origin) => !embedOrigins.includes(origin))) {
    throw new Error('VITE_YUXI_EMBED_ALLOWED_ORIGINS 只能包含精确的 HTTP origin')
  }
  return {
    plugins: [
      jszipEsmPlugin,
      vue(),
      modelMetadataPlugin,
      pdfjsCmapsPlugin,
      // 只装配 Word / 表格 / PPTX，并把 Worker、WASM、字体复制到同源产物。
      // inject 关闭后，入口不会静态引入渲染器，预览组件首次打开时再加载虚拟模块。
      fileViewerRenderers({
        formats: ['docx', 'xlsx', 'xls', 'pptx'],
        inject: false,
        // SSR 单测不消费浏览器 Worker，生产构建与开发服务器各自发布。
        copyAssets: mode === 'test' ? false : { publicDir: 'node_modules/.cache/file-viewer' },
        // 按渲染器命名分包会把 Vite preload helper 放进演示文稿 chunk，入口随之静态加载该 chunk。
        // 保持默认拆包，预览组件的动态 import 仍把渲染器留在异步图里。
        chunkStrategy: 'none',
        missingRenderer: 'error'
      }),
      // 插件会把 docx/jszip 放进 optimizeDeps.include，SSR 测试服务器因此启动客户端预构建。
      // 这些依赖只在 Office 预览动态导入时才需要，开发态由 Vite 按需优化。
      {
        name: 'yuxi-office-deps-on-demand',
        enforce: 'post',
        configResolved(config) {
          const include = config.optimizeDeps?.include
          if (!Array.isArray(include)) return
          config.optimizeDeps.include = include.filter(
            (id) =>
              !id.startsWith('@file-viewer/') &&
              !id.startsWith('@xmldom/') &&
              id !== 'jszip' &&
              id !== 'pdf-lib'
          )
          // 按需预构建时仍按 CJS 互操作处理，避免浏览器把默认导入改写成不存在的具名导出。
          const needsInterop = new Set(config.optimizeDeps.needsInterop || [])
          needsInterop.add('@xmldom/xmldom')
          config.optimizeDeps.needsInterop = [...needsInterop]
          const exclude = new Set(config.optimizeDeps.exclude || [])
          exclude.add('jszip')
          exclude.add('@file-viewer/docx')
          config.optimizeDeps.exclude = [...exclude]
        }
      },
      devModuleCompression
    ],
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url))
      }
    },
    /*
     * 浏览器基线：终端存在 Chrome 86（内网没有 VPN 装不了新版浏览器），且要求「任何版本页面都要能渲染出来」，
     * 因此把构建目标从 Vite 8 默认的 chrome111 显式降到 chrome79（Vite/esbuild 可稳定降级的实用下限）。
     * - JS：rolldown/esbuild 按该目标降级语法（可选链、空值合并、逻辑赋值等都会被改写）；
     * - CSS：minify 阶段由 lightningcss 按同目标降级，可自动改写 inset / aspect-ratio / 原生嵌套 /
     *   逻辑属性等 —— 项目里 28 处 inset 因此不必手改。
     * 注意 two 点：
     * 1. antd 的组件样式是运行时注入的，不经过这里，由 App.vue 的 StyleProvider（hashPriority +
     *    逻辑属性 transformer）单独处理；
     * 2. 源码层面已经手工去掉了 85+ 语法（逻辑赋值）并补齐了 API polyfill，
     *    所以即使构建期降级未覆盖到的环境，页面也能渲染出来（可能样式降级，由顶部提示条告知用户）。
     */
    build: {
      target: ['chrome79'],
      cssTarget: ['chrome79']
    },
    /*
     * dev 模式专用：Vite 会先把依赖预构建到 node_modules/.vite/deps，其默认目标是 esnext 基线（不降级）。
     * 实测某个依赖产物里含逻辑赋值（||=，需 Chrome 85+），内网老内核会直接抛
     * SyntaxError: Unexpected token '='（报错定位在 .vite/deps/xxx.js），整个应用起不来。
     * 这里把预构建目标对齐到同一基线，保证「开发态也能在老内核上把页面渲染出来」。
     * 注意配置位：Vite 8 的依赖预构建已改用 rolldown，必须写 optimizeDeps.rolldownOptions.transform.target
     * —— optimizeDeps.esbuildOptions.target 在这个版本上不生效（踩过）。
     * 改这个值后需要让 dev server 重新预构建：重启 web 容器即可（缓存会自动失效重建）。
     */
    optimizeDeps: {
      rolldownOptions: {
        transform: {
          target: 'chrome79'
        }
      }
    },
    server: {
      headers: {
        'Content-Security-Policy': `frame-ancestors 'self'${embedOrigins.length ? ` ${embedOrigins.join(' ')}` : ''}`
      },
      proxy: {
        '^/.well-known/oauth-': {
          target: env.VITE_API_URL || 'http://api:5050',
          configure: configureApiProxy,
          changeOrigin: true
        },
        '^/api/mcp(?:/|$)': {
          target: env.VITE_API_URL || 'http://api:5050',
          configure: configureApiProxy,
          changeOrigin: false
        },
        '^/api': {
          target: env.VITE_API_URL || 'http://api:5050',
          configure: configureApiProxy,
          changeOrigin: true
        },
        '^/minio/public/': {
          target: env.VITE_MINIO_URL || 'http://minio:9000',
          changeOrigin: true,
          rewrite: (path) => path.replace(/^\/minio/, '')
        }
      },
      watch: {
        usePolling: true,
        interval: 1000,
        ignored: ['**/node_modules/**', '**/dist/**']
      },
      host: '0.0.0.0'
    }
  }
})
