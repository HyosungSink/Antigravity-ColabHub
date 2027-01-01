import { defineConfig } from 'vitepress'

const sidebar = [
  {
    text: '入门指南',
    collapsed: false,
    items: [
      { text: '文档总览', link: '/' },
      { text: '快速开始', link: '/guide/getting-started' },
      { text: '原生面板导览', link: '/guide/dashboard' },
      { text: '典型工作流', link: '/guide/workflows' },
    ],
  },
  {
    text: '算力治理与任务',
    collapsed: false,
    items: [
      { text: '云端看门狗与 CU 账单', link: '/features/watchdog-and-cost' },
      { text: '脱钩长任务与 0-Token 遥测', link: '/features/detached-jobs' },
      { text: '进阶抢卡队列 (Sniper)', link: '/features/gpu-sniper' },
    ],
  },
  {
    text: '连接、网络与韧性',
    collapsed: false,
    items: [
      { text: 'ControlMaster SSH 与端口转发', link: '/features/ssh-and-ports' },
      { text: '零依赖 6 级免 TUN 代理', link: '/features/proxy-engine' },
      { text: '保活、独立守护与零重启', link: '/features/keepalive-and-daemon' },
      { text: 'Drive 自愈与密钥保险库', link: '/features/drive-and-secrets' },
    ],
  },
  {
    text: 'API 与配置参考',
    collapsed: false,
    items: [
      { text: 'MCP 工具参考 (38 Tools)', link: '/reference/mcp-tools' },
      { text: '配置与数据目录', link: '/reference/configuration' },
    ],
  },
  {
    text: '架构与运维',
    collapsed: false,
    items: [
      { text: '系统架构与安全设计', link: '/architecture/overview' },
      { text: '常见问题与故障排查', link: '/architecture/troubleshooting' },
      { text: '更新日志', link: '/changelog' },
    ],
  },
]

export default defineConfig({
  lang: 'zh-CN',
  title: 'Antigravity-ColabHub',
  description:
    '面向 Google Antigravity 的原生 Google Colab MCP App 工作台技术文档：官方 OAuth、云端看门狗与 CU 账单、脱钩长任务、显存验收抢卡、ControlMaster SSH 端口转发、免 TUN 代理与零重启热重载。',
  base: '/Antigravity-ColabHub/',
  cleanUrls: true,
  lastUpdated: true,

  head: [
    ['link', { rel: 'icon', type: 'image/svg+xml', href: '/Antigravity-ColabHub/logo.svg' }],
    ['meta', { name: 'theme-color', content: '#F9AB00' }],
  ],

  themeConfig: {
    logo: '/logo.svg',
    siteTitle: 'ColabHub Docs',

    nav: [
      { text: '入门', link: '/guide/getting-started', activeMatch: '^/guide/' },
      { text: '功能指南', link: '/features/watchdog-and-cost', activeMatch: '^/features/' },
      { text: 'MCP API', link: '/reference/mcp-tools', activeMatch: '^/reference/' },
      { text: '架构', link: '/architecture/overview', activeMatch: '^/architecture/' },
      {
        text: 'v1.2.0',
        items: [
          { text: '更新日志', link: '/changelog' },
          { text: 'GitHub 仓库', link: 'https://github.com/HyosungSink/Antigravity-ColabHub' },
          { text: '提交 Issue', link: 'https://github.com/HyosungSink/Antigravity-ColabHub/issues' },
        ],
      },
    ],

    sidebar,

    socialLinks: [
      { icon: 'github', link: 'https://github.com/HyosungSink/Antigravity-ColabHub' },
    ],

    editLink: {
      pattern: 'https://github.com/HyosungSink/Antigravity-ColabHub/edit/main/docs/:path',
      text: '在 GitHub 上编辑此页',
    },

    outline: {
      level: [2, 3],
      label: '本页目录',
    },

    docFooter: {
      prev: '上一页',
      next: '下一页',
    },

    lastUpdated: {
      text: '最后更新于',
    },

    search: {
      provider: 'local',
      options: {
        translations: {
          button: {
            buttonText: '搜索文档',
            buttonAriaLabel: '搜索文档',
          },
          modal: {
            noResultsText: '未找到相关文档',
            resetButtonTitle: '清除搜索条件',
            footer: {
              selectText: '选择',
              navigateText: '切换',
              closeText: '关闭',
            },
          },
        },
      },
    },

    footer: {
      message: '基于 MIT License 开源 · Built for Google Antigravity',
      copyright: 'Copyright © 2026–present HyosungSink',
    },
  },
})
