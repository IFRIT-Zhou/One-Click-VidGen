// Exercise the Studio's actual Vue setup with a fake API; no RH requests or generation.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { parse, compileScript } from '../frontend/node_modules/@vue/compiler-sfc/dist/compiler-sfc.esm-browser.js'
import { computed, reactive, ref, watch } from '../frontend/node_modules/vue/dist/vue.runtime.esm-browser.js'
import { isRhProfile, isRhPreset, rhLabels } from '../frontend/src/serviceDraft.js'
import { APIZN_SIZES, apiznRatio } from '../frontend/src/cloudImageSizes.js'

const source = readFileSync(new URL('../frontend/src/components/ImageStudio.vue', import.meta.url), 'utf8')
const script = compileScript(parse(source).descriptor, { id: 'rh-presets-test' }).content
  .replace(/^import .*$/gm, '').replace('export default', 'return')
const posts = []
let availableProfiles = []
const requestJSON = async (url, opts) => {
  if (opts?.method === 'POST') posts.push(JSON.parse(opts.body))
  if (url === '/api/image-profiles') return { profiles: availableProfiles }
  return { items: [] }
}
const deps = { computed, reactive, ref, watch, onMounted() {}, onUnmounted() {},
  isRhProfile, isRhPreset, rhLabels, APIZN_SIZES, apiznRatio, CloudImageChannel: {}, CloudImageQuality: {}, requestJSON, window: { scrollTo() {} } }
const component = new Function(...Object.keys(deps), script)(...Object.values(deps))
const makeVM = () => component.setup({}, { expose() {}, emit() {} })
const vm = makeVM()
const rh = { id: 'rh', configured: true, base_url: 'https://www.runninghub.cn', protocol: 'async_task' }
vm.profiles.value = [rh]
vm.profileId.value = rh.id
vm.prompt.value = '透明图标'
vm.resolution.value = '4k'
async function submit() {
  const count = posts.length
  await vm.generate()
  assert.equal(posts.length, count + 1, vm.error.value)
  return posts.at(-1)
}
assert.equal((await submit()).rh_model ?? 'profile', 'profile')
vm.rhModel.value = 'flare_2_6'
vm.transparentBackground.value = true
const flare = await submit()
assert.equal(flare.rh_model, 'flare_2_6')
assert.equal(flare.transparent_background, true)
assert.equal(flare.method, 'running')
assert.equal(flare.profile_id, rh.id)
assert.equal(flare.resolution, '')
assert.equal(vm.usageLabel({ consumeMoney: '0', consumeCoins: null }), '运行金额 0')
vm.provider.value = 'pool'
vm.method.value = 'apizn'
vm.size.value = '1024x1536'
const pool = await submit()
assert.equal(pool.rh_model ?? 'profile', 'profile')
assert.equal(pool.transparent_background ?? false, false)
assert.equal(pool.method, 'apizn')
assert.equal(pool.size, '1024x1536')
assert.equal(pool.resolution, '1k')
assert.equal(pool.ratio, '2:3')
assert.equal(vm.historyChannel(pool), '智纽')
vm.provider.value = 'custom'
assert.equal((await submit()).method, 'running')
const oldIcan = { ...pool, id: 'old', method: 'ican', size: '2560x1440', references: [] }
vm.reuse(oldIcan)
assert.equal(vm.historyChannel(oldIcan), 'ICAN')
const before = posts.length
await vm.generate()
assert.equal(posts.length, before)
assert.match(vm.error.value, /ICAN 已停用/)
vm.reuse({ ...flare, id: 'abc', references: [], rh_size: '816x816' })
assert.equal((await submit()).rh_model, 'flare_2_6')
assert.equal(vm.transparentBackground.value, true)
vm.rhModel.value = 'sunburst_2_5'
assert.equal((await submit()).rh_model, 'sunburst_2_5')
vm.rhModel.value = 'profile'
const legacy = await submit()
assert.equal(legacy.rh_model ?? 'profile', 'profile')
assert.equal(legacy.transparent_background ?? false, false)
// Opening from settings binds the clicked account, not the first configured account;
// a deleted or no-longer-eligible account must not silently fall back.
const other = { ...rh, id:'other', base_url:'https://other.example' }
availableProfiles = [other, rh]
const count = posts.length
for (const model of Object.keys(rhLabels)) {
  const studio = makeVM()
  await studio.loadProfiles({ profileId:rh.id, model })
  assert.equal(studio.profileId.value, rh.id)
  assert.equal(studio.rhModel.value, model)
}
for (const profileId of ['deleted', other.id]) {
  const studio = makeVM()
  await studio.loadProfiles({ profileId, model:'flare_2_6' })
  assert.equal(studio.profileId.value, '')
  assert.match(studio.error.value, /不可用/)
}
assert.equal(posts.length, count)
console.log('RH Studio preset selection, channel switching, and history reuse passed')
