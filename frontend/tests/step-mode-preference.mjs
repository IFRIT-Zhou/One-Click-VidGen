import assert from 'node:assert/strict'
import {resolveStepMode,persistStepMode} from '../src/stepModePreference.js'
const data=new Map()
const storage={getItem:k=>data.get(k)??null,setItem:(k,v)=>data.set(k,v)}
assert.equal(resolveStepMode({storage}),false)
assert.equal(resolveStepMode({storage,legacy:true}),true)
persistStepMode(storage,true)
assert.equal(resolveStepMode({storage}),true)
assert.equal(resolveStepMode({storage,draft:{step_mode:false}}),false)
assert.equal(resolveStepMode({storage,draft:{}}),true)
persistStepMode(storage,false)
assert.equal(resolveStepMode({storage}),false)
assert.equal(resolveStepMode({storage,dynamic:true,draft:{step_mode:false}}),true)
assert.equal(resolveStepMode({storage,draft:{step_mode:true}}),true)
console.log('step mode preference: 8 cases passed')
