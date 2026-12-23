// Request canvases only. The generated image can have different pixel dimensions.
export const APIZN_SIZES = {
  '16:9': '1280x720', '9:16': '720x1280', '1:1': '1024x1024',
  '3:2': '1536x1024', '2:3': '1024x1536', '3:4': '864x1152', '2:1': '1152x576',
}
const RUNNING_SAMPLES = {
  '16:9': { '1K': ['1672×941', '1360×768'], '2K': ['2048×1152', '2736×1536'], '4K': ['3840×2160'] },
  '1:1': { '1K': ['1254×1254', '1024×1024'], '2K': ['2048×2048'], '4K': ['2880×2880'] },
  '3:4': { '1K': ['1086×1448', '880×1184'], '2K': ['1536×2048', '1776×2368'], '4K': ['2448×3264', '2480×3312'] },
}
export function apiznRatio(size) {
  return Object.keys(APIZN_SIZES).find(ratio => APIZN_SIZES[ratio] === size) || '16:9'
}
export function cloudImageSummary(form) {
  if (form.method === 'ican') return 'ICAN 已停用，请重新选择图片渠道'
  if (form.method === 'apizn') return '智纽 · GPT Image 2.5 · 1K'
  return `稳定版 · ${(form.image_resolution || '2k').toUpperCase()}`
}
// Keep the user's RH resolution when they return to RH. Normalize the wire
// payload, even when the image controls are not mounted (guided steps).
export function videoImageFields(form, pool) {
  if (!pool) return { method: 'running' }
  if (form.method === 'ican') throw new Error('ICAN 已停用，请先选择新的图片生成渠道。')
  if (form.method !== 'apizn') return {}
  const ratio = form.video_orientation === 'portrait' ? '9:16' : '16:9'
  return { method: 'apizn', size: APIZN_SIZES[ratio], image_resolution: '1k' }
}
export function imageQualityLabel(method, ratio, quality) {
  if (method !== 'apizn') return `${quality} 档`
  return `1K · ${APIZN_SIZES[ratio].replace('x', '×')}`
}
export function imageQualityHint(method, ratio, quality) {
  if (method === 'apizn') return '智纽仅提供 1K，按所选画幅请求，实际像素以生成结果为准。'
  const samples = RUNNING_SAMPLES[ratio]?.[quality]
  return samples
    ? `本档实测参考：${samples.join(' / ')}。不同版本可能不同，实际像素以生成结果为准。`
    : '按画幅和清晰度档位生成，实际像素以生成结果为准。'
}
