import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
const source=readFileSync(new URL('../src/components/VideoStudio.vue',import.meta.url),'utf8')
const body=source.split('async function confirmVibeDesign(){')[1].split('\n}')[0]
const selectedShot={value:{id:'03',design_needs_review:true}}
let approve=false,calls=0
const confirmDesign=async()=>{calls++;if(approve)selectedShot.value.design_needs_review=false}
const run=new Function('selectedShot','confirmDesign','return async function(){'+body+'}')(selectedShot,confirmDesign)
assert.equal(await run(),false)
approve=true
assert.equal(await run(),true)
assert.equal(await run(),true)
assert.equal(calls,2)
const binding=source.split('<ShotVibePreview ref=')[1].split('/ShotVibePreview>')[0]
assert.match(binding,/:before-adopt="confirmVibeDesign"/)
assert.doesNotMatch(binding.match(/:edit-locked="([^"]+)"/)[1],/design_needs_review/)
console.log('Vibe adoption confirms pending design; cancellation stays blocked: passed')
