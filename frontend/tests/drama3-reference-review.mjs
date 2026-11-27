import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const source = readFileSync(new URL('../src/useStudio.js', import.meta.url), 'utf8')
const body = source.split('  function saveDraft(){')[1].split('\n  watch(')[0]
const transcript = '这是参考音频的原文。\n保留换行。'
let saved
const ctx = {
  clearTimeout, draftTimer: null, draftLoading: false,
  studioPage: { value: 'new' }, studioDraftId: { value: 'test' },
  studioKind: { value: 'audio' }, studioTitle: { value: '测试' },
  studioDrafts: { value: [] }, studioSaveState: { value: '' },
  w: { form: { script: '', drama3_reference_text: transcript, api_key: 'excluded' }, subtitleForm: {}, ttsEngine: { value: 'drama3' } },
  storageKey: () => 'test', localStorage: { setItem: (_, value) => { saved = JSON.parse(value) } },
}
new Function('ctx', 'with(ctx){return function(){' + body + '}')(ctx)()
assert.equal(saved[0].form.drama3_reference_text, transcript)
assert.equal(saved[0].form.api_key, undefined)
assert.equal(ctx.studioSaveState.value, '草稿已保存到本机')
const review = readFileSync(new URL('../src/components/ParameterReview.vue', import.meta.url), 'utf8')
assert.match(review, /:value="request.drama3_reference_text" readonly/)
assert.match(review, /该任务未记录参考音频文字稿/)
console.log('Drama 3 transcript-only draft persistence and read-only review: passed')
