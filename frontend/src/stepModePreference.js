export const STEP_MODE_KEY = 'ocv.studio.illustrated_step_mode.v1'

export function resolveStepMode({ dynamic = false, draft, storage, legacy = false }) {
  if (dynamic) return true
  if (typeof draft?.step_mode === 'boolean') return draft.step_mode
  try {
    const saved = storage.getItem(STEP_MODE_KEY)
    if (saved === '1' || saved === '0') return saved === '1'
  } catch { /* storage is optional */ }
  return Boolean(legacy)
}

export function persistStepMode(storage, enabled) {
  try { storage.setItem(STEP_MODE_KEY, enabled ? '1' : '0') } catch { /* optional */ }
}
