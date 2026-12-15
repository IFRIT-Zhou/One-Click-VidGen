import { createApp } from 'vue'
import { requestJSON } from './api'

const url = '/api/comfyui/managed/h3-terms'
let busy = false

export async function ensureH3Terms(review = false) {
  // A second click must never turn the same acknowledgement into two submissions.
  if (busy) return false
  busy = true
  try {
    const info = await requestJSON(url)
    if (info.accepted && !review) return true
    const { default: Dialog } = await import('./components/H3TermsDialog.vue')
    const result = await new Promise(resolve => {
      const mount = document.createElement('div')
      document.body.appendChild(mount)
      const app = createApp(Dialog, { info, onFinish(value) {
        app.unmount()
        mount.remove()
        resolve(value)
      } })
      app.mount(mount)
    })
    if (!result || info.accepted || info.blocked) return false
    const saved = await requestJSON(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-OCV-Dialog': 'h3' },
      body: JSON.stringify({ binding: info.binding, permitted_region: true, accepted: true })
    })
    return saved.accepted === true
  } catch (e) {
    window.alert(e.message || '未能确认 MiniMax H3 使用条件，请稍后重试。')
    return false
  } finally { busy = false }
}
