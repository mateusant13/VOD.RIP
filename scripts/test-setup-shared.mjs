// The part of src/test-setup.ts the four live-preview arms need, without the
// jest-dom/vitest CJS import that collides with the ESM runner when node_modules
// lives in the primary checkout. Same async budget and same MediaError shim.
import { configure } from '@testing-library/react'

configure({ asyncUtilTimeout: 5000 })

if (typeof globalThis.MediaError === 'undefined') {
  globalThis.MediaError = class MediaErrorShim {
    static MEDIA_ERR_ABORTED = 1
    static MEDIA_ERR_NETWORK = 2
    static MEDIA_ERR_DECODE = 3
    static MEDIA_ERR_SRC_NOT_SUPPORTED = 4
  }
}
