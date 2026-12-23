import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { parse, compileScript } from '../frontend/node_modules/@vue/compiler-sfc/dist/compiler-sfc.esm-browser.js'
import { computed, watch, reactive, nextTick } from '../frontend/node_modules/vue/dist/vue.runtime.esm-browser.js'
import { APIZN_SIZES, apiznRatio, imageQualityLabel, imageQualityHint } from '../frontend/src/cloudImageSizes.js'

const source = readFileSync(new URL('../frontend/src/components/CloudImageQuality.vue', import.meta.url), 'utf8')
const { descriptor } = parse(source)
const script = compileScript(descriptor, { id: 'quality-test' }).content
  .replace(/^import .*$/gm, '').replace('export default', 'return')
const component = new Function('computed', 'watch', 'APIZN_SIZES', 'apiznRatio', 'imageQualityLabel', 'imageQualityHint', script)(computed, watch, APIZN_SIZES, apiznRatio, imageQualityLabel, imageQualityHint)
const form = reactive({ method: 'running', video_orientation: 'landscape', image_resolution: '1k', size: '2560x1440' })
const state = component.setup({ form, standalone: false }, { expose() {} })
assert.deepEqual(state.qualities.value, ['1K','2K','4K'])
state.quality.value = '4K'
state.ratio.value = '9:16'
await nextTick()
assert.equal(form.image_resolution, '4k')
assert.equal(form.video_orientation, 'portrait')
form.method = 'apizn'
await nextTick()
assert.deepEqual(state.qualities.value, ['1K'])
assert.equal(form.size, '720x1280')
assert.equal(state.quality.value, '1K')
assert.equal(form.image_resolution, '4k')
const defaultForm = reactive({method:'running', video_orientation:'landscape'})
const defaultState = component.setup({form:defaultForm,standalone:false},{expose(){}})
assert.equal(defaultForm.image_resolution, '2k')
assert.equal(defaultState.quality.value, '2K')
form.method = 'running'
await nextTick()
assert.equal(state.quality.value, '4K')
assert.equal(form.size, '720x1280')
const imageForm = reactive({ method: 'running', ratio: '3:2', image_resolution: '2k', size: '2560x1440' })
const imageState = component.setup({ form: imageForm, standalone: true }, { expose() {} })
imageState.ratio.value = '21:9'
assert.equal(imageForm.ratio, '21:9')
imageForm.method = 'apizn'
await nextTick()
assert.equal(imageForm.size, '1280x720')
assert.deepEqual(APIZN_SIZES, {
  '16:9':'1280x720', '9:16':'720x1280', '1:1':'1024x1024', '3:4':'864x1152',
  '2:3':'1024x1536', '3:2':'1536x1024', '2:1':'1152x576'
})
for (const [ratio, size] of Object.entries(APIZN_SIZES)) {
  imageState.ratio.value = ratio
  assert.equal(imageForm.size, size)
  assert.equal(imageState.ratio.value, ratio)
  assert.deepEqual(imageState.qualities.value, ['1K'])
  assert.equal(imageQualityLabel('apizn', ratio, '1K'), '1K · ' + size.replace('x', '×'))
  assert.doesNotMatch(imageState.hint.value, /实测/)
}
imageForm.method = 'running'
await nextTick()
assert.equal(imageState.ratio.value, '21:9')
assert.equal(imageState.quality.value, '2K')
assert.equal(imageQualityLabel('running','3:4','4K'), '4K 档')
assert.match(imageQualityHint('running','3:4','4K'), /2448×3264.*2480×3312/)
const oldSquare = reactive({method:'ican', size:'1024x1024'})
component.setup({form:oldSquare, standalone:true},{expose(){}})
assert.equal(oldSquare.size, '1024x1024')
assert.equal(oldSquare.method, 'ican')
console.log('Shared selector: both channels, orientation, resolution, switching and standalone image settings passed')
