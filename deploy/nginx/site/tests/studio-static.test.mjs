import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const html = fs.readFileSync(new URL("../studio/index.html", import.meta.url), "utf8");
const javascript = fs.readFileSync(new URL("../assets/studio.js", import.meta.url), "utf8");

function studioImageHarness() {
  const methods = html.match(/<select id="image-method"[^>]*>(.*?)<\/select>/)[1];
  const values = [...methods.matchAll(/option value="([^"]+)"/g)].map(match => match[1]);
  assert.deepEqual(values, ["running", "apizn"]);
  const method = {
    value: values[0], add(option) { this.retired = option; option.remove = () => delete this.retired; },
    querySelector() { return this.retired; }, addEventListener(_, fn) { this.change = fn; },
  };
  const controls = {
    "#image-method": method, "#aspect-ratio": {value: "16:9", addEventListener() {}},
    "#image-resolution": {value: "1k", addEventListener() {}, replaceChildren(...options) { this.options = options; this.value = options[0].value; }},
    "#image-channel-hint": {}, "#job-message": {},
  };
  const calls = [], confirmations = [];
  const env = vm.createContext({
    state: {session: {user: {id: "test"}}, selectedVoice: {type: "preset", id: "sample"}, storyboard: [{}], referenceImages: []},
    element: id => controls[id] || {value: ""}, videoEpoch: 1, Option: class {constructor(_, value) { this.value = value; }},
    invalidateStudioResults() {}, updateSubmit() {}, scheduleStudioDraft() {}, renderReferenceImages() {},
    message(node, text) { node.textContent = text; }, errorText: e => e.message, unwrap: x => x,
    window: {confirm: notice => { confirmations.push(notice); return true; }},
    api: async (path, {body}) => { calls.push([path, JSON.parse(body)]); return {provider: "apizn", credits: "0.12"}; },
  });
  vm.runInContext(javascript.slice(javascript.indexOf("  const apiznVideoSizes"), javascript.indexOf("  function videoStepLabel")), env);
  vm.runInContext(javascript.slice(javascript.indexOf("  async function uploadReferenceImages("), javascript.indexOf("  function updateStoryboardButton()")), env);
  return {env, controls, calls, confirmations, method};
}

test("studio keeps RunningHub first and sends all four 1K canvases to the selected pool", () => {
  const {env, controls} = studioImageHarness();
  const payload = () => JSON.parse(JSON.stringify(env.imageChannelPayload()));
  assert.deepEqual(payload(), {method: "running", aspectRatio: "16:9", resolution: "1k"});
  assert.equal(env.videoJobPayload().video.size, undefined);
  for (const [ratio, size] of Object.entries({"16:9":"1280x720", "9:16":"720x1280", "1:1":"1024x1024", "2:1":"1152x576"})) {
    controls["#aspect-ratio"].value = ratio;
    env.restoreImageChannel("apizn", "4k");
    assert.deepEqual(payload(), {method: "apizn", provider: "apizn", size});
    const {method, aspect_ratio, resolution, size: videoSize} = env.videoJobPayload().video;
    assert.deepEqual([method, aspect_ratio, resolution, videoSize], ["apizn", ratio, "1k", size]);
  }
});

test("retired and unknown image methods never fall back; switching removes old references", async () => {
  const {env, calls, confirmations, method} = studioImageHarness();
  env.state.referenceImages.push({downloadUrl: "/old"});
  env.restoreImageChannel("ican", "2.5k");
  assert.ok(method.retired.disabled);
  for (const value of ["ican", "unknown"]) {
    method.value = value;
    assert.throws(() => env.videoJobPayload(), /已停用/);
    assert.equal(await env.confirmImageGeneration("?", "#job-message"), false);
  }
  method.value = "apizn";
  assert.equal(await env.confirmImageGeneration("?", "#job-message"), false);
  assert.deepEqual([calls.length, confirmations.length], [0, 0]);
  method.change();
  assert.equal(method.retired, undefined);
  assert.equal(env.state.referenceImages.length, 0);
});

test("studio uploads only to the chosen provider and rejects mismatched reference receipts", async () => {
  const {env, method, controls, calls} = studioImageHarness();
  env.FormData = class { append() {} };
  const upload = () => env.uploadReferenceImages({currentTarget: {files: [{name: "sample.png"}]}});
  env.api = async path => { calls.push(path); return {provider: "apizn", download_url: "/media/1"}; };
  env.restoreImageChannel("ican");
  await upload();
  assert.equal(calls.length, 0);
  method.value = "apizn"; method.change();
  await upload();
  assert.equal(env.state.referenceImages[0].provider, "apizn");
  method.value = "running"; method.change();
  await upload();
  assert.deepEqual(calls, ["/image-pool/media/upload?provider=apizn", "/image-pool/media/upload?provider=runninghub"]);
  assert.equal(env.state.referenceImages.length, 0);
  assert.match(controls["#job-message"].textContent, /不匹配/);
});

