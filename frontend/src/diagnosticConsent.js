// One consent surface for the classic UI, studio, and workbench.
export function chooseDiagnosticMode(estimate) {
  return new Promise(resolve => {
    const dialog = document.createElement('dialog')
    dialog.setAttribute('aria-labelledby', 'diagnostic-mode-title')
    dialog.style.cssText = 'width:min(480px,90vw);padding:24px;border:1px solid #50605d;border-radius:12px;color:#eee;background:#202626;line-height:1.65'
    dialog.innerHTML = `<form method="dialog">
      <h3 id="diagnostic-mode-title">导出问题诊断包</h3>
      <p>默认导出精简诊断包：提供环境、脱敏日志和结构摘要，不主动包含原文和媒体。日志仍可能含文案片段。</p>
      <label><input type="checkbox"> 增加项目资料，导出轻量复现包</label>
      <p>包含文案、提示词、参考图、分镜与导出记录。视频和音频默认只收参数，不附整片或原声。</p>
      <fieldset hidden><legend>视听问题（可选）</legend><label>问题发生在第几秒？<input type="number" min="0" max="86400" step="1" placeholder="留空不附片段"></label>
      <p>填写即同意附上此处最多 5 秒的动态成片和可定位的源镜头。片段可能含人脸、声音、字幕，合计约 0～4 MiB。</p><small></small></fieldset>
      <p>仅下载，不自动上传。分享后收件人可阅读原文、查看参考图和所选片段。请先检查，不方便披露时保持未勾选。</p>
      <div style="display:flex;justify-content:flex-end;gap:12px"><button value="cancel" type="submit">取消</button><button value="export" type="submit">导出精简包</button></div>
    </form>`
    const check = dialog.querySelector('input')
    const field = dialog.querySelector('fieldset'), seconds = field.querySelector('input')
    check.onchange = async () => {
      field.hidden = !check.checked
      field.disabled = !check.checked
      dialog.querySelector('[value=export]').textContent = check.checked ? '导出轻量复现包' : '导出精简包'
      if (check.checked) {
        const info = field.querySelector('small')
        info.textContent = '正在估算…'
        try { info.textContent = '项目资料约 ' + ((await estimate()).project_bytes / 1048576).toFixed(1) + ' MiB（去重压缩前，另加日志与可选片段）' }
        catch { info.textContent = '大小暂无法估算，仍可导出。' }
      }
    }
    dialog.querySelector('[value=cancel]').formNoValidate = true
    dialog.onclose = () => {
      const mode = dialog.returnValue === 'export' ? (check.checked ? {project:true,seconds:seconds.value} : 'standard') : null
      dialog.remove()
      resolve(mode)
    }
    document.body.appendChild(dialog)
    dialog.showModal()
  })
}
