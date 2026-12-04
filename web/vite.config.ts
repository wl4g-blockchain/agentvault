/// <reference types="vitest/config" />
import { defineConfig, loadEnv } from 'vite'
import react from '@vitejs/plugin-react'
import { federation } from '@module-federation/vite'
import { fileURLToPath } from 'node:url'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '')
  const apiTarget = env.AGENTVAULT_API_TARGET || 'http://127.0.0.1:8080'
  const managementTarget = env.AGENTVAULT_MANAGEMENT_TARGET || 'http://127.0.0.1:9091'

  return {
    plugins: [react(), federation({
      name: 'agentvault_dashboard',
      shareStrategy: 'loaded-first',
      remotes: {
        authguard: { type: 'module', name: 'authguard', entry: '/auth/assets/authguard-remoteEntry.js' },
      },
      shared: {
        react: { singleton: true },
        'react-dom': { singleton: true },
        'react/jsx-runtime': { singleton: true },
      },
    })],
    server: {
      host: '127.0.0.1',
      port: 4173,
      proxy: {
        '/api/v1': apiTarget,
        '/agentvault-management': {
          target: managementTarget,
          rewrite: path => path.replace(/^\/agentvault-management/, ''),
        },
      },
    },
    test: {
      alias: [{
        find: /^authguard\/(.+)$/,
        replacement: fileURLToPath(new URL('./tests/security/authguard_remote.tsx', import.meta.url)) + '?$1',
      }],
      environment: 'jsdom',
      include: ['tests/**/*_test.{ts,tsx}'],
      restoreMocks: true,
    },
  }
})
