/// <reference types="vitest/config" />
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    globals: true,
    // Node 22+ 自带一个实验性的全局 localStorage(webstorage API),会**遮蔽**
    // jsdom 提供的那个功能完整的实现——遮蔽后的对象 typeof 检测正常、但
    // `setItem` 实际不可用(除非配了 --localstorage-file)。zustand 的
    // `persist` 中间件默认走 `window.localStorage`,不关掉这个实验特性,
    // 任何用到持久化 store 的测试都会在 `setItem` 上报 "not a function"。
    pool: 'forks',
    env: { NODE_OPTIONS: '--no-experimental-webstorage' },
  },
})
