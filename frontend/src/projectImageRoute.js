import { APIZN_SIZES } from './cloudImageSizes.js'

export function imageRouteSelection(parameters = {}) {
  const channel = parameters.use_cloud_image_pool
    ? (['apizn', 'ican'].includes(parameters.method) ? parameters.method : 'running') : 'personal'
  // A settings page may still carry the last project's inactive size before
  // the quality component mounts. Normalizing it is not a user route change.
  const canvas = channel === 'apizn' && parameters.video_orientation
    ? APIZN_SIZES[parameters.video_orientation === 'portrait' ? '9:16' : '16:9'] : parameters.size
  return {
    channel,
    image_profile_id: parameters.image_profile_id || parameters.image_profile_snapshot?.id || '',
    image_resolution: channel === 'apizn' ? '1k' : parameters.image_resolution || parameters.image_profile_snapshot?.resolution || '2k',
    size: canvas || (channel === 'ican' ? '2560x1440' : APIZN_SIZES['16:9']),
  }
}

export function imageRouteKey(selection) {
  const common = [selection.channel]
  if (['apizn', 'ican'].includes(selection.channel)) common.push(selection.size)
  else if (selection.channel === 'running') common.push(selection.image_resolution)
  else common.push(selection.image_profile_id, selection.image_resolution)
  return JSON.stringify(common)
}

export function imageRouteLabel(selection, profile = null) {
  if (selection.channel === 'ican') return `ICAN 号池（已停用）· GPT Image 2.5 · ${selection.size.replace('x', '×')}`
  if (selection.channel === 'apizn') return `智纽号池 · GPT Image 2.5 · 1K · ${selection.size.replace('x', '×')}`
  if (selection.channel === 'running') return `稳定版号池 · ${selection.image_resolution.toUpperCase()}`
  const quality = profile?.protocol === 'openai_sync' ? profile.size || 'auto' : selection.image_resolution.toUpperCase()
  return `个人 API · ${profile?.name || selection.image_profile_id || '接口默认配置'}${profile?.model_id ? ' · ' + profile.model_id : ''} · ${quality}`
}

// Only an explicit settings change made from the current project is handed back.
// Merely visiting settings, login expiry, or opening another project is not a route change.
export function serviceImageRouteUpdate(before, form, projectId) {
  const selection = imageRouteSelection(form)
  return projectId && before && imageRouteKey(before) !== imageRouteKey(selection)
    ? { projectId, selection } : null
}
