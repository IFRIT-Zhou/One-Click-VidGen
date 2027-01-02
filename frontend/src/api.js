// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (C) 2026 Zhou Ruoyu and He Yun
// AGPL-3.0 Section 7 terms: ../../ADDITIONAL_TERMS.md

const API_BASE = ''
export const jobListFilters = { search: '', kind: 'all' }

async function fetchJobPage(page = 1, pageSize = 5) {
  const filter = JSON.stringify(jobListFilters)
  const query = new URLSearchParams({ page, page_size: pageSize, ...jobListFilters })
  const result = await requestJSON(`/api/jobs?${query}`)
  // A polling response from the previous filter must not replace new results.
  if (filter !== JSON.stringify(jobListFilters)) return fetchJobPage(1, pageSize)
  return result
}

async function explainTransportError(status, message) {
  if (status < 500 || message.trim()) return message
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 2000)
  try {
    const health = await fetch('/api/health', { signal: controller.signal, credentials: 'include' })
    if (health.ok) return message
  } catch {
    // A failed local health check is not a cloud authentication error.
  } finally {
    clearTimeout(timeout)
  }
  return '本地后端未就绪，暂时无法完成操作。请检查 Launcher 启动日志；这不代表账号或密码错误。'
}

function readableError(value, fallback = '') {
  if (typeof value === 'string') return value.trim() || fallback
  if (Array.isArray(value)) {
    const messages = value.map((item) => readableError(item)).filter(Boolean)
    return messages.join('；') || fallback
  }
  if (value && typeof value === 'object') {
    const nested = value.detail ?? value.message ?? value.error
    if (nested !== undefined && nested !== value) return readableError(nested, fallback)
    const location = Array.isArray(value.loc)
      ? value.loc.filter((part) => part !== 'body').join('.')
      : ''
    const message = readableError(value.msg || value.code || '', fallback)
    if (location && message) return `${location}：${message}`
    if (message) return message
    try {
      return JSON.stringify(value)
    } catch {
      return fallback
    }
  }
  return value == null ? fallback : String(value)
}

export async function requestJSON(url, options = {}) {
  const response = await fetch(`${API_BASE}${url}`, {
    credentials: 'include',
    headers: {
      Accept: 'application/json',
      ...(options.headers || {}),
    },
    ...options,
  })
  if (!response.ok) {
    const raw = await response.text()
    let message = raw
    try {
      const payload = JSON.parse(raw)
      message = readableError(payload.detail ?? payload.message ?? payload, raw)
    } catch {
      message = raw
    }
    message = await explainTransportError(response.status, message)
    const error = new Error(readableError(message, `Request failed with ${response.status}`))
    error.status = response.status
    if (typeof window !== 'undefined' && (
      message.includes('CLOUD_LOGIN_REQUIRED') ||
      (response.status === 401 && (message.includes('云端') || message.includes('登录已过期')))
    )) window.dispatchEvent(new Event('ocv-cloud-login-required'))
    error.retryAfter = response.headers.get("Retry-After")
    throw error
  }
  return response.json()
}

async function downloadFile(url) {
  const response = await fetch(`${API_BASE}${url}`, { credentials: 'include' })
  if (!response.ok) {
    const raw = await response.text()
    let message = raw
    try {
      const payload = JSON.parse(raw)
      message = readableError(payload.detail ?? payload.message ?? payload, raw)
    } catch {
      // The backend can return a plain text error for startup failures.
    }
    throw new Error(readableError(message, `Request failed with ${response.status}`))
  }
  const disposition = response.headers.get('content-disposition') || ''
  const encodedName = disposition.match(/filename\*=UTF-8''([^;]+)/i)?.[1]
  const plainName = disposition.match(/filename="?([^";]+)"?/i)?.[1]
  return {
    blob: await response.blob(),
    filename: decodeURIComponent(encodedName || plainName || '问题诊断包.zip'),
  }
}

