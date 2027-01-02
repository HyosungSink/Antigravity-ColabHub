import { defineConfig } from 'vitepress'

const sidebar = [
  {
    text: '指南',
    collapsed: false,
    items: [
      { text: '概述', link: '/' },
      { text: '安装与登录', link: '/guide/getting-started' },
      { text: '界面说明', link: '/guide/dashboard' },
      { text: '常见用法', link: '/guide/workflows' },
    ],
  },
  {
    text: '功能',
    collapsed: false,
    items: [
      { text: '自动关机与账单', link: '/features/watchdog-and-cost' },
      { text: '后台任务', link: '/features/detached-jobs' },
      { text: '自动抢卡', link: '/features/gpu-sniper' },
      { text: 'SSH 与端口转发', link: '/features/ssh-and-ports' },
      { text: '代理设置', link: '/features/proxy-engine' },
      { text: '保活与守护进程', link: '/features/keepalive-and-daemon' },
      { text: 'Google Drive 与密钥', link: '/features/drive-and-secrets' },
    ],
  },
  {
    text: '参考',
    collapsed: false,
    items: [
      { text: 'MCP 工具', link: '/reference/mcp-tools' },
      { text: '配置与数据目录', link: '/reference/configuration' },
      { text: '架构说明', link: '/architecture/overview' },
      { text: '常见问题', link: '/architecture/troubleshooting' },
      { text: '更新日志', link: '/changelog' },
    ],
  },
]

export default defineConfig({
  lang: 'zh-CN',
  title: 'Antigravity-ColabHub',
  description: '在 Google Antigravity 中管理 Google Colab 实例的 MCP 插件与桌面面板。',
  base: '/Antigravity-ColabHub/',
  cleanUrls: true,
  lastUpdated: true,

  head: [
    ['link', { rel: 'icon', type: 'image/svg+xml', href: '/Antigravity-ColabHub/logo.svg' }],
    ['meta', { name: 'theme-color', content: '#F9AB00' }],
  ],

  themeConfig: {
    logo: '/logo.svg',
    siteTitle: 'ColabHub',

    nav: [
      { text: '指南', link: '/guide/getting-started', activeMatch: '^/guide/' },
      { text: '功能', link: '/features/watchdog-and-cost', activeMatch: '^/features/' },
      { text: 'MCP 工具', link: '/reference/mcp-tools', activeMatch: '^/reference/' },
      { text: '常见问题', link: '/architecture/troubleshooting', activeMatch: '^/architecture/' },
      {
        text: 'v1.7.10',
        items: [
          { text: '更新日志', link: '/changelog' },
          { text: 'GitHub', link: 'https://github.com/HyosungSink/Antigravity-ColabHub' },
          { text: 'Issues', link: 'https://github.com/HyosungSink/Antigravity-ColabHub/issues' },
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
      text: '最后更新',
    },

    search: {
      provider: 'local',
      options: {
        translations: {
          button: {
            buttonText: '搜索',
            buttonAriaLabel: '搜索文档',
          },
          modal: {
            noResultsText: '没有找到相关内容',
            resetButtonTitle: '清空',
            footer: {
              selectText: '打开',
              navigateText: '切换',
              closeText: '关闭',
            },
          },
        },
      },
    },

    footer: {
      message: 'MIT License',
      copyright: 'Copyright © 2026–present HyosungSink',
    },
  },
})
