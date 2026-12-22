import {defineConfig} from 'vitest/config'

export default defineConfig({
  test: {
    include: ['tests/**/*.test.ts'],
    coverage: {
      include: ['{agents,contracts,integrations,orchestration,verification}/**/*.ts','dashboard/src/**/*.{js,jsx}'],
      reporter: ['text','lcov'],
      clean: false
    }
  }
})