export const api = {
  health: () => requestJSON('/api/health'),
  session: () => requestJSON('/api/session'),
  login: (payload) => requestJSON('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }),
  register: (payload) => requestJSON('/api/auth/register', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }),
  logout: () => requestJSON('/api/auth/logout', { method: 'POST' }),
  cloudSession: () => requestJSON('/api/cloud/session'),
  cloudRegister: (payload) => requestJSON('/api/cloud/auth/register', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  cloudLogin: (payload) => requestJSON('/api/cloud/auth/login', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  cloudLogout: () => requestJSON('/api/cloud/auth/logout', { method: 'POST' }),
  cloudAccount: () => requestJSON('/api/cloud/account'),
  cloudVoices: (type = 'all') => requestJSON(`/api/cloud/voices?type=${encodeURIComponent(type)}`),
  cloudVoiceAudioUrl: (id) => `/api/cloud/voices/${encodeURIComponent(id)}/audio`,
  uploadCloudVoice: (file, displayName, idempotencyKey) => {
    const data = new FormData()
    data.append('file', file)
    data.append('display_name', displayName)
    return requestJSON('/api/cloud/voices', {
      method: 'POST',
      headers: { 'Idempotency-Key': idempotencyKey },
      body: data,
    })
  },
  deleteCloudVoice: (id) => requestJSON(`/api/cloud/voices/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  cloudQuote: (payload) => requestJSON('/api/cloud/quote', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  cloudJobs: (page = 1, pageSize = 20) => requestJSON(`/api/cloud/jobs?page=${page}&page_size=${pageSize}`),
  cloudWalletLedger: (page = 1, pageSize = 20) => requestJSON(`/api/cloud/wallet/ledger?page=${page}&page_size=${pageSize}`),
  cloudRechargeProducts: () => requestJSON('/api/cloud/recharge/products'),
  createCloudRechargeOrder: (payload, idempotencyKey) => requestJSON('/api/cloud/recharge/orders', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Idempotency-Key': idempotencyKey },
    body: JSON.stringify(payload),
  }),
  cloudRechargeOrder: (id) => requestJSON(`/api/cloud/recharge/orders/${encodeURIComponent(id)}`),
  startTts: () => requestJSON('/api/tts/start', { method: 'POST' }),
  localTtsComponent: () => requestJSON('/api/tts/local-component'),
  installLocalTtsComponent: () => requestJSON('/api/tts/local-component/install', { method: 'POST' }),
  drama3Component: () => requestJSON('/api/tts/drama3-component'),
  installDrama3Component: (accepted) => requestJSON('/api/tts/drama3-component/install', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ accept_license: accepted === true }),
  }),
  plugins: () => requestJSON('/api/plugins'),
  togglePlugin: (folder) => requestJSON(`/api/plugins/${encodeURIComponent(folder)}/toggle`, { method: 'POST' }),
  openPluginsFolder: () => requestJSON('/api/plugins/open-folder', { method: 'POST' }),
  settings: () => requestJSON('/api/settings'),
  apiKeySettings: () => requestJSON('/api/api-keys'),
  deleteApiKey: (kind, index, provider = '') => requestJSON(`/api/api-keys/${encodeURIComponent(kind)}/${index}${provider ? `?provider=${encodeURIComponent(provider)}` : ''}`, { method: 'DELETE' }),
  saveApiKeySettings: (payload) => requestJSON('/api/api-keys', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  imageProfiles: () => requestJSON('/api/image-profiles'),
  saveImageProfile: (payload) => requestJSON('/api/image-profiles', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  imageRouteDefault: () => requestJSON('/api/image-route-default'),
  saveImageRouteDefault: (payload) => requestJSON('/api/image-route-default', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  deleteImageProfile: (id) => requestJSON(`/api/image-profiles/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  script: (name) => requestJSON(`/api/scripts/${encodeURIComponent(name)}`),
  parameterPresets: () => requestJSON('/api/parameter-presets'),
  parameterPreset: (name) => requestJSON(`/api/parameter-presets/${encodeURIComponent(name)}`),
  deleteParameterPreset: (name) => requestJSON(`/api/parameter-presets/${encodeURIComponent(name)}`, {
    method: 'DELETE',
  }),
  saveParameterPreset: (payload) => requestJSON('/api/parameter-presets', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  agentPromptPresets: () => requestJSON('/api/agent-prompt-presets'),
  agentPromptPreset: (name) => requestJSON(`/api/agent-prompt-presets/${encodeURIComponent(name)}`),
  saveAgentPromptPreset: (payload) => requestJSON('/api/agent-prompt-presets', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  createJob: (payload) => requestJSON('/api/jobs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }),
  preflightJob: (payload) => requestJSON('/api/jobs/preflight', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }),
  jobs: fetchJobPage,
  job: (id) => requestJSON(`/api/jobs/${id}`),
  deleteJob: (id) => requestJSON(`/api/jobs/${id}`, { method: 'DELETE' }),
  cancelJob: (id) => requestJSON(`/api/jobs/${id}/cancel`, { method: 'POST' }),
  resumeJob: (id, confirmLegacyImageCost = false) => requestJSON(
    `/api/jobs/${id}/resume${confirmLegacyImageCost ? '?confirm_legacy_image_cost=true' : ''}`, { method: 'POST' }),
  resumeJobWithTts: (id, payload) => requestJSON(`/api/jobs/${encodeURIComponent(id)}/resume-with-tts`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  advanceStepWorkflow: (id, action, parameters = {}) => requestJSON(`/api/jobs/${id}/step-workflow/advance`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action, parameters }),
  }),
  stepWorkflowSubtitles: (id) => requestJSON(`/api/jobs/${id}/step-workflow/subtitles`),
  stepWorkflowPrompts: (id) => requestJSON(`/api/jobs/${encodeURIComponent(id)}/step-workflow/prompts`),
  posterRescue: (id) => requestJSON(`/api/jobs/${encodeURIComponent(id)}/poster-rescue`),
  savePosterRescue: (id, data) => requestJSON(`/api/jobs/${encodeURIComponent(id)}/poster-rescue`, {
    method: 'POST', body: data,
  }),
  saveStepWorkflowSubtitles: (id, updates) => requestJSON(`/api/jobs/${id}/step-workflow/subtitles`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ updates }),
  }),
  retryJobTts: (id, parameters = {}) => requestJSON(`/api/jobs/${id}/retry-tts`, { method: 'POST', body: JSON.stringify({ parameters }) }),
  downloadDiagnosticPackage: (id) => downloadFile(`/api/jobs/${id}/diagnostic-package`),
  openJobOutputFolder: (id) => requestJSON(`/api/jobs/${id}/output-folder`, { method: 'POST' }),
  subtitleFonts: () => requestJSON('/api/subtitle-fonts'),
  renderSubtitleVideo: (id, payload) => requestJSON(`/api/jobs/${id}/subtitle-render`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  openStepModeVisualPreviewFolder: (id) => requestJSON(`/api/jobs/${id}/step-mode/visual-preview-folder`, { method: 'POST' }),
  visualEditor: (id) => requestJSON(`/api/jobs/${id}/visual-editor`),
  visualEditorStatus: (id) => requestJSON(`/api/jobs/${id}/visual-editor/status`),
  visualEditorProjects: () => requestJSON('/api/visual-editor/projects'),
  redrawVisualImage: (id, imageId, prompt, referenceMacroIds = [], referenceUploadIds = [], imageResolution = null, useSceneReference = true) => requestJSON(`/api/jobs/${id}/visual-editor/${encodeURIComponent(imageId)}/redraw`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ prompt, reference_macro_ids: referenceMacroIds, reference_upload_ids: referenceUploadIds, image_resolution: imageResolution, use_scene_reference: useSceneReference }),
  }),
  uploadVisualImage: (id, imageId, file) => {
    const data = new FormData()
    data.append('file', file)
    return requestJSON(`/api/jobs/${id}/visual-editor/${encodeURIComponent(imageId)}/upload`, { method: 'POST', body: data })
  },
  undoVisualImage: (id, imageId) => requestJSON(`/api/jobs/${id}/visual-editor/${encodeURIComponent(imageId)}/undo`, { method: 'POST' }),
  resetVisualPrompt: (id, imageId) => requestJSON(`/api/jobs/${id}/visual-editor/${encodeURIComponent(imageId)}/reset-prompt`, { method: 'POST' }),
  commitVisualBaseline: (id, imageId, prompt) => requestJSON(`/api/jobs/${id}/visual-editor/${encodeURIComponent(imageId)}/commit-baseline`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ prompt }),
  }),
  commitAllVisualBaselines: (id) => requestJSON(`/api/jobs/${id}/visual-editor/commit-all-baselines`, { method: 'POST' }),
  adjustVisualTiming: (id, imageId, action) => requestJSON(`/api/jobs/${id}/visual-editor/${encodeURIComponent(imageId)}/timing`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action }),
  }),
  resetVisualTiming: (id) => requestJSON(`/api/jobs/${id}/visual-editor/timing/reset`, { method: 'POST' }),
  commitVisualTiming: (id) => requestJSON(`/api/jobs/${id}/visual-editor/timing/commit`, { method: 'POST' }),
  restoreVisualTimingHistory: (id, historyId) => requestJSON(`/api/jobs/${id}/visual-editor/timing/history`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ history_id: historyId }),
  }),
  removeVisualTimingPicture: (id, imageId) => requestJSON(`/api/jobs/${id}/visual-editor/${encodeURIComponent(imageId)}/timing/remove`, { method: 'POST' }),
  insertVisualTimingPicture: (id, imageId, firstSlideId) => requestJSON(`/api/jobs/${id}/visual-editor/timing/insert`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ source_macro_id: imageId, first_slide_id: firstSlideId }),
  }),
  saveVisualSubtitles: (id, updates) => requestJSON(`/api/jobs/${id}/visual-editor/subtitles`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ updates }),
  }),
  splitVisualSubtitle: (id, payload) => requestJSON(`/api/jobs/${id}/visual-editor/subtitles/split`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  restoreVisualSubtitleHistory: (id, historyId) => requestJSON(`/api/jobs/${id}/visual-editor/subtitles/history`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ history_id: historyId }),
  }),
  hideVisualSubtitle: (id, slideId, mode) => requestJSON(`/api/jobs/${id}/visual-editor/subtitles/hide`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slide_id: slideId, mode }),
  }),
  restoreHiddenVisualSubtitle: (id, slideId, force = false) => requestJSON(`/api/jobs/${id}/visual-editor/subtitles/restore-hidden`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slide_id: slideId, force }),
  }),
  previewVisualSubtitleBoundary: (id, leftSlideId) => requestJSON(`/api/jobs/${id}/visual-editor/subtitles/boundary-preview`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ left_slide_id: leftSlideId }),
  }),
  applyVisualSubtitleBoundary: (id, leftSlideId, boundary) => requestJSON(`/api/jobs/${id}/visual-editor/subtitles/boundary`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ left_slide_id: leftSlideId, boundary }),
  }),
  ttsEditor: (id) => requestJSON(`/api/jobs/${id}/tts-editor`),
  ttsEditorStatus: (id) => requestJSON(`/api/jobs/${id}/tts-editor/status`),
  previewTtsStructure: (id, payload) => requestJSON(`/api/jobs/${id}/tts-editor/structure/preview`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  editTtsStructure: (id, payload) => requestJSON(`/api/jobs/${id}/tts-editor/structure`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  regenerateTtsSegments: (id, indices, settings = {}, textOverrides = {}, subtitleTextOverrides = {}) => requestJSON(`/api/jobs/${id}/tts-editor/regenerate`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ indices, tts_text_overrides: textOverrides, subtitle_text_overrides: subtitleTextOverrides, ...settings }),
  }),
  saveTtsPause: (id, leftIndex, seconds) => requestJSON(`/api/jobs/${id}/tts-editor/pause`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ left_index: leftIndex, seconds }),
  }),
  rebuildTtsAudio: (id, pauses, subtitleTextOverrides = {}, expectedRevision = null, subtitleOnlyOverrides = {}) => requestJSON(`/api/jobs/${id}/tts-editor/rebuild-audio`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ pauses, subtitle_text_overrides: subtitleTextOverrides, expected_revision: expectedRevision, subtitle_only_overrides: subtitleOnlyOverrides }),
  }),
  saveTtsSubtitleOnly: (id, updates, expectedRevision = null) => requestJSON(`/api/jobs/${id}/tts-editor/subtitle-only`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ updates, expected_revision: expectedRevision }),
  }),
  undoTtsEdit: (id) => requestJSON(`/api/jobs/${id}/tts-editor/undo`, { method: 'POST' }),
  countTtsTokens: (id, texts) => requestJSON(`/api/jobs/${id}/tts-editor/token-count`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ texts }),
  }),
  resegmentTts: (id, payload) => requestJSON(`/api/jobs/${id}/tts-editor/resegment`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }),
  suggestTtsBoundaries: (id, texts) => requestJSON(`/api/jobs/${id}/tts-editor/suggest-boundaries`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ texts }),
  }),
  renderVisualEditor: (id, payload) => requestJSON(`/api/jobs/${id}/visual-editor/render`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(typeof payload === 'string' ? { mode: payload } : payload),
  }),
  cancelVisualRender: (id) => requestJSON(`/api/jobs/${id}/visual-editor/cancel`, { method: 'POST' }),
  openArtifactFolder: (artifactUrl) => requestJSON(`${artifactUrl}/open-folder`, { method: 'POST' }),
  editorUploads: () => requestJSON('/api/editor/uploads'),
  analyzeReference: (id) => requestJSON(`/api/editor/reference-analysis/${encodeURIComponent(id)}`, { method: 'POST' }),
  uploadEditorAsset: (file) => {
    const data = new FormData()
    data.append('file', file)
    return requestJSON('/api/editor/uploads', {
      method: 'POST',
      body: data,
    })
  },
  createEditorJob: (payload) => requestJSON('/api/editor/jobs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }),
  editorJobs: () => requestJSON('/api/editor/jobs'),
  editorJob: (id) => requestJSON(`/api/editor/jobs/${id}`),
}
