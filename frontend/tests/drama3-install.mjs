import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readFileSync } from 'node:fs'
import { compileScript, compileStyle, compileTemplate, parse } from '@vue/compiler-sfc'
import { computed, ref } from 'vue'
import { api } from '../src/api.js'

const source = name => readFileSync(new URL('../src/' + name, import.meta.url), 'utf8')
const component = 'components/Drama3Install.vue'
const setup = parse(source(component)).descriptor.scriptSetup.content.replace(/^import .*$/gm, '')

test('local-only installer is available in new and classic voice settings', () => {
  for (const filename of ['Studio.vue', 'App.vue', component]) {
    const script = source(filename)
    const { descriptor, errors } = parse(script, { filename })
    assert.deepEqual(errors, [])
    const { bindings } = compileScript(descriptor, { id: 'test' })
    const template = compileTemplate({ filename, id: 'test', source: descriptor.template.content,
      compilerOptions: { bindingMetadata: bindings } })
    assert.deepEqual(template.errors, [])
    if (filename === component) {
      assert.deepEqual(compileStyle({ filename, source: descriptor.styles[0].content, id: 'test', scoped: true }).errors, [])
      assert.match(script, /fishaudio\/drama-3\/blob\/main\/LICENSE/)
      assert.match(script, /:disabled="!accepted \|\| busy"/)
    } else {
      assert.match(script, /components: \{.*Drama3Install,/)
      assert.equal(script.match(/<Drama3Install v-if="ttsEngine === 'drama3' && !health.drama3_online && session.auth_mode === 'local'" @ready="refresh"/g)?.length,
        filename === 'Studio.vue' ? 1 : 2)
    }
  }
})

test('installer sends only explicit acceptance to the local endpoint', async t => {
  const calls = []
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    calls.push([path, options.method || 'GET', options.body])
    return Response.json({ state: 'installing' })
  })
  await api.drama3Component()
  await api.installDrama3Component(true)
  assert.deepEqual(calls, [
    ['/api/tts/drama3-component', 'GET', undefined],
    ['/api/tts/drama3-component/install', 'POST', '{"accept_license":true}'],
  ])
})

const running = { state: 'installing', installing: true, downloaded_bytes: 5, estimated_total_bytes: 20 }
const ready = { state: 'ready', ready: true }

function panel(...responses) {
  const calls = [], events = []
  let mount, unmount, timer
  async function next(operation) {
    calls.push(operation)
    const result = responses.shift()
    if (result instanceof Error) throw result
    return result
  }
  const ctx = {
    ref, computed, defineEmits: () => event => events.push(event),
    api: { drama3Component: () => next('GET'), installDrama3Component: accepted => next(accepted) },
    onMounted(fn) { mount = fn }, onUnmounted(fn) { unmount = fn },
    setTimeout(fn) { timer = fn; return 1 }, clearTimeout() { timer = undefined },
  }
  const ui = new Function(...Object.keys(ctx), setup +
    '\nreturn { accepted, progress, error, canInstall, update }')(...Object.values(ctx))
  return { ...ui, calls, events, mount, unmount, timer: () => timer }
}

test('no download before consent, no duplicate submissions, refresh after completion', async () => {
  const p = panel({ state: 'not_installed' }, running, ready)
  await p.mount()
  await p.update(true)
  assert.deepEqual(p.calls, ['GET'])
  p.accepted.value = true
  await Promise.all([p.update(true), p.update(true)])
  assert.equal(p.progress.value, 25)
  assert.equal(p.canInstall.value, false)
  await p.update(true)
  await p.timer()()
  assert.deepEqual(p.calls, ['GET', true, 'GET'])
  assert.deepEqual(p.events, ['ready'])
  assert.equal(p.timer(), undefined)
})

test('remount follows existing download, blocked status cannot install, failed polls never auto-submit', async () => {
  const p = panel(running, new Error('失联'), { state: 'blocked' }, { state: 'partial' }, running)
  await p.mount()
  await p.timer()()
  assert.equal(p.error.value, '失联')
  assert.equal(p.timer(), undefined)
  p.accepted.value = true
  await p.update(true)
  await p.update()
  assert.equal(p.canInstall.value, false)
  await p.update(true)
  await p.update()
  assert.equal(p.canInstall.value, true)
  await p.update(true)
  p.unmount()
  assert.equal(p.timer(), undefined)
  assert.deepEqual(p.calls, ['GET', 'GET', 'GET', 'GET', true])
})

test('a late response after leaving the drawer does not restart polling', async () => {
  const p = panel(running)
  const pending = p.mount()
  p.unmount()
  await pending
  assert.equal(p.timer(), undefined)
})
