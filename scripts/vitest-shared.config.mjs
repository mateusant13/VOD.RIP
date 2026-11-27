// Linked worktrees have no node_modules (no junction: it would freeze topology).
// Resolve packages from the primary checkout instead, while test files and cwd
// stay in THIS worktree. Derived from git, not from a hardcoded drive letter.
import { execFileSync } from 'node:child_process'
import { dirname, join } from 'node:path'
import { createRequire } from 'node:module'

const common = execFileSync('git', ['-C', process.cwd(), 'rev-parse', '--path-format=absolute', '--git-common-dir'], { encoding: 'utf8', timeout: 10000 }).trim()
const sharedModules = join(dirname(common), 'node_modules')
const sharedRequire = createRequire(join(sharedModules, 'noop.js'))

const aliases = [
  '@testing-library/react', '@testing-library/user-event',
  'react', 'react/jsx-runtime', 'react-dom', 'react-dom/client', 'hls.js', 'lucide-react',
].map((name) => ({ find: new RegExp('^' + name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '$'), replacement: sharedRequire.resolve(name) }))
// The runner itself is ESM; require.resolve('vitest') picks its CJS entry, which
// makes jest-dom/tests and the runner two different copies of the same module.
aliases.push({ find: /^vitest$/, replacement: join(sharedModules, 'vitest', 'dist', 'index.js') })

export default {
  resolve: { alias: aliases, modules: [sharedModules, 'node_modules'] },
  plugins: [{
    name: 'shared-node-modules',
    enforce: 'pre',
    resolveId(source) {
      if (source.startsWith('.') || source.startsWith('/') || source.startsWith('\0') || /^[A-Za-z]:/.test(source)) return null
      try { return sharedRequire.resolve(source) } catch { return null }
    },
  }],
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['scripts/test-setup-shared.mjs'],
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
    testTimeout: 20_000,
    hookTimeout: 20_000,
    maxWorkers: 4,
  },
}