test("studio quotes APIZN without sending content and refuses missing or mismatched prices", async () => {
  const {env, calls, confirmations} = studioImageHarness();
  env.restoreImageChannel("apizn", "1k");
  env.state.referenceImages.push({provider: "apizn", downloadUrl: "/private"});
  const confirm = () => env.confirmImageGeneration("?", "#job-message");
  assert.equal(await confirm(), true);
  assert.deepEqual(calls, [["/image-pool/quote", {method: "apizn", provider: "apizn", size: "1280x720", prompt: "quote"}]]);
  assert.match(confirmations[0], /智纽.*0\.12/);
  for (const invalid of [{provider: "runninghub", credits: 1}, {provider: "apizn"}, null]) {
    env.api = async () => invalid;
    assert.equal(await confirm(), false);
  }
  env.api = async () => { env.restoreImageChannel("running"); return {provider: "apizn", credits: 1}; };
  assert.equal(await confirm(), false);
  assert.equal(confirmations.length, 1);
});

test("one-click submission stops if the quoted channel or references change during planning", async () => {
  for (const change of ["channel", "references"]) {
    const {env, controls, calls} = studioImageHarness();
    controls["#video-job-message"] = {};
    env.state.storyboard = [];
    Object.assign(env, {
      requireGenerationLogin: () => true, clearMessage() {}, updateVideoJobButton() {}, updateStoryboardButton() {},
      async generateStoryboard() {
        if (change === "channel") env.restoreImageChannel("apizn", "1k");
        else env.state.referenceImages.push({downloadUrl: "/late"});
        return true;
      },
    });
    vm.runInContext(javascript.slice(javascript.indexOf("  async function createVideoJob()"), javascript.indexOf("  async function getVideoJob(")), env);
    await env.createVideoJob();
    assert.match(controls["#video-job-message"].textContent, /请重新确认/);
    assert.equal(calls.length, 0);
  }
});

test("studio script only references existing, unique DOM ids", () => {
  const declared = [...html.matchAll(/id="([^"]+)"/g)].map((match) => match[1]);
  assert.equal(new Set(declared).size, declared.length, "duplicate HTML id");
  const ids = new Set(declared);
  const referenced = [...javascript.matchAll(/element\("#([^"]+)"\)/g)].map((match) => match[1]);
  assert.deepEqual([...new Set(referenced.filter((id) => !ids.has(id)))], []);
});

test("vertical workflow exposes all frozen cloud contracts", () => {
  [
    "/auth/login",
    "/account/summary",
    "/cloud/voices",
    "/cloud/quotes",
    "/cloud/jobs",
    "/model-pool/status",
    "/storyboard/plan-stage",
    "/image-pool/generate",
    "/image-pool/query",
  ].forEach((path) => assert.ok(javascript.includes(path), `missing ${path}`));
  ["script-panel", "storyboard-panel", "voice-panel", "settings-panel", "task-panel", "compose-panel"]
    .forEach((id) => assert.ok(html.includes(`id="${id}"`), `missing workflow panel ${id}`));
});

test("browser bundle contains no upstream credential fields", () => {
  assert.doesNotMatch(javascript, /RUNNINGHUB_API_KEY|GEMINI_API_KEY|OPENAI_API_KEY|api[_-]?key\s*[:=]/i);
  assert.match(javascript, /MediaRecorder/);
  assert.match(javascript, /captureStream/);
});

test("document upload parses TXT and DOCX into the script without submitting a job", () => {
  assert.match(html, /id="document-file"[^>]+accept="[^"]*\.txt,[^"]*\.docx/);
  assert.match(html, /id="document-upload-status"[^>]+role="status"[^>]+aria-live="polite"/);
  assert.match(javascript, /api\("\/documents\/parse",\s*\{\s*method:\s*"POST",\s*body:\s*form\s*\}\)/);
  assert.match(javascript, /form\.append\("file", file\)/);
  assert.match(javascript, /result\.text\.length > script\.maxLength/);
  assert.match(javascript, /script\.value = result\.text/);
  assert.match(javascript, /script\.dispatchEvent\(new Event\("input", \{ bubbles: true \}\)\)/);
  assert.doesNotMatch(javascript, /parseDocument[\s\S]{0,1500}submitJob\(/);
});

test("image submissions share a stable batch-scoped idempotency key", () => {
  assert.match(javascript, /generateAllImages\(clientJobId\)/);
  assert.match(javascript, /`\$\{batchId\}-image-\$\{item\.scene\.index\}`/);
  assert.match(javascript, /headers:\s*\{\s*"Idempotency-Key":\s*clientJobId\s*\}/);
  assert.match(javascript, /JSON\.stringify\(\{\s*clientJobId,\s*prompt:/);
  assert.doesNotMatch(javascript, /web-image-\$\{Date\.now\(\)\}/);
});

test("protected studio links require login before entering their target", () => {
  assert.match(javascript, /const protectedTargets = new Set\(\[[^\]]*"script-panel"[^\]]*"compose-panel"[^\]]*\]\)/);
  assert.match(javascript, /guardProtectedTarget\(\)/);
  assert.match(javascript, /pendingProtectedTarget = target/);
  assert.match(javascript, /enterPendingProtectedTarget\(\)/);
  assert.match(javascript, /scrollIntoView\(\{[^}]*block:\s*"start"/);
});

test("one-click video is the primary workflow and keeps the advanced flow", () => {
  assert.match(html, /id="one-click-panel"/);
  assert.match(html, /id="create-video-job"/);
  assert.match(html, /id="video-job"[^>]+aria-live="polite"/);
  assert.match(html, /<details class="advanced-workflow" id="storyboard-panel" data-wizard-step="2" hidden>/);
  assert.match(html, /<details class="advanced-workflow" id="advanced-creation" data-wizard-step="3" hidden>/);
  ["storyboard-panel", "voice-panel", "settings-panel", "task-panel", "compose-panel"]
    .forEach((id) => assert.ok(html.includes(`id="${id}"`), `advanced workflow lost ${id}`));
});

test("one-click video uses the frozen server orchestration contracts", () => {
  assert.match(javascript, /api\("\/video-jobs", \{ method: "POST"/);
  assert.match(javascript, /api\("\/video-jobs\?page=1&page_size=8"\)/);
  assert.match(javascript, /api\(`\/video-jobs\/\$\{encodeURIComponent\(jobId\)\}`\)/);
  assert.match(javascript, /`\/video-jobs\/\$\{encodeURIComponent\(jobId\)\}\/cancel`/);
  assert.match(javascript, /`\/api\/v1\/video-jobs\/\$\{encodeURIComponent\(state\.videoJob\.job_id\)\}\/result`/);
  ["client_job_id", "script", "voice", "aspect_ratio", "resolution", "scene_count", "visual_style", "speed", "pitch", "emotion", "emotion_weight"]
    .forEach((field) => assert.match(javascript, new RegExp(`${field}:`), `missing create field ${field}`));
  assert.match(javascript, /function videoJobPayload\(\)[\s\S]{0,500}state\.selectedVoice\.type === "preset" \? "preset" : "user"/);
  ["storyboard", "tts", "images", "compose", "publish"]
    .forEach((step) => assert.ok(javascript.includes(`\"${step}\"`), `missing progress step ${step}`));
});

test("recent complete video jobs recover across refresh and download MP4", () => {
  assert.match(javascript, /localStorage\.setItem\("ocvg-recent-video-job", job\.job_id\)/);
  assert.match(javascript, /localStorage\.getItem\("ocvg-recent-video-job"\)/);
  assert.match(javascript, /pollVideoJob\(job\.job_id\)/);
  assert.match(javascript, /downloadBlob\(blob, `OneClickVidGen_\$\{state\.videoJob\.job_id\}\.mp4`\)/);
});

test("studio wizard restores browser history and edits one storyboard scene at a time", () => {
  assert.match(html, /id="wizard-prev"/);
  assert.match(html, /id="wizard-next"/);
  assert.match(html, /id="script-panel" data-wizard-step="1"/);
  assert.match(html, /id="one-click-panel" data-wizard-step="4" hidden/);
  assert.match(html, /id="compose-panel" data-wizard-step="5" hidden/);
  assert.match(javascript, /history\.pushState\(historyState/);
  assert.match(javascript, /history\.replaceState\(historyState/);
  assert.match(javascript, /addEventListener\("popstate", guardProtectedTarget\)/);
  assert.match(javascript, /const scene = state\.storyboard\[selected\]/);
  assert.match(javascript, /id="storyboard-scene-select"/);
  assert.match(javascript, /state\.selectedStoryboardIndex = Math\.min\(state\.storyboard\.length - 1, selected \+ 1\)/);
  assert.match(javascript, /action === "merge"/);
  assert.match(javascript, /action === "delete"/);
});

test("video job stages and statuses never expose internal English values", () => {
  [
    ["storyboarding", "生成分镜中"],
    ["generating_assets", "生成素材中"],
    ["composing", "合成视频中"],
    ["publishing", "发布结果中"],
    ["cancel_requested", "正在取消"],
    ["cancelled", "已取消"],
  ].forEach(([status, label]) => assert.ok(javascript.includes(`${status}: \"${label}\"`), `missing status label ${status}`));
  assert.match(javascript, /function videoStageLabel\(stage\)/);
  assert.match(javascript, /function videoStepStatusLabel\(status\)/);
  assert.match(javascript, /function videoJobMessage\(job\)/);
  assert.match(javascript, /videoStageLabel\(job\.stage\)/);
  assert.match(javascript, /videoStepStatusLabel\(status\)/);
  assert.doesNotMatch(javascript, /\[status\] \|\| status \|\| "未知"/);
});
